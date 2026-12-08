"""End-to-end: S3 client -> versitygw + tapegw plugin -> tapegw (fake library).

Needs the built binaries; skipped otherwise:
    VGW_BIN=/opt/tapegw/libexec/versitygw VGW_PLUGIN=/opt/tapegw/libexec/tapegw.so \
        python3 -m pytest -q tests/test_versitygw_plugin.py
"""
import base64
import hashlib
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import zlib

import pytest

from tapegw.config import Config, DriveCfg
from tapegw.gateway import Gateway
from tapegw.s3server import start_servers

from test_e2e import AK, SK, KiB, MiB, Client, blob, eject_all, flush_and_wait

VGW_BIN, VGW_PLUGIN = os.environ.get("VGW_BIN"), os.environ.get("VGW_PLUGIN")
pytestmark = pytest.mark.skipif(not (VGW_BIN and VGW_PLUGIN), reason="set VGW_BIN and VGW_PLUGIN")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture
def stack(tmp_path):
    sockdir = tempfile.mkdtemp(prefix="tgw", dir="/tmp")
    sock = os.path.join(sockdir, "backend.sock")
    fake = tmp_path / "fake"
    fake.mkdir()
    drives = [DriveCfg(i, f"/dev/null{i}", str(tmp_path / f"mnt{i}")) for i in range(2)]
    cfg = Config(
        s3_frontend="versitygw", backend_socket=sock, admin_listen="127.0.0.1:0",
        state_dir=str(tmp_path / "state"), fake_root=str(fake), changer_driver="fake", ltfs_driver="fake",
        copies=2, fake_tapes=["TAPE01L9", "TAPE02L9", "TAPE03L9"], fake_load_delay_s=0.1,
        fake_mount_delay_s=0.05, fake_tape_capacity=256 * MiB, tape_capacity_bytes=256 * MiB,
        tape_reserve_bytes=0, tape_full_threshold_bytes=64 * KiB, auto_format=True,
        batch_min_bytes=10**12, batch_max_age_s=10**6, poll_interval_s=0.1, cache_max_bytes=512 * MiB,
        min_residency_s=0, recall_timeout_s=30, idle_unmount_s=3600, drives=drives)
    gw = Gateway(cfg)
    for bc in cfg.fake_tapes:
        gw.catalog.add_tape(bc, "new")
    gw.start()
    backend, admin = start_servers(gw)
    gw.admin_port = admin.server_address[1]
    gw.backend = backend

    pcfg = tmp_path / "tapegw-plugin.conf"
    pcfg.write_text(f"# test\nsocket = {sock}\nfsync = false\n")
    port = free_port()
    log = open(tmp_path / "vgw.log", "w")
    proc = subprocess.Popen([VGW_BIN, "--port", f"127.0.0.1:{port}", "--access", AK, "--secret", SK,
                             "--region", "us-east-1", "plugin", "-c", str(pcfg), VGW_PLUGIN],
                            stdout=log, stderr=subprocess.STDOUT)
    end = time.time() + 30
    while time.time() < end:
        if proc.poll() is not None:
            raise AssertionError("versitygw exited: " + (tmp_path / "vgw.log").read_text()[-3000:])
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            break
        except OSError:
            time.sleep(0.1)
    gw.client = Client(port)
    gw.vgw_log = tmp_path / "vgw.log"
    yield gw
    proc.terminate()
    proc.wait(10)
    gw.backend.shutdown()
    gw.backend.server_close()
    admin.shutdown()
    gw.stop()
    shutil.rmtree(sockdir, ignore_errors=True)


def keys_of(body):
    return re.findall(rb"<Key>([^<]*)</Key>", body)


