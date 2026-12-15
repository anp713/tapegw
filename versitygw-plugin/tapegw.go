// Copyright 2026 Helmholtz Munich – German Research Center for Environmental Health (HMGU)
// This file is licensed under the Apache License, Version 2.0
// (the "License"); you may not use this file except in compliance
// with the License.  You may obtain a copy of the License at
//
//   http://www.apache.org/licenses/LICENSE-2.0

// Package main is a versitygw backend plugin for tapegw, the LTFS tape gateway.
//
// versitygw does all of S3 (signatures, chunked uploads, checksums, XML, accounts).
// This plugin maps the backend calls onto tapegw:
//
//   - metadata and control (buckets, catalog, recalls, multipart bookkeeping) go to
//     tapegw's backend API on a unix socket;
//   - object data never passes through tapegw: uploads are written straight into
//     tapegw's disk cache at paths tapegw hands out, and reads open the cached file
//     tapegw returns once the object is on disk (after a tape recall if needed).
//
// Build it from the same versitygw source tree and with the same Go toolchain as the
// versitygw binary that loads it (a Go plugin requirement):
//
//	go build -o versitygw ./cmd/versitygw
//	go build -buildmode=plugin -o tapegw.so ./plugins/tapegw
package main

import (
	"context"
	"crypto/md5"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/service/s3"
	"github.com/aws/aws-sdk-go-v2/service/s3/types"
	"github.com/versity/versitygw/auth"
	"github.com/versity/versitygw/backend"
	"github.com/versity/versitygw/plugins"
	"github.com/versity/versitygw/s3api/middlewares"
	"github.com/versity/versitygw/s3api/utils"
	"github.com/versity/versitygw/s3err"
	"github.com/versity/versitygw/s3response"
)

const (
	minPartSize = 5 * 1024 * 1024
	ioBuf       = 4 << 20
)

// Backend is the exported plugin entry point.
var Backend plugins.BackendPlugin = &tapegwPlugin{}

type tapegwPlugin struct{}

func (p *tapegwPlugin) New(cfgPath string) (backend.Backend, error) {
	cfg, err := loadConfig(cfgPath)
	if err != nil {
		return nil, err
	}
	t := &tapeGW{cfg: cfg, api: newAPIClient(cfg.Socket)}
	var info struct {
		Service        string `json:"service"`
		MaxObjectBytes int64  `json:"max_object_bytes"`
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := t.api.call(ctx, "info", map[string]any{}, &info); err != nil || info.Service != "tapegw" {
		return nil, fmt.Errorf("tapegw backend API not reachable on %s (is tapegw running with "+
			"s3_frontend = \"versitygw\"?): %v", cfg.Socket, err)
	}
	t.maxObject = info.MaxObjectBytes
	return t, nil
}

type tapeGW struct {
	backend.BackendUnsupported
	cfg       config
	api       *apiClient
	maxObject int64
}

var _ backend.Backend = &tapeGW{}

func (t *tapeGW) String() string { return "tapegw" }
func (t *tapeGW) Shutdown()      {}

// ----------------------------------------------------------------------------- answers

type objInfo struct {
	Bucket  string            `json:"bucket"`
	Key     string            `json:"key"`
	Size    int64             `json:"size"`
	ETag    string            `json:"etag"`
	Mtime   float64           `json:"mtime"`
	Headers map[string]string `json:"headers"`
	Meta    map[string]string `json:"meta"`
	Cached  bool              `json:"cached"`
	Copies  int               `json:"copies"`
	Path    string            `json:"path"`
}

func (o *objInfo) etag() string            { return `"` + o.ETag + `"` }
func (o *objInfo) modTime() time.Time      { return unixTime(o.Mtime) }
func (o *objInfo) header(n string) *string { return strPtr(o.Headers[n]) }

func unixTime(f float64) time.Time {
	sec := int64(f)
	return time.Unix(sec, int64((f-float64(sec))*1e9)).UTC()
}

func strPtr(s string) *string {
	if s == "" {
		return nil
	}
	return &s
}

func deref(s *string) string {
	if s == nil {
		return ""
	}
	return *s
}

func i64(v int64) *int64 { return &v }
func i32(v int32) *int32 { return &v }
func bptr(v bool) *bool  { return &v }

// storedHeaders keeps the object headers S3 returns on GET/HEAD (same keys as tapegw's
// own S3 server stores, so objects written by either front end look the same).
func storedHeaders(contentType, contentEncoding, contentDisposition, contentLanguage, cacheControl, expires *string) map[string]string {
	h := map[string]string{}
	set := func(k string, v *string) {
		if v != nil && *v != "" {
			h[k] = *v
		}
	}
	set("content-type", contentType)
	// aws-chunked is a transfer detail, not part of the object
	if contentEncoding != nil {
		var keep []string
		for _, p := range strings.Split(*contentEncoding, ",") {
			if p = strings.TrimSpace(p); p != "" && p != "aws-chunked" {
				keep = append(keep, p)
			}
		}
		if len(keep) > 0 {
			h["content-encoding"] = strings.Join(keep, ",")
		}
	}
	set("content-disposition", contentDisposition)
	set("content-language", contentLanguage)
	set("cache-control", cacheControl)
	set("expires", expires)
	return h
}

func lowerMeta(m map[string]string) map[string]string {
	out := make(map[string]string, len(m))
	for k, v := range m {
		out[strings.ToLower(k)] = v
	}
	return out
}

// ----------------------------------------------------------------------------- checksums

type sumSpec struct {
	algo  types.ChecksumAlgorithm
	value string
}

// requestedChecksum returns the x-amz-checksum-* the client sent with the body, if any.
func requestedChecksum(algo types.ChecksumAlgorithm, crc32, crc32c, sha1, sha256, crc64, sha512, md5s, xx64, xx3, xx128 *string) sumSpec {
	for _, c := range []struct {
		a types.ChecksumAlgorithm
		v *string
	}{
		{types.ChecksumAlgorithmCrc32, crc32}, {types.ChecksumAlgorithmCrc32c, crc32c},
		{types.ChecksumAlgorithmSha1, sha1}, {types.ChecksumAlgorithmSha256, sha256},
		{types.ChecksumAlgorithmCrc64nvme, crc64}, {types.ChecksumAlgorithmSha512, sha512},
		{types.ChecksumAlgorithmMd5, md5s}, {types.ChecksumAlgorithmXxhash64, xx64},
		{types.ChecksumAlgorithmXxhash3, xx3}, {types.ChecksumAlgorithmXxhash128, xx128},
	} {
		if c.v != nil && *c.v != "" {
			return sumSpec{c.a, *c.v}
		}
	}
	return sumSpec{algo: algo}
}

type checksumOut struct {
	crc32, crc32c, sha1, sha256, crc64, sha512, md5, xx64, xx3, xx128 *string
}

func checksumFields(algo types.ChecksumAlgorithm, sum string) checksumOut {
	var o checksumOut
	if sum == "" {
		return o
	}
	v := &sum
	switch algo {
	case types.ChecksumAlgorithmCrc32:
		o.crc32 = v
	case types.ChecksumAlgorithmCrc32c:
		o.crc32c = v
	case types.ChecksumAlgorithmSha1:
		o.sha1 = v
	case types.ChecksumAlgorithmSha256:
		o.sha256 = v
	case types.ChecksumAlgorithmCrc64nvme:
		o.crc64 = v
	case types.ChecksumAlgorithmSha512:
		o.sha512 = v
	case types.ChecksumAlgorithmMd5:
		o.md5 = v
	case types.ChecksumAlgorithmXxhash64:
		o.xx64 = v
	case types.ChecksumAlgorithmXxhash3:
		o.xx3 = v
	case types.ChecksumAlgorithmXxhash128:
		o.xx128 = v
	}
	return o
}

// receive copies an upload body into path, computing the MD5 (the ETag) and the
// requested checksum. A checksum that does not match fails the copy.
func (t *tapeGW) receive(path string, body io.Reader, want sumSpec, maxBytes int64) (int64, string, sumSpec, error) {
	got := sumSpec{}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o640)
	if err != nil {
		return 0, "", got, fmt.Errorf("create staging file: %w", err)
	}
	ok := false
	defer func() {
		if !ok {
			f.Close()
			os.Remove(path)
		}
	}()
	if body == nil {
		body = strings.NewReader("")
	}
	md5h := md5.New()
	var rdr io.Reader = io.TeeReader(body, md5h)

	chRdr, chunked := body.(middlewares.ChecksumReader)
	trailing := chunked && chRdr.Algorithm() != ""
	var hashRdr *utils.HashReader
	if !trailing && want.algo != "" {
		hashRdr, err = utils.NewHashReader(rdr, want.value, utils.HashType(strings.ToLower(string(want.algo))))
		if err != nil {
			return 0, "", got, fmt.Errorf("checksum %s: %w", want.algo, err)
		}
		rdr = hashRdr
	}
	if maxBytes > 0 {
		rdr = io.LimitReader(rdr, maxBytes+1)
	}
	n, err := io.CopyBuffer(f, rdr, make([]byte, ioBuf))
	if err != nil {
		var s3e s3err.S3Error
		if errors.As(err, &s3e) {
			return 0, "", got, err
		}
		return 0, "", got, fmt.Errorf("write object data: %w", err)
	}
	if maxBytes > 0 && n > maxBytes {
		return 0, "", got, s3err.GetEntityTooLargeErr(n, maxBytes)
	}
	if t.cfg.Fsync {
		if err := f.Sync(); err != nil {
			return 0, "", got, fmt.Errorf("fsync object data: %w", err)
		}
	}
	if err := f.Close(); err != nil {
		return 0, "", got, fmt.Errorf("close object data: %w", err)
	}
	ok = true
	switch {
	case trailing:
		got = sumSpec{types.ChecksumAlgorithm(strings.ToUpper(chRdr.Algorithm())), chRdr.Checksum()}
	case hashRdr != nil:
		got = sumSpec{want.algo, hashRdr.Sum()}
	}
	return n, hex.EncodeToString(md5h.Sum(nil)), got, nil
}

