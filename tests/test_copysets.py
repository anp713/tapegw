"""Copy sets: copy 1 and copy 2 of the data always land on separate groups of cartridges."""
from test_e2e import KiB, blob, eject_all, flush_and_wait, make_gw  # noqa: F401  (fixture)


def _check(gw, bucket):
    sets = gw.catalog.tape_sets()
    objs = gw.catalog._all("SELECT id FROM objects WHERE bucket=?", (bucket,))
    assert objs
    for o in objs:
        got = sorted(sets[c["barcode"]] for c in gw.catalog.copies_of(o["id"]))
        assert got == [1, 2], got
    return sets


def _run(gw):
    c = gw.client
    c.request("PUT", "/csets")
    for i in range(5):
        c.put("csets", f"a{i}", blob(30 * KiB, i))
    flush_and_wait(gw)
    sets = _check(gw, "csets")
    used = {b: s for b, s in sets.items() if s}
    assert sorted(used.values()) == [1, 2]
    for i in range(5):
        c.put("csets", f"b{i}", blob(30 * KiB, 10 + i))
    flush_and_wait(gw)
    sets2 = _check(gw, "csets")
    assert {b: s for b, s in sets2.items() if s} == used      # the same pair keeps being filled
    return used


def test_copy_sets_sequential(make_gw):
    gw = make_gw(copies=2, copy_mode="sequential")
    _run(gw)


def test_copy_sets_parallel(make_gw):
    gw = make_gw(copies=2, copy_mode="parallel", max_writers=2)
    _run(gw)


def test_full_set1_tape_spills_to_blank_not_to_set2(make_gw):
    gw = make_gw(copies=2, copy_mode="sequential", fake_tapes=["T1L9", "T2L9", "T3L9", "T4L9"],
                 fake_tape_capacity=200 * KiB, tape_capacity_bytes=200 * KiB, tape_full_threshold_bytes=20 * KiB)
    c = gw.client
    c.request("PUT", "/spill")
    for i in range(8):
        c.put("spill", f"k{i}", blob(40 * KiB, 20 + i))
    flush_and_wait(gw, timeout=40)
    sets = _check(gw, "spill")
    assert set(v for v in sets.values() if v) == {1, 2}
    assert sum(1 for v in sets.values() if v) >= 3


def test_existing_cartridges_get_sets_and_manual_change(make_gw):
    gw = make_gw(copies=2, copy_mode="sequential")
    c = gw.client
    c.request("PUT", "/old")
    c.put("old", "x", blob(10 * KiB, 1))
    flush_and_wait(gw)
    with gw.catalog.tx() as db:                     # pretend the catalog predates copy sets
        db.execute("UPDATE tapes SET copy_set=NULL")
    done = gw.catalog.assign_copy_sets(2)
    assert sorted(done.values()) == [1, 2]
    _check(gw, "old")
    import json
    import urllib.request
    def post(path, **q):
        from urllib.parse import urlencode
        req = urllib.request.Request(f"http://127.0.0.1:{gw.admin_port}{path}?{urlencode(q)}", method="POST", data=b"")
        try:
            return json.load(urllib.request.urlopen(req))
        except urllib.error.HTTPError as e:
            return json.load(e)
    bc = sorted(done)[0]
    assert "error" in post("/tapes/copyset", barcode=bc, set="2")           # holds objects
    blank = [t["barcode"] for t in gw.catalog.list_tapes() if not t["written_bytes"]][0]
    assert post("/tapes/copyset", barcode=blank, set="2")["copy_set"] == 2
    assert gw.catalog.tape_sets()[blank] == 2
