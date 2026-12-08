"""Catalog scaling machinery: counters, denormalised copy counts, claims, schema migration."""
import sqlite3

from tapegw.catalog import Catalog

OLD_SCHEMA = """
CREATE TABLE buckets(name TEXT PRIMARY KEY, created REAL NOT NULL);
CREATE TABLE objects(id TEXT PRIMARY KEY, bucket TEXT NOT NULL, key TEXT NOT NULL, size INTEGER NOT NULL,
    etag TEXT NOT NULL, mtime REAL NOT NULL, headers TEXT NOT NULL DEFAULT '{}', meta TEXT NOT NULL DEFAULT '{}',
    in_cache INTEGER NOT NULL DEFAULT 1, last_access REAL NOT NULL, UNIQUE(bucket, key));
CREATE TABLE copies(obj_id TEXT NOT NULL REFERENCES objects(id) ON DELETE CASCADE, barcode TEXT NOT NULL,
    path TEXT NOT NULL, seq INTEGER NOT NULL, PRIMARY KEY(obj_id, barcode));
CREATE TABLE tapes(barcode TEXT PRIMARY KEY, state TEXT NOT NULL, written_bytes INTEGER NOT NULL DEFAULT 0,
    dead_bytes INTEGER NOT NULL DEFAULT 0, next_seq INTEGER NOT NULL DEFAULT 1, last_used REAL NOT NULL DEFAULT 0, note TEXT);
CREATE TABLE uploads(upload_id TEXT PRIMARY KEY, bucket TEXT NOT NULL, key TEXT NOT NULL, created REAL NOT NULL,
    headers TEXT NOT NULL DEFAULT '{}', meta TEXT NOT NULL DEFAULT '{}');
"""


def test_old_catalog_is_migrated_and_counters_computed(tmp_path):
    path = str(tmp_path / "old.sqlite")
    con = sqlite3.connect(path)
    con.executescript(OLD_SCHEMA)
    for i in range(10):
        con.execute("INSERT INTO objects(id,bucket,key,size,etag,mtime,in_cache,last_access) VALUES(?,?,?,?,?,?,?,?)",
                    (f"id{i}", "b", f"k{i}", 100, "e", 1000 + i, 1 if i < 6 else 0, 1000 + i))
    for i in range(4, 10):                                   # ids 4..9 have two copies, 0..3 none
        con.executemany("INSERT INTO copies VALUES(?,?,?,?)", [(f"id{i}", "T1", "p", i), (f"id{i}", "T2", "p", i)])
    con.commit()
    con.close()

    cat = Catalog(path)                                     # migrates in place
    s = cat.stats(2)
    assert s["objects"] == 10 and s["bytes"] == 1000 and s["cache_bytes"] == 600
    assert s["staged_objects"] == 4                          # in cache and < 2 copies: ids 0..3 (4,5 have 2)
    assert cat.get_object("b", "k5")["ncopies"] == 2
    assert cat.get_object("b", "k0")["ncopies"] == 0
    assert [o["id"] for o in cat.needing_copies(2)] == ["id0", "id1", "id2", "id3"]   # oldest first


def test_counters_and_staged_queries_stay_consistent(tmp_path):
    cat = Catalog(str(tmp_path / "c.sqlite"))
    cat.create_bucket("bkt")
    cat.add_tape("T1", "active")
    cat.add_tape("T2", "active")
    for i in range(5):
        cat.put_object(f"o{i}", "bkt", f"k{i}", 10, "e", {}, {})
    assert cat.stats(2) == {"objects": 5, "bytes": 50, "cache_bytes": 50, "staged_objects": 5, "staged_bytes": 50}

    cat.claim(["o0", "o1"])
    assert cat.staged_summary(2)[0] == 3                                 # claimed rows are skipped ...
    assert cat.staged_summary(2, include_claimed=True)[0] == 5           # ... but still counted in status
    assert [o["id"] for o in cat.needing_copies(2)] == ["o2", "o3", "o4"]

    assert cat.add_copies([("o0", "T1", "p", 1, 10), ("o1", "T1", "p", 2, 10)]) == 2
    assert cat.add_copies([("o0", "T1", "p2", 1, 10)]) == 0              # same copy again: no double count
    assert cat.get_object("bkt", "k0")["ncopies"] == 1
    cat.unclaim(["o0", "o1"])
    assert cat.staged_summary(1)[0] == 3                                 # with copies=1, o0/o1 are done
    assert cat.staged_summary(2)[0] == 5                                 # with copies=2 they still need one more
    cat.add_copies([("o0", "T2", "p", 3, 10)])
    assert cat.evictable(0, 2) == [{"id": "o0", "size": 10}]             # only o0 has 2 copies

    assert cat.set_cached("o0", False) and cat.cache_bytes() == 40       # evicted: cache counter drops
    assert cat.set_cached("o0", False) and cat.cache_bytes() == 40       # idempotent
    assert cat.set_cached("o0", True) and cat.cache_bytes() == 50

    old = cat.put_object("o9", "bkt", "k1", 30, "e2", {}, {})            # overwrite k1 (was o1, 10 bytes, 1 copy)
    assert old["id"] == "o1"
    assert cat.stats(2)["objects"] == 5 and cat.stats(2)["bytes"] == 70 and cat.cache_bytes() == 70
    assert cat.get_tape("T1")["dead_bytes"] == 10                        # o1's tape space is now dead
    cat.delete_object("bkt", "k0")
    assert cat.stats(2)["objects"] == 4 and cat.cache_bytes() == 60
    assert cat.get_tape("T1")["dead_bytes"] == 20 and cat.get_tape("T2")["dead_bytes"] == 10

    # the counters always agree with a full scan
    n, b = cat.db.execute("SELECT COUNT(*), SUM(size) FROM objects").fetchone()
    c = cat.db.execute("SELECT SUM(size) FROM objects WHERE in_cache=1").fetchone()[0]
    assert (cat._n_objects, cat._bytes, cat._cache_bytes) == (n, b, c)


def test_stale_claims_are_released_on_restart(tmp_path):
    path = str(tmp_path / "c.sqlite")
    cat = Catalog(path)
    cat.create_bucket("bkt")
    cat.put_object("o1", "bkt", "k1", 5, "e", {}, {})
    cat.claim(["o1"])                                                    # a writer dies holding this claim
    assert cat.staged_summary(1)[0] == 0
    cat.db.close()
    assert Catalog(path).staged_summary(1)[0] == 1                       # next start: staged again


def test_writer_state_changes_do_not_override_admin(tmp_path):
    from tapegw.catalog import Catalog
    cat = Catalog(str(tmp_path / "c.sqlite"))
    cat.add_tape("T1", "new")
    cat.add_tape("T2", "new")
    cat.set_tape_state("T1", "retired")              # admin acts while a writer still finishes
    cat.promote_new_tape("T1")
    assert not cat.mark_tape_full("T1")
    assert cat.get_tape("T1")["state"] == "retired"
    cat.promote_new_tape("T2")
    assert cat.get_tape("T2")["state"] == "active"
    assert cat.mark_tape_full("T2") and cat.get_tape("T2")["state"] == "full"
    cat.close()
