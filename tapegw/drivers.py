"""Tape-library drivers.

Changer  = the robot (list slots/drives, move cartridges)   -> mtx | script | fake
Ltfs     = format / mount / unmount a tape in a drive        -> ltfs | fake

Script changer contract (for Quantum's own tooling, or anything else):
    <script> inventory              -> JSON on stdout:
         {"slots":  {"000001L7": 12, "000002L7": 13},       # barcode -> storage slot
          "drives": {"0": "000003L7", "1": null},           # drive index -> barcode or null
          "drive_source": {"0": 14}}                        # optional: home slot of loaded tapes
    <script> load <barcode> <drive>  -> move cartridge into drive, exit 0 when done
    <script> unload <drive> [<slot>] -> move cartridge back to storage, exit 0 when done
Any non-zero exit code is treated as failure; stderr is logged.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from . import logs
from .config import Config, DriveCfg

log = logging.getLogger("tapegw.drivers")


class DriverError(Exception):
    pass


@dataclass
class Inventory:
    slots: Dict[str, int] = field(default_factory=dict)          # barcode -> storage slot
    drives: Dict[int, Optional[str]] = field(default_factory=dict)  # drive idx -> barcode
    drive_source: Dict[int, int] = field(default_factory=dict)   # drive idx -> home slot
    empty_slots: List[int] = field(default_factory=list)
    ie: Dict[str, int] = field(default_factory=dict)             # barcode -> import/export slot
    ie_empty: List[int] = field(default_factory=list)


def _run(cmd: List[str], timeout: float, what: str, quiet: bool = False, show_output: bool = False) -> str:
    """Run a command (logged to commands.log); DriverError if it fails."""
    try:
        p = logs.run(cmd, timeout, what, quiet=quiet, show_output=show_output)
    except logs.CommandError as e:
        raise DriverError(str(e))
    if p.returncode != 0:
        raise DriverError(f"{what}: exit {p.returncode}: {(p.stderr or p.stdout).strip()}")
    return p.stdout


# ============================================================================ changers

class Changer:
    def inventory(self) -> Inventory: raise NotImplementedError
    def load(self, barcode: str, drive: int, slot: Optional[int]): raise NotImplementedError
    def unload(self, drive: int, barcode: Optional[str], slot: Optional[int]): raise NotImplementedError
    def transfer(self, src: int, dst: int):
        """Move a cartridge between two slots (storage <-> import/export)."""
        raise DriverError("this changer driver cannot move cartridges between slots")


_DTE = re.compile(r"^\s*Data Transfer Element (\d+):(Full|Empty)"
                  r"(?:\s*\(Storage Element (\d+) Loaded\))?(?:\s*:?\s*VolumeTag\s*=\s*(\S+))?")
_SE = re.compile(r"^\s*Storage Element (\d+)(\s+IMPORT/EXPORT)?:(Full|Empty)(?:\s*:?\s*VolumeTag\s*=\s*(\S+))?")


def parse_mtx_status(text: str) -> Inventory:
    inv = Inventory()
    for line in text.splitlines():
        m = _DTE.match(line)
        if m:
            idx = int(m.group(1))
            inv.drives[idx] = m.group(4) if m.group(2) == "Full" else None
            if m.group(3):
                inv.drive_source[idx] = int(m.group(3))
            continue
        m = _SE.match(line)
        if m:
            slot, is_ie, full, tag = int(m.group(1)), bool(m.group(2)), m.group(3) == "Full", m.group(4)
            if is_ie:                       # import/export mailslots are not used as homes
                if full and tag:
                    inv.ie[tag] = slot
                elif not full:
                    inv.ie_empty.append(slot)
                continue
            if full and tag:
                inv.slots[tag] = slot
            elif not full:
                inv.empty_slots.append(slot)
    return inv


class MtxChanger(Changer):
    """mtx against the library's SCSI medium changer (works for Quantum Scalar libraries
    that present a changer device, e.g. /dev/sg5 or /dev/tape/by-id/...-changer)."""

    def __init__(self, cfg: Config):
        self.dev, self.mtx, self.timeout = cfg.changer_device, cfg.mtx_cmd, cfg.changer_timeout_s
        if not self.dev:
            raise DriverError("changer_device must be set for the mtx driver")

    def inventory(self) -> Inventory:
        return parse_mtx_status(_run([self.mtx, "-f", self.dev, "status"], self.timeout, "mtx status", quiet=True))

    def load(self, barcode, drive, slot):
        if slot is None:
            raise DriverError(f"{barcode}: no storage slot known")
        _run([self.mtx, "-f", self.dev, "load", str(slot), str(drive)], self.timeout, f"mtx load {slot} {drive}")

    def unload(self, drive, barcode, slot):
        if slot is None:
            inv = self.inventory()
            slot = inv.drive_source.get(drive) or (inv.empty_slots[0] if inv.empty_slots else None)
        if slot is None:
            raise DriverError(f"drive {drive}: no empty slot to unload into")
        _run([self.mtx, "-f", self.dev, "unload", str(slot), str(drive)], self.timeout, f"mtx unload {slot} {drive}")

    def transfer(self, src, dst):
        _run([self.mtx, "-f", self.dev, "transfer", str(src), str(dst)], self.timeout, f"mtx transfer {src} {dst}")


class ScriptChanger(Changer):
    def __init__(self, cfg: Config):
        self.script, self.timeout = cfg.changer_script, cfg.changer_timeout_s
        if not self.script:
            raise DriverError("changer_script must be set for the script driver")

    def inventory(self) -> Inventory:
        d = json.loads(_run([self.script, "inventory"], self.timeout, "changer inventory", quiet=True))
        return Inventory(
            slots={k: int(v) for k, v in d.get("slots", {}).items()},
            drives={int(k): v for k, v in d.get("drives", {}).items()},
            drive_source={int(k): int(v) for k, v in d.get("drive_source", {}).items()},
        )

    def load(self, barcode, drive, slot):
        _run([self.script, "load", barcode, str(drive)], self.timeout, f"changer load {barcode} {drive}")

    def unload(self, drive, barcode, slot):
        cmd = [self.script, "unload", str(drive)] + ([str(slot)] if slot is not None else [])
        _run(cmd, self.timeout, f"changer unload {drive}")

    def transfer(self, src, dst):
        _run([self.script, "transfer", str(src), str(dst)], self.timeout, f"changer transfer {src} {dst}")


class FakeChanger(Changer):
    """Directory-backed library for tests and dry runs (no hardware needed)."""

    def __init__(self, cfg: Config):
        self.delay = cfg.fake_load_delay_s
        self.lock = threading.Lock()
        self.slots: Dict[str, int] = {bc: i + 1 for i, bc in enumerate(cfg.fake_tapes)}
        self.drives: Dict[int, Optional[str]] = {d.index: None for d in cfg.drives}
        self.source: Dict[int, int] = {}
        self.loads = 0                      # for assertions in tests
        self.load_log: List[tuple] = []
        self.ie_base = 1000                 # import/export slots are 1000, 1001, ...
        self.ie: Dict[int, Optional[str]] = {self.ie_base + i: None for i in range(cfg.fake_ie_slots)}

    def inventory(self) -> Inventory:
        with self.lock:
            used = set(self.slots.values()) | set(self.source.values())
            return Inventory(slots=dict(self.slots), drives=dict(self.drives), drive_source=dict(self.source),
                             empty_slots=[s for s in range(1, 21) if s not in used],
                             ie={bc: s for s, bc in self.ie.items() if bc},
                             ie_empty=[s for s, bc in self.ie.items() if bc is None])

    def transfer(self, src, dst):
        with self.lock:
            if src in self.ie:
                bc = self.ie[src]
                if bc is None or dst in self.ie or dst in self.slots.values() or dst in self.source.values():
                    raise DriverError(f"fake: cannot transfer {src} -> {dst}")
                self.ie[src] = None
                self.slots[bc] = dst
            else:
                bc = next((b for b, s in self.slots.items() if s == src), None)
                if bc is None or self.ie.get(dst, "x") is not None:
                    raise DriverError(f"fake: cannot transfer {src} -> {dst}")
                del self.slots[bc]
                self.ie[dst] = bc

    def take_from_ie(self, barcode):
        """Operator removes a cartridge from the I/E station (tests)."""
        with self.lock:
            for s, bc in self.ie.items():
                if bc == barcode:
                    self.ie[s] = None
                    return True
        return False

    def put_into_ie(self, barcode):
        """Operator puts a cartridge into the I/E station (tests)."""
        with self.lock:
            for s, bc in self.ie.items():
                if bc is None:
                    self.ie[s] = barcode
                    return s
        raise DriverError("fake: I/E station full")

    def load(self, barcode, drive, slot):
        time.sleep(self.delay)
        with self.lock:
            if self.drives.get(drive) is not None:
                raise DriverError(f"fake: drive {drive} not empty")
            if barcode not in self.slots:
                raise DriverError(f"fake: {barcode} not in a storage slot")
            self.source[drive] = self.slots.pop(barcode)
            self.drives[drive] = barcode
            self.loads += 1
            self.load_log.append((barcode, drive))

    def unload(self, drive, barcode, slot):
        time.sleep(self.delay)
        with self.lock:
            bc = self.drives.get(drive)
            if bc is None:
                raise DriverError(f"fake: drive {drive} empty")
            self.slots[bc] = self.source.pop(drive)
            self.drives[drive] = None


# ============================================================================ LTFS

class Ltfs:
    def format(self, drive: DriveCfg, barcode: str): raise NotImplementedError
    def reformat(self, drive: DriveCfg, barcode: str): raise NotImplementedError
    def check(self, drive: DriveCfg) -> str: raise NotImplementedError
    def wait_ready(self, drive: DriveCfg, timeout: float): pass
    def mount(self, drive: DriveCfg, barcode: str) -> str: raise NotImplementedError
    def unmount(self, drive: DriveCfg): raise NotImplementedError
    def cleanup(self, drive: DriveCfg): pass

    def readonly(self, path: str) -> bool:
        """True if the mounted tape is read-only (LTFS mounts near-full cartridges read-only)."""
        return bool(os.statvfs(path).f_flag & os.ST_RDONLY)

    @staticmethod
    def free_bytes(path: str) -> int:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize


class RealLtfs(Ltfs):
    """Runs `ltfs -f` (foreground FUSE process) per drive and keeps the Popen so we can wait
    for the process to exit after unmount: that is when the LTFS index is on tape."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.procs: Dict[int, tuple] = {}

    def _fmt(self, tpl: str, drive: DriveCfg, barcode: str = "") -> List[str]:
        return shlex.split(tpl.format(devname=drive.devname, mountpoint=drive.mountpoint, barcode=barcode,
                                      serial=barcode[:6], index=drive.index))

    def format(self, drive, barcode):
        log.warning("formatting %s in drive %s with mkltfs", barcode, drive.index)
        _run(self._fmt(self.cfg.ltfs_format_cmd, drive, barcode), self.cfg.mount_timeout_s, f"mkltfs {barcode}",
             show_output=True)

    def reformat(self, drive, barcode):
        tpl = self.cfg.ltfs_reformat_cmd
        if not tpl:
            parts = self.cfg.ltfs_format_cmd.split(None, 1)
            tpl = parts[0] + " -f " + (parts[1] if len(parts) > 1 else "")
        log.warning("REFORMATTING %s in drive %s (all data on it is lost)", barcode, drive.index)
        _run(self._fmt(tpl, drive, barcode), self.cfg.mount_timeout_s, f"mkltfs (reformat) {barcode}", show_output=True)

    def check(self, drive):
        if not self.cfg.ltfs_check_cmd:
            raise DriverError("ltfs_check_cmd is not set")
        cmd = self._fmt(self.cfg.ltfs_check_cmd, drive)
        try:
            p = logs.run(cmd, self.cfg.mount_timeout_s, f"ltfsck drive{drive.index}", show_output=True)
        except logs.CommandError as e:
            raise DriverError(str(e))
        out = (p.stdout + p.stderr).strip()
        if p.returncode != 0:
            raise DriverError(f"ltfsck exit {p.returncode}: {out[-800:]}")
        return out[-800:]

    def wait_ready(self, drive, timeout):
        """Poll until the drive reports ready. A new LTO-9 cartridge is calibrated on its first load
        (media optimization), which can take up to about two hours."""
        if not self.cfg.ready_cmd:
            return
        cmd = self._fmt(self.cfg.ready_cmd, drive)
        deadline = time.time() + timeout
        t0 = time.time()
        polls = 0
        while True:
            try:
                rc = logs.run(cmd, 60, f"ready? drive{drive.index}", quiet=polls > 0).returncode
                polls += 1
                if rc == 0:
                    if polls > 1:
                        logs.cmd_log.info("ready? drive%s: ready after %.0fs (%d polls)", drive.index,
                                          time.time() - t0, polls)
                    log.info("drive %s ready after %.0fs", drive.index, time.time() - t0)
                    return
            except logs.CommandError as e:
                if "timed out" not in str(e):
                    raise DriverError(f"{cmd[0]} not found (install sg3_utils or set ready_cmd)")
            if time.time() > deadline:
                raise DriverError(f"drive {drive.index} not ready after {timeout}s")
            time.sleep(30)

    def mount(self, drive, barcode):
        mp = drive.mountpoint
        os.makedirs(mp, exist_ok=True)
        fg = self.cfg.ltfs_foreground
        cmd = self._fmt(self.cfg.ltfs_mount_cmd, drive, barcode)
        logs.cmd_log.info("ltfs mount %s drive%s: %s", barcode, drive.index, logs._q(cmd))
        t0 = time.time()
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except OSError as e:
            logs.cmd_log.error("ltfs mount %s: cannot run: %s", barcode, e)
            raise DriverError(f"cannot start ltfs: {e}")
        errf = logs.ProcessLog(f"ltfs drive{drive.index} {barcode}", proc.stdout)
        deadline = time.time() + self.cfg.mount_timeout_s
        while True:
            rc = proc.poll()
            if rc is not None and (fg or rc != 0):     # foreground: any exit is a failure
                time.sleep(0.2)                         # let the pump catch the last lines
                logs.cmd_log.warning("ltfs mount %s: exit %s after %.1fs", barcode, rc, time.time() - t0)
                raise DriverError(f"ltfs exited {rc} mounting {barcode}: {errf.text()[-500:]}")
            if os.path.ismount(mp):
                logs.cmd_log.info("ltfs mount %s drive%s: mounted on %s after %.1fs", barcode, drive.index, mp,
                                  time.time() - t0)
                break
            if time.time() > deadline:
                if rc is None:
                    proc.kill()
                logs.cmd_log.error("ltfs mount %s: TIMEOUT after %ss", barcode, self.cfg.mount_timeout_s)
                raise DriverError(f"ltfs mount of {barcode} timed out after {self.cfg.mount_timeout_s}s")
            time.sleep(1)
        self.procs[drive.index] = (proc if fg else None, errf)
        return mp

    def _daemon_running(self, drive) -> bool:
        pat = rf"(^|/)ltfs .*{re.escape(drive.mountpoint)}( |$)"
        try:
            return logs.run(["pgrep", "-f", pat], 30, "pgrep ltfs", quiet=True).returncode == 0
        except logs.CommandError:
            raise DriverError("pgrep not found; install procps or run ltfs in the foreground (ltfs_foreground = true)")

    def unmount(self, drive):
        entry = self.procs.pop(drive.index, None)
        if entry is None:
            return
        proc, errf = entry
        # `umount` returns BEFORE LTFS has finished writing the index. The tape is only consistent
        # (and may only be unloaded) once the ltfs process has exited.
        t0 = time.time()
        _run(self._fmt(self.cfg.ltfs_umount_cmd, drive), self.cfg.umount_timeout_s, f"umount drive{drive.index}")
        if proc is not None:
            try:
                rc = proc.wait(timeout=self.cfg.umount_timeout_s)
            except subprocess.TimeoutExpired:
                logs.cmd_log.error("ltfs drive%s: did not exit %ss after unmount", drive.index, self.cfg.umount_timeout_s)
                raise DriverError(f"ltfs on drive {drive.index} did not exit after unmount")
            time.sleep(0.2)
            if rc != 0:
                logs.cmd_log.warning("ltfs drive%s: exit %s after unmount", drive.index, rc)
                raise DriverError(f"ltfs exited {rc} on unmount: {errf.text()[-500:]}")
        else:
            deadline = time.time() + self.cfg.umount_timeout_s
            while self._daemon_running(drive):
                if time.time() > deadline:
                    logs.cmd_log.error("ltfs drive%s: still running %ss after unmount", drive.index,
                                       self.cfg.umount_timeout_s)
                    raise DriverError(f"ltfs on drive {drive.index} still running after unmount")
                time.sleep(1)
        logs.cmd_log.info("ltfs drive%s: index written, ltfs exited %.1fs after unmount", drive.index, time.time() - t0)

    def cleanup(self, drive):
        if os.path.ismount(drive.mountpoint):
            log.warning("stale mount on %s, unmounting", drive.mountpoint)
            try:
                logs.run(["fusermount", "-u", "-z", drive.mountpoint], 60, f"fusermount drive{drive.index}")
            except logs.CommandError:
                pass