def test_basic_object_lifecycle(stack):
    c = stack.client
    assert c.request("PUT", "/starfish")[0] == 200
    st, h, body = c.request("GET", "/")
    assert st == 200 and b"<Name>starfish</Name>" in body
    assert c.request("PUT", "/starfish")[0] == 409                    # BucketAlreadyOwnedByYou

    data = blob(300 * KiB, 1)
    st, h, _ = c.put("starfish", "dir/a.bin", data, headers={"Content-Type": "application/x-test",
                                                               "x-amz-meta-origin": "lustre"})
    assert st == 200 and h["etag"] == f'"{hashlib.md5(data).hexdigest()}"'
    st, h, body = c.get("starfish", "dir/a.bin")
    assert st == 200 and body == data
    assert h["content-type"] == "application/x-test" and h["x-amz-meta-origin"] == "lustre"
    st, h, body = c.get("starfish", "dir/a.bin", headers={"Range": "bytes=10-19"})
    assert st == 206 and body == data[10:20] and h["content-range"] == f"bytes 10-19/{len(data)}"
    st, h, _ = c.request("HEAD", "/starfish/dir/a.bin")
    assert st == 200 and int(h["content-length"]) == len(data)
    st, h, _ = c.get("starfish", "dir/a.bin", headers={"If-None-Match": f'"{hashlib.md5(data).hexdigest()}"'})
    assert st == 304
    st, _, body = c.put("starfish", "dir/a.bin", b"x", headers={"If-None-Match": "*"})
    assert st == 412, body

    c.put("starfish", "dir/b.bin", b"b")
    c.put("starfish", "top.txt", b"t")
    st, _, body = c.request("GET", "/starfish", query={"list-type": "2", "delimiter": "/"})
    assert st == 200 and keys_of(body) == [b"top.txt"] and b"<Prefix>dir/</Prefix>" in body
    st, _, body = c.request("GET", "/starfish", query={"list-type": "2", "max-keys": "2"})
    assert keys_of(body) == [b"dir/a.bin", b"dir/b.bin"] and b"<IsTruncated>true</IsTruncated>" in body
    token = re.search(rb"<NextContinuationToken>([^<]*)<", body).group(1).decode()
    st, _, body = c.request("GET", "/starfish", query={"list-type": "2", "continuation-token": token})
    assert keys_of(body) == [b"top.txt"]

    assert c.request("DELETE", "/starfish/top.txt")[0] == 204
    assert c.get("starfish", "top.txt")[0] == 404
    assert c.request("DELETE", "/starfish")[0] == 409                  # BucketNotEmpty


def test_multipart_upload(stack):
    c = stack.client
    c.request("PUT", "/starfish")
    st, _, body = c.request("POST", "/starfish/big.tar", query={"uploads": ""})
    assert st == 200, body
    uid = re.search(rb"<UploadId>([^<]+)<", body).group(1).decode()
    parts = [blob(5 * MiB, 11), blob(5 * MiB, 12), blob(777, 13)]
    etags = []
    for n, d in enumerate(parts, 1):
        st, h, body = c.request("PUT", "/starfish/big.tar", query={"partNumber": str(n), "uploadId": uid}, body=d)
        assert st == 200, body
        etags.append(h["etag"])
    st, _, body = c.request("GET", "/starfish/big.tar", query={"uploadId": uid})
    assert st == 200 and body.count(b"<PartNumber>") == 3
    xml = "<CompleteMultipartUpload>" + "".join(
        f"<Part><PartNumber>{n}</PartNumber><ETag>{e}</ETag></Part>" for n, e in enumerate(etags, 1)) \
        + "</CompleteMultipartUpload>"
    st, _, body = c.request("POST", "/starfish/big.tar", query={"uploadId": uid}, body=xml.encode())
    assert st == 200, body
    want = hashlib.md5(b"".join(hashlib.md5(d).digest() for d in parts)).hexdigest() + "-3"
    assert want.encode() in body
    st, _, got = c.get("starfish", "big.tar")
    assert st == 200 and got == b"".join(parts)


