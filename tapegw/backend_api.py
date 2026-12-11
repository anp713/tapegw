"""Local backend API for an external S3 front end (versitygw with the tapegw plugin).

With s3_frontend = "versitygw", tapegw does not speak S3 itself. versitygw handles the S3
protocol (signatures, chunked uploads, checksums, listings, accounts) and calls this API over
a unix socket for everything that needs the catalog, the cache or the library. Object data
does not pass through here: the plugin writes uploads straight into the cache directory
(paths handed out by /v1/admit and /v1/mpu/*) and reads cached objects straight from it
(paths handed out by /v1/object/open).

Protocol: POST (or GET) /v1/<op> with a JSON body; the answer is JSON. Errors are
{"code": "<S3 error code>", "message": "..."} with a matching HTTP status. Binary values
(bucket ACL, policy, ...) travel base64-encoded.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import socketserver
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler
from typing import Optional

log = logging.getLogger("tapegw.backend")

BUF = 8 << 20
UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{32}$")
ATTR_NAMES = {"acl", "policy", "ownership", "cors", "website", "tagging"}
MAX_PARTS = 10000


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str = ""):
        super().__init__(message or code)
        self.status, self.code, self.message = status, code, message or code


def _b64(v: Optional[bytes]) -> Optional[str]:
    return None if v is None else base64.b64encode(v).decode()


def _unb64(v) -> Optional[bytes]:
    return None if v is None else base64.b64decode(v)


def _obj_out(o: dict, cached: bool) -> dict:
    return {"bucket": o["bucket"], "key": o["key"], "size": o["size"], "etag": o["etag"],
            "mtime": o["mtime"], "headers": o["headers"], "meta": o["meta"], "cached": cached,
            "copies": o.get("ncopies", 0)}


class BackendOps:
    """The operations themselves, independent of the transport (tested directly)."""

    def __init__(self, gw):
        self.gw = gw
        self.cfg = gw.cfg
        self.cat = gw.catalog
        self.cache = gw.cache

    # ------------------------------------------------------------------ helpers
    def _bucket(self, bucket: str) -> dict:
        b = self.cat.get_bucket(bucket or "")
        if b is None:
            raise ApiError(404, "NoSuchBucket", "The specified bucket does not exist")
        return b

    def _object(self, bucket: str, key: str) -> dict:
        o = self.cat.get_object(bucket, key)
        if o is None:
            self._bucket(bucket)
            raise ApiError(404, "NoSuchKey", "The specified key does not exist.")
        return o

    def _cached(self, o: dict) -> bool:
        return os.path.exists(self.cache.path(o["id"]))

    def _admit(self, nbytes: int):
        if nbytes > self.cfg.max_object_bytes:
            raise ApiError(400, "EntityTooLarge", f"maximum object size is {self.cfg.max_object_bytes} bytes")
        if not self.cache.make_room(max(0, nbytes)):
            self.cache.kick.set()
            self.gw.migrator.flush()
            raise ApiError(503, "SlowDown", "Disk cache is full while data is still waiting for tape; retry later")

    def _kick_cache(self):
        if self.cache.used() > self.cfg.cache_max_bytes * self.cfg.cache_high_pct // 100:
            self.cache.kick.set()

    def _own_tmp(self, path: str) -> str:
        """Only files inside the cache tmp directory may be committed."""
        real = os.path.realpath(path or "")
        if os.path.dirname(real) != os.path.realpath(self.cache.tmp):
            raise ApiError(400, "InvalidArgument", "staging path is not inside the cache tmp directory")
        return real

    def _upload(self, upload_id: str, bucket: Optional[str] = None, key: Optional[str] = None) -> dict:
        u = self.cat.get_upload(upload_id) if UPLOAD_ID_RE.match(upload_id or "") else None
        if u is None or (bucket is not None and u["bucket"] != bucket) or (key is not None and u["key"] != key):
            raise ApiError(404, "NoSuchUpload", "The specified multipart upload does not exist")
        return u

    # ------------------------------------------------------------------ buckets
    def buckets(self, a: dict) -> dict:
        out = []
        for b in self.cat.list_buckets():
            out.append({"name": b["name"], "created": b["created"],
                        "acl": _b64(self.cat.get_bucket_attr(b["name"], "acl"))})
        return {"buckets": out}

    def bucket_create(self, a: dict) -> dict:
        attrs = {}
        for name in ("acl", "ownership"):
            v = _unb64(a.get(name))
            if v is not None:
                attrs[name] = v
        if not self.cat.create_bucket_if_absent(a["bucket"], attrs):
            return {"created": False, "acl": _b64(self.cat.get_bucket_attr(a["bucket"], "acl"))}
        return {"created": True}

    def bucket_head(self, a: dict) -> dict:
        b = self._bucket(a["bucket"])
        return {"name": b["name"], "created": b["created"]}

    def bucket_delete(self, a: dict) -> dict:
        self._bucket(a["bucket"])
        if not self.cat.bucket_empty(a["bucket"]):
            raise ApiError(409, "BucketNotEmpty", "The bucket you tried to delete is not empty")
        if self.cat.list_uploads(a["bucket"]):
            for u in self.cat.list_uploads(a["bucket"]):
                self._abort(u)
        self.cat.delete_bucket(a["bucket"])
        return {}

    def attr_get(self, a: dict) -> dict:
        if a.get("name") not in ATTR_NAMES:
            raise ApiError(400, "InvalidArgument", "unknown bucket attribute")
        self._bucket(a["bucket"])
        return {"value": _b64(self.cat.get_bucket_attr(a["bucket"], a["name"]))}

    def attr_put(self, a: dict) -> dict:
        if a.get("name") not in ATTR_NAMES:
            raise ApiError(400, "InvalidArgument", "unknown bucket attribute")
        self._bucket(a["bucket"])
        self.cat.set_bucket_attr(a["bucket"], a["name"], _unb64(a.get("value")))
        return {}

    # ------------------------------------------------------------------ objects
    def admit(self, a: dict) -> dict:
        """Reserve cache room for an upload and hand out a staging file name."""
        self._bucket(a["bucket"])
        self._admit(int(a.get("size") or 0))
        return {"tmp": self.cache.tmpfile()}

    def object_commit(self, a: dict) -> dict:
        bucket, key = a["bucket"], a["key"]
        tmp = self._own_tmp(a["tmp"])
        try:
            size = os.path.getsize(tmp)
            self._bucket(bucket)
            if size != int(a["size"]):
                raise ApiError(400, "IncompleteBody", f"staged {size} bytes, expected {a['size']}")
            if_match, if_none_match = a.get("if_match"), a.get("if_none_match")

            def check(old):
                if if_none_match is not None and old is not None:
                    raise ApiError(412, "PreconditionFailed", "If-None-Match: the object exists")
                if if_match is not None:
                    if old is None:
                        raise ApiError(404, "NoSuchKey", "The specified key does not exist.")
                    if if_match.strip() != "*" and if_match.strip().strip('"') != old["etag"]:
                        raise ApiError(412, "PreconditionFailed", "If-Match: the ETag does not match")

            obj_id = uuid.uuid4().hex
            self.cache.install(tmp, obj_id)
            try:
                old = self.cat.put_object(obj_id, bucket, key, size, a["etag"], a.get("headers") or {},
                                          a.get("meta") or {}, check=check)
            except BaseException:
                self.cache.remove(obj_id)
                raise
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        if old:
            self.cache.remove(old["id"])
        self._kick_cache()
        return {"etag": a["etag"], "mtime": time.time()}

    def object_head(self, a: dict) -> dict:
        o = self._object(a["bucket"], a["key"])
        return _obj_out(o, self._cached(o))

    def object_open(self, a: dict) -> dict:
        """Make sure the object is in the disk cache (recalling it from tape if needed, waiting
        up to recall_timeout_s) and return its path. The caller opens the file right away; if
        it is evicted in between, the open fails and the caller simply asks again."""
        o = self._object(a["bucket"], a["key"])
        deadline = time.time() + float(a.get("timeout_s") or self.cfg.recall_timeout_s)
        for _ in range(5):
            p = self.cache.path(o["id"])
            if os.path.exists(p):
                self.cat.touch(o["id"])
                out = _obj_out(o, True)
                out["path"] = p
                return out
            req = self.gw.recaller.request(o, readahead=True)
            if not req.event.wait(max(0.0, deadline - time.time())):
                raise ApiError(503, "SlowDown", "Timed out waiting for the tape recall; it continues in the "
                                                "background, retry shortly")
            if req.error:
                st = {"NoSuchKey": 404, "SlowDown": 503, "ServiceUnavailable": 503}.get(req.error.code, 500)
                raise ApiError(st, req.error.code, req.error.message)
            o = self._object(a["bucket"], a["key"])         # it may have been replaced meanwhile
        raise ApiError(500, "InternalError", "object could not be staged to the disk cache")

    def object_delete(self, a: dict) -> dict:
        self._bucket(a["bucket"])
        old = self.cat.delete_object(a["bucket"], a["key"])
        if old:
            self.cache.remove(old["id"])
        return {"deleted": old is not None}

    def objects_delete(self, a: dict) -> dict:
        self._bucket(a["bucket"])
        done = []
        for k in a.get("keys") or []:
            old = self.cat.delete_object(a["bucket"], k)
            if old:
                self.cache.remove(old["id"])
            done.append(k)
        return {"deleted": done}

    def object_restore(self, a: dict) -> dict:
        o = self._object(a["bucket"], a["key"])
        if self._cached(o):
            return {"status": "cached"}
        self.gw.recaller.request(o)
        return {"status": "started"}

    def list(self, a: dict) -> dict:
        """One page of a bucket listing, S3 semantics (prefix, delimiter, marker)."""
        bucket = a["bucket"]
        self._bucket(bucket)
        prefix, delim = a.get("prefix") or "", a.get("delimiter") or ""
        after = a.get("after") or ""
        maxk = max(0, min(int(a.get("max_keys", 1000)), 1000))
        cursor = after
        # a marker that is a common prefix (as returned by an earlier page) skips that whole prefix
        if delim and after.startswith(prefix) and after.endswith(delim) and delim in after[len(prefix):]:
            cursor = after + "\U0010ffff"
        contents, prefixes = [], []
        count, truncated, last = 0, False, ""
        if maxk == 0:
            return {"contents": [], "prefixes": [], "truncated": False, "next": ""}
        while True:
            rows = self.cat.list_keys(bucket, prefix, cursor, 1000)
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
                    cursor = cp + "\U0010ffff"
                    if prefixes and prefixes[-1] == cp:
                        continue
                    if count >= maxk:
                        truncated = True
                        break
                    prefixes.append(cp)
                    last = cp
                else:
                    if count >= maxk:
                        truncated = True
                        break
                    contents.append({"key": k, "size": r["size"], "etag": r["etag"], "mtime": r["mtime"]})
                    last = k
                count += 1
            if truncated:
                break
        return {"contents": contents, "prefixes": prefixes, "truncated": truncated,
                "next": last if truncated else ""}

    # ------------------------------------------------------------------ multipart
    def mpu_create(self, a: dict) -> dict:
        self._bucket(a["bucket"])
        uid = uuid.uuid4().hex
        self.cat.create_upload(uid, a["bucket"], a["key"], a.get("headers") or {}, a.get("meta") or {})
        d = self.cache.upload_dir(uid)
        os.makedirs(d, exist_ok=True)
        return {"upload_id": uid, "dir": d}

    def mpu_get(self, a: dict) -> dict:
        u = self._upload(a["upload_id"], a.get("bucket"), a.get("key"))
        return {"upload_id": u["upload_id"], "bucket": u["bucket"], "key": u["key"], "created": u["created"],
                "headers": u["headers"], "meta": u["meta"], "dir": self.cache.upload_dir(u["upload_id"])}

    def mpu_admit(self, a: dict) -> dict:
        u = self._upload(a["upload_id"], a.get("bucket"), a.get("key"))
        self._admit(int(a.get("size") or 0))
        return {"dir": self.cache.upload_dir(u["upload_id"])}

    def mpu_complete(self, a: dict) -> dict:
        u = self._upload(a["upload_id"], a.get("bucket"), a.get("key"))
        d = self.cache.upload_dir(u["upload_id"])
        parts = [(int(p["n"]), (p.get("etag") or "").strip('"')) for p in a.get("parts") or []]
        if not parts:
            raise ApiError(400, "MalformedXML", "no parts listed")
        nums = [n for n, _ in parts]
        if nums != sorted(nums) or len(set(nums)) != len(nums):
            raise ApiError(400, "InvalidPartOrder", "The list of parts was not in ascending order")
        total, digests = 0, b""
        for i, (n, etag) in enumerate(parts):
            try:
                with open(os.path.join(d, f"{n}.md5")) as f:
                    have = f.read().strip()
                size = os.path.getsize(os.path.join(d, f"{n}.part"))
            except FileNotFoundError:
                raise ApiError(400, "InvalidPart", f"Part {n} has not been uploaded")
            if etag and etag != have:
                raise ApiError(400, "InvalidPart", f"ETag of part {n} does not match")
            if i < len(parts) - 1 and size < 5 * 1024 * 1024:
                raise ApiError(400, "EntityTooSmall", f"Part {n} is smaller than the 5 MiB minimum")
            total += size
            digests += bytes.fromhex(have)
        if a.get("expected_size") is not None and int(a["expected_size"]) != total:
            raise ApiError(400, "InvalidArgument", f"object size is {total}, not {a['expected_size']}")
        self._admit(total)
        tmp = self.cache.tmpfile()
        try:
            with open(tmp, "wb") as out:
                for n, _ in parts:
                    with open(os.path.join(d, f"{n}.part"), "rb") as pf:
                        _copy(pf, out)
            etag = f"{hashlib.md5(digests).hexdigest()}-{len(parts)}"
            res = self.object_commit({"bucket": u["bucket"], "key": u["key"], "tmp": tmp, "size": total,
                                      "etag": etag, "headers": u["headers"], "meta": u["meta"],
                                      "if_match": a.get("if_match"), "if_none_match": a.get("if_none_match")})
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self.cat.delete_upload(u["upload_id"])
        shutil.rmtree(d, ignore_errors=True)
        return {"etag": res["etag"], "size": total, "bucket": u["bucket"], "key": u["key"]}

    def _abort(self, u: dict):
        self.cat.delete_upload(u["upload_id"])
        shutil.rmtree(self.cache.upload_dir(u["upload_id"]), ignore_errors=True)

    def mpu_abort(self, a: dict) -> dict:
        self._abort(self._upload(a["upload_id"], a.get("bucket"), a.get("key")))
        return {}

    def mpu_list(self, a: dict) -> dict:
        self._bucket(a["bucket"])
        return {"uploads": [{"upload_id": u["upload_id"], "key": u["key"], "created": u["created"]}
                            for u in self.cat.list_uploads(a["bucket"])]}

    def info(self, a: dict) -> dict:
        return {"service": "tapegw", "max_object_bytes": self.cfg.max_object_bytes,
                "recall_timeout_s": self.cfg.recall_timeout_s, "region": self.cfg.region,
                "cache_tmp": self.cache.tmp}


def _copy(src, dst):
    """Concatenate with copy_file_range where the kernel offers it (no copy through user space)."""
    try:
        infd, outfd = src.fileno(), dst.fileno()
        while True:
            n = os.copy_file_range(infd, outfd, 1 << 30)
            if n == 0:
                return
    except (AttributeError, OSError):
        shutil.copyfileobj(src, dst, BUF)


OPS = {
    "info": "info",
    "buckets": "buckets", "bucket/create": "bucket_create", "bucket/head": "bucket_head",
    "bucket/delete": "bucket_delete", "bucket/attr/get": "attr_get", "bucket/attr/put": "attr_put",
    "admit": "admit", "object/commit": "object_commit", "object/head": "object_head",
    "object/open": "object_open", "object/delete": "object_delete", "objects/delete": "objects_delete",
    "object/restore": "object_restore", "list": "list",
    "mpu/create": "mpu_create", "mpu/get": "mpu_get", "mpu/admit": "mpu_admit",
    "mpu/complete": "mpu_complete", "mpu/abort": "mpu_abort", "mpu/list": "mpu_list",
}


class BackendHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def address_string(self):
        return "unix"

    def log_message(self, fmt, *args):
        log.debug("backend: " + fmt, *args)

    def _reply(self, status: int, obj: dict):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        path = self.path.split("?", 1)[0]
        op = OPS.get(path[len("/v1/"):]) if path.startswith("/v1/") else None
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        if op is None:
            return self._reply(404, {"code": "NotImplemented", "message": f"unknown backend call {path}"})
        try:
            args = json.loads(raw) if raw else {}
            out = getattr(self.server.ops, op)(args)
            self._reply(200, out)
        except ApiError as e:
            self._reply(e.status, {"code": e.code, "message": e.message})
        except (KeyError, ValueError, TypeError) as e:
            self._reply(400, {"code": "InvalidArgument", "message": f"bad backend request: {e}"})
        except Exception as e:                                  # noqa: BLE001
            log.exception("backend call %s failed", path)
            self._reply(500, {"code": "InternalError", "message": str(e)})

    do_GET = do_POST = _handle


class _UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 256

    def __init__(self, *a, **kw):
        self._conns = set()
        self._conns_lock = threading.Lock()
        super().__init__(*a, **kw)

    def process_request(self, request, client_address):
        with self._conns_lock:
            self._conns.add(request)
        super().process_request(request, client_address)

    def shutdown_request(self, request):
        with self._conns_lock:
            self._conns.discard(request)
        super().shutdown_request(request)

    def server_close(self):
        """Also drop kept-alive connections, so the plugin notices at once."""
        super().server_close()
        with self._conns_lock:
            conns, self._conns = list(self._conns), set()
        for c in conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def start_backend_server(gw, path: str):
    """Listen on a unix socket (mode 0660). Returns the server; call shutdown() to stop."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if os.path.exists(path):
        # a socket left over from a crash: refuse only if someone still answers on it
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.connect(path)
            s.close()
            raise OSError(f"{path} is in use by another process")
        except (ConnectionRefusedError, FileNotFoundError):
            os.unlink(path)
        finally:
            s.close()
    old = os.umask(0o117)
    try:
        srv = _UnixServer(path, BackendHandler)
    finally:
        os.umask(old)
    srv.ops = BackendOps(gw)
    threading.Thread(target=srv.serve_forever, name="backend-api", daemon=True).start()
    log.info("backend API for the S3 front end on unix:%s", path)
    return srv
