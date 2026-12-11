"""Recall batching: many requests for tape-only data share one mount; read-ahead fills the cache."""
import threading
import time

from test_e2e import KiB, blob, eject_all, flush_and_wait, make_gw, wait_for  # noqa: F401  (fixture)


def _store(gw, bucket, keys, seed=0):
    c = gw.client
    c.request("PUT", f"/{bucket}")
    data = {k: blob(40 * KiB + i * 1000, seed + i) for i, k in enumerate(keys)}
    for k, v in data.items():
        assert c.put(bucket, k, v)[0] == 200
    flush_and_wait(gw)
    gw.cache.evict_to(0)
    eject_all(gw)
    return data


def _cached(gw, bucket, key):
    return bool(gw.catalog.get_object(bucket, key)["in_cache"])


def _get_all(gw, bucket, keys, stagger=0.0):
    out = {}

    def one(k):
        st, _, body = gw.client.get(bucket, k)
        out[k] = (st, body)

    ts = []
    for k in keys:
        t = threading.Thread(target=one, args=(k,))
        t.start()
        ts.append(t)
        time.sleep(stagger)
    for t in ts:
        t.join(60)
    return out


def test_burst_of_gets_with_two_copies_mounts_one_cartridge(make_gw):
    gw = make_gw(copies=2, recall_readahead=False, recall_gather_s=2, recall_quiet_s=0.5)
    keys = [f"restore/dir/f{i}" for i in range(8)]
    data = _store(gw, "sfa", keys)
    loads = gw.changer.loads
    got = _get_all(gw, "sfa", keys, stagger=0.05)
    assert all(got[k] == (200, data[k]) for k in keys)
    assert gw.changer.loads - loads == 1, "all requests in one batch on one cartridge"


def test_requests_arriving_over_time_are_gathered(make_gw):
    gw = make_gw(recall_readahead=False, recall_gather_s=3, recall_quiet_s=1)
    keys = [f"a/f{i}" for i in range(4)]
    data = _store(gw, "sfb", keys)
    loads = gw.changer.loads
    got = _get_all(gw, "sfb", keys, stagger=0.4)        # one request every 0.4 s, quiet window 1 s
    assert all(got[k] == (200, data[k]) for k in keys)
    assert gw.changer.loads - loads == 1
    assert gw.recaller.stats["batches"] >= 1


def test_readahead_reads_the_folder_for_a_client_that_asks_one_file_at_a_time(make_gw):
    gw = make_gw()
    keys = [f"proj/run1/f{i}" for i in range(5)] + ["proj/run1/sub/g0", "other/h0"]
    data = _store(gw, "sfc", keys)
    st, _, body = gw.client.get("sfc", "proj/run1/f0")
    assert st == 200 and body == data["proj/run1/f0"]
    wait_for(lambda: gw.recaller.readahead_count() == 0 and gw.recaller.pending_count() == 0,
             msg="read-ahead to finish")
    assert all(_cached(gw, "sfc", k) for k in keys if k.startswith("proj/run1/")), "folder and subfolders read"
    assert not _cached(gw, "sfc", "other/h0"), "other folders are left on tape"
    loads = gw.changer.loads
    for k in keys[1:6]:                                  # the client's next GETs come from the disk cache
        st, _, body = gw.client.get("sfc", k)
        assert st == 200 and body == data[k]
    assert gw.changer.loads == loads
    assert gw.recaller.stats["readahead_queued"] == 5


def test_readahead_off(make_gw):
    gw = make_gw(recall_readahead=False)
    keys = [f"p/f{i}" for i in range(3)]
    _store(gw, "sfd", keys)
    assert gw.client.get("sfd", "p/f0")[0] == 200
    time.sleep(0.5)
    assert not _cached(gw, "sfd", "p/f1")


def test_readahead_respects_the_byte_limit(make_gw):
    gw = make_gw(recall_readahead_max_bytes=100 * KiB)
    keys = [f"q/f{i}" for i in range(6)]                 # ~40 KiB each: two fit in the limit
    _store(gw, "sfe", keys)
    assert gw.client.get("sfe", "q/f0")[0] == 200
    wait_for(lambda: gw.recaller.readahead_count() == 0, msg="read-ahead to finish")
    assert sum(_cached(gw, "sfe", k) for k in keys[1:]) == 2


def test_client_request_takes_over_a_readahead_request(make_gw):
    gw = make_gw(fake_mount_delay_s=0.5)
    keys = [f"r/f{i}" for i in range(4)]
    data = _store(gw, "sff", keys)
    got = _get_all(gw, "sff", ["r/f0", "r/f3"], stagger=0.1)   # f3 is read ahead after f0's GET
    assert got["r/f0"] == (200, data["r/f0"]) and got["r/f3"] == (200, data["r/f3"])


def test_gathered_batch_is_read_in_tape_order(make_gw):
    gw = make_gw(recall_readahead=False, recall_gather_s=2, recall_quiet_s=0.5)
    keys = [f"s/f{i}" for i in range(6)]
    data = _store(gw, "sfg", keys)
    order = []
    orig = gw.recaller._copy_one

    def spy(lease, r):
        order.append(r.seq)
        return orig(lease, r)

    gw.recaller._copy_one = spy
    got = _get_all(gw, "sfg", list(reversed(keys)), stagger=0.05)   # asked last file first
    assert all(got[k] == (200, data[k]) for k in keys)
    assert order == sorted(order), order


def test_the_cartridge_that_serves_most_requests_is_mounted(make_gw):
    """x0 is on (A, B), y0..y4 on (C, B): mounting B serves all six with one mount."""
    gw = make_gw(copies=2, recall_readahead=False, recall_gather_s=2, recall_quiet_s=0.5)
    c = gw.client
    c.request("PUT", "/sfh")
    data = {"x/x0": blob(40 * KiB, 1)}
    c.put("sfh", "x/x0", data["x/x0"])
    flush_and_wait(gw)
    sets = gw.catalog.tape_sets()
    first = [cp["barcode"] for cp in gw.catalog.copies_of(gw.catalog.get_object("sfh", "x/x0")["id"])]
    a = next(b for b in first if sets[b] == 1)
    gw.catalog.set_tape_state(a, "full")                # copy 1 of the next batch goes to the blank cartridge
    for i in range(5):
        data[f"y/y{i}"] = blob(40 * KiB, 10 + i)
        c.put("sfh", f"y/y{i}", data[f"y/y{i}"])
    flush_and_wait(gw)
    shared = set(first) & {cp["barcode"] for cp in gw.catalog.copies_of(gw.catalog.get_object("sfh", "y/y0")["id"])}
    assert len(shared) == 1
    gw.cache.evict_to(0)
    eject_all(gw)
    loads = gw.changer.loads
    got = _get_all(gw, "sfh", list(data), stagger=0.05)
    assert all(got[k] == (200, data[k]) for k in data)
    assert gw.changer.loads - loads == 1, "one cartridge (the shared copy) serves all"