// ----------------------------------------------------------------------------- buckets

type bucketEntry struct {
	Name    string  `json:"name"`
	Created float64 `json:"created"`
	ACL     *string `json:"acl"`
}

func b64dec(s *string) []byte {
	if s == nil {
		return nil
	}
	b, err := base64.StdEncoding.DecodeString(*s)
	if err != nil {
		return nil
	}
	return b
}

func b64enc(b []byte) *string {
	if b == nil {
		return nil
	}
	s := base64.StdEncoding.EncodeToString(b)
	return &s
}

func (t *tapeGW) ListBuckets(ctx context.Context, in s3response.ListBucketsInput) (s3response.ListAllMyBucketsResult, error) {
	var out struct {
		Buckets []bucketEntry `json:"buckets"`
	}
	if err := t.api.call(ctx, "buckets", map[string]any{}, &out); err != nil {
		return s3response.ListAllMyBucketsResult{}, s3Error(err, errCtx{})
	}
	sort.Slice(out.Buckets, func(i, j int) bool { return out.Buckets[i].Name < out.Buckets[j].Name })
	res := s3response.ListAllMyBucketsResult{Owner: s3response.CanonicalUser{ID: in.Owner}, Prefix: in.Prefix}
	for _, b := range out.Buckets {
		if in.Prefix != "" && !strings.HasPrefix(b.Name, in.Prefix) {
			continue
		}
		if in.ContinuationToken != "" && b.Name <= in.ContinuationToken {
			continue
		}
		if !in.IsAdmin {
			acl := b64dec(b.ACL)
			parsed, err := auth.ParseACL(acl)
			if err != nil {
				return s3response.ListAllMyBucketsResult{}, err
			}
			visible := parsed.Owner == in.Owner
			if !visible && in.IsVisible != nil {
				visible, err = in.IsVisible(ctx, b.Name, acl)
				if err != nil {
					return s3response.ListAllMyBucketsResult{}, err
				}
			}
			if !visible {
				continue
			}
		}
		if in.MaxBuckets > 0 && int32(len(res.Buckets.Bucket)) >= in.MaxBuckets {
			res.ContinuationToken = res.Buckets.Bucket[len(res.Buckets.Bucket)-1].Name
			break
		}
		res.Buckets.Bucket = append(res.Buckets.Bucket, s3response.ListAllMyBucketsEntry{
			Name: b.Name, CreationDate: unixTime(b.Created),
		})
	}
	return res, nil
}

func (t *tapeGW) ListBucketsAndOwners(ctx context.Context) ([]s3response.Bucket, error) {
	var out struct {
		Buckets []bucketEntry `json:"buckets"`
	}
	if err := t.api.call(ctx, "buckets", map[string]any{}, &out); err != nil {
		return nil, s3Error(err, errCtx{})
	}
	res := make([]s3response.Bucket, 0, len(out.Buckets))
	for _, b := range out.Buckets {
		parsed, _ := auth.ParseACL(b64dec(b.ACL))
		res = append(res, s3response.Bucket{Name: b.Name, Owner: parsed.Owner})
	}
	return res, nil
}

func (t *tapeGW) HeadBucket(ctx context.Context, in *s3.HeadBucketInput) (*s3.HeadBucketOutput, error) {
	bucket := deref(in.Bucket)
	if err := t.api.call(ctx, "bucket/head", map[string]any{"bucket": bucket}, nil); err != nil {
		return nil, s3Error(err, errCtx{bucket: bucket})
	}
	return &s3.HeadBucketOutput{}, nil
}

