"""Log files: tape history, commands, S3 access, recalls; tapegw logs / admin /logs."""
import json
import logging
import os
import sys
import urllib.request

import pytest

from tapegw import logs
from tapegw.config import Config
from tapegw.supervisor import ACCESS_LINE

from test_e2e import KiB, blob, eject_all, flush_and_wait, make_gw, wait_for  # noqa: F401  (fixture)


@pytest.fixture
def logdir(tmp_path):
    d = tmp_path / "logs"
    logs.setup(Config(log_dir=str(d)), logging.INFO)
    yield d
    logs.close()


def _read(d, name):
    for h in logging.getLogger("tapegw").handlers + logs.tape_log.handlers + logs.cmd_log.handlers + \
            logs.s3_log.handlers + logs.recall_log.handlers:
        h.flush()
    p = d / logs.LOG_FILES[name]
    return p.read_text() if p.exists() else ""


def test_commands_are_logged_with_exit_code_time_and_output_on_failure(logdir):
    p = logs.run([sys.executable, "-c", "print('hello')"], 30, "say hello")
    assert p.returncode == 0
    p = logs.run([sys.executable, "-c", "import sys; print('LTFS11006E no tape', file=sys.stderr); sys.exit(3)"],
                 30, "mkltfs TEST01L9")
    assert p.returncode == 3
    logs.run([sys.executable, "-c", "pass"], 30, "mtx status", quiet=True)
    text = _read(logdir, "commands")
    assert "INFO say hello: exit 0 in" in text and "hello" in text
    assert "WARNING mkltfs TEST01L9: exit 3 in" in text
    assert "err| LTFS11006E no tape" in text
    assert "mtx status" not in text, "routine polls only at DEBUG"
    with pytest.raises(logs.CommandError):
        logs.run(["/nonexistent/mtx"], 5, "mtx load")
    assert "mtx load: cannot run" in _read(logdir, "commands")


