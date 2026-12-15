# tapegw: S3 gateway to LTFS tape

An S3 gateway in front of an LTO tape library. S3 clients (archive managers such as Starfish Storage,
rclone, the AWS CLI, backup software) write objects over S3; tapegw keeps them in a disk cache and writes
them to LTO cartridges in the open LTFS format (ISO/IEC 20919), normally two copies on two cartridges.
Reads of data that is only on tape wait for the robot and are served from the cache afterwards.

![Architecture](docs/images/architecture.png)

* **S3 front end:** [versitygw](https://github.com/versity/versitygw) (Apache-2.0) with a tapegw plugin,
  or tapegw's own small S3 server.
* **Catalog:** PostgreSQL (billions of objects) or SQLite.
* **Tape:** any SCSI media changer that `mtx` controls, LTO drives supported by the open-source
  [LTFS](https://github.com/LinearTapeFileSystem/ltfs); no vendor drivers. Every cartridge can be read on
  its own with LTFS on Linux, Windows or macOS, without tapegw.
* **Copies:** copy 1 and copy 2 go to separate groups of cartridges ("copy sets"), so one set can be kept offsite.
* **Operation:** command line, a full-screen terminal monitor (`tapegw top`) and a web page with cartridge
  maintenance (calibrate, prepare, verify, offsite export/import, recopy).
* **Recovery:** nightly catalog dumps, and `tapegw catalog rebuild` builds a new catalog from the manifests
  on the cartridges.

![Web page](docs/images/webui-overview.png)

## Install

Download `tapegw-<version>.tar.gz` from [Releases](https://github.com/anp713/tapegw/releases). It contains
the prebuilt versitygw and plugin (x86_64, glibc 2.34 or newer).

```
tar xzf tapegw-1.5.3.tar.gz
cd tapegw-1.5.3 && sudo ./install.sh --deps
sudo vi /etc/tapegw/tapegw.toml          # drives, changer, cache, keys
sudo systemctl enable --now tapegw
tapegw status
```

Needs Linux with systemd, Python 3.11 or newer, `mtx`, `sg3_utils`, FUSE and LTFS.

## Building from source

Two parts are compiled from source; both have a script in `deploy/`:

* **LTFS** (always, no distribution packages it): `sudo ./deploy/ltfs_build.sh` installs the build
  dependencies (dnf, apt-get or zypper), builds the open-source LTFS and installs `ltfs`, `mkltfs` and
  `ltfsck` to `/usr/local/bin`. `LTFS_REF=<tag>` picks a version.
* **versitygw and the tapegw plugin** (only when the prebuilt pair does not run, from a git checkout, or
  for a newer versitygw): `sudo ./deploy/build_versitygw.sh` downloads Go, builds both with the same
  toolchain and installs them to `/opt/tapegw/libexec`. Options: `VGW_REF`, `PREFIX`, `GOPROXY=direct`,
  `OUT=<dir>`. Without it, tapegw also runs with its own S3 server (`s3_frontend = "builtin"`).

Own release archive from a git checkout:

```
sudo OUT=$PWD/vendor ./deploy/build_versitygw.sh
./deploy/make_release.sh            # dist/tapegw-<version>.tar.gz and its .sha256
```

Details: [Guide, Building from source](docs/guide.md#building-from-source).

## Documentation

* [Guide](docs/guide.md): how it works, installation step by step, daily operation, S3 clients,
  backup, recovery plan, compatibility and limits.
* [Technical reference](docs/reference.md): configuration details, sizing, tests, internals.

## Tests

```
python3 -m pytest -q tests/                       # fake tape library, no hardware
TAPEGW_TEST_PG="postgresql://postgres@/postgres?host=/tmp" python3 -m pytest -q tests/   # also PostgreSQL
VGW_BIN=vendor/versitygw VGW_PLUGIN=vendor/tapegw.so python3 -m pytest -q tests/        # also versitygw
```

## Related projects

As of December 2026 there is, to our knowledge, no other open-source project that combines an S3 endpoint,
LTFS cartridges and robot control in one small package. Related work:

| Project | License | S3 | Tape | Difference to tapegw |
|---|---|---|---|---|
| [Phobos](https://github.com/cea-hpc/phobos) (CEA) | LGPL-2.1 | separate front end [Deimos](https://git.ichec.ie/performance/storage/deimos) (ICHEC, MIT) | LTFS, SCSI libraries | the closest relative; built for HPC (distributed, Lustre HSM backend), more parts to set up |
| [CERN Tape Archive (CTA)](https://gitlab.cern.ch/cta/CTA) | GPL-3.0 | proof of concept only ([FOSDEM 2026](https://fosdem.org/2026/schedule/event/implementing_s3-fronted_cold_storage_at_cern)) | own format | exabyte scale behind EOS or dCache; far too large for a single library |
| [versitygw](https://github.com/versity/versitygw) | Apache-2.0 | yes | none by itself | the S3 server tapegw uses; Versity's tape manager ScoutAM is commercial |
| NooBaa or MinIO with IBM Storage Scale | open source S3 server | yes | IBM Storage Archive | tape tier is commercial IBM software |
| [YATM](https://github.com/samuelncui/yatm) | open source | no | LTFS | tape manager for files, no S3 |
| [FOSSILSAFE](https://github.com/NotARaptor/FOSSILSAFE) | AGPL-3.0 | no | LTFS | tape backup appliance, alpha |

Commercial S3-to-tape products include PoINT Archival Gateway, Spectra Logic BlackPearl, Fujifilm Object
Archive (with the open OTFormat tape format), XenData and QStar.

## About

This project was developed at [Helmholtz Munich – German Research Center for Environmental Health (HMGU)](https://www.helmholtz-munich.de/).

Questions, bug reports and suggestions: please open an issue on [GitHub Issues](https://github.com/anp713/tapegw/issues).

## License

Apache License 2.0, see [LICENSE](LICENSE). The release archive also contains an unmodified build of
versitygw (Apache-2.0, Copyright 2023 Versity Software); its license and notice are in `vendor/`.
