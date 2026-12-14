# tapegw: S3 gateway to LTFS tape — guide

Download the release archive (`tapegw-<version>.tar.gz`, with the prebuilt versitygw) from [Releases](https://github.com/anp713/tapegw/releases). The installation steps below assume that archive.

## Contents

1. [What tapegw does](#what-tapegw-does)
   - [Components](#components)
   - [How data moves](#how-data-moves)
   - [Reading data that is only on tape](#reading-data-that-is-only-on-tape)
     - [Many files at once: recall batching](#many-files-at-once-recall-batching)
   - [Operating tapegw](#operating-tapegw)
   - [Screenshots (demo)](#screenshots-demo)
   - [Why S3 and not NFS or SMB](#why-s3-and-not-nfs-or-smb)
   - [Best practice: pack files before uploading](#best-practice-pack-files-before-uploading)
   - [Open tape format: every cartridge can be read on its own](#open-tape-format-every-cartridge-can-be-read-on-its-own)
   - [Switching the catalog: PostgreSQL or SQLite](#switching-the-catalog-postgresql-or-sqlite)
   - [Switching the S3 server: versitygw or tapegw's own](#switching-the-s3-server-versitygw-or-tapegws-own)
   - [This installation](#this-installation)
   - [Tools](#tools)
2. [Quick installation](#quick-installation)
3. [Detailed installation](#detailed-installation)
   - [1. Library partition](#1-library-partition)
   - [2. Fibre Channel zoning and devices](#2-fibre-channel-zoning-and-devices)
   - [3. Operating system packages](#3-operating-system-packages)
   - [4. LTFS](#4-ltfs)
   - [5. tapegw installation](#5-tapegw-installation)
   - [6. Catalog database](#6-catalog-database)
   - [7. Drive mapping](#7-drive-mapping)
   - [8. Configuration](#8-configuration)
   - [9. Service](#9-service)
   - [10. Cartridges, firewall and first test](#10-cartridges-firewall-and-first-test)
   - [11. HTTPS (recommended before users connect)](#11-https-recommended-before-users-connect)
   - [Building from source](#building-from-source)
   - [Updates](#updates)
4. [Archiving with Starfish Storage](#archiving-with-starfish-storage)
   - [Archive target](#archive-target)
   - [Bundling](#bundling)
   - [Test job](#test-job)
   - [When sources may be deleted](#when-sources-may-be-deleted)
   - [Restoring](#restoring)
5. [Daily operation](#daily-operation)
   - [Monitoring](#monitoring)
   - [Logs](#logs)
   - [Routine](#routine)
   - [Cartridge maintenance](#cartridge-maintenance)
   - [Offsite copies](#offsite-copies)
   - [Restores](#restores)
   - [Buckets](#buckets)
6. [Backup of configuration and catalog](#backup-of-configuration-and-catalog)
   - [What to back up](#what-to-back-up)
   - [Nightly dump](#nightly-dump)
   - [Checks](#checks)
7. [Other S3 clients](#other-s3-clients)
   - [Settings for every client](#settings-for-every-client)
   - [rclone (Linux and Windows)](#rclone-linux-and-windows)
   - [AWS CLI](#aws-cli)
   - [Windows desktop clients](#windows-desktop-clients)
   - [Python (boto3)](#python-boto3)
   - [Rules for all clients](#rules-for-all-clients)
8. [Recovery plan](#recovery-plan)
   - [A. Server replacement, storage intact](#a-server-replacement-storage-intact)
   - [B. Catalog restore from a dump](#b-catalog-restore-from-a-dump)
   - [C. Rebuild without a catalog](#c-rebuild-without-a-catalog)
   - [D. Disk cache lost](#d-disk-cache-lost)
   - [E. Drive failure](#e-drive-failure)
   - [F. Damaged cartridge](#f-damaged-cartridge)
   - [G. Robot or library down](#g-robot-or-library-down)
   - [H. Library or site loss](#h-library-or-site-loss)
   - [I. PostgreSQL down](#i-postgresql-down)
   - [J. versitygw keeps crashing](#j-versitygw-keeps-crashing)
9. [Reference](#reference)
   - [Files](#files)
   - [Devices](#devices)
   - [Ports](#ports)
   - [Software versions](#software-versions)
   - [Where the code comes from](#where-the-code-comes-from)
   - [Compatibility](#compatibility)
   - [Limits](#limits)
   - [Open items](#open-items)

## What tapegw does

tapegw is an S3 object store whose storage is LTO-9 tape in a tape library. Starfish Storage or any other S3-compatible client can write to it. Typically a data mover or archive manager moves data from file systems and NAS into it; in this installation that is Starfish Storage, archiving from a Lustre file system and an Isilon NAS. Every object lands in a disk cache first and is then written to two cartridges at the same time.

The whole gateway is one tar archive with an installer (`install.sh`, for any Linux distribution with systemd) and one service (`tapegw.service`). Inside it, versitygw answers S3, and tapegw keeps the catalog in PostgreSQL, manages the disk cache and drives the library.

![tapegw architecture: sources, gateway, tape library](images/architecture.png)

### Components

| Part | Role |
| --- | --- |
| versitygw | S3 server on port 8333: signatures, checksums, multipart uploads, listings. Open source (Apache-2.0), shipped prebuilt in the tapegw archive. tapegw starts it, restarts it if it exits, and stops it first on shutdown. |
| tapegw plugin | connects versitygw to tapegw: writes uploads straight into the disk cache, reads cached objects straight from it, and asks tapegw over a local socket (`/run/tapegw/backend.sock`) for everything else |
| tapegw | catalog, disk cache and eviction, tape writer (2 copies), recalls in tape order, cartridge maintenance, web page, command line |
| Catalog | PostgreSQL database `tapegw` in the PostgreSQL instance of another backup application; dumped every night |
| Disk cache | `/data/tapegw-cache`, size set by cache\_max\_bytes (100 TB in this installation) |
| LTFS | open-source LTFS 2.4.9.1; every cartridge can be read on any machine with LTFS, without tapegw |

### How data moves

- **Write.** A client uploads with S3 PUT. versitygw checks the signature and checksum, writes the data into the disk cache, and tapegw records the object in the catalog. The upload is finished at this point, but the data is not on tape yet.
- **To tape.** When 1 TB is waiting, or the oldest object has waited 6 hours, tapegw starts a batch. It mounts two cartridges at once and streams each object to both, reading the cache only once. LTFS writes each cartridge's index when it is unmounted. Every batch also writes a manifest (bucket, key, size, checksum, path) onto both cartridges.
- **Read.** An object still in the disk cache is served at disk speed. An object only on tape is read back on demand: the S3 GET waits while the robot loads a cartridge, typically 1 to 3 minutes. Requests for the same cartridge share one mount and are read in tape order.
- **Restore ahead.** A whole folder can be read back into the cache before anyone needs it, from the web page or with `tapegw restore`. Afterwards every file opens at disk speed. S3 clients can do the same for single objects with the standard S3 RestoreObject request, for example `aws s3api restore-object --bucket starfish --key <key> --restore-request Days=1`; tapegw then fetches the object from tape in the background, and the later download runs at disk speed.
- **Restore with Starfish Storage.** Users restore archived files in Starfish Storage as usual (`sf restore`, see `sf restore --help` for speed and delay settings). Starfish Storage reads the tarball from tapegw with normal S3 downloads: if the tarball is still in the disk cache, the restore runs at disk speed; if it is only on tape, each download waits until tapegw has read it from tape (minutes), which the long S3 timeout covers. tapegw reports every object as standard storage, so Starfish Storage does not run its own "rehydrate first" step as it does for Amazon Glacier. When Starfish Storage asks for many tarballs or files, tapegw collects the requests and reads each cartridge once ([recall batching](#many-files-at-once-recall-batching)); for a known folder, `tapegw restore` beforehand is still the fastest.
- **Cache.** Above 90 % full, tapegw deletes the least recently used files that already have both tape copies, down to 75 %.

### Reading data that is only on tape

When an S3 client asks for an object that is only on tape, tapegw fetches it by itself; no administrator has to do anything. The client sends a normal GET, the same as for data in the disk cache.

1. **The GET arrives** for an object that is no longer in the disk cache.
2. **tapegw queues a recall** and collects requests in one batch before it mounts a cartridge (see [Many files at once: recall batching](#many-files-at-once-recall-batching)).
3. **The robot loads the cartridge** into a free drive, LTFS mounts it, and tapegw copies the object into the disk cache. If the first copy is damaged or its cartridge cannot be used, tapegw takes the second copy.
4. **The client receives the data** in the same request, which simply takes a few minutes. The object then stays in the cache for a while, so the next read is fast.

Edge cases:

- **Waiting more than 1 hour** (`recall_timeout_s = 3600`), for example when both drives are busy: the client gets "503 SlowDown". The recall keeps running in the background, and a retry a little later finds the object in the cache. That is why S3 clients need long timeouts and retries (see [Other S3 clients](#other-s3-clients)).
- **Both copies offsite:** the request fails with an error that names the cartridges and their location. Import one of them first.
- **Disk cache full of data not yet on tape:** "503 SlowDown" until space is freed. That is rare.

#### Many files at once: recall batching

When Starfish Storage restores a folder, a set of files or an archive, it sends many GETs, either several at a time or one after another. tapegw turns them into as few cartridge mounts as possible:

- **Gather window.** tapegw does not mount a cartridge for the first request right away. It waits until no new request has come for 3 seconds (`recall_quiet_s`), and at most 15 seconds (`recall_gather_s`). A burst of GETs ends up in one batch. A cartridge that is already in a drive is read at once.
- **One cartridge instead of two.** Every object is on two cartridges (copy 1 and copy 2). tapegw mounts the cartridge that holds the most of the requested objects and moves the other requests onto it.
- **Tape order.** A mounted cartridge is read front to back in the order the files were written, files a client is waiting for first. New requests for this cartridge join the running batch.
- **Read-ahead for one file after another.** A GET of a file that is only on tape also reads the rest of its folder, with subfolders, from the same cartridge into the disk cache (`recall_readahead = true`). When Starfish asks for the next file, it is usually on disk already. Read-ahead takes at most 100 GiB per file asked for (`recall_readahead_max_bytes`, and at most a quarter of the cache). It stops as soon as a client waits for another cartridge and no drive is free. Files read ahead stay in the cache for at least `min_residency_s` (1 hour) and are then evicted like any other file.

> **What this means for Starfish Storage.** A Starfish restore needs no extra step: tapegw batches it by itself. With tar archives, each GET is a whole tarball (see [Archiving with Starfish Storage](#archiving-with-starfish-storage)), so a folder restore means a few large reads. With archives of single files, read-ahead brings the folder in with the first file.

`tapegw status`, `tapegw top` and the web page show the requests clients are waiting for and, separately, the files being read ahead. The log has one line per batch: `recalled 412 objects (380 read ahead) from 011216 in 95.2s`.

For a known folder, `tapegw restore` (or "Restore this folder from tape" on the web page) is still the most direct way: it fetches the whole folder from every cartridge before the client starts reading.

### Operating tapegw

tapegw is operated in three ways, all on the same data:

- **Command line** (`tapegw`): status, file listing with tape location, flush to tape, restore from tape, cartridge and bucket administration, catalog tools, job list.
- **Terminal monitor** (`tapegw top`): a full-screen live view of cache, queue, drives and running jobs in an ssh session.
- **Web page** with the tabs Overview, Files, Maintenance and Logs: monitoring, browsing files and folders with their cartridges, restore from tape and maintenance jobs. Port 8335 is for monitoring, with restore and maintenance switched on by setting; the admin port 8334 (localhost only) always has every action.

The tape devices are managed from the same tools, on the command line (`tapegw tapes …`) and in the Maintenance tab:

- **New cartridges:** register them (`add`), calibrate the LTO-9 media (`calibrate`, up to 2 hours each) and format them ahead of time (`prepare`, also “Prepare all blank cartridges” on the web page).
- **Checking:** read back every object and compare size and MD5 (`verify`); repair after a crash or power loss (`check`, runs `ltfsck`).
- **Off-loading and offsite:** list cartridges that can safely leave (`offsite-candidates`), send one offsite through the I/E slot (`export`, refused if it holds the last copy in the library) and bring it back (`import`).
- **Retiring and reuse:** stop writing to a cartridge (`retire`, `reactivate`), move all its objects onto other cartridges (`recopy`) and erase it for reuse (`reformat`, only when empty).

Maintenance jobs run one at a time per drive and step aside when someone is waiting for a recall; `tapegw jobs` and the web page show their progress.

### Screenshots (demo)

The Overview tab is from the production system (tapegw 1.3.0, 18.2 TB stored). The other screenshots come from tapegw running against a simulated library (24 LTO-9 cartridges, 2 drives, a few GB of test data), so their amounts are small; the screens look the same.

**Terminal monitor, `tapegw top`:** a recall on drive 0 and a tape write on drive 1 at the same time; below that, the cartridge list.

![tapegw top in a terminal](images/tapegw-top.png)

**Web page, Overview tab:** stored data, disk cache, data waiting for tape, recalls, the state of each drive, throughput, alerts, maintenance jobs and the cartridges. Here both drives write the same batch at the same time, copy 1 to 011218 and copy 2 to 011219; the first pair (011216, 011217) is full with 17.5 TB each, and six new cartridges have been calibrated and formatted ahead of time.

![Web page, Overview tab](images/webui-overview.png)

**Web page, Files tab:** a folder in the bucket with each file's size, upload time and location (here on tape only, on two cartridges), with buttons to restore one file or the whole folder, and the progress of restores.

![Web page, Files tab](images/webui-files.png)

**Web page, Maintenance tab:** per cartridge verify, repair, ltfsck check, send offsite, retire and move data off; prepare and calibrate for new cartridges.

![Web page, Maintenance tab](images/webui-maintenance.png)

### Why S3 and not NFS or SMB

NFS and SMB were built for disks: every file is expected to open at once, change in place and stay readable without delay. Tape can do none of that. S3 matches how tape works, so tapegw offers S3 only.

|  | S3 | NFS or SMB in front of tape |
| --- | --- | --- |
| When is a file complete? | An object exists only after its upload has finished. tapegw knows exactly when to put it on tape, and never writes half a file. | A program opens, writes, appends, renames and overwrites in many steps. The gateway has to guess when a file is finished, and a file changed after it went to tape needs a new tape copy. |
| Changing data | Objects are never changed in place; a new version is a new upload. This fits tape, which writes only at the end. | In-place changes, appends and locks are normal and must all be emulated on disk. |
| Reading data that is only on tape | The client knows it is talking to an archive. RestoreObject asks for data ahead of time; a GET that has to wait gets a clear answer (503 SlowDown) and retries. | Opening a file blocks until the cartridge is mounted, minutes per file. Clients hang or time out, and an `ls -l`, a virus scanner, a search indexer or a preview in Windows Explorer can start tape recalls without anyone meaning to read the data. |
| Many files at once | A restore of a whole folder is one request: tapegw sorts the objects by cartridge and position and mounts each cartridge once. | Files are opened one at a time in the order the program chooses, so the drive jumps back and forth or the same cartridge is mounted again and again. |
| Integrity | Every upload carries a checksum (MD5 or SHA), checked on arrival and kept for later verification. | No checksum per file in the protocol. |
| Scale | A flat list of keys with paged listings works with billions of objects. | Directories with millions of entries become slow to list and lock. |
| Clients | Archive managers (Starfish Storage and others), backup software and data movers already speak S3, built for cold storage such as Amazon Glacier. | Plain file access, but without any way to say "this is slow storage". |
| Network and security | One HTTP(S) port, TLS, access keys per user or bucket; works through firewalls and across sites. | Several ports, user ID mapping or Kerberos (NFS), or domain integration (SMB). |
| Server restarts | Requests are independent; clients simply retry. | Hard NFS mounts hang and SMB sessions break while the server restarts. |

Where people want to see the archive as folders, use the data mover's view (Starfish Storage keeps the full file index, see Best practice) or the Files tab of the tapegw web page, both without touching tape. A cartridge taken out of the library can also be read as a normal file system on any computer with LTFS.

### Best practice: pack files before uploading

Starfish Storage or any other S3-compatible client can send data. **Packing pays off when a folder holds very many small files** (thousands of files of less than about 100 MB each): one object per small file fills the LTFS index of every cartridge, slows writing and makes restores slow. Large files, such as images of several GB, can go in as they are.

**Starfish Storage packs by itself.** Its archive jobs (`sf archive start --tar`) pack the folders into tarballs and stream them straight to the S3 bucket, gzip-compressed by default (`--no-gzip` for uncompressed tarballs), without a temporary file on disk. For data archived with Starfish Storage, use that instead of packing by hand.

**Starfish Storage keeps the index after the source is removed.** Starfish Storage records every archived file: its path, size, dates, and which tarball in the bucket holds it. That record stays in Starfish Storage when the source files are deleted, so users can still search and browse the archived data and start restores, without knowing which tarball or which cartridge they sit on.

> **Restoring one file means restoring its whole tarball.** Starfish Storage downloads the entire tarball that contains the file, extracts it, and throws away the tar; it does not read byte ranges. The word "archive" hides this from the user: the file looks archived on its own, but on S3 and on tape only the tarball exists. Keep tarballs moderate in size where single files are often restored (see Bundling).

For other clients, pack a directory into one tar archive, optionally compressed, and stream it straight into the bucket, with no temporary file on disk:

**AWS CLI**, with a progress bar (`pv`) in the pipe:

```
SRC=/lustre/projects/run42
SIZE=$(du -sb "$SRC" | cut -f1)
tar -cvf - -C "$(dirname "$SRC")" "$(basename "$SRC")" 2> run42.list \
  | pv -s "$SIZE" \
  | zstd -T0 -3 \
  | aws --endpoint-url http://tapegw.example.org:8333 s3 cp - s3://starfish/projects/run42.tar.zst --expected-size "$SIZE"
```

**rclone**, the same pipe:

```
tar -cvf - -C /lustre/projects run42 2> run42.list \
  | pv -s "$SIZE" | zstd -T0 -3 \
  | rclone rcat tapegw:starfish/projects/run42.tar.zst --s3-chunk-size 256M
```

**Restore** reverses the pipe:

```
aws --endpoint-url http://tapegw.example.org:8333 s3 cp s3://starfish/projects/run42.tar.zst - \
  | pv | zstd -d | tar -xf - -C /restore
```

- **Size:** 10 to 50 GB per archive works well; the maximum is 2 TiB per object.
- **`pv`** shows throughput and time left; it sits before `zstd`, so it counts the uncompressed bytes against `du`. `pv` comes from EPEL (`dnf install epel-release pv`); `zstd` is in Rocky's base repository.
- **`--expected-size`** is required for streams over 50 GB, so the AWS CLI chooses parts large enough to stay under 10,000 parts.
- **File list:** `tar -v` writes every file name to `run42.list` while packing. Keep that list outside the tape copy (next to the source, or in Starfish Storage), so a file can be found without reading tape.
- **Compression:** `zstd -T0` uses all cores; `pigz` (parallel gzip) is the alternative when `.tar.gz` is required. LTO-9 drives compress on their own, so software compression mainly saves network, disk cache and bucket space. Skip it for data that is already compressed (images, video, archives).
- **Single files:** a compressed tarball is always read from the start, so restoring one file reads the whole tarball. Starfish Storage records which tarball holds each file, but not the byte offset, and **always downloads the entire tarball**. If restores of single files from very large tarballs matter, keep the tarballs smaller.

### Open tape format: every cartridge can be read on its own

tapegw writes the cartridges in LTFS, the Linear Tape File System. LTFS is an open international standard, **ISO/IEC 20919** (current edition 2021, based on the SNIA LTFS specification 2.5.1), with open-source implementations. It is not a format of tapegw, Quantum or any backup vendor.

- **Self-contained.** Each cartridge holds its data, its own file index, and the tapegw manifests. Reading it needs neither tapegw, nor the catalog, nor the i6000.
- **Any operating system.** Any computer with an LTO-9 drive and LTFS software mounts the cartridge like a disk: Linux (the open-source LTFS used on tapegw), Windows (IBM Storage Archive Single Drive Edition gives the cartridge a drive letter in Windows Explorer), and macOS. LTO-9 drives read LTO-9 and LTO-8 cartridges.
- **No library needed.** Desktop LTO-9 drives connect over Thunderbolt 3 (USB-C connector) or SAS. A plain USB port is not enough; the computer needs a Thunderbolt port or a SAS adapter.
- **Standard tools.** Files are copied off with Windows Explorer (drag and drop), `cp`, `rsync` or `robocopy`, like from any other drive.
- **What is on a cartridge.** Once LTFS software is installed, a mounted cartridge looks like a USB stick or an external disk: folders and files in Windows Explorer, the macOS Finder or any Linux file manager. `objects/<xx>/<object id>` holds the data of each object; `manifests/*.json` lists, for every object id, the bucket, the S3 key, the size and the MD5 checksum. The manifests are plain text: open them in any editor to find a file. Bundles from a data mover (for example a Starfish Storage tar archive) are ordinary archive files and open with `tar` or 7-Zip.
- **Rules outside tapegw.** Set the write-protect switch on the cartridge first. Only read: a file written to a cartridge outside tapegw is unknown to the catalog. Copy whole folders in one go, because a tape reads fastest in order.

### Switching the catalog: PostgreSQL or SQLite

The catalog can live in PostgreSQL or in an SQLite file. The rest of tapegw, the cartridges and the cache are the same either way.

|  | PostgreSQL (in use since 7 December 2026) | SQLite |
| --- | --- | --- |
| Setting in `tapegw.toml` | `catalog_url = "postgresql://root@/tapegw?host=/run/postgresql"` | no `catalog_url`; file `<state_dir>/catalog.sqlite` |
| Suited for | billions of objects (plan about 1 TB of database disk per billion), several parallel writers | up to tens of millions of objects |
| Backup | `pg_dump`, nightly by cron | copy of one file (`sqlite3 … .backup`) |
| Needs | PostgreSQL and psycopg2 (`python3.11-psycopg2` on RHEL 9, `python3-psycopg2` on Debian and Ubuntu) | nothing extra |

**From SQLite to PostgreSQL** (tapegw stopped, about a minute for the pilot's data):

```
systemctl stop tapegw
tapegw catalog migrate --to "postgresql://root@/tapegw?host=/run/postgresql"
sed -i '1i catalog_url = "postgresql://root@/tapegw?host=/run/postgresql"' /etc/tapegw/tapegw.toml
systemctl start tapegw
tapegw status | head -2          # catalog  postgresql://…
```

**Back to SQLite:** delete the `catalog_url` line and restart tapegw. It then uses the SQLite file as it was on the day of the migration: objects written since then are missing from it. A copy from PostgreSQL back into SQLite is not built yet, so treat this only as an emergency fallback in the first days after a migration.

### Switching the S3 server: versitygw or tapegw's own

Port 8333 is served either by versitygw (started by tapegw) or by an S3 server built into tapegw. Both work on the same catalog, the same cache and the same keys, so nothing has to be copied when switching.

|  | versitygw (in use) | tapegw's own S3 server |
| --- | --- | --- |
| Setting in `tapegw.toml` | `s3_frontend = "versitygw"` and `versitygw_bin`, `versitygw_plugin` | `s3_frontend = "builtin"` |
| S3 code | versitygw, open source, used widely | written for tapegw, tested with Starfish Storage, rclone and the AWS CLI |
| Region | must match `region` exactly | any region accepted |
| Streaming uploads | every chunk's signature checked | only the first signature checked |
| Bucket ACLs, policies, CORS | stored and applied | not supported |
| Use | normal operation | fallback when versitygw does not start |

Switching takes a restart of tapegw, about a minute, and unmounts any loaded cartridge:

```
sed -i 's/^s3_frontend = .*/s3_frontend = "builtin"/' /etc/tapegw/tapegw.toml     # or "versitygw"
systemctl restart tapegw
tapegw status | grep -i s3
ss -ltnp | grep 8333                 # python3.11 = built-in, versitygw = versitygw
```

### This installation

| Part | Value |
| --- | --- |
| Gateway server | `tapegw`, Rocky Linux 9.4, Python 3.11 |
| Address for clients | `tapegw.example.org` (DNS name of the server) |
| Software | tapegw 1.5.3 (tar archive, `install.sh`): tapegw, versitygw (commit 5c08868) and the plugin |
| Catalog | PostgreSQL 13, database `tapegw`, owner `root`, socket `/run/postgresql` |
| Tape software | LTFS 2.4.9.1, open source, built from source |
| Library | Quantum Scalar i6000, firmware 841Q, own partition for tapegw |
| Drives | 2 × IBM LTO-9 Fibre Channel: 10WT000001 and 10WT000002 |
| Robot (changer) | LUN 1 of drive 10WT000002, `/dev/sg11` on HBA host 16 |
| Cartridges | 24 slots with LTO-9 cartridges; no import/export slot yet |
| Capacity | about 18 TB per cartridge: about 420 TB of tape, about 210 TB of data with 2 copies |
| Disk cache | `/data/tapegw-cache`, limit 100 TB |
| Copies | 2 per object, written at the same time on both drives |
| S3 region | `eu-central-1`; clients must use exactly this region |
| Ports | 8333 S3 (versitygw) · 8334 admin (localhost only) · 8335 web page |
| Bucket for Starfish Storage | `starfish` |

### Tools

| Tool | Use |
| --- | --- |
| `systemctl start/stop/status tapegw` | the whole gateway, versitygw included |
| Web page `http://tapegw.example.org:8335/` | Overview, Files (browse, restore), Maintenance (cartridges, jobs) |
| `tapegw top` | full-screen terminal monitor |
| `tapegw status`, `tapegw tapes list`, `tapegw jobs` | quick state on the command line, including catalog and versitygw |
| `tapegw ls`, `tapegw restore` | files and where they are; read a folder back from tape |
| `tapegw tapes prepare / verify / export / import / recopy / reformat` | cartridge maintenance |
| `tapegw catalog info / migrate` | which database holds the catalog; move an SQLite catalog to PostgreSQL |
| `tapegw bucket rename` | rename a bucket |
| `tapegw flush` | write everything waiting to tape now |
| `journalctl -u tapegw`, `tapegw logs` | the logs of tapegw and versitygw; log files in `/var/log/tapegw` |

## Quick installation

Ten steps take a prepared server to a first object on two LTO-9 cartridges. They assume the library partition exists and its drives are zoned to the server; the detailed guide below covers that part and explains each step.

1. Check the hardware: `lsscsi -g | grep -E 'ULTRIUM-TD9|mediumx'` lists both LTO-9 drives and the changer.
2. Install packages: on Rocky/RHEL 9 `dnf install -y python3.11 python3.11-psycopg2 mtx sg3_utils lsscsi fuse`; on other distributions `./install.sh --deps` in step 4 installs the equivalents.
3. Build LTFS: `./ltfs_build.sh`; the last lines list the drives under "Tape Device list".
4. Install tapegw: `tar xzf tapegw-1.5.3.tar.gz -C /root/src`, then `cd /root/src/tapegw-1.5.3 && ./install.sh`.
5. Create the catalog database: `sudo -u postgres createuser root` and `sudo -u postgres createdb -O root -E UTF8 -T template0 tapegw`.
6. Create the config: copy `/etc/tapegw/tapegw.example.toml` to `/etc/tapegw/tapegw.toml` and set the values in the configuration table (detailed guide, step 8).
7. Start: `systemctl enable --now tapegw`; `tapegw status` shows the catalog and `S3 (versitygw) … running`.
8. Register the cartridges: `tapegw tapes add $(mtx -f /dev/sg11 status | grep -o 'VolumeTag=[A-Z0-9]*' | cut -d= -f2)`.
9. Prepare one cartridge as a pilot: `tapegw tapes prepare <barcode> --wait`, then all others with `tapegw tapes prepare --all-new`.
10. Create the bucket, upload a test file, run `tapegw flush`, and check with `tapegw ls -r starfish/` that it shows two cartridges.

## Detailed installation

This guide rebuilds the setup from scratch, including the library partition. Each step ends with a check; do not continue until it passes.

### 1. Library partition

> **Quantum Scalar i6000 only.** The menu names and steps below are those of the i6000 web interface. Other libraries need the same result (a partition of their own with the LTO-9 drives, storage slots and one control path drive), set up with that vendor's tools; see Compatibility → Tape libraries.

tapegw has its own partition with 2 LTO-9 drives and 24 slots. The drives came from the other backup application's partition `Partition-A`.

1. In that backup application, disable and delete the two drives as devices, so it stops using them.
2. i6000 web interface → **Library** → **Partitions** → `Partition-A` → **Resources…**: remove 10WT000001 and 10WT000002, and the 4 storage magazines for tapegw.
3. **Add…** (manual mode): type Standard, emulation Quantum Scalar i6000, Media Type Checking Enforce Restrictions, Barcode Reporting Standard; 2 drives, 24 storage slots.
4. **Control Path…** (a button next to Add/Modify, not a field in Modify): drive 10WT000002, no failover. A single control path drive needs no extra licence because the drives hang on an Ethernet expansion blade; failover would need the SNW licence.
5. Run **Inventory…** on both partitions. Automatic Inventory is off on this library.

Check: the partition shows 2 drives and 24 slots. It has no import/export slots yet; add an I/E magazine with **Modify…** before using offsite export. Keep away from 10WT000003 (the other backup application's control path) and 10WT000004 (offline).

### 2. Fibre Channel zoning and devices

Zone the two LTO-9 drives to tapegw and remove them from the other backup application's zone. Remove the 7 LTO-7 drives of the other application from tapegw's zone, so tapegw and that application never see each other's drives. Then rescan:

```
rescan-scsi-bus.sh -a
lsscsi -g | grep -E 'ULTRIUM-TD9|mediumx'
```

Each drive appears once per HBA path. tapegw uses only the paths on **HBA host 16**: drives `/dev/sg25` and `/dev/sg26`, changer `/dev/sg11` (LUN 1 of 10WT000002). The first `mtx` call after a partition change prints a "Unit Attention, 2A/01" message once; that is harmless.

### 3. Operating system packages

```
# Rocky / RHEL / Alma 9
dnf install -y python3.11 python3.11-psycopg2 mtx sg3_utils lsscsi fuse
# Debian 12 / Ubuntu 24.04
apt-get install -y python3 python3-psycopg2 mtx sg3-utils lsscsi fuse
# SUSE
zypper install python311 python311-psycopg2 mtx sg3_utils lsscsi fuse
```

`./install.sh --deps` (step 5) runs the matching line itself. Check: `python3.11 --version` (or `python3 --version`) prints 3.11 or later; the default `python3` of RHEL 9 (3.9) is too old. `python3.11 -c "import psycopg2"` prints nothing.

### 4. LTFS

IBM's packaged LTFS needs Fix Central access, so this system uses the open-source LTFS from GitHub. `ltfs_build.sh` installs the build dependencies, fetches the source with its `uthash` submodule, builds it and installs `ltfs`, `mkltfs` and `ltfsck` into `/usr/local/bin`.

```
./ltfs_build.sh
ltfs -o device_list
```

The LTFS layer was proven on 4 December 2026 with LTO-7 (format, mount, write, eject, re-mount, read back). The first LTO-9 pilot in step 10 repeats that test on LTO-9.

### 5. tapegw installation

tapegw comes as a tar archive with an installer that works on any Linux distribution with systemd and Python 3.11 or newer. It needs no compiler and no Go: versitygw and the plugin are included prebuilt (x86\_64, glibc 2.34 or newer, as on RHEL/Rocky/Alma 9, Debian 12 and Ubuntu 22.04 and newer). On other systems `/opt/tapegw/deploy/build_versitygw.sh` builds them from source, or tapegw runs with its own S3 server.

```
mkdir -p /root/src && tar xzf tapegw-1.5.3.tar.gz -C /root/src
cd /root/src/tapegw-1.5.3
./install.sh            # add --deps to install the OS packages as well
```

`install.sh` puts the program in `/opt/tapegw`, versitygw and the plugin in `/opt/tapegw/libexec`, the command in `/usr/local/bin/tapegw`, the service in `/etc/systemd/system/tapegw.service` and the example config in `/etc/tapegw/tapegw.example.toml`. It finds the newest Python 3.11+ itself (or takes `--python PATH`), restores SELinux labels where SELinux is active, creates `/etc/tapegw/tapegw.toml` only once, and never restarts a running tapegw, because a restart unmounts the cartridges. `/opt/tapegw/uninstall.sh` removes the program again and keeps config, catalog and cache.

Check: `tapegw --help` lists the commands; `tapegw --version` (or `cat /opt/tapegw/VERSION`) shows 1.5.3. The version that is actually running is in the web page header, in the title line of `tapegw top` and in the first line of `tapegw status`; after an update `tapegw status` warns until tapegw has been restarted. If bash still runs an older `tapegw` from another path, run `hash -r`. Moving from the earlier RPM installation: `./deploy/migrate_rpm_to_tar.sh` from the unpacked archive (stops tapegw, removes the RPM, installs, fixes the paths in `tapegw.toml`, starts tapegw).

### 6. Catalog database

The catalog lives in its own database in the PostgreSQL instance that already serves the catalog of another backup application on the same server. tapegw runs as root and logs in over the socket without a password (`local all all peer` in `pg_hba.conf`).

```
cd /
sudo -u postgres createuser root
sudo -u postgres createdb -O root -E UTF8 -T template0 tapegw
psql -d tapegw -h /run/postgresql -Atc "select current_user, current_database()"
```

Check: the last command prints `root|tapegw`. tapegw creates its tables on first start; keys are stored with byte-order collation, as S3 requires.

An existing SQLite catalog is moved with tapegw stopped: `tapegw catalog migrate --to "postgresql://root@/tapegw?host=/run/postgresql"`. It copies all tables, checks the row counts and leaves the SQLite file unchanged.

### 7. Drive mapping

tapegw needs to know which `/dev/sg` device is "drive 0" and "drive 1" of the changer. The safe way needs no cartridge: in the i6000 web interface run **Reports → Library Configuration Record**. Drive 0 is the drive with the lowest SCSI element address in the partition.

| Index | Drive serial | Device (HBA host 16) |
| --- | --- | --- |
| 0 | 10WT000001 | `/dev/sg25` (provisional until the report confirms) |
| 1 | 10WT000002 | `/dev/sg26` |

Alternatively, `/opt/tapegw/deploy/map_drives.sh -c /dev/sg11 -H 16 -n 2 -m ULTRIUM-TD9` loads a cartridge into each drive and watches which device sees it. Use it only with a cartridge that has been loaded once before: a brand-new LTO-9 cartridge starts its calibration of up to about 2 hours on the first load. The `sg` numbers can change after a reboot; check again after hardware changes.

### 8. Configuration

Start from `/etc/tapegw/tapegw.example.toml`, copy it to `/etc/tapegw/tapegw.toml` and set these values. The `[[drive]]` blocks must stay at the end of the file.

| Setting | Value | Meaning |
| --- | --- | --- |
| `s3_frontend` | `"versitygw"` | S3 is served by versitygw |
| `versitygw_bin`, `versitygw_plugin` | `/opt/tapegw/libexec/versitygw`, `/opt/tapegw/libexec/tapegw.so` | tapegw starts and watches versitygw itself |
| `backend_socket` | `/run/tapegw/backend.sock` | local socket between plugin and tapegw |
| `catalog_url` | `postgresql://root@/tapegw?host=/run/postgresql` | catalog in PostgreSQL |
| `listen` | `0.0.0.0:8333` | S3 port, used by versitygw |
| `access_key`, `secret_key` | own key, `openssl rand -hex 24` | S3 credentials for all clients |
| `region` | `eu-central-1` | versitygw accepts only this region in signatures |
| `admin_listen` | `127.0.0.1:8334` | admin API without password: keep on localhost |
| `ui_listen`, `ui_user`, `ui_password` | `0.0.0.0:8335`, own values | web page with login |
| `ui_allow_restore`, `ui_allow_maintenance` | `true` | restore and maintenance buttons on port 8335 |
| `state_dir` | `/var/lib/tapegw` | lock file and the plugin config |
| `cache_dir`, `cache_max_bytes` | `/data/tapegw-cache`, `"100TB"` | disk cache; the file system is shared with another backup application |
| `copies`, `copy_mode` | `2`, `"parallel"` | two cartridges per object, written at the same time |
| `max_writers` | `2` | both drives write one pair; a recall waits for the next free drive |
| `recall_gather_s`, `recall_quiet_s` | `15`, `3` (defaults) | collect requests for one batch before a cartridge is mounted |
| `recall_readahead`, `recall_readahead_max_bytes` | `true`, `"100GiB"` (defaults) | a read from tape also reads the rest of the folder on that cartridge |
| `batch_min_bytes`, `batch_max_age_s` | `"1TB"`, `21600` (also the defaults since 1.5.3) | start a batch at 1 TB or after 6 hours; `tape.log` says which of the two (or a flush) started each write |
| `tape_capacity_bytes` | `"17500GB"` | set to what `mkltfs` reports on the first LTO-9 cartridge |
| `barcode_regex` | `^[A-Z0-9]{6}$` | the library reports 6-character barcodes |
| `auto_format` | `true` | blank cartridges are formatted on first use |
| `mount_timeout_s`, `ready_timeout_s` | `7200`, `10800` | new LTO-9 media calibrates for up to about 2 hours |
| `changer_device` | `/dev/sg11` | changer on HBA host 16 |
| `ltfs_mount_cmd`, `ltfs_format_cmd`, `ltfs_check_cmd` | paths under `/usr/local/bin/` | the open-source LTFS |
| `versitygw_request_log` | `false` | `true` logs every S3 request (for troubleshooting) |

```
[[drive]]
index = 0
devname = "/dev/sg25"
mountpoint = "/mnt/ltfs/drive0"

[[drive]]
index = 1
devname = "/dev/sg26"
mountpoint = "/mnt/ltfs/drive1"
```

Check: `python3.11 -c "import tomllib;c=tomllib.load(open('/etc/tapegw/tapegw.toml','rb'));print(len(c['drive']),'drives')"` prints `2 drives`. Create the mount points with `mkdir -p /mnt/ltfs/drive0 /mnt/ltfs/drive1`. The config holds the S3 secret key: `chmod 600 /etc/tapegw/tapegw.toml`.

### 9. Service

```
systemctl enable --now tapegw
tapegw status
ss -ltnp | grep 8333
```

- `tapegw status` shows the catalog line (`postgresql://root@/tapegw…`) and `S3 (versitygw) 0.0.0.0:8333: running`.
- Port 8333 belongs to `versitygw`, started by tapegw. There is no separate versitygw service.
- On stop, tapegw first stops versitygw (no new S3 requests), then unmounts every cartridge so LTFS can write its index. That can take minutes (`TimeoutStopSec=3600`).
- Run tapegw only as this service. A second copy, for example `tapegw serve` started by hand, refuses to start while the service runs.

### 10. Cartridges, firewall and first test

```
tapegw tapes add $(mtx -f /dev/sg11 status | grep -o 'VolumeTag=[A-Z0-9]*' | cut -d= -f2)
tapegw tapes prepare <barcode> --wait     # pilot: load, calibrate, format
tapegw tapes prepare --all-new            # the rest, one after the other
firewall-cmd --permanent --add-port=8333/tcp --add-port=8335/tcp && firewall-cmd --reload
```

Preparing calibrates each new cartridge (up to about 2 hours) and formats it, so writes later start at once. Put the capacity `mkltfs` reports for the pilot cartridge into `tape_capacity_bytes`.

Check: create the bucket, upload a test file, run `tapegw flush`, and confirm with `tapegw ls -r starfish/` that it is on two cartridges. Then test a recall: in the Files tab, wait until the file shows "tape only" (or after `tapegw restore`), download it and compare it with the original.

### 11. HTTPS (recommended before users connect)

Set `tls_cert` and `tls_key` in `tapegw.toml` to a certificate from the internal CA; tapegw passes them to versitygw. The certificate must name `tapegw.example.org` and the short name `tapegw`. Restart, then give clients `https://tapegw.example.org:8333`. Until then keys and data cross the network unencrypted.

### Building from source

Two parts are compiled from source; everything else comes from the distribution's packages.

| Part | When | Script |
|---|---|---|
| LTFS (`ltfs`, `mkltfs`, `ltfsck`) | always: no distribution packages the open-source LTFS | `deploy/ltfs_build.sh` |
| versitygw and the tapegw plugin | the prebuilt pair in the release archive does not run (CPU other than x86_64, glibc older than 2.34), a git checkout without `vendor/` binaries, or a newer versitygw | `deploy/build_versitygw.sh` |

**LTFS.** `sudo ./deploy/ltfs_build.sh` installs the build dependencies with dnf (Rocky/RHEL/Alma 9, Fedora; tested on Rocky 9.4), apt-get (Debian 12, Ubuntu 22.04/24.04) or zypper (SUSE), the last two not tested yet. It fetches the source with its `uthash` submodule from [github.com/LinearTapeFileSystem/ltfs](https://github.com/LinearTapeFileSystem/ltfs), builds it and installs to `/usr/local/bin`. Options: `LTFS_REF=<tag or commit>` for a given version, `SRC=<dir>` for the source folder. Without access to github.com, clone the repository elsewhere with `git clone --recursive`, copy it to `/usr/local/src/ltfs` and run the script again. The full output goes to `/var/tmp/ltfs_build_<time>.log`. The old name `ltfs_build_rocky9.sh` still works.

**versitygw and the plugin.** `sudo ./deploy/build_versitygw.sh` installs git, gcc and make, downloads Go 1.26.0 to `/usr/local/go`, clones versitygw at the tested commit and builds versitygw and the plugin with the same toolchain and flags (a Go plugin only loads into the binary it was built with). It installs both into `/opt/tapegw/libexec`; restart tapegw afterwards when no tape job is running. Works on x86_64 and ARM64. Options:

- `VGW_REF=<commit or tag>`: another versitygw version (not tested with the plugin).
- `PREFIX=<dir>`: another installation folder than `/opt/tapegw`.
- `GOPROXY=direct`: when downloads from proxy.golang.org are blocked.
- `OUT=<dir>`: write the pair together with `SHA256SUMS` and `BUILD-INFO` into this folder instead of installing it.

**Own release archive.** From a git checkout: build the pair into `vendor/`, then pack the archive.

```
sudo OUT=$PWD/vendor ./deploy/build_versitygw.sh
./deploy/make_release.sh            # dist/tapegw-<version>.tar.gz and its .sha256
```

### Updates

Unpack the new archive and run its `./install.sh`. It replaces the program in `/opt/tapegw` and keeps `tapegw.toml`. The running gateway keeps the old version until `systemctl restart tapegw`; restart when no tape job is running. Check afterwards with `cat /opt/tapegw/VERSION` and `tapegw status`.

## Archiving with Starfish Storage

Starfish Storage writes to tapegw through an S3 archive target. Sources may be deleted only after tapegw shows both tape copies, because tapegw confirms an upload as soon as the data is in its disk cache.

### Archive target

In Starfish Storage: **Jobs** → **Archive targets** tab → **Add target** ([setup steps, OSNEXUS guide](https://blog.osnexus.com/2025/07/03/starfish-storage-with-quantastor/)). The Volumes → Devices page is only for cost reporting and needs no S3 settings.

| Field | Value |
| --- | --- |
| Target type | S3 |
| Target name | `tapegw` |
| Endpoint URL | `http://tapegw.example.org:8333` |
| Access key ID, Secret access key | `access_key`, `secret_key` from `/etc/tapegw/tapegw.toml` |
| Bucket name | `starfish` (create it first) |
| Destination path | empty, or a prefix such as `lustre` or `isilon` |
| Advanced options → Region name | `eu-central-1` (must match region in tapegw.toml; versitygw rejects any other region) |

> **Set much higher S3 timeouts than for disk storage.** A read of data that is only on tape waits for the robot, the mount and the positioning on the cartridge: usually a few minutes, longer when both drives are busy. tapegw holds such a request open for up to 1 hour (`recall_timeout_s`) before it answers 503 SlowDown. Typical client defaults (60 seconds read timeout, few retries) break off long before. Use a read timeout of 3600 seconds or more (or none), at least 3 to 8 retries with back-off, and keep the connect timeout short. For many files, restore the folder into the disk cache first; then reads run at disk speed.

Timeout and part size are set on the Starfish Storage command line ([parameter names, Storj guide](https://storj.dev/dcs/third-party-tools/starfish)):

```
sf archive-target update tapegw timeout=3600 retries=8 default_part_size=512MiB max_part_size=512MiB addressing_style=path
```

| Parameter | Value | Why |
| --- | --- | --- |
| `timeout` | `3600` | reads of tape-only files wait for a cartridge; the end of a large upload waits while tapegw joins the parts |
| `default_part_size`, `max_part_size` | `512MiB` | up to 10,000 parts, so archives up to about 5 TiB; a retry resends 512 MiB at most |
| `retries` | `8` | covers short interruptions |

The S3 limits are 10,000 parts per upload and 5 GiB per part; tapegw accepts objects up to 2 TiB, because an object never spans two cartridges.

### Bundling

With billions of files, files must be bundled before they reach tape: one object per file overloads the LTFS index on each cartridge, slows writing and makes restores slow. Target: tar archives of 10 to 50 GB, grouped by directory or project.

Starfish Storage support answered the open questions on 8 December 2026:

| Question | Answer from Starfish Storage | What it means here |
| --- | --- | --- |
| Does it record which file sits in which tarball, and at which byte offset? | Tarball: yes. With `sf archive start --tar` the job writes a result per source file that points to the tarball holding it. Byte offset: no. | A file is found through Starfish Storage without tapegw or tape. tapegw only sees the tarballs. |
| Does it upload the tarballs directly, without staging on disk? | Yes. It streams the tarball to S3, with no temporary file on disk. The default is gzip; `--no-gzip` writes uncompressed tarballs. | The size is unknown while streaming, so the part size sets the largest tarball: with `default_part_size=512MiB`, up to about 5 TiB, more than tapegw's 2 TiB limit. Keep tarballs below 2 TiB. LTO-9 drives compress by themselves; gzip still saves network, disk cache and bucket space, but use `--no-gzip` for data that is already compressed. |
| Can it restore a single file with a byte-range read? | **No range read: it downloads the entire tarball that contains the file, extracts it, and throws away the tar.** Restore speed and delay are set with `sf restore` options (`sf restore --help`). | Restoring one file reads its whole tarball from tape and through the disk cache. Keep tarballs moderate in size where single-file restores are common, and for many files from the same tarballs run `tapegw restore` first. |
| How is path-style addressing forced on the target? | With a key-value pair on the archive target: `addressing_style=path`, for example `sf archive-target add <name> s3 bucket-name=<bucket> addressing_style=path …` (`sf archive-target add --help`). | Set it on the target `tapegw` (command above). |

> **"Archived" does not mean stored on its own.** In Starfish Storage every file shows as archived, so users expect to get back just that file. With `sf archive start --tar` the file actually sits inside a tarball together with many other files, and the tarball is the only thing S3 and the tape know. **To restore one file, Starfish Storage downloads the entire tarball that contains it, extracts the file and throws the tar away.** From tape that means reading the whole tarball: a 50 GB tarball takes about 2 minutes of reading at 400 MB/s once the cartridge is mounted, plus transfer and extraction; a 1 TB tarball about 45 minutes.

### Test job

1. Create the bucket: `aws --endpoint-url http://tapegw.example.org:8333 s3 mb s3://starfish`.
2. Make sure at least two LTO-9 cartridges are prepared (Maintenance tab or `tapegw tapes list`).
3. In Starfish Storage, archive one test directory of a few GB to the target `tapegw`, without deleting the source.
4. In tapegw, check how the objects are named (one tar per directory, or one object per file) and, with versitygw\_request\_log = true for the test, that requests arrive path style (`PUT /starfish/…` in `journalctl -u tapegw`).
5. Write the test data to tape and check both copies:

```
tapegw flush
tapegw ls -r starfish/ | head                   # each object: cache+<tape1>,<tape2>
tapegw ls -r starfish/ | grep -c "cache only"   # must be 0 before any source is deleted
```

### When sources may be deleted

Only when no object of the job shows "cache only" any more. A batch starts at 1 TB or after 6 hours, so data can sit in the disk cache for up to 6 hours after Starfish Storage reports success. Either let Starfish Storage's delete step run a day later, or run `tapegw flush` and the check above first.

### Restoring

Starfish Storage restores read from tapegw. If the data is no longer in the disk cache, each read waits for a cartridge. For more than a few files, bring the folder back into the cache first, then run the Starfish Storage restore at disk speed:

> **A single-file restore in Starfish Storage reads the whole tarball.** It downloads the entire tarball that contains the file, extracts the file and throws the tar away. If the tarball is only on tape, the restore waits for the cartridge and then for the whole tarball to be read. For several files from the same tarballs, run `tapegw restore` on their folder first.

```
tapegw restore --wait starfish/<path>/
```

The Files tab on the web page does the same with **Restore this folder from tape**.

## Daily operation

The web page at `http://tapegw.example.org:8335/` shows everything an operator needs and offers the routine actions; the same is available on the command line.

### Monitoring

| Where | What it shows |
| --- | --- |
| Web page, **Overview** | stored data, disk cache, data waiting for tape, recalls, both drives, throughput, alerts, maintenance jobs, cartridge grid and table |
| Web page, **Files** | buckets and folders, each file's size and location (cache + tape, tape only, cache only), restore buttons |
| Web page, **Maintenance** | every cartridge with the actions that fit its state, offsite safety, job progress |
| Web page, **Logs** | the log files below, with a filter (barcode, bucket, key, error) and refresh every 5 s |
| `tapegw top` | full-screen terminal view; keys: `q` quit, arrows scroll, `s` sort, `r` reverse, `+`/`-` interval, `f` flush |
| `tapegw status`, `tapegw tapes list`, `tapegw jobs` | one-time summaries |
| `tapegw logs`, `journalctl -u tapegw -f` | the logs (see [Logs](#logs)) |

On port 8335, restore and maintenance actions work only with `ui_allow_restore` and `ui_allow_maintenance` set; everyone with the `ui_user` login can then use them. The admin port 8334 (localhost) always allows them.

### Logs

tapegw writes five log files to `/var/log/tapegw` (setting `log_dir`). At midnight each file is rotated and compressed with gzip, for example `tape.log.2026-12-12.gz`. Rotated files are kept for 12 years (`log_keep_days = 4383`) and then deleted. `zcat`, `zless` and `zgrep` read them directly, for example `zgrep 011216 /var/log/tapegw/tape.log.2026-*.gz`.

| File | `tapegw logs …` | What it holds |
| --- | --- | --- |
| `tapegw.log` | `tapegw` (default) | everything tapegw logs, the same as `journalctl -u tapegw` |
| `tape.log` | `tape` | the history of every cartridge and drive: loaded from slot, mounted (and why: write, recall, maintenance), formatted, write started and why (1 TB waiting, oldest file waited 6 h, or flush), written (objects, size, MB/s, copy set), read for clients (how many read ahead), unmounted with the index written, unloaded, state changes (new → active → full, retired, offsite), export and import, maintenance jobs, errors |
| `commands.log` | `commands` | every command tapegw runs on the library and drives: `mtx load/unload/transfer`, `mkltfs`, `ltfs`, `umount`, `ltfsck`, `sg_turs`, with exit code and run time; on failure also the command's output. The LTFS processes' own messages (`LTFS11031I Volume mounted …`) appear here too, LTFS errors and warnings as WARNING. Routine polls (`mtx status`, the drive-ready check during calibration) only appear when they fail or are slow, or with `--log-level debug` |
| `s3-access.log` | `s3` | one line per S3 request from versitygw, in the AWS server access log format: bucket, time, client IP, access key ID, operation (`s3_GetObject`, `s3_PutObject` …), key, status, bytes, time taken. Secrets and signatures are never logged |
| `recall.log` | `recall` | one line per object a client had to wait for while it was read from tape: result (`ok` or the S3 error), bucket, key, size, cartridge, waiting time; files brought in by [read-ahead](#many-files-at-once-recall-batching) are marked `readahead` |

Examples:

```
tapegw logs tape --tape 011216        # everything that happened to cartridge 011216
tapegw logs commands -n 100           # the last 100 library and LTFS commands
tapegw logs recall -f                 # follow what clients are waiting for
tapegw logs s3 --grep s3_GetObject    # S3 reads
tapegw logs tapegw --grep ERROR       # errors only
tapegw logs tape --tape 011216 --days 0   # the full history of 011216, all 12 years
```

`tapegw logs` looks back 30 days in the compressed files by default (`--days`, `0` = everything). The web page's Logs tab has a period selector (today, 7 days, 30 days, 1 year, 12 years).

**Disk space for 12 years.** Compressed logs take roughly a tenth of their plain size. `s3-access.log` is by far the largest: about 350 bytes per S3 request, so 100,000 requests a day come to about 3.5 MB a day compressed, or about 15 GB in 12 years. Starfish Storage archives large tar files, so the real number of requests is usually much lower. Check from time to time with `du -sh /var/log/tapegw`.

The web page's **Logs** tab shows the same files. On port 8335 it can be switched off with `ui_show_logs = false`, because the S3 log shows client IPs and access key IDs.

![Web page, Logs tab](images/webui-logs.png)

In a support case, collect the current files and the last week: `cd /var/log/tapegw && tar czf /root/tapegw-logs.tar.gz *.log $(ls -t *.gz | head -35)`.

### Routine

| When | Task |
| --- | --- |
| Daily | look at Alerts; check that the nightly catalog backup ran |
| When new cartridges arrive | `tapegw tapes add`, then **Prepare all blank cartridges** |
| Monthly | verify one or two full cartridges (about 17 hours each on one drive) |
| After a power loss or crash | **Check (ltfsck)** on every cartridge that was mounted |
| When a cartridge is full | send one copy of each full pair offsite (once an I/E slot exists) |

### Cartridge maintenance

| Action | Command | What it does |
| --- | --- | --- |
| Prepare | `tapegw tapes prepare <bc>` or `--all-new` | load a blank cartridge, wait while the drive calibrates it (up to about 2 hours), format it |
| Calibrate | `tapegw tapes calibrate <bc>` | only load and calibrate, no format |
| Verify | `tapegw tapes verify <bc>` | read every object and compare size and MD5 |
| Verify and repair | `tapegw tapes verify <bc> --repair` | also copy damaged objects again from their other cartridge |
| Check | `tapegw tapes check <bc>` | run ltfsck: checks and repairs the LTFS index |
| Retire / Reactivate | `tapegw tapes retire <bc>` / `reactivate` | stop or resume writing; the data is still read |
| Move data off | `tapegw tapes recopy <bc>` | move all objects to other cartridges through the disk cache; afterwards the cartridge is empty |
| Reformat | `tapegw tapes reformat <bc> --yes` | erase an empty cartridge and use it again; frees space of deleted files |
| Send offsite | `tapegw tapes export <bc> --location "…"` | move to an I/E slot and mark offsite; refused if it holds the last copy in the library of any object |
| Import | `tapegw tapes import <bc>` | after putting it into the I/E station: back to a slot and into use |

Maintenance jobs use one drive at a time, step aside when someone waits for a read from tape, and the tape writer leaves the cartridge alone meanwhile. With only two drives, a long verify blocks writing of new copies for its duration; run verifies when little is being archived.

### Offsite copies

Both copies of every object sit in the same library. For protection against loss of the library, one cartridge of each full pair goes to another building. `tapegw tapes offsite-candidates` (or the Offsite column in the Maintenance tab) shows which cartridges can leave safely. Offsite cartridges are never read or written; if every copy of a file is offsite, a read fails with the cartridge and its location. The partition needs an I/E magazine first; without it, `export` only marks the cartridge and the library's own Export function removes it.

**Copy 1 and copy 2 cartridges.** Since version 1.3.0 every cartridge belongs to one copy set: its first write decides whether it holds copy 1 or copy 2, and from then on it receives only that copy. Copy 1 of every object is on copy-1 cartridges, copy 2 on copy-2 cartridges. The web page groups the cartridge squares by copy set and labels every cartridge "Copy 1" (blue) or "Copy 2" (pink) in the tables and next to each file's cartridges in the Files tab; `tapegw top` and `tapegw tapes list` show a COPY column. Blank cartridges have no set yet and join whichever set needs space. This makes offsite storage simple: the copy-2 cartridges together are one complete copy of the archive. Existing cartridges get their set once at the first start of 1.3.0; `tapegw tapes copy-set <barcode> <n>` changes it by hand.

![Cartridges grouped by copy set on the web page](images/webui-copy-sets.png)

### Restores

- One file: download it; if it is only on tape, the download waits 1 to 3 minutes.
- A folder: `tapegw restore --wait <bucket>/<folder>/`, or **Restore this folder from tape** in the Files tab. Each cartridge is mounted once and read in order.
- A restore larger than the free disk cache is refused, because its first files would be evicted again before the last arrive.
- Restored files stay on disk for at least one hour, then until normal cache eviction.

### Buckets

Bucket names follow the S3 rules: 3 to 63 characters, lowercase letters, digits, dots and hyphens. `tapegw bucket rename <old> <new>` renames a bucket in the catalog in a second; nothing moves on tape. All clients must then use the new name.

## Backup of configuration and catalog

The catalog is the one thing that must not be lost: it maps every bucket and key to its cartridges. It lives in the PostgreSQL database `tapegw` and is dumped every night. The cartridges already hold two copies of every object.

### What to back up

| Item | Location | How often | Why |
| --- | --- | --- | --- |
| Catalog | PostgreSQL database `tapegw`, dumped to `/var/lib/pgsql/backups/tapegw/` | nightly (02:15), and after large archive jobs | maps keys to cartridges, records cartridge states, offsite locations and bucket renames |
| Configuration | `/etc/tapegw/tapegw.toml` | after every change | keys, paths, drive mapping, catalog URL |
| Software | `tapegw-<version>.tar.gz` (installed with its `install.sh`), `ltfs_build.sh` | each new version | reinstall the same version |
| Library record | i6000 **Reports → Library Configuration Record** | after library changes | partitions, drives, element addresses, control path |

The dump directory is separate from the other backup application's catalog backups in `/var/lib/pgsql/backups`. Do not store backups on `/data`: it holds the disk cache and fails together with it. The config file contains the S3 secret key, so keep its backup readable for root only.

### Nightly dump

`/etc/cron.d/tapegw-pgdump` keeps one dump per weekday (seven in rotation):

```
# daily dump of the tapegw catalog, one file per weekday
15 2 * * * postgres cd / && pg_dump -Fc tapegw > /var/lib/pgsql/backups/tapegw/tapegw-$(date +\%a).dump
```

The directory was created with `install -d -o postgres -g postgres -m 700 /var/lib/pgsql/backups/tapegw`. A dump is consistent while tapegw keeps running. Cron requires `\%` for a percent sign, and ignores the whole file if one line is not valid.

To get the dumps off the server, add `/var/lib/pgsql/backups/tapegw` and `/etc/tapegw` to the file list of a backup job that runs after 02:15.

### Checks

- Daily: a fresh file in `/var/lib/pgsql/backups/tapegw/`; `grep tapegw-pgdump /var/log/cron` shows the run.
- Readable: `pg_restore --list <dump> | grep -c "TABLE DATA"` prints 8.
- Monthly: restore the newest dump into a scratch database (`createdb tapegw_test && pg_restore -d tapegw_test <dump>`) and compare `select count(*) from objects` with the object count in `tapegw status`; then `dropdb tapegw_test`.
- Not covered by a dump: objects uploaded after it. Once on tape, they are listed in the manifests on their cartridges (see the recovery plan).

The old SQLite catalog `/var/lib/tapegw/catalog.sqlite` stays as it was on 7 December 2026, when the catalog moved to PostgreSQL. It no longer receives new objects; delete it once PostgreSQL has run without problems for a few weeks.

## Other S3 clients

Every S3 client works with the same settings as Starfish Storage: endpoint `http://tapegw.example.org:8333`, the key pair from the config, and path-style addressing.

> **Important for every client: raise the read timeout to 3600 seconds or more and allow retries.** Default timeouts of about 60 seconds are made for disk storage; a read from tape takes minutes. The settings for each client are in the table and examples below.

### Settings for every client

| Setting | Value | Note |
| --- | --- | --- |
| Endpoint | `http://tapegw.example.org:8333` | `https://` once TLS is set up |
| Access key / secret key | from `/etc/tapegw/tapegw.toml` | one key pair for all clients |
| Region | `eu-central-1` | must be exactly this; other regions are rejected |
| Addressing | path style | `http://tapegw.example.org:8333/<bucket>/<key>` |
| Signature | AWS Signature V4 | the default in current clients |
| Read timeout | 1 hour or more | a read from tape waits for a cartridge |
| Part size | 64 to 512 MiB | at most 10,000 parts per upload |
| Object size | 100 MB or more on average, at most 2 TiB | small files slow tape |

### rclone (Linux and Windows)

```
[tapegw]
type = s3
provider = Other
endpoint = http://tapegw.example.org:8333
access_key_id = <key>
secret_access_key = <secret>
region = eu-central-1
force_path_style = true
```

For bulk copies: `--transfers 16 --checkers 32 --s3-chunk-size 64M --s3-upload-concurrency 4`. Verify with `rclone check <source> tapegw:<bucket>/<path> --one-way`. Small files can be packed on the fly: `tar -cf - <dir> | rclone rcat tapegw:<bucket>/<dir>.tar --s3-chunk-size 256M`.

### AWS CLI

```
export AWS_ACCESS_KEY_ID=<key> AWS_SECRET_ACCESS_KEY=<secret> AWS_DEFAULT_REGION=eu-central-1
aws --endpoint-url http://tapegw.example.org:8333 s3 cp big.tar s3://starfish/2026/big.tar
```

In `~/.aws/config`, set `addressing_style = path` under `s3 =` and `cli_read_timeout = 0` (no limit) for reads from tape.

### Windows desktop clients

| Client | Licence | Settings |
| --- | --- | --- |
| [WinSCP](https://winscp.net) | free, open source | protocol Amazon S3, host `tapegw.example.org`, port 8333; Advanced → region, URL style Path |
| [Cyberduck](https://docs.cyberduck.io/protocols/s3/) | free | needs the "S3 (HTTP)" and "path style requests" connection profiles |
| [S3 Browser](https://s3browser.com/buypro.php) | free for personal use only; Pro licence for work | S3 compatible storage, endpoint `tapegw.example.org:8333`, path style |
| rclone with WinFsp | free | `rclone mount tapegw:<bucket> X:` gives a drive letter |

On a mounted drive letter, Windows Explorer opens files by itself for thumbnails and previews, which can start tape recalls nobody asked for. Use drive letters for uploads and for data still in the cache.

### Python (boto3)

```
import boto3
from botocore.config import Config
s3 = boto3.client("s3", endpoint_url="http://tapegw.example.org:8333",
                  aws_access_key_id="<key>", aws_secret_access_key="<secret>",
                  region_name="eu-central-1",
                  config=Config(s3={"addressing_style": "path"},
                                read_timeout=3600, retries={"max_attempts": 3}))
```

### Rules for all clients

- **Reading from tape.** A read of a tape-only file waits for the cartridge. After `recall_timeout_s` (1 hour) tapegw answers `503 SlowDown`; the client should retry. For many files, restore the folder first.
- **Bulk reads.** Send S3 `RestoreObject` requests for all files first, then download; each cartridge is then read once, in order.
- **Deleting is final.** No versioning, no trash. The tape copies stay on the cartridge as dead space until it is reformatted.
- **Not supported:** versioning, object lock, lifecycle rules, CopyObject (server-side copy or rename), changing tags after upload, customer-provided encryption keys.

## Recovery plan

Most failures lose no data: every object is in the disk cache, on two cartridges, or both. The real risks are a lost catalog without a backup, losing the disk cache before a batch reached tape, and losing the whole library while no copy is offsite.

| Failure | Data at risk | Recovery time | Procedure |
| --- | --- | --- | --- |
| Server dies, storage intact | none | hours | A |
| Catalog database lost or corrupt, dump exists | uploads since the last dump (still on tape) | about 1 hour | B |
| Catalog lost, no dump | none on tape, but manual work | days | C |
| Disk cache storage lost | uploads not yet on tape (up to 6 hours) | hours | D |
| One drive fails | none | minutes | E |
| One cartridge damaged | none while the other copy is readable | hours | F |
| Robot or library down | none; reads and writes pause | until repaired | G |
| Library or site destroyed | everything without an offsite copy | days, with offsite copies | H |
| PostgreSQL down | none; S3 pauses | minutes | I |
| versitygw keeps crashing | none; S3 pauses | minutes | J |

### A. Server replacement, storage intact

1. Install Linux (Rocky 9 here, or another distribution with systemd) and repeat detailed installation steps 3 to 5 (packages, LTFS, `install.sh`).
2. Install PostgreSQL, create the `tapegw` database (step 6) and restore the newest dump: `pg_restore -d tapegw /var/lib/pgsql/backups/tapegw/tapegw-<day>.dump`. If the old database disk survived, PostgreSQL brings it back by itself.
3. Zone both LTO-9 drives to the new server and repeat step 7: the `sg` numbers will differ.
4. Restore `/etc/tapegw/tapegw.toml` from the backup; correct `changer_device` and the `[[drive]]` blocks.
5. Mount the storage holding `cache_dir` at the same path.
6. `systemctl enable --now tapegw`. On startup tapegw compares catalog and cache and continues writing whatever was still waiting for tape.
7. Check: `tapegw status` shows the old object count and versitygw running; `tapegw tapes list` shows all cartridges; restore one tape-only file.

### B. Catalog restore from a dump

1. `systemctl stop tapegw` and wait until it has exited (it unmounts cartridges first).
2. Keep the damaged database for analysis: `sudo -u postgres psql -c "ALTER DATABASE tapegw RENAME TO tapegw_broken"`.
3. Create an empty one and restore the newest dump:

```
cd /
sudo -u postgres createdb -O root -E UTF8 -T template0 tapegw
pg_restore -d tapegw -h /run/postgresql /var/lib/pgsql/backups/tapegw/tapegw-<day>.dump
```

4. `systemctl start tapegw`. After a restore tapegw counts all objects once on start, because the dump was taken while it was running.
5. Objects uploaded after the dump are missing from listings. Rerun the Starfish Storage jobs for that period if the sources still exist; otherwise their data is on tape and listed in the cartridge manifests (see C).
6. Once everything is back: `sudo -u postgres dropdb tapegw_broken`.

### C. Rebuild without a catalog

Every cartridge carries the data under `objects/` and one JSON manifest per batch under `manifests/` (bucket, key, size, checksum, headers, path). `tapegw catalog rebuild` builds a new catalog from these manifests. It reads only the manifests, a few minutes per cartridge, using both drives.

1. Stop tapegw: `systemctl stop tapegw`.
2. Create an empty catalog: `sudo -u postgres createdb -O root -E UTF8 -T template0 tapegw_new`. The rebuild writes only into an empty catalog.
3. Test run: `tapegw catalog rebuild --to "postgresql://root@/tapegw_new?host=/run/postgresql" --dry-run` loads every cartridge in the library, reads its manifests and reports objects, copies and buckets, without writing anything.
4. Rebuild: the same command without `--dry-run`. A copy of every manifest is kept in `/var/lib/tapegw/rebuild-manifests/<time>/`.
5. Set `catalog_url` in `tapegw.toml` to the new database, check with `tapegw catalog info` and `tapegw ls -r <bucket>/ | head`, then start tapegw.

Options:

- `tapegw catalog rebuild 000001L9 000002L9 …` reads only these cartridges.
- `--from-dir DIR` reads manifests copied off cartridges instead of loading them, for example from offsite cartridges read on another computer with plain LTFS (any folder layout, such as `DIR/<barcode>/*.json`).
- `--rename OLD=NEW` puts a bucket that was renamed after its data was written under its new name.

How the new catalog is put together: the same object on two cartridges becomes two copies; for the same bucket and key the newest upload wins, and older versions count as dead space; files still in the disk cache are marked as cached. Cartridges not in the library become offsite, blank cartridges become new, and cartridges with object files but no manifest become retired with a note, so they are never formatted by accident.

Limits: the manifests record writes, not deletions or bucket renames, so deleted objects come back, and renamed buckets come back under their old names (unless `--rename` is given). Objects that were only in the disk cache and never reached tape are in no manifest. A rebuild is therefore the last resort after a dump restore (procedure B). Any single file can also be read without tapegw: find it in a manifest, write-protect the cartridge, mount it with plain LTFS and copy the file at its `path`.

### D. Disk cache lost

1. Repair the storage, recreate `cache_dir`, start the service. Objects with tape copies are read from tape when needed.
2. List the objects that had not reached tape yet and are now gone:

```
psql -d tapegw -h /run/postgresql -c "select bucket, key from objects where ncopies = 0"
```

3. Rerun the Starfish Storage jobs for those files, then delete the remaining dead entries with an S3 delete.

To shorten this window, lower `batch_max_age_s` (default 6 hours), at the cost of more cartridge mounts, or run `tapegw flush` after each large archive job.

### E. Drive failure

1. tapegw pauses a failing drive and carries on with the other. Mark the drive offline in the library web interface.
2. With one drive left, both copies cannot be written at the same time: set `copy_mode = "sequential"` and `max_writers = 1`, restart, and set them back after the repair.
3. After the replacement, the library keeps the logical serial number (Drive SN Spoofing is on). Check the drive mapping again (detailed installation step 6) and restart.

### F. Damaged cartridge

1. Reads switch to the other copy automatically; the log and the verify result name the cartridge.
2. Damage in a few files: **Verify and repair** (`tapegw tapes verify <bc> --repair`) copies the damaged objects again from their other cartridge.
3. A cartridge that keeps failing: **Move data off** (`tapegw tapes recopy <bc>`). It retires the cartridge and gives every object on it a new copy on another cartridge. Then take the cartridge out of the library.
4. After a power loss during a write, run **Check (ltfsck)** on every cartridge that was mounted.

### G. Robot or library down

Uploads continue into the disk cache until it is full of data not yet on tape; then tapegw answers `503 SlowDown` and clients retry. Reads of tape-only files fail until the library is back. tapegw resumes on its own when the changer answers again.

### H. Library or site loss

Without offsite copies, a fire or flood in the library room destroys both copies. With one cartridge of each full pair offsite (Daily operation, Offsite copies), recovery works like this:

1. Provide a library or a single LTO-9 drive with LTFS, and a server with tapegw (procedure A).
2. Restore the catalog from the off-server backup (procedure B), or rebuild it from the offsite cartridges' manifests (procedure C).
3. Import the offsite cartridges (`tapegw tapes import`); retire the lost cartridges; their objects are then read from the offsite copies.
4. Recopy to create second copies again.

### I. PostgreSQL down

tapegw keeps running and reconnects by itself when PostgreSQL is back; S3 requests fail with errors meanwhile and clients retry. The other backup application is affected the same way, because both catalogs share the instance.

1. `systemctl status postgresql` and `journalctl -u postgresql -n 50`; a full disk under `/var/lib/pgsql` is the usual cause.
2. `systemctl start postgresql`.
3. Check: `tapegw status` shows the catalog line and the object count; `aws s3 ls s3://starfish …` lists the bucket.

### J. versitygw keeps crashing

tapegw restarts versitygw by itself, waiting up to 30 seconds between attempts; `tapegw status` counts the restarts.

1. `journalctl -u tapegw | grep tapegw.versitygw | tail -30` shows versitygw's own messages.
2. Usual causes: port 8333 taken by another program (`ss -ltnp | grep 8333`), a wrong `tls_cert`/`tls_key` path, or a versitygw and plugin pair that does not match after a manual rebuild (install.sh always installs the matching prebuilt pair).
3. Emergency fallback without versitygw: set `s3_frontend = "builtin"` in `tapegw.toml` and restart; tapegw then serves S3 itself on the same port, with the same catalog and keys. Switch back after the fix.

## Reference

### Files

| Path | Content |
| --- | --- |
| `/opt/tapegw` | tapegw program code (Python 3.11+), installer, uninstaller, VERSION |
| `/opt/tapegw/libexec/versitygw`, `tapegw.so` | versitygw and the tapegw plugin, prebuilt as a matching pair; `BUILD-INFO` beside them |
| `/usr/local/bin/tapegw` | command line |
| `/etc/systemd/system/tapegw.service` | service unit, written by install.sh |
| `/etc/tapegw/tapegw.toml` | configuration, including the S3 secret key and the ui password |
| `/etc/tapegw/tapegw.example.toml` | example with every setting, from install.sh |
| PostgreSQL database `tapegw` | catalog: objects, copies, cartridges, buckets, uploads |
| `/var/lib/pgsql/backups/tapegw/` | nightly catalog dumps, one per weekday |
| `/etc/cron.d/tapegw-pgdump` | the dump job |
| `/var/lib/tapegw` | lock file, plugin config; the old SQLite catalog from before 7 December 2026 |
| `/run/tapegw/backend.sock` | socket between the plugin and tapegw (root only) |
| `/data/tapegw-cache` | disk cache |
| `/mnt/ltfs/drive0`, `/mnt/ltfs/drive1` | LTFS mount points while a cartridge is loaded |
| `/var/log/tapegw` | log files: tapegw, tape, commands, s3-access, recall (see [Logs](#logs)) |
| `/root/tapegw-pre-rpm` | files of the first hand-installed setup; can be deleted |

### Devices

| Device | Value |
| --- | --- |
| Changer (robot) | `/dev/sg11` |
| Drive index 0 | IBM LTO-9, serial 10WT000001, `/dev/sg25` (order to be confirmed) |
| Drive index 1 | IBM LTO-9, serial 10WT000002, `/dev/sg26` |
| Slots | 24, no I/E slot assigned yet |

### Ports

| Port | Purpose | Reach |
| --- | --- | --- |
| 8333 | S3 for Starfish Storage and other clients (versitygw) | network, `http://tapegw.example.org:8333` |
| 8335 | web page (read-only, login; restore and maintenance per flag) | network, tape admins only |
| 8334 | admin API used by the command line | localhost only |
| 5432 | PostgreSQL (shared with another backup application), used over the socket `/run/postgresql` | localhost only |

### Software versions

| Part | Version |
| --- | --- |
| tapegw | 1.5.3, tar archive with `install.sh` |
| versitygw | commit 5c08868 (4 December 2026), Go 1.26.0, built with `-tags noasm` |
| PostgreSQL | 13.16 (Rocky 9); Python driver `python3.11-psycopg2` 2.9.3 |
| LTFS | 2.4.9.1, open source |

### Where the code comes from

Everything that touches the tape is open source. No vendor tape driver is used: the drives and the robot are reached through the Linux SCSI generic driver (`/dev/sg*`).

**Tape and library drivers and tools**

| Part | Role here | Source | License |
| --- | --- | --- | --- |
| Linux kernel: `sg` (SCSI generic), Fibre Channel HBA driver | access to the drives and the changer over Fibre Channel | Rocky Linux 9 kernel, upstream [kernel.org](https://www.kernel.org) | GPL-2.0 |
| mtx | robot control: inventory, load, unload, move | Rocky package `mtx`, upstream [sourceforge.net/projects/mtx](https://sourceforge.net/projects/mtx) | GPL-2.0 |
| sg3\_utils (`sg_turs`, `sg_inq`) | drive ready checks, device inquiry | Rocky package `sg3_utils`, upstream [github.com/doug-gilbert/sg3\_utils](https://github.com/doug-gilbert/sg3_utils) | BSD / GPL |
| lsscsi, FUSE | device list; file system in user space for the LTFS mount | Rocky packages `lsscsi`, `fuse` | GPL / LGPL |

The IBM `lin_tape` driver and IBM's packaged LTFS are not needed.

**LTFS**

| Part | Source | License |
| --- | --- | --- |
| `ltfs`, `mkltfs`, `ltfsck` 2.4.9.1 | the SNIA reference implementation, [github.com/LinearTapeFileSystem/ltfs](https://github.com/LinearTapeFileSystem/ltfs), built on the server by `ltfs_build.sh` (fetches the source and its `uthash` submodule, builds, installs to `/usr/local/bin`) | BSD |
| Format specification | ISO/IEC 20919:2021, from the SNIA LTFS specification 2.5.1 | open standard |

**S3 server and tapegw**

| Part | Source | License |
| --- | --- | --- |
| tapegw (catalog, cache, tape writer, recall, maintenance, web page, CLI) | written for this project in Python 3.11, standard library only; source archive `tapegw-1.5.3.tar.gz`, installed in `/opt/tapegw/tapegw` | own code |
| tapegw's own S3 server (`s3_frontend = "builtin"`) | `tapegw/s3server.py` and `tapegw/s3auth.py` in the same archive; written for tapegw from Amazon's public [S3 API reference](https://docs.aws.amazon.com/AmazonS3/latest/API/Welcome.html) and [Signature Version 4](https://docs.aws.amazon.com/AmazonS3/latest/API/sig-v4-authenticating-requests.html) documentation; no code copied from other S3 projects | own code |
| versitygw (`s3_frontend = "versitygw"`) | [github.com/versity/versitygw](https://github.com/versity/versitygw), commit 5c08868, shipped prebuilt in the archive (vendor/); licence files in `/opt/tapegw/licenses/` | Apache-2.0 |
| tapegw plugin for versitygw | Go source in `versitygw-plugin/` of the source archive and in `/opt/tapegw/versitygw-plugin` | own code |
| PostgreSQL and its Python driver | Rocky packages `postgresql-server`, `python3.11-psycopg2` | PostgreSQL License / LGPL |

The tapegw source exists only as the archive and in `/opt/tapegw`. Keep the archive of every installed version (see Backup), or put the source into an internal Git repository.

### Compatibility

What works with tapegw, what does not, and where the real limits are. "Tested" means used on tapegw; everything else follows from the specifications and the vendors' lists.

**S3 gateway**

| Area | Works | Does not work |
| --- | --- | --- |
| Clients | any client that signs with AWS Signature Version 4: Starfish Storage, AWS CLI and SDKs, rclone, WinSCP (tested: Starfish Storage, AWS CLI) | clients that only speak Signature Version 2 |
| Addressing | path style, `http://tapegw.example.org:8333/<bucket>/<key>` | virtual-hosted style (`<bucket>.host`) is not set up |
| Region | the `region` in `tapegw.toml` (`eu-central-1`); the client must send the same | any other region: versitygw refuses the request |
| Buckets | create, list, head, delete; ACL, policy, ownership, CORS, website and tags are stored | versioning (always off), object lock, lifecycle rules, replication, notifications |
| Objects | PUT, GET with byte ranges, HEAD, DELETE, multi-delete, list (v1 and v2, prefix and delimiter), object attributes, tags set at upload, checksums, RestoreObject | server-side copy (CopyObject, UploadPartCopy), changing tags after upload, S3 Select, storage-class transitions |
| Multipart | create, upload part, list parts, list uploads, complete, abort; up to 10,000 parts | — |
| Object size | up to 2 TiB (`max_object_bytes`), because an object never spans two cartridges; a single PUT up to 5 GiB, larger objects by multipart | objects over 2 TiB: split them, e.g. as several tar parts |
| Data on tape only | GET waits for the recall (up to `recall_timeout_s`, 1 hour), then answers 503 SlowDown and the client retries; RestoreObject starts the recall ahead of time | clients with short timeouts and no retries |
| Accounts | one root key pair from `tapegw.toml`; more users through versitygw's IAM (`--iam-dir` in `versitygw_args`) | — |

**LTFS**

| Area | Compatibility |
| --- | --- |
| Format | written by the open-source reference LTFS 2.4.9.1; the format is the SNIA LTFS specification, published as ISO/IEC 20919 |
| Reading elsewhere | any current LTFS implementation reads the cartridges without tapegw: the open-source LTFS (Linux, macOS), IBM Storage Archive Single Drive Edition, HPE StoreOpen with LTFS (Windows, macOS, Linux), Quantum LTFS (Linux, macOS; Quantum stopped its Windows version in 2023). Check the vendor's current list for the operating system version. |
| What is on a cartridge | `objects/<xx>/<id>` (the object data, byte for byte) and `manifests/*.json` (bucket, key, size and checksum of every object); with the manifests, objects can be copied back by hand |
| Mounting elsewhere | mount read-only (`ltfs -o ro` or the vendor's equivalent): changes made outside tapegw are not in the catalog |
| Files per cartridge | LTFS keeps the whole index of a cartridge in memory and reads it at every mount; millions of small files on one cartridge make mounts slow and memory-hungry. Bundles (tar) keep the count low. |
| Not used | LTFS on WORM cartridges, drive encryption |

**Tape drives, media and library**

| Area | Compatibility |
| --- | --- |
| Driver | the Linux SCSI generic driver (`sg`) for drives and robot; no vendor driver (IBM `lin_tape` not needed) |
| Drives | the drives the open-source LTFS lists: IBM LTO-5 to LTO-9 and IBM TS1140 to TS1160; HPE LTO-5 to LTO-9 and Quantum half-height LTO-5 to LTO-9 are listed without a tested firmware level. Tested: IBM LTO-9 full-height, Fibre Channel. |
| Interface | Fibre Channel or SAS; every drive must appear exactly once on the host (zone one HBA port per drive) |
| Media in an LTO-9 drive | LTO-9 (L9, 18 TB) and LTO-8 (L8, 12 TB) read and write; LTO-7 and LTO-7 Type M (M8) cannot be used. Use one cartridge type per installation: `tape_capacity_bytes` and `barcode_regex` (here L9 only) describe one type. |
| LTO-10 | LTO-10 drives cannot read or write LTO-9 cartridges. Keep LTO-9 drives for as long as LTO-9 cartridges must be read; a later move to LTO-10 means copying all data onto new cartridges, and LTO-10 is not tested with tapegw. |
| Library | any SCSI medium changer that `mtx` controls (Quantum, IBM, HPE, Spectra and others), or any robot through the `script` changer driver; one library partition per tapegw. Tested: Quantum Scalar i6000, one LTO-9 partition. |
| Server | Linux x86\_64 with systemd; Python 3.11 or newer; glibc 2.34 or newer for the included versitygw. Windows and macOS cannot run tapegw. |

**Tape libraries**

tapegw does not depend on the library brand. It drives the robot with `mtx`, which uses only the standard SCSI Media Changer commands (SMC). A library works when it meets these five conditions:

- The robot appears on the server as a SCSI medium changer (`lsscsi -g` shows `mediumx` with a `/dev/sgN`), over Fibre Channel or SAS, either through its own port or as a LUN behind a drive.
- `mtx -f /dev/sgN status` lists the drives, the slots and the barcodes. If that works, tapegw works.
- It has a barcode reader, and the cartridges carry barcode labels (here `xxxxxxL9`).
- The drives are LTO drives that LTFS supports (see the drive rows above), and each drive appears exactly once on the server.
- The partition and its drives belong to tapegw alone, not shared with another backup application.

| Library | Status |
| --- | --- |
| Quantum Scalar i6000 | tested here (one LTO-9 partition, 2 IBM LTO-9 FC drives) |
| Quantum Scalar i3, i6, i7 RAPTOR, SuperLoader 3 | expected to work: same SCSI changer interface as the i6000 |
| IBM TS2900, TS4300, TS4500, Diamondback; Dell PowerVault TL1000 and ML3 (IBM-built) | expected to work with IBM LTO drives, the drives LTFS supports best; IBM's path failover needs the IBM driver and is not used |
| HPE StoreEver MSL 1/8 G2, MSL3040, MSL6480 | expected to work; LTFS lists HPE LTO drives without a tested firmware level, so run a pilot first |
| Spectra Logic Stack, Cube, T950, TFinity | expected to work through their SCSI changer interface; test with IBM LTO drives |
| Oracle StorageTek SL3000, SL8500 | only through ACSLS's SCSI media changer function; not tested |
| Libraries reachable only through a vendor web or REST interface | no SCSI changer: possible only with the `script` changer driver, which has to be written for that interface |
| Standalone drives and desktop drives without a robot | not suitable for tapegw (no robot to load cartridges); they can still read the cartridges with LTFS |

"Expected to work" means the library offers the standard SCSI changer that `mtx` needs; it has not been run with tapegw. Before production, run `mtx status`, `tapegw tapes add`, one `tapegw flush` and one recall on the new library.

**Disk cache: is the size unlimited?**

There is no fixed limit in tapegw: `cache_max_bytes` takes any size, and the cache grows with the file system under `cache_dir` (XFS allows up to 8 EiB). Four things set the real limit:

- tapegw counts cache use from its catalog and does not check the free space on the disk. Set `cache_max_bytes` a little below the file system size (about 95 %) and keep other data off that file system.
- Data that is not yet on tape is never evicted. If no cartridge can be written (no blank cartridge, drives down), the cache fills up and new uploads get 503 SlowDown until a batch has gone to tape.
- The cache should hold at least a few batches (`batch_min_bytes`, 1 TB) plus the largest object, so uploads continue while a batch is written.
- Speed matters more than size: the cache must feed two drives at up to 400 MB/s each while uploads arrive.

In this installation: 100 TB on `/data/tapegw-cache`.

**Number of LTO-9 cartridges: is it unlimited?**

In tapegw, yes: the catalog has no limit on cartridges, and barcodes (6 characters plus `L9`) allow over two billion names. The limits are physical:

- Only cartridges in the library partition can be written or recalled without help. Today that is 24 slots, about 210 TB of data with two copies. More slots are added to the partition in the i6000 configuration; tapegw finds new cartridges at the next inventory (`tapegw tapes add`).
- Cartridges taken out (offsite, or a full shelf) stay in the catalog with all their objects. A recall from such a cartridge waits until it is imported through the I/E slot.
- PostgreSQL holds the catalog for any number of cartridges and billions of objects (see Limits).

### Limits

- Capacity: 24 cartridges × 18 TB native, with two copies, hold about 210 TB of data. More slots must be added to the partition before growing toward 2000 TB.
- Largest object: 2 TiB. S3 multipart: up to 10,000 parts of at most 5 GiB each. In short, keep each object below 2 TiB, and when streaming tar archives, set the size or part size on the client.
- Throughput: two LTO-9 drives write one batch in parallel to two cartridges at up to 400 MB/s each; a recall waits for a free drive and, on a new cartridge, for LTO-9 calibration (up to 2 hours, once per cartridge).
- Catalog: PostgreSQL is fit for billions of objects (plan about 1 TB of database disk per billion, plus room for the dumps); tapegw records objects, not the single files inside bundles, so the file-level index stays in the data mover (here Starfish Storage).
- S3 keys: one root key pair from `tapegw.toml`. It also opens versitygw's admin functions on port 8333; separate accounts for other users would need versitygw's `--iam-dir` (`versitygw_args`).

### Open items

- Confirm the drive order from the element addresses in the library configuration report.
- First write to LTO-9: `tapegw flush`, with calibration of each new cartridge on first load; then a recall test.
- Add `/var/lib/pgsql/backups/tapegw` and `/etc/tapegw` to a backup job, so the catalog dumps leave the server.
- Set up the DNS name `tapegw.example.org` for the server (recommended instead of renaming the host).
- Assign an I/E slot to the partition for export and import of offsite cartridges.
- HTTPS on port 8333 is not configured; traffic is plain HTTP in the server network.
- Code fixes noted but not done: regular cleanup of the cache `tmp/` folder, removal of cache files without a catalog entry, space reservation for uploads in progress, atomic multipart part files.
