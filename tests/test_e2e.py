"""End-to-end tests against the fake tape library (no hardware needed).

Run:  python3 -m pytest -q tests/
The SigV4 client below is written independently of tapegw.s3auth, and the verifier is also
checked against the worked example from the AWS documentation.
"""
import hashlib
import hmac
import http.client
import json
import os
import random
import threading
import time
import urllib.request
from urllib.parse import quote

import pytest

from tapegw.config import Config, DriveCfg
from tapegw.drivers import parse_mtx_status
from tapegw.gateway import Gateway
from tapegw.s3auth import AuthError, verify_request
from tapegw.s3server import start_servers

AK, SK = "AKIATESTTESTTEST", "secretsecretsecretsecretsecret"
KiB, MiB = 1024, 1024 * 1024


# ----------------------------------------------------------------------------- unit tests

def test_sigv4_aws_documentation_vector():
    """GET Object with Range example from the AWS Signature V4 docs."""
    ak, sk = "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
    hdrs = {
        "host": "examplebucket.s3.amazonaws.com",
        "range": "bytes=0-9",
        "x-amz-content-sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "x-amz-date": "20130524T000000Z",
        "authorization": "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request,"
                         "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date,"
                         "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41",
    }
    now = 1369353600  # 2013-05-24T00:00:00Z
    assert verify_request(ak, sk, "GET", "/test.txt", hdrs, now=now).startswith("e3b0c442")
    bad = dict(hdrs, range="bytes=0-10")
    with pytest.raises(AuthError) as e:
        verify_request(ak, sk, "GET", "/test.txt", bad, now=now)
    assert e.value.code == "SignatureDoesNotMatch"
    with pytest.raises(AuthError) as e:
        verify_request(ak, sk, "GET", "/test.txt", hdrs, now=now + 3600)
    assert e.value.code == "RequestTimeTooSkewed"


def test_parse_mtx_status():
    text = """  Storage Changer /dev/sg5:2 Drives, 6 Slots ( 1 Import/Export )
Data Transfer Element 0:Full (Storage Element 3 Loaded):VolumeTag = 000003L9
Data Transfer Element 1:Empty
      Storage Element 1:Full :VolumeTag=000001L9
      Storage Element 2:Empty
      Storage Element 3:Empty
      Storage Element 4:Full :VolumeTag=000004L9
      Storage Element 5 IMPORT/EXPORT:Full :VolumeTag=000009L9
      Storage Element 6:Full
"""
    inv = parse_mtx_status(text)
    assert inv.slots == {"000001L9": 1, "000004L9": 4}
    assert inv.drives == {0: "000003L9", 1: None}
    assert inv.drive_source == {0: 3}
    assert inv.empty_slots == [2, 3]


# ----------------------------------------------------------------------------- client

def _h(k, m):
    return hmac.new(k, m.encode(), hashlib.sha256).digest()


class Client:
    def __init__(self, port, ak=AK, sk=SK, sign=True):
        self.port, self.ak, self.sk, self.sign = port, ak, sk, sign

    def _signed(self, method, path, query, headers, payload_hash):
        host = f"127.0.0.1:{self.port}"
        amzdate = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        hd = {k.lower(): v for k, v in headers.items()}
        hd.update({"host": host, "x-amz-date": amzdate, "x-amz-content-sha256": payload_hash})
        names = sorted(hd)
        creq = "\n".join([
            method, quote(path, safe="/-_.~"),
            "&".join(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in sorted(query.items())),
            "".join(f"{n}:{hd[n].strip()}\n" for n in names), ";".join(names), payload_hash])
        scope = f"{amzdate[:8]}/us-east-1/s3/aws4_request"
        sts = "\n".join(["AWS4-HMAC-SHA256", amzdate, scope, hashlib.sha256(creq.encode()).hexdigest()])
        k = _h(_h(_h(_h(("AWS4" + self.sk).encode(), amzdate[:8]), "us-east-1"), "s3"), "aws4_request")
        sig = hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()
        hd["authorization"] = (f"AWS4-HMAC-SHA256 Credential={self.ak}/{scope}, "
                               f"SignedHeaders={';'.join(names)}, Signature={sig}")
        return hd

    def request(self, method, path, query=None, body=b"", headers=None, payload_hash=None, raw_body=None,
                timeout=60):
        query, headers = query or {}, dict(headers or {})
        ph = payload_hash or hashlib.sha256(body).hexdigest()
        hd = self._signed(method, path, query, headers, ph) if self.sign else dict(headers)
        qs = "&".join(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in query.items())
        url = quote(path, safe="/-_.~") + (("?" + qs) if qs else "")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        conn.request(method, url, body=raw_body if raw_body is not None else (body or None), headers=hd)
        r = conn.getresponse()
        data = r.read()
        out = (r.status, {k.lower(): v for k, v in r.getheaders()}, data)
        conn.close()
        return out

    def put(self, bucket, key, body, **kw):
        return self.request("PUT", f"/{bucket}/{key}", body=body, **kw)

    def get(self, bucket, key, **kw):
        return self.request("GET", f"/{bucket}/{key}", **kw)


# ----------------------------------------------------------------------------- fixtures

