"""Log files.

With log_dir set (default /var/log/tapegw) tapegw writes, besides the journal (stderr):

  tapegw.log      everything tapegw logs (as in the journal)
  tape.log        history of every cartridge and drive: load, mount, write, read, format, state, export ...
  commands.log    every external command (mtx, ltfs, mkltfs, ltfsck, umount, sg_turs ...) with exit code
                  and run time, plus the messages of the LTFS processes themselves
  s3-access.log   one line per S3 request (versitygw's access log, AWS server access log format)
  recall.log      one line per object a client waited for while it was read from tape

Files rotate at midnight to name.log.YYYY-MM-DD.gz (compressed); log_keep_days days are kept (default 4383 = 12 years).
"""
from __future__ import annotations

import gzip
import json
import logging
import logging.handlers
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from typing import Dict, List, Optional

LOG_FILES = {
    "tapegw": "tapegw.log",
    "tape": "tape.log",
    "commands": "commands.log",
    "s3": "s3-access.log",
    "recall": "recall.log",
}

FMT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

tape_log = logging.getLogger("tapegw.tape")         # propagates: also in tapegw.log and the journal
cmd_log = logging.getLogger("tapegw.cmd")           # own file only (too busy for the journal)
s3_log = logging.getLogger("tapegw.s3access")       # own file only
recall_log = logging.getLogger("tapegw.recalls")    # own file only

_configured_dir: Optional[str] = None
_handlers: List[tuple] = []                         # (logger, handler) added by setup()


_ROTATED = re.compile(r"^\d{4}-\d{2}-\d{2}(\.\d+)?(\.gz)?$")


def rotated_files(path: str) -> List[str]:
    """Rotated files of a log, newest first: name.log.2026-12-12.gz, name.log.2026-12-11.gz, ...
    (an uncompressed name.log.2026-12-12 while it is being compressed)."""
    d, base = os.path.split(path)
    by_day: Dict[str, str] = {}
    try:
        names = os.listdir(d or ".")
    except OSError:
        return []
    for f in names:
        if not f.startswith(base + "."):
            continue
        suffix = f[len(base) + 1:]
        if not _ROTATED.match(suffix):
            continue
        key = suffix[:-3] if suffix.endswith(".gz") else suffix          # 2026-12-14 or 2026-12-14.1
        if key not in by_day or f.endswith(".gz"):                     # prefer the finished .gz
            by_day[key] = f

    def order(k):
        day, _, n = k.partition(".")
        return day, int(n or 0)
    return [os.path.join(d, by_day[k]) for k in sorted(by_day, key=order, reverse=True)]


def _free_name(dest: str) -> str:
    """name.log.2026-12-14 is taken (two rotations named after the same day): name.log.2026-12-14.1, .2, ..."""
    i = 1
    while any(os.path.exists(f"{dest}.{i}{x}") for x in ("", ".gz", ".gz.tmp")):
        i += 1
    return f"{dest}.{i}"


def _gzip(src: str):
    """src -> src.gz (via a temporary name, so a half-written .gz is never seen), then remove src."""
    dst, tmp = src + ".gz", src + ".gz.tmp"
    try:
        with open(src, "rb") as fin, gzip.open(tmp, "wb", compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout, 1 << 20)
        os.chmod(tmp, os.stat(src).st_mode & 0o777)
        os.replace(tmp, dst)
        os.unlink(src)
    except OSError as e:
        logging.getLogger("tapegw").warning("cannot compress %s: %s", src, e)
        try:
            os.unlink(tmp)
        except OSError:
            pass


