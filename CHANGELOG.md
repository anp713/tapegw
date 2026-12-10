# Changelog

## Unreleased

- Fix: a cartridge's copy set is now recorded before its copies appear in the catalog. Before, a planner or reader could briefly see a fresh copy on a cartridge with no set (failing test in CI).
- CI: actions/checkout and actions/setup-python updated to v6 (Node 24).

## Unreleased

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