@pytest.fixture
def make_gw(tmp_path):
    made = []

    def factory(**over):
        fake = tmp_path / f"fake{len(made)}"
        fake.mkdir()
        drives = [DriveCfg(i, f"/dev/null{i}", str(tmp_path / f"mnt{i}")) for i in range(over.pop("n_drives", 2))]
        base = dict(
            listen="127.0.0.1:0", admin_listen="127.0.0.1:0", access_key=AK, secret_key=SK,
            state_dir=str(tmp_path / f"state{len(made)}"), fake_root=str(fake),
            changer_driver="fake", ltfs_driver="fake",
            fake_tapes=["TAPE01L9", "TAPE02L9", "TAPE03L9"], fake_load_delay_s=0.2, fake_mount_delay_s=0.1,
            fake_tape_capacity=64 * MiB, tape_capacity_bytes=64 * MiB, tape_reserve_bytes=0,
            tape_full_threshold_bytes=64 * KiB, auto_format=True,
            batch_min_bytes=10**12, batch_max_age_s=10**6, poll_interval_s=0.1,
            cache_max_bytes=512 * MiB, min_residency_s=0, recall_timeout_s=30, idle_unmount_s=3600,
            recall_gather_s=0.5, recall_quiet_s=0.2,
            drives=drives)
        base.update(over)
        gw = Gateway(Config(**base))
        for bc in base["fake_tapes"]:
            gw.catalog.add_tape(bc, "new")
        gw.start()
        s3, admin = start_servers(gw)
        gw.s3_port, gw.admin_port = s3.server_address[1], admin.server_address[1]
        gw.client = Client(gw.s3_port)
        made.append((gw, s3, admin))
        return gw

    yield factory
    for gw, s3, admin in made:
        s3.shutdown()
        admin.shutdown()
        gw.stop()


def wait_for(cond, timeout=20, msg="condition"):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {msg}")


def flush_and_wait(gw, timeout=20):
    urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{gw.admin_port}/flush", method="POST", data=b""))
    wait_for(lambda: gw.catalog.stats(gw.cfg.copies)["staged_objects"] == 0, timeout=timeout,
             msg="migration to finish")


def eject_all(gw):
    """Put every cartridge back in its slot (cold library), as after idle_unmount_s."""
    lib = gw.library
    with lib.cond:
        drives = [d for d in lib.drives if not d.busy]
        for d in drives:
            d.busy = True
    for d in drives:
        if d.mounted:
            lib._unmount(d)
        if d.barcode:
            gw.changer.unload(d.cfg.index, d.barcode, lib.home.get(d.barcode))
            d.barcode = None
    with lib.cond:
        for d in drives:
            d.busy = False
        lib.cond.notify_all()


def blob(n, seed=0):
    return random.Random(seed).randbytes(n)


# ----------------------------------------------------------------------------- tests

def test_put_migrate_evict_recall(make_gw):
    gw = make_gw()
    c = gw.client
    assert c.request("PUT", "/vault")[0] == 200
    data = {f"file{i}.bin": blob(100 * KiB + i * 37_000, i) for i in range(5)}
    for k, v in data.items():
        st, h, _ = c.put("vault", k, v, headers={"x-amz-meta-owner": "alice", "Content-Type": "application/x-test"})
        assert st == 200 and h["etag"] == f'"{hashlib.md5(v).hexdigest()}"'

    st, h, body = c.get("vault", "file2.bin")          # served from disk cache
    assert st == 200 and body == data["file2.bin"]
    assert h["x-amz-meta-owner"] == "alice" and h["content-type"] == "application/x-test"
    assert gw.changer.loads == 0                        # nothing touched tape yet

    flush_and_wait(gw)
    tapes = {cp["barcode"] for k in data for o in [gw.catalog.get_object("vault", k)]
             for cp in gw.catalog.copies_of(o["id"])}
    assert len(tapes) == 1, "one batch -> one tape mount"
    bc = tapes.pop()
    root = os.path.join(gw.cfg.fake_root, "tapes", bc)
    assert os.listdir(os.path.join(root, "manifests")), "manifest written to tape"
    man = json.load(open(os.path.join(root, "manifests", os.listdir(os.path.join(root, "manifests"))[0])))
    assert {o["key"] for o in man["objects"]} == set(data)
    assert gw.catalog.get_tape(bc)["state"] == "active"      # blank tape was formatted and is in use
    assert gw.ltfs.formats == [bc]

    # evict everything: cache files vanish, objects remain on tape only
    gw.cache.evict_to(0)
    assert gw.catalog.cache_bytes() == 0
    assert not any(os.path.exists(gw.cache.path(gw.catalog.get_object("vault", k)["id"])) for k in data)

    eject_all(gw)
    loads_before = gw.changer.loads
    st, h, _ = c.request("HEAD", "/vault/file1.bin")
    assert st == 200 and int(h["content-length"]) == len(data["file1.bin"])
    assert gw.changer.loads == loads_before, "HEAD must not recall"

    # five concurrent GETs of evicted objects -> blocking GETs, one tape mount, correct bytes
    results = {}

    def fetch(k):
        results[k] = c.get("vault", k)

    ths = [threading.Thread(target=fetch, args=(k,)) for k in data]
    t0 = time.time()
    [t.start() for t in ths]
    [t.join() for t in ths]
    assert time.time() - t0 >= 0.2                      # had to wait for the robot
    for k, v in data.items():
        assert results[k][0] == 200 and results[k][2] == v, k
    assert gw.changer.loads - loads_before == 1, "recalls for one tape share a single mount"


