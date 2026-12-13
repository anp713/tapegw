"""Runs versitygw as part of tapegw (s3_frontend = "versitygw" with versitygw_bin set).

tapegw opens its backend socket, then starts versitygw with the tapegw plugin as a child
process: one service, one log, one start/stop. The S3 keys, region and listen address come
from tapegw.toml, so there is no second configuration to keep in step. If versitygw exits,
it is started again (with a growing pause, up to 30 s); when tapegw stops, versitygw is
stopped first, so no S3 request arrives while the tapes are being unmounted.
"""
from __future__ import annotations

import logging
import os
import re
import signal
import subprocess
import threading
import time
from typing import Optional

from . import logs

# versitygw access log line (AWS server access log format): "<owner> <bucket> [13/December/2026:16:31:43 +0100] ..."
ACCESS_LINE = re.compile(r"^\S+ \S+ \[\d{1,2}/\w+/\d{4}:\d\d:\d\d:\d\d [+-]\d{4}\] ")

log = logging.getLogger("tapegw.versitygw")


class VersityGW:
    def __init__(self, cfg):
        self.cfg = cfg
        self.proc: Optional[subprocess.Popen] = None
        self.started_at = 0.0
        self.restarts = 0
        self.last_exit: Optional[int] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------ setup
    def plugin_config_path(self) -> str:
        return os.path.join(self.cfg.state_dir, "versitygw-plugin.conf")

    def _write_plugin_config(self):
        p = self.plugin_config_path()
        tmp = p + ".tmp"
        with open(tmp, "w") as f:
            f.write("# written by tapegw at start; edit tapegw.toml instead\n")
            f.write(f"socket = {self.cfg.backend_socket}\n")
            f.write(f"fsync = {'true' if self.cfg.versitygw_fsync else 'false'}\n")
        os.replace(tmp, p)

    def command(self) -> list:
        c = self.cfg
        args = [c.versitygw_bin]
        if c.tls_cert:
            args += ["--cert", c.tls_cert]
            if c.tls_key:
                args += ["--key", c.tls_key]
        if not c.versitygw_request_log:
            args.append("--quiet")
        if c.s3_access_log and "--access-log" not in c.versitygw_args:
            args += ["--access-log", "stdout"]          # read back by _pump -> s3-access.log
        args += list(c.versitygw_args)
        args += ["plugin", "-c", self.plugin_config_path(), c.versitygw_plugin]
        return args

    def environment(self) -> dict:
        c = self.cfg
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ROOT_", "VGW_"))}
        env.update({"ROOT_ACCESS_KEY": c.access_key, "ROOT_SECRET_KEY": c.secret_key,
                    "VGW_REGION": c.region, "VGW_PORT": c.listen})
        return env

    def check(self):
        """Fail early (before the library is touched) if versitygw cannot run."""
        c = self.cfg
        for what, path in (("versitygw_bin", c.versitygw_bin), ("versitygw_plugin", c.versitygw_plugin)):
            if not os.path.isfile(path):
                raise RuntimeError(f"{what} {path} does not exist")
        if not os.access(c.versitygw_bin, os.X_OK):
            raise RuntimeError(f"versitygw_bin {c.versitygw_bin} is not executable")
        if not c.access_key or not c.secret_key:
            raise RuntimeError("access_key and secret_key must be set for versitygw")

    # ------------------------------------------------------------------ run
    def start(self):
        self.check()
        self._write_plugin_config()
        self._thread = threading.Thread(target=self._loop, name="versitygw", daemon=True)
        self._thread.start()

    def _spawn(self):
        self.proc = subprocess.Popen(self.command(), env=self.environment(), stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     start_new_session=True)
        self.started_at = time.time()
        log.info("versitygw started (pid %d) on %s", self.proc.pid, self.cfg.listen)
        threading.Thread(target=self._pump, args=(self.proc,), name="versitygw-log", daemon=True).start()

    @staticmethod
    def _pump(proc):
        for raw in proc.stdout:
            line = raw.decode(errors="replace").rstrip()
            if ACCESS_LINE.match(line):
                logs.s3_access(line)
            elif line and not set(line) <= set("─│┌┐└┘ "):     # drop the banner frame
                log.info("%s", line.strip("│ ").strip())

    def _loop(self):
        delay = 1.0
        while not self._stop.is_set():
            try:
                self._spawn()
            except OSError as e:
                log.error("cannot start versitygw: %s", e)
                self._stop.wait(30)
                continue
            rc = self.proc.wait()
            self.last_exit = rc
            if self._stop.is_set():
                break
            ran = time.time() - self.started_at
            delay = 1.0 if ran > 60 else min(delay * 2, 30.0)
            self.restarts += 1
            log.error("versitygw exited with status %s after %.0f s; restarting in %.0f s", rc, ran, delay)
            self._stop.wait(delay)

    def stop(self, timeout: float = 15.0):
        self._stop.set()
        p = self.proc
        if p is not None and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
                p.wait(timeout)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait(5)
            except ProcessLookupError:
                pass
        if self._thread is not None:
            self._thread.join(timeout)
        log.info("versitygw stopped")

    def status(self) -> dict:
        p = self.proc
        running = p is not None and p.poll() is None
        return {"running": running, "pid": p.pid if running else None,
                "uptime_s": round(time.time() - self.started_at) if running else 0,
                "restarts": self.restarts, "last_exit": self.last_exit, "listen": self.cfg.listen}
