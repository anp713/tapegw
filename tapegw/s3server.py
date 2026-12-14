"""S3-compatible HTTP front end (path-style, optional virtual-hosted-style).

Supported: ListBuckets, Create/Head/DeleteBucket, GetBucketLocation, ListObjects (v1+v2),
Put/Get/Head/DeleteObject (Range, If-Match/If-None-Match), DeleteObjects, multipart upload,
RestoreObject (used here as a "prefetch from tape" hint). Not supported: versioning, ACLs,
tagging, CopyObject, lifecycle, SSE.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import ssl
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, Iterator, Optional, Tuple
from urllib.parse import parse_qsl, quote_plus, unquote
from xml.sax.saxutils import escape

from .gateway import Gateway
from .s3auth import AuthError, verify_request

from . import logs

log = logging.getLogger("tapegw.s3")

BUF = 1 << 20
NS = "http://s3.amazonaws.com/doc/2006-03-01/"
STORED_HEADERS = ("content-type", "content-encoding", "content-disposition",
                  "cache-control", "content-language", "expires")
BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
SKIP_SUBRESOURCES = {"acl", "tagging", "policy", "versioning", "lifecycle", "cors", "website", "versions",
                     "encryption", "logging", "notification", "replication", "object-lock", "retention",
                     "legal-hold", "accelerate", "analytics", "inventory", "metrics", "ownershipControls",
                     "publicAccessBlock", "requestPayment", "select", "torrent", "attributes"}


class S3Error(Exception):
    def __init__(self, status: int, code: str, message: str, headers: Optional[dict] = None):
        super().__init__(message)
        self.status, self.code, self.message, self.headers = status, code, message, headers or {}


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + ".000Z"


def httpdate(ts: float) -> str:
    return formatdate(ts, usegmt=True)


def tag(name: str, value) -> str:
    return f"<{name}>{escape(str(value))}</{name}>"


def xml_doc(root: str, inner: str) -> bytes:
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<{root} xmlns="{NS}">{inner}</{root}>'.encode()


def parse_xml(data: bytes) -> ET.Element:
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        raise S3Error(400, "MalformedXML", "The XML you provided was not well-formed")
    for el in root.iter():
        el.tag = el.tag.split("}")[-1]
    return root


class _Stream:
    """Length-limited reader over the request body."""

    def __init__(self, rfile, length: int):
        self.rfile, self.left = rfile, length

    def read(self, n: int) -> bytes:
        if self.left <= 0:
            return b""
        data = self.rfile.read(min(n, self.left))
        if not data:
            raise S3Error(400, "IncompleteBody", "You did not provide the number of bytes specified")
        self.left -= len(data)
        return data

    def read_exact(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            out += self.read(n - len(out))
        return out

    def readline(self, limit: int = 8192) -> bytes:
        if self.left <= 0:
            return b""
        line = self.rfile.readline(min(limit, self.left))
        if not line:
            raise S3Error(400, "IncompleteBody", "connection closed mid-body")
        self.left -= len(line)
        return line


def parse_range(header: str, size: int) -> Optional[Tuple[int, int]]:
    """Single byte range -> (start, end inclusive). None = serve everything."""
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not m or (m.group(1) == "" and m.group(2) == ""):
        return None
    if m.group(1) == "":                       # suffix range: last N bytes
        n = int(m.group(2))
        if n == 0:
            raise S3Error(416, "InvalidRange", "The requested range is not satisfiable")
        return max(0, size - n), size - 1
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else size - 1
    if start >= size or end < start:
        raise S3Error(416, "InvalidRange", "The requested range is not satisfiable")
    return start, min(end, size - 1)


class S3Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "tapegw"

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)

    def log_request(self, code="-", size="-"):
        """One line per request in s3-access.log: time client "METHOD path" status request-id."""
        if self.server.gw.cfg.s3_access_log:
            logs.s3_access('%s %s "%s %s" %s %s' % (
                time.strftime("[%d/%b/%Y:%H:%M:%S %z]"), self.client_address[0], self.command,
                self.path.partition("?")[0], getattr(code, "value", code), getattr(self, "request_id", "-")))

    # -------------------------------------------------------------------------- dispatch
    def do_GET(self): self._dispatch("GET")
    def do_HEAD(self): self._dispatch("HEAD")
    def do_PUT(self): self._dispatch("PUT")
    def do_POST(self): self._dispatch("POST")
    def do_DELETE(self): self._dispatch("DELETE")

    def _dispatch(self, method: str):
        self.gw: Gateway = self.server.gw
        self.cfg = self.gw.cfg
        self.method = method
        self.request_id = uuid.uuid4().hex[:16].upper()
        self.hdrs: Dict[str, str] = {}
        for k, v in self.headers.items():
            k = k.lower()
            self.hdrs[k] = f"{self.hdrs[k]},{v}" if k in self.hdrs else v
        path, _, qs = self.path.partition("?")
        self.query = dict(parse_qsl(qs, keep_blank_values=True))
        self.resource = path
        try:
            if self.cfg.secret_key:
                self.payload_hash = verify_request(self.cfg.access_key, self.cfg.secret_key, method, self.path,
                                                   self.hdrs, max_skew=self.cfg.max_clock_skew_s)
            else:
                self.payload_hash = self.hdrs.get("x-amz-content-sha256")
            bucket, key = self._split(path)
            self._route(bucket, key)
        except AuthError as e:
            self._error(e.status, e.code, e.message)
        except S3Error as e:
            self._error(e.status, e.code, e.message, e.headers)
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
            self.close_connection = True
        except Exception:
            log.exception("unhandled error for %s %s", method, self.path)
            self._error(500, "InternalError", "We encountered an internal error. Please try again.")

    def _split(self, path: str) -> Tuple[str, str]:
        host = self.hdrs.get("host", "").split(":")[0]
        bd = self.cfg.base_domain
        if bd and host.endswith("." + bd):
            return host[: -len(bd) - 1], unquote(path.lstrip("/"))
        bucket, _, key = unquote(path).lstrip("/").partition("/")
        return bucket, key

    # -------------------------------------------------------------------------- responses
    def _send(self, status: int, body: bytes = b"", headers: Optional[dict] = None,
              content_type: Optional[str] = "application/xml"):
        headers = dict(headers or {})
        self.send_response(status)
        self.send_header("x-amz-request-id", self.request_id)
        if body and content_type:
            self.send_header("Content-Type", content_type)
        if "Content-Length" not in headers:
            self.send_header("Content-Length", str(len(body)))
        for k, v in headers.items():
            self.send_header(k, str(v))
        if self.method in ("PUT", "POST") and status >= 400:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        if body and self.method != "HEAD":
            self.wfile.write(body)

    def _error(self, status: int, code: str, message: str, headers: Optional[dict] = None):
        body = (f'<?xml version="1.0" encoding="UTF-8"?>\n<Error>{tag("Code", code)}{tag("Message", message)}'
                f'{tag("Resource", self.resource)}{tag("RequestId", self.request_id)}</Error>').encode()
        try:
            self._send(status, body, headers)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        if self.method in ("PUT", "POST"):
            self.close_connection = True

    # -------------------------------------------------------------------------- body reading
    def _body_iter(self) -> Iterator[bytes]:
        te = self.hdrs.get("transfer-encoding", "").lower()
        sha = self.payload_hash or ""
        aws_chunked = sha.startswith("STREAMING-") or "aws-chunked" in self.hdrs.get("content-encoding", "")
        if "chunked" in te and not aws_chunked:
            yield from self._http_chunked()
            return
        length = int(self.hdrs.get("content-length", "0") or 0)
        st = _Stream(self.rfile, length)
        if aws_chunked:
            yield from self._aws_chunked(st)
        else:
            while st.left > 0:
                yield st.read(BUF)

    def _http_chunked(self) -> Iterator[bytes]:
        f = self.rfile
        while True:
            line = f.readline(8192).strip()
            if not line:
                raise S3Error(400, "IncompleteBody", "bad chunked encoding")
            size = int(line.split(b";")[0], 16)
            if size == 0:
                while f.readline(8192) not in (b"\r\n", b"\n", b""):
                    pass
                return
            left = size
            while left:
                d = f.read(min(BUF, left))
                if not d:
                    raise S3Error(400, "IncompleteBody", "connection closed mid-body")
                left -= len(d)
                yield d
            f.read(2)

    def _aws_chunked(self, st: _Stream) -> Iterator[bytes]:
        while True:
            line = st.readline().strip()
            if not line:
                raise S3Error(400, "IncompleteBody", "bad aws-chunked encoding")
            try:
                size = int(line.split(b";")[0], 16)
            except ValueError:
                raise S3Error(400, "InvalidRequest", "bad aws-chunked chunk header")
            if size == 0:
                while st.readline() not in (b"\r\n", b"\n", b""):   # trailers, then blank line
                    pass
                return
            left = size
            while left:
                d = st.read(min(BUF, left))
                left -= len(d)
                yield d
            st.read_exact(2)

    def _receive(self, dst: str, max_bytes: int) -> Tuple[int, str, str]:
        """Stream the body to dst. Returns (size, md5 hex, md5 raw-b64)."""
        md5 = hashlib.md5()
        want = self.payload_hash if (self.payload_hash and re.fullmatch(r"[0-9a-f]{64}", self.payload_hash)) else None
        sha = hashlib.sha256() if want else None
        size = 0
        try:
            with open(dst, "wb") as f:
                for chunk in self._body_iter():
                    size += len(chunk)
                    if size > max_bytes:
                        raise S3Error(400, "EntityTooLarge", "Your proposed upload exceeds the maximum allowed size")
                    f.write(chunk)
                    md5.update(chunk)
                    if sha:
                        sha.update(chunk)
            decoded = self.hdrs.get("x-amz-decoded-content-length")
            if decoded is not None and int(decoded) != size:
                raise S3Error(400, "IncompleteBody", "decoded length does not match x-amz-decoded-content-length")
            if sha and sha.hexdigest() != want:
                raise S3Error(400, "XAmzContentSHA256Mismatch", "The provided x-amz-content-sha256 does not match")
            cm = self.hdrs.get("content-md5")
            if cm and base64.b64decode(cm) != md5.digest():
                raise S3Error(400, "BadDigest", "The Content-MD5 you specified did not match what we received")
        except BaseException:
            try:
                os.unlink(dst)
            except OSError:
                pass
            raise
        return size, md5.hexdigest(), base64.b64encode(md5.digest()).decode()

    def _small_body(self, limit: int = 8 << 20) -> bytes:
        out = b""
        for c in self._body_iter():
            out += c
            if len(out) > limit:
                raise S3Error(400, "MalformedXML", "request body too large")
        return out

    def _drain(self):
        for _ in self._body_iter():
            pass

    # -------------------------------------------------------------------------- routing
    def _route(self, bucket: str, key: str):
        m, q = self.method, self.query
        if not bucket:
            if m == "GET":
                return self.list_buckets()
            raise S3Error(405, "MethodNotAllowed", "The specified method is not allowed against this resource")
        if SKIP_SUBRESOURCES & set(q):
            raise S3Error(501, "NotImplemented", "This subresource is not supported by tapegw")
        if not key:
            if m == "PUT":
                return self.create_bucket(bucket)
            if m == "HEAD":
                return self.head_bucket(bucket)
            if m == "DELETE":
                return self.delete_bucket(bucket)
            if m == "GET":
                if "location" in q:
                    self._need_bucket(bucket)
                    return self._send(200, xml_doc("LocationConstraint", ""))
                if "uploads" in q:
                    return self.list_uploads(bucket)
                return self.list_objects(bucket)
            if m == "POST" and "delete" in q:
                return self.delete_objects(bucket)
        else:
            if m in ("GET", "HEAD"):
                return self.get_object(bucket, key, head=(m == "HEAD"))
            if m == "PUT":
                if "x-amz-copy-source" in self.hdrs:
                    raise S3Error(501, "NotImplemented", "CopyObject is not supported; download and re-upload")
                if "uploadId" in q:
                    return self.upload_part(bucket, key)
                return self.put_object(bucket, key)
            if m == "DELETE":
                if "uploadId" in q:
                    return self.abort_upload(bucket, key)
                return self.delete_object(bucket, key)
            if m == "POST":
                if "uploads" in q:
                    return self.create_upload(bucket, key)
                if "uploadId" in q:
                    return self.complete_upload(bucket, key)
                if "restore" in q:
                    return self.restore_object(bucket, key)
        raise S3Error(501, "NotImplemented", "A header you provided implies functionality that is not implemented")

    def _need_bucket(self, bucket: str):
        if not self.gw.catalog.bucket_exists(bucket):
            raise S3Error(404, "NoSuchBucket", "The specified bucket does not exist")

    # -------------------------------------------------------------------------- buckets
    def list_buckets(self):
        items = "".join(f"<Bucket>{tag('Name', b['name'])}{tag('CreationDate', iso(b['created']))}</Bucket>"
                        for b in self.gw.catalog.list_buckets())
        owner = f"<Owner>{tag('ID', 'tapegw')}{tag('DisplayName', 'tapegw')}</Owner>"
        self._send(200, xml_doc("ListAllMyBucketsResult", f"{owner}<Buckets>{items}</Buckets>"))

    def create_bucket(self, bucket: str):
        if not BUCKET_RE.match(bucket):
            raise S3Error(400, "InvalidBucketName", "The specified bucket is not valid")
        self._drain()
        self.gw.catalog.create_bucket(bucket)
        self._send(200, headers={"Location": "/" + bucket})

    def head_bucket(self, bucket: str):
        self._need_bucket(bucket)
        self._send(200, headers={"x-amz-bucket-region": self.cfg.region})

    def delete_bucket(self, bucket: str):
        self._need_bucket(bucket)
        if not self.gw.catalog.bucket_empty(bucket):
            raise S3Error(409, "BucketNotEmpty", "The bucket you tried to delete is not empty")
        self.gw.catalog.delete_bucket(bucket)
        self._send(204)

    # -------------------------------------------------------------------------- listing
    def list_objects(self, bucket: str):
        self._need_bucket(bucket)
        q = self.query
        v2 = q.get("list-type") == "2"
        prefix, delim = q.get("prefix", ""), q.get("delimiter", "")
        try:
            maxk = max(0, min(int(q.get("max-keys", 1000)), 1000))
        except ValueError:
            raise S3Error(400, "InvalidArgument", "max-keys must be an integer")
        enc = q.get("encoding-type") == "url"
        token = q.get("continuation-token", "")
        if v2:
            after = base64.urlsafe_b64decode(token.encode()).decode() if token else q.get("start-after", "")
        else:
            after = q.get("marker", "")

        def e(s: str) -> str:
            return quote_plus(s, safe="/") if enc else s

        contents, prefixes = [], []
        count, truncated, cursor, next_after = 0, False, after, ""
        while True:
            rows = self.gw.catalog.list_keys(bucket, prefix, cursor, 1000)
            if not rows:
                break
            for r in rows:
                k = r["key"]
                cursor = k
                cp = None
                if delim:
                    i = k.find(delim, len(prefix))
                    if i >= 0:
                        cp = k[: i + len(delim)]
                if cp is not None:
                    cursor = cp + "\U0010ffff"                    # skip the rest of this prefix
                    if prefixes and prefixes[-1] == cp:
                        continue
                    if count >= maxk:
                        truncated = True
                        break
                    prefixes.append(cp)
                    next_after = cursor
                else:
                    if count >= maxk:
                        truncated = True
                        break
                    contents.append(r)
                    next_after = k
                count += 1
            if truncated or maxk == 0:
                break

        out = [tag("Name", bucket), tag("Prefix", e(prefix))]
        if v2:
            out.append(tag("KeyCount", count))
        else:
            out.append(tag("Marker", e(after)))
        out.append(tag("MaxKeys", maxk))
        if delim:
            out.append(tag("Delimiter", e(delim)))
        if enc:
            out.append(tag("EncodingType", "url"))
        out.append(tag("IsTruncated", "true" if truncated else "false"))
        if v2:
            if token:
                out.append(tag("ContinuationToken", token))
            if q.get("start-after"):
                out.append(tag("StartAfter", e(q["start-after"])))
            if truncated:
                out.append(tag("NextContinuationToken", base64.urlsafe_b64encode(next_after.encode()).decode()))
        elif truncated and delim:
            out.append(tag("NextMarker", e(next_after)))
        for r in contents:
            out.append("<Contents>" + tag("Key", e(r["key"])) + tag("LastModified", iso(r["mtime"]))
                       + tag("ETag", f'"{r["etag"]}"') + tag("Size", r["size"])
                       + tag("StorageClass", "STANDARD") + "</Contents>")
        for p in prefixes:
            out.append("<CommonPrefixes>" + tag("Prefix", e(p)) + "</CommonPrefixes>")
        self._send(200, xml_doc("ListBucketResult", "".join(out)))

    def list_uploads(self, bucket: str):
        self._need_bucket(bucket)
        items = "".join("<Upload>" + tag("Key", u["key"]) + tag("UploadId", u["upload_id"])
                        + tag("Initiated", iso(u["created"])) + "</Upload>"
                        for u in self.gw.catalog.list_uploads(bucket))
        self._send(200, xml_doc("ListMultipartUploadsResult",
                                tag("Bucket", bucket) + tag("IsTruncated", "false") + items))

    # -------------------------------------------------------------------------- objects
    def _collect_meta(self) -> Tuple[dict, dict]:
        headers = {h: self.hdrs[h] for h in STORED_HEADERS if h in self.hdrs}
        ce = [p.strip() for p in headers.get("content-encoding", "").split(",") if p.strip() and p.strip() != "aws-chunked"]
        if ce:
            headers["content-encoding"] = ",".join(ce)
        else:
            headers.pop("content-encoding", None)
        meta = {k[len("x-amz-meta-"):]: v for k, v in self.hdrs.items() if k.startswith("x-amz-meta-")}
        return headers, meta

    def _kick_cache(self):
        c = self.gw.cache
        if c.used() > self.cfg.cache_max_bytes * self.cfg.cache_high_pct // 100:
            c.kick.set()

    def _admit(self, nbytes: int):
        if nbytes > self.cfg.max_object_bytes:
            raise S3Error(400, "EntityTooLarge", "Your proposed upload exceeds the maximum allowed size")
        if not self.gw.cache.make_room(nbytes):      # evicts tape-safe objects (LRU) if that frees enough
            self.gw.cache.kick.set()
            self.gw.migrator.flush()
            raise S3Error(503, "SlowDown", "Disk cache is full while data is still waiting for tape; retry later",
                          {"Retry-After": "30"})

    def put_object(self, bucket: str, key: str):
        self._need_bucket(bucket)
        if len(key.encode()) > 1024:
            raise S3Error(400, "KeyTooLongError", "Your key is too long")
        declared = int(self.hdrs.get("x-amz-decoded-content-length") or self.hdrs.get("content-length") or 0)
        self._admit(declared)
        cache = self.gw.cache
        tmp = cache.tmpfile()
        size, md5hex, _ = self._receive(tmp, self.cfg.max_object_bytes)
        obj_id = uuid.uuid4().hex
        cache.install(tmp, obj_id)
        headers, meta = self._collect_meta()
        old = self.gw.catalog.put_object(obj_id, bucket, key, size, md5hex, headers, meta)
        if old:
            cache.remove(old["id"])
        self._kick_cache()
        self._send(200, headers={"ETag": f'"{md5hex}"'})

    def _obj_headers(self, obj: dict) -> dict:
        h = {"ETag": f'"{obj["etag"]}"', "Last-Modified": httpdate(obj["mtime"]), "Accept-Ranges": "bytes"}
        stored = obj["headers"]
        h["Content-Type"] = stored.get("content-type", "binary/octet-stream")
        for n in ("content-encoding", "content-disposition", "cache-control", "content-language", "expires"):
            if n in stored:
                h["-".join(p.capitalize() for p in n.split("-"))] = stored[n]
        for k, v in obj["meta"].items():
            h[f"x-amz-meta-{k}"] = v
        return h

    def _open_cached(self, obj: dict):
        """Open the object from the disk cache, recalling it from tape first if necessary.
        This is the 'transparent blocking GET': the request waits until the tape is read."""
        gw = self.gw
        deadline = time.time() + self.cfg.recall_timeout_s
        for _ in range(5):
            try:
                f = open(gw.cache.path(obj["id"]), "rb")
                gw.catalog.touch(obj["id"])
                return f
            except FileNotFoundError:
                pass
            req = gw.recaller.request(obj, readahead=True)
            if not req.event.wait(max(0.0, deadline - time.time())):
                raise S3Error(503, "SlowDown", "Timed out waiting for the tape recall; the recall continues in the "
                              "background, retry shortly", {"Retry-After": "60"})
            if req.error:
                st = {"NoSuchKey": 404, "SlowDown": 503, "ServiceUnavailable": 503}.get(req.error.code, 500)
                raise S3Error(st, req.error.code, req.error.message, {"Retry-After": "60"} if st == 503 else None)
        raise S3Error(500, "InternalError", "object could not be staged to the disk cache")

    def get_object(self, bucket: str, key: str, head: bool):
        obj = self.gw.catalog.get_object(bucket, key)
        if obj is None:
            self._need_bucket(bucket)
            raise S3Error(404, "NoSuchKey", "The specified key does not exist.")
        etag = f'"{obj["etag"]}"'
        inm, im = self.hdrs.get("if-none-match"), self.hdrs.get("if-match")
        if inm and (inm.strip() == "*" or etag in [x.strip() for x in inm.split(",")]):
            return self._send(304, headers={"ETag": etag})
        if im and im.strip() != "*" and etag not in [x.strip() for x in im.split(",")]:
            raise S3Error(412, "PreconditionFailed", "At least one of the pre-conditions you specified did not hold")
        size = obj["size"]
        rng = parse_range(self.hdrs["range"], size) if "range" in self.hdrs else None
        h = self._obj_headers(obj)
        if rng:
            start, end = rng
            status = 206
            h["Content-Range"] = f"bytes {start}-{end}/{size}"
        else:
            start, end, status = 0, size - 1, 200
        length = end - start + 1 if size else 0
        h["Content-Length"] = length
        if head:
            return self._send(status, headers=h, content_type=h.pop("Content-Type"))
        f = self._open_cached(obj)
        try:
            self.send_response(status)
            self.send_header("x-amz-request-id", self.request_id)
            for k, v in h.items():
                self.send_header(k, str(v))
            self.end_headers()
            f.seek(start)
            left = length
            while left > 0:
                buf = f.read(min(BUF, left))
                if not buf:
                    self.close_connection = True      # file shrank: never happens, but do not hang the client
                    break
                self.wfile.write(buf)
                left -= len(buf)
        finally:
            f.close()

    def delete_object(self, bucket: str, key: str):
        self._need_bucket(bucket)
        old = self.gw.catalog.delete_object(bucket, key)
        if old:
            self.gw.cache.remove(old["id"])
        self._send(204)

    def delete_objects(self, bucket: str):
        self._need_bucket(bucket)
        root = parse_xml(self._small_body())
        quiet = (root.findtext("Quiet") or "").lower() == "true"
        out = []
        for o in root.findall("Object"):
            k = o.findtext("Key")
            if k is None:
                continue
            old = self.gw.catalog.delete_object(bucket, k)
            if old:
                self.gw.cache.remove(old["id"])
            if not quiet:
                out.append("<Deleted>" + tag("Key", k) + "</Deleted>")
        self._send(200, xml_doc("DeleteResult", "".join(out)))

    def restore_object(self, bucket: str, key: str):
        """POST ?restore: stage the object from tape to disk ahead of the GET. Lets clients
        (and batch jobs) request many files at once so each tape is mounted only once."""
        self._drain()
        obj = self.gw.catalog.get_object(bucket, key)
        if obj is None:
            self._need_bucket(bucket)
            raise S3Error(404, "NoSuchKey", "The specified key does not exist.")
        if os.path.exists(self.gw.cache.path(obj["id"])):
            return self._send(200)
        self.gw.recaller.request(obj)
        self._send(202)

    # -------------------------------------------------------------------------- multipart
    def _upload(self, bucket: str, key: str) -> dict:
        uid = self.query.get("uploadId", "")
        u = self.gw.catalog.get_upload(uid) if re.fullmatch(r"[0-9a-f]{32}", uid) else None
        if u is None or u["bucket"] != bucket or u["key"] != key:
            raise S3Error(404, "NoSuchUpload", "The specified multipart upload does not exist")
        return u

    def create_upload(self, bucket: str, key: str):
        self._need_bucket(bucket)
        self._drain()
        uid = uuid.uuid4().hex
        headers, meta = self._collect_meta()
        self.gw.catalog.create_upload(uid, bucket, key, headers, meta)
        os.makedirs(self.gw.cache.upload_dir(uid), exist_ok=True)
        self._send(200, xml_doc("InitiateMultipartUploadResult",
                                tag("Bucket", bucket) + tag("Key", key) + tag("UploadId", uid)))

    def upload_part(self, bucket: str, key: str):
        u = self._upload(bucket, key)
        try:
            n = int(self.query.get("partNumber", ""))
        except ValueError:
            n = 0
        if not 1 <= n <= 10000:
            raise S3Error(400, "InvalidArgument", "Part number must be an integer between 1 and 10000")
        declared = int(self.hdrs.get("x-amz-decoded-content-length") or self.hdrs.get("content-length") or 0)
        self._admit(declared)
        d = self.gw.cache.upload_dir(u["upload_id"])
        tmp = os.path.join(d, f"{n}.tmp.{uuid.uuid4().hex[:6]}")
        _, md5hex, _ = self._receive(tmp, self.cfg.max_object_bytes)
        os.replace(tmp, os.path.join(d, f"{n}.part"))
        with open(os.path.join(d, f"{n}.md5"), "w") as f:
            f.write(md5hex)
        self._send(200, headers={"ETag": f'"{md5hex}"'})

    def complete_upload(self, bucket: str, key: str):
        u = self._upload(bucket, key)
        root = parse_xml(self._small_body())
        d = self.gw.cache.upload_dir(u["upload_id"])
        parts = []
        for p in root.findall("Part"):
            try:
                parts.append((int(p.findtext("PartNumber")), (p.findtext("ETag") or "").strip('"')))
            except (TypeError, ValueError):
                raise S3Error(400, "MalformedXML", "bad Part entry")
        if not parts:
            raise S3Error(400, "MalformedXML", "no parts listed")
        if [n for n, _ in parts] != sorted(n for n, _ in parts) or len({n for n, _ in parts}) != len(parts):
            raise S3Error(400, "InvalidPartOrder", "The list of parts was not in ascending order")
        total, digests = 0, b""
        for n, etag in parts:
            try:
                with open(os.path.join(d, f"{n}.md5")) as f:
                    have = f.read().strip()
                size = os.path.getsize(os.path.join(d, f"{n}.part"))
            except FileNotFoundError:
                raise S3Error(400, "InvalidPart", f"Part {n} has not been uploaded")
            if etag and etag != have:
                raise S3Error(400, "InvalidPart", f"ETag of part {n} does not match")
            total += size
            digests += bytes.fromhex(have)
        self._admit(total)
        cache = self.gw.cache
        tmp = cache.tmpfile()
        try:
            with open(tmp, "wb") as out:
                for n, _ in parts:
                    with open(os.path.join(d, f"{n}.part"), "rb") as pf:
                        shutil.copyfileobj(pf, out, BUF)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        etag = f"{hashlib.md5(digests).hexdigest()}-{len(parts)}"
        obj_id = uuid.uuid4().hex
        cache.install(tmp, obj_id)
        old = self.gw.catalog.put_object(obj_id, bucket, key, total, etag, u["headers"], u["meta"])
        if old:
            cache.remove(old["id"])
        self.gw.catalog.delete_upload(u["upload_id"])
        shutil.rmtree(d, ignore_errors=True)
        self._kick_cache()
        loc = f"http://{self.hdrs.get('host', '')}/{bucket}/{key}"
        self._send(200, xml_doc("CompleteMultipartUploadResult", tag("Location", loc) + tag("Bucket", bucket)
                                + tag("Key", key) + tag("ETag", f'"{etag}"')))

    def abort_upload(self, bucket: str, key: str):
        u = self._upload(bucket, key)
        self.gw.catalog.delete_upload(u["upload_id"])
        shutil.rmtree(self.gw.cache.upload_dir(u["upload_id"]), ignore_errors=True)
        self._send(204)


# ============================================================================== admin

class AdminHandler(BaseHTTPRequestHandler):
    """JSON admin API for the CLI. No authentication: keep admin_listen on loopback."""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log.debug("admin: " + fmt, *args)

    def _json(self, obj, status=200):
        body = json.dumps(obj, indent=2, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _logs(self, gw, q):
        cfg = gw.cfg
        name = q.get("name", "tape")
        if name not in logs.LOG_FILES:
            return self._json({"error": f"unknown log {name}"}, 400)
        if not cfg.log_dir:
            return self._json({"name": name, "lines": [], "error": "log_dir is not set: logs go to the journal only"})
        n = max(1, min(int(q.get("lines", "200") or 200), 2000))
        path = os.path.join(cfg.log_dir, logs.LOG_FILES[name])
        days = max(1, min(int(q.get("days", "7") or 7), 4400))
        return self._json({"name": name, "file": path, "days": days,
                           "lines": logs.read_tail(path, n, q.get("grep", ""), days)})

    def _go(self):
        gw: Gateway = self.server.gw
        path, _, qs = self.path.partition("?")
        q = dict(parse_qsl(qs))
        try:
            if self.command == "GET" and path in ("/", "/ui"):
                return self._ui()
            if self.command == "GET" and path == "/status":
                return self._json(gw.status())
            if self.command == "GET" and path == "/buckets":
                return self._json({"buckets": [b["name"] for b in gw.catalog.list_buckets()]})
            if self.command == "GET" and path == "/logs":
                return self._logs(gw, q)
            if self.command == "GET" and path == "/browse":
                r = gw.browse(q.get("bucket", ""), q.get("prefix", ""), q.get("after", ""),
                              int(q.get("limit", "200") or 200), "" if q.get("recursive") == "1" else "/")
                return self._json(r, 404 if "error" in r else 200)
            if self.command == "GET" and path == "/tapes":
                return self._json({"tapes": gw.tapes(), "unregistered_in_library": gw.unregistered_tapes()})
            if self.command == "GET" and path == "/restores":
                if q.get("job"):
                    j = gw.restores.get(q["job"])
                    return self._json(j or {"error": "no such job"}, 200 if j else 404)
                return self._json({"allowed": self._restore_allowed(), "jobs": gw.restores.list()})
            if path == "/restore" and self.command in ("GET", "POST"):
                bucket, prefix = q.get("bucket", ""), q.get("prefix", "")
                if self.command == "GET":                      # dry run
                    if not gw.catalog.bucket_exists(bucket):
                        return self._json({"error": f"no such bucket: {bucket}"}, 404)
                    return self._json(gw.restores.plan(bucket, prefix, q.get("exact") == "1"))
                if not self._restore_allowed():
                    return self._json({"error": "restore is not allowed on this port (ui_allow_restore)"}, 403)
                r = gw.restores.start(bucket, prefix, force=q.get("force") == "1", exact=q.get("exact") == "1")
                return self._json(r, r.pop("status", 200))
            if self.command == "GET" and path == "/maint":
                if q.get("job"):
                    j = gw.maintenance.get(q["job"])
                    return self._json(j or {"error": "no such job"}, 200 if j else 404)
                return self._json({"jobs": gw.maintenance.list(), "held": gw.maintenance.held(),
                                   "allowed": self._maint_allowed()})
            if self.command == "GET" and path == "/maint/offsite-candidates":
                return self._json({"tapes": gw.maintenance.offsite_candidates()})
            if self.command == "POST" and path == "/maint":
                from .maintenance import MaintError
                if not self._maint_allowed():
                    return self._json({"error": "maintenance is not allowed on this port (ui_allow_maintenance)"}, 403)
                opts = {k: v for k, v in q.items() if k not in ("action", "barcode")}
                for k in ("force", "repair", "confirm"):
                    if k in opts:
                        opts[k] = opts[k] == "1"
                try:
                    return self._json(gw.maintenance.submit(q.get("action", ""), q.get("barcode", ""), **opts), 202)
                except MaintError as e:
                    return self._json({"error": str(e)}, e.status)
            if self.command == "POST" and path == "/bucket/rename":
                old, new = q.get("from", ""), q.get("to", "")
                if not BUCKET_RE.match(new) or ".." in new:
                    return self._json({"error": f"invalid bucket name {new!r}: 3-63 characters, lowercase "
                                                f"letters, digits, dots and hyphens"}, 400)
                try:
                    n = gw.catalog.rename_bucket(old, new)
                except KeyError as e:
                    return self._json({"error": e.args[0]}, 404)
                except (ValueError, RuntimeError) as e:
                    return self._json({"error": str(e)}, 409)
                log.warning("bucket %s renamed to %s (%d objects)", old, new, n)
                return self._json({"from": old, "to": new, "objects": n})
            if self.command == "POST" and path == "/flush":
                gw.migrator.flush()
                return self._json({"ok": True})
            if self.command == "POST" and path == "/tapes/copyset":
                bc = q.get("barcode", "")
                t = gw.catalog.get_tape(bc)
                if t is None:
                    return self._json({"error": f"{bc} is not registered"}, 404)
                try:
                    n = int(q.get("set", ""))
                except ValueError:
                    return self._json({"error": "set must be a number (0 clears it)"}, 400)
                if n < 0 or n > max(1, gw.cfg.copies):
                    return self._json({"error": f"set must be 0..{gw.cfg.copies}"}, 400)
                if gw.catalog.tape_object_count(bc) and q.get("force") != "1":
                    return self._json({"error": f"{bc} already holds objects; their copies would be counted in "
                                                "the wrong set. Use force=1 only to correct a wrong assignment."}, 409)
                gw.catalog.set_copy_set(bc, n or None, force=True)
                log.warning("copy set of %s set to %s", bc, n or "none")
                return self._json({"barcode": bc, "copy_set": n or None})
            if self.command == "POST" and path == "/tapes/add":
                import re as _re
                bc = q.get("barcode", "")
                if not _re.search(gw.cfg.barcode_regex, bc):
                    return self._json({"error": f"{bc!r} does not match barcode_regex"}, 400)
                if not gw.library.is_present(bc):
                    gw.library.refresh_safe()
                    if not gw.library.is_present(bc):
                        return self._json({"error": f"{bc} is not in the library"}, 400)
                state = "active" if q.get("formatted") == "1" else "new"
                if state == "new" and not gw.cfg.auto_format:
                    return self._json({"error": "tape would be 'new' (blank) but auto_format is off; "
                                       "format it yourself and add with formatted=1, or enable auto_format"}, 400)
                added = gw.catalog.add_tape(bc, state, q.get("note"))
                return self._json({"barcode": bc, "state": state, "added": added})
            self._json({"error": "not found"}, 404)
        except Exception as e:
            log.exception("admin error")
            self._json({"error": str(e)}, 500)

    def _restore_allowed(self) -> bool:
        return True

    def _maint_allowed(self) -> bool:
        return True

    def _ui(self):
        body = _ui_page()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _go


_UI_CACHE = None


def _ui_page() -> bytes:
    global _UI_CACHE
    if _UI_CACHE is None:
        with open(os.path.join(os.path.dirname(__file__), "ui.html"), "rb") as f:
            _UI_CACHE = f.read()
    return _UI_CACHE


class UIHandler(AdminHandler):
    """Read-only monitoring: the dashboard plus GET /status, /tapes, /buckets, /browse. No flush, no tapes/add.
    Optional HTTP basic auth (ui_user / ui_password)."""

    def _authorized(self) -> bool:
        cfg = self.server.gw.cfg
        if not (cfg.ui_user and cfg.ui_password):
            return True
        want = "Basic " + base64.b64encode(f"{cfg.ui_user}:{cfg.ui_password}".encode()).decode()
        return hmac.compare_digest(self.headers.get("Authorization", ""), want)

    def _ro(self):
        if not self._authorized():
            body = b"authentication required"
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="tapegw"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        path = self.path.partition("?")[0]
        if self.command == "POST" and path == "/restore" and self._restore_allowed():
            return self._go()
        if self.command == "POST" and path == "/maint" and self._maint_allowed():
            return self._go()
        if path == "/logs" and not self.server.gw.cfg.ui_show_logs:
            return self._json({"name": "", "lines": [], "error": "the Logs tab is switched off on this port "
                               "(ui_show_logs = false); use tapegw logs on the server"})
        if self.command != "GET" or path not in ("/", "/ui", "/status", "/tapes", "/buckets", "/browse", "/logs",
                                                 "/restores", "/restore", "/maint", "/maint/offsite-candidates"):
            return self._json({"error": "read-only"}, 403)
        return self._go()

    def _restore_allowed(self) -> bool:
        return bool(self.server.gw.cfg.ui_allow_restore)

    def _maint_allowed(self) -> bool:
        return bool(self.server.gw.cfg.ui_allow_maintenance)

    do_GET = do_POST = _ro


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128
    allow_reuse_address = True


def _bind(addr: str) -> Tuple[str, int]:
    host, _, port = addr.rpartition(":")
    return host or "0.0.0.0", int(port)


def start_servers(gw: Gateway):
    """Start S3 and admin servers in background threads; returns (s3_server, admin_server)."""
    cfg = gw.cfg
    servers = []
    if cfg.s3_frontend == "versitygw":
        from .backend_api import start_backend_server
        s3 = start_backend_server(gw, cfg.backend_socket)     # serves itself; listed here for shutdown only
    else:
        s3 = _Server(_bind(cfg.listen), S3Handler)
        s3.gw = gw
        if cfg.tls_cert:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(cfg.tls_cert, cfg.tls_key or None)
            s3.socket = ctx.wrap_socket(s3.socket, server_side=True)
        servers.append((s3, "s3"))
    admin = _Server(_bind(cfg.admin_listen), AdminHandler)
    admin.gw = gw
    servers.append((admin, "admin"))
    if cfg.ui_listen:
        ui = _Server(_bind(cfg.ui_listen), UIHandler)
        ui.gw = gw
        servers.append((ui, "ui"))
        log.info("monitoring page on http://%s/", cfg.ui_listen)
    for srv, name in servers:
        threading.Thread(target=srv.serve_forever, name=f"http-{name}", daemon=True).start()
    return s3, admin