def test_range_requests_on_tape_resident_object(make_gw):
    gw = make_gw()
    c = gw.client
    c.request("PUT", "/b1x")
    v = blob(300 * KiB, 7)
    c.put("b1x", "obj", v)
    flush_and_wait(gw)
    gw.cache.evict_to(0)
    st, h, body = c.get("b1x", "obj", headers={"Range": "bytes=1000-1999"})
    assert st == 206 and body == v[1000:2000] and h["content-range"] == f"bytes 1000-1999/{len(v)}"
    st, _, body = c.get("b1x", "obj", headers={"Range": "bytes=-500"})
    assert st == 206 and body == v[-500:]
    st, _, body = c.get("b1x", "obj", headers={"Range": f"bytes={len(v) - 10}-"})
    assert st == 206 and body == v[-10:]
    st, _, _ = c.get("b1x", "obj", headers={"Range": f"bytes={len(v)}-"})
    assert st == 416


def test_two_copies_on_different_tapes_and_failover(make_gw):
    gw = make_gw(copies=2)
    c = gw.client
    c.request("PUT", "/dual")
    data = {f"k{i}": blob(80 * KiB, 100 + i) for i in range(4)}
    for k, v in data.items():
        c.put("dual", k, v)
    flush_and_wait(gw)
    for k in data:
        bcs = [cp["barcode"] for cp in gw.catalog.copies_of(gw.catalog.get_object("dual", k)["id"])]
        assert len(bcs) == 2 and len(set(bcs)) == 2, bcs
    gw.cache.evict_to(0)
    # damage the first copy of k0 on tape (truncate): recall must fall back to the second copy
    o = gw.catalog.get_object("dual", "k0")
    first = gw.catalog.copies_of(o["id"])[0]
    p = os.path.join(gw.cfg.fake_root, "tapes", first["barcode"], first["path"])
    with open(p, "r+b") as f:
        f.truncate(1000)
    st, _, body = c.get("dual", "k0")
    assert st == 200 and body == data["k0"]


def test_tape_fills_and_spills_to_next_tape(make_gw):
    gw = make_gw(fake_tape_capacity=1 * MiB, tape_capacity_bytes=1 * MiB, tape_full_threshold_bytes=300 * KiB)
    c = gw.client
    c.request("PUT", "/spill")
    data = {f"o{i}": blob(400 * KiB, 200 + i) for i in range(5)}      # 2 MB > one 1 MiB tape
    for k, v in data.items():
        c.put("spill", k, v)
    flush_and_wait(gw)
    used = {cp["barcode"] for k in data for cp in gw.catalog.copies_of(gw.catalog.get_object("spill", k)["id"])}
    assert len(used) >= 2
    assert any(t["state"] == "full" for t in gw.catalog.list_tapes())
    gw.cache.evict_to(0)
    for k, v in data.items():
        assert c.get("spill", k)[2] == v


def test_listing(make_gw):
    gw = make_gw()
    c = gw.client
    c.request("PUT", "/lst")
    for k in ["a/1.txt", "a/2.txt", "b/1.txt", "c.txt", "d e+f.txt"]:
        c.put("lst", k, b"x")
    st, _, xml = c.request("GET", "/lst", query={"list-type": "2", "delimiter": "/", "encoding-type": "url"})
    x = xml.decode()
    assert st == 200 and "<Prefix>a/</Prefix>" in x and "<Prefix>b/</Prefix>" in x
    assert "<Key>c.txt</Key>" in x and "<Key>d+e%2Bf.txt</Key>" in x and "<KeyCount>4</KeyCount>" in x
    st, _, xml = c.request("GET", "/lst", query={"list-type": "2", "prefix": "a/"})
    assert xml.decode().count("<Key>") == 2
    # pagination
    seen, token = [], None
    while True:
        q = {"list-type": "2", "max-keys": "2"}
        if token:
            q["continuation-token"] = token
        st, _, xml = c.request("GET", "/lst", query=q)
        x = xml.decode()
        seen += [p.split("</Key>")[0] for p in x.split("<Key>")[1:]]
        if "<IsTruncated>true</IsTruncated>" not in x:
            break
        token = x.split("<NextContinuationToken>")[1].split("<")[0]
    assert seen == sorted(["a/1.txt", "a/2.txt", "b/1.txt", "c.txt", "d e+f.txt"])
    # delimiter pagination must not repeat prefixes
    pages, token = [], None
    while True:
        q = {"list-type": "2", "delimiter": "/", "max-keys": "1"}
        if token:
            q["continuation-token"] = token
        _, _, xml = c.request("GET", "/lst", query=q)
        x = xml.decode()
        pages.append(x.count("<CommonPrefixes>") * "P" + x.count("<Contents>") * "C")
        if "<IsTruncated>true</IsTruncated>" not in x:
            break
        token = x.split("<NextContinuationToken>")[1].split("<")[0]
    assert pages == ["P", "P", "C", "C"]
    st, _, xml = c.request("GET", "/")
    assert b"<Name>lst</Name>" in xml


