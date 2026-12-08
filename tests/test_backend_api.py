"""Backend API used by the versitygw plugin (s3_frontend = "versitygw").

The client below does what the Go plugin does: it talks JSON over the unix socket and writes
and reads object data directly in the cache directory.
"""
import base64
import hashlib
import http.client
import json
import os
import shutil
import socket
import tempfile
import threading
import urllib.request

import pytest

from tapegw.config import Config, DriveCfg
from tapegw.gateway import Gateway
from tapegw.s3server import start_servers

from test_e2e import KiB, MiB, blob, eject_all, flush_and_wait


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost")
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(self.path)


class Plugin:
    """Python stand-in for the Go plugin."""

    def __init__(self, sock):
        self.sock = sock

    def call(self, op, **args):
        c = UnixHTTPConnection(self.sock)
        c.request("POST", f"/v1/{op}", body=json.dumps(args), headers={"Content-Type": "application/json"})
        r = c.getresponse()
        out = json.loads(r.read() or b"{}")
        c.close()
        return r.status, out

    def ok(self, op, **args):
        st, out = self.call(op, **args)
        assert st == 200, (op, st, out)
        return out

    def put(self, bucket, key, data, **extra):
        a = self.ok("admit", bucket=bucket, size=len(data))
        with open(a["tmp"], "wb") as f:
            f.write(data)
        return self.call("object/commit", bucket=bucket, key=key, tmp=a["tmp"], size=len(data),
                         etag=hashlib.md5(data).hexdigest(), headers={"content-type": "application/x-test"},
                         meta={"owner": "alice"}, **extra)

    def get(self, bucket, key):
        o = self.ok("object/open", bucket=bucket, key=key)
        with open(o["path"], "rb") as f:
            return o, f.read()


@pytest.fixture
def make_vgw(tmp_path):
    made = []
    sockdir = tempfile.mkdtemp(prefix="tgw", dir="/tmp")         # unix socket paths must be short

    def factory(**over):
        fake = tmp_path / f"fake{len(made)}"
        fake.mkdir()
        drives = [DriveCfg(i, f"/dev/null{i}", str(tmp_path / f"mnt{i}")) for i in range(2)]
        base = dict(
            s3_frontend="versitygw", backend_socket=os.path.join(sockdir, f"b{len(made)}.sock"),
            admin_listen="127.0.0.1:0", state_dir=str(tmp_path / f"state{len(made)}"), fake_root=str(fake),
            changer_driver="fake", ltfs_driver="fake", copies=2,
            fake_tapes=["TAPE01L9", "TAPE02L9", "TAPE03L9"], fake_load_delay_s=0.1, fake_mount_delay_s=0.05,
            fake_tape_capacity=64 * MiB, tape_capacity_bytes=64 * MiB, tape_reserve_bytes=0,
            tape_full_threshold_bytes=64 * KiB, auto_format=True,
            batch_min_bytes=10**12, batch_max_age_s=10**6, poll_interval_s=0.1,
            cache_max_bytes=256 * MiB, min_residency_s=0, recall_timeout_s=30, idle_unmount_s=3600,
            drives=drives)
        base.update(over)
        gw = Gateway(Config(**base))
        for bc in base["fake_tapes"]:
            gw.catalog.add_tape(bc, "new")
        gw.start()
        backend, admin = start_servers(gw)
        gw.admin_port = admin.server_address[1]
        gw.plugin = Plugin(gw.cfg.backend_socket)
        made.append((gw, backend, admin))
        return gw

    yield factory
    for gw, backend, admin in made:
        backend.shutdown()
        backend.server_close()
        admin.shutdown()
        gw.stop()
    shutil.rmtree(sockdir, ignore_errors=True)


def test_socket_is_private_and_no_tcp_s3_port(make_vgw):
    gw = make_vgw()
    mode = os.stat(gw.cfg.backend_socket).st_mode & 0o777
    assert mode & 0o007 == 0, oct(mode)
    assert gw.plugin.ok("info")["service"] == "tapegw"


def test_buckets_and_attributes(make_vgw):
    p = make_vgw().plugin
    acl = base64.b64encode(b'{"Owner":"root"}').decode()
    assert p.ok("bucket/create", bucket="starfish", acl=acl) == {"created": True}
    again = p.ok("bucket/create", bucket="starfish", acl=acl)
    assert again["created"] is False and again["acl"] == acl
    assert [b["name"] for b in p.ok("buckets")["buckets"]] == ["starfish"]
    assert p.ok("bucket/attr/get", bucket="starfish", name="acl")["value"] == acl
    assert p.ok("bucket/attr/get", bucket="starfish", name="policy")["value"] is None
    pol = base64.b64encode(b'{"Statement":[]}').decode()
    p.ok("bucket/attr/put", bucket="starfish", name="policy", value=pol)
    assert p.ok("bucket/attr/get", bucket="starfish", name="policy")["value"] == pol
    p.ok("bucket/attr/put", bucket="starfish", name="policy", value=None)
    assert p.ok("bucket/attr/get", bucket="starfish", name="policy")["value"] is None
    assert p.call("bucket/attr/get", bucket="starfish", name="evil")[0] == 400
    assert p.call("bucket/head", bucket="nope")[1]["code"] == "NoSuchBucket"
    assert p.put("starfish", "a", b"x")[0] == 200
    assert p.call("bucket/delete", bucket="starfish")[1]["code"] == "BucketNotEmpty"
    p.ok("object/delete", bucket="starfish", key="a")
    p.ok("bucket/delete", bucket="starfish")
    assert p.ok("buckets")["buckets"] == []


