"""Exercise MtxChanger and ScriptChanger against stand-in executables (no hardware)."""
import json
import os
import stat
import sys

import pytest

from tapegw.config import Config
from tapegw.drivers import DriverError, MtxChanger, ScriptChanger

FAKE_MTX = r'''#!{py}
import json, sys
state_file = "{state}"
st = json.load(open(state_file))
args = sys.argv[1:]
assert args[0] == "-f" and args[1] == "/dev/fake-changer", args
cmd = args[2]
if cmd == "status":
    print("  Storage Changer /dev/fake-changer:2 Drives, 6 Slots ( 1 Import/Export )")
    for i in ("0", "1"):
        d = st["drives"].get(i)
        if d:
            print(f"Data Transfer Element {{i}}:Full (Storage Element {{d['slot']}} Loaded):VolumeTag = {{d['tag']}}")
        else:
            print(f"Data Transfer Element {{i}}:Empty")
    for s in range(1, 6):
        tag = st["slots"].get(str(s))
        print(f"      Storage Element {{s}}:Full :VolumeTag={{tag}}" if tag else f"      Storage Element {{s}}:Empty")
    print("      Storage Element 6 IMPORT/EXPORT:Empty")
elif cmd == "load":
    slot, drive = args[3], args[4]
    if st["drives"].get(drive):
        sys.exit("drive full")
    st["drives"][drive] = {{"slot": int(slot), "tag": st["slots"].pop(slot)}}
elif cmd == "unload":
    slot, drive = args[3], args[4]
    d = st["drives"].pop(drive)
    st["slots"][slot] = d["tag"]
json.dump(st, open(state_file, "w"))
'''

FAKE_SCRIPT = r'''#!{py}
import json, sys
state_file = "{state}"
st = json.load(open(state_file))
cmd, args = sys.argv[1], sys.argv[2:]
if cmd == "inventory":
    out = {{"slots": {{t: int(s) for s, t in st["slots"].items()}},
            "drives": {{"0": st["drives"].get("0", {{}}).get("tag"), "1": st["drives"].get("1", {{}}).get("tag")}},
            "drive_source": {{k: v["slot"] for k, v in st["drives"].items()}}}}
    print(json.dumps(out)); sys.exit(0)
if cmd == "load":
    tag, drive = args
    slot = [s for s, t in st["slots"].items() if t == tag][0]
    st["slots"].pop(slot)
    st["drives"][drive] = {{"slot": int(slot), "tag": tag}}
elif cmd == "unload":
    d = st["drives"].pop(args[0])
    st["slots"][str(d["slot"])] = d["tag"]
else:
    sys.exit("unknown command")
json.dump(st, open(state_file, "w"))
'''


def _write_exec(path, text):
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.fixture
def lib_state(tmp_path):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"slots": {"1": "000001L9", "2": "000002L9", "4": "000004L9"}, "drives": {}}))
    return state


def test_mtx_changer_roundtrip(tmp_path, lib_state):
    mtx = tmp_path / "mtx"
    _write_exec(mtx, FAKE_MTX.format(py=sys.executable, state=lib_state))
    ch = MtxChanger(Config(changer_device="/dev/fake-changer", mtx_cmd=str(mtx)))
    inv = ch.inventory()
    assert inv.slots == {"000001L9": 1, "000002L9": 2, "000004L9": 4} and inv.drives == {0: None, 1: None}
    ch.load("000002L9", 1, inv.slots["000002L9"])
    inv = ch.inventory()
    assert inv.drives == {0: None, 1: "000002L9"} and inv.drive_source == {1: 2} and "000002L9" not in inv.slots
    with pytest.raises(DriverError):
        ch.load("000001L9", 1, 1)                      # drive occupied -> mtx fails -> DriverError
    ch.unload(1, "000002L9", None)                     # no slot hint: goes back to its source slot
    inv = ch.inventory()
    assert inv.slots["000002L9"] == 2 and inv.drives == {0: None, 1: None}


def test_script_changer_roundtrip(tmp_path, lib_state):
    script = tmp_path / "changer.py"
    _write_exec(script, FAKE_SCRIPT.format(py=sys.executable, state=lib_state))
    ch = ScriptChanger(Config(changer_script=str(script)))
    inv = ch.inventory()
    assert inv.slots["000004L9"] == 4
    ch.load("000004L9", 0, None)
    inv = ch.inventory()
    assert inv.drives[0] == "000004L9" and inv.drive_source[0] == 4
    ch.unload(0, "000004L9", 4)
    assert ch.inventory().drives[0] is None
    with pytest.raises(DriverError):
        ch.load("nonexistent", 0, None)