def test_multipart_overwrite_delete(make_gw):
    gw = make_gw()
    c = gw.client
    c.request("PUT", "/mpu")
    parts = [blob(300 * KiB, 300 + i) for i in range(3)]
    st, _, x = c.request("POST", "/mpu/big", query={"uploads": ""})
    uid = x.decode().split("<UploadId>")[1].split("<")[0]
    etags = []
    for i, p in enumerate(parts, 1):
        st, h, _ = c.request("PUT", "/mpu/big", query={"partNumber": str(i), "uploadId": uid}, body=p)
        assert st == 200
        etags.append(h["etag"])
    body = "<CompleteMultipartUpload>" + "".join(
        f"<Part><PartNumber>{i}</PartNumber><ETag>{e}</ETag></Part>" for i, e in enumerate(etags, 1)) + \
        "</CompleteMultipartUpload>"
    st, _, x = c.request("POST", "/mpu/big", query={"uploadId": uid}, body=body.encode())
    assert st == 200
    want_etag = hashlib.md5(b"".join(hashlib.md5(p).digest() for p in parts)).hexdigest() + "-3"
    assert want_etag in x.decode()
    assert c.get("mpu", "big")[2] == b"".join(parts)
    # abort
    _, _, x = c.request("POST", "/mpu/zzz", query={"uploads": ""})
    uid2 = x.decode().split("<UploadId>")[1].split("<")[0]
    assert c.request("DELETE", "/mpu/zzz", query={"uploadId": uid2})[0] == 204
    assert c.request("PUT", "/mpu/zzz", query={"partNumber": "1", "uploadId": uid2}, body=b"x")[0] == 404

    # overwrite after migration: old tape copy becomes dead space, new data served
    flush_and_wait(gw)
    old = gw.catalog.get_object("mpu", "big")
    bc = gw.catalog.copies_of(old["id"])[0]["barcode"]
    c.put("mpu", "big", b"new content")
    assert c.get("mpu", "big")[2] == b"new content"
    assert gw.catalog.get_tape(bc)["dead_bytes"] == old["size"]
    assert not os.path.exists(gw.cache.path(old["id"]))

    # delete, multi-delete, bucket-not-empty
    assert c.request("DELETE", "/mpu").__getitem__(0) == 409
    c.put("mpu", "x1", b"1")
    c.put("mpu", "x2", b"2")
    st, _, x = c.request("POST", "/mpu", query={"delete": ""},
                         body=b"<Delete><Object><Key>x1</Key></Object><Object><Key>x2</Key></Object></Delete>")
    assert st == 200 and x.decode().count("<Deleted>") == 2
    assert c.get("mpu", "x1")[0] == 404
    assert c.request("DELETE", "/mpu/big")[0] == 204
    assert c.request("DELETE", "/mpu")[0] == 204
    assert c.request("HEAD", "/mpu")[0] == 404


def test_auth(make_gw):
    gw = make_gw()
    c = gw.client
    c.request("PUT", "/sec")
    assert c.put("sec", "k", b"data")[0] == 200
    bad = Client(gw.s3_port, sk="wrong" * 8)
    st, _, x = bad.get("sec", "k")
    assert st == 403 and b"SignatureDoesNotMatch" in x
    st, _, x = Client(gw.s3_port, ak="AKIAOTHEROTHEROTHE").get("sec", "k")
    assert st == 403 and b"InvalidAccessKeyId" in x
    st, _, x = Client(gw.s3_port, sign=False).get("sec", "k")
    assert st == 403 and b"AccessDenied" in x
    # declared payload hash that does not match the body
    st, _, x = c.request("PUT", "/sec/k2", body=b"hello", payload_hash=hashlib.sha256(b"other").hexdigest())
    assert st == 400 and b"XAmzContentSHA256Mismatch" in x
    assert c.get("sec", "k2")[0] == 404
    # Content-MD5 mismatch
    import base64
    st, _, x = c.put("sec", "k3", b"hello", headers={"Content-MD5": base64.b64encode(b"\0" * 16).decode()})
    assert st == 400 and b"BadDigest" in x

    # aws-chunked streaming upload (what the AWS CLI / SDKs send)
    payload = blob(200 * KiB, 9)
    chunks, body = [payload[:65536], payload[65536:131072], payload[131072:], b""], b""
    for ch in chunks:
        body += f"{len(ch):x};chunk-signature={'0' * 64}\r\n".encode() + ch + b"\r\n"
    st, _, x = c.request("PUT", "/sec/streamed", raw_body=body, payload_hash="STREAMING-AWS4-HMAC-SHA256-PAYLOAD",
                         headers={"x-amz-decoded-content-length": str(len(payload)), "Content-Encoding": "aws-chunked"})
    assert st == 200, x
    assert c.get("sec", "streamed")[2] == payload

    # unsigned-trailer streaming variant
    body = b"".join(f"{len(ch):x}\r\n".encode() + ch + b"\r\n" for ch in chunks) + b"x-amz-checksum-crc32:AAAAAA==\r\n\r\n"
    st, _, x = c.request("PUT", "/sec/trailer", raw_body=body, payload_hash="STREAMING-UNSIGNED-PAYLOAD-TRAILER",
                         headers={"x-amz-decoded-content-length": str(len(payload)), "Content-Encoding": "aws-chunked"})
    assert st == 200, x
    assert c.get("sec", "trailer")[2] == payload