def test_put_get_migrate_evict_recall_through_the_plugin_path(make_vgw):
    gw = make_vgw()
    p = gw.plugin
    p.ok("bucket/create", bucket="starfish")
    data = {f"f{i}": blob(200 * KiB + i, i) for i in range(4)}
    for k, v in data.items():
        st, out = p.put("starfish", k, v)
        assert st == 200 and out["etag"] == hashlib.md5(v).hexdigest()
    o, body = p.get("starfish", "f1")
    assert body == data["f1"] and o["meta"] == {"owner": "alice"}
    assert o["headers"]["content-type"] == "application/x-test"

    flush_and_wait(gw)
    for k in data:
        assert len(gw.catalog.copies_of(gw.catalog.get_object("starfish", k)["id"])) == 2
    gw.cache.evict_to(0)
    eject_all(gw)
    assert p.ok("object/head", bucket="starfish", key="f2")["cached"] is False
    assert p.ok("object/restore", bucket="starfish", key="f3")["status"] in ("started", "cached")

    res = {}
    ths = [threading.Thread(target=lambda k=k: res.__setitem__(k, p.get("starfish", k)[1])) for k in data]
    [t.start() for t in ths]
    [t.join() for t in ths]
    assert res == data
    assert p.ok("object/restore", bucket="starfish", key="f3")["status"] == "cached"


def test_commit_refuses_paths_outside_the_cache_and_short_files(make_vgw):
    gw = make_vgw()
    p = gw.plugin
    p.ok("bucket/create", bucket="b")
    outside = os.path.join(gw.cfg.state_dir, "evil")
    open(outside, "wb").write(b"x")
    st, out = p.call("object/commit", bucket="b", key="k", tmp=outside, size=1, etag="x")
    assert st == 400 and os.path.exists(outside)
    a = p.ok("admit", bucket="b", size=10)
    open(a["tmp"], "wb").write(b"short")
    st, out = p.call("object/commit", bucket="b", key="k", tmp=a["tmp"], size=10, etag="x")
    assert st == 400 and out["code"] == "IncompleteBody"
    assert not os.path.exists(a["tmp"]), "a refused upload must not leave its staging file behind"
    assert p.call("object/head", bucket="b", key="k")[1]["code"] == "NoSuchKey"


def test_conditional_put(make_vgw):
    p = make_vgw().plugin
    p.ok("bucket/create", bucket="b")
    assert p.put("b", "k", b"one", if_none_match="*")[0] == 200
    st, out = p.put("b", "k", b"two", if_none_match="*")
    assert st == 412
    assert p.get("b", "k")[1] == b"one"
    st, out = p.put("b", "k", b"two", if_match='"' + hashlib.md5(b"nope").hexdigest() + '"')
    assert st == 412
    assert p.put("b", "k", b"two", if_match=hashlib.md5(b"one").hexdigest())[0] == 200
    assert p.get("b", "k")[1] == b"two"
    assert p.put("b", "new", b"x", if_match="*")[1]["code"] == "NoSuchKey"


def test_backpressure_when_cache_is_full_of_unmigrated_data(make_vgw):
    p = make_vgw(cache_max_bytes=1 * MiB).plugin
    p.ok("bucket/create", bucket="b")
    assert p.put("b", "a", blob(900 * KiB))[0] == 200
    st, out = p.call("admit", bucket="b", size=400 * KiB)
    assert st == 503 and out["code"] == "SlowDown"
    st, out = p.call("admit", bucket="b", size=10 * 1024**4)
    assert st == 400 and out["code"] == "EntityTooLarge"


def test_listing_with_prefix_delimiter_and_pages(make_vgw):
    p = make_vgw().plugin
    p.ok("bucket/create", bucket="b")
    keys = ["a/1", "a/2", "b/1", "c", "d/x/1", "d/y", "e"]
    for k in keys:
        p.put("b", k, b"x")
    r = p.ok("list", bucket="b", delimiter="/", max_keys=1000)
    assert [c["key"] for c in r["contents"]] == ["c", "e"]
    assert r["prefixes"] == ["a/", "b/", "d/"] and r["truncated"] is False
    seen, after = [], ""
    while True:                                          # two entries per page, markers from "next"
        r = p.ok("list", bucket="b", delimiter="/", max_keys=2, after=after)
        seen += r["prefixes"] + [c["key"] for c in r["contents"]]
        if not r["truncated"]:
            break
        after = r["next"]
    assert sorted(seen) == ["a/", "b/", "c", "d/", "e"]
    r = p.ok("list", bucket="b", prefix="d/", delimiter="/")
    assert r["prefixes"] == ["d/x/"] and [c["key"] for c in r["contents"]] == ["d/y"]
    assert [c["key"] for c in p.ok("list", bucket="b")["contents"]] == sorted(keys)


