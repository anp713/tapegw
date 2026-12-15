// Copyright 2026 Helmholtz Munich – German Research Center for Environmental Health (HMGU)
// This file is licensed under the Apache License, Version 2.0
// (the "License"); you may not use this file except in compliance
// with the License.  You may obtain a copy of the License at
//
//   http://www.apache.org/licenses/LICENSE-2.0

package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/versity/versitygw/s3err"
)

// config is read from the file passed with `versitygw plugin tapegw.so -c <file>`:
//
//	socket = /run/tapegw/backend.sock
//	fsync  = true
//
// Lines starting with # are comments.
type config struct {
	Socket string
	Fsync  bool
}

func loadConfig(path string) (config, error) {
	cfg := config{Socket: "/run/tapegw/backend.sock", Fsync: true}
	if path == "" {
		return cfg, nil
	}
	f, err := os.Open(path)
	if err != nil {
		return cfg, fmt.Errorf("tapegw plugin config: %w", err)
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	n := 0
	for sc.Scan() {
		n++
		line := strings.TrimSpace(sc.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		k, v, ok := strings.Cut(line, "=")
		if !ok {
			return cfg, fmt.Errorf("tapegw plugin config line %d: expected key = value", n)
		}
		k, v = strings.TrimSpace(k), strings.Trim(strings.TrimSpace(v), `"`)
		switch k {
		case "socket":
			cfg.Socket = v
		case "fsync":
			b, err := strconv.ParseBool(v)
			if err != nil {
				return cfg, fmt.Errorf("tapegw plugin config line %d: fsync must be true or false", n)
			}
			cfg.Fsync = b
		default:
			return cfg, fmt.Errorf("tapegw plugin config line %d: unknown key %q", n, k)
		}
	}
	return cfg, sc.Err()
}

// apiClient talks JSON to tapegw's backend API over its unix socket.
type apiClient struct {
	http *http.Client
}

func newAPIClient(socket string) *apiClient {
	tr := &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			var d net.Dialer
			return d.DialContext(ctx, "unix", socket)
		},
		MaxIdleConns:        64,
		MaxIdleConnsPerHost: 64,
		IdleConnTimeout:     90 * time.Second,
	}
	// no overall timeout: a GET of a tape-only object waits for the recall (tapegw
	// bounds that wait with recall_timeout_s); the request context cancels it.
	return &apiClient{http: &http.Client{Transport: tr}}
}

// apiError is an error answer from tapegw: an S3 error code plus text.
type apiError struct {
	Status  int    `json:"-"`
	Code    string `json:"code"`
	Message string `json:"message"`
}

func (e *apiError) Error() string {
	return fmt.Sprintf("tapegw: %s: %s", e.Code, e.Message)
}

func (c *apiClient) call(ctx context.Context, op string, in, out any) error {
	body, err := json.Marshal(in)
	if err != nil {
		return err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, "http://tapegw/v1/"+op, bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.http.Do(req)
	if err != nil {
		if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
			return err
		}
		// tapegw is down or restarting: clients get SlowDown (503) and retry
		return &apiError{Status: 503, Code: "ServiceUnavailable", Message: err.Error()}
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(resp.Body)
	if err != nil {
		return fmt.Errorf("tapegw %s: read answer: %w", op, err)
	}
	if resp.StatusCode != http.StatusOK {
		ae := &apiError{Status: resp.StatusCode}
		if json.Unmarshal(data, ae) != nil || ae.Code == "" {
			ae.Code, ae.Message = "InternalError", strings.TrimSpace(string(data))
		}
		return ae
	}
	if out == nil {
		return nil
	}
	if err := json.Unmarshal(data, out); err != nil {
		return fmt.Errorf("tapegw %s: bad answer: %w", op, err)
	}
	return nil
}

// errCtx carries what the S3 error constructors need to name the resource.
type errCtx struct {
	bucket   string
	uploadID string
	size     int64
	maxSize  int64
}

// s3Error turns a tapegw answer into the matching versitygw S3 error.
func s3Error(err error, ec errCtx) error {
	var ae *apiError
	if !errors.As(err, &ae) {
		return err
	}
	switch ae.Code {
	case "NoSuchBucket":
		return s3err.GetBucketErr(s3err.ErrNoSuchBucket, ec.bucket)
	case "NoSuchKey":
		return s3err.GetAPIError(s3err.ErrNoSuchKey)
	case "BucketNotEmpty":
		return s3err.GetBucketErr(s3err.ErrBucketNotEmpty, ec.bucket)
	case "NoSuchUpload":
		return s3err.GetNoSuchUploadErr(ec.uploadID)
	case "InvalidPartOrder":
		return s3err.GetInvalidPartOrderErr(ec.uploadID)
	case "InvalidPart":
		return s3err.GetInvalidPartErr(ec.uploadID, 0, "")
	case "EntityTooSmall":
		return s3err.GetEntityTooSmallErr(ec.size, minPartSize)
	case "EntityTooLarge":
		return s3err.GetEntityTooLargeErr(ec.size, ec.maxSize)
	case "PreconditionFailed":
		if strings.Contains(ae.Message, "If-None-Match") {
			return s3err.GetPreconditionFailedErr(s3err.ConditionIfNoneMatch)
		}
		return s3err.GetPreconditionFailedErr(s3err.ConditionIfMatch)
	case "SlowDown", "ServiceUnavailable":
		return s3err.GetAPIError(s3err.ErrSlowDown)
	case "IncompleteBody":
		return s3err.GetAPIError(s3err.ErrIncompleteBody)
	case "MalformedXML":
		return s3err.GetAPIError(s3err.ErrMalformedXML)
	case "NotImplemented":
		return s3err.GetAPIError(s3err.ErrNotImplemented)
	}
	return err // answered as 500 InternalError by the gateway
}