def test_backpressure_when_cache_full_of_unmigrated_data(make_gw):
    gw = make_gw(cache_max_bytes=1 * MiB)
    c = gw.client
    c.request("PUT", "/full")
    assert c.put("full", "a", blob(700 * KiB, 1))[0] == 200
    st, h, x = c.put("full", "b", blob(700 * KiB, 2))
    assert st == 503 and b"SlowDown" in x and "retry-after" in h
    # the refusal triggered a flush; once data is on tape it becomes evictable and the retry succeeds
    wait_for(lambda: gw.catalog.stats(1)["staged_objects"] == 0, msg="auto flush")
    assert c.put("full", "b", blob(700 * KiB, 2))[0] == 200


def test_offline_tape_fails_fast(make_gw):
    gw = make_gw()
    c = gw.client
    c.request("PUT", "/off")
    c.put("off", "k", blob(50 * KiB, 5))
    flush_and_wait(gw)
    bc = gw.catalog.copies_of(gw.catalog.get_object("off", "k")["id"])[0]["barcode"]
    gw.cache.evict_to(0)
    eject_all(gw)
    with gw.changer.lock:                 # "export" the cartridge from the library
        gw.changer.slots.pop(bc)
    gw.library.refresh()
    t0 = time.time()
    st, _, x = c.get("off", "k")
    assert st == 503 and bc.encode() in x and time.time() - t0 < 5


def test_restore_prefetch_then_get(make_gw):
    gw = make_gw()
    c = gw.client
    c.request("PUT", "/pre")
    v = blob(60 * KiB, 11)
    c.put("pre", "k", v)
    flush_and_wait(gw)
    gw.cache.evict_to(0)
    o = gw.catalog.get_object("pre", "k")
    st, _, _ = c.request("POST", "/pre/k", query={"restore": ""}, body=b"<RestoreRequest><Days>1</Days></RestoreRequest>")
    assert st == 202
    wait_for(lambda: os.path.exists(gw.cache.path(o["id"])), msg="prefetch")
    loads = gw.changer.loads
    assert c.get("pre", "k")[2] == v and gw.changer.loads == loads


def test_automatic_batching_by_size_and_restart_persistence(make_gw, tmp_path):
    gw = make_gw(batch_min_bytes=500 * KiB)
    c = gw.client
    c.request("PUT", "/auto")
    c.put("auto", "a", blob(200 * KiB, 1))
    time.sleep(0.5)
    assert gw.catalog.stats(1)["staged_objects"] == 1, "below threshold: stays on disk"
    c.put("auto", "b", blob(200 * KiB, 2))
    c.put("auto", "c", blob(200 * KiB, 3))
    wait_for(lambda: gw.catalog.stats(1)["staged_objects"] == 0, msg="size-triggered migration")
    # a fresh Gateway on the same state sees the catalog and can recall
    gw.cache.evict_to(0)
    gw.migrator.stop()
    cfg = gw.cfg
    gw2 = Gateway(cfg)
    gw2.changer = gw.changer      # same "hardware"
    gw2.ltfs, gw2.library.ltfs, gw2.library.changer = gw.ltfs, gw.ltfs, gw.changer
    assert gw2.catalog.get_object("auto", "b") is not None


# ----------------------------------------------------------------------------- LTFS-guide driven behaviour

def test_ltfs_command_templates_follow_the_quantum_guide():
    """mkltfs -s takes a 6-character serial; the default must not force-reformat (-f);
    ltfs options come from the guide (-o devname=...)."""
    from tapegw.drivers import RealLtfs
    import re
    cfg = Config(ltfs_mount_cmd="ltfs -f -o devname={devname} -o sync_type=unmount -o work_directory=/var/tmp/w{index} {mountpoint}")
    ltfs = RealLtfs(cfg)
    d = DriveCfg(1, "/dev/sg7", "/mnt/ltfs/drive1")
    assert ltfs._fmt(cfg.ltfs_format_cmd, d, "000101L9") == ["mkltfs", "-d", "/dev/sg7", "-s", "000101", "-n", "000101L9"]
    assert "-f" not in ltfs._fmt(Config().ltfs_format_cmd, d, "000101L9")
    assert ltfs._fmt(cfg.ltfs_mount_cmd, d, "000101L9") == [
        "ltfs", "-f", "-o", "devname=/dev/sg7", "-o", "sync_type=unmount", "-o", "work_directory=/var/tmp/w1",
        "/mnt/ltfs/drive1"]
    assert ltfs._fmt(Config().ltfs_umount_cmd, d) == ["fusermount", "-u", "/mnt/ltfs/drive1"]
    # the pattern used to find a daemonized ltfs after unmount
    pat = rf"(^|/)ltfs .*{re.escape(d.mountpoint)}( |$)"
    assert re.search(pat, "/usr/bin/ltfs -o devname=/dev/sg7 /mnt/ltfs/drive1")
    assert not re.search(pat, "fusermount -u /mnt/ltfs/drive1")
    assert not re.search(pat, "/usr/bin/ltfs -o devname=/dev/sg8 /mnt/ltfs/drive10")


