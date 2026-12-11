"""Wires the components together."""
from __future__ import annotations

from . import __version__

import logging
import time
import os
import threading
from typing import Optional

from .cache import Cache
from .catalog import Catalog
from .config import Config
from .drivers import make_drivers
from .library import Library
from .maintenance import Maintenance
from .migrator import Migrator
from .recall import Recaller
from .restore import RestoreManager

log = logging.getLogger("tapegw")


class Gateway:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        os.makedirs(cfg.state_dir, exist_ok=True)
        self.catalog = Catalog(cfg.catalog_url or cfg.catalog_path)
        self.cache = Cache(cfg, self.catalog)
        self.changer, self.ltfs = make_drivers(cfg)
        self.library = Library(cfg, self.changer, self.ltfs)
        self.migrator = Migrator(cfg, self.catalog, self.cache, self.library)
        self.recaller = Recaller(cfg, self.catalog, self.cache, self.library)
        self.restores = RestoreManager(cfg, self.catalog, self.cache, self.recaller)
        self.maintenance = Maintenance(self)
        self.frontend = None                    # VersityGW supervisor when tapegw runs versitygw itself

    def start(self):
        self.cache.reconcile()
        try:
            self.catalog.assign_copy_sets(self.cfg.copies)      # once, for cartridges written before 1.3
        except Exception:                                       # noqa: BLE001
            log.exception("could not assign copy sets to existing cartridges")
        self.library.start()
        self.cache.start()
        self.recaller.start()
        self.migrator.start()
        self.maintenance.start()
        log.info("gateway started: %d drives, %d tapes in library", len(self.library.drives), len(self.library.present))

    def stop(self):
        self.maintenance.stop()
        self.migrator.stop()
        self.recaller.stop()
        self.cache.stop()
        self.library.stop()
        self.catalog.close()                    # saves the counters: the next start needs no full count

    def status(self) -> dict:
        s = self.catalog.stats(self.cfg.copies)
        s["cache_max_bytes"] = self.cfg.cache_max_bytes
        s["version"] = __version__
        s["copies"] = self.cfg.copies
        s["drives"] = self.library.snapshot()
        s["recalls_pending"] = self.recaller.pending_count()
        s["recalls_readahead"] = self.recaller.readahead_count()
        s["migrating_to"] = ", ".join(self.migrator.active_barcodes) or None
        s["max_writers"] = self.migrator.max_writers
        s["writing"] = sorted(self.migrator.active_barcodes)
        s["maintenance"] = self.maintenance.held()
        s["tape_capacity_bytes"] = self.cfg.tape_capacity_bytes
        s["cache_high_pct"] = self.cfg.cache_high_pct
        s["cache_low_pct"] = self.cfg.cache_low_pct
        s["batch_min_bytes"] = self.cfg.batch_min_bytes
        s["catalog"] = self.catalog.describe()
        s["s3_frontend"] = self.cfg.s3_frontend
        if self.frontend is not None:
            s["versitygw"] = self.frontend.status()
        s["time"] = time.time()
        return s

    def tapes(self) -> list:
        loaded = self.library.loaded_barcodes()
        out = []
        for t in self.catalog.list_tapes():
            t["in_library"] = self.library.is_present(t["barcode"])
            t["in_drive"] = t["barcode"] in loaded
            out.append(t)
        return out

    def browse(self, bucket: str, prefix: str = "", after: str = "", limit: int = 200,
               delimiter: str = "/") -> dict:
        """Folder-style listing for the monitoring page: sub-'folders' (common prefixes) and files with
        their location (disk cache and/or which tapes)."""
        limit = max(1, min(int(limit), 1000))
        if not self.catalog.bucket_exists(bucket):
            return {"error": f"no such bucket: {bucket}"}
        dirs, files = [], []
        cursor, truncated, next_after = after, False, ""
        while not truncated:
            rows = self.catalog.browse_rows(bucket, prefix, cursor, 1000)
            if not rows:
                break
            for r in rows:
                k = r["key"]
                cursor = k
                cp = None
                if delimiter:
                    i = k.find(delimiter, len(prefix))
                    if i >= 0:
                        cp = k[: i + len(delimiter)]
                if cp is not None:
                    cursor = cp + "\U0010ffff"
                    if dirs and dirs[-1] == cp:
                        continue
                    if len(dirs) + len(files) >= limit:
                        truncated = True
                        break
                    dirs.append(cp)
                    next_after = cursor
                else:
                    if len(dirs) + len(files) >= limit:
                        truncated = True
                        break
                    files.append(r)
                    next_after = k
        cmap = self.catalog.copies_map([f["id"] for f in files])
        sets = self.catalog.tape_sets() if files else {}
        for f in files:
            f["tapes"] = cmap.get(f["id"], [])
            f["copy_sets"] = [sets.get(b) for b in f["tapes"]]
            f["in_cache"] = bool(f["in_cache"])
            f.pop("id", None)
        return {"bucket": bucket, "prefix": prefix, "dirs": dirs, "files": files,
                "truncated": truncated, "next_after": next_after if truncated else None,
                "copies_wanted": self.cfg.copies}

    def unregistered_tapes(self) -> list:
        known = {t["barcode"] for t in self.catalog.list_tapes()}
        return sorted(b for b in self.library.present if b not in known)
