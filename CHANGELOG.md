# Changelog

## 1.5.4 (2026-12-16)

* Fix (1.5.1–1.5.3): a log file that had not been written before the first midnight (often `s3-access.log`,
  `tape.log`, `commands.log`, `recall.log`) failed on every line with "Logging error ... FileNotFoundError"
  in the journal, and its lines were lost. A failed rotation no longer loses lines, and two rotations
  named after the same day keep both files (`name.log.2026-12-14.gz`, `name.log.2026-12-14.1.gz`); before,
  the second could delete the first while it was being compressed.

## 1.5.3 (2026-12-14)

* Log files are kept for 12 years (`log_keep_days = 4383`, was 3650). The Logs tab's longest period is 12 years.

## 1.5.2 (2026-12-13)

* `batch_min_bytes` defaults to 1 TB (was 100 GiB), as the guide recommends for LTO-9.
* `tape.log` says why each tape write started: `write started: 812 objects (1.0 TB) as copy 1; reason:
  1.0 TB waiting for tape (batch_min_bytes 1.0 TB)`, or the oldest object's waiting time
  (`batch_max_age_s`), or a flush. The `wrote …` line repeats the reason.

## 1.5.1 (2026-12-13)

* Rotated log files are compressed with gzip (`tape.log.2026-12-12.gz`) and kept for 10 years
  (`log_keep_days = 3650`, was 30). Uncompressed files left from 1.5.0 are compressed at start.
* `tapegw logs --days N` (default 30, 0 = all) and a period selector in the Logs tab limit how far back a
  search reads the compressed files.

## 1.5.0 (2026-12-13)

* Log files in `/var/log/tapegw` (`log_dir`), rotated daily, kept 30 days (`log_keep_days`):
  `tapegw.log` (everything), `tape.log` (history of every cartridge and drive: load, mount and why, format,
  write and read batches, unmount with the index written, state changes, export/import, maintenance),
  `commands.log` (every mtx, mkltfs, ltfs, umount, ltfsck and sg_turs command with exit code and run time,
  output on failure, and the LTFS processes' own messages), `s3-access.log` (one line per S3 request, from
  versitygw's access log) and `recall.log` (one line per object a client waited for, with cartridge and wait).
* `tapegw logs [tapegw|tape|commands|s3|recall] [-n N] [-f] [--grep TEXT] [--tape BARCODE]`.
* Web page: new Logs tab with filter and auto-refresh (`ui_show_logs`, default on). Admin API `GET /logs`.

## 1.4.1 (2026-12-11)

* The web page header and `tapegw top` show the version tapegw is running. `tapegw status` shows it too and
  warns when a newer version is installed but tapegw has not been restarted. New: `tapegw --version`.

## 1.4.0 (2026-12-11)

* Recall batching. When a client (Starfish restoring a folder, a restore job, many parallel GETs) asks
  for many tape-only objects, tapegw collects the requests before it mounts a cartridge
  (`recall_gather_s`, default 15 s, or until no new request came for `recall_quiet_s`, 3 s). It then mounts
  the cartridge that serves most of them (copy 1 or copy 2) and moves the other requests onto it, and
  reads in tape order, requests a client waits for first.
* Recall read-ahead (`recall_readahead`, on by default). A GET of a tape-only object also reads the rest of
  its folder (with subfolders) from the same cartridge into the disk cache, up to `recall_readahead_max_bytes`
  (100 GiB, at most a quarter of the cache). A client that asks for one file after another then reads the
  next files from disk. Read-ahead stops when a client waits for another cartridge and no drive is free.
* `tapegw status`, `tapegw top` and the web page show how many files are being read ahead.
* Fix: a cartridge's copy set is now recorded before its copies appear in the catalog. Before, a planner or reader could briefly see a fresh copy on a cartridge with no set (failing test in CI).
* CI: actions/checkout and actions/setup-python updated to v6 (Node 24).
* `deploy/ltfs_build.sh` (was `ltfs_build_rocky9.sh`, old name kept): also Debian/Ubuntu (apt-get) and SUSE (zypper), `LTFS_REF` for a given version.
* `deploy/build_versitygw.sh`: `OUT=<dir>` writes the pair with `SHA256SUMS` and `BUILD-INFO`, for own release archives.
* Docs: "Building from source" in README and guide.

## 1.3.0 (2026-12-08)

* Copy sets: every cartridge holds copy 1 or copy 2; copy 1 and copy 2 of the data always land on separate
  groups of cartridges. Existing cartridges get their set at the first start.
* Web page: cartridges grouped by copy set, "Copy 1" / "Copy 2" labels in all cartridge tables and in the
  Files tab. `tapegw top` and `tapegw tapes list` show a COPY column.
* `tapegw tapes copy-set <barcode> <n>` to set or correct a cartridge's copy set.
* Manifests record the copy set; `catalog rebuild` restores it.
* Install from a git checkout without the prebuilt versitygw (warns and continues).

## 1.2.1

* `tapegw catalog rebuild`: build a new catalog from the manifests on the cartridges (library or folder of
  copies), with `--dry-run`, `--rename` and copies of all manifests.
* `tapegw top`: drive status columns no longer run into each other.

## 1.2.0

* Tar archive with `install.sh` for any Linux distribution with systemd (replaces the RPM).
* `deploy/build_versitygw.sh` builds versitygw and the plugin from source; `deploy/migrate_rpm_to_tar.sh`.

## 1.1.0

* versitygw as S3 front end, run and supervised by tapegw (one service).
* PostgreSQL catalog; `tapegw catalog migrate` and `tapegw catalog info`.

## 1.0.0

* First version: own S3 server, disk cache, LTFS tape writer with two copies, recalls, web page,
  terminal monitor, cartridge maintenance.
