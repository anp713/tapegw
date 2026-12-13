"""Configuration loading (flat TOML plus [[drive]] tables)."""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field, fields
from typing import List

KiB, MiB, GiB, TiB = 1024, 1024**2, 1024**3, 1024**4

_UNITS = {
    "": 1,
    "k": 1000, "kb": 1000, "kib": KiB,
    "m": 1000**2, "mb": 1000**2, "mib": MiB,
    "g": 1000**3, "gb": 1000**3, "gib": GiB,
    "t": 1000**4, "tb": 1000**4, "tib": TiB,
}


def parse_size(value) -> int:
    """Accept 12345, "100GiB", "18TB" ..."""
    if isinstance(value, (int, float)):
        return int(value)
    m = re.fullmatch(r"\s*([0-9]*\.?[0-9]+)\s*([A-Za-z]*)\s*", str(value))
    if not m or m.group(2).lower() not in _UNITS:
        raise ValueError(f"bad size: {value!r}")
    return int(float(m.group(1)) * _UNITS[m.group(2).lower()])


@dataclass
class DriveCfg:
    index: int        # data-transfer element number in the changer (0-based, as mtx shows it)
    devname: str      # SCSI device LTFS opens, e.g. /dev/sg3 or /dev/IBMtape0
    mountpoint: str   # empty directory where this drive's tape gets mounted