func (t *tapeGW) CreateBucket(ctx context.Context, in *s3.CreateBucketInput, defaultACL []byte) error {
	bucket := deref(in.Bucket)
	if in.ObjectLockEnabledForBucket != nil && *in.ObjectLockEnabledForBucket {
		return s3err.GetAPIError(s3err.ErrNotImplemented)
	}
	args := map[string]any{"bucket": bucket, "acl": b64enc(defaultACL)}
	if in.ObjectOwnership != "" {
		args["ownership"] = b64enc([]byte(in.ObjectOwnership))
	}
	var out struct {
		Created bool    `json:"created"`
		ACL     *string `json:"acl"`
	}
	if err := t.api.call(ctx, "bucket/create", args, &out); err != nil {
		return s3Error(err, errCtx{bucket: bucket})
	}
	if out.Created {
		return nil
	}
	newACL, _ := auth.ParseACL(defaultACL)
	oldACL, _ := auth.ParseACL(b64dec(out.ACL))
	if oldACL.Owner == newACL.Owner {
		return s3err.GetBucketErr(s3err.ErrBucketAlreadyOwnedByYou, bucket)
	}
	return s3err.GetBucketErr(s3err.ErrBucketAlreadyExists, bucket)
}

func (t *tapeGW) DeleteBucket(ctx context.Context, bucket string) error {
	if err := t.api.call(ctx, "bucket/delete", map[string]any{"bucket": bucket}, nil); err != nil {
		return s3Error(err, errCtx{bucket: bucket})
	}
	return nil
}

func (t *tapeGW) getAttr(ctx context.Context, bucket, name string) ([]byte, error) {
	var out struct {
		Value *string `json:"value"`
	}
	if err := t.api.call(ctx, "bucket/attr/get", map[string]any{"bucket": bucket, "name": name}, &out); err != nil {
		return nil, s3Error(err, errCtx{bucket: bucket})
	}
	if out.Value == nil {
		return nil, nil
	}
	return b64dec(out.Value), nil
}

func (t *tapeGW) putAttr(ctx context.Context, bucket, name string, value []byte) error {
	if err := t.api.call(ctx, "bucket/attr/put", map[string]any{"bucket": bucket, "name": name, "value": b64enc(value)}, nil); err != nil {
		return s3Error(err, errCtx{bucket: bucket})
	}
	return nil
}

func (t *tapeGW) GetBucketAcl(ctx context.Context, in *s3.GetBucketAclInput) ([]byte, error) {
	return t.getAttr(ctx, deref(in.Bucket), "acl")
}

func (t *tapeGW) PutBucketAcl(ctx context.Context, bucket string, data []byte) error {
	return t.putAttr(ctx, bucket, "acl", data)
}

func (t *tapeGW) GetBucketPolicy(ctx context.Context, bucket string) ([]byte, error) {
	v, err := t.getAttr(ctx, bucket, "policy")
	if err == nil && v == nil {
		return nil, s3err.GetBucketErr(s3err.ErrNoSuchBucketPolicy, bucket)
	}
	return v, err
}

func (t *tapeGW) PutBucketPolicy(ctx context.Context, bucket string, policy []byte) error {
	return t.putAttr(ctx, bucket, "policy", policy)
}

func (t *tapeGW) DeleteBucketPolicy(ctx context.Context, bucket string) error {
	return t.putAttr(ctx, bucket, "policy", nil)
}

func (t *tapeGW) GetBucketOwnershipControls(ctx context.Context, bucket string) (types.ObjectOwnership, error) {
	v, err := t.getAttr(ctx, bucket, "ownership")
	if err != nil {
		return "", err
	}
	if v == nil {
		return "", s3err.GetBucketErr(s3err.ErrOwnershipControlsNotFound, bucket)
	}
	return types.ObjectOwnership(v), nil
}

func (t *tapeGW) PutBucketOwnershipControls(ctx context.Context, bucket string, ownership types.ObjectOwnership) error {
	return t.putAttr(ctx, bucket, "ownership", []byte(ownership))
}

func (t *tapeGW) DeleteBucketOwnershipControls(ctx context.Context, bucket string) error {
	return t.putAttr(ctx, bucket, "ownership", nil)
}

func (t *tapeGW) GetBucketCors(ctx context.Context, bucket string) ([]byte, error) {
	v, err := t.getAttr(ctx, bucket, "cors")
	if err == nil && v == nil {
		return nil, s3err.GetBucketErr(s3err.ErrNoSuchCORSConfiguration, bucket)
	}
	return v, err
}

func (t *tapeGW) PutBucketCors(ctx context.Context, bucket string, cors []byte) error {
	return t.putAttr(ctx, bucket, "cors", cors)
}

func (t *tapeGW) DeleteBucketCors(ctx context.Context, bucket string) error {
	return t.putAttr(ctx, bucket, "cors", nil)
}

func (t *tapeGW) GetBucketWebsite(ctx context.Context, bucket string) ([]byte, error) {
	v, err := t.getAttr(ctx, bucket, "website")
	if err == nil && v == nil {
		return nil, s3err.GetBucketErr(s3err.ErrNoSuchWebsiteConfiguration, bucket)
	}
	return v, err
}

func (t *tapeGW) PutBucketWebsite(ctx context.Context, bucket string, website []byte) error {
	return t.putAttr(ctx, bucket, "website", website)
}

func (t *tapeGW) DeleteBucketWebsite(ctx context.Context, bucket string) error {
	return t.putAttr(ctx, bucket, "website", nil)
}

func (t *tapeGW) GetBucketTagging(ctx context.Context, bucket string) (map[string]string, error) {
	v, err := t.getAttr(ctx, bucket, "tagging")
	if err != nil {
		return nil, err
	}
	if v == nil {
		return nil, s3err.GetBucketErr(s3err.ErrBucketTaggingNotFound, bucket)
	}
	tags := map[string]string{}
	for _, line := range strings.Split(string(v), "\n") {
		if k, val, ok := strings.Cut(line, "\x00"); ok {
			tags[k] = val
		}
	}
	return tags, nil
}

