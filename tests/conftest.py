"""Run the whole test suite against PostgreSQL instead of SQLite:

    TAPEGW_TEST_PG="postgresql://postgres@/postgres?host=/tmp&port=55432" python3 -m pytest -q tests/

Every gateway a test creates gets a fresh database. Tests that open an SQLite file by path
(test_catalog.py) still use SQLite.
"""
import hashlib
import os

import pytest

PG = os.environ.get("TAPEGW_TEST_PG", "")


def pg_admin():
    from tapegw.db import PostgresDB
    return PostgresDB(PG)


def fresh_pg_db(tag: str) -> str:
    name = "tgw_" + hashlib.md5(tag.encode()).hexdigest()[:16]
    a = pg_admin()
    a.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    a.execute(f"CREATE DATABASE {name} ENCODING 'UTF8' TEMPLATE template0")
    a.close()
    base, _, query = PG.partition("?")
    return base.rsplit("/", 1)[0] + "/" + name + ("?" + query if query else "")


if PG:
    from tapegw import config as _config

    _orig = _config.Config.__post_init__

    def _post_init(self):
        _orig(self)
        if not self.catalog_url:
            self.catalog_url = fresh_pg_db(self.state_dir)

    _config.Config.__post_init__ = _post_init


@pytest.fixture
def pg_url(tmp_path):
    if not PG:
        pytest.skip("set TAPEGW_TEST_PG")
    return fresh_pg_db(str(tmp_path) + "/pg")