class GzipTimedRotatingFileHandler(logging.handlers.TimedRotatingFileHandler):
    """Rotates at midnight to name.log.YYYY-MM-DD, compresses that to .gz in the background and keeps
    `keep_days` days of rotated files (deleting older ones)."""

    def __init__(self, path: str, keep_days: int):
        super().__init__(path, when="midnight", backupCount=0, encoding="utf-8", delay=True)
        self.keep_days = max(0, keep_days)

    def rotation_filename(self, default_name):
        # The base class deletes an existing file of the target name before rotating; that file may be
        # the previous rotation still being compressed. Pick a name that is not taken instead.
        if os.path.exists(default_name) or os.path.exists(default_name + ".gz") or \
                os.path.exists(default_name + ".gz.tmp"):
            return _free_name(default_name)
        return default_name

    def rotator(self, source, dest):
        # The file is created only with its first line (delay=True). If midnight passed before that, there
        # is nothing to rotate yet: skip, so the line is written instead of failing on every emit.
        if not os.path.exists(source):
            return
        if os.path.exists(dest) or os.path.exists(dest + ".gz") or os.path.exists(dest + ".gz.tmp"):
            dest = _free_name(dest)
        try:
            os.rename(source, dest)
        except OSError as e:          # never let a failed rotation lose log lines: keep writing to the old file
            sys.stderr.write(f"tapegw: cannot rotate {source}: {e}\n")
            return
        threading.Thread(target=_gzip, args=(dest,), name="log-gzip", daemon=True).start()

    def doRollover(self):
        super().doRollover()
        self.expire()

    def expire(self):
        if not self.keep_days:
            return
        cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - self.keep_days * 86400))
        for f in rotated_files(self.baseFilename):
            day = f[len(self.baseFilename) + 1:][:10]
            if day < cutoff:
                for victim in (f, f + ".gz") if not f.endswith(".gz") else (f,):
                    try:
                        os.unlink(victim)
                    except OSError:
                        pass


def compress_leftovers(log_dir: str):
    """Compress rotated files left uncompressed (from tapegw 1.5.0, or a crash during compression)."""
    for name in LOG_FILES.values():
        for f in rotated_files(os.path.join(log_dir, name)):
            if not f.endswith(".gz"):
                threading.Thread(target=_gzip, args=(f,), name="log-gzip", daemon=True).start()


def _handler(path: str, keep: int, fmt: str) -> logging.Handler:
    h = GzipTimedRotatingFileHandler(path, keep)
    h.setFormatter(logging.Formatter(fmt))
    h.expire()
    return h


def setup(cfg, level: int = logging.INFO):
    """Configure the journal (stderr) and the log files. Safe to call more than once."""
    global _configured_dir
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(level=level, format=FMT)
    root.setLevel(level)
    cmd_log.setLevel(logging.DEBUG if level <= logging.DEBUG else logging.INFO)
    if _configured_dir != (cfg.log_dir or None):
        close()
        if cfg.log_dir:
            os.makedirs(cfg.log_dir, mode=0o750, exist_ok=True)
            keep = cfg.log_keep_days
            for lg, name, fmt in ((logging.getLogger("tapegw"), "tapegw", FMT),
                                  (tape_log, "tape", "%(asctime)s %(levelname)s %(message)s"),
                                  (cmd_log, "commands", "%(asctime)s %(levelname)s %(message)s"),
                                  (s3_log, "s3", "%(message)s"),
                                  (recall_log, "recall", "%(asctime)s %(message)s")):
                h = _handler(os.path.join(cfg.log_dir, LOG_FILES[name]), keep, fmt)
                lg.addHandler(h)
                _handlers.append((lg, h))
            _configured_dir = cfg.log_dir
            compress_leftovers(cfg.log_dir)
    for lg in (cmd_log, s3_log, recall_log):
        lg.propagate = not cfg.log_dir           # without files they go to the journal


def close():
    """Remove the file handlers again (tests, reconfiguration)."""
    global _configured_dir
    while _handlers:
        lg, h = _handlers.pop()
        lg.removeHandler(h)
        h.close()
    for lg in (cmd_log, s3_log, recall_log):
        lg.propagate = True
    _configured_dir = None


# ---------------------------------------------------------------------------------- tape history

def tape(barcode: Optional[str], msg: str, *args, drive: Optional[int] = None, level: int = logging.INFO):
    """One line in tape.log (and tapegw.log): '011216 drive0 mounted in 92.1s'."""
    where = (barcode or "-") + (f" drive{drive}" if drive is not None else "")
    tape_log.log(level, where + " " + msg, *args)


def recall(obj: dict, barcode: Optional[str], result: str, waited: float, readahead: bool = False):
    """One line in recall.log per object a client waited for."""
    recall_log.info("%s %s %s size=%d tape=%s waited=%.1fs%s", result, json.dumps(obj.get("bucket", "")),
                    json.dumps(obj.get("key", "")), obj.get("size", 0), barcode or "-", waited,
                    " readahead" if readahead else "")


def s3_access(line: str):
    s3_log.info("%s", line)