def test_eject_on_unmount_returns_cartridges_to_slots(make_gw):
    gw = make_gw(ltfs_eject_on_unmount=True)
    c = gw.client
    c.request("PUT", "/ejt")
    data = {f"k{i}": blob(70 * KiB, 400 + i) for i in range(3)}
    for k, v in data.items():
        c.put("ejt", k, v)
    flush_and_wait(gw)
    wait_for(lambda: all(b is None for b in gw.changer.drives.values()), msg="cartridge back in its slot")
    assert len(gw.changer.slots) == 3 and gw.ltfs.mounted == {}
    gw.cache.evict_to(0)
    for k, v in data.items():                       # cold recall through a fresh load + mount
        assert c.get("ejt", k)[2] == v
    assert gw.changer.loads == 2                    # one load for the write, one for the recall


def test_read_only_tape_is_skipped_and_marked_full(make_gw):
    """LTFS mounts near-full cartridges read-only; the writer must move on to another cartridge."""
    gw = make_gw()
    gw.ltfs.readonly_tapes.add("TAPE01L9")
    c = gw.client
    c.request("PUT", "/rdo")
    data = {f"k{i}": blob(50 * KiB, 500 + i) for i in range(3)}
    for k, v in data.items():
        c.put("rdo", k, v)
    flush_and_wait(gw)
    assert gw.catalog.get_tape("TAPE01L9")["state"] == "full"
    for k in data:
        bcs = [cp["barcode"] for cp in gw.catalog.copies_of(gw.catalog.get_object("rdo", k)["id"])]
        assert bcs == ["TAPE02L9"]
    gw.cache.evict_to(0)
    assert all(c.get("rdo", k)[2] == v for k, v in data.items())


# ----------------------------------------------------------------------------- parallel writers (3 drives)

def _track_writer_concurrency(gw):
    st = {"cur": 0, "max": 0}
    lock = threading.Lock()
    orig = gw.migrator._write_batch

    def wrapped(*a):
        with lock:
            st["cur"] += 1
            st["max"] = max(st["max"], st["cur"])
        try:
            return orig(*a)
        finally:
            with lock:
                st["cur"] -= 1

    gw.migrator._write_batch = wrapped
    return st


def test_parallel_writers_use_separate_tapes_and_leave_a_drive_free(make_gw):
    gw = make_gw(n_drives=3, batch_min_bytes=100 * KiB)
    assert gw.migrator.max_writers == 2                 # 3 drives -> 2 writers, 1 kept for recalls
    st = _track_writer_concurrency(gw)
    c = gw.client
    c.request("PUT", "/par")
    data = {f"o{i}": blob(300 * KiB, 600 + i) for i in range(6)}
    for k, v in data.items():
        c.put("par", k, v)
    flush_and_wait(gw)
    assert st["max"] == 2, st
    per_obj = {k: [cp["barcode"] for cp in gw.catalog.copies_of(gw.catalog.get_object("par", k)["id"])] for k in data}
    assert all(len(v) == 1 for v in per_obj.values()), per_obj          # exactly one copy each, no duplicates
    assert len({v[0] for v in per_obj.values()}) == 2                    # split across two cartridges
    gw.cache.evict_to(0)
    assert all(c.get("par", k)[2] == v for k, v in data.items())


def test_parallel_writers_keep_two_copies_on_different_tapes(make_gw):
    gw = make_gw(n_drives=3, copies=2, batch_min_bytes=100 * KiB)
    c = gw.client
    c.request("PUT", "/par2")
    data = {f"o{i}": blob(200 * KiB, 700 + i) for i in range(6)}
    for k, v in data.items():
        c.put("par2", k, v)
    flush_and_wait(gw)
    for k in data:
        bcs = [cp["barcode"] for cp in gw.catalog.copies_of(gw.catalog.get_object("par2", k)["id"])]
        assert len(bcs) == 2 and len(set(bcs)) == 2, (k, bcs)


