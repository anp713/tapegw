"""Catalog (SQLite or PostgreSQL): buckets, objects, tape copies, tapes, multipart uploads.

The catalog is the only place that maps S3 keys to tape locations, so back it up
(see README). Every tape also carries a manifest of what was written to it.

Scaling notes: nothing on the request or planning path scans the objects table.
  * object count / bytes / cache bytes are in-memory counters, computed once at startup;
  * `objects.ncopies` is denormalised, and `objects_staged(in_cache, ncopies, claim, mtime, size)`
    is a covering index, so "what still needs a tape copy" is an index range scan of just those rows;
  * `objects.claim` marks objects a tape writer is working on right now.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from contextlib import contextmanager
from typing import Dict, Iterable, List, Optional, Tuple

from .db import INDEXES, open_db, render_tables

from . import logs

log = logging.getLogger("tapegw.catalog")

TAPE_STATES = ("new", "active", "full", "retired", "offsite")
TAPE_EXTRA_COLS = {                      # added by _migrate on older catalogs
    "location": "TEXT",                  # where an offsite cartridge is kept
    "prev_state": "TEXT",                # state to return to after offsite / retired
    "calibrated": "REAL",                # first load (media optimization) done at
    "verified": "REAL",                  # last full read check at
    "verify_result": "TEXT",
    "checked": "REAL",                   # last ltfsck at
    "copy_set": "INTEGER",               # 1, 2, ...: which copy this cartridge holds (NULL: not yet written)
}


def _d(row) -> Optional[dict]:
    if row is None:
        return None
    d = dict(row)
    for k in ("headers", "meta"):
        if k in d and isinstance(d[k], str):
            d[k] = json.loads(d[k])
    return d


class Catalog:
    def __init__(self, path: str):
        """path: an SQLite file, or a postgresql:// URL."""
        self.db = open_db(path)
        self.lock = threading.RLock()
        with self.lock:
            for ddl in render_tables(self.db.dialect):
                self.db.execute(ddl)
            self._migrate()
            for ddl in INDEXES:
                self.db.execute(ddl)
            # claims belong to writers of a previous run
            self.db.execute("UPDATE objects SET claim=0 WHERE in_cache=1 AND claim=1")
            self._load_counters()

    # Object count, bytes and cache bytes are kept in memory. After a clean stop they are
    # read back from the counters table; after a crash they are counted again (a full scan:
    # seconds for millions of objects, minutes for billions).
    def _load_counters(self):
        rows = {r["name"]: r["value"] for r in self.db.execute("SELECT name, value FROM counters").fetchall()}
        if rows.get("clean") == 1 and {"objects", "bytes", "cache_bytes"} <= set(rows):
            self._n_objects, self._bytes, self._cache_bytes = rows["objects"], rows["bytes"], rows["cache_bytes"]
        else:
            t = time.time()
            r = self.db.execute("SELECT COUNT(*) AS n, CAST(COALESCE(SUM(size),0) AS BIGINT) AS b "
                                "FROM objects").fetchone()
            self._n_objects, self._bytes = int(r["n"]), int(r["b"])
            self._cache_bytes = int(self.db.execute(
                "SELECT CAST(COALESCE(SUM(size),0) AS BIGINT) AS b FROM objects WHERE in_cache=1").fetchone()["b"])
            if time.time() - t > 5:
                log.info("counted %d objects in %.0f s (last stop was not clean)", self._n_objects, time.time() - t)
        self._set_counter("clean", 0)                       # dirty while running

    def _set_counter(self, name: str, value: int):
        self.db.execute("INSERT INTO counters(name, value) VALUES(?,?) "
                        "ON CONFLICT(name) DO UPDATE SET value=excluded.value", (name, int(value)))

    def close(self):
        """Clean stop: remember the counters, so the next start needs no full count."""
        with self.lock:
            try:
                self.db.begin()
                for k, v in (("objects", self._n_objects), ("bytes", self._bytes),
                             ("cache_bytes", self._cache_bytes), ("clean", 1)):
                    self._set_counter(k, v)
                self.db.commit()
            except Exception:                               # noqa: BLE001
                log.exception("could not save the catalog counters")
                try:
                    self.db.rollback()
                except Exception:                           # noqa: BLE001
                    pass
            self.db.close()

    def describe(self) -> str:
        return self.db.describe()

    def _migrate(self):
        cols = self.db.columns("objects")
        if "ncopies" not in cols:
            self.db.execute("ALTER TABLE objects ADD COLUMN ncopies INTEGER NOT NULL DEFAULT 0")
            self.db.execute("UPDATE objects SET ncopies=(SELECT COUNT(*) FROM copies c WHERE c.obj_id=objects.id)")
        if "claim" not in cols:
            self.db.execute("ALTER TABLE objects ADD COLUMN claim INTEGER NOT NULL DEFAULT 0")
        tcols = self.db.columns("tapes")
        for name, typ in TAPE_EXTRA_COLS.items():
            if name not in tcols:
                typ = "DOUBLE PRECISION" if (typ == "REAL" and self.db.dialect == "postgresql") else typ
                self.db.execute(f"ALTER TABLE tapes ADD COLUMN {name} {typ}")

    # -- helpers ---------------------------------------------------------------
    @contextmanager
    def tx(self):
        with self.lock:
            self.db.begin()
            try:
                yield self.db
            except BaseException:
                self.db.rollback()
                raise
            else:
                self.db.commit()

    def _all(self, sql: str, params=()) -> List[dict]:
        with self.lock:
            return [_d(r) for r in self.db.execute(sql, params).fetchall()]

    def _one(self, sql: str, params=()) -> Optional[dict]:
        with self.lock:
            return _d(self.db.execute(sql, params).fetchone())

    def _apply(self, dn: int, dbytes: int, dcache: int):
        with self.lock:
            self._n_objects += dn
            self._bytes += dbytes
            self._cache_bytes += dcache

    # -- buckets ---------------------------------------------------------------
    def create_bucket(self, name: str):
        with self.tx() as db:
            db.execute("INSERT INTO buckets(name, created) VALUES(?,?) ON CONFLICT DO NOTHING", (name, time.time()))

    def bucket_exists(self, name: str) -> bool:
        return self._one("SELECT 1 AS x FROM buckets WHERE name=?", (name,)) is not None

    def list_buckets(self) -> List[dict]:
        return self._all("SELECT name, created FROM buckets ORDER BY name")

    def bucket_empty(self, name: str) -> bool:
        return self._one("SELECT 1 AS x FROM objects WHERE bucket=? LIMIT 1", (name,)) is None

    def delete_bucket(self, name: str):
        with self.tx() as db:
            db.execute("DELETE FROM buckets WHERE name=?", (name,))
            db.execute("DELETE FROM bucket_attrs WHERE bucket=?", (name,))

    def create_bucket_if_absent(self, name: str, attrs: Dict[str, bytes]) -> bool:
        """Create a bucket with its initial attributes; False if it already exists."""
        with self.tx() as db:
            if db.execute("SELECT 1 FROM buckets WHERE name=?", (name,)).fetchone() is not None:
                return False
            db.execute("INSERT INTO buckets(name, created) VALUES(?,?)", (name, time.time()))
            for k, v in attrs.items():
                db.execute("INSERT INTO bucket_attrs(bucket,name,value) VALUES(?,?,?) "
                           "ON CONFLICT(bucket,name) DO UPDATE SET value=excluded.value", (name, k, v))
            return True

    def get_bucket(self, name: str) -> Optional[dict]:
        return self._one("SELECT name, created FROM buckets WHERE name=?", (name,))

    def get_bucket_attr(self, bucket: str, name: str) -> Optional[bytes]:
        r = self._one("SELECT value FROM bucket_attrs WHERE bucket=? AND name=?", (bucket, name))
        return None if r is None else bytes(r["value"])

    def set_bucket_attr(self, bucket: str, name: str, value: Optional[bytes]):
        with self.lock:
            if value is None:
                self.db.execute("DELETE FROM bucket_attrs WHERE bucket=? AND name=?", (bucket, name))
            else:
                self.db.execute("INSERT INTO bucket_attrs(bucket,name,value) VALUES(?,?,?) "
                           "ON CONFLICT(bucket,name) DO UPDATE SET value=excluded.value",
                                (bucket, name, value))

    # -- objects ---------------------------------------------------------------
    def get_object(self, bucket: str, key: str) -> Optional[dict]:
        return self._one("SELECT * FROM objects WHERE bucket=? AND key=?", (bucket, key))

    def get_object_by_id(self, obj_id: str) -> Optional[dict]:
        return self._one("SELECT * FROM objects WHERE id=?", (obj_id,))

    def _drop(self, con, row) -> Tuple[int, int, int]:
        """Delete an object row and account the tape space it leaves behind.
        Returns the counter deltas (objects, bytes, cache bytes)."""
        for c in con.execute("SELECT barcode FROM copies WHERE obj_id=?", (row["id"],)).fetchall():
            con.execute("UPDATE tapes SET dead_bytes = dead_bytes + ? WHERE barcode=?", (row["size"], c["barcode"]))
        con.execute("DELETE FROM objects WHERE id=?", (row["id"],))  # copies cascade
        return -1, -row["size"], (-row["size"] if row["in_cache"] else 0)

    def put_object(self, obj_id: str, bucket: str, key: str, size: int, etag: str,
                   headers: Dict[str, str], meta: Dict[str, str], check=None) -> Optional[dict]:
        """Insert (replacing any live object with the same key). Returns the replaced row.
        check(old_row_or_None) may raise to refuse the write (conditional PUT); it runs inside
        the transaction, so the decision and the replace are atomic."""
        now = time.time()
        dn = dbytes = dcache = 0
        with self.tx() as con:
            old = con.execute("SELECT * FROM objects WHERE bucket=? AND key=?", (bucket, key)).fetchone()
            if check is not None:
                check(_d(old))
            if old is not None:
                dn, dbytes, dcache = self._drop(con, old)
            con.execute(
                "INSERT INTO objects(id,bucket,key,size,etag,mtime,headers,meta,in_cache,last_access,ncopies,claim)"
                " VALUES(?,?,?,?,?,?,?,?,1,?,0,0)",
                (obj_id, bucket, key, size, etag, now, json.dumps(headers), json.dumps(meta), now))
        self._apply(dn + 1, dbytes + size, dcache + size)
        return _d(old)

    def delete_object(self, bucket: str, key: str) -> Optional[dict]:
        deltas = (0, 0, 0)
        with self.tx() as con:
            old = con.execute("SELECT * FROM objects WHERE bucket=? AND key=?", (bucket, key)).fetchone()
            if old is not None:
                deltas = self._drop(con, old)
        self._apply(*deltas)
        return _d(old)

    def list_keys(self, bucket: str, prefix: str, after: str, limit: int) -> List[dict]:
        sql = "SELECT id,key,size,etag,mtime FROM objects WHERE bucket=? AND key>? AND key>=?"
        params: list = [bucket, after, prefix]
        if prefix:
            upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
            sql += " AND key<?"
            params.append(upper)
        sql += " ORDER BY key LIMIT ?"
        params.append(limit)
        return self._all(sql, params)

    # -- cache state ----------------------------------------------------------------
    def touch(self, obj_id: str):
        with self.lock:
            self.db.execute("UPDATE objects SET last_access=? WHERE id=?", (time.time(), obj_id))

    def set_cached(self, obj_id: str, flag: bool) -> bool:
        with self.lock:
            row = self.db.execute("SELECT size,in_cache FROM objects WHERE id=?", (obj_id,)).fetchone()
            if row is None:
                return False
            self.db.execute("UPDATE objects SET in_cache=?, last_access=? WHERE id=?",
                            (1 if flag else 0, time.time(), obj_id))
            if bool(row["in_cache"]) != flag:
                self._cache_bytes += row["size"] if flag else -row["size"]
            return True

    def cache_bytes(self) -> int:
        """O(1): maintained incrementally."""
        with self.lock:
            return self._cache_bytes

    def cached_objects(self) -> List[dict]:
        return self._all("SELECT id,size FROM objects WHERE in_cache=1")

    def evictable(self, min_age: float, copies: int, limit: int = 500) -> List[dict]:
        return self._all(
            "SELECT id, size FROM objects WHERE in_cache=1 AND last_access<? AND ncopies>=? "
            "ORDER BY last_access LIMIT ?", (time.time() - min_age, copies, limit))

    # -- tape copies ---------------------------------------------------------------------
    def staged_summary(self, copies: int, include_claimed: bool = False) -> Tuple[int, int, Optional[float]]:
        """(objects, bytes, oldest mtime) still needing at least one more tape copy.
        Covering-index range scan over just the staged rows."""
        count, total, oldest = 0, 0, None
        extra = "" if include_claimed else " AND claim=0"
        with self.lock:
            for n in range(copies):
                r = self.db.execute(
                    "SELECT COUNT(*) AS c, CAST(COALESCE(SUM(size),0) AS BIGINT) AS b, MIN(mtime) AS m FROM objects "
                    "WHERE in_cache=1 AND ncopies=?" + extra, (n,)).fetchone()
                count += int(r["c"])
                total += int(r["b"])
                if r["m"] is not None:
                    oldest = r["m"] if oldest is None else min(oldest, r["m"])
        return count, total, oldest

    def needing_copies(self, copies: int, limit: int = 200000) -> List[dict]:
        """Oldest unclaimed staged objects first (at most `limit`)."""
        rows: List[dict] = []
        for n in range(copies):
            rows += self._all("SELECT * FROM objects WHERE in_cache=1 AND ncopies=? AND claim=0 "
                              "ORDER BY mtime LIMIT ?", (n, limit))
        rows.sort(key=lambda r: r["mtime"])
        return rows[:limit]

    def claim(self, obj_ids: Iterable[str]):
        self._set_claim(obj_ids, 1)

    def unclaim(self, obj_ids: Iterable[str]):
        self._set_claim(obj_ids, 0)

    def _set_claim(self, obj_ids: Iterable[str], value: int):
        ids = list(obj_ids)
        with self.tx() as con:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                con.execute(f"UPDATE objects SET claim=? WHERE id IN ({','.join('?' * len(chunk))})", [value] + chunk)

    def copies_of(self, obj_id: str) -> List[dict]:
        return self._all("SELECT barcode,path,seq FROM copies WHERE obj_id=? ORDER BY seq", (obj_id,))

    def add_copies(self, rows: Iterable[tuple]) -> int:
        """rows: (obj_id, barcode, path, seq, size). Skips objects deleted meanwhile
        (their space is booked as dead). Returns number of new copies recorded."""
        n = 0
        with self.tx() as con:
            for obj_id, barcode, path, seq, size in rows:
                if con.execute("SELECT 1 FROM objects WHERE id=?", (obj_id,)).fetchone():
                    cur = con.execute("INSERT INTO copies(obj_id,barcode,path,seq) VALUES(?,?,?,?) "
                                      "ON CONFLICT DO NOTHING",
                                      (obj_id, barcode, path, seq))
                    if cur.rowcount:
                        con.execute("UPDATE objects SET ncopies=ncopies+1 WHERE id=?", (obj_id,))
                        n += 1
                    else:
                        con.execute("UPDATE copies SET path=?, seq=? WHERE obj_id=? AND barcode=?",
                                    (path, seq, obj_id, barcode))
                else:
                    con.execute("UPDATE tapes SET dead_bytes=dead_bytes+? WHERE barcode=?", (size, barcode))
        return n

    def browse_rows(self, bucket: str, prefix: str, after: str, limit: int) -> List[dict]:
        """Like list_keys, plus cache flag and copy count (for the monitoring file browser)."""
        sql = ("SELECT id,key,size,etag,mtime,in_cache,ncopies FROM objects "
               "WHERE bucket=? AND key>? AND key>=?")
        params: list = [bucket, after, prefix]
        if prefix:
            sql += " AND key<?"
            params.append(prefix[:-1] + chr(ord(prefix[-1]) + 1))
        sql += " ORDER BY key LIMIT ?"
        params.append(limit)
        return self._all(sql, params)

    def restore_rows(self, bucket: str, prefix: str, after: str, limit: int) -> List[dict]:
        sql = "SELECT id,key,size,in_cache,ncopies FROM objects WHERE bucket=? AND key>? AND key>=?"
        params: list = [bucket, after, prefix]
        if prefix:
            sql += " AND key<?"
            params.append(prefix[:-1] + chr(ord(prefix[-1]) + 1))
        sql += " ORDER BY key LIMIT ?"
        params.append(limit)
        return self._all(sql, params)

    def readahead_rows(self, bucket: str, prefix: str, barcode: str, limit: int) -> List[dict]:
        """Objects under bucket/prefix that are not in the disk cache and have a copy on this cartridge,
        in tape order (for recall read-ahead)."""
        sql = ("SELECT o.*, c.path AS ra_path, c.seq AS ra_seq FROM objects o JOIN copies c ON c.obj_id=o.id "
               "WHERE o.bucket=? AND o.key>=? AND o.in_cache=0 AND c.barcode=?")
        params: list = [bucket, prefix, barcode]
        if prefix:
            sql += " AND o.key<?"
            params.append(prefix[:-1] + chr(ord(prefix[-1]) + 1))
        sql += " ORDER BY c.seq LIMIT ?"
        params.append(limit)
        return self._all(sql, params)

    def copies_map(self, obj_ids: List[str]) -> Dict[str, List[str]]:
        out: Dict[str, List[str]] = {}
        with self.lock:
            for i in range(0, len(obj_ids), 500):
                chunk = obj_ids[i:i + 500]
                q = ",".join("?" * len(chunk))
                for r in self.db.execute(f"SELECT obj_id, barcode FROM copies WHERE obj_id IN ({q}) "
                                         f"ORDER BY barcode", chunk):
                    out.setdefault(r["obj_id"], []).append(r["barcode"])
        return out

    def barcodes_holding(self, obj_ids: List[str]) -> set:
        out = set()
        with self.lock:
            for i in range(0, len(obj_ids), 500):
                chunk = obj_ids[i:i + 500]
                q = ",".join("?" * len(chunk))
                for r in self.db.execute(f"SELECT DISTINCT barcode FROM copies WHERE obj_id IN ({q})", chunk):
                    out.add(r["barcode"])
        return out

    # -- tapes --------------------------------------------------------------------------------
    def add_tape(self, barcode: str, state: str, note: str = None) -> bool:
        assert state in TAPE_STATES
        with self.tx() as db:
            cur = db.execute("INSERT INTO tapes(barcode,state,note) VALUES(?,?,?) ON CONFLICT DO NOTHING", (barcode, state, note))
            return cur.rowcount > 0

    def get_tape(self, barcode: str) -> Optional[dict]:
        return self._one("SELECT * FROM tapes WHERE barcode=?", (barcode,))

    def list_tapes(self, with_counts: bool = True) -> List[dict]:
        """with_counts=False skips the per-tape object count (an index scan per tape):
        use it on hot paths such as tape selection."""
        if with_counts:
            return self._all("SELECT t.*, (SELECT COUNT(*) FROM copies c WHERE c.barcode=t.barcode) AS objects "
                             "FROM tapes t ORDER BY barcode")
        return self._all("SELECT * FROM tapes ORDER BY barcode")

    def set_tape_state(self, barcode: str, state: str, note: str = None):
        assert state in TAPE_STATES
        with self.lock:
            old = self._one("SELECT state FROM tapes WHERE barcode=?", (barcode,))
            self.db.execute("UPDATE tapes SET state=?, note=COALESCE(?,note) WHERE barcode=?", (state, note, barcode))
        if old is not None and old["state"] != state:
            logs.tape(barcode, "state %s -> %s%s", old["state"], state, f" ({note})" if note else "")

    def promote_new_tape(self, barcode: str):
        """new -> active after its first write. Leaves any state an admin set meanwhile alone."""
        with self.lock:
            self.db.execute("UPDATE tapes SET state='active' WHERE barcode=? AND state='new'", (barcode,))

    def mark_tape_full(self, barcode: str) -> bool:
        """Writer found the tape full. Does not undo retired/offsite set meanwhile."""
        with self.lock:
            return self.db.execute("UPDATE tapes SET state='full' WHERE barcode=? AND state IN ('new','active')",
                                   (barcode,)).rowcount > 0

    def rename_bucket(self, old: str, new: str) -> int:
        """Rename a bucket: one catalog update, nothing moves on disk or tape (objects are stored
        by id). Refused while a migration batch holds objects of the bucket."""
        with self.tx() as con:
            if con.execute("SELECT 1 FROM buckets WHERE name=?", (old,)).fetchone() is None:
                raise KeyError(f"no such bucket: {old}")
            if con.execute("SELECT 1 FROM buckets WHERE name=?", (new,)).fetchone() is not None:
                raise ValueError(f"bucket {new} already exists")
            if con.execute("SELECT 1 FROM objects WHERE bucket=? AND claim=1 LIMIT 1", (old,)).fetchone():
                raise RuntimeError("objects of this bucket are being written to tape right now; retry in a few minutes")
            con.execute("UPDATE buckets SET name=? WHERE name=?", (new, old))
            n = con.execute("UPDATE objects SET bucket=? WHERE bucket=?", (new, old)).rowcount
            con.execute("UPDATE uploads SET bucket=? WHERE bucket=?", (new, old))
            con.execute("UPDATE bucket_attrs SET bucket=? WHERE bucket=?", (new, old))
            con.execute("INSERT INTO bucket_renames(old, new, at) VALUES(?,?,?)", (old, new, time.time()))
            return n

    def update_tape(self, barcode: str, **fields):
        """Set arbitrary tape columns (state, location, prev_state, calibrated, verified, ...)."""
        if "state" in fields:
            assert fields["state"] in TAPE_STATES
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.lock:
            self.db.execute(f"UPDATE tapes SET {cols} WHERE barcode=?", list(fields.values()) + [barcode])

    def reset_tape(self, barcode: str):
        """After a reformat: empty, usable again."""
        with self.lock:
            self.db.execute("UPDATE tapes SET state='active', written_bytes=0, dead_bytes=0, next_seq=1, "
                            "location=NULL, prev_state=NULL, verified=NULL, verify_result=NULL, copy_set=NULL WHERE barcode=?",
                            (barcode,))

    # -- copy sets: every cartridge holds copy 1 or copy 2 (or ...) of the objects on it -------------------
    def tape_sets(self) -> Dict[str, Optional[int]]:
        with self.lock:
            return {r["barcode"]: r["copy_set"] for r in
                    self.db.execute("SELECT barcode, copy_set FROM tapes").fetchall()}

    def set_copy_set(self, barcode: str, copy_set: Optional[int], force: bool = False) -> bool:
        """Record which copy a cartridge holds. Without force only a cartridge that has none yet gets one."""
        with self.lock:
            sql = "UPDATE tapes SET copy_set=? WHERE barcode=?" + ("" if force else " AND copy_set IS NULL")
            return self.db.execute(sql, (copy_set, barcode)).rowcount > 0

    def held_sets(self, obj_ids: List[str]) -> Dict[str, set]:
        """obj id -> copy sets of the cartridges already holding it (None for unassigned cartridges)."""
        sets = self.tape_sets()
        return {oid: {sets.get(b) for b in bcs} for oid, bcs in self.copies_map(obj_ids).items()}

    def assign_copy_sets(self, copies: int) -> Dict[str, int]:
        """One-time for catalogs from before copy sets: give every written cartridge without a set one,
        so that cartridges sharing objects get different sets (lowest barcode first gets set 1)."""
        if copies < 2:
            return {}
        with self.lock:
            todo = [r["barcode"] for r in self.db.execute(
                "SELECT barcode FROM tapes WHERE copy_set IS NULL AND written_bytes > 0 ORDER BY barcode").fetchall()]
            if not todo:
                return {}
            pairs = self.db.execute(
                "SELECT DISTINCT a.barcode AS x, b.barcode AS y FROM copies a JOIN copies b "
                "ON a.obj_id = b.obj_id AND a.barcode < b.barcode").fetchall()
        sets = {b: s for b, s in self.tape_sets().items() if s is not None}
        nb: Dict[str, set] = {}
        for r in pairs:
            nb.setdefault(r["x"], set()).add(r["y"])
            nb.setdefault(r["y"], set()).add(r["x"])
        done = {}
        for bc in todo:
            used = {sets.get(o) for o in nb.get(bc, ())}
            s = next(i for i in range(1, copies + 2) if i not in used)
            sets[bc] = done[bc] = min(s, copies)
        with self.tx() as db:
            for bc, s in done.items():
                db.execute("UPDATE tapes SET copy_set=? WHERE barcode=? AND copy_set IS NULL", (s, bc))
        log.info("copy sets assigned to existing cartridges: %s",
                 ", ".join(f"{b}={s}" for b, s in sorted(done.items())))
        return done

    def tape_object_count(self, barcode: str) -> int:
        with self.lock:
            return int(self.db.execute("SELECT COUNT(*) FROM copies WHERE barcode=?", (barcode,)).fetchone()[0])

    def tape_contents(self, barcode: str, after_seq: int = -1, limit: int = 1000) -> List[dict]:
        """Objects with a copy on this tape, in tape order."""
        return self._all("SELECT o.id, o.bucket, o.key, o.size, o.etag, o.in_cache, o.ncopies, c.path, c.seq "
                         "FROM copies c JOIN objects o ON o.id=c.obj_id WHERE c.barcode=? AND c.seq>? "
                         "ORDER BY c.seq LIMIT ?", (barcode, after_seq, limit))

    def sole_onsite_count(self, barcode: str) -> int:
        """Objects on this tape that have no other copy on a usable tape in the library
        (another tape that is neither offsite nor retired). Exporting the tape would leave
        them without an onsite copy."""
        with self.lock:
            return int(self._sole(barcode))

    def _sole(self, barcode: str):
        return self.db.execute(
            "SELECT COUNT(*) FROM copies c WHERE c.barcode=? AND NOT EXISTS ("
            " SELECT 1 FROM copies c2 JOIN tapes t2 ON t2.barcode=c2.barcode"
            " WHERE c2.obj_id=c.obj_id AND c2.barcode<>c.barcode AND t2.state NOT IN ('offsite','retired'))",
            (barcode,)).fetchone()[0]

    def drop_copy(self, obj_id: str, barcode: str) -> bool:
        """Forget one tape copy (the data stays on the cartridge as dead space)."""
        with self.tx() as con:
            row = con.execute("SELECT o.size FROM copies c JOIN objects o ON o.id=c.obj_id "
                              "WHERE c.obj_id=? AND c.barcode=?", (obj_id, barcode)).fetchone()
            if row is None:
                return False
            con.execute("DELETE FROM copies WHERE obj_id=? AND barcode=?", (obj_id, barcode))
            con.execute("UPDATE objects SET ncopies=ncopies-1 WHERE id=?", (obj_id,))
            con.execute("UPDATE tapes SET dead_bytes=dead_bytes+? WHERE barcode=?", (row["size"], barcode))
            return True

    def tape_wrote(self, barcode: str, nbytes: int, next_seq: int):
        with self.lock:
            self.db.execute("UPDATE tapes SET written_bytes=written_bytes+?, next_seq=?, last_used=? WHERE barcode=?",
                            (nbytes, next_seq, time.time(), barcode))

    # -- multipart --------------------------------------------------------------------------------
    def create_upload(self, upload_id: str, bucket: str, key: str, headers: dict, meta: dict):
        with self.lock:
            self.db.execute("INSERT INTO uploads(upload_id,bucket,key,created,headers,meta) VALUES(?,?,?,?,?,?)",
                            (upload_id, bucket, key, time.time(), json.dumps(headers), json.dumps(meta)))

    def get_upload(self, upload_id: str) -> Optional[dict]:
        return self._one("SELECT * FROM uploads WHERE upload_id=?", (upload_id,))

    def delete_upload(self, upload_id: str):
        with self.lock:
            self.db.execute("DELETE FROM uploads WHERE upload_id=?", (upload_id,))

    def list_uploads(self, bucket: str) -> List[dict]:
        return self._all("SELECT * FROM uploads WHERE bucket=? ORDER BY key, created", (bucket,))

    # -- stats ---------------------------------------------------------------------------------------
    def stats(self, copies: int) -> dict:
        staged, staged_bytes, _ = self.staged_summary(copies, include_claimed=True)
        with self.lock:
            return {"objects": self._n_objects, "bytes": self._bytes, "cache_bytes": self._cache_bytes,
                    "staged_objects": staged, "staged_bytes": staged_bytes}
