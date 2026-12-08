"""Cartridge maintenance: prepare, verify (+repair), recopy + reformat, offsite export/import, retire."""
import os

from test_e2e import (KiB, MiB, _admin_req, blob, eject_all, flush_and_wait, make_gw, wait_for)  # noqa: F401


def maint(gw, action, barcode, **opts):
    q = "&".join([f"action={action}", f"barcode={barcode}"] + [f"{k}={v}" for k, v in opts.items()])
    st, r = _admin_req(gw, "POST", f"/maint?{q}")
    return st, r


def wait_job(gw, job_id, timeout=60):
    wait_for(lambda: _admin_req(gw, "GET", f"/maint?job={job_id}")[1]["state"] in ("done", "failed"),
             timeout=timeout, msg=f"job {job_id}")
    return _admin_req(gw, "GET", f"/maint?job={job_id}")[1]


def fill(gw, bucket, n=4, size=200 * KiB, seed=0):
    c = gw.client
    c.request("PUT", f"/{bucket}")
    data = {f"o{i}": blob(size, seed + i) for i in range(n)}
    for k, v in data.items():
        c.put(bucket, k, v)
    flush_and_wait(gw, timeout=60)
    return data


def tapes_of(gw, bucket, key):
    return sorted(c["barcode"] for c in gw.catalog.copies_of(gw.catalog.get_object(bucket, key)["id"]))


def test_prepare_formats_ahead_so_writes_do_not_format(make_gw):
    gw = make_gw(copies=2, batch_min_bytes=100 * KiB)
    st, j = maint(gw, "prepare", "TAPE01L9")
    assert st == 202, j
    j = wait_job(gw, j["id"])
    assert j["state"] == "done", j
    assert gw.catalog.get_tape("TAPE01L9")["state"] == "active"
    assert gw.catalog.get_tape("TAPE01L9")["calibrated"]
    assert gw.ltfs.formats == ["TAPE01L9"]
    assert gw.changer.drives == {0: None, 1: None}                  # unloaded afterwards
    st, j = maint(gw, "prepare", "TAPE01L9")                       # only blank cartridges
    assert st == 400 and "already formatted" in j["error"]
    fill(gw, "prep")
    assert gw.ltfs.formats.count("TAPE01L9") == 1                  # not formatted a second time


def test_verify_finds_damage_and_repairs_from_the_other_copy(make_gw):
    gw = make_gw(copies=2, batch_min_bytes=100 * KiB)
    data = fill(gw, "ver")
    eject_all(gw)
    bad_tape = tapes_of(gw, "ver", "o1")[0]
    obj = gw.catalog.get_object("ver", "o1")
    path = os.path.join(gw.ltfs.root, bad_tape, gw.catalog.copies_of(obj["id"])[0]["path"]
                        if gw.catalog.copies_of(obj["id"])[0]["barcode"] == bad_tape
                        else gw.catalog.copies_of(obj["id"])[1]["path"])
    with open(path, "r+b") as f:                                    # flip bytes on "tape"
        f.seek(1000)
        f.write(b"\x00" * 64)
    gw.cache.evict_to(0)
    st, j = maint(gw, "verify", bad_tape)
    j = wait_job(gw, j["id"])
    assert j["state"] == "failed" and j["progress"]["bad"] == 1 and "checksum" in j["errors"][0], j
    assert "1 bad" in gw.catalog.get_tape(bad_tape)["verify_result"]
    st, j = maint(gw, "verify", bad_tape, repair=1)
    j = wait_job(gw, j["id"])
    assert j["progress"]["repaired"] == 1 and j["state"] == "done", (j["message"], j["errors"], j["progress"])
    flush_and_wait(gw, timeout=60)
    assert len(tapes_of(gw, "ver", "o1")) == 2                       # copied again
    gw.cache.evict_to(0)
    assert all(gw.client.get("ver", k)[2] == v for k, v in data.items())


def test_recopy_empties_a_tape_and_reformat_reuses_it(make_gw):
    gw = make_gw(copies=2, batch_min_bytes=100 * KiB, n_drives=2,
                 fake_tapes=["TAPE01L9", "TAPE02L9", "TAPE03L9", "TAPE04L9"])
    data = fill(gw, "rec")
    eject_all(gw)
    gw.cache.evict_to(0)
    victim = tapes_of(gw, "rec", "o0")[0]
    st, j = maint(gw, "reformat", victim, confirm=1)
    assert st == 409 and "recopy first" in j["error"]               # still holds objects
    st, j = maint(gw, "recopy", victim)
    j = wait_job(gw, j["id"], timeout=120)
    assert j["state"] == "done", j
    assert gw.catalog.tape_object_count(victim) == 0
    assert gw.catalog.get_tape(victim)["state"] == "retired"
    for k in data:
        bcs = tapes_of(gw, "rec", k)
        assert len(bcs) == 2 and victim not in bcs, (k, bcs)
    st, j = maint(gw, "reformat", victim, confirm=1)
    j = wait_job(gw, j["id"])
    assert j["state"] == "done", j
    t = gw.catalog.get_tape(victim)
    assert t["state"] == "active" and t["written_bytes"] == 0 and t["dead_bytes"] == 0
    assert gw.ltfs.reformats == [victim]
    gw.cache.evict_to(0)
    assert all(gw.client.get("rec", k)[2] == v for k, v in data.items())