func (t *tapeGW) PutBucketTagging(ctx context.Context, bucket string, tags map[string]string) error {
	if tags == nil {
		return t.putAttr(ctx, bucket, "tagging", nil)
	}
	keys := make([]string, 0, len(tags))
	for k := range tags {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	var b strings.Builder
	for _, k := range keys {
		b.WriteString(k + "\x00" + tags[k] + "\n")
	}
	return t.putAttr(ctx, bucket, "tagging", []byte(b.String()))
}

func (t *tapeGW) DeleteBucketTagging(ctx context.Context, bucket string) error {
	return t.putAttr(ctx, bucket, "tagging", nil)
}

// Versioning and Object Lock are not offered: every object has one version.
func (t *tapeGW) GetBucketVersioning(ctx context.Context, bucket string) (s3response.GetBucketVersioningOutput, error) {
	if err := t.api.call(ctx, "bucket/head", map[string]any{"bucket": bucket}, nil); err != nil {
		return s3response.GetBucketVersioningOutput{}, s3Error(err, errCtx{bucket: bucket})
	}
	return s3response.GetBucketVersioningOutput{}, nil
}

func (t *tapeGW) GetObjectLockConfiguration(ctx context.Context, bucket string) ([]byte, error) {
	return nil, s3err.GetBucketErr(s3err.ErrObjectLockConfigurationNotFound, bucket)
}

// ----------------------------------------------------------------------------- objects

func (t *tapeGW) PutObject(ctx context.Context, in s3response.PutObjectInput) (s3response.PutObjectOutput, error) {
	bucket, key := deref(in.Bucket), deref(in.Key)
	if backend.HasSSEC(in.SSECustomerAlgorithm, in.SSECustomerKey, in.SSECustomerKeyMD5) ||
		in.ObjectLockMode != "" || in.ObjectLockLegalHoldStatus == types.ObjectLockLegalHoldStatusOn {
		return s3response.PutObjectOutput{}, s3err.GetAPIError(s3err.ErrNotImplemented)
	}
	var size int64
	if in.ContentLength != nil {
		size = *in.ContentLength
	}
	var adm struct {
		Tmp string `json:"tmp"`
	}
	ec := errCtx{bucket: bucket, size: size, maxSize: t.maxObject}
	if err := t.api.call(ctx, "admit", map[string]any{"bucket": bucket, "size": size}, &adm); err != nil {
		return s3response.PutObjectOutput{}, s3Error(err, ec)
	}
	want := requestedChecksum(in.ChecksumAlgorithm, in.ChecksumCRC32, in.ChecksumCRC32C, in.ChecksumSHA1,
		in.ChecksumSHA256, in.ChecksumCRC64NVME, in.ChecksumSHA512, in.ChecksumMD5, in.ChecksumXXHASH64,
		in.ChecksumXXHASH3, in.ChecksumXXHASH128)
	n, md5hex, got, err := t.receive(adm.Tmp, in.Body, want, t.maxObject)
	if err != nil {
		return s3response.PutObjectOutput{}, err
	}
	hdr := storedHeaders(in.ContentType, in.ContentEncoding, in.ContentDisposition, in.ContentLanguage,
		in.CacheControl, in.Expires)
	if got.value != "" {
		hdr["x-amz-checksum-algorithm"] = string(got.algo)
		hdr["x-amz-checksum-value"] = got.value
	}
	if in.Tagging != nil && *in.Tagging != "" {
		hdr["x-amz-tagging"] = *in.Tagging
	}
	if in.WebsiteRedirectLocation != nil && *in.WebsiteRedirectLocation != "" {
		hdr["x-amz-website-redirect-location"] = *in.WebsiteRedirectLocation
	}
	args := map[string]any{"bucket": bucket, "key": key, "tmp": adm.Tmp, "size": n, "etag": md5hex,
		"headers": hdr, "meta": lowerMeta(in.Metadata)}
	if in.IfMatch != nil {
		args["if_match"] = *in.IfMatch
	}
	if in.IfNoneMatch != nil {
		args["if_none_match"] = *in.IfNoneMatch
	}
	if err := t.api.call(ctx, "object/commit", args, nil); err != nil {
		os.Remove(adm.Tmp)
		return s3response.PutObjectOutput{}, s3Error(err, ec)
	}
	cs := checksumFields(got.algo, got.value)
	out := s3response.PutObjectOutput{
		ETag: `"` + md5hex + `"`, Size: &n,
		ChecksumCRC32: cs.crc32, ChecksumCRC32C: cs.crc32c, ChecksumSHA1: cs.sha1, ChecksumSHA256: cs.sha256,
		ChecksumCRC64NVME: cs.crc64, ChecksumSHA512: cs.sha512, ChecksumMD5: cs.md5,
		ChecksumXXHASH64: cs.xx64, ChecksumXXHASH3: cs.xx3, ChecksumXXHASH128: cs.xx128,
	}
	if got.value != "" {
		out.ChecksumType = types.ChecksumTypeFullObject
	}
	return out, nil
}

func (t *tapeGW) head(ctx context.Context, bucket, key string) (*objInfo, error) {
	var o objInfo
	if err := t.api.call(ctx, "object/head", map[string]any{"bucket": bucket, "key": key}, &o); err != nil {
		return nil, s3Error(err, errCtx{bucket: bucket})
	}
	return &o, nil
}

func noVersion(v *string) error {
	if v != nil && *v != "" && *v != "null" {
		return s3err.GetInvalidArgumentErr(s3err.InvalidArgVersionId, *v)
	}
	return nil
}

// span works out the byte range to serve: (start, length, Content-Range).
func span(size int64, rng *string, partNumber *int32) (int64, int64, *string, error) {
	if partNumber != nil {
		// objects are not split into parts once complete: part 1 is the whole object
		if *partNumber != 1 {
			return 0, 0, nil, s3err.GetInvalidPartNumberRangeErr(1, *partNumber)
		}
		if size == 0 {
			return 0, 0, nil, nil
		}
		cr := fmt.Sprintf("bytes 0-%d/%d", size-1, size)
		return 0, size, &cr, nil
	}
	start, length, valid, err := backend.ParseObjectRange(size, deref(rng))
	if err != nil {
		return 0, 0, nil, err
	}
	if !valid {
		return 0, size, nil, nil
	}
	cr := fmt.Sprintf("bytes %d-%d/%d", start, start+length-1, size)
	return start, length, &cr, nil
}

func tagCount(o *objInfo) *int32 {
	tg := o.Headers["x-amz-tagging"]
	if tg == "" {
		return nil
	}
	tags, err := backend.ParseObjectTags(tg)
	if err != nil || len(tags) == 0 {
		return nil
	}
	return i32(int32(len(tags)))
}

func (t *tapeGW) HeadObject(ctx context.Context, in *s3.HeadObjectInput) (*s3.HeadObjectOutput, error) {
	if backend.HasSSEC(in.SSECustomerAlgorithm, in.SSECustomerKey, in.SSECustomerKeyMD5) {
		return nil, s3err.GetAPIError(s3err.ErrNotImplemented)
	}
	if err := noVersion(in.VersionId); err != nil {
		return nil, err
	}
	o, err := t.head(ctx, deref(in.Bucket), deref(in.Key))
	if err != nil {
		return nil, err
	}
	etag := o.etag()
	mod := o.modTime()
	if err := backend.EvaluatePreconditions(etag, mod, backend.PreConditions{
		IfMatch: in.IfMatch, IfNoneMatch: in.IfNoneMatch,
		IfModSince: in.IfModifiedSince, IfUnmodeSince: in.IfUnmodifiedSince,
	}); err != nil {
		return &s3.HeadObjectOutput{ETag: &etag, LastModified: &mod}, err
	}
	_, length, cr, err := span(o.Size, in.Range, in.PartNumber)
	if err != nil {
		return nil, err
	}
	out := &s3.HeadObjectOutput{
		AcceptRanges: strPtr("bytes"), ContentLength: &length, ContentRange: cr,
		ContentType: o.header("content-type"), ContentEncoding: o.header("content-encoding"),
		ContentDisposition: o.header("content-disposition"), ContentLanguage: o.header("content-language"),
		CacheControl: o.header("cache-control"), ExpiresString: o.header("expires"),
		WebsiteRedirectLocation: o.header("x-amz-website-redirect-location"),
		ETag:                    &etag, LastModified: &mod, Metadata: o.Meta, StorageClass: types.StorageClassStandard,
		TagCount: tagCount(o),
	}
	if in.PartNumber != nil {
		out.PartsCount = i32(1)
	}
	if !o.Cached {
		// on tape only: a GET waits for the recall; RestoreObject starts it ahead of time
		out.Restore = strPtr(`ongoing-request="false"`)
	}
	if in.ChecksumMode == types.ChecksumModeEnabled && cr == nil {
		cs := checksumFields(types.ChecksumAlgorithm(o.Headers["x-amz-checksum-algorithm"]), o.Headers["x-amz-checksum-value"])
		out.ChecksumCRC32, out.ChecksumCRC32C, out.ChecksumSHA1, out.ChecksumSHA256 = cs.crc32, cs.crc32c, cs.sha1, cs.sha256
		out.ChecksumCRC64NVME, out.ChecksumSHA512, out.ChecksumMD5 = cs.crc64, cs.sha512, cs.md5
		out.ChecksumXXHASH64, out.ChecksumXXHASH3, out.ChecksumXXHASH128 = cs.xx64, cs.xx3, cs.xx128
		if o.Headers["x-amz-checksum-value"] != "" {
			out.ChecksumType = types.ChecksumTypeFullObject
		}
	}
	return out, nil
}

// sectionFile streams [start, start+length) of an open file and closes it at the end.
type sectionFile struct {
	*io.SectionReader
	f *os.File
}

func (s *sectionFile) Close() error { return s.f.Close() }

func (t *tapeGW) GetObject(ctx context.Context, in *s3.GetObjectInput) (*s3.GetObjectOutput, error) {
	if backend.HasSSEC(in.SSECustomerAlgorithm, in.SSECustomerKey, in.SSECustomerKeyMD5) {
		return nil, s3err.GetAPIError(s3err.ErrNotImplemented)
	}
	if err := noVersion(in.VersionId); err != nil {
		return nil, err
	}
	bucket, key := deref(in.Bucket), deref(in.Key)

	// Preconditions and the range are checked against the catalog first, so a request
	// that would fail does not trigger a tape recall.
	o, err := t.head(ctx, bucket, key)
	if err != nil {
		return nil, err
	}
	etag, mod := o.etag(), o.modTime()
	if err := backend.EvaluatePreconditions(etag, mod, backend.PreConditions{
		IfMatch: in.IfMatch, IfNoneMatch: in.IfNoneMatch,
		IfModSince: in.IfModifiedSince, IfUnmodeSince: in.IfUnmodifiedSince,
	}); err != nil {
		return &s3.GetObjectOutput{ETag: &etag, LastModified: &mod, Metadata: o.Meta}, err
	}
	if _, _, _, err := span(o.Size, in.Range, in.PartNumber); err != nil {
		return nil, err
	}

	// object/open blocks until the object is in the disk cache (recall from tape if needed)
	var f *os.File
	for attempt := 0; ; attempt++ {
		var oo objInfo
		if err := t.api.call(ctx, "object/open", map[string]any{"bucket": bucket, "key": key}, &oo); err != nil {
			return nil, s3Error(err, errCtx{bucket: bucket})
		}
		f, err = os.Open(oo.Path)
		if err == nil {
			o = &oo
			break
		}
		if !errors.Is(err, os.ErrNotExist) || attempt >= 3 {
			return nil, fmt.Errorf("open cached object: %w", err)
		}
		// evicted or replaced between the answer and the open: ask again
	}
	st, err := f.Stat()
	if err != nil || st.Size() != o.Size {
		f.Close()
		return nil, fmt.Errorf("cached object %s/%s has an unexpected size", bucket, key)
	}
	etag, mod = o.etag(), o.modTime()
	start, length, cr, err := span(o.Size, in.Range, in.PartNumber)
	if err != nil {
		f.Close()
		return nil, err
	}
	out := &s3.GetObjectOutput{
		AcceptRanges: strPtr("bytes"), ContentLength: &length, ContentRange: cr,
		ContentType: o.header("content-type"), ContentEncoding: o.header("content-encoding"),
		ContentDisposition: o.header("content-disposition"), ContentLanguage: o.header("content-language"),
		CacheControl: o.header("cache-control"), ExpiresString: o.header("expires"),
		WebsiteRedirectLocation: o.header("x-amz-website-redirect-location"),
		ETag:                    &etag, LastModified: &mod, Metadata: o.Meta, StorageClass: types.StorageClassStandard,
		TagCount: tagCount(o),
		Body:     &sectionFile{SectionReader: io.NewSectionReader(f, start, length), f: f},
	}
	if in.PartNumber != nil {
		out.PartsCount = i32(1)
	}
	if in.ChecksumMode == types.ChecksumModeEnabled && cr == nil {
		cs := checksumFields(types.ChecksumAlgorithm(o.Headers["x-amz-checksum-algorithm"]), o.Headers["x-amz-checksum-value"])
		out.ChecksumCRC32, out.ChecksumCRC32C, out.ChecksumSHA1, out.ChecksumSHA256 = cs.crc32, cs.crc32c, cs.sha1, cs.sha256
		out.ChecksumCRC64NVME, out.ChecksumSHA512, out.ChecksumMD5 = cs.crc64, cs.sha512, cs.md5
		out.ChecksumXXHASH64, out.ChecksumXXHASH3, out.ChecksumXXHASH128 = cs.xx64, cs.xx3, cs.xx128
		if o.Headers["x-amz-checksum-value"] != "" {
			out.ChecksumType = types.ChecksumTypeFullObject
		}
	}
	return out, nil
}

func (t *tapeGW) GetObjectAttributes(ctx context.Context, in *s3.GetObjectAttributesInput) (s3response.GetObjectAttributesResponse, error) {
	if err := noVersion(in.VersionId); err != nil {
		return s3response.GetObjectAttributesResponse{}, err
	}
	o, err := t.head(ctx, deref(in.Bucket), deref(in.Key))
	if err != nil {
		return s3response.GetObjectAttributesResponse{}, err
	}
	etag := strings.Trim(o.ETag, `"`)
	mod := o.modTime()
	res := s3response.GetObjectAttributesResponse{
		ETag: &etag, ObjectSize: i64(o.Size), StorageClass: types.StorageClassStandard, LastModified: &mod,
	}
	if v := o.Headers["x-amz-checksum-value"]; v != "" {
		cs := checksumFields(types.ChecksumAlgorithm(o.Headers["x-amz-checksum-algorithm"]), v)
		res.Checksum = &types.Checksum{
			ChecksumCRC32: cs.crc32, ChecksumCRC32C: cs.crc32c, ChecksumSHA1: cs.sha1, ChecksumSHA256: cs.sha256,
			ChecksumCRC64NVME: cs.crc64, ChecksumType: types.ChecksumTypeFullObject,
		}
	}
	return res, nil
}

func (t *tapeGW) GetObjectTagging(ctx context.Context, bucket, object, versionID string) (map[string]string, error) {
	if err := noVersion(&versionID); err != nil {
		return nil, err
	}
	o, err := t.head(ctx, bucket, object)
	if err != nil {
		return nil, err
	}
	if o.Headers["x-amz-tagging"] == "" {
		return map[string]string{}, nil
	}
	return backend.ParseObjectTags(o.Headers["x-amz-tagging"])
}

func (t *tapeGW) DeleteObject(ctx context.Context, in *s3.DeleteObjectInput) (*s3.DeleteObjectOutput, error) {
	if err := noVersion(in.VersionId); err != nil {
		return nil, err
	}
	bucket := deref(in.Bucket)
	if in.IfMatch != nil || in.IfMatchLastModifiedTime != nil || in.IfMatchSize != nil {
		o, err := t.head(ctx, bucket, deref(in.Key))
		if err != nil {
			if errors.Is(err, s3err.GetAPIError(s3err.ErrNoSuchKey)) {
				return &s3.DeleteObjectOutput{}, nil
			}
			return nil, err
		}
		if err := backend.EvaluateObjectDeletePreconditions(o.etag(), o.modTime(), o.Size,
			backend.ObjectDeletePreconditions{IfMatch: in.IfMatch, IfMatchLastModTime: in.IfMatchLastModifiedTime,
				IfMatchSize: in.IfMatchSize}); err != nil {
			return nil, err
		}
	}
	if err := t.api.call(ctx, "object/delete", map[string]any{"bucket": bucket, "key": deref(in.Key)}, nil); err != nil {
		return nil, s3Error(err, errCtx{bucket: bucket})
	}
	return &s3.DeleteObjectOutput{}, nil
}

func (t *tapeGW) DeleteObjects(ctx context.Context, in *s3.DeleteObjectsInput) (s3response.DeleteResult, error) {
	bucket := deref(in.Bucket)
	res := s3response.DeleteResult{}
	if in.Delete == nil {
		return res, s3err.GetAPIError(s3err.ErrMalformedXML)
	}
	keys := make([]string, 0, len(in.Delete.Objects))
	for _, ob := range in.Delete.Objects {
		k := deref(ob.Key)
		if v := deref(ob.VersionId); v != "" && v != "null" {
			res.Error = append(res.Error, types.Error{Key: ob.Key, VersionId: ob.VersionId,
				Code: strPtr("NoSuchVersion"), Message: strPtr("versioning is not supported")})
			continue
		}
		keys = append(keys, k)
	}
	if len(keys) > 0 {
		if err := t.api.call(ctx, "objects/delete", map[string]any{"bucket": bucket, "keys": keys}, nil); err != nil {
			return s3response.DeleteResult{}, s3Error(err, errCtx{bucket: bucket})
		}
	}
	if in.Delete.Quiet == nil || !*in.Delete.Quiet {
		for _, k := range keys {
			res.Deleted = append(res.Deleted, types.DeletedObject{Key: strPtr(k)})
		}
	}
	return res, nil
}

// RestoreObject stages a tape-only object into the disk cache ahead of the GET, so a
// client can request many objects at once and each cartridge is mounted only once.
func (t *tapeGW) RestoreObject(ctx context.Context, in *s3.RestoreObjectInput) error {
	bucket := deref(in.Bucket)
	if err := noVersion(in.VersionId); err != nil {
		return err
	}
	if err := t.api.call(ctx, "object/restore", map[string]any{"bucket": bucket, "key": deref(in.Key)}, nil); err != nil {
		return s3Error(err, errCtx{bucket: bucket})
	}
	return nil
}

// ----------------------------------------------------------------------------- listing

type listPage struct {
	Contents []struct {
		Key   string  `json:"key"`
		Size  int64   `json:"size"`
		ETag  string  `json:"etag"`
		Mtime float64 `json:"mtime"`
	} `json:"contents"`
	Prefixes  []string `json:"prefixes"`
	Truncated bool     `json:"truncated"`
	Next      string   `json:"next"`
}

func (t *tapeGW) list(ctx context.Context, bucket, prefix, delim, after string, maxKeys int32) (*listPage, []s3response.Object, []types.CommonPrefix, error) {
	var page listPage
	err := t.api.call(ctx, "list", map[string]any{"bucket": bucket, "prefix": prefix, "delimiter": delim,
		"after": after, "max_keys": maxKeys}, &page)
	if err != nil {
		return nil, nil, nil, s3Error(err, errCtx{bucket: bucket})
	}
	objs := make([]s3response.Object, 0, len(page.Contents))
	for _, c := range page.Contents {
		key, etag, size, mod := c.Key, `"`+c.ETag+`"`, c.Size, unixTime(c.Mtime)
		objs = append(objs, s3response.Object{Key: &key, ETag: &etag, Size: &size, LastModified: &mod,
			StorageClass: types.ObjectStorageClassStandard})
	}
	cps := make([]types.CommonPrefix, 0, len(page.Prefixes))
	for _, p := range page.Prefixes {
		cps = append(cps, types.CommonPrefix{Prefix: strPtr(p)})
	}
	return &page, objs, cps, nil
}

func maxKeysOf(v *int32) int32 {
	if v == nil {
		return 1000
	}
	return *v
}

func (t *tapeGW) ListObjects(ctx context.Context, in *s3.ListObjectsInput) (s3response.ListObjectsResult, error) {
	bucket, prefix, delim, marker := deref(in.Bucket), deref(in.Prefix), deref(in.Delimiter), deref(in.Marker)
	maxKeys := maxKeysOf(in.MaxKeys)
	page, objs, cps, err := t.list(ctx, bucket, prefix, delim, marker, maxKeys)
	if err != nil {
		return s3response.ListObjectsResult{}, err
	}
	return s3response.ListObjectsResult{
		Name: &bucket, Prefix: &prefix, Marker: &marker, MaxKeys: &maxKeys, Delimiter: strPtr(delim),
		IsTruncated: bptr(page.Truncated), NextMarker: strPtr(page.Next), Contents: objs, CommonPrefixes: cps,
	}, nil
}

func (t *tapeGW) ListObjectsV2(ctx context.Context, in *s3.ListObjectsV2Input) (s3response.ListObjectsV2Result, error) {
	bucket, prefix, delim := deref(in.Bucket), deref(in.Prefix), deref(in.Delimiter)
	after := deref(in.StartAfter)
	if in.ContinuationToken != nil && *in.ContinuationToken > after {
		after = *in.ContinuationToken
	}
	maxKeys := maxKeysOf(in.MaxKeys)
	page, objs, cps, err := t.list(ctx, bucket, prefix, delim, after, maxKeys)
	if err != nil {
		return s3response.ListObjectsV2Result{}, err
	}
	count := int32(len(objs) + len(cps))
	return s3response.ListObjectsV2Result{
		Name: &bucket, Prefix: &prefix, StartAfter: in.StartAfter, ContinuationToken: in.ContinuationToken,
		NextContinuationToken: strPtr(page.Next), KeyCount: &count, MaxKeys: &maxKeys, Delimiter: strPtr(delim),
		IsTruncated: bptr(page.Truncated), Contents: objs, CommonPrefixes: cps,
	}, nil
}

// ----------------------------------------------------------------------------- multipart

type uploadInfo struct {
	UploadID string            `json:"upload_id"`
	Bucket   string            `json:"bucket"`
	Key      string            `json:"key"`
	Created  float64           `json:"created"`
	Headers  map[string]string `json:"headers"`
	Meta     map[string]string `json:"meta"`
	Dir      string            `json:"dir"`
}

func (t *tapeGW) upload(ctx context.Context, bucket, key, uploadID string) (*uploadInfo, error) {
	var u uploadInfo
	if err := t.api.call(ctx, "mpu/get", map[string]any{"upload_id": uploadID, "bucket": bucket, "key": key}, &u); err != nil {
		return nil, s3Error(err, errCtx{bucket: bucket, uploadID: uploadID})
	}
	return &u, nil
}

func (t *tapeGW) ValidateUploadID(uploadID string) error {
	if len(uploadID) != 32 {
		return s3err.GetNoSuchUploadErr(uploadID)
	}
	if _, err := hex.DecodeString(uploadID); err != nil {
		return s3err.GetNoSuchUploadErr(uploadID)
	}
	return nil
}

func (t *tapeGW) CreateMultipartUpload(ctx context.Context, in s3response.CreateMultipartUploadInput) (s3response.InitiateMultipartUploadResult, error) {
	bucket, key := deref(in.Bucket), deref(in.Key)
	if backend.HasSSEC(in.SSECustomerAlgorithm, in.SSECustomerKey, in.SSECustomerKeyMD5) ||
		in.ObjectLockMode != "" || in.ObjectLockLegalHoldStatus == types.ObjectLockLegalHoldStatusOn {
		return s3response.InitiateMultipartUploadResult{}, s3err.GetAPIError(s3err.ErrNotImplemented)
	}
	hdr := storedHeaders(in.ContentType, in.ContentEncoding, in.ContentDisposition, in.ContentLanguage,
		in.CacheControl, in.Expires)
	if in.Tagging != nil && *in.Tagging != "" {
		hdr["x-amz-tagging"] = *in.Tagging
	}
	if in.WebsiteRedirectLocation != nil && *in.WebsiteRedirectLocation != "" {
		hdr["x-amz-website-redirect-location"] = *in.WebsiteRedirectLocation
	}
	var out struct {
		UploadID string `json:"upload_id"`
	}
	if err := t.api.call(ctx, "mpu/create", map[string]any{"bucket": bucket, "key": key, "headers": hdr,
		"meta": lowerMeta(in.Metadata)}, &out); err != nil {
		return s3response.InitiateMultipartUploadResult{}, s3Error(err, errCtx{bucket: bucket})
	}
	return s3response.InitiateMultipartUploadResult{Bucket: bucket, Key: key, UploadId: out.UploadID}, nil
}

func (t *tapeGW) UploadPart(ctx context.Context, in *s3.UploadPartInput) (*s3.UploadPartOutput, error) {
	bucket, key, uploadID := deref(in.Bucket), deref(in.Key), deref(in.UploadId)
	if backend.HasSSEC(in.SSECustomerAlgorithm, in.SSECustomerKey, in.SSECustomerKeyMD5) {
		return nil, s3err.GetAPIError(s3err.ErrNotImplemented)
	}
	if in.PartNumber == nil || *in.PartNumber < 1 {
		return nil, s3err.GetInvalidArgumentErr(s3err.InvalidArgPartNumber, "")
	}
	var size int64
	if in.ContentLength != nil {
		size = *in.ContentLength
	}
	ec := errCtx{bucket: bucket, uploadID: uploadID, size: size, maxSize: t.maxObject}
	var adm struct {
		Dir string `json:"dir"`
	}
	if err := t.api.call(ctx, "mpu/admit", map[string]any{"upload_id": uploadID, "bucket": bucket, "key": key,
		"size": size}, &adm); err != nil {
		return nil, s3Error(err, ec)
	}
	n := *in.PartNumber
	tmp := filepath.Join(adm.Dir, fmt.Sprintf("%d.tmp.%d", n, time.Now().UnixNano()))
	want := requestedChecksum(in.ChecksumAlgorithm, in.ChecksumCRC32, in.ChecksumCRC32C, in.ChecksumSHA1,
		in.ChecksumSHA256, in.ChecksumCRC64NVME, in.ChecksumSHA512, in.ChecksumMD5, in.ChecksumXXHASH64,
		in.ChecksumXXHASH3, in.ChecksumXXHASH128)
	_, md5hex, got, err := t.receive(tmp, in.Body, want, t.maxObject)
	if err != nil {
		return nil, err
	}
	// the .md5 sidecar is written first: a .part without it is never listed or completed
	if err := os.WriteFile(filepath.Join(adm.Dir, fmt.Sprintf("%d.md5", n)), []byte(md5hex), 0o640); err != nil {
		os.Remove(tmp)
		return nil, fmt.Errorf("write part etag: %w", err)
	}
	if err := os.Rename(tmp, filepath.Join(adm.Dir, fmt.Sprintf("%d.part", n))); err != nil {
		os.Remove(tmp)
		return nil, fmt.Errorf("install part: %w", err)
	}
	etag := `"` + md5hex + `"`
	cs := checksumFields(got.algo, got.value)
	return &s3.UploadPartOutput{
		ETag: &etag, ChecksumCRC32: cs.crc32, ChecksumCRC32C: cs.crc32c, ChecksumSHA1: cs.sha1,
		ChecksumSHA256: cs.sha256, ChecksumCRC64NVME: cs.crc64, ChecksumSHA512: cs.sha512, ChecksumMD5: cs.md5,
		ChecksumXXHASH64: cs.xx64, ChecksumXXHASH3: cs.xx3, ChecksumXXHASH128: cs.xx128,
	}, nil
}

type partFile struct {
	n    int32
	size int64
	etag string
	mod  time.Time
}

// parts lists the uploaded parts of a multipart upload from its directory.
func parts(dir string) ([]partFile, error) {
	ents, err := os.ReadDir(dir)
	if err != nil {
		return nil, err
	}
	var out []partFile
	for _, e := range ents {
		name := e.Name()
		if !strings.HasSuffix(name, ".part") {
			continue
		}
		n, err := strconv.Atoi(strings.TrimSuffix(name, ".part"))
		if err != nil {
			continue
		}
		st, err := e.Info()
		if err != nil {
			continue
		}
		sum, err := os.ReadFile(filepath.Join(dir, fmt.Sprintf("%d.md5", n)))
		if err != nil {
			continue
		}
		out = append(out, partFile{n: int32(n), size: st.Size(), etag: strings.TrimSpace(string(sum)), mod: st.ModTime()})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].n < out[j].n })
	return out, nil
}