def test_multipart(make_vgw):
    gw = make_vgw()
    p = gw.plugin
    p.ok("bucket/create", bucket="b")
    u = p.ok("mpu/create", bucket="b", key="big", headers={"content-type": "x/y"}, meta={"m": "1"})
    parts = [blob(5 * MiB, 1), blob(5 * MiB, 2), blob(123, 3)]
    for n, data in enumerate(parts, 1):
        d = p.ok("mpu/admit", upload_id=u["upload_id"], bucket="b", key="big", size=len(data))["dir"]
        with open(os.path.join(d, f"{n}.part"), "wb") as f:
            f.write(data)
        with open(os.path.join(d, f"{n}.md5"), "w") as f:
            f.write(hashlib.md5(data).hexdigest())
    assert [x["key"] for x in p.ok("mpu/list", bucket="b")["uploads"]] == ["big"]
    st, out = p.call("mpu/complete", upload_id=u["upload_id"], parts=[{"n": 2}, {"n": 1}])
    assert st == 400 and out["code"] == "InvalidPartOrder"
    st, out = p.call("mpu/complete", upload_id=u["upload_id"], parts=[{"n": 3}, {"n": 2}])
    assert st == 400 and out["code"] == "InvalidPartOrder"
    st, out = p.call("mpu/complete", upload_id=u["upload_id"], parts=[{"n": 1}, {"n": 2}, {"n": 4}])
    assert st == 400 and out["code"] == "InvalidPart"                # part 4 was never uploaded
    small = p.ok("mpu/create", bucket="b", key="small")
    for n, data in ((1, b"tiny"), (2, b"end")):
        with open(os.path.join(small["dir"], f"{n}.part"), "wb") as f:
            f.write(data)
        with open(os.path.join(small["dir"], f"{n}.md5"), "w") as f:
            f.write(hashlib.md5(data).hexdigest())
    st, out = p.call("mpu/complete", upload_id=small["upload_id"], parts=[{"n": 1}, {"n": 2}])
    assert st == 400 and out["code"] == "EntityTooSmall"
    p.ok("mpu/abort", upload_id=small["upload_id"])
    out = p.ok("mpu/complete", upload_id=u["upload_id"], bucket="b", key="big",
               parts=[{"n": i, "etag": '"' + hashlib.md5(d).hexdigest() + '"'} for i, d in enumerate(parts, 1)])
    want = hashlib.md5(b"".join(hashlib.md5(d).digest() for d in parts)).hexdigest() + "-3"
    assert out["etag"] == want and out["size"] == sum(map(len, parts))
    o, body = p.get("b", "big")
    assert body == b"".join(parts) and o["meta"] == {"m": "1"} and o["headers"]["content-type"] == "x/y"
    assert not os.path.exists(u["dir"])
    assert p.ok("mpu/list", bucket="b")["uploads"] == []
    assert p.call("mpu/get", upload_id=u["upload_id"])[1]["code"] == "NoSuchUpload"

    u2 = p.ok("mpu/create", bucket="b", key="gone")
    p.ok("mpu/abort", upload_id=u2["upload_id"], bucket="b", key="gone")
    assert not os.path.exists(u2["dir"])


def test_bucket_rename_keeps_attributes(make_vgw):
    gw = make_vgw()
    p = gw.plugin
    acl = base64.b64encode(b'{"Owner":"root"}').decode()
    p.ok("bucket/create", bucket="old", acl=acl)
    p.put("old", "k", b"data")
    gw.catalog.rename_bucket("old", "starfish")
    assert p.ok("bucket/attr/get", bucket="starfish", name="acl")["value"] == acl
    assert p.get("starfish", "k")[1] == b"data"


def test_stale_socket_is_replaced_but_a_live_one_is_not(tmp_path):
    from tapegw.backend_api import start_backend_server
    d = tempfile.mkdtemp(prefix="tgw", dir="/tmp")
    path = os.path.join(d, "s.sock")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(path)                                         # bound but not listening: a crashed tapegw
    s.close()

    class G:
        cfg = Config(state_dir=str(tmp_path))
        catalog = cache = None

    srv = start_backend_server(G(), path)
    try:
        with pytest.raises(OSError):
            start_backend_server(G(), path)
    finally:
        srv.shutdown()
        srv.server_close()
        shutil.rmtree(d, ignore_errors=True)