# ---------------------------------------------------------------------------------- commands

class CommandError(Exception):
    pass


def _q(cmd: List[str]) -> str:
    return " ".join(shlex.quote(c) for c in cmd)


def run(cmd: List[str], timeout: float, what: str, quiet: bool = False,
        show_output: bool = False) -> subprocess.CompletedProcess:
    """Run a command and log it to commands.log: command line, exit code, run time; on failure (or with
    show_output) also its output. quiet: routine polls (mtx status, sg_turs) are only logged at DEBUG
    unless they fail or take longer than 30 s. Raises CommandError on timeout or a missing program;
    the caller checks returncode."""
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        cmd_log.error("%s: TIMEOUT after %.0fs: %s", what, time.time() - t0, _q(cmd))
        _output(e.stdout, e.stderr, logging.ERROR)
        raise CommandError(f"{what}: timed out after {timeout}s")
    except OSError as e:
        cmd_log.error("%s: cannot run %s: %s", what, _q(cmd), e)
        raise CommandError(f"{what}: {e}")
    dt = time.time() - t0
    lvl = logging.INFO
    if p.returncode != 0:
        lvl = logging.WARNING
    elif quiet and dt < 30:
        lvl = logging.DEBUG
    cmd_log.log(lvl, "%s: exit %d in %.1fs: %s", what, p.returncode, dt, _q(cmd))
    if p.returncode != 0 or show_output:
        _output(p.stdout, p.stderr, lvl)
    elif cmd_log.isEnabledFor(logging.DEBUG) and (p.stdout or p.stderr):
        _output(p.stdout, p.stderr, logging.DEBUG, limit=40)
    return p


def _output(out, err, level, limit: int = 200):
    for stream, text in (("out", out), ("err", err)):
        if not text:
            continue
        if isinstance(text, bytes):
            text = text.decode(errors="replace")
        lines = [ln for ln in text.splitlines() if ln.strip()]
        for ln in lines[-limit:]:
            cmd_log.log(level, "  %s| %s", stream, ln.rstrip())


class ProcessLog:
    """Pumps a long-running process's output (the ltfs FUSE process) into commands.log and keeps the
    last lines for error messages."""

    def __init__(self, name: str, stream, keep: int = 60):
        import threading
        self.name, self.tail = name, deque(maxlen=keep)
        self._t = threading.Thread(target=self._pump, args=(stream,), name=f"log-{name}", daemon=True)
        self._t.start()

    def _pump(self, stream):
        try:
            for raw in stream:
                line = raw.decode(errors="replace").rstrip() if isinstance(raw, bytes) else raw.rstrip()
                if line:
                    self.tail.append(line)
                    lvl = logging.WARNING if _ltfs_level(line) in "EW" else logging.INFO
                    cmd_log.log(lvl, "%s| %s", self.name, line)
        except (OSError, ValueError):
            pass

    def text(self, n: int = 8) -> str:
        return "\n".join(list(self.tail)[-n:])


def _ltfs_level(line: str) -> str:
    """LTFS message ids end in I/W/E/D: 'LTFS11031I Volume mounted ...'."""
    for tok in line.split()[:6]:
        if tok.startswith("LTFS") and len(tok) > 5 and tok[-1] in "IWED" and tok[4:-1].isdigit():
            return tok[-1]
    return "I"


# ---------------------------------------------------------------------------------- reading

def read_tail(path: str, lines: int = 200, grep: str = "", days: int = 0) -> List[str]:
    """Last `lines` lines of a log file (with rotated files when needed), optionally only lines containing grep.
    days > 0: look back at most this many days of rotated files (0 = all)."""
    rot = rotated_files(path)
    if days > 0:
        cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
        rot = [f for f in rot if f[len(path) + 1:][:10] >= cutoff]
    files = [path] + rot
    out: deque = deque(maxlen=lines)
    collected: List[List[str]] = []
    need = lines
    for f in files:                                     # newest first
        try:
            opener = gzip.open if f.endswith(".gz") else open
            with opener(f, "rt", encoding="utf-8", errors="replace") as fh:
                got = [ln.rstrip("\n") for ln in fh if not grep or grep in ln]
        except OSError:
            continue
        collected.append(got[-need:])
        need -= len(collected[-1])
        if need <= 0:
            break
    for chunk in reversed(collected):
        out.extend(chunk)
    return list(out)
