"""Disk cache: holds every object until it has the configured number of tape copies,
then keeps it as long as there is room (LRU eviction)."""
from __future__ import annotations

import logging
import os
import shutil
import threading
import uuid

from .catalog import Catalog
from .config import Config

log = logging.getLogger("tapegw.cache")


class Cache:
    def __init__(self, cfg: Config, catalog: Catalog):
        self.cfg, self.catalog = cfg, catalog
        self.objects = os.path.join(cfg.cache_dir, "objects")
        self.tmp = os.path.join(cfg.cache_dir, "tmp")
        self.mp = os.path.join(cfg.cache_dir, "multipart")
        for d in (self.objects, self.tmp, self.mp):
            os.makedirs(d, exist_ok=True)
        self.evict_lock = threading.Lock()
        self.kick = threading.Event()
        self._stop = threading.Event()

    # -- paths ------------------------------------------------------------------------------
    def path(self, obj_id: str) -> str:
        return os.path.join(self.objects, obj_id[:2], obj_id)

    def tmpfile(self) -> str:
        return os.path.join(self.tmp, uuid.uuid4().hex)

    def install(self, tmp_path: str, obj_id: str):
        dst = self.path(obj_id)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.replace(tmp_path, dst)

    def remove(self, obj_id: str):
        try:
            os.unlink(self.path(obj_id))
        except FileNotFoundError:
            pass

    def upload_dir(self, upload_id: str) -> str:
        return os.path.join(self.mp, upload_id)

    # -- startup ------------------------------------------------------------------------------
    def reconcile(self):
        """Clear leftovers of interrupted uploads, and fix catalog entries whose file is gone."""
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.makedirs(self.tmp, exist_ok=True)
        lost = 0
        for o in self.catalog.cached_objects():
            if not os.path.exists(self.path(o["id"])):
                self.catalog.set_cached(o["id"], False)
                if not self.catalog.copies_of(o["id"]):
                    lost += 1
                    log.error("object %s has neither cache file nor tape copy", o["id"])
        if lost:
            log.error("%d objects were lost (no cache file, no tape copy)", lost)

    # -- capacity ---------------------------------------------------------------------------------
    def used(self) -> int:
        return self.catalog.cache_bytes()

    def has_room(self, nbytes: int) -> bool:
        return self.used() + nbytes <= self.cfg.cache_max_bytes

    def evict_to(self, target_used: int) -> int:
        """Evict least-recently-used objects that are safely on tape until used <= target."""
        freed = 0
        with self.evict_lock:
            used = self.used()
            while used > target_used:
                victims = self.catalog.evictable(self.cfg.min_residency_s, self.cfg.copies)
                if not victims:
                    break
                for v in victims:
                    if used <= target_used:
                        break
                    self.remove(v["id"])
                    self.catalog.set_cached(v["id"], False)
                    used -= v["size"]
                    freed += v["size"]
        return freed

    def make_room(self, nbytes: int) -> bool:
        if self.has_room(nbytes):
            return True
        self.evict_to(max(0, self.cfg.cache_max_bytes - nbytes))
        return self.has_room(nbytes)

    # -- evictor thread ------------------------------------------------------------------------------
    def start(self):
        threading.Thread(target=self._loop, name="cache-evictor", daemon=True).start()

    def stop(self):
        self._stop.set()
        self.kick.set()

    def _loop(self):
        high = self.cfg.cache_max_bytes * self.cfg.cache_high_pct // 100
        low = self.cfg.cache_max_bytes * self.cfg.cache_low_pct // 100
        while not self._stop.is_set():
            self.kick.wait(30)
            self.kick.clear()
            try:
                if self.used() > high:
                    freed = self.evict_to(low)
                    log.info("evicted %d bytes from cache", freed)
            except Exception:
                log.exception("evictor failed")