func (t *tapeGW) ListParts(ctx context.Context, in *s3.ListPartsInput) (s3response.ListPartsResult, error) {
	bucket, key, uploadID := deref(in.Bucket), deref(in.Key), deref(in.UploadId)
	u, err := t.upload(ctx, bucket, key, uploadID)
	if err != nil {
		return s3response.ListPartsResult{}, err
	}
	all, err := parts(u.Dir)
	if err != nil {
		return s3response.ListPartsResult{}, fmt.Errorf("list parts: %w", err)
	}
	marker := 0
	if in.PartNumberMarker != nil && *in.PartNumberMarker != "" {
		marker, _ = strconv.Atoi(*in.PartNumberMarker) // validated by the gateway
	}
	maxP := int32(1000)
	if in.MaxParts != nil {
		maxP = *in.MaxParts
	}
	res := s3response.ListPartsResult{Bucket: bucket, Key: key, UploadID: uploadID, PartNumberMarker: marker,
		MaxParts: int(maxP), StorageClass: types.StorageClassStandard}
	for _, p := range all {
		if int(p.n) <= marker {
			continue
		}
		if int32(len(res.Parts)) >= maxP {
			res.IsTruncated = true
			break
		}
		res.Parts = append(res.Parts, s3response.Part{PartNumber: int(p.n), ETag: `"` + p.etag + `"`,
			Size: p.size, LastModified: p.mod})
		res.NextPartNumberMarker = int(p.n)
	}
	return res, nil
}

