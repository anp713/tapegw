"""Recall scheduler.

A GET for an object that is only on tape registers a recall request. Requests are batched per
cartridge, so one mount serves every request for that tape:

* Gather window: a cartridge that is not loaded is mounted only once no new recall request has
  arrived for `recall_quiet_s`, or its oldest request has waited `recall_gather_s`. A client that
  restores many files at once (Starfish restoring a folder, a restore job) fills one batch.
* Fewer mounts: when a cartridge is mounted, waiting requests whose object also has a copy on it
  move over to it, instead of mounting the cartridge with the other copy.
* Read-ahead: a GET of a tape-only object also queues the rest of its folder (with subfolders) that
  lies on the same cartridge (`recall_readahead`). Clients that ask for one file after another then
  find the next files in the disk cache. Read-ahead gives way as soon as a client waits for another
  cartridge and no drive is free.
* Tape order: a mounted cartridge is read like an elevator, in the order the files were written,
  requests a client is waiting for first.
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from typing import Dict, List, Optional, Set, Tuple

from .cache import Cache
from .catalog import Catalog
from .config import Config
from .library import Library, LibraryError

from . import logs

log = logging.getLogger("tapegw.recall")

COPY_BUF = 16 * 1024 * 1024


class RecallError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class Request:
    def __init__(self, obj: dict, speculative: bool = False):
        self.obj = obj
        self.event = threading.Event()
        self.error: Optional[RecallError] = None
        self.created = time.time()
        self.tried: Set[str] = set()
        self.barcode: Optional[str] = None
        self.path: Optional[str] = None
        self.seq = 0
        self.alts: Dict[str, Tuple[str, int]] = {}    # usable cartridges: barcode -> (path, seq)
        self.speculative = speculative                  # read-ahead: nobody is waiting for it (yet)
        self.was_readahead = speculative

    def done(self, error: Optional[RecallError] = None):
        self.error = error
        self.event.set()


class Recaller:
    def __init__(self, cfg: Config, catalog: Catalog, cache: Cache, library: Library):
        self.cfg, self.catalog, self.cache, self.library = cfg, catalog, cache, library
        self.cond = threading.Condition()
        self.pending: Dict[str, List[Request]] = {}      # barcode -> requests not yet picked up
        self.inflight: Dict[str, Request] = {}           # obj id -> request
        self.serving: Set[str] = set()                   # cartridges a worker is reading right now
        self.last_arrival = 0.0
        self._stop = False
        self.threads: List[threading.Thread] = []
        self.stats = {"batches": 0, "readahead_queued": 0, "readahead_used": 0, "moved": 0}

    def start(self):
        for i in range(max(1, len(self.library.drives))):
            t = threading.Thread(target=self._worker, name=f"recall-{i}", daemon=True)
            t.start()
            self.threads.append(t)

    def stop(self):
        with self.cond:
            self._stop = True
            self.cond.notify_all()

    def pending_count(self) -> int:
        with self.cond:
            return sum(1 for r in self.inflight.values() if not r.speculative)

    def readahead_count(self) -> int:
        with self.cond:
            return sum(1 for r in self.inflight.values() if r.speculative)

    # -- public ----------------------------------------------------------------------------------
    def request(self, obj: dict, readahead: bool = False) -> Request:
        """Queue a recall. readahead=True (a client GET): also queue the rest of the object's folder
        that lies on the same cartridge."""
        with self.cond:
            existing = self.inflight.get(obj["id"])
            if existing is not None:
                if existing.speculative:              # read-ahead got there first: now a client waits for it
                    existing.speculative = False
                    self.stats["readahead_used"] += 1
                return existing
            req = Request(obj)
            self.inflight[obj["id"]] = req
            self.last_arrival = time.time()
            self._enqueue(req)
            self.cond.notify_all()
        if readahead and self.cfg.recall_readahead and req.barcode and not req.event.is_set():
            try:
                self._readahead(req)
            except Exception:
                log.exception("read-ahead for %s/%s failed", obj.get("bucket"), obj.get("key"))
        return req

    def _readahead(self, req: Request):
        key = req.obj.get("key") or ""
        if "/" not in key:                            # no folder: nothing sensible to read ahead
            return
        prefix = key[:key.rfind("/") + 1]
        barcode = req.barcode
        budget = min(self.cfg.recall_readahead_max_bytes, self.cfg.cache_max_bytes // 4)
        rows = self.catalog.readahead_rows(req.obj["bucket"], prefix, barcode,
                                           self.cfg.recall_readahead_max_objects)
        added, nbytes = 0, 0
        with self.cond:
            for row in rows:
                if row["id"] in self.inflight:
                    continue
                if nbytes + row["size"] > budget:
                    break
                path, seq = row.pop("ra_path"), row.pop("ra_seq")
                r = Request(row, speculative=True)
                r.barcode, r.path, r.seq = barcode, path, seq
                r.alts = {barcode: (path, seq)}
                self.inflight[row["id"]] = r
                self.pending.setdefault(barcode, []).append(r)
                added += 1
                nbytes += row["size"]
            if added:
                self.stats["readahead_queued"] += added
                self.cond.notify_all()
        if added:
            log.info("read-ahead: %d more objects (%d bytes) under %s/%s from %s",
                     added, nbytes, req.obj["bucket"], prefix, barcode)

    def _enqueue(self, req: Request):
        """Pick the copy to read: prefer a tape that is already loaded, then the one with most
        waiting requests (it will be mounted anyway). Caller holds self.cond."""
        copies = [c for c in self.catalog.copies_of(req.obj["id"]) if c["barcode"] not in req.tried]
        if not copies:
            tried = ", ".join(sorted(req.tried)) or "none"
            self._finish(req, RecallError("InternalError", f"no readable tape copy (tried: {tried})"))
            return
        loaded = self.library.loaded_barcodes()
        states = {c["barcode"]: (self.catalog.get_tape(c["barcode"]) or {}) for c in copies}
        offsite = [c for c in copies if states[c["barcode"]].get("state") == "offsite"]
        copies = [c for c in copies if states[c["barcode"]].get("state") != "offsite"]
        online = [c for c in copies if self.library.is_present(c["barcode"])]
        if not online and copies:
            self.library.refresh_safe()
            online = [c for c in copies if self.library.is_present(c["barcode"])]
        if not online:
            where = [f"{c['barcode']} (not in the library)" for c in copies]
            where += [f"{c['barcode']} (offsite: {states[c['barcode']].get('location') or 'unknown'})" for c in offsite]
            self._finish(req, RecallError("ServiceUnavailable",
                                          f"no copy in the library: {', '.join(where)}; import a cartridge and retry"))
            return
        # loaded or currently read tapes first, then non-retired ones, then the tape with most waiting requests
        online.sort(key=lambda c: (c["barcode"] not in loaded and c["barcode"] not in self.serving,
                                   states[c["barcode"]].get("state") == "retired",
                                   -len(self.pending.get(c["barcode"], []))))
        req.alts = {c["barcode"]: (c["path"], c["seq"]) for c in online}
        c = online[0]
        req.barcode, req.path, req.seq = c["barcode"], c["path"], c["seq"]
        self.pending.setdefault(c["barcode"], []).append(req)

    def _finish(self, req: Request, error: Optional[RecallError] = None):
        if self.inflight.get(req.obj["id"]) is req:
            self.inflight.pop(req.obj["id"], None)
        if not req.speculative:                          # a client waits: one line in recall.log
            logs.recall(req.obj, req.barcode, error.code if error else "ok", time.time() - req.created,
                        readahead=req.was_readahead)
        elif error is None:
            logs.recall(req.obj, req.barcode, "readahead", time.time() - req.created)
        req.done(error)

    def _cancel(self, reqs: List[Request], why: str):
        """Drop read-ahead requests nobody waits for. Caller holds self.cond."""
        for r in reqs:
            self._finish(r, RecallError("Cancelled", why))

    # -- workers ------------------------------------------------------------------------------------
    def _consolidate(self, bc: str, loaded: Set[str]):
        """Move waiting requests that also have a copy on bc over to it: one mount instead of two.
        Caller holds self.cond."""
        moved = 0
        for other in list(self.pending):
            if other == bc or other in self.serving or other in loaded:
                continue
            stay = []
            for r in self.pending[other]:
                if not r.speculative and bc in r.alts and bc not in r.tried:
                    r.barcode, (r.path, r.seq) = bc, r.alts[bc]
                    self.pending.setdefault(bc, []).append(r)
                    moved += 1
                else:
                    stay.append(r)
            if not any(not r.speculative for r in stay):     # only read-ahead left: not worth a mount
                self._cancel(stay, "its client requests moved to another cartridge")
                stay = []
            if stay:
                self.pending[other] = stay
            else:
                del self.pending[other]
        if moved:
            self.stats["moved"] += moved
            log.info("recall: %d requests moved to %s (copy on a cartridge that is mounted anyway)", moved, bc)

    def _pick(self, now: float, loaded: Set[str]) -> Tuple[Optional[str], float]:
        """Choose the next cartridge to read, or None and how long to wait. Caller holds self.cond.

        A cartridge in a drive goes first. Otherwise wait for the gather window, then take the cartridge
        that can serve the most waiting client requests (first or second copy): one mount instead of two."""
        for bc in list(self.pending):
            if bc in self.serving:
                continue
            if not any(not r.speculative for r in self.pending[bc]):
                self._cancel(self.pending.pop(bc), "no client request left for this cartridge")
        waiting = [r for bc, rs in self.pending.items() if bc not in self.serving for r in rs if not r.speculative]
        if not waiting:
            return None, 5.0
        in_drive = [bc for bc in self.pending if bc not in self.serving and bc in loaded]
        if in_drive:
            return min(in_drive, key=lambda b: min(r.created for r in self.pending[b])), 0.0
        gather, quiet = self.cfg.recall_gather_s, min(self.cfg.recall_quiet_s, self.cfg.recall_gather_s)
        oldest = min(waiting, key=lambda r: r.created)
        if gather > 0 and now - oldest.created < gather and now - self.last_arrival < quiet:
            return None, max(0.05, min(oldest.created + gather, self.last_arrival + quiet) - now)
        score: Dict[str, int] = {}
        for r in waiting:
            for bc in set(r.alts) | {r.barcode}:
                if bc not in self.serving and bc not in r.tried:
                    score[bc] = score.get(bc, 0) + 1
        cands = list(score)
        if now - oldest.created > max(60.0, 4 * gather):         # never let one request starve
            cands = [bc for bc in cands if bc == oldest.barcode or bc in oldest.alts] or cands
        if not cands:
            return None, 1.0
        return max(cands, key=lambda b: (score[b], b in self.pending, b == oldest.barcode)), 0.0

    def _take_tape(self) -> Optional[tuple]:
        with self.cond:
            while not self._stop:
                timeout = 5.0
                if self.pending:
                    loaded = self.library.loaded_barcodes()
                    bc, timeout = self._pick(time.time(), loaded)
                    if bc is not None:
                        self._consolidate(bc, loaded)
                        reqs = self.pending.pop(bc, [])
                        if reqs:
                            self.serving.add(bc)
                            self.stats["batches"] += 1
                            return bc, reqs
                        timeout = 0.05
                self.cond.wait(timeout=timeout)
        return None

    def _worker(self):
        while True:
            taken = self._take_tape()
            if taken is None:
                return
            barcode, reqs = taken
            try:
                self._serve(barcode, reqs)
            except Exception:
                log.exception("recall worker crashed on %s", barcode)
                with self.cond:
                    for r in reqs + self.pending.pop(barcode, []):
                        if r.obj["id"] in self.inflight:
                            self._finish(r, RecallError("InternalError", "recall failed"))
            finally:
                with self.cond:
                    self.serving.discard(barcode)
                    self.cond.notify_all()

    def _client_waits_elsewhere(self) -> bool:
        """A client waits for a cartridge nobody reads and every recall worker is busy. Caller holds self.cond."""
        if len(self.serving) < len(self.threads):
            return False
        return any(bc not in self.serving and any(not r.speculative for r in rs) for bc, rs in self.pending.items())

    def _serve(self, barcode: str, reqs: List[Request]):
        try:
            lease = self.library.acquire(barcode, recall=True)
        except LibraryError as e:
            logs.tape(barcode, "cannot mount for recall: %s", e, level=logging.ERROR)
            with self.cond:
                reqs += self.pending.pop(barcode, [])
                self._cancel([r for r in reqs if r.speculative], "cartridge could not be mounted")
                self.serving.discard(barcode)
            self._retry_elsewhere(barcode, [r for r in reqs if not r.speculative], str(e))
            return
        t0 = time.time()
        served = ahead = 0
        pos = -1
        try:
            while True:
                with self.cond:
                    reqs += self.pending.pop(barcode, [])
                    reqs = [r for r in reqs if not r.event.is_set()]
                    if not reqs:
                        self.serving.discard(barcode)      # new requests now go to a fresh batch
                        break
                    waiting = [r for r in reqs if not r.speculative]
                    if not waiting and self._client_waits_elsewhere():
                        log.info("read-ahead on %s stops: a client waits for another cartridge", barcode)
                        self._cancel(reqs, "read-ahead gave way to a client request")
                        self.serving.discard(barcode)
                        break
                    pool = waiting or reqs
                    fwd = [r for r in pool if r.seq >= pos]
                    r = min(fwd or pool, key=lambda x: x.seq)   # elevator: onwards in tape order, then wrap
                    reqs.remove(r)
                try:
                    self._copy_one(lease, r)
                    pos = r.seq
                    served += 1
                    ahead += r.speculative
                except (RecallError, OSError) as e:
                    msg = e.message if isinstance(e, RecallError) else str(e)
                    log.error("recall of %s from %s failed: %s", r.obj["id"], barcode, msg)
                    if r.speculative:
                        with self.cond:
                            self._cancel([r], "read error")
                    else:
                        self._retry_elsewhere(barcode, [r], "read error")
        finally:
            lease.release()
        logs.tape(barcode, "read %d objects (%d of them read ahead) in %.1fs", served, ahead, time.time() - t0,
                  drive=lease.drive.cfg.index if getattr(lease, "drive", None) else None)

    def _retry_elsewhere(self, barcode: str, reqs: List[Request], why: str):
        with self.cond:
            for r in reqs:
                r.tried.add(barcode)
                self._enqueue(r)
            self.cond.notify_all()

    def _copy_one(self, lease, r: Request):
        obj = r.obj
        if self.catalog.get_object_by_id(obj["id"]) is None:     # deleted meanwhile
            with self.cond:
                self._finish(r, RecallError("NoSuchKey", "object deleted"))
            return
        if os.path.exists(self.cache.path(obj["id"])):            # raced with another recall
            self.catalog.set_cached(obj["id"], True)
            with self.cond:
                self._finish(r)
            return
        if not self.cache.make_room(obj["size"]):
            with self.cond:
                self._finish(r, RecallError("SlowDown", "disk cache is full of data not yet on tape"))
            return
        src = os.path.join(lease.path, r.path)
        tmp = self.cache.tmpfile()
        md5 = hashlib.md5()
        n = 0
        try:
            with open(src, "rb") as fin, open(tmp, "wb") as fout:
                while True:
                    buf = fin.read(COPY_BUF)
                    if not buf:
                        break
                    fout.write(buf)
                    md5.update(buf)
                    n += len(buf)
            if n != obj["size"]:
                raise RecallError("InternalError", f"size mismatch on tape ({n} != {obj['size']})")
            etag = obj["etag"].strip('"')
            if "-" not in etag and md5.hexdigest() != etag:
                raise RecallError("InternalError", "checksum mismatch on tape copy")
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self.cache.install(tmp, obj["id"])
        if not self.catalog.set_cached(obj["id"], True):         # row vanished: drop the orphan
            self.cache.remove(obj["id"])
        with self.cond:
            self._finish(r)