class FakeLtfs(Ltfs):
    """A tape is a directory under fake_root/tapes/<barcode>."""

    def __init__(self, cfg: Config, changer: FakeChanger):
        self.cfg, self.changer = cfg, changer
        self.root = os.path.join(cfg.fake_root, "tapes")
        os.makedirs(self.root, exist_ok=True)
        self.mounted: Dict[int, str] = {}
        self.formats: List[str] = []
        self.reformats: List[str] = []
        self.checks: List[str] = []
        self.readonly_tapes: set = set()          # barcodes that "mount read-only" (tests)

    def readonly(self, path: str) -> bool:
        return os.path.basename(path) in self.readonly_tapes

    def _dir(self, barcode):
        return os.path.join(self.root, barcode)

    def format(self, drive, barcode):
        assert self.changer.drives.get(drive.index) == barcode, "format: tape not in drive"
        os.makedirs(self._dir(barcode), exist_ok=True)
        open(os.path.join(self._dir(barcode), ".ltfs_formatted"), "w").close()
        self.formats.append(barcode)

    def reformat(self, drive, barcode):
        assert self.changer.drives.get(drive.index) == barcode, "reformat: tape not in drive"
        shutil.rmtree(self._dir(barcode), ignore_errors=True)
        self.format(drive, barcode)
        self.reformats.append(barcode)

    def check(self, drive):
        bc = self.changer.drives.get(drive.index)
        self.checks.append(bc)
        return f"fake ltfsck: {bc} consistent"

    def mount(self, drive, barcode):
        time.sleep(self.cfg.fake_mount_delay_s)
        if self.changer.drives.get(drive.index) != barcode:
            raise DriverError(f"fake ltfs: {barcode} not loaded in drive {drive.index}")
        if not os.path.exists(os.path.join(self._dir(barcode), ".ltfs_formatted")):
            raise DriverError(f"fake ltfs: {barcode} is not LTFS formatted")
        self.mounted[drive.index] = barcode
        return self._dir(barcode)

    def unmount(self, drive):
        self.mounted.pop(drive.index, None)

    def free_bytes(self, path: str) -> int:
        used = 0
        for dp, _, files in os.walk(path):
            for f in files:
                used += os.path.getsize(os.path.join(dp, f))
        return max(0, self.cfg.fake_tape_capacity - used)


def make_drivers(cfg: Config):
    if cfg.changer_driver == "mtx":
        changer: Changer = MtxChanger(cfg)
    elif cfg.changer_driver == "script":
        changer = ScriptChanger(cfg)
    elif cfg.changer_driver == "fake":
        changer = FakeChanger(cfg)
    else:
        raise DriverError(f"unknown changer_driver {cfg.changer_driver!r}")
    if cfg.ltfs_driver == "ltfs":
        ltfs: Ltfs = RealLtfs(cfg)
    elif cfg.ltfs_driver == "fake":
        if not isinstance(changer, FakeChanger):
            raise DriverError("ltfs_driver=fake requires changer_driver=fake")
        ltfs = FakeLtfs(cfg, changer)
    else:
        raise DriverError(f"unknown ltfs_driver {cfg.ltfs_driver!r}")
    return changer, ltfs
