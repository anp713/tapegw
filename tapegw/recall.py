"""Recall scheduler.

A GET for an object that is only on tape registers a recall request. Requests are grouped
per cartridge: one mount serves every waiting request for that tape, read in the order the
files were written (tape position), which avoids shuttling back and forth on the tape.
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from typing import Dict, List, Optional, Set

from .cache import Cache
from .catalog import Catalog
from .config import Config
from .library import Library, LibraryError

log = logging.getLogger("tapegw.recall")

COPY_BUF = 16 * 1024 * 1024


class RecallError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class Request:
    def __init__(self, obj: dict):
        self.obj = obj
        self.event = threading.Event()
        self.error: Optional[RecallError] = None
        self.created = time.time()
        self.tried: Set[str] = set()
        self.barcode: Optional[str] = None
        self.path: Optional[str] = None
        self.seq = 0

    def done(self, error: Optional[RecallError] = None):
        self.error = error
        self.event.set()


class Recaller:
    def __init__(self, cfg: Config, catalog: Catalog, cache: Cache, library: Library):
        self.cfg, self.catalog, self.cache, self.library = cfg, catalog, cache, library
        self.cond = threading.Condition()
        self.pending: Dict[str, List[Request]] = {}      # barcode -> requests not yet picked up
        self.inflight: Dict[str, Request] = {}           # obj id -> request
        self._stop = False
        self.threads: List[threading.Thread] = []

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
            return len(self.inflight)

    # -- public ----------------------------------------------------------------------------------
    def request(self, obj: dict) -> Request:
        with self.cond:
            existing = self.inflight.get(obj["id"])
            if existing is not None:
                return existing
            req = Request(obj)
            self.inflight[obj["id"]] = req
            self._enqueue(req)
            self.cond.notify_all()
            return req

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
        # loaded tapes first, then non-retired ones, then the tape with most waiting requests
        online.sort(key=lambda c: (c["barcode"] not in loaded, states[c["barcode"]].get("state") == "retired",
                                   -len(self.pending.get(c["barcode"], []))))
        c = online[0]
        req.barcode, req.path, req.seq = c["barcode"], c["path"], c["seq"]
        self.pending.setdefault(c["barcode"], []).append(req)

    def _finish(self, req: Request, error: Optional[RecallError] = None):
        self.inflight.pop(req.obj["id"], None)
        req.done(error)

    # -- workers ------------------------------------------------------------------------------------
    def _take_tape(self) -> Optional[tuple]:
        with self.cond:
            while not self._stop:
                if self.pending:
                    loaded = self.library.loaded_barcodes()
                    # mounted tapes first, then the tape whose oldest request has waited longest
                    bc = min(self.pending, key=lambda b: (b not in loaded, min(r.created for r in self.pending[b])))
                    return bc, self.pending.pop(bc)
                self.cond.wait(timeout=5)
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
                    for r in reqs:
                        if r.obj["id"] in self.inflight:
                            self._finish(r, RecallError("InternalError", "recall failed"))

    def _serve(self, barcode: str, reqs: List[Request]):
        try:
            lease = self.library.acquire(barcode, recall=True)
        except LibraryError as e:
            log.error("recall: cannot mount %s: %s", barcode, e)
            self._retry_elsewhere(barcode, reqs, str(e))
            return
        t0 = time.time()
        served = 0
        try:
            while reqs:
                reqs.sort(key=lambda r: r.seq)           # tape order
                failed: List[Request] = []
                for r in reqs:
                    try:
                        self._copy_one(lease, r)
                        served += 1
                    except RecallError as e:
                        log.error("recall of %s from %s failed: %s", r.obj["id"], barcode, e.message)
                        failed.append(r)
                    except OSError as e:
                        log.error("recall of %s from %s failed: %s", r.obj["id"], barcode, e)
                        failed.append(r)
                if failed:
                    self._retry_elsewhere(barcode, failed, "read error")
                with self.cond:                           # more requests for this tape arrived meanwhile?
                    reqs = self.pending.pop(barcode, [])
        finally:
            lease.release()
        log.info("recalled %d objects from %s in %.1fs", served, barcode, time.time() - t0)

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
