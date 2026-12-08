"""Folder restores: stage every tape-only object under bucket/prefix back into the disk cache.

A restore job queues one recall request per object. The recall scheduler groups them per tape and
reads each tape once, in tape order. Afterwards the objects are served from disk at full speed
(S3 GET, the file browser, an rclone/Samba view) until normal cache eviction ages them out.
"""
from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from typing import Dict, List, Optional

log = logging.getLogger("tapegw.restore")

MAX_JOBS = 50            # finished jobs kept for display
ERR_SAMPLE = 20


class RestoreJob:
    def __init__(self, bucket: str, prefix: str):
        self.id = uuid.uuid4().hex[:12]
        self.bucket, self.prefix = bucket, prefix
        self.created = time.time()
        self.finished: Optional[float] = None
        self.state = "scanning"                 # scanning | running | done | failed
        self.total = 0                          # objects under the prefix
        self.total_bytes = 0
        self.cached = 0                         # already on disk when the job started
        self.queued: List = []                  # recall requests
        self.queued_bytes = 0
        self.missing = 0                        # neither on disk nor on any tape
        self.message = ""
        self.exact = False

    def progress(self) -> dict:
        done = ok = 0
        done_bytes = 0
        errors: List[str] = []
        for r in self.queued:
            if r.event.is_set():
                done += 1
                if r.error is None:
                    ok += 1
                    done_bytes += r.obj["size"]
                elif len(errors) < ERR_SAMPLE:
                    errors.append(f"{r.obj['key']}: {r.error.code} {r.error.message}")
        failed = done - ok
        if self.state == "running" and done == len(self.queued):
            self.state = "done" if failed == 0 else "failed"
            self.finished = time.time()
            log.info("restore %s %s/%s finished: %d restored, %d failed", self.id, self.bucket, self.prefix,
                     ok, failed)
        return {
            "id": self.id, "bucket": self.bucket, "prefix": self.prefix, "state": self.state,
            "created": self.created, "finished": self.finished, "message": self.message,
            "objects": self.total, "bytes": self.total_bytes,
            "already_cached": self.cached, "missing": self.missing,
            "to_restore": len(self.queued), "to_restore_bytes": self.queued_bytes,
            "restored": ok, "restored_bytes": done_bytes, "failed": failed, "errors": errors,
            "tapes": sorted({r.barcode for r in self.queued if r.barcode}),
        }


class RestoreManager:
    def __init__(self, cfg, catalog, cache, recaller):
        self.cfg, self.catalog, self.cache, self.recaller = cfg, catalog, cache, recaller
        self.lock = threading.Lock()
        self.jobs: Dict[str, RestoreJob] = {}

    def _objects(self, bucket: str, prefix: str, exact: bool = False):
        if exact:
            yield from (r for r in self.catalog.restore_rows(bucket, prefix, "", 2) if r["key"] == prefix)
            return
        after = ""
        while True:
            rows = self.catalog.restore_rows(bucket, prefix, after, 5000)
            if not rows:
                return
            yield from rows
            after = rows[-1]["key"]

    def plan(self, bucket: str, prefix: str, exact: bool = False) -> dict:
        """Count what a restore would do, without doing it."""
        n = nb = cached = need = need_b = missing = 0
        for o in self._objects(bucket, prefix, exact):
            n += 1
            nb += o["size"]
            if o["in_cache"]:
                cached += 1
            elif o["ncopies"] > 0:
                need += 1
                need_b += o["size"]
            else:
                missing += 1
        return {"objects": n, "bytes": nb, "already_cached": cached, "to_restore": need,
                "to_restore_bytes": need_b, "missing": missing, "limit_bytes": self.limit_bytes()}

    def limit_bytes(self) -> int:
        """How much a restore may stage without pushing its own first files out again:
        the cache's low-water mark minus data that is not yet on tape (which cannot be evicted)."""
        low = self.cfg.cache_max_bytes * self.cfg.cache_low_pct // 100
        _, staged, _ = self.catalog.staged_summary(self.cfg.copies, include_claimed=True)
        return max(0, low - staged)

    def start(self, bucket: str, prefix: str, force: bool = False, exact: bool = False) -> dict:
        if not self.catalog.bucket_exists(bucket):
            return {"error": f"no such bucket: {bucket}", "status": 404}
        p = self.plan(bucket, prefix, exact)
        if p["objects"] == 0:
            return {"error": f"nothing under {bucket}/{prefix}", "status": 404}
        if p["to_restore_bytes"] > p["limit_bytes"] and not force:
            return {"error": (f"restore needs {p['to_restore_bytes']:,} bytes of disk cache but only about "
                              f"{p['limit_bytes']:,} can be used without evicting files of this same restore. "
                              f"Restore a smaller folder, or raise cache_max_bytes."), "status": 409, "plan": p}
        job = RestoreJob(bucket, prefix)
        job.exact = exact
        with self.lock:
            self.jobs[job.id] = job
            self._trim()
        threading.Thread(target=self._queue, args=(job,), name=f"restore-{job.id}", daemon=True).start()
        log.info("restore %s started: %s/%s, %d objects (%d bytes) to read from tape", job.id, bucket, prefix,
                 p["to_restore"], p["to_restore_bytes"])
        return {"job": job.id, "plan": p, "status": 202}

    def _queue(self, job: RestoreJob):
        try:
            for o in self._objects(job.bucket, job.prefix, job.exact):
                job.total += 1
                job.total_bytes += o["size"]
                if o["in_cache"] and os.path.exists(self.cache.path(o["id"])):
                    job.cached += 1
                elif o["ncopies"] > 0:
                    job.queued.append(self.recaller.request(self.catalog.get_object_by_id(o["id"])))
                    job.queued_bytes += o["size"]
                else:
                    job.missing += 1
            job.state = "running"
            if not job.queued:
                job.state, job.finished = "done", time.time()
        except Exception as e:
            log.exception("restore %s failed while queueing", job.id)
            job.state, job.message, job.finished = "failed", str(e), time.time()

    def _trim(self):
        if len(self.jobs) <= MAX_JOBS:
            return
        old = sorted((j for j in self.jobs.values() if j.state in ("done", "failed")), key=lambda j: j.created)
        for j in old[: len(self.jobs) - MAX_JOBS]:
            del self.jobs[j.id]

    def get(self, job_id: str) -> Optional[dict]:
        j = self.jobs.get(job_id)
        return j.progress() if j else None

    def list(self) -> List[dict]:
        with self.lock:
            jobs = sorted(self.jobs.values(), key=lambda j: j.created, reverse=True)
        return [j.progress() for j in jobs]
