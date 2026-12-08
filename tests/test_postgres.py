"""PostgreSQL catalog: byte-order keys, reconnect, counters, migration from SQLite.
Needs TAPEGW_TEST_PG (see conftest.py)."""
import os
import subprocess
import sys

import pytest

from tapegw.catalog import Catalog
from tapegw.catalog_migrate import migrate
from tapegw.db import PostgresDB

from conftest import PG, pg_admin

pytestmark = pytest.mark.skipif(not PG, reason="set TAPEGW_TEST_PG")


def test_keys_sort_in_utf8_byte_order_like_s3(pg_url):
    cat = Catalog(pg_url)
    cat.create_bucket("b")
    keys = ["a/b", "a-b", "a.b", "A", "Z", "_x", "é", "e", "\U0001F600", "a/b/c", "a0", "zé", "~"]
    for i, k in enumerate(keys):
        cat.put_object(f"id{i:02d}", "b", k, 1, "e", {}, {})
    got = [r["key"] for r in cat.list_keys("b", "", "", 100)]
    assert got == sorted(keys, key=lambda k: k.encode())
    # the listing helpers depend on this order: prefix range and "skip the rest of a prefix"
    assert [r["key"] for r in cat.list_keys("b", "a/", "", 100)] == ["a/b", "a/b/c"]
    assert [r["key"] for r in cat.list_keys("b", "", "a/" + "\U0010ffff", 100)][0] == "a0"
    cat.close()


def test_big_numbers_and_bytes_round_trip(pg_url):
    cat = Catalog(pg_url)
    cat.create_bucket("b")
    big = 17_500 * 1000**3                                 # one LTO-9 cartridge, > 2^31
    cat.put_object("x", "b", "k", big, "e", {"content-type": "a/b"}, {"m": "1"})
    o = cat.get_object("b", "k")
    assert o["size"] == big and o["headers"] == {"content-type": "a/b"} and o["meta"] == {"m": "1"}
    assert cat.stats(2)["bytes"] == big and cat.stats(2)["staged_bytes"] == big
    cat.set_bucket_attr("b", "acl", b"\x00\xffbinary")
    assert cat.get_bucket_attr("b", "acl") == b"\x00\xffbinary"
    cat.add_tape("TAPE01L9", "active")
    cat.tape_wrote("TAPE01L9", big, 7)
    assert cat.get_tape("TAPE01L9")["written_bytes"] == big
    assert cat.tape_object_count("TAPE01L9") == 0
    cat.close()


def test_counters_saved_on_clean_stop_and_recounted_after_crash(pg_url):
    cat = Catalog(pg_url)
    cat.create_bucket("b")
    for i in range(5):
        cat.put_object(f"o{i}", "b", f"k{i}", 10, "e", {}, {})
    cat.close()
    db = PostgresDB(pg_url)
    assert dict((r["name"], r["value"]) for r in db.execute("SELECT name, value FROM counters").fetchall()) == \
        {"objects": 5, "bytes": 50, "cache_bytes": 50, "clean": 1}
    db.execute("UPDATE counters SET value=999 WHERE name='objects'")   # a clean stop is trusted ...
    db.close()
    cat = Catalog(pg_url)
    assert cat.stats(1)["objects"] == 999
    cat.db.close()                                          # ... a crash (no close) is not
    cat = Catalog(pg_url)
    assert cat.stats(1)["objects"] == 5
    cat.close()


def test_reconnects_after_postgres_drops_the_connection(pg_url):
    cat = Catalog(pg_url)
    cat.create_bucket("b")
    pid = cat.db.execute("SELECT pg_backend_pid()").fetchone()[0]
    a = pg_admin()
    a.execute("SELECT pg_terminate_backend(?)", (pid,))
    a.close()
    assert cat.bucket_exists("b")                           # outside a transaction: reconnect + retry
    cat.put_object("o", "b", "k", 1, "e", {}, {})
    assert cat.get_object("b", "k")["id"] == "o"
    cat.close()