func (t *tapeGW) ListMultipartUploads(ctx context.Context, in *s3.ListMultipartUploadsInput) (s3response.ListMultipartUploadsResult, error) {
	bucket, prefix := deref(in.Bucket), deref(in.Prefix)
	var out struct {
		Uploads []struct {
			UploadID string  `json:"upload_id"`
			Key      string  `json:"key"`
			Created  float64 `json:"created"`
		} `json:"uploads"`
	}
	if err := t.api.call(ctx, "mpu/list", map[string]any{"bucket": bucket}, &out); err != nil {
		return s3response.ListMultipartUploadsResult{}, s3Error(err, errCtx{bucket: bucket})
	}
	maxU := int32(1000)
	if in.MaxUploads != nil {
		maxU = *in.MaxUploads
	}
	keyMarker, idMarker := deref(in.KeyMarker), deref(in.UploadIdMarker)
	res := s3response.ListMultipartUploadsResult{Bucket: bucket, Prefix: prefix, KeyMarker: keyMarker,
		UploadIDMarker: idMarker, MaxUploads: int(maxU), Delimiter: deref(in.Delimiter)}
	for _, u := range out.Uploads {
		if prefix != "" && !strings.HasPrefix(u.Key, prefix) {
			continue
		}
		if keyMarker != "" && (u.Key < keyMarker || (u.Key == keyMarker && (idMarker == "" || u.UploadID <= idMarker))) {
			continue
		}
		if int32(len(res.Uploads)) >= maxU {
			res.IsTruncated = true
			break
		}
		res.Uploads = append(res.Uploads, s3response.Upload{Key: u.Key, UploadID: u.UploadID,
			Initiated: unixTime(u.Created), StorageClass: types.StorageClassStandard})
		res.NextKeyMarker, res.NextUploadIDMarker = u.Key, u.UploadID
	}
	if !res.IsTruncated {
		res.NextKeyMarker, res.NextUploadIDMarker = "", ""
	}
	return res, nil
}