def test_recall_gets_a_drive_while_both_writers_are_busy(make_gw):
    gw = make_gw(n_drives=3, batch_min_bytes=100 * KiB)
    c = gw.client
    c.request("PUT", "/rcl")
    first = blob(120 * KiB, 800)
    c.put("rcl", "old", first)
    flush_and_wait(gw)
    a = gw.catalog.copies_of(gw.catalog.get_object("rcl", "old")["id"])[0]["barcode"]
    gw.catalog.set_tape_state(a, "full")                # writers must use the other two cartridges
    gw.cache.evict_to(0)
    eject_all(gw)

    release = threading.Event()
    blocked = []
    orig_unmount = gw.ltfs.unmount

    def slow_unmount(drive):                            # hold the writers' drives (index write "takes long")
        if threading.current_thread().name.startswith("writer-"):
            blocked.append(drive.index)
            release.wait(30)
        return orig_unmount(drive)

    gw.ltfs.unmount = slow_unmount
    for i in range(4):
        c.put("rcl", f"new{i}", blob(300 * KiB, 810 + i))
    urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{gw.admin_port}/flush", method="POST", data=b""))
    wait_for(lambda: len(blocked) == 2, msg="both writers holding a drive")
    t0 = time.time()
    st, _, body = c.get("rcl", "old")                   # cold recall while 2 of 3 drives are tied up
    elapsed = time.time() - t0
    release.set()
    assert st == 200 and body == first and elapsed < 10
    wait_for(lambda: gw.catalog.stats(1)["staged_objects"] == 0, msg="writers to finish")


# ----------------------------------------------------------------------------- parallel copies

def _copies(gw, bucket, k):
    return [cp["barcode"] for cp in gw.catalog.copies_of(gw.catalog.get_object(bucket, k)["id"])]


def test_parallel_copies_write_both_tapes_in_one_job(make_gw):
    gw = make_gw(n_drives=3, copies=2, batch_min_bytes=100 * KiB)
    assert gw.cfg.copy_mode == "parallel" and gw.migrator.max_writers == 2
    calls = {"par": 0, "seq": 0, "max_mounted": 0}
    orig_par, orig_seq = gw.migrator._write_parallel, gw.migrator._write_batch

    def par(*a):
        calls["par"] += 1
        return orig_par(*a)

    def seq(*a):
        calls["seq"] += 1
        return orig_seq(*a)

    gw.migrator._write_parallel, gw.migrator._write_batch = par, seq
    orig_commit = gw.library.ltfs.unmount

    def unmount(drive):
        calls["max_mounted"] = max(calls["max_mounted"], sum(1 for d in gw.library.drives if d.mounted))
        return orig_commit(drive)

    gw.library.ltfs.unmount = unmount
    c = gw.client
    c.request("PUT", "/pcopy")
    data = {f"o{i}": blob(250 * KiB, 900 + i) for i in range(5)}
    for k, v in data.items():
        c.put("pcopy", k, v)
    flush_and_wait(gw)
    assert calls["par"] == 1 and calls["seq"] == 0, calls
    assert calls["max_mounted"] == 2, calls                       # both tapes mounted at the same time
    tapes = set()
    for k in data:
        bcs = _copies(gw, "pcopy", k)
        assert len(bcs) == 2 and len(set(bcs)) == 2, (k, bcs)
        tapes |= set(bcs)
    assert len(tapes) == 2                                        # one batch -> the same two cartridges
    # both copies are complete and readable: read every object from each tape in turn
    for bad in sorted(tapes):
        gw.cache.evict_to(0)
        gw.catalog.set_tape_state(bad, "retired")
        orig_present = gw.library.is_present
        gw.library.is_present = lambda bc, _b=bad, _o=orig_present: bc != _b and _o(bc)
        try:
            assert all(c.get("pcopy", k)[2] == v for k, v in data.items())
        finally:
            gw.library.is_present = orig_present
            gw.catalog.set_tape_state(bad, "active")


def test_parallel_copies_survive_a_tape_that_cannot_be_mounted(make_gw):
    gw = make_gw(n_drives=3, copies=2, batch_min_bytes=100 * KiB)
    failed = {}
    orig_mount = gw.library.ltfs.mount

    def mount(drive, barcode):
        if not failed:
            failed["bc"] = barcode
            raise RuntimeError("simulated mount failure")
        return orig_mount(drive, barcode)

    gw.library.ltfs.mount = mount
    c = gw.client
    c.request("PUT", "/pfail")
    data = {f"o{i}": blob(200 * KiB, 950 + i) for i in range(4)}
    for k, v in data.items():
        c.put("pfail", k, v)
    flush_and_wait(gw, timeout=60)
    assert failed.get("bc")                                       # the failure really happened
    for k in data:
        bcs = _copies(gw, "pfail", k)
        assert len(bcs) == 2 and len(set(bcs)) == 2, (k, bcs)     # the missing copy was written later
    gw.cache.evict_to(0)
    assert all(c.get("pfail", k)[2] == v for k, v in data.items())


def test_parallel_copies_tape_readonly_drops_out_and_copy_goes_elsewhere(make_gw):
    gw = make_gw(n_drives=3, copies=2, batch_min_bytes=100 * KiB)
    gw.library.ltfs.readonly_tapes.add("TAPE01L9")
    c = gw.client
    c.request("PUT", "/prdo")
    data = {f"o{i}": blob(200 * KiB, 980 + i) for i in range(4)}
    for k, v in data.items():
        c.put("prdo", k, v)
    flush_and_wait(gw, timeout=60)
    assert gw.catalog.get_tape("TAPE01L9")["state"] == "full"
    for k in data:
        assert sorted(_copies(gw, "prdo", k)) == ["TAPE02L9", "TAPE03L9"], k


# ----------------------------------------------------------------------------- folder restore