def test_offsite_export_keeps_one_copy_onsite_and_import_brings_it_back(make_gw):
    gw = make_gw(copies=2, batch_min_bytes=100 * KiB, fake_ie_slots=2)
    data = fill(gw, "off")
    eject_all(gw)
    gw.cache.evict_to(0)
    a, b = tapes_of(gw, "off", "o0")
    st, r = _admin_req(gw, "GET", "/maint/offsite-candidates")
    assert {t["barcode"] for t in r["tapes"] if t["safe"]} == {a, b}
    st, j = maint(gw, "export", a, location="Vault%20B")
    assert st == 202 and j["state"] == "done" and "I/E slot" in j["message"], j
    assert gw.catalog.get_tape(a)["state"] == "offsite" and gw.catalog.get_tape(a)["location"] == "Vault B"
    st, j = maint(gw, "export", b)                                   # would leave no onsite copy
    assert st == 409 and "no other copy" in j["error"], j
    gw.changer.take_from_ie(a)                                       # operator takes it to the vault
    gw.library.refresh()
    n_loads = len(gw.changer.load_log)
    assert all(gw.client.get("off", k)[2] == v for k, v in data.items())   # read from the onsite copy
    assert a not in [bc for bc, _ in gw.changer.load_log[n_loads:]]        # the offsite tape was never asked for
    fill(gw, "off2", seed=50)                                        # writes avoid the offsite tape
    assert all(a not in tapes_of(gw, "off2", f"o{i}") for i in range(4))
    gw.changer.put_into_ie(a)                                        # back from the vault
    st, j = maint(gw, "import", a)
    assert st == 202 and j["state"] == "done", j
    t = gw.catalog.get_tape(a)
    assert t["state"] in ("active", "full") and t["location"] is None
    assert gw.library.is_present(a)


def test_offsite_only_copy_gives_a_clear_error(make_gw):
    gw = make_gw(copies=2, batch_min_bytes=100 * KiB, fake_ie_slots=2)
    fill(gw, "off3", n=1)
    eject_all(gw)
    gw.cache.evict_to(0)
    a, b = tapes_of(gw, "off3", "o0")
    assert maint(gw, "export", a)[0] == 202
    assert maint(gw, "export", b, force=1)[0] == 202
    st, hdrs, body = gw.client.request("GET", "/off3/o0")
    assert st == 503 and b"offsite" in body, (st, body)


def test_retire_stops_writes_and_reactivate_undoes_it(make_gw):
    gw = make_gw(copies=1, batch_min_bytes=100 * KiB)
    for bc in ("TAPE01L9", "TAPE02L9"):
        st, j = maint(gw, "retire", bc)
        assert st == 202 and j["state"] == "done", j
    fill(gw, "ret", n=2)                                              # only TAPE03 is usable
    for k in ("o0", "o1"):
        assert tapes_of(gw, "ret", k) == ["TAPE03L9"]                # never the retired ones
    st, j = maint(gw, "reactivate", "TAPE01L9")
    assert j["state"] == "done" and gw.catalog.get_tape("TAPE01L9")["state"] == "new"


def test_maintenance_on_ui_port_needs_permission(make_gw):
    import threading
    from tapegw.s3server import UIHandler, _Server, _bind
    gw = make_gw(copies=1)
    ui = _Server(_bind("127.0.0.1:0"), UIHandler)
    ui.gw = gw
    threading.Thread(target=ui.serve_forever, daemon=True).start()
    port = ui.server_address[1]
    try:
        assert _admin_req(gw, "GET", "/maint", port)[1]["allowed"] is False
        assert _admin_req(gw, "GET", "/maint/offsite-candidates", port)[0] == 200
        assert _admin_req(gw, "POST", "/maint?action=retire&barcode=TAPE01L9", port)[0] == 403
        gw.cfg.ui_allow_maintenance = True
        assert _admin_req(gw, "GET", "/maint", port)[1]["allowed"] is True
        st, j = _admin_req(gw, "POST", "/maint?action=retire&barcode=TAPE01L9", port)
        assert st == 202 and j["state"] == "done"
        assert _admin_req(gw, "POST", "/flush", port)[0] == 403              # everything else stays read-only
    finally:
        ui.shutdown()
