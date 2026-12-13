"""Cartridge maintenance: prepare (calibrate + format), verify, check, recopy, reformat,
offsite export / import, retire / reactivate.

Jobs that need a drive run in a small worker pool (`maint_workers`, default 1) so maintenance
never takes more than that many drives. They take drives with the same priority as tape writers:
a waiting recall always gets a drive first, and long jobs (verify, recopy) step aside between
objects when a recall is waiting.

While a job works on a cartridge, the tape writer is told to leave that cartridge alone.
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Dict, List, Optional

from .library import LibraryError

from . import logs

log = logging.getLogger("tapegw.maint")

COPY_BUF = 16 * 1024 * 1024
MAX_JOBS = 100
DRIVE_ACTIONS = ("prepare", "calibrate", "verify", "check", "recopy", "reformat")
QUICK_ACTIONS = ("export", "import", "retire", "reactivate")


class MaintError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class Job:
    def __init__(self, action: str, barcode: str, opts: dict):
        self.id = uuid.uuid4().hex[:10]
        self.action, self.barcode, self.opts = action, barcode, opts
        self.state = "queued"                   # queued | running | done | failed
        self.created = time.time()
        self.started: Optional[float] = None
        self.finished: Optional[float] = None
        self.message = ""
        self.progress: Dict[str, int] = {}
        self.errors: List[str] = []

    def as_dict(self) -> dict:
        return {"id": self.id, "action": self.action, "barcode": self.barcode, "opts": self.opts,
                "state": self.state, "created": self.created, "started": self.started,
                "finished": self.finished, "message": self.message, "progress": dict(self.progress),
                "errors": self.errors[:20], "error_count": len(self.errors)}


class Maintenance:
    def __init__(self, gw):
        self.gw = gw
        self.cfg, self.catalog, self.library = gw.cfg, gw.catalog, gw.library
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.jobs: Dict[str, Job] = {}
        self.queue: List[Job] = []
        self._stop = False
        self.threads: List[threading.Thread] = []

    def start(self):
        for i in range(max(1, self.cfg.maint_workers)):
            t = threading.Thread(target=self._worker, name=f"maint-{i}", daemon=True)
            t.start()
            self.threads.append(t)

    def stop(self):
        with self.cond:
            self._stop = True
            self.cond.notify_all()

    # -- public ------------------------------------------------------------------------------------
    def submit(self, action: str, barcode: str, **opts) -> dict:
        if action not in DRIVE_ACTIONS + QUICK_ACTIONS:
            raise MaintError(f"unknown action {action!r}")
        tape = self.catalog.get_tape(barcode)
        if tape is None:
            raise MaintError(f"{barcode} is not registered (tapegw tapes add)", 404)
        self._precheck(action, tape, opts)
        job = Job(action, barcode, opts)
        with self.cond:
            if any(j.barcode == barcode and j.state in ("queued", "running") for j in self.jobs.values()):
                raise MaintError(f"a maintenance job for {barcode} is already queued or running", 409)
            self.jobs[job.id] = job
            self._trim()
        if action in QUICK_ACTIONS:
            self._run(job)                       # fast: answer with the result
        else:
            with self.cond:
                self.queue.append(job)
                self.cond.notify_all()
        return job.as_dict()

    def get(self, job_id: str) -> Optional[dict]:
        j = self.jobs.get(job_id)
        return j.as_dict() if j else None

    def list(self) -> List[dict]:
        with self.lock:
            jobs = sorted(self.jobs.values(), key=lambda j: j.created, reverse=True)
        return [j.as_dict() for j in jobs]

    def held(self) -> List[str]:
        with self.gw.migrator.lock:
            return sorted(self.gw.migrator.held)

    def offsite_candidates(self) -> List[dict]:
        """Cartridges that can leave the library without leaving any object without an onsite copy.
        Full cartridges are the natural candidates; a cartridge's partner stays in the library."""
        out = []
        for t in self.catalog.list_tapes():
            if t["state"] in ("offsite", "retired", "new") or not t["objects"]:
                continue
            sole = self.catalog.sole_onsite_count(t["barcode"])
            out.append({"barcode": t["barcode"], "state": t["state"], "objects": t["objects"],
                        "written_bytes": t["written_bytes"], "sole_onsite_objects": sole,
                        "safe": sole == 0, "recommended": sole == 0 and t["state"] == "full"})
        return out

    # -- checks before queueing ----------------------------------------------------------------------
    def _precheck(self, action: str, tape: dict, opts: dict):
        st, bc = tape["state"], tape["barcode"]
        if action in DRIVE_ACTIONS and st == "offsite":
            raise MaintError(f"{bc} is offsite; import it first")
        if action in DRIVE_ACTIONS and not self.library.is_present(bc):
            self.library.refresh_safe()
            if not self.library.is_present(bc):
                raise MaintError(f"{bc} is not in the library")
        if action == "prepare" and st != "new":
            raise MaintError(f"{bc} is already formatted (state {st}); use calibrate to only load it")
        if action == "export":
            if st == "offsite":
                raise MaintError(f"{bc} is already offsite")
            sole = self.catalog.sole_onsite_count(bc)
            if sole and not opts.get("force"):
                raise MaintError(f"{bc} holds {sole} object(s) with no other copy in the library; exporting it "
                                 f"would leave them offsite only (use force to do it anyway)", 409)
        if action == "import" and st != "offsite":
            raise MaintError(f"{bc} is not offsite (state {st})")
        if action == "reformat":
            n = self.catalog.tape_object_count(bc)
            if n:
                raise MaintError(f"{bc} still holds {n} object(s); run recopy first", 409)
            if not opts.get("confirm"):
                raise MaintError("reformat erases the cartridge: confirm it")
        if action == "retire" and st in ("retired", "offsite"):
            raise MaintError(f"{bc} is {st}")
        if action == "reactivate" and st != "retired":
            raise MaintError(f"{bc} is not retired (state {st})")

    # -- worker ------------------------------------------------------------------------------------------
    def _worker(self):
        while True:
            with self.cond:
                while not self.queue and not self._stop:
                    self.cond.wait(5)
                if self._stop:
                    return
                job = self.queue.pop(0)
            self._run(job)

    def _run(self, job: Job):
        job.state, job.started = "running", time.time()
        logs.tape(job.barcode, "maintenance %s started (job %s)", job.action, job.id)
        try:
            getattr(self, "_do_" + job.action)(job)
            job.state = "done" if not job.errors else "failed"
        except (MaintError, LibraryError) as e:
            job.state, job.message = "failed", str(e)
        except Exception as e:
            log.exception("maintenance %s %s crashed", job.action, job.barcode)
            job.state, job.message = "failed", f"internal error: {e}"
        job.finished = time.time()
        logs.tape(job.barcode, "maintenance %s %s after %.0fs: %s", job.action, job.state, job.finished - job.started,
                  job.message, level=logging.INFO if job.state == "done" else logging.WARNING)

    def _trim(self):
        if len(self.jobs) <= MAX_JOBS:
            return
        old = sorted((j for j in self.jobs.values() if j.state in ("done", "failed")), key=lambda j: j.created)
        for j in old[: len(self.jobs) - MAX_JOBS]:
            del self.jobs[j.id]

    @contextmanager
    def _hold(self, barcode: str):
        """Keep the tape writer away from this cartridge (waits while a writer is using it)."""
        m = self.gw.migrator
        while True:
            with m.lock:
                if barcode not in m.busy_tapes:
                    m.held.add(barcode)
                    break
            time.sleep(2)
        try:
            yield
        finally:
            with m.lock:
                m.held.discard(barcode)
            m.kick.set()

    def _lease(self, barcode: str, mount: bool):
        return self.library.acquire(barcode, writable=True, mount=mount)

    def _wait_for_recalls(self):
        while self.library.waiting_recalls > 0:
            time.sleep(2)

    # -- drive jobs ------------------------------------------------------------------------------------
    def _do_prepare(self, job: Job):
        """Load (the drive calibrates new media on first load), wait until ready, format with mkltfs."""
        with self._hold(job.barcode):
            lease = self._lease(job.barcode, mount=False)
            ok = False
            try:
                job.message = "calibrating (waiting for the drive to become ready)"
                t0 = time.time()
                self.library.ltfs.wait_ready(lease.drive.cfg, self.cfg.ready_timeout_s)
                cal = time.time() - t0
                job.message = "formatting"
                self.library.ltfs.format(lease.drive.cfg, job.barcode)
                now = time.time()
                self.catalog.update_tape(job.barcode, state="active", calibrated=now)
                ok = True
                job.message = f"calibrated ({cal:.0f}s) and formatted; ready for writing"
            finally:
                try:
                    lease.unload()
                except Exception as e:
                    job.errors.append(f"unload failed: {e}")
                    if ok:
                        job.message += "; unload failed, check the drive"

    def _do_calibrate(self, job: Job):
        """Only load and wait until ready: runs the LTO-9 media optimization ahead of time."""
        with self._hold(job.barcode):
            lease = self._lease(job.barcode, mount=False)
            try:
                job.message = "calibrating (waiting for the drive to become ready)"
                t0 = time.time()
                self.library.ltfs.wait_ready(lease.drive.cfg, self.cfg.ready_timeout_s)
                self.catalog.update_tape(job.barcode, calibrated=time.time())
                job.message = f"ready after {time.time() - t0:.0f}s"
            finally:
                lease.unload()

    def _do_check(self, job: Job):
        """ltfsck: consistency check, and recovery of the index after a crash or power loss."""
        with self._hold(job.barcode):
            lease = self._lease(job.barcode, mount=False)
            try:
                self.library.ltfs.wait_ready(lease.drive.cfg, self.cfg.ready_timeout_s)
                out = self.library.ltfs.check(lease.drive.cfg)
                self.catalog.update_tape(job.barcode, checked=time.time())
                job.message = out.splitlines()[-1] if out else "ltfsck finished"
            finally:
                lease.unload()

    def _do_reformat(self, job: Job):
        with self._hold(job.barcode):
            if self.catalog.tape_object_count(job.barcode):          # changed since queueing?
                raise MaintError(f"{job.barcode} is no longer empty; reformat cancelled")
            lease = self._lease(job.barcode, mount=False)
            try:
                self.library.ltfs.wait_ready(lease.drive.cfg, self.cfg.ready_timeout_s)
                self.library.ltfs.reformat(lease.drive.cfg, job.barcode)
                self.catalog.reset_tape(job.barcode)
                job.message = "reformatted; the cartridge is empty and active again"
            finally:
                lease.unload()

    def _do_verify(self, job: Job):
        """Read every object on the cartridge and compare size and MD5 with the catalog.
        With repair, a bad copy is dropped and the object is copied again from its other copy."""
        bc, repair = job.barcode, bool(job.opts.get("repair"))
        total = self.catalog.tape_object_count(bc)
        job.progress = {"objects": total, "checked": 0, "bytes": 0, "bad": 0, "repaired": 0}
        bad: List[dict] = []
        after = -1
        with self._hold(bc):
            while True:
                rows = self.catalog.tape_contents(bc, after, 500)
                if not rows:
                    break
                self._wait_for_recalls()
                lease = self.library.acquire(bc)
                try:
                    for r in rows:
                        if self.library.waiting_recalls > 0:
                            break                              # step aside; resume at r
                        err = self._check_copy(lease.path, r)
                        after = r["seq"]
                        job.progress["checked"] += 1
                        job.progress["bytes"] += r["size"]
                        if err:
                            job.progress["bad"] += 1
                            job.errors.append(f"{r['bucket']}/{r['key']}: {err}")
                            bad.append(r)
                        job.message = f"{job.progress['checked']} of {total} objects read"
                finally:
                    lease.release()
        if repair:
            for r in bad:
                if self._repair(bc, r):
                    job.progress["repaired"] += 1
            if bad:
                self.gw.migrator.flush()
        res = (f"ok: {job.progress['checked']} objects" if not bad else
               f"{len(bad)} bad of {job.progress['checked']} objects")
        self.catalog.update_tape(bc, verified=time.time(), verify_result=res)
        job.message = res + (f", {job.progress['repaired']} re-copied" if repair and bad else "")
        if bad and repair and job.progress["repaired"] == len(bad):
            job.errors.clear()                                  # all repaired: the job succeeded

    @staticmethod
    def _check_copy(root: str, r: dict) -> Optional[str]:
        import os
        path = os.path.join(root, r["path"])
        md5, n = hashlib.md5(), 0
        try:
            with open(path, "rb") as f:
                while True:
                    buf = f.read(COPY_BUF)
                    if not buf:
                        break
                    md5.update(buf)
                    n += len(buf)
        except OSError as e:
            return f"read error: {e.strerror or e}"
        if n != r["size"]:
            return f"size {n} != {r['size']}"
        etag = r["etag"].strip('"')
        if "-" not in etag and md5.hexdigest() != etag:
            return "checksum mismatch"
        return None

    def _repair(self, bc: str, r: dict) -> bool:
        """Drop the bad copy; the object is then copied again (from the cache, or after a recall
        from its other copy)."""
        others = [c for c in self.catalog.copies_of(r["id"]) if c["barcode"] != bc]
        obj = self.catalog.get_object_by_id(r["id"])
        if obj is None:
            return True
        if not others and not obj["in_cache"]:
            return False                                         # the bad copy is the only one
        self.catalog.drop_copy(r["id"], bc)
        if not obj["in_cache"]:
            req = self.gw.recaller.request(self.catalog.get_object_by_id(r["id"]))
            req.event.wait(self.cfg.recall_timeout_s)
            return req.event.is_set() and req.error is None
        return True

    def _do_recopy(self, job: Job):
        """Move every object off this cartridge: read it into the disk cache (from this or the other
        copy), forget this copy, and let the tape writer make a new copy on another cartridge.
        The cartridge is retired first so nothing new is written to it. Afterwards it is empty
        (all its space dead) and can be reformatted."""
        bc = job.barcode
        tape = self.catalog.get_tape(bc)
        if tape["state"] != "retired":
            self.catalog.update_tape(bc, state="retired", prev_state=tape["state"])
        total = self.catalog.tape_object_count(bc)
        job.progress = {"objects": total, "moved": 0, "bytes": 0, "failed": 0}
        restores = self.gw.restores
        while True:
            rows = self.catalog.tape_contents(bc, -1, 2000)
            rows = [r for r in rows if r["id"] not in {e.split("\t")[0] for e in job.errors}]
            if not rows:
                break
            room = restores.limit_bytes()
            if room < rows[0]["size"]:
                job.message = "waiting for disk cache space (tape writer is busy)"
                self.gw.migrator.flush()
                time.sleep(30)
                continue
            chunk, used = [], 0
            for r in rows:
                if chunk and used + r["size"] > room // 2:
                    break
                chunk.append(r)
                used += r["size"]
            reqs = []
            for r in chunk:
                obj = self.catalog.get_object_by_id(r["id"])
                if obj is None:
                    continue
                if obj["in_cache"]:
                    reqs.append((r, None))
                else:
                    reqs.append((r, self.gw.recaller.request(obj)))
            for r, req in reqs:
                if req is not None:
                    req.event.wait(self.cfg.recall_timeout_s)
                    if not req.event.is_set() or req.error is not None:
                        why = req.error.message if req.error is not None else "timed out"
                        job.errors.append(f"{r['id']}\t{r['bucket']}/{r['key']}: {why}")
                        job.progress["failed"] += 1
                        continue
                self.catalog.drop_copy(r["id"], bc)
                job.progress["moved"] += 1
                job.progress["bytes"] += r["size"]
            job.message = f"{job.progress['moved']} of {total} objects staged for a new copy"
            self.gw.migrator.flush()
        # wait until the new copies are written
        deadline = time.time() + 7 * 86400
        while time.time() < deadline:
            staged = self.catalog.stats(self.cfg.copies)["staged_objects"]
            if staged == 0:
                break
            job.message = f"{job.progress['moved']} objects moved; waiting for the tape writer ({staged} staged)"
            self.gw.migrator.flush()
            time.sleep(30)
        job.errors = [e.split("\t", 1)[1] for e in job.errors]
        left = self.catalog.tape_object_count(bc)
        job.message = (f"done: {job.progress['moved']} objects copied elsewhere; {bc} is empty and retired "
                       f"(reformat it to reuse)" if left == 0 else
                       f"{left} object(s) could not be moved; {bc} stays retired")

    # -- quick actions ----------------------------------------------------------------------------------
    def _do_retire(self, job: Job):
        t = self.catalog.get_tape(job.barcode)
        self.catalog.update_tape(job.barcode, state="retired", prev_state=t["state"])
        job.message = "retired: no more writes; its copies are still read when needed"

    def _do_reactivate(self, job: Job):
        t = self.catalog.get_tape(job.barcode)
        new = t["prev_state"] if t["prev_state"] in ("active", "full", "new") else "active"
        self.catalog.update_tape(job.barcode, state=new, prev_state=None)
        job.message = f"back in use (state {new})"

    def _do_export(self, job: Job):
        bc = job.barcode
        t = self.catalog.get_tape(bc)
        with self._hold(bc):
            if bc in self.library.loaded_barcodes():             # get it out of the drive first
                lease = self.library.acquire(bc, writable=True, mount=False)
                lease.unload()
            ie = self.library.export_cartridge(bc)
        loc = job.opts.get("location") or "offsite"
        self.catalog.update_tape(bc, state="offsite", prev_state=t["state"], location=loc)
        job.message = (f"moved to I/E slot {ie}; take it out and store it at: {loc}" if ie is not None else
                       f"marked offsite ({loc}); this partition has no free I/E slot, so remove the cartridge "
                       f"with the library's own Export function")

    def _do_import(self, job: Job):
        bc = job.barcode
        t = self.catalog.get_tape(bc)
        slot = self.library.import_cartridge(bc)
        new = t["prev_state"] if t["prev_state"] in ("active", "full", "retired") else "full"
        self.catalog.update_tape(bc, state=new, prev_state=None, location=None)
        job.message = f"back in storage slot {slot} (state {new})"
