"""Drive pool: hands out exclusive leases on a mounted tape, swapping cartridges as needed."""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Set

from .config import Config, DriveCfg
from .drivers import Changer, DriverError, Ltfs

from . import logs

log = logging.getLogger("tapegw.library")


class LibraryError(Exception):
    pass


@dataclass
class DriveState:
    cfg: DriveCfg
    barcode: Optional[str] = None     # tape loaded (or being loaded) in this drive
    mounted: bool = False
    path: Optional[str] = None        # where the mounted tape's filesystem is visible
    busy: bool = False
    last_used: float = 0.0


class Lease:
    def __init__(self, lib: "Library", drive: DriveState, path: str, writable: bool):
        self.lib, self.drive, self.path, self.writable = lib, drive, path, writable
        self.barcode = drive.barcode
        self._released = False

    def free_bytes(self) -> int:
        return self.lib.ltfs.free_bytes(self.path)

    def readonly(self) -> bool:
        return self.lib.ltfs.readonly(self.path)

    def commit(self):
        """Unmount so LTFS writes its index. Raises if that fails; the data is not safe until it returns."""
        self.lib._unmount(self.drive, self.barcode, "write done")

    def release(self):
        if self._released:
            return
        self._released = True
        if self.writable and self.drive.mounted:
            try:
                self.lib._unmount(self.drive, self.barcode, "write done")
            except Exception:
                log.exception("unmount on release failed for %s", self.barcode)
        with self.lib.cond:
            self.drive.busy = False
            self.drive.last_used = time.time()
            self.lib.cond.notify_all()

    def unload(self):
        """Unmount if mounted, put the cartridge back into its slot, free the drive."""
        d, lib = self.drive, self.lib
        try:
            unloaded = False
            if d.mounted:
                unloaded = lib._unmount(d, self.barcode, "unload requested")
            if not unloaded and d.barcode:
                lib._unload(d, d.barcode, "unload requested")
                d.barcode = None
        finally:
            self.release()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