def _admin_req(gw, method, path, port=None):
    url = f"http://127.0.0.1:{port or gw.admin_port}{path}"
    req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_restore_folder_reads_tape_only_objects_back_into_cache(make_gw):
    gw = make_gw(batch_min_bytes=100 * KiB)
    c = gw.client
    c.request("PUT", "/rest")
    data = {f"proj/a/f{i}": blob(150 * KiB, 1100 + i) for i in range(4)}
    data["proj/b/g"] = blob(150 * KiB, 1200)
    data["other/x"] = blob(150 * KiB, 1201)
    for k, v in data.items():
        c.put("rest", k, v)
    flush_and_wait(gw)
    gw.cache.evict_to(0)
    eject_all(gw)
    assert not any(gw.catalog.get_object("rest", k)["in_cache"] for k in data)
    st, plan = _admin_req(gw, "GET", "/restore?bucket=rest&prefix=proj/")
    assert st == 200 and plan["objects"] == 5 and plan["to_restore"] == 5 and plan["already_cached"] == 0
    st, r = _admin_req(gw, "POST", "/restore?bucket=rest&prefix=proj/")
    assert st == 202, r
    wait_for(lambda: _admin_req(gw, "GET", f"/restores?job={r['job']}")[1]["state"] in ("done", "failed"),
             timeout=30, msg="restore job")
    j = _admin_req(gw, "GET", f"/restores?job={r['job']}")[1]
    assert j["state"] == "done" and j["restored"] == 5 and j["failed"] == 0, j
    for k in data:
        assert gw.catalog.get_object("rest", k)["in_cache"] == (k.startswith("proj/")), k
    # single file, exact match only
    st, r2 = _admin_req(gw, "POST", "/restore?bucket=rest&prefix=other/x&exact=1")
    assert st == 202 and r2["plan"]["to_restore"] == 1
    # nothing left to do: a job that finishes at once
    st, r3 = _admin_req(gw, "POST", "/restore?bucket=rest&prefix=proj/")
    assert st == 202 and r3["plan"]["to_restore"] == 0
    assert all(c.get("rest", k)[2] == v for k, v in data.items())


def test_restore_refuses_more_than_the_cache_can_hold(make_gw):
    gw = make_gw(batch_min_bytes=100 * KiB, cache_max_bytes=1 * MiB)
    c = gw.client
    c.request("PUT", "/rbig")
    for i in range(6):
        c.put("rbig", f"k{i}", blob(200 * KiB, 1300 + i))
        flush_and_wait(gw)
    gw.cache.evict_to(0)
    st, r = _admin_req(gw, "POST", "/restore?bucket=rbig&prefix=")
    assert st == 409 and "disk cache" in r["error"], r


def test_restore_on_ui_port_needs_permission(make_gw):
    gw = make_gw(ui_listen="127.0.0.1:0")
    from tapegw.s3server import UIHandler, _Server, _bind
    ui = _Server(_bind("127.0.0.1:0"), UIHandler)
    ui.gw = gw
    threading.Thread(target=ui.serve_forever, daemon=True).start()
    port = ui.server_address[1]
    gw.client.request("PUT", "/ruip")
    try:
        assert _admin_req(gw, "GET", "/restores", port)[1]["allowed"] is False
        assert _admin_req(gw, "POST", "/restore?bucket=ruip&prefix=", port)[0] == 403
        gw.cfg.ui_allow_restore = True
        assert _admin_req(gw, "GET", "/restores", port)[1]["allowed"] is True
        assert _admin_req(gw, "POST", "/restore?bucket=ruip&prefix=", port)[0] == 404   # allowed; bucket empty
        assert _admin_req(gw, "POST", "/flush", port)[0] == 403                           # still read-only otherwise
    finally:
        ui.shutdown()


def test_bucket_rename(make_gw):
    gw = make_gw(copies=1, batch_min_bytes=100 * KiB)
    c = gw.client
    c.request("PUT", "/pilot")
    data = {"a/x": blob(150 * KiB, 1400), "b": blob(150 * KiB, 1401)}
    for k, v in data.items():
        c.put("pilot", k, v)
    flush_and_wait(gw)
    assert _admin_req(gw, "POST", "/bucket/rename?from=pilot&to=Starfish")[0] == 400   # uppercase is invalid
    c.request("PUT", "/taken")
    assert _admin_req(gw, "POST", "/bucket/rename?from=pilot&to=taken")[0] == 409
    assert _admin_req(gw, "POST", "/bucket/rename?from=nope&to=starfish")[0] == 404
    st, r = _admin_req(gw, "POST", "/bucket/rename?from=pilot&to=starfish")
    assert st == 200 and r["objects"] == 2
    assert c.request("GET", "/pilot/b")[0] == 404
    gw.cache.evict_to(0)
    assert all(c.get("starfish", k)[2] == v for k, v in data.items())                # also from tape
    assert gw.catalog._all("SELECT old, new FROM bucket_renames", ()) == [{"old": "pilot", "new": "starfish"}]


def test_status_reports_the_running_version(make_gw):
    gw = make_gw()
    s = json.load(urllib.request.urlopen(f"http://127.0.0.1:{gw.admin_port}/status"))
    want = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "VERSION")).read().strip()
    assert s["version"] == want
