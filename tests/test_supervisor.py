"""tapegw running versitygw itself (versitygw_bin set): one service."""
import os
import shutil
import signal
import socket
import tempfile
import time

import pytest

from tapegw.config import Config, DriveCfg
from tapegw.gateway import Gateway
from tapegw.s3server import start_servers
from tapegw.supervisor import VersityGW

from test_e2e import AK, SK, KiB, MiB, Client, blob
from test_versitygw_plugin import VGW_BIN, VGW_PLUGIN, free_port


def test_command_and_environment_come_from_tapegw_toml(tmp_path):
    cfg = Config(state_dir=str(tmp_path), s3_frontend="versitygw", versitygw_bin="/x/versitygw",
                 versitygw_plugin="/x/tapegw.so", listen="0.0.0.0:8333", region="eu-central-1",
                 access_key="pilot", secret_key="s3cr3t", tls_cert="/c.crt", tls_key="/c.key",
                 versitygw_args=["--iam-dir", "/etc/tapegw/iam"], versitygw_fsync=False)
    v = VersityGW(cfg)
    assert v.command() == ["/x/versitygw", "--cert", "/c.crt", "--key", "/c.key", "--quiet", "--access-log", "stdout", "--iam-dir", "/etc/tapegw/iam",
                           "plugin", "-c", os.path.join(str(tmp_path), "versitygw-plugin.conf"), "/x/tapegw.so"]
    env = v.environment()
    assert env["ROOT_ACCESS_KEY"] == "pilot" and env["ROOT_SECRET_KEY"] == "s3cr3t"
    assert env["VGW_REGION"] == "eu-central-1" and env["VGW_PORT"] == "0.0.0.0:8333"
    v._write_plugin_config()
    text = open(v.plugin_config_path()).read()
    assert "socket = /run/tapegw/backend.sock" in text and "fsync = false" in text
    with pytest.raises(RuntimeError, match="does not exist"):
        v.check()


@pytest.mark.skipif(not (VGW_BIN and VGW_PLUGIN), reason="set VGW_BIN and VGW_PLUGIN")
def test_tapegw_starts_restarts_and_stops_versitygw(tmp_path):
    sockdir = tempfile.mkdtemp(prefix="tgw", dir="/tmp")
    port = free_port()
    fake = tmp_path / "fake"
    fake.mkdir()
    cfg = Config(
        s3_frontend="versitygw", backend_socket=os.path.join(sockdir, "b.sock"), versitygw_bin=VGW_BIN,
        versitygw_plugin=VGW_PLUGIN, versitygw_fsync=False, listen=f"127.0.0.1:{port}",
        access_key=AK, secret_key=SK, admin_listen="127.0.0.1:0", state_dir=str(tmp_path / "state"),
        fake_root=str(fake), changer_driver="fake", ltfs_driver="fake", fake_tapes=["TAPE01L9"],
        cache_max_bytes=256 * MiB, drives=[DriveCfg(0, "/dev/null0", str(tmp_path / "mnt0"))])
    gw = Gateway(cfg)
    gw.start()
    backend, admin = start_servers(gw)
    sup = VersityGW(cfg)
    sup.start()
    gw.frontend = sup
    c = Client(port)

    def wait_up(timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                return
            except OSError:
                time.sleep(0.1)
        raise AssertionError("versitygw did not come up")

    try:
        wait_up()
        assert c.request("PUT", "/starfish")[0] == 200
        assert c.put("starfish", "a", b"hello")[0] == 200
        st = gw.status()["versitygw"]
        assert st["running"] and st["restarts"] == 0

        os.kill(st["pid"], signal.SIGKILL)                     # crash: tapegw starts it again
        end = time.time() + 30
        while time.time() < end and gw.status()["versitygw"]["restarts"] == 0:
            time.sleep(0.1)
        wait_up()
        assert gw.status()["versitygw"]["restarts"] == 1
        assert c.get("starfish", "a")[2] == b"hello"
    finally:
        sup.stop()
        backend.shutdown()
        backend.server_close()
        admin.shutdown()
        gw.stop()
        shutil.rmtree(sockdir, ignore_errors=True)
    assert not sup.status()["running"]
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=0.5)