def test_ltfs_process_output_is_pumped_with_levels(logdir):
    import subprocess
    proc = subprocess.Popen([sys.executable, "-c",
                             "print('LTFS11031I Volume mounted successfully'); print('LTFS12016E Error on drive')"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    pl = logs.ProcessLog("ltfs drive0 TEST01L9", proc.stdout)
    proc.wait()
    wait_for(lambda: len(pl.tail) == 2, msg="pump")
    text = _read(logdir, "commands")
    assert "INFO ltfs drive0 TEST01L9| LTFS11031I Volume mounted" in text
    assert "WARNING ltfs drive0 TEST01L9| LTFS12016E" in text
    assert "LTFS12016E" in pl.text()


def test_tape_history_recalls_and_s3_requests_end_to_end(make_gw, logdir):
    gw = make_gw()
    c = gw.client
    c.request("PUT", "/lgb")
    data = blob(40 * KiB, 3)
    assert c.put("lgb", "dir/one file.bin", data)[0] == 200
    flush_and_wait(gw)
    gw.cache.evict_to(0)
    eject_all(gw)
    st, _, body = c.get("lgb", "dir/one file.bin")
    assert st == 200 and body == data
    wait_for(lambda: " read 1 objects" in _read(logdir, "tape"), msg="read line in tape.log")
    tape = _read(logdir, "tape")
    for want in ("loaded from slot", "mounted in", "for write", "wrote 1 objects", "copy set",
                 "unmounted, index written", "for recall", "read 1 objects"):
        assert want in tape, want
    rec = _read(logdir, "recall")
    assert 'ok "lgb" "dir/one file.bin" size=40960 tape=TAPE0' in rec
    s3 = _read(logdir, "s3")
    assert '"GET /lgb/dir/one%20file.bin" 200' in s3 or '"GET /lgb/dir/one file.bin" 200' in s3
    everything = _read(logdir, "tapegw")
    assert "wrote 1 objects" in everything, "tape history is also in tapegw.log"
    assert "mtx" not in everything and "| " not in everything, "commands stay in commands.log"


def test_state_changes_are_in_the_tape_history(make_gw, logdir):
    gw = make_gw()
    gw.catalog.set_tape_state("TAPE03L9", "retired", "worn")
    gw.catalog.set_tape_state("TAPE03L9", "retired")
    tape = _read(logdir, "tape")
    assert "TAPE03L9 state new -> retired (worn)" in tape
    assert tape.count("TAPE03L9 state") == 1, "no line when nothing changes"


def test_read_tail_with_grep_and_rotated_files(tmp_path):
    p = tmp_path / "tape.log"
    (tmp_path / "tape.log.2026-12-11").write_text("".join(f"old {i} 011216\n" for i in range(5)))
    (tmp_path / "tape.log.2026-12-12").write_text("".join(f"mid {i} 011217\n" for i in range(5)))
    p.write_text("".join(f"new {i} 011216\n" for i in range(3)))
    assert logs.read_tail(str(p), 4) == ["mid 4 011217", "new 0 011216", "new 1 011216", "new 2 011216"]
    assert logs.read_tail(str(p), 5, "011216") == ["old 3 011216", "old 4 011216", "new 0 011216",
                                                   "new 1 011216", "new 2 011216"]


def test_versitygw_access_lines_are_recognised():
    line = ("- starfish [13/December/2026:16:31:43 +0100] 10.1.2.3 - S52WZU6XC0JFWWIB s3_GetObject "
            "dir/a /starfish/dir/a 200 - 5 5 12 12 - aws-cli/2 - x SigV4 - AuthHeader tapegw.example.org - - Yes")
    assert ACCESS_LINE.match(line)
    assert not ACCESS_LINE.match("versitygw started")
    assert not ACCESS_LINE.match("initializing S3 access logs with 'stdout' file")


def test_admin_logs_endpoint(make_gw, logdir):
    gw = make_gw(log_dir=str(logdir))
    logs.tape("TAPE01L9", "test line %d", 42, drive=0)
    _read(logdir, "tape")
    url = f"http://127.0.0.1:{gw.admin_port}/logs?name=tape&lines=10&grep=TAPE01L9"
    r = json.load(urllib.request.urlopen(url))
    assert r["file"].endswith("tape.log")
    assert any("TAPE01L9 drive0 test line 42" in ln for ln in r["lines"])
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(f"http://127.0.0.1:{gw.admin_port}/logs?name=../../etc/passwd")


@pytest.mark.skipif(not (os.environ.get("VGW_BIN") and os.environ.get("VGW_PLUGIN")), reason="set VGW_BIN and VGW_PLUGIN")
def test_versitygw_access_log_reaches_s3_access_log(tmp_path, logdir):
    """The supervisor starts versitygw with --access-log stdout and files its lines under s3-access.log."""
    import socket
    import tempfile
    import time
    from tapegw.config import DriveCfg
    from tapegw.gateway import Gateway
    from tapegw.s3server import start_servers
    from tapegw.supervisor import VersityGW
    from test_e2e import AK, SK, MiB, Client
    from test_versitygw_plugin import free_port
    sockdir = tempfile.mkdtemp(prefix="tgw", dir="/tmp")
    port = free_port()
    fake = tmp_path / "fake"
    fake.mkdir()
    cfg = Config(s3_frontend="versitygw", backend_socket=os.path.join(sockdir, "b.sock"), admin_listen="127.0.0.1:0",
                 listen=f"127.0.0.1:{port}", access_key=AK, secret_key=SK, region="us-east-1",
                 versitygw_bin=os.environ["VGW_BIN"], versitygw_plugin=os.environ["VGW_PLUGIN"],
                 state_dir=str(tmp_path / "state"), fake_root=str(fake), changer_driver="fake", ltfs_driver="fake",
                 fake_tapes=["TAPE01L9"], fake_tape_capacity=64 * MiB, tape_capacity_bytes=64 * MiB,
                 batch_min_bytes=10**12, batch_max_age_s=10**6, cache_max_bytes=256 * MiB,
                 drives=[DriveCfg(0, "/dev/null0", str(tmp_path / "mnt0"))], log_dir=str(logdir))
    gw = Gateway(cfg)
    gw.start()
    backend, admin = start_servers(gw)
    v = VersityGW(cfg)
    v.start()
    try:
        end = time.time() + 30
        while time.time() < end:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                break
            except OSError:
                time.sleep(0.1)
        c = Client(port)
        assert c.request("PUT", "/acclog")[0] == 200
        assert c.put("acclog", "x/y.txt", b"hello")[0] == 200
        wait_for(lambda: "s3_PutObject" in _read(logdir, "s3"), msg="access line")
        s3 = _read(logdir, "s3")
        assert "acclog" in s3 and "x/y.txt" in s3 and " 200 " in s3
        assert "s3_PutObject" not in _read(logdir, "tapegw"), "access lines are not in tapegw.log"
    finally:
        v.stop()
        backend.shutdown()
        backend.server_close()
        admin.shutdown()
        gw.stop()


def test_rotated_files_are_gzipped_and_expire_after_keep_days(tmp_path):
    import gzip
    import time
    path = str(tmp_path / "tape.log")
    h = logs.GzipTimedRotatingFileHandler(path, keep_days=4383)
    h.setFormatter(logging.Formatter("%(message)s"))
    rec = lambda m: logging.LogRecord("t", logging.INFO, __file__, 1, m, None, None)   # noqa: E731
    h.emit(rec("yesterday 011216"))
    h.doRollover()
    h.emit(rec("today 011217"))
    h.flush()
    wait_for(lambda: any(f.endswith(".gz") for f in os.listdir(tmp_path)), msg="gzip")
    gz = [f for f in os.listdir(tmp_path) if f.endswith(".gz")][0]
    assert gz.startswith("tape.log.20") and not os.path.exists(str(tmp_path / gz[:-3]))
    assert gzip.open(tmp_path / gz, "rt").read() == "yesterday 011216\n"
    assert logs.read_tail(path, 10) == ["yesterday 011216", "today 011217"]
    assert logs.read_tail(path, 10, "011216") == ["yesterday 011216"]
    # twelve years and a day ago: deleted; eleven years ago: kept
    old = time.strftime("%Y-%m-%d", time.localtime(time.time() - 4384 * 86400))
    keep = time.strftime("%Y-%m-%d", time.localtime(time.time() - 11 * 365 * 86400))
    for day in (old, keep):
        with gzip.open(tmp_path / f"tape.log.{day}.gz", "wt") as f:
            f.write(day + "\n")
    h.expire()
    assert not (tmp_path / f"tape.log.{old}.gz").exists()
    assert (tmp_path / f"tape.log.{keep}.gz").exists()
    h.close()


def test_uncompressed_leftovers_are_compressed_at_start(tmp_path):
    (tmp_path / "commands.log.2026-12-12").write_text("left over from 1.5.0\n")
    (tmp_path / "commands.log.2026-12-12.gz.tmp").write_text("junk")
    logs.compress_leftovers(str(tmp_path))
    wait_for(lambda: (tmp_path / "commands.log.2026-12-12.gz").exists() and
             not (tmp_path / "commands.log.2026-12-12").exists(), msg="leftover compressed")
    assert logs.read_tail(str(tmp_path / "commands.log"), 5) == ["left over from 1.5.0"]


def test_read_tail_days_limits_how_far_back(tmp_path):
    import gzip
    import time
    p = tmp_path / "s3-access.log"
    p.write_text("today x\n")
    for back in (2, 40):
        day = time.strftime("%Y-%m-%d", time.localtime(time.time() - back * 86400))
        with gzip.open(tmp_path / f"s3-access.log.{day}.gz", "wt") as f:
            f.write(f"{back} days ago x\n")
    assert logs.read_tail(str(p), 10, "x", days=7) == ["2 days ago x", "today x"]
    assert logs.read_tail(str(p), 10, "x") == ["40 days ago x", "2 days ago x", "today x"]


def test_tape_log_says_why_a_write_started(make_gw, logdir):
    gw = make_gw(batch_min_bytes=100 * KiB, batch_max_age_s=10**6)
    c = gw.client
    c.request("PUT", "/why")
    for i in range(3):                                   # 3 x 40 KiB: crosses the 100 KiB minimum
        c.put("why", f"f{i}", blob(40 * KiB, i))
    wait_for(lambda: "started because" in _read(logdir, "tape"), msg="size-triggered write")
    tape = _read(logdir, "tape")
    assert "write started: 3 objects" in tape and "waiting for tape (batch_min_bytes 102400 bytes)" in tape
    c.put("why", "late", blob(10 * KiB, 9))
    flush_and_wait(gw)
    assert "reason: flush requested" in _read(logdir, "tape")


def test_old_data_starts_a_write_with_the_age_reason(make_gw, logdir):
    gw = make_gw(batch_max_age_s=1)
    gw.client.request("PUT", "/age")
    gw.client.put("age", "x", blob(10 * KiB, 1))
    wait_for(lambda: "oldest object waited" in _read(logdir, "tape"), msg="age-triggered write")
    assert "(batch_max_age_s 0.000277778 h)" in _read(logdir, "tape")


def test_default_batch_is_one_terabyte():
    assert Config().batch_min_bytes == 10**12


def test_logs_are_kept_twelve_years_by_default():
    assert Config().log_keep_days == 4383


def test_first_line_after_midnight_for_a_file_never_written(tmp_path):
    """1.5.1-1.5.3 bug: a log file not yet created when midnight passed raised FileNotFoundError on every
    line (rotation renamed a missing file) and all its lines were lost."""
    import time
    path = str(tmp_path / "s3-access.log")
    h = logs.GzipTimedRotatingFileHandler(path, keep_days=4383)
    h.setFormatter(logging.Formatter("%(message)s"))
    errors = []
    h.handleError = lambda record: errors.append(record)
    h.rolloverAt = time.time() - 3600                    # midnight passed, file never written
    for i in range(3):
        h.emit(logging.LogRecord("t", logging.INFO, __file__, 1, f"line {i}", None, None))
    h.flush()
    assert errors == []
    assert open(path).read() == "line 0\nline 1\nline 2\n"
    assert h.rolloverAt > time.time(), "next rollover scheduled"
    h.close()


def test_two_rotations_named_after_the_same_day_keep_both(tmp_path):
    import gzip
    path = str(tmp_path / "tape.log")
    h = logs.GzipTimedRotatingFileHandler(path, keep_days=4383)
    h.setFormatter(logging.Formatter("%(message)s"))
    rec = lambda m: logging.LogRecord("t", logging.INFO, __file__, 1, m, None, None)   # noqa: E731
    h.emit(rec("first"))
    h.doRollover()
    h.rolloverAt -= 86400                                # same date name again
    h.emit(rec("second"))
    h.doRollover()
    h.emit(rec("third"))
    h.flush()
    try:
        wait_for(lambda: sum(f.endswith(".gz") for f in os.listdir(tmp_path)) == 2, timeout=5, msg="two .gz files")
    except AssertionError:
        raise AssertionError(sorted(os.listdir(tmp_path)))
    assert sorted(gzip.open(tmp_path / f, "rt").read() for f in os.listdir(tmp_path) if f.endswith(".gz")) == \
        ["first\n", "second\n"]
    assert logs.read_tail(path, 10) == ["first", "second", "third"]
    h.close()