def test_streaming_upload_with_trailing_checksum(stack):
    """What current AWS SDKs and the AWS CLI send by default: aws-chunked + CRC32 trailer."""
    c = stack.client
    c.request("PUT", "/starfish")
    data = blob(200 * KiB, 5)
    crc = base64.b64encode(zlib.crc32(data).to_bytes(4, "big")).decode()
    chunks = b""
    for i in range(0, len(data), 64 * KiB):
        part = data[i:i + 64 * KiB]
        chunks += f"{len(part):x}\r\n".encode() + part + b"\r\n"
    chunks += b"0\r\n" + f"x-amz-checksum-crc32:{crc}\r\n\r\n".encode()
    hdr = {"Content-Encoding": "aws-chunked", "x-amz-decoded-content-length": str(len(data)),
           "x-amz-trailer": "x-amz-checksum-crc32", "Content-Length": str(len(chunks))}
    st, h, body = c.request("PUT", "/starfish/streamed.bin", headers=hdr,
                            payload_hash="STREAMING-UNSIGNED-PAYLOAD-TRAILER", raw_body=chunks)
    assert st == 200, body
    assert h.get("x-amz-checksum-crc32") == crc
    st, h, got = c.get("starfish", "streamed.bin", headers={"x-amz-checksum-mode": "ENABLED"})
    assert got == data and h.get("x-amz-checksum-crc32") == crc
    assert "aws-chunked" not in h.get("content-encoding", "")

    bad = chunks.replace(crc.encode(), base64.b64encode(b"\0\0\0\0"))
    st, _, body = c.request("PUT", "/starfish/bad.bin", headers=hdr,
                            payload_hash="STREAMING-UNSIGNED-PAYLOAD-TRAILER", raw_body=bad)
    assert st == 400, body
    assert c.request("HEAD", "/starfish/bad.bin")[0] == 404


def test_tape_round_trip_through_versitygw(stack):
    gw, c = stack, stack.client
    c.request("PUT", "/starfish")
    data = {f"proj/f{i}": blob(150 * KiB + i, 20 + i) for i in range(4)}
    for k, v in data.items():
        assert c.put("starfish", k, v)[0] == 200
    flush_and_wait(gw)
    for k in data:
        assert len(gw.catalog.copies_of(gw.catalog.get_object("starfish", k)["id"])) == 2
    gw.cache.evict_to(0)
    eject_all(gw)
    loads = gw.changer.loads

    st, h, _ = c.request("HEAD", "/starfish/proj/f0")
    assert st == 200 and gw.changer.loads == loads, "HEAD must not recall"
    assert c.request("POST", "/starfish/proj/f3", query={"restore": ""},
                     body=b"<RestoreRequest><Days>1</Days></RestoreRequest>")[0] in (200, 202)

    res = {}
    ths = [threading.Thread(target=lambda k=k: res.__setitem__(k, c.get("starfish", k))) for k in data]
    [t.start() for t in ths]
    [t.join() for t in ths]
    for k, v in data.items():
        assert res[k][0] == 200 and res[k][2] == v, k
    assert gw.changer.loads - loads == 1, "one cartridge mount serves all recalls"


def test_wrong_signature_is_refused_before_tapegw(stack):
    bad = Client(stack.client.port, sk="wrong" * 6)
    st, _, body = bad.request("PUT", "/starfish")
    assert st == 403 and b"SignatureDoesNotMatch" in body
    assert stack.catalog.list_buckets() == []


def test_tapegw_restart_gives_slowdown_then_recovers(stack):
    from tapegw.backend_api import start_backend_server
    c = stack.client
    assert c.request("PUT", "/starfish")[0] == 200
    stack.backend.shutdown()
    stack.backend.server_close()
    os.unlink(stack.cfg.backend_socket)
    st, _, body = c.put("starfish", "k", b"data")
    assert st == 503 and b"SlowDown" in body
    stack.backend = start_backend_server(stack, stack.cfg.backend_socket)
    assert c.put("starfish", "k", b"data")[0] == 200
    assert c.get("starfish", "k")[2] == b"data"