func (t *tapeGW) AbortMultipartUpload(ctx context.Context, in *s3.AbortMultipartUploadInput) error {
	bucket, uploadID := deref(in.Bucket), deref(in.UploadId)
	if err := t.api.call(ctx, "mpu/abort", map[string]any{"upload_id": uploadID, "bucket": bucket,
		"key": deref(in.Key)}, nil); err != nil {
		return s3Error(err, errCtx{bucket: bucket, uploadID: uploadID})
	}
	return nil
}

func (t *tapeGW) CompleteMultipartUpload(ctx context.Context, in *s3.CompleteMultipartUploadInput) (s3response.CompleteMultipartUploadResult, string, error) {
	bucket, key, uploadID := deref(in.Bucket), deref(in.Key), deref(in.UploadId)
	u, err := t.upload(ctx, bucket, key, uploadID)
	if err != nil {
		return s3response.CompleteMultipartUploadResult{}, "", err
	}
	if in.MultipartUpload == nil || len(in.MultipartUpload.Parts) == 0 {
		return s3response.CompleteMultipartUploadResult{}, "", s3err.GetAPIError(s3err.ErrMalformedXML)
	}
	have, err := parts(u.Dir)
	if err != nil {
		return s3response.CompleteMultipartUploadResult{}, "", fmt.Errorf("list parts: %w", err)
	}
	byNum := make(map[int32]partFile, len(have))
	for _, p := range have {
		byNum[p.n] = p
	}
	// check the list here too, so the errors name the part that is wrong
	list := make([]map[string]any, 0, len(in.MultipartUpload.Parts))
	var last int32
	var total int64
	for i, cp := range in.MultipartUpload.Parts {
		if cp.PartNumber == nil {
			return s3response.CompleteMultipartUploadResult{}, "", s3err.GetAPIError(s3err.ErrMalformedXML)
		}
		n := *cp.PartNumber
		if n <= last {
			return s3response.CompleteMultipartUploadResult{}, "", s3err.GetInvalidPartOrderErr(uploadID)
		}
		last = n
		p, ok := byNum[n]
		want := strings.Trim(deref(cp.ETag), `"`)
		if !ok || (want != "" && want != p.etag) {
			return s3response.CompleteMultipartUploadResult{}, "", s3err.GetInvalidPartErr(uploadID, n, deref(cp.ETag))
		}
		if i < len(in.MultipartUpload.Parts)-1 && p.size < minPartSize {
			return s3response.CompleteMultipartUploadResult{}, "", s3err.GetEntityTooSmallErr(p.size, minPartSize)
		}
		total += p.size
		list = append(list, map[string]any{"n": n, "etag": p.etag})
	}
	if in.MpuObjectSize != nil && *in.MpuObjectSize != total {
		return s3response.CompleteMultipartUploadResult{}, "", s3err.GetIncorrectMpObjectSizeErr(total, *in.MpuObjectSize)
	}
	args := map[string]any{"upload_id": uploadID, "bucket": bucket, "key": key, "parts": list}
	if in.IfMatch != nil {
		args["if_match"] = *in.IfMatch
	}
	if in.IfNoneMatch != nil {
		args["if_none_match"] = *in.IfNoneMatch
	}
	var out struct {
		ETag string `json:"etag"`
	}
	if err := t.api.call(ctx, "mpu/complete", args, &out); err != nil {
		return s3response.CompleteMultipartUploadResult{}, "", s3Error(err, errCtx{bucket: bucket, uploadID: uploadID,
			size: total, maxSize: t.maxObject})
	}
	etag := `"` + out.ETag + `"`
	return s3response.CompleteMultipartUploadResult{Bucket: &bucket, Key: &key, ETag: &etag}, "", nil
}

func main() {}
