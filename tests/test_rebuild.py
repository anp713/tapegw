"""`tapegw catalog rebuild`: a catalog rebuilt from the cartridge manifests matches the original."""
import os
import shutil

import pytest

from tapegw.catalog import Catalog
from tapegw.catalog_rebuild import library_inventory, rebuild, scan_dir, scan_library
from test_e2e import KiB, blob, eject_all, flush_and_wait, make_gw  # noqa: F401  (fixture)


def _target(gw, tmp_path, name):
    if gw.cfg.catalog_url:                                  # suite runs against PostgreSQL
        from conftest import fresh_pg_db
        return fresh_pg_db(str(tmp_path / name))
    return str(tmp_path / f"{name}.sqlite")


def _snapshot(cat):
    objs = cat._all("SELECT id, bucket, key, size, etag, headers, meta, ncopies FROM objects ORDER BY id")
    cps = cat._all("SELECT obj_id, barcode, path, seq FROM copies ORDER BY obj_id, barcode")
    tapes = cat._all("SELECT barcode, written_bytes, dead_bytes, next_seq FROM tapes "
                     "WHERE written_bytes > 0 ORDER BY barcode")
    return objs, cps, tapes


def _prepare(gw):
    c = gw.client
    c.request("PUT", "/arch")
    for i in range(6):
        c.put("arch", f"dir/f{i}", blob(40 * KiB, i))
    c.put("arch", "replaced", blob(10 * KiB, 50))
    flush_and_wait(gw)
    c.put("arch", "replaced", blob(12 * KiB, 51))             # newer version in a later batch
    c.put("arch", "late", blob(5 * KiB, 52))
    flush_and_wait(gw)
    gw.cache.evict_to(0)
    eject_all(gw)


def test_rebuild_from_library_matches_original(make_gw, tmp_path):
    gw = make_gw(copies=2, barcode_regex=r"L9$")
    _prepare(gw)
    before = _snapshot(gw.catalog)
    cfg = gw.cfg
    save = str(tmp_path / "saved")
    scans = scan_library(cfg, None, save, progress=lambda s: None)
    assert {bc for bc, s in scans.items() if s.manifests} == {r["barcode"] for r in before[2]}
    target = _target(gw, tmp_path, "rebuilt")
    res = rebuild(cfg, target, scans, {}, library_inventory(cfg), progress=lambda s: None)
    assert res.objects == 8 and res.superseded == 1 and res.single_copy == 0
    cat = Catalog(target)
    try:
        objs, cps, tapes = _snapshot(cat)
        assert objs == before[0] and cps == before[1]
        assert tapes == before[2]                             # written, dead (old 'replaced'), next_seq
        assert cat.get_object("arch", "replaced")["size"] == 12 * KiB
        assert cat.stats(2)["objects"] == 8
    finally:
        cat.close()
    # the saved copies are enough for a second rebuild without the library
    scans2 = scan_dir(save)
    target2 = _target(gw, tmp_path, "fromdir")
    res2 = rebuild(cfg, target2, scans2, {"arch": "archive"}, None, progress=lambda s: None)
    assert res2.objects == 8 and res2.buckets == ["archive"]


def test_rebuild_brings_back_deleted_objects_and_refuses_nonempty_target(make_gw, tmp_path):
    gw = make_gw(barcode_regex=r"L9$")
    c = gw.client
    c.request("PUT", "/gone")
    c.put("gone", "a", blob(8 * KiB, 1))
    c.put("gone", "b", blob(8 * KiB, 2))
    flush_and_wait(gw)
    c.request("DELETE", "/gone/a")
    eject_all(gw)
    scans = scan_library(gw.cfg, None, None, progress=lambda s: None)
    target = _target(gw, tmp_path, "t")
    res = rebuild(gw.cfg, target, scans, {}, None, progress=lambda s: None)
    assert res.objects == 2                                   # the deletion is not on tape
    with pytest.raises(SystemExit):
        rebuild(gw.cfg, target, scans, {}, None, progress=lambda s: None)


def test_dry_run_writes_nothing(make_gw, tmp_path):
    gw = make_gw(barcode_regex=r"L9$")
    gw.client.request("PUT", "/dry")
    gw.client.put("dry", "x", blob(4 * KiB, 3))
    flush_and_wait(gw)
    eject_all(gw)
    scans = scan_library(gw.cfg, None, None, progress=lambda s: None)
    target = str(tmp_path / "dry.sqlite")
    res = rebuild(gw.cfg, target, scans, {}, None, dry_run=True, progress=lambda s: None)
    assert res.objects == 1 and not os.path.exists(target)