def test_failed_transaction_leaves_nothing_behind(pg_url):
    cat = Catalog(pg_url)
    cat.create_bucket("b")

    def refuse(old):
        raise ValueError("no")

    with pytest.raises(ValueError):
        cat.put_object("o", "b", "k", 1, "e", {}, {}, check=refuse)
    assert cat.get_object("b", "k") is None and cat.stats(1)["objects"] == 0
    cat.put_object("o", "b", "k", 1, "e", {}, {})          # the connection is still usable
    cat.close()


def test_migrate_sqlite_catalog_to_postgres(tmp_path, pg_url):
    src = str(tmp_path / "catalog.sqlite")
    cat = Catalog(src)
    cat.create_bucket("starfish")
    cat.create_bucket_if_absent("other", {"acl": b'{"Owner":"pilot"}'})
    cat.add_tape("TAPE01L9", "active")
    cat.add_tape("TAPE02L9", "offsite")
    cat.update_tape("TAPE02L9", location="vault 3", calibrated=1765000000.5)
    for i in range(12_345):
        cat.put_object(f"{i:032x}", "starfish", f"DigIT/bundle-{i:06d}.tar", 1000 + i, f"{i:032x}",
                       {"content-type": "application/x-tar"}, {"sf-job": str(i % 7)})
    cat.add_copies([(f"{i:032x}", "TAPE01L9", f"objects/{i}", i, 1000 + i) for i in range(0, 12_345, 3)])
    cat.set_cached(f"{5:032x}", False)
    cat.create_upload("u" * 32, "starfish", "big", {}, {})
    cat.rename_bucket("other", "renamed")
    before = cat.stats(2)
    cat.close()

    counts = migrate(src, pg_url, progress=lambda *_: None)
    assert counts["objects"] == 12_345 and counts["copies"] == 4115 and counts["tapes"] == 2

    pg = Catalog(pg_url)
    assert pg.stats(2) == before
    assert pg.get_object("starfish", "DigIT/bundle-000005.tar")["in_cache"] == 0
    assert pg.get_tape("TAPE02L9")["location"] == "vault 3"
    assert pg.get_tape("TAPE02L9")["calibrated"] == 1765000000.5
    assert pg.get_bucket_attr("renamed", "acl") == b'{"Owner":"pilot"}'
    assert [c["barcode"] for c in pg.copies_of(f"{3:032x}")] == ["TAPE01L9"]
    assert pg.get_upload("u" * 32)["key"] == "big"
    assert [r["key"] for r in pg.list_keys("starfish", "DigIT/", "", 3)] == \
        ["DigIT/bundle-000000.tar", "DigIT/bundle-000001.tar", "DigIT/bundle-000002.tar"]
    pg.close()

    with pytest.raises(RuntimeError, match="not empty"):
        migrate(src, pg_url, progress=lambda *_: None)


def test_cli_migrate_refuses_while_tapegw_runs(tmp_path, pg_url):
    import fcntl
    state = tmp_path / "state"
    state.mkdir()
    Catalog(str(state / "catalog.sqlite")).close()
    conf = tmp_path / "t.toml"
    conf.write_text(f'state_dir = "{state}"\n')
    lock = open(state / "tapegw.lock", "a+")
    fcntl.flock(lock, fcntl.LOCK_EX)
    env = dict(os.environ, TAPEGW_TEST_PG="")
    r = subprocess.run([sys.executable, "-m", "tapegw", "-c", str(conf), "catalog", "migrate", "--to", pg_url],
                       capture_output=True, text=True, env=env, cwd=os.path.dirname(os.path.dirname(__file__)))
    assert r.returncode != 0 and "running" in r.stderr
    fcntl.flock(lock, fcntl.LOCK_UN)
    r = subprocess.run([sys.executable, "-m", "tapegw", "-c", str(conf), "catalog", "migrate", "--to", pg_url],
                       capture_output=True, text=True, env=env, cwd=os.path.dirname(os.path.dirname(__file__)))
    assert r.returncode == 0, r.stderr
    assert "catalog_url" in r.stdout