class Library:
    def __init__(self, cfg: Config, changer: Changer, ltfs: Ltfs):
        self.cfg, self.changer, self.ltfs = cfg, changer, ltfs
        self.drives: List[DriveState] = [DriveState(d) for d in cfg.drives]
        self.cond = threading.Condition()
        self.changer_lock = threading.Lock()
        self.waiting_recalls = 0
        self.present: Set[str] = set()
        self.home: Dict[str, int] = {}
        self._stop = threading.Event()
        self._last_refresh = 0.0

    # -- lifecycle ---------------------------------------------------------------------------
    def start(self):
        for d in self.drives:
            self.ltfs.cleanup(d.cfg)
        self.refresh()
        threading.Thread(target=self._janitor, name="library-janitor", daemon=True).start()

    def stop(self):
        self._stop.set()
        with self.cond:
            idle = [d for d in self.drives if d.mounted and not d.busy]
            for d in idle:
                d.busy = True
        for d in idle:
            try:
                self._unmount(d, d.barcode, "shutdown")
            except Exception:
                log.exception("unmount at shutdown failed")

    def refresh(self):
        with self.changer_lock:
            inv = self.changer.inventory()
        with self.cond:
            self.present = set(inv.slots) | {b for b in inv.drives.values() if b}
            self.home.update(inv.slots)
            for idx, bc in inv.drives.items():
                if bc and idx in inv.drive_source:
                    self.home[bc] = inv.drive_source[idx]
            for d in self.drives:
                if not d.busy:
                    d.barcode = inv.drives.get(d.cfg.index)
                    if d.barcode is None:
                        d.mounted = False
        self._last_refresh = time.time()

    def refresh_safe(self):
        try:
            self.refresh()
        except Exception:
            log.exception("inventory refresh failed")

    # -- queries ---------------------------------------------------------------------------------
    def is_present(self, barcode: str) -> bool:
        return barcode in self.present

    def loaded_barcodes(self) -> Set[str]:
        with self.cond:
            return {d.barcode for d in self.drives if d.barcode}

    def snapshot(self) -> list:
        with self.cond:
            return [{"drive": d.cfg.index, "barcode": d.barcode, "mounted": d.mounted, "busy": d.busy}
                    for d in self.drives]

    # -- leases ------------------------------------------------------------------------------------
    def _find(self, barcode: str) -> Optional[DriveState]:
        for d in self.drives:
            if d.barcode == barcode:
                return d
        return None

    def _pick_idle(self) -> Optional[DriveState]:
        idle = [d for d in self.drives if not d.busy]
        if not idle:
            return None
        return min(idle, key=lambda d: (d.barcode is not None, d.mounted, d.last_used))

    def acquire(self, barcode: str, writable: bool = False, recall: bool = False,
                format_new: bool = False, mount: bool = True) -> Lease:
        """mount=False: only load the cartridge (for calibration, ltfsck, reformat); the lease's
        path is None and the tape is guaranteed not to be mounted."""
        if not self.drives:
            raise LibraryError("no drives configured")
        swap = False
        old_barcode, old_mounted = None, False
        counted = False
        with self.cond:
            try:
                while True:
                    d = self._find(barcode)
                    if d is not None:
                        if not d.busy:
                            d.busy = True
                            break
                    elif not (writable and self.waiting_recalls > 0):   # recalls get drives first
                        d = self._pick_idle()
                        if d is not None:
                            d.busy = True
                            old_barcode, old_mounted = d.barcode, d.mounted
                            d.barcode, d.mounted, swap = barcode, False, True
                            break
                    if recall and not counted:
                        self.waiting_recalls += 1
                        counted = True
                    self.cond.wait(timeout=5)
            finally:
                if counted:
                    self.waiting_recalls -= 1

        why = "write" if writable else "recall" if recall else "maintenance" if not mount else "read"
        try:
            if swap:
                unloaded = False
                if old_mounted:
                    unloaded = self._unmount(d, old_barcode, f"drive needed for {barcode}")
                if old_barcode and not unloaded:
                    self._unload(d, old_barcode, f"drive needed for {barcode}")
                self._load(d, barcode, why)
            if not mount:
                if d.mounted and self._unmount(d, barcode, "needed unmounted"):   # eject_on_unmount: reload
                    self._load(d, barcode, why)
                    d.barcode = barcode
                return Lease(self, d, None, writable)
            if format_new:
                t0 = time.time()
                logs.tape(barcode, "formatting (mkltfs)", drive=d.cfg.index)
                self.ltfs.format(d.cfg, barcode)
                logs.tape(barcode, "formatted in %.0fs", time.time() - t0, drive=d.cfg.index)
            if not d.mounted:
                t0 = time.time()
                d.path = self.ltfs.mount(d.cfg, barcode)
                d.mounted = True
                ro = self.ltfs.readonly(d.path) if d.path else False
                logs.tape(barcode, "mounted in %.1fs for %s%s", time.time() - t0, why, " (read-only)" if ro else "",
                          drive=d.cfg.index)
            return Lease(self, d, d.path, writable)
        except Exception as e:
            logs.tape(barcode, "acquire for %s failed: %s", why, e, drive=d.cfg.index, level=logging.ERROR)
            try:
                self.refresh_after_error(d)
            finally:
                with self.cond:
                    d.busy = False
                    self.cond.notify_all()
            raise LibraryError(str(e)) from e

    # -- import / export ----------------------------------------------------------------------------
    def inventory(self):
        with self.changer_lock:
            return self.changer.inventory()

    def export_cartridge(self, barcode: str) -> Optional[int]:
        """Move a cartridge from its storage slot to a free import/export slot.
        Returns the I/E slot, or None when the partition has no free I/E slot (the operator then
        removes the cartridge through the library's own Export function)."""
        inv = self.inventory()
        if barcode in inv.ie:
            return inv.ie[barcode]
        if barcode not in inv.slots:
            raise LibraryError(f"{barcode} is not in a storage slot")
        if not inv.ie_empty:
            return None
        dst = inv.ie_empty[0]
        with self.changer_lock:
            self.changer.transfer(inv.slots[barcode], dst)
        logs.tape(barcode, "exported: slot %s -> import/export slot %s", inv.slots[barcode], dst)
        self.refresh_safe()
        return dst

    def import_cartridge(self, barcode: str) -> int:
        """Move a cartridge from the I/E station into a free storage slot (or confirm it is
        already in a storage slot). Returns the storage slot."""
        inv = self.inventory()
        if barcode in inv.slots:
            self.refresh_safe()
            return inv.slots[barcode]
        if barcode not in inv.ie:
            raise LibraryError(f"{barcode} is neither in the I/E station nor in a storage slot; "
                               f"insert it (or import it with the library's own Import function) and retry")
        if not inv.empty_slots:
            raise LibraryError("no empty storage slot in this partition")
        dst = inv.empty_slots[0]
        with self.changer_lock:
            self.changer.transfer(inv.ie[barcode], dst)
        logs.tape(barcode, "imported: import/export slot %s -> slot %s", inv.ie[barcode], dst)
        self.refresh_safe()
        return dst

    def refresh_after_error(self, d: DriveState):
        try:
            with self.changer_lock:
                inv = self.changer.inventory()
            d.barcode = inv.drives.get(d.cfg.index)
            d.mounted = False
            self.present = set(inv.slots) | {b for b in inv.drives.values() if b}
        except Exception:
            log.exception("inventory after error failed")
            d.barcode, d.mounted = None, False

    def _load(self, d: DriveState, barcode: str, why: str):
        t0 = time.time()
        slot = self.home.get(barcode)
        with self.changer_lock:
            self.changer.load(barcode, d.cfg.index, slot)
        logs.tape(barcode, "loaded from slot %s in %.1fs for %s", slot if slot is not None else "?",
                  time.time() - t0, why, drive=d.cfg.index)

    def _unload(self, d: DriveState, barcode: str, why: str):
        t0 = time.time()
        slot = self.home.get(barcode)
        with self.changer_lock:
            self.changer.unload(d.cfg.index, barcode, slot)
        logs.tape(barcode, "unloaded to slot %s in %.1fs (%s)", slot if slot is not None else "?",
                  time.time() - t0, why, drive=d.cfg.index)

    def _unmount(self, d: DriveState, barcode: Optional[str], why: str = "") -> bool:
        """Unmount (LTFS writes its index and exits). With ltfs_eject_on_unmount the cartridge is
        also moved back to its slot. Returns True if the cartridge was unloaded."""
        t0 = time.time()
        self.ltfs.unmount(d.cfg)
        d.mounted = False
        logs.tape(barcode, "unmounted, index written, in %.1fs%s", time.time() - t0, f" ({why})" if why else "",
                  drive=d.cfg.index)
        if self.cfg.ltfs_eject_on_unmount and barcode:
            self._unload(d, barcode, "eject on unmount")
            if d.barcode == barcode:
                d.barcode = None
            return True
        return False

    # -- housekeeping --------------------------------------------------------------------------------
    def _janitor(self):
        while not self._stop.wait(10):
            now = time.time()
            victims = []
            with self.cond:
                for d in self.drives:
                    if d.mounted and not d.busy and now - d.last_used > self.cfg.idle_unmount_s:
                        d.busy = True
                        victims.append(d)
            for d in victims:
                try:
                    bc = d.barcode
                    self._unmount(d, bc, f"idle for {self.cfg.idle_unmount_s}s")
                except Exception:
                    log.exception("idle unmount failed")
                finally:
                    with self.cond:
                        d.busy = False
                        self.cond.notify_all()
            if now - self._last_refresh > self.cfg.inventory_refresh_s:
                try:
                    self.refresh()
                except Exception:
                    log.exception("inventory refresh failed")