@dataclass
class Config:
    # --- S3 front end -----------------------------------------------------
    s3_frontend: str = "builtin"              # builtin: tapegw's own S3 server on `listen`
                                              # versitygw: versitygw + tapegw plugin serves S3; tapegw only
                                              # offers its backend API on `backend_socket` (listen is unused)
    backend_socket: str = "/run/tapegw/backend.sock"
    versitygw_bin: str = ""                   # set = tapegw starts and watches versitygw itself (one service);
                                              # empty = versitygw runs as its own service
    versitygw_plugin: str = "/opt/tapegw/libexec/tapegw.so"
    versitygw_args: List[str] = field(default_factory=list)   # extra options, e.g. ["--iam-dir", "/etc/tapegw/iam"]
    versitygw_fsync: bool = True              # fsync each upload before it is acknowledged
    versitygw_request_log: bool = False       # one log line per S3 request in tapegw's log (busy with Starfish)
    log_dir: str = "/var/log/tapegw"          # log files (tapegw, tape, commands, s3-access, recall); "" = journal only
    log_keep_days: int = 3650                 # rotated daily and compressed (.gz); kept this many days (10 years)
    s3_access_log: bool = True                # versitygw's per-request access log -> <log_dir>/s3-access.log
    listen: str = "0.0.0.0:8333"
    admin_listen: str = "127.0.0.1:8334"      # unauthenticated: keep on loopback
    ui_listen: str = ""                       # optional read-only monitoring page (no flush/add), e.g. "0.0.0.0:8335"
    ui_user: str = ""                         # optional HTTP basic auth for ui_listen (both must be set)
    ui_password: str = ""
    ui_allow_restore: bool = False            # allow the "Restore from tape" button on the ui_listen port
    ui_allow_maintenance: bool = False        # allow cartridge maintenance (verify, export, reformat, ...) on the ui_listen port
    ui_show_logs: bool = True                 # Logs tab on the monitoring page (the S3 log has client IPs and access key IDs)
    region: str = "us-east-1"
    access_key: str = ""                      # empty access_key/secret_key = auth disabled (dev only!)
    secret_key: str = ""
    base_domain: str = ""                     # enables virtual-hosted-style: bucket.<base_domain>
    max_clock_skew_s: int = 900
    max_object_bytes: int = 2 * TiB           # objects never span tapes
    tls_cert: str = ""
    tls_key: str = ""

    # --- state / disk cache -------------------------------------------------
    state_dir: str = "/var/lib/tapegw"
    cache_dir: str = ""                       # default: <state_dir>/cache
    catalog_path: str = ""                    # default: <state_dir>/catalog.sqlite
    catalog_url: str = ""                     # set = PostgreSQL catalog instead of SQLite, e.g.
                                              # "postgresql://tapegw@/tapegw?host=/run/postgresql"
    cache_max_bytes: int = 2000 * GiB
    cache_high_pct: int = 90                  # start evicting above this
    cache_low_pct: int = 75                   # evict down to this
    min_residency_s: int = 3600               # never evict an object younger than this

    # --- migration to tape ----------------------------------------------------
    copies: int = 1                           # tape copies per object (2 = on two different tapes)
    batch_min_bytes: int = 10**12             # start a tape write when this much (1 TB) is staged ...
    batch_max_age_s: int = 6 * 3600           # ... or when the oldest staged object is this old
    batch_max_bytes: int = 2000 * GiB
    batch_max_objects: int = 200_000          # cap per batch (bounds memory and the size of one LTFS index update)
    max_writers: int = 0                      # parallel tape writers; 0 = number of drives - 1 (min 1)
    copy_mode: str = "parallel"               # parallel: write all copies of a batch at once on separate drives
                                              # (cache read once); sequential: one tape per job, copies one after another
    poll_interval_s: float = 5.0

    # --- recall -----------------------------------------------------------------
    recall_timeout_s: int = 3600              # how long a GET may block waiting for tape
    recall_gather_s: float = 15.0             # collect requests for a cartridge that is not loaded for up to this
                                              # long before mounting it (0: mount at once) ...
    recall_quiet_s: float = 3.0               # ... or until no new recall request arrived for this long
    recall_readahead: bool = True             # a GET of a tape-only object also reads the rest of its folder
                                              # (with subfolders) from the same cartridge into the disk cache
    recall_readahead_max_bytes: int = 100 * GiB   # per read-ahead (also at most a quarter of cache_max_bytes)
    recall_readahead_max_objects: int = 10000
    idle_unmount_s: int = 120                 # unmount idle tapes after this
    inventory_refresh_s: int = 600

    # --- tapes --------------------------------------------------------------------
    barcode_regex: str = r"^[A-Z0-9]{6}L7$"   # pool filter for `tapes add` (LTO-7 media labels)
    tape_capacity_bytes: int = 6 * 1000**4    # LTO-7 native (6 TB)
    tape_reserve_bytes: int = 10 * GiB        # keep free for the LTFS index
    tape_full_threshold_bytes: int = 1 * GiB  # a tape with less free space than reserve+this is marked full
    auto_format: bool = False                 # mkltfs tapes registered as "new" on first use

    # --- changer ---------------------------------------------------------------------
    changer_driver: str = "mtx"               # mtx | script | fake
    changer_device: str = ""                  # e.g. /dev/sg5 (the i6000 medium changer)
    changer_script: str = ""                  # for driver = "script"
    mtx_cmd: str = "mtx"
    changer_timeout_s: int = 1800

    # --- LTFS ---------------------------------------------------------------------------
    # Placeholders: {devname} {mountpoint} {barcode} {serial} (first 6 chars of the barcode,
    # which is what mkltfs -s accepts) and {index} (drive number).
    ltfs_driver: str = "ltfs"                 # ltfs | fake
    ltfs_mount_cmd: str = "ltfs -f -o devname={devname} {mountpoint}"
    ltfs_foreground: bool = True              # True: the mount command stays in the foreground (-f) and
                                              # tapegw waits for that process to exit after unmounting.
                                              # False: it daemonizes; tapegw then polls for the process.
    ltfs_eject_on_unmount: bool = False       # set True together with "-o eject": after every unmount the
                                              # cartridge goes back to its slot (nothing stays in a drive)
    ltfs_umount_cmd: str = "fusermount -u {mountpoint}"
    ltfs_format_cmd: str = "mkltfs -d {devname} -s {serial} -n {barcode}"   # never -f: that reformats LTFS tapes
    ltfs_reformat_cmd: str = ""               # empty = ltfs_format_cmd with -f; used ONLY by `tapes reformat` on an empty tape
    ltfs_check_cmd: str = "ltfsck {devname}"  # `tapes check`: consistency check / recovery after a crash
    ready_cmd: str = "sg_turs {devname}"      # exits 0 when the drive is ready (used while new media calibrates)
    ready_timeout_s: int = 10800              # LTO-9 media optimization on first load takes up to ~2 h
    maint_workers: int = 1                    # maintenance jobs that may hold a drive at the same time
    mount_timeout_s: int = 1800
    umount_timeout_s: int = 1800

    # --- fake backend (tests / dry runs) ------------------------------------------------------
    fake_root: str = ""
    fake_tapes: List[str] = field(default_factory=list)
    fake_slot_count: int = 20
    fake_load_delay_s: float = 0.0
    fake_mount_delay_s: float = 0.0
    fake_tape_capacity: int = 100 * GiB
    fake_ie_slots: int = 0

    drives: List[DriveCfg] = field(default_factory=list)

    def __post_init__(self):
        if not self.cache_dir:
            self.cache_dir = os.path.join(self.state_dir, "cache")
        if self.s3_frontend not in ("builtin", "versitygw"):
            raise ValueError('s3_frontend must be "builtin" or "versitygw"')
        if not self.catalog_path:
            self.catalog_path = os.path.join(self.state_dir, "catalog.sqlite")


def load_config(path: str) -> Config:
    with open(path, "rb") as f:
        data = tomllib.load(f)
    drives = [DriveCfg(**d) for d in data.pop("drive", [])]
    known = {f.name for f in fields(Config)}
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"unknown config keys: {', '.join(sorted(unknown))}")
    for k in list(data):
        if k.endswith("_bytes") or k == "fake_tape_capacity":
            data[k] = parse_size(data[k])
    return Config(drives=drives, **data)
