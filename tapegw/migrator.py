"""Batching tape writer.

Objects land on the disk cache first. When enough bytes are staged (or the oldest staged
object is old enough, or an operator asks for a flush) the migrator picks a tape, mounts it
through LTFS and appends the whole batch in one pass, so each cartridge mount does a lot of
streaming work. A JSON manifest is written to the tape too, so a tape can be read back
without the catalog (objects/<xx>/<id> + manifests/*.json).
"""
from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import threading
import time
import queue
import uuid
from typing import Dict, List, Optional, Set, Tuple

from .cache import Cache
from .catalog import Catalog
from .config import Config
from .library import Library, LibraryError

from . import logs

log = logging.getLogger("tapegw.migrator")

COPY_BUF = 16 * 1024 * 1024   # big writes keep LTO streaming


def logs_size(n: int) -> str:
    for unit, f in (("TB", 1e12), ("GB", 1e9), ("MB", 1e6)):
        if n >= f:
            return f"{n / f:.1f} {unit}"
    return f"{n} bytes"


class Migrator(threading.Thread):
    """Plans batches and runs up to `max_writers` of them in parallel (one drive each).
    Objects and tapes are claimed under a lock, so two writers never take the same object or tape."""

    def __init__(self, cfg: Config, catalog: Catalog, cache: Cache, library: Library):
        super().__init__(name="migrator", daemon=True)
        self.cfg, self.catalog, self.cache, self.library = cfg, catalog, cache, library
        self.kick = threading.Event()
        self.flush_requested = False
        self.reason_for: Dict[str, str] = {}      # barcode -> why its current write batch started
        self._halt = threading.Event()
        self.lock = threading.Lock()
        self.busy_tapes: Set[str] = set()
        self.held: Set[str] = set()           # tapes a maintenance job is working on: never write to them
        self.bad_until: Dict[str, float] = {}     # tapes that just failed: leave them alone for a while
        self.writers = 0
        self.want_set: Dict[str, Optional[int]] = {}   # barcode -> copy set the running job writes there
        # keep one drive free for recalls unless there is only one drive
        self.max_writers = cfg.max_writers or max(1, len(library.drives) - 1)
        self._last_warn = 0.0

    @property
    def active_barcodes(self) -> List[str]:
        with self.lock:
            return sorted(self.busy_tapes)

    def flush(self):
        self.flush_requested = True
        self.kick.set()

    def stop(self):
        self._halt.set()
        self.kick.set()

    def _cooldown(self, barcode: str, seconds: float = 60.0):
        with self.lock:
            self.bad_until[barcode] = time.time() + seconds

    def run(self):
        while not self._halt.is_set():
            self.kick.wait(self.cfg.poll_interval_s)
            self.kick.clear()
            try:
                self._dispatch()
            except Exception:
                log.exception("migration planning failed")
                self._halt.wait(5)

    # -- planning -----------------------------------------------------------------------------------
    def _dispatch(self):
        while not self._halt.is_set():
            job = self._plan()
            if job is None:
                return
            name = "writer-" + ("+".join(b for b, _ in job[1]) if job[0] == "parallel" else job[0])
            threading.Thread(target=self._run_job, args=job, name=name, daemon=True).start()

    def _plan(self) -> Optional[Tuple[str, bool, List[dict]]]:
        with self.lock:
            free_writers = self.max_writers - self.writers
            if free_writers <= 0:
                return None
            # one covering-index aggregate: cost depends on the staged backlog, never on catalog size
            count, total, oldest = self.catalog.staged_summary(self.cfg.copies)
            if count == 0:
                if self.writers == 0:
                    self.flush_requested = False
                return None
            age = time.time() - oldest
            if self.flush_requested:
                reason = f"flush requested, {logs_size(total)} waiting"
            elif total >= self.cfg.batch_min_bytes:
                reason = f"{logs_size(total)} waiting for tape (batch_min_bytes {logs_size(self.cfg.batch_min_bytes)})"
            elif age >= self.cfg.batch_max_age_s:
                reason = (f"oldest object waited {age / 3600:.1f} h (batch_max_age_s {self.cfg.batch_max_age_s / 3600:g} h), "
                          f"{logs_size(total)} waiting")
            else:
                return None
            # parallel copies: one job drives `copies` tapes at once (needs that many free writers)
            k = self.cfg.copies if (self.cfg.copy_mode == "parallel" and self.cfg.copies > 1
                                    and free_writers >= self.cfg.copies) else 1
            jobs = max(1, free_writers // k)
            # split a big backlog across the possible jobs, but never below batch_min_bytes per batch
            target = min(self.cfg.batch_max_bytes, max(self.cfg.batch_min_bytes, -(-total // jobs)))
            pending = self.catalog.needing_copies(self.cfg.copies, limit=self.cfg.batch_max_objects)
            batch, nbytes = [], 0
            for o in pending:
                if batch and nbytes + o["size"] > target:
                    break
                batch.append(o)
                nbytes += o["size"]
            excluded = self.catalog.barcodes_holding([o["id"] for o in batch])
            sets_on = self.catalog.held_sets([o["id"] for o in batch]) if self.cfg.copies > 1 else {}
            if k > 1:
                missing = sorted({c for o in batch for c in range(1, self.cfg.copies + 1)
                                  if c not in sets_on.get(o["id"], set())})
                picks, pick_sets = [], []
                for c in missing[:k]:
                    pk = self._choose_tape(batch, excluded | {b for b, _ in picks}, want_set=c)
                    if pk is None:
                        continue
                    picks.append(pk)
                    pick_sets.append(c)
                if len(picks) >= 2:
                    self.catalog.claim(o["id"] for o in batch)
                    for (b, _), c in zip(picks, pick_sets):
                        self.busy_tapes.add(b)
                        self.want_set[b] = c
                        self.reason_for[b] = reason
                        logs.tape(b, "write started: %d objects (%s) as copy %s; reason: %s",
                                  len(batch), logs_size(nbytes), c, reason)
                    self.writers += len(picks)
                    return ("parallel", picks, batch)
                # fewer than two usable tapes: fall through to a single-tape job
            want = None
            if self.cfg.copies > 1:
                # one copy set per single-tape job: the lowest set some object still lacks
                want = min((c for o in batch for c in range(1, self.cfg.copies + 1)
                            if c not in sets_on.get(o["id"], set())), default=None)
                if want is not None:
                    batch = [o for o in batch if want not in sets_on.get(o["id"], set())]
            pick = self._choose_tape(batch, excluded, want_set=want)
            if pick is None:
                if time.time() - self._last_warn > 60:
                    self._last_warn = time.time()
                    log.warning("batch of %d objects (%d bytes) is due but no usable tape is available%s",
                                len(batch), nbytes,
                                f" for copy {want} (needs a cartridge of copy set {want} or a blank one)"
                                if want else "")
                return None
            barcode, is_new = pick
            self.catalog.claim(o["id"] for o in batch)       # persisted: staged queries skip claimed rows
            self.busy_tapes.add(barcode)
            self.want_set[barcode] = want
            self.reason_for[barcode] = reason
            logs.tape(barcode, "write started: %d objects (%s)%s; reason: %s", len(batch),
                      logs_size(sum(o["size"] for o in batch)), f" as copy {want}" if want else "", reason)
            self.writers += 1
            return barcode, is_new, batch

    def _run_job(self, barcode, is_new, batch: List[dict]):
        if barcode == "parallel":
            picks = is_new
            tapes = [b for b, _ in picks]
            try:
                self._write_parallel(picks, batch)
            except Exception:
                log.exception("parallel writer for %s crashed", ",".join(tapes))
                for b in tapes:
                    self._cooldown(b)
        else:
            tapes = [barcode]
            try:
                self._write_batch(barcode, is_new, batch)
            except Exception:
                log.exception("writer for %s crashed", barcode)
                self._cooldown(barcode)
        try:
            self.catalog.unclaim(o["id"] for o in batch)
        except Exception:
            log.exception("could not release claims")
        with self.lock:
            for b in tapes:
                self.busy_tapes.discard(b)
                self.want_set.pop(b, None)
                self.reason_for.pop(b, None)
            self.writers -= len(tapes)
        self.kick.set()

    def _choose_tape(self, batch: List[dict], excluded: Set[str],
                     want_set: Optional[int] = None) -> Optional[Tuple[str, bool]]:
        """want_set: the copy set to write. Only cartridges of that set, or not yet assigned ones, qualify,
        so copy 1 and copy 2 of the data always end up on separate groups of cartridges."""
        need = min(o["size"] for o in batch) + self.cfg.tape_reserve_bytes
        loaded = self.library.loaded_barcodes()
        now = time.time()
        cands = []
        for t in self.catalog.list_tapes(with_counts=False):
            bc = t["barcode"]
            if (bc in excluded or bc in self.busy_tapes or bc in self.held or self.bad_until.get(bc, 0) > now
                    or not self.library.is_present(bc)):
                continue
            if want_set is not None and t.get("copy_set") not in (None, want_set):
                continue
            est_free = self.cfg.tape_capacity_bytes - t["written_bytes"]
            if est_free < need:
                continue
            unassigned = t.get("copy_set") is None
            if t["state"] == "active":
                # prefer a tape of the right set already in a drive, then the fullest one (fill tapes completely)
                cands.append((0, unassigned, bc not in loaded, -t["written_bytes"], bc, False))
            elif t["state"] == "new" and self.cfg.auto_format:
                cands.append((1, True, True, 0, bc, True))
        if not cands:
            return None
        cands.sort()
        c = cands[0]
        return c[4], c[5]

    def _write_batch(self, barcode: str, is_new: bool, batch: List[dict]) -> int:
        tape = self.catalog.get_tape(barcode)
        seq = tape["next_seq"]
        results, manifest = [], []
        written = 0
        full = False
        t0 = time.time()
        try:
            lease = self.library.acquire(barcode, writable=True, format_new=is_new)
        except LibraryError as e:
            logs.tape(barcode, "cannot use for writing: %s", e, level=logging.ERROR)
            self._cooldown(barcode)
            return 0
        try:
            root = lease.path
            if lease.readonly():
                log.warning("tape %s mounted read-only (near full: LTFS reserves space for the index); "
                            "marking it full", barcode)
                full = True
            else:
                os.makedirs(os.path.join(root, "objects"), exist_ok=True)
                os.makedirs(os.path.join(root, "manifests"), exist_ok=True)
                free = lease.free_bytes()
                for o in batch:
                    if results and self.library.waiting_recalls > 0:
                        log.info("yielding drive to a waiting recall after %d objects", len(results))
                        break
                    if o["size"] + self.cfg.tape_reserve_bytes > free:
                        if not results:
                            full = True
                        continue
                    src = self.cache.path(o["id"])
                    rel = f"objects/{o['id'][:2]}/{o['id']}"
                    dst = os.path.join(root, rel)
                    try:
                        with open(src, "rb") as fin:
                            os.makedirs(os.path.dirname(dst), exist_ok=True)
                            with open(dst, "wb") as fout:
                                shutil.copyfileobj(fin, fout, COPY_BUF)
                    except FileNotFoundError:
                        continue                      # deleted or overwritten while queued
                    except OSError as e:
                        if e.errno in (errno.ENOSPC, errno.EROFS, errno.EDQUOT):
                            log.warning("tape %s is full or went read-only (%s)", barcode, e.strerror)
                            try:
                                os.unlink(dst)
                            except OSError:
                                pass
                            full = True
                            break
                        raise
                    results.append((o["id"], barcode, rel, seq, o["size"]))
                    manifest.append({"id": o["id"], "bucket": o["bucket"], "key": o["key"], "size": o["size"],
                                     "etag": o["etag"], "mtime": o["mtime"], "headers": o["headers"],
                                     "meta": o["meta"], "path": rel, "seq": seq})
                    seq += 1
                    written += o["size"]
                    free -= o["size"]
                if results:
                    name = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:8] + ".json"
                    with open(os.path.join(root, "manifests", name), "w") as f:
                        json.dump({"tape": barcode, "written": time.time(), "copy_set": self.want_set.get(barcode),
                                   "objects": manifest}, f)
            lease.commit()                        # unmount: LTFS index hits the tape here
        except Exception:
            log.exception("batch write to %s failed; nothing recorded", barcode)
            lease.release()
            self._cooldown(barcode)
            return 0
        lease.release()

        if results:
            with self.lock:
                ws = self.want_set.get(barcode)
            if ws is not None:                       # record the set before the copies become visible
                self.catalog.set_copy_set(barcode, ws)
            n = self.catalog.add_copies(results)
            self.catalog.tape_wrote(barcode, written, seq)
            if tape["state"] == "new":
                self.catalog.promote_new_tape(barcode)
                logs.tape(barcode, "state new -> active (first write)")
            logs.tape(barcode, "wrote %d objects (%s) in %.1fs (%.0f MB/s), copy set %s; started because %s", n,
                      logs_size(written), time.time() - t0, written / max(time.time() - t0, 1e-6) / 1e6,
                      ws if ws is not None else "-", self.reason_for.get(barcode, "?"))
        if full or (results and free < self.cfg.tape_reserve_bytes + self.cfg.tape_full_threshold_bytes):
            if self.catalog.mark_tape_full(barcode):
                logs.tape(barcode, "state -> full (free space below the reserve)")
        self.cache.kick.set()                     # newly safe objects may now be evictable
        return len(results) or (1 if full else 0)   # marking a tape full is progress: pick another

    # -- parallel copies ---------------------------------------------------------------------------
    def _write_parallel(self, picks: List[Tuple[str, bool]], batch: List[dict]) -> int:
        """Write one batch to several tapes at the same time. Each object is read from the cache once
        and streamed to every tape that still needs it; each tape has its own writer thread, so a slow
        drive does not stop the others (bounded queues keep memory use small). A tape that cannot be
        mounted, fills up or fails drops out; the objects it missed stay staged and are picked up later."""
        t0 = time.time()
        sinks: List[_TapeSink] = []
        # mount all tapes at once: robot moves and LTFS mounts take minutes
        results: Dict[str, object] = {}

        def acquire(bc, is_new):
            try:
                results[bc] = self.library.acquire(bc, writable=True, format_new=is_new)
            except Exception as e:
                results[bc] = e
        ths = [threading.Thread(target=acquire, args=p, name=f"mount-{p[0]}") for p in picks]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        for bc, is_new in picks:
            r = results[bc]
            if isinstance(r, Exception):
                log.error("cannot use tape %s: %s", bc, r)
                self._cooldown(bc)
                continue
            tape = self.catalog.get_tape(bc)
            sink = _TapeSink(bc, r, tape, self.cfg)
            with self.lock:
                sink.copy_set = self.want_set.get(bc)
            if r.readonly():
                log.warning("tape %s mounted read-only (near full); marking it full", bc)
                sink.full = True
            else:
                os.makedirs(os.path.join(r.path, "objects"), exist_ok=True)
                os.makedirs(os.path.join(r.path, "manifests"), exist_ok=True)
                sink.free = r.free_bytes()
            sinks.append(sink)
        if not sinks:
            return 0
        holding = {}                                   # obj id -> barcodes already holding it
        for o in batch:
            holding[o["id"]] = set()
        for o in batch:
            if o["ncopies"]:
                holding[o["id"]] = {c["barcode"] for c in self.catalog.copies_of(o["id"])}
        sets_on = self.catalog.held_sets([o["id"] for o in batch if o["ncopies"]])
        for sk in sinks:
            sk.start()
        log.info("parallel write of %d objects to %s", len(batch), ", ".join(sk.barcode for sk in sinks))
        try:
            for o in batch:
                if any(sk.done_count for sk in sinks) and self.library.waiting_recalls > 0:
                    log.info("yielding drives to a waiting recall")
                    break
                need = self.cfg.copies - o["ncopies"]
                targets = []
                for sk in sinks:
                    if len(targets) >= need:
                        break
                    if sk.usable() and sk.barcode not in holding[o["id"]] \
                            and (sk.copy_set is None or sk.copy_set not in sets_on.get(o["id"], set())) \
                            and o["size"] + self.cfg.tape_reserve_bytes <= sk.planned_free:
                        targets.append(sk)
                if not targets:
                    continue
                try:
                    f = open(self.cache.path(o["id"]), "rb")
                except FileNotFoundError:
                    continue                            # deleted or overwritten while queued
                rel = f"objects/{o['id'][:2]}/{o['id']}"
                with f:
                    for sk in targets:
                        sk.put(("open", o, rel))
                        sk.planned_free -= o["size"]
                    ok = True
                    while True:
                        try:
                            chunk = f.read(COPY_BUF)
                        except OSError as e:
                            log.error("cache read of %s failed: %s", o["id"], e)
                            ok = False
                            break
                        if not chunk:
                            break
                        for sk in targets:
                            sk.put(("data", chunk))
                    for sk in targets:
                        sk.put(("close" if ok else "abort",))
        finally:
            for sk in sinks:
                sk.put(("end",))
            for sk in sinks:
                sk.join()
        # per tape: manifest, unmount (index), bookkeeping
        total = 0
        for sk in sinks:
            total += self._finish_sink(sk)
        el = max(time.time() - t0, 1e-6)
        log.info("parallel batch done: %s in %.1fs", ", ".join(f"{sk.barcode}={len(sk.results)}" for sk in sinks), el)
        self.cache.kick.set()
        return total

    def _finish_sink(self, sk: "_TapeSink") -> int:
        lease = sk.lease
        try:
            if sk.results and sk.error is None:
                name = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:8] + ".json"
                with open(os.path.join(lease.path, "manifests", name), "w") as f:
                    json.dump({"tape": sk.barcode, "written": time.time(), "copy_set": sk.copy_set,
                               "objects": sk.manifest}, f)
            lease.commit()                              # unmount: LTFS index hits the tape here
        except Exception:
            log.exception("finishing tape %s failed; nothing recorded for it", sk.barcode)
            lease.release()
            self._cooldown(sk.barcode)
            return 0
        lease.release()
        if sk.error is not None:
            logs.tape(sk.barcode, "failed during the batch (%s); nothing recorded for it", sk.error, level=logging.ERROR)
            self._cooldown(sk.barcode)
            return 0
        if sk.results:
            if sk.copy_set is not None:              # record the set before the copies become visible
                self.catalog.set_copy_set(sk.barcode, sk.copy_set)
            n = self.catalog.add_copies(sk.results)
            self.catalog.tape_wrote(sk.barcode, sk.written, sk.seq)
            if sk.tape["state"] == "new":
                self.catalog.promote_new_tape(sk.barcode)
                logs.tape(sk.barcode, "state new -> active (first write)")
            el = max(time.time() - sk.t0, 1e-6)
            logs.tape(sk.barcode, "wrote %d objects (%s) in %.1fs (%.0f MB/s), copy set %s; started because %s", n,
                      logs_size(sk.written), el, sk.written / el / 1e6,
                      sk.copy_set if sk.copy_set is not None else "-", self.reason_for.get(sk.barcode, "?"))
        if sk.full or (sk.results and sk.free < self.cfg.tape_reserve_bytes + self.cfg.tape_full_threshold_bytes):
            if self.catalog.mark_tape_full(sk.barcode):
                logs.tape(sk.barcode, "state -> full (free space below the reserve)")
        return len(sk.results)


class _TapeSink(threading.Thread):
    """Writer thread for one tape in a parallel batch. Fed through a bounded queue."""

    QUEUE = 4                                       # x COPY_BUF = 64 MiB buffered per tape

    def __init__(self, barcode: str, lease, tape: dict, cfg: Config):
        super().__init__(name=f"sink-{barcode}", daemon=True)
        self.barcode, self.lease, self.tape, self.cfg = barcode, lease, tape, cfg
        self.q: "queue.Queue" = queue.Queue(maxsize=self.QUEUE)
        self.free = 0                               # what LTFS reports, updated as we write
        self.planned_free = 0
        self.full = False
        self.error: Optional[str] = None
        self.results: List[tuple] = []
        self.manifest: List[dict] = []
        self.seq = tape["next_seq"]
        self.copy_set: Optional[int] = None         # which copy this tape holds (set by the planner)
        self.written = 0
        self.done_count = 0
        self.t0 = time.time()

    def start(self):
        self.planned_free = self.free
        super().start()

    def usable(self) -> bool:
        return not self.full and self.error is None

    def put(self, item):
        if item[0] in ("data",) and not self.usable():
            return                                  # drop data for a tape that already gave up
        self.q.put(item)

    def run(self):
        cur = None                                  # (obj, rel, dst, file)
        while True:
            item = self.q.get()
            kind = item[0]
            if kind == "end":
                if cur:
                    self._discard(cur)
                return
            if not self.usable():
                if cur:
                    self._discard(cur)
                    cur = None
                continue
            try:
                if kind == "open":
                    o, rel = item[1], item[2]
                    dst = os.path.join(self.lease.path, rel)
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    cur = (o, rel, dst, open(dst, "wb"))
                elif kind == "data" and cur:
                    cur[3].write(item[1])
                elif kind == "close" and cur:
                    o, rel, dst, fh = cur
                    fh.close()
                    cur = None
                    self.results.append((o["id"], self.barcode, rel, self.seq, o["size"]))
                    self.manifest.append({"id": o["id"], "bucket": o["bucket"], "key": o["key"], "size": o["size"],
                                          "etag": o["etag"], "mtime": o["mtime"], "headers": o["headers"],
                                          "meta": o["meta"], "path": rel, "seq": self.seq})
                    self.seq += 1
                    self.written += o["size"]
                    self.free -= o["size"]
                    self.done_count += 1
                elif kind == "abort" and cur:
                    self._discard(cur)
                    cur = None
            except OSError as e:
                if cur:
                    self._discard(cur)
                    cur = None
                if e.errno in (errno.ENOSPC, errno.EROFS, errno.EDQUOT):
                    log.warning("tape %s is full or went read-only (%s)", self.barcode, e.strerror)
                    self.full = True
                else:
                    logs.tape(self.barcode, "write failed: %s", e, level=logging.ERROR)
                    self.error = str(e)
            except Exception as e:                  # never die: the feeder would block on a full queue
                if cur:
                    self._discard(cur)
                    cur = None
                log.exception("writer thread for %s failed", self.barcode)
                self.error = repr(e)

    @staticmethod
    def _discard(cur):
        try:
            cur[3].close()
        except OSError:
            pass
        try:
            os.unlink(cur[2])
        except OSError:
            pass
