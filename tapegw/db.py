"""Database connections for the catalog: SQLite (default) or PostgreSQL.

The catalog writes its SQL once, with `?` placeholders and the syntax both databases share
(INSERT ... ON CONFLICT, CAST, COALESCE). This module hides the rest:
  * placeholders (`?` for SQLite, `%s` for the PostgreSQL drivers),
  * rows that work both as row["name"] and row[0],
  * the schema (types, byte-order collation for keys),
  * transactions and reconnecting after a PostgreSQL restart.

PostgreSQL driver: psycopg2 (Rocky 9: dnf install python3.11-psycopg2) or psycopg 3.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from typing import List, Optional

log = logging.getLogger("tapegw.db")

# ---------------------------------------------------------------------------------- schema
# One description, rendered per dialect. Text that is compared or sorted as an S3 key (bucket,
# key, names) gets byte order ("C" collation): S3 lists keys in UTF-8 byte order, and the
# listing code relies on it.
TABLES = [
    ("buckets", ["name KEY PRIMARY KEY", "created REAL NOT NULL"]),
    ("objects", ["id TEXT PRIMARY KEY", "bucket KEY NOT NULL", "key KEY NOT NULL", "size INT NOT NULL",
                 "etag TEXT NOT NULL", "mtime REAL NOT NULL", "headers TEXT NOT NULL DEFAULT '{}'",
                 "meta TEXT NOT NULL DEFAULT '{}'", "in_cache INT NOT NULL DEFAULT 1", "last_access REAL NOT NULL",
                 "ncopies INT NOT NULL DEFAULT 0", "claim INT NOT NULL DEFAULT 0", "UNIQUE(bucket, key)"]),
    ("copies", ["obj_id TEXT NOT NULL REFERENCES objects(id) ON DELETE CASCADE", "barcode TEXT NOT NULL",
                "path TEXT NOT NULL", "seq INT NOT NULL", "PRIMARY KEY(obj_id, barcode)"]),
    ("tapes", ["barcode TEXT PRIMARY KEY", "state TEXT NOT NULL", "written_bytes INT NOT NULL DEFAULT 0",
               "dead_bytes INT NOT NULL DEFAULT 0", "next_seq INT NOT NULL DEFAULT 1",
               "last_used REAL NOT NULL DEFAULT 0", "note TEXT"]),
    ("bucket_renames", ["old KEY NOT NULL", "new KEY NOT NULL", "at REAL NOT NULL"]),
    ("bucket_attrs", ["bucket KEY NOT NULL", "name TEXT NOT NULL", "value BLOB NOT NULL",
                      "PRIMARY KEY(bucket, name)"]),
    ("uploads", ["upload_id TEXT PRIMARY KEY", "bucket KEY NOT NULL", "key KEY NOT NULL", "created REAL NOT NULL",
                 "headers TEXT NOT NULL DEFAULT '{}'", "meta TEXT NOT NULL DEFAULT '{}'"]),
    ("counters", ["name TEXT PRIMARY KEY", "value INT NOT NULL"]),
]

INDEXES = [
    "CREATE INDEX IF NOT EXISTS objects_cache ON objects(in_cache, last_access)",
    "CREATE INDEX IF NOT EXISTS objects_staged ON objects(in_cache, ncopies, claim, mtime, size)",
    "CREATE INDEX IF NOT EXISTS copies_tape ON copies(barcode, seq)",
]

TYPES = {
    "sqlite": {"KEY": "TEXT", "TEXT": "TEXT", "INT": "INTEGER", "REAL": "REAL", "BLOB": "BLOB"},
    "postgresql": {"KEY": 'TEXT COLLATE "C"', "TEXT": "TEXT", "INT": "BIGINT", "REAL": "DOUBLE PRECISION",
                   "BLOB": "BYTEA"},
}


def render_type(dialect: str, decl: str) -> str:
    words = decl.split(" ", 1)
    t = TYPES[dialect].get(words[0])
    return decl if t is None else t + ("" if len(words) == 1 else " " + words[1])


def render_tables(dialect: str) -> List[str]:
    out = []
    for name, cols in TABLES:
        parts = []
        for c in cols:
            if c.startswith(("UNIQUE", "PRIMARY KEY")):
                parts.append(c)
            else:
                col, decl = c.split(" ", 1)
                parts.append(f"{col} {render_type(dialect, decl)}")
        out.append(f"CREATE TABLE IF NOT EXISTS {name}({', '.join(parts)})")
    return out


# ---------------------------------------------------------------------------------- rows
class Row(dict):
    """dict that also answers row[0], row[1], ... in column order (like sqlite3.Row)."""
    __slots__ = ("_order",)

    def __getitem__(self, k):
        if isinstance(k, int):
            return dict.__getitem__(self, self._order[k])
        return dict.__getitem__(self, k)


class _PGCursor:
    def __init__(self, cur):
        self.cur = cur
        self.rowcount = cur.rowcount
        self._names = [d[0] for d in cur.description] if cur.description else None

    def _row(self, t):
        if t is None:
            return None
        r = Row(zip(self._names, (bytes(v) if isinstance(v, memoryview) else v for v in t)))
        r._order = self._names
        return r

    def fetchone(self):
        return self._row(self.cur.fetchone()) if self._names else None

    def fetchall(self):
        return [self._row(t) for t in self.cur.fetchall()] if self._names else []

    def __iter__(self):
        return iter(self.fetchall())


# ---------------------------------------------------------------------------------- connections
class SQLiteDB:
    dialect = "sqlite"

    def __init__(self, path: str):
        self.path = path
        self.con = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.con.row_factory = sqlite3.Row
        for p in ("PRAGMA journal_mode=WAL", "PRAGMA synchronous=NORMAL", "PRAGMA foreign_keys=ON"):
            self.con.execute(p)

    def describe(self) -> str:
        return f"sqlite:{self.path}"

    def execute(self, sql: str, params=()):
        return self.con.execute(sql, params)

    def executemany(self, sql: str, rows):
        self.con.executemany(sql, rows)

    def begin(self):
        self.con.execute("BEGIN IMMEDIATE")

    def commit(self):
        self.con.execute("COMMIT")

    def rollback(self):
        self.con.execute("ROLLBACK")

    def columns(self, table: str) -> set:
        return {r["name"] for r in self.con.execute(f"PRAGMA table_info({table})")}

    def close(self):
        self.con.close()


def _pg_driver():
    try:
        import psycopg2                                    # Rocky 9: python3.11-psycopg2
        return "psycopg2", psycopg2
    except ImportError:
        pass
    try:
        import psycopg                                     # psycopg 3
        return "psycopg", psycopg
    except ImportError:
        raise RuntimeError("PostgreSQL catalog needs a driver: dnf install python3.11-psycopg2")


class PostgresDB:
    dialect = "postgresql"

    def __init__(self, url: str):
        self.url = url
        self.name, self.mod = _pg_driver()
        self.in_tx = False
        self._connect()

    def describe(self) -> str:
        # never log the password
        u = self.url
        if "@" in u and ":" in u.split("@", 1)[0].split("//", 1)[-1]:
            scheme, rest = u.split("//", 1)
            user = rest.split("@", 1)[0].split(":", 1)[0]
            u = f"{scheme}//{user}:***@{rest.split('@', 1)[1]}"
        return u

    def _connect(self):
        if self.name == "psycopg2":
            self.con = self.mod.connect(self.url)
        else:
            self.con = self.mod.connect(self.url)
        self.con.autocommit = True                         # transactions are explicit (begin/commit)
        cur = self.con.cursor()
        cur.execute("SET synchronous_commit = on")
        cur.close()

    def _errors(self):
        return (self.mod.OperationalError, self.mod.InterfaceError)

    def execute(self, sql: str, params=()):
        sql = sql.replace("%", "%%").replace("?", "%s")
        for attempt in (1, 2):
            try:
                cur = self.con.cursor()
                cur.execute(sql, tuple(params))
                return _PGCursor(cur)
            except self._errors() as e:
                # the server restarted or the connection dropped: outside a transaction it is
                # safe to reconnect and run the statement again; inside one it is not
                if self.in_tx or attempt == 2:
                    raise
                log.warning("PostgreSQL connection lost (%s); reconnecting", e)
                self._reconnect()

    def executemany(self, sql: str, rows):
        """Bulk insert inside an explicit transaction (no reconnect: the caller's transaction is open)."""
        sql = sql.replace("%", "%%").replace("?", "%s")
        cur = self.con.cursor()
        try:
            if self.name == "psycopg2":
                from psycopg2.extras import execute_batch
                execute_batch(cur, sql, [tuple(r) for r in rows], page_size=1000)
            else:
                cur.executemany(sql, [tuple(r) for r in rows])
        finally:
            cur.close()

    def _reconnect(self):
        try:
            self.con.close()
        except Exception:                                  # noqa: BLE001
            pass
        for i in range(30):
            try:
                self._connect()
                return
            except self._errors():
                time.sleep(min(2 ** i, 10))
        self._connect()

    def begin(self):
        self.in_tx = True
        try:
            self.execute("BEGIN")
        except BaseException:
            self.in_tx = False
            raise

    def commit(self):
        try:
            self.execute("COMMIT")
        finally:
            self.in_tx = False

    def rollback(self):
        try:
            self.execute("ROLLBACK")
        except self._errors():
            pass                                           # connection gone: the server rolled back
        finally:
            self.in_tx = False

    def columns(self, table: str) -> set:
        return {r["column_name"] for r in self.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name=? AND table_schema=current_schema()",
            (table,)).fetchall()}

    def close(self):
        self.con.close()


def open_db(cfg_path_or_url: str):
    if cfg_path_or_url.startswith(("postgresql://", "postgres://")):
        return PostgresDB(cfg_path_or_url)
    return SQLiteDB(cfg_path_or_url)
