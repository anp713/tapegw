"""`tapegw catalog rebuild`: build a new catalog from the manifests on the cartridges.

Every batch tapegw writes leaves manifests/<time>-<id>.json on the cartridge:
    {"tape": "<barcode>", "written": <unix time>, "objects": [
        {"id", "bucket", "key", "size", "etag", "mtime", "headers", "meta", "path", "seq"}, ...]}

The rebuild reads these manifests (from the cartridges in the library, or from a folder of
copies), merges them and writes objects, copies, buckets and cartridges into an EMPTY catalog.
Rules:
  * the same object id on several cartridges = several copies of one object;
  * several ids for the same bucket/key = the newest write wins (manifest time, then mtime);
    the older versions count as dead space on their cartridges;
  * deletions and bucket renames are not in the manifests: deleted objects come back, and
    renamed buckets come back under their old names unless --rename OLD=NEW is given;
  * files still in the disk cache (objects/<xx>/<id> with the right size) are marked as cached.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from .catalog import Catalog
from .config import Config

log = logging.getLogger("tapegw.rebuild")

Progress = Callable[[str], None]


@dataclass
class TapeScan:
    barcode: str
    manifests: List[dict] = field(default_factory=list)
    status: str = "ok"            # ok | empty | orphans | blank | error
    detail: str = ""


@dataclass
class RebuildResult:
    objects: int = 0
    bytes: int = 0
    copies: int = 0
    buckets: List[str] = field(default_factory=list)
    tapes: Dict[str, str] = field(default_factory=dict)      # barcode -> state
    superseded: int = 0
    single_copy: int = 0
    cached: int = 0
    skipped: Dict[str, str] = field(default_factory=dict)    # barcode -> reason


# ------------------------------------------------------------------------- reading manifests
def _load_manifest(path: str, barcode_hint: Optional[str] = None) -> Optional[dict]:
    try:
        with open(path) as f:
            m = json.load(f)
    except (OSError, ValueError) as e:
        log.warning("skipping unreadable manifest %s: %s", path, e)
        return None
    if not isinstance(m, dict) or not isinstance(m.get("objects"), list):
        log.warning("skipping %s: not a tapegw manifest", path)
        return None
    m.setdefault("tape", barcode_hint)
    if not m.get("tape"):
        log.warning("skipping %s: no cartridge barcode in it", path)
        return None
    m.setdefault("written", os.path.getmtime(path))
    return m


def scan_dir(root: str) -> Dict[str, TapeScan]:
    """Manifests copied off cartridges, any folder layout (e.g. <root>/<barcode>/*.json)."""
    scans: Dict[str, TapeScan] = {}
    for dp, _, files in os.walk(root):
        hint = os.path.basename(dp)
        for fn in sorted(files):
            if not fn.endswith(".json"):
                continue
            m = _load_manifest(os.path.join(dp, fn), hint if hint != os.path.basename(root) else None)
            if m:
                scans.setdefault(m["tape"], TapeScan(m["tape"])).manifests.append(m)
    return scans


def _read_mounted(path: str, barcode: str, save_dir: Optional[str]) -> TapeScan:
    scan = TapeScan(barcode)
    mdir = os.path.join(path, "manifests")
    names = sorted(n for n in os.listdir(mdir) if n.endswith(".json")) if os.path.isdir(mdir) else []
    for n in names:
        src = os.path.join(mdir, n)
        if save_dir:
            dst = os.path.join(save_dir, barcode)
            os.makedirs(dst, exist_ok=True)
            shutil.copy2(src, os.path.join(dst, n))
        m = _load_manifest(src, barcode)
        if m:
            m["tape"] = barcode                      # the label on the cartridge is the truth
            scan.manifests.append(m)
    if not scan.manifests:
        odir = os.path.join(path, "objects")
        has_objects = os.path.isdir(odir) and any(files for _, _, files in os.walk(odir))
        scan.status = "orphans" if has_objects else "empty"
        scan.detail = ("object files but no manifest: inspect by hand before reuse"
                       if has_objects else "LTFS formatted, no tapegw data")
    return scan


def scan_library(cfg: Config, barcodes: Optional[List[str]], save_dir: Optional[str],
                 progress: Progress = print) -> Dict[str, TapeScan]:
    """Load each cartridge, mount it, read manifests/, unload. Uses every configured drive."""
    from .drivers import make_drivers
    from .library import Library

    changer, ltfs = make_drivers(cfg)
    lib = Library(cfg, changer, ltfs)
    logging.getLogger("tapegw.library").setLevel(logging.CRITICAL)   # blank cartridges are reported below
    for d in lib.drives:
        ltfs.cleanup(d.cfg)
    lib.refresh()
    present = sorted(lib.present)
    todo = [b for b in (barcodes or present)]
    missing = [b for b in todo if b not in lib.present]
    if missing:
        raise SystemExit(f"not in the library: {' '.join(missing)}")
    if cfg.barcode_regex and not barcodes:
        import re
        rx = re.compile(cfg.barcode_regex)
        other = [b for b in todo if not rx.search(b)]
        todo = [b for b in todo if rx.search(b)]
        if other:
            progress(f"not read (barcode_regex {cfg.barcode_regex!r} does not match): {' '.join(other)}")
    progress(f"reading manifests from {len(todo)} cartridge(s) with {len(lib.drives)} drive(s)")
    scans: Dict[str, TapeScan] = {}
    queue, qlock = list(todo), threading.Lock()

    def worker():
        while True:
            with qlock:
                if not queue:
                    return
                bc = queue.pop(0)
            t0 = time.time()
            try:
                lease = lib.acquire(bc, writable=False)
            except Exception as e:                                   # noqa: BLE001
                msg = str(e)
                scan = TapeScan(bc, status="blank" if "not LTFS" in msg or "format" in msg.lower() else "error",
                                detail=msg)
            else:
                try:
                    scan = _read_mounted(lease.path, bc, save_dir)
                except Exception as e:                               # noqa: BLE001
                    scan = TapeScan(bc, status="error", detail=str(e))
                finally:
                    try:
                        lease.unload()
                    except Exception:                                # noqa: BLE001
                        log.exception("unloading %s failed", bc)
            with qlock:
                scans[bc] = scan
                n = sum(len(m["objects"]) for m in scan.manifests)
                progress(f"  {bc}: {scan.status:7} {len(scan.manifests):4} manifest(s) {n:>12,} object(s)"
                         f"  {time.time() - t0:5.0f} s  {scan.detail}")

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(max(1, len(lib.drives)))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    lib.stop()
    return scans


def library_inventory(cfg: Config) -> Optional[set]:
    try:
        from .drivers import make_drivers
        changer, _ = make_drivers(cfg)
        inv = changer.inventory()
        return set(inv.slots) | {b for b in inv.drives.values() if b}
    except Exception as e:                                           # noqa: BLE001
        log.warning("library inventory not available (%s): cartridge locations are not checked", e)
        return None


# ------------------------------------------------------------------------- merging + writing
def _js(v) -> str:
    if v is None:
        return "{}"
    return v if isinstance(v, str) else json.dumps(v)


def merge(scans: Dict[str, TapeScan], renames: Dict[str, str]):
    """Returns (objects, copies, tape_stats, superseded_count).
    objects: id -> row dict; copies: list of (id, barcode, path, seq); tape_stats: barcode -> dict."""
    entries: Dict[str, dict] = {}                     # object id -> newest description
    where: Dict[str, Dict[str, Tuple[str, int]]] = {} # object id -> barcode -> (path, seq)
    tape_stats: Dict[str, dict] = {}
    for bc, scan in scans.items():
        if not scan.manifests:
            continue
        st = tape_stats.setdefault(bc, {"written": 0, "next_seq": 1, "last_used": 0.0, "ids": [], "copy_set": None})
        for m in sorted(scan.manifests, key=lambda m: m.get("written") or 0):
            wt = float(m.get("written") or 0)
            if m.get("copy_set"):
                st["copy_set"] = int(m["copy_set"])
            st["last_used"] = max(st["last_used"], wt)
            for o in m["objects"]:
                oid = o["id"]
                st["written"] += int(o["size"])
                st["next_seq"] = max(st["next_seq"], int(o.get("seq", 0)) + 1)
                st["ids"].append((oid, int(o["size"])))
                where.setdefault(oid, {})[bc] = (o["path"], int(o.get("seq", 0)))
                rank = (wt, float(o.get("mtime") or 0))
                if oid not in entries or rank > entries[oid]["_rank"]:
                    entries[oid] = dict(o, _rank=rank)
    # newest id per bucket/key wins
    by_key: Dict[Tuple[str, str], dict] = {}
    for oid, o in entries.items():
        k = (renames.get(o["bucket"], o["bucket"]), o["key"])
        cur = by_key.get(k)
        if cur is None or (o["_rank"], oid) > (cur["_rank"], cur["id"]):
            by_key[k] = o
    live = {o["id"]: o for o in by_key.values()}
    objects = {}
    for oid, o in live.items():
        objects[oid] = {"id": oid, "bucket": renames.get(o["bucket"], o["bucket"]), "key": o["key"],
                        "size": int(o["size"]), "etag": o.get("etag") or "",
                        "mtime": float(o.get("mtime") or o["_rank"][0]),
                        "headers": _js(o.get("headers")), "meta": _js(o.get("meta"))}
    copies = [(oid, bc, p, s) for oid in objects for bc, (p, s) in sorted(where[oid].items())]
    for bc, st in tape_stats.items():
        st["dead"] = sum(size for oid, size in st.pop("ids") if oid not in live)
    return objects, copies, tape_stats, len(entries) - len(live)


def write_catalog(cat: Catalog, cfg: Config, scans: Dict[str, TapeScan], objects: dict, copies: list,
                  tape_stats: dict, in_library: Optional[set], progress: Progress = print) -> RebuildResult:
    res = RebuildResult()
    ncopies: Dict[str, int] = {}
    for oid, _, _, _ in copies:
        ncopies[oid] = ncopies.get(oid, 0) + 1
    cache_root = os.path.join(cfg.cache_dir, "objects")
    full_at = max(0, cfg.tape_capacity_bytes - cfg.tape_full_threshold_bytes)
    buckets: Dict[str, float] = {}
    for o in objects.values():
        buckets[o["bucket"]] = min(buckets.get(o["bucket"], o["mtime"]), o["mtime"])
    now = time.time()
    batch = 5000
    with cat.tx() as db:
        for name, created in sorted(buckets.items()):
            db.execute("INSERT INTO buckets(name, created) VALUES(?,?)", (name, created))
        for bc in sorted(set(tape_stats) | {b for b, s in scans.items() if s.status in ("empty", "orphans", "blank")}):
            st = tape_stats.get(bc, {"written": 0, "dead": 0, "next_seq": 1, "last_used": 0.0})
            scan = scans.get(bc)
            if scan is not None and scan.status == "blank":
                state, note = "new", "rebuild: blank cartridge"
            elif scan is not None and scan.status == "orphans":
                state, note = "retired", "rebuild: object files without manifest, inspect before reuse"
            elif in_library is not None and bc not in in_library:
                state, note = "offsite", "rebuild: not in the library"
            elif st["written"] >= full_at > 0:
                state, note = "full", None
            else:
                state, note = "active", None
            prev = None
            if state == "offsite":
                prev = "full" if st["written"] >= full_at > 0 else "active"
            db.execute("INSERT INTO tapes(barcode,state,written_bytes,dead_bytes,next_seq,last_used,note,prev_state,"
                       "copy_set) VALUES(?,?,?,?,?,?,?,?,?)",
                       (bc, state, st["written"], st["dead"], st["next_seq"], st["last_used"], note, prev,
                        st.get("copy_set")))
            res.tapes[bc] = state
        rows, n = [], 0
        for o in objects.values():
            p = os.path.join(cache_root, o["id"][:2], o["id"])
            cached = 1 if (os.path.isfile(p) and os.path.getsize(p) == o["size"]) else 0
            res.cached += cached
            rows.append((o["id"], o["bucket"], o["key"], o["size"], o["etag"], o["mtime"], o["headers"], o["meta"],
                         cached, o["mtime"] if not cached else now, ncopies.get(o["id"], 0)))
            if len(rows) >= batch:
                db.executemany("INSERT INTO objects(id,bucket,key,size,etag,mtime,headers,meta,in_cache,last_access,"
                               "ncopies,claim) VALUES(?,?,?,?,?,?,?,?,?,?,?,0)", rows)
                n += len(rows)
                rows = []
                progress(f"  {n:,} objects written")
        if rows:
            db.executemany("INSERT INTO objects(id,bucket,key,size,etag,mtime,headers,meta,in_cache,last_access,"
                           "ncopies,claim) VALUES(?,?,?,?,?,?,?,?,?,?,?,0)", rows)
        for i in range(0, len(copies), batch):
            db.executemany("INSERT INTO copies(obj_id,barcode,path,seq) VALUES(?,?,?,?)", copies[i:i + batch])
    res.objects = len(objects)
    res.bytes = sum(o["size"] for o in objects.values())
    res.copies = len(copies)
    res.buckets = sorted(buckets)
    res.single_copy = sum(1 for oid in objects if ncopies.get(oid, 0) < max(1, cfg.copies))
    return res


def rebuild(cfg: Config, target: str, scans: Dict[str, TapeScan], renames: Dict[str, str],
            in_library: Optional[set], dry_run: bool = False, progress: Progress = print) -> RebuildResult:
    objects, copies, tape_stats, superseded = merge(scans, renames)
    if dry_run:
        res = RebuildResult(objects=len(objects), bytes=sum(o["size"] for o in objects.values()),
                            copies=len(copies), buckets=sorted({o["bucket"] for o in objects.values()}),
                            superseded=superseded)
        res.tapes = {bc: "?" for bc in tape_stats}
        res.single_copy = sum(1 for oid in objects
                              if sum(1 for c in copies if c[0] == oid) < max(1, cfg.copies)) if len(objects) < 200000 else -1
        return res
    cat = Catalog(target)
    try:
        if cat.db.execute("SELECT COUNT(*) AS n FROM objects").fetchone()["n"] or \
           cat.db.execute("SELECT COUNT(*) AS n FROM tapes").fetchone()["n"] or \
           cat.db.execute("SELECT COUNT(*) AS n FROM buckets").fetchone()["n"]:
            raise SystemExit(f"the catalog {cat.describe()} is not empty. A rebuild only writes into an empty "
                             f"catalog: create a new database (or move the SQLite file away) and run it again.")
        res = write_catalog(cat, cfg, scans, objects, copies, tape_stats, in_library, progress)
        res.superseded = superseded
        cat.assign_copy_sets(cfg.copies)      # cartridges whose manifests predate copy sets
        res.tapes = {bc: f"{st} (copy {cs})" if cs else st
                     for (bc, st), cs in ((i, cat.tape_sets().get(i[0])) for i in res.tapes.items())}
        cat._load_counters()                 # count what was written, then save it on close
    finally:
        cat.close()
    for bc, s in scans.items():
        if s.status == "error":
            res.skipped[bc] = f"{s.status}: {s.detail}"
    return res
