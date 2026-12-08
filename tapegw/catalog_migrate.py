"""Copy the catalog from SQLite to PostgreSQL (tapegw must be stopped).

    tapegw catalog migrate --to "postgresql://tapegw@/tapegw?host=/run/postgresql"

Copies every table in batches, checks the row counts, and stores the counters so the first
start needs no full count. The SQLite file is only brought up to the current schema; to go
back, remove catalog_url from tapegw.toml.
"""
from __future__ import annotations

import time

from .catalog import Catalog
from .db import PostgresDB, SQLiteDB

TABLES = ["buckets", "tapes", "objects", "copies", "bucket_renames", "bucket_attrs", "uploads"]
BATCH = 5000


def migrate(sqlite_path: str, pg_url: str, progress=print) -> dict:
    Catalog(sqlite_path).close()               # bring an older SQLite catalog to the current schema
    src = SQLiteDB(sqlite_path)
    # create the schema (and, on an empty database, the counters) through the normal path
    Catalog(pg_url).db.close()
    dst = PostgresDB(pg_url)
    for t in TABLES:
        n = dst.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        if n:
            raise RuntimeError(f"target table {t} is not empty ({n} rows); use an empty database")
    src_cols = {t: [c for c in _ordered_cols(src, t)] for t in TABLES}
    counts = {}
    dst.begin()
    try:
        for t in TABLES:
            cols = [c for c in src_cols[t] if c in dst.columns(t)]
            collist = ",".join(cols)
            ph = ",".join("?" * len(cols))
            total = src.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            done, t0 = 0, time.time()
            cur = src.execute(f"SELECT {collist} FROM {t}")
            while True:
                rows = cur.fetchmany(BATCH)
                if not rows:
                    break
                _insert_many(dst, f"INSERT INTO {t}({collist}) VALUES({ph})", [tuple(r) for r in rows])
                done += len(rows)
                if total > BATCH:
                    progress(f"  {t}: {done:,} / {total:,}  ({done / max(time.time() - t0, 0.001):,.0f} rows/s)")
            counts[t] = done
        dst.commit()
    except BaseException:
        dst.rollback()
        raise
    for t in TABLES:
        n = dst.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        if int(n) != counts[t]:
            raise RuntimeError(f"{t}: copied {counts[t]} rows but the target has {n}")
    dst.close()
    src.close()
    Catalog(pg_url).close()                     # counts once and saves the counters (clean start)
    return counts


def _ordered_cols(db: SQLiteDB, table: str):
    return [r["name"] for r in db.execute(f"PRAGMA table_info({table})")]


def _insert_many(dst: PostgresDB, sql: str, rows):
    """One round trip per batch: psycopg2's execute_values, or psycopg 3's executemany."""
    pg_sql = sql.replace("?", "%s")
    cur = dst.con.cursor()
    if dst.name == "psycopg2":
        from psycopg2.extras import execute_values
        head, _, _ = pg_sql.partition(" VALUES(")
        execute_values(cur, head + " VALUES %s", rows, page_size=len(rows))
    else:
        cur.executemany(pg_sql, rows)
    cur.close()
