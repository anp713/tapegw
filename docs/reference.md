# tapegw: an S3 gateway in front of an LTFS tape library

Python 3.11+, standard library only. Built for a Quantum Scalar i6000 with IBM LTO-7 Fibre Channel drives, but the
library layer is pluggable (`mtx`, your own script, or a built-in fake for testing).

```
 S3 clients ──HTTP──► tapegw ──► disk cache (NVMe/RAID) ──batched writes──► LTFS tapes
 (aws cli, rclone,     │  catalog.sqlite                   ◄──recall by tape── (mtx + ltfs)
  boto3, ...)          └─ admin API / CLI
```

## How it behaves

* **PUT** lands on the disk cache and is acknowledged immediately. Nothing is on tape yet, so size the
  cache for your ingest bursts and the time until the next batch.
* **Migration** writes to tape in batches (the reason is logged in `tape.log`: `write started: … reason: …`): when `batch_min_bytes` (default 1 TB) is staged, when the oldest staged
  object is `batch_max_age_s` old, or on `tapegw flush`. One batch = one cartridge mount, written
  sequentially in a single pass. With `copies = 2` every object goes to two *different* cartridges.
  Each tape also gets a JSON manifest (`manifests/`) and objects are stored as `objects/<xx>/<id>`.
* **Eviction.** An object is only evictable once it has `copies` tape copies. LRU, with
  `min_residency_s` protection. If the cache is full of data that is not yet safe on tape, PUTs get
  `503 SlowDown` (clients retry) and a flush is triggered.
* **GET** of a cached object is plain disk speed. GET of a tape-only object **blocks** while the robot
  loads the cartridge and the file is staged to disk, then streams (the "transparent" mode you chose).
  Concurrent requests for the same cartridge share one mount and are read in tape order.
  If a copy is unreadable (size/MD5 mismatch, I/O error), the next copy is tried.
  A cartridge that is not in the library fails immediately with `503` naming the barcode.
* **HEAD / LIST** are served from the catalog and never touch tape.
* **Recall batching**: requests for an unloaded cartridge are collected for up to `recall_gather_s` (15 s;
  earlier once no new request came for `recall_quiet_s`, 3 s). Then the cartridge that serves the most
  waiting requests (first or second copy) is mounted, the other requests move onto it, and it is read in
  tape order, client-waited requests first.
* **Read-ahead** (`recall_readahead = true`): a GET of a tape-only object also queues the rest of its folder
  (`bucket/dir/`, with subfolders) that lies on the same cartridge, up to `recall_readahead_max_bytes`
  (100 GiB, at most cache_max_bytes/4) and `recall_readahead_max_objects` (10000). Read-ahead is cancelled
  when a client waits for another cartridge and every recall worker is busy. `POST ?restore` and restore
  jobs do not trigger read-ahead.
* `POST /bucket/key?restore` is accepted as a **prefetch hint**: it queues the recall and returns 202,
  so batch jobs can request thousands of files first and let each tape be mounted once.
* Up to `max_writers` batches are written **in parallel**, each to its own cartridge in its own drive
  (default: number of drives minus one, so with your 3 drives two write while one stays free for recalls).
  A big backlog is split across the free writers; objects and cartridges are claimed under a lock so two
  writers never take the same object or tape. A writer also yields its drive between files if a recall is waiting.

**Client timeouts matter.** A cold GET can take minutes (robot + LTFS mount + seek), longer on the
a long seek on a nearly full 6 TB cartridge. Raise client read timeouts:
`aws s3 cp --cli-read-timeout 0 ...`, boto3 `Config(read_timeout=3600, retries={"max_attempts": 1})`,
rclone `--timeout 1h`. `recall_timeout_s` bounds the server side; after it the client gets 503 and the
recall carries on in the background, so a retry is then fast.

## Install and run

```bash
sudo mkdir -p /opt/tapegw /etc/tapegw && sudo cp -r tapegw /opt/tapegw/
sudo cp deploy/tapegw.example.toml /etc/tapegw/tapegw.toml     # edit it
sudo cp deploy/tapegw.service /etc/systemd/system/ && sudo systemctl enable --now tapegw
```

Prerequisites on the server: `mtx`, an LTFS implementation (`ltfs`, `mkltfs`, `ltfsck`), FUSE (`fusermount`),
`pgrep` (only if `ltfs_foreground = false`).

### Which LTFS to use with IBM LTO-7 Fibre Channel drives

Use **IBM Spectrum Archive Single Drive Edition** (or the open-source LTFS it is built from): IBM lists
SAS or Fibre Channel HBAs for its LTO-5 to LTO-8 drives, and its support matrix covers LTO-5 through LTO-9
with SAS/FC/RoCE HBAs. Recent releases need no separate IBM tape driver and open drives through the Linux sg
driver (`ltfs -o devname=/dev/sgN`). The Library Edition is not used: tapegw does its own robot control.

Quantum's own LTFS User's Guide (6-67105-08, June 2024) mentions only SAS drives and does not list FC, so it is
the less obvious choice for FC drives; its option documentation is nevertheless what most of the notes below
are checked against, and the two implementations share the same options (`mkltfs`, `ltfs`, `ltfsck`).

* Check the IBM Spectrum Archive SDE support matrix for your release against your Linux distribution and your
  HBA (the matrix points to the SSIC for HBA/drive/OS combinations).
* Each FC drive must appear **exactly once** on the host (one zone/HBA port per drive), otherwise one drive
  shows up as several `/dev/sgN` devices.
* The open-source LTFS README recommends `options sg def_reserved_size=1048576` in `/etc/modprobe.d/sg.conf`,
  and says not to touch the `st` devices (no `mt`, no other tape software) while LTFS has a tape mounted.
* One drive per HBA path, not shared between hosts.
* The LTFS guides do not cover libraries or changers: `mtx`/script control is entirely on tapegw's side.

What the guide says that shaped the implementation:

| From the guide | What tapegw does |
|---|---|
| `umount`/`fusermount -u` returns before the drive finishes writing; do not move the cartridge until tape activity stops | runs `ltfs -f` and waits for that process to exit (or polls for it with `ltfs_foreground = false`) before the robot touches the cartridge |
| `mkltfs -s` takes a 6-character serial; `-f` force-reformats | passes the first 6 chars of the barcode as serial, never passes `-f`, and only ever formats tapes you registered as blank |
| a cartridge that passed the early-warning point mounts read-only from then on (reformat or `ltfsck` rollback clears it); remaining space is reserved for the index | a read-only mount (or EROFS/ENOSPC while writing) marks the tape full and the batch moves to another cartridge |
| `sync_type`: `time@5` (default), `close`, `unmount` | example config uses `unmount` (see the comments there) |
| `-o eject`, `-o device_list`, `ltfsck`, `-o release_device`, `-o work_directory` | documented in the example config; `ltfs_eject_on_unmount` makes the robot return the cartridge after each unmount |
| file names: avoid `* ? < > : " | / \`; no symlinks/hard links | tape files are named by hex object ID, never by the S3 key (keys live in the catalog and in manifests) |

The guide does **not** document `-f` or `noatime`, so `noatime` is not used and `-f` is flagged in the config:
check `ltfs -a` on your build.

### Mapping drives (do this carefully)

1. `lsscsi -g` shows the changer (`mediumx`) and tape drives with their `/dev/sgN` / `/dev/stN`.
2. `mtx -f <changer> status` lists `Data Transfer Element 0..N-1`. Which SCSI device is which element
   is not guaranteed to match the order. Load a tape into element 0 (`mtx -f <changer> load <slot> 0`),
   and see which device LTFS can open it on: `ltfs -o device_list` prints every drive with its **serial number**;
   compare those with the drive serials shown in the i6000 web GUI. Do not use `mt`/`st` devices while LTFS runs.
3. Put the right `devname` in each `[[drive]]`. A wrong mapping makes LTFS mount an empty drive.

### Registering tapes

Tapes are never touched until you register them, so cartridges that hold other data are safe.

```bash
tapegw -c /etc/tapegw/tapegw.toml tapes list              # shows library tapes that are not registered
tapegw tapes add 000101L7 000102L7 ...                    # blank: formatted with mkltfs on first use
                                                          #   (requires auto_format = true)
tapegw tapes add --formatted 000103L7                     # already LTFS-formatted by you
tapegw status ; tapegw flush
```

Only tapes in state `new` are ever formatted, and only if `auto_format = true`.

### Using it

```bash
export AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=...
aws --endpoint-url http://gw:8333 s3 mb s3://archive
aws --endpoint-url http://gw:8333 s3 cp bigfile.tar s3://archive/2026/ --cli-read-timeout 0
aws --endpoint-url http://gw:8333 s3 ls s3://archive/2026/
```

## Plugging in Quantum's own tooling

Set `changer_driver = "script"` and `changer_script` to an executable that implements:

| Call | Must do |
|---|---|
| `script inventory` | print JSON: `{"slots": {"000001L7": 12}, "drives": {"0": "000003L7", "1": null}, "drive_source": {"0": 14}}` |
| `script load <barcode> <drive>` | move the cartridge into the drive; exit 0 when finished |
| `script unload <drive> [<slot>]` | move it back to storage; exit 0 when finished |

Any non-zero exit is a failure (stderr is logged). `ltfs_mount_cmd`, `ltfs_umount_cmd` and
`ltfs_format_cmd` are templates, so a different LTFS build or wrapper drops in the same way.

## Operations notes

* **Back up `catalog.sqlite`** (`sqlite3 catalog.sqlite ".backup /safe/place/catalog.bak"`, e.g. nightly).
  It is the only place that maps keys to tapes. If it is lost, `tapegw catalog rebuild` builds a new one
  from the per-tape manifests (see "Rebuilding the catalog from tape").
* Deleting or overwriting an object does **not** free tape space (tape is append-only). The space is
  tracked as `dead_bytes` per tape (`tapes list`); reclaiming it needs a repack job (not included).
* Objects never span tapes; `max_object_bytes` (default 4 TiB) must be below the tape capacity.
* LTFS is slow with huge numbers of tiny files. If you store many small objects, bundle them (tar/zip)
  before upload, or add an archive-packing layer.
* Keep `admin_listen` on loopback. Put TLS in front of the S3 port (or set `tls_cert`/`tls_key`).
* Run one gateway per library. There is no clustering or failover.

## Scaling and sizing (100 TB disk cache, 2000 TB of LTO-7, 3 drives)

### Capacity and throughput arithmetic

| | |
|---|---|
| Cartridges | 2000 TB / 6 TB native = **334 cartridges** (if "2000 TB" is raw tape). With `copies = 2` the same 334 cartridges hold 1000 TB of unique data. Make sure the i6000 has the slots (and licences) for them plus spares. |
| Write speed per drive | LTO-7 native up to 300 MB/s |
| With `max_writers = 2` (3 drives, 1 kept for recalls) | 600 MB/s = **51.8 TB/day** theoretical; 3 writers: 900 MB/s = 77.8 TB/day |
| Sustained ingest the tape side can absorb | 600 MB/s divided by `copies`: **600 MB/s with 1 copy, 300 MB/s with 2 copies** (about 52 / 26 TB/day theoretical; plan on 60-70 % of that for mounts, seeks and LTFS overhead) |
| Filling 2000 TB of cartridges | 2000 TB / 600 MB/s = 38.6 days theoretical, plan on 8-9 weeks |
| Cache | 100 TB is 5 % of the raw tape capacity (10 % of the unique data with 2 copies). It is a write buffer first and a read cache second. |
| Burst absorption | the cache fills at (ingest rate - tape drain rate). At a sustained 1 GB/s of ingest: about **40 hours** to fill with 2 copies (net 0.7 GB/s), about 70 hours with 1 copy (net 0.4 GB/s). When it is full of data not yet on tape, PUTs get `503 SlowDown`. |
| Cold reads | one drive is left for recalls: up to 300 MB/s once the right tape is mounted, but a random cold request is dominated by robot move + LTFS mount + seek (minutes, measure yours in the pilot). If one visit to a cartridge costs about 3 minutes, a drive does about 20 visits per hour, so **batch recalls with `POST ?restore`** and ask for many files per tape. |
| Reading everything back | 3 drives x 300 MB/s = 78 TB/day theoretical: about 26 days for 2000 TB |

The cache disks must deliver (writer streams + incoming PUTs + recall staging + client GETs) at the same time:
two writers alone read about 600 MB/s sequentially.

### What was measured (software only, 2 vCPU sandbox, fake tape library, loopback)

| | Result |
|---|---|
| PUT throughput | 407 MB/s with one stream, about 600 MB/s with 4-8 streams. CPU-bound on the MD5 that S3 ETags need; more cores help. A client-sent SHA-256 payload hash (SigV4 without UNSIGNED-PAYLOAD) is verified too and cuts this to about 320 MB/s, so use UNSIGNED-PAYLOAD or aws-chunked over TLS for bulk loads. |
| GET from the disk cache | 1.2-1.6 GB/s |
| Small objects (1 KiB PUTs) | about 675 objects/s (one catalog write per PUT) |
| Catalog with 3 million objects, 4.2 million tape copies, 1.9 GB | open 0.3 s; status 15 ms; "is a batch due" poll 16 ms; tape selection 3 ms; eviction candidates 21 ms; PUT metadata write 2 ms; lookup by key < 1 ms; fetching 200 000 objects for one batch 1.4 s (once per batch). |

The catalog work per request or planning pass does **not** grow with the number of objects: object count,
bytes and cache bytes are counters, "what still needs a tape copy" is a covering-index range scan of just those
rows, and tape selection does not count objects. (An earlier version scanned every cached object on each PUT and
each 5-second planning poll: 123 ms and 2 s at 3 million objects. Catalogs from that version migrate automatically on
first start.) The startup counters cost one scan (0.3 s at 3 million rows).

### Where it stops scaling

* **Object size is the real limit.** Every S3 object is one LTFS file. 2000 TB at an average of 100 MB is 20 million
  objects (catalog about 13 GB, fine). At 1 MB average it is 2 billion objects: too many for SQLite, and roughly 6 million
  files on each cartridge, which makes every LTFS mount and index update slow and memory-hungry (IBM's requirements page
  quotes 1 GB of RAM per million files on a tape, listed under its Mac requirements; measure Linux on your hardware).
  Aim for **objects of 100 MB or more**; for smaller objects bundle them (tar/zip) before upload. Automatic packing of small objects is
  not implemented.
* **Catalog write rate.** One SQLite writer: about 2 ms per object write, so a few hundred small-object PUTs per second at most.
  Irrelevant for large objects, the ceiling for small ones.
* **Front end.** One Python process: about 600 MB/s of PUT on 2 cores. Faster ingest than that needs more cores and
  clients that skip the payload hash. There is no multi-node clustering; one gateway per library.
* **No repack, no scrubbing.** At 334+ cartridges this matters: deletes and overwrites leave dead
  space (`tapes list` shows it) that stays until a repack job exists, and nothing periodically reads tapes back to detect decay.
  Treat the second copy and the catalog backup as the safety net, and plan a verification routine.

## Tests

```bash
python3 -m pytest -q tests/        # 24 tests, ~25 s, no hardware needed
```

They run the whole gateway against a directory-backed fake library: PUT, batching, tape format/write,
manifests, eviction, cold recall with concurrent GETs sharing one mount, ranges, two-copy placement and
fall-back to the second copy on a corrupt first copy, tape-full spill-over, listing/pagination,
multipart, overwrite/delete accounting, catalog counters and schema migration, cache back-pressure, offline tapes, prefetch, SigV4 (verified
against the AWS documentation example), aws-chunked uploads, and the `mtx` parser plus the `mtx` and
script changers against stand-in executables, the LTFS command templates, the eject-after-unmount cycle and
read-only (near-full) cartridges, parallel writers on separate tapes, and a recall getting the spare drive
while both writers are busy.

**Not tested here:** real `mtx` output from your i6000, real `ltfs`/`mkltfs` behaviour (mount timing,
FUSE options, unmount semantics, whether a cartridge can be mounted again after `-o eject`), the
`ltfs_foreground = false` polling path, and real drive throughput. Run a pilot with a few scratch cartridges
before trusting it with data: write, flush, `tapes list`, evict (small `cache_max_bytes`), read back
and compare checksums, then pull a cartridge and check the failure messages.

## Known limits

No versioning, ACLs, tagging, SSE, CopyObject or lifecycle rules (they return 501). aws-chunked uploads
verify the seed signature but not each chunk signature. Path-style addressing by default
(virtual-hosted style with `base_domain`). Multipart parts are assembled on the cache disk at completion,
which costs one extra copy of the object on disk.

## Monitoring page

tapegw serves a live dashboard (drives, cache, staged data, recalls, throughput, cartridge grid, alerts):

* always on the admin port: `http://127.0.0.1:8334/` (loopback only; from another machine use
  `ssh -L 8334:localhost:8334 <gateway-host>` and open `http://localhost:8334/`);
* optionally on its own read-only listener: set `ui_listen = "0.0.0.0:8335"` (and `ui_user` / `ui_password`
  for basic auth). That listener only answers GET `/`, `/status` and `/tapes`; flush and tapes add are refused.

The throughput chart is computed in the browser from catalog totals, so it starts empty when the page is opened.

## Logs

`tapegw.logs` writes, besides stderr (journal), five files to `log_dir` (default `/var/log/tapegw`,
`""` = journal only). At midnight each file is rotated to `name.log.YYYY-MM-DD` and compressed in the background
to `name.log.YYYY-MM-DD.gz` (`GzipTimedRotatingFileHandler`; leftovers are compressed at start). Rotated files
older than `log_keep_days` (default 3650 = 10 years) are deleted:

| File | Logger | Content |
| --- | --- | --- |
| `tapegw.log` | `tapegw.*` | everything (as in the journal) |
| `tape.log` | `tapegw.tape` | cartridge/drive history: load, unload, mount (purpose, read-only), unmount (index written), format, write and read batches, state changes, export/import, maintenance jobs; also propagated to `tapegw.log` |
| `commands.log` | `tapegw.cmd` | every external command via `logs.run()` with exit code and duration, output on failure; the ltfs FUSE process's stdout/stderr (`logs.ProcessLog`), LTFS `…E`/`…W` messages as WARNING; routine polls at DEBUG |
| `s3-access.log` | `tapegw.s3access` | versitygw's access log (started with `--access-log stdout`, lines recognised by the supervisor; AWS server access log format), or one line per request from the builtin S3 server; `s3_access_log = false` turns it off |
| `recall.log` | `tapegw.recalls` | one line per client-waited recall: result, bucket, key, size, cartridge, wait; read-ahead completions marked `readahead` |

`tapegw logs [tapegw|tape|commands|s3|recall] [-n N] [-f] [--grep TEXT] [--tape BARCODE] [--days N]` reads them,
including the rotated `.gz` files of the last `--days` (30; 0 = all). The admin API serves
`GET /logs?name=tape&lines=300&grep=011216&days=7` (max 2000 lines, days 1–3660); the
monitoring page's Logs tab uses it, on `ui_listen` only with `ui_show_logs = true` (default).

## Terminal monitor

`tapegw top` is a full-screen terminal view of the same data (drives, cache, staged data, recalls, throughput
sparklines, alerts, scrollable cartridge list). It needs no browser and works over plain SSH.

    tapegw top              # refresh every 2 s
    tapegw top -n 5         # every 5 s
    tapegw top --url http://127.0.0.1:8334   # a remote gateway through `ssh -L 8334:localhost:8334 host`

Keys: q quit, arrows / PgUp / PgDn scroll, s sort column, r reverse, + / - interval, f flush (asks first).

## Browsing files

The web page has a **Files** tab: pick a bucket, click through folders (keys split at "/"), filter by name prefix.
Each file shows size, upload time and where it is: cache + tape, tape only (with barcodes), or cache only.
On the command line: `tapegw ls` (buckets), `tapegw ls bucket/2026/`, `tapegw ls -r bucket/prefix`.

## Parallel copies

With `copies = 2` and `copy_mode = "parallel"` (default) a batch is written to two cartridges at the same
time, on two drives: each object is read from the disk cache once and streamed to both tapes, each tape
has its own writer thread with a small buffer, so one slow drive does not hold up the other.
A parallel job uses `copies` writer slots, so with copies = 2 set `max_writers` to an even number
(2 = one pair, 4 = two pairs). With an odd number the spare slot writes single copies.
If one tape cannot be mounted, fills up or fails, the other tape still gets its copy; the missing copy
stays staged and is written by the next job to a different cartridge.
`copy_mode = "sequential"` restores the old behaviour (one tape per job).

### Copy sets: which cartridge holds which copy

With `copies = 2` every cartridge belongs to copy set 1 or copy set 2. Its first write decides the set,
and from then on it only receives that copy: copy 1 of every object is on set-1 cartridges, copy 2 on
set-2 cartridges, never both on the same set. Blank cartridges have no set yet and can join either.
So the whole of set 2 is one complete copy of the archive, which makes it easy to keep offsite.

* The web page groups the cartridge squares by copy set and shows a "Copy 1" / "Copy 2" label in every
  cartridge table and next to each cartridge in the Files tab; `tapegw top` and `tapegw tapes list` show a
  COPY column.
* Catalogs from before copy sets get them once at the next start: cartridges that share objects get
  different sets, the lowest barcode set 1 (logged as "copy sets assigned").
* `tapegw tapes copy-set <barcode> <n>` sets it by hand (0 clears it); for a cartridge that already holds
  objects only with `--force`, to correct a wrong assignment.
* If no cartridge of a set (and no blank one) is writable, that copy waits and the log says
  "no usable tape is available for copy N".
* Manifests record the copy set, so `tapegw catalog rebuild` restores it.

## Restoring folders from tape

`tapegw restore archive/projectA/` reads every tape-only file under that prefix back into the disk cache.
The requests go through the normal recall scheduler: each cartridge is mounted once and read in tape order.
`--dry-run` only shows the numbers, `--wait` shows progress until done, `--list` shows all jobs.
A restore larger than the usable cache (low-water mark minus data not yet on tape) is refused, because its
first files would be evicted again before the last ones arrive; `--force` overrides that.

In the web page, the Files tab has "Restore this folder from tape" and a Restore button on each tape-only
file, plus a progress panel. On the admin port these are always available; on the `ui_listen` port only with
`ui_allow_restore = true`. Restored files stay on disk until normal LRU eviction (`min_residency_s` protects
them for a while).

## Cartridge maintenance

| Command | What it does |
| --- | --- |
| `tapegw tapes prepare <bc>…` / `--all-new` | load a blank cartridge, wait while the drive calibrates it (LTO-9 media optimization, up to ~2 h), format it; writes later start at once |
| `tapegw tapes calibrate <bc>…` | only the load and wait, no format |
| `tapegw tapes verify <bc> [--repair]` | read every object, compare size and MD5; `--repair` copies damaged objects again from their other copy |
| `tapegw tapes check <bc>` | run `ltfsck` (after a crash or power loss) |
| `tapegw tapes recopy <bc>` | retire the cartridge and move all its objects to other cartridges (through the disk cache) |
| `tapegw tapes reformat <bc> --yes` | erase an empty cartridge (after recopy) and use it again; reclaims dead space |
| `tapegw tapes retire` / `reactivate <bc>` | stop / resume writing to a cartridge; its copies are still read |
| `tapegw tapes offsite-candidates` | which cartridges can leave the library while every object keeps an onsite copy |
| `tapegw tapes export <bc> --location TEXT` | send a cartridge offsite: moved to a free I/E slot, marked offsite; refused if it holds the last onsite copy of anything (`--force` overrides) |
| `tapegw tapes import <bc>` | after putting it into the I/E station: moved to a free slot, back in its previous state |
| `tapegw jobs [id]` | progress of maintenance jobs (also on the web page) |

Jobs that need a drive run one at a time (`maint_workers`) and give way to recalls. While a job works on a
cartridge the tape writer leaves it alone. Reads never use an offsite cartridge; if the only copies are
offsite, a GET answers 503 with the cartridge and its location.

The web page has a **Maintenance** tab with the same actions per cartridge (only those that fit its state),
a "Prepare all blank cartridges" button, the offsite safety of each cartridge, confirmation steps (reformat
needs the barcode typed in, sending the last onsite copy offsite needs an extra tick) and live job progress.
On the admin port the actions are always available; on the `ui_listen` port only with
`ui_allow_maintenance = true`.

## Renaming a bucket

`tapegw bucket rename <old> <new>` renames a bucket in the catalog. Nothing moves on disk or tape, because
objects are stored by id. Bucket names follow the S3 rules: 3-63 characters, lowercase letters, digits,
dots and hyphens. The tape manifests keep the old name; the rename is recorded in the catalog table
`bucket_renames` so a rebuild from tape can apply it. Clients must use the new name afterwards.


## Installation (any Linux distribution with systemd)

```
tar xzf tapegw-1.5.2.tar.gz -C /root/src
cd /root/src/tapegw-1.5.2
./install.sh --deps        # --deps installs OS packages with dnf, apt-get or zypper
vi /etc/tapegw/tapegw.toml
systemctl enable --now tapegw
```

install.sh puts the program in /opt/tapegw, versitygw and the plugin in /opt/tapegw/libexec,
the command in /usr/local/bin/tapegw and the service in /etc/systemd/system/tapegw.service.
It creates /etc/tapegw/tapegw.toml only once and never restarts a running tapegw.

Requirements: systemd, Python 3.11 or newer, mtx, sg3_utils, lsscsi, FUSE, LTFS
(deploy/ltfs_build.sh builds it on dnf, apt-get and zypper systems), psycopg2 for a PostgreSQL catalog.
The prebuilt versitygw needs x86_64 and glibc 2.34+ (for example RHEL/Rocky/Alma 9, Debian 12,
Ubuntu 22.04 and newer); elsewhere run deploy/build_versitygw.sh, or use s3_frontend = "builtin".

Update: unpack the new archive, run ./install.sh, then `systemctl restart tapegw` when no tape
job is running. Remove: /opt/tapegw/uninstall.sh (keeps config, catalog and cache).
From the earlier RPM: ./deploy/migrate_rpm_to_tar.sh.

## PostgreSQL catalog

SQLite is fine up to tens of millions of objects. For more, use PostgreSQL:

```
dnf install python3.11-psycopg2       # Debian/Ubuntu: apt install python3-psycopg2
sudo -u postgres createuser root                  # tapegw runs as root: peer login over the socket
sudo -u postgres createdb -O root -E UTF8 -T template0 tapegw
systemctl stop tapegw
tapegw catalog migrate --to "postgresql://root@/tapegw?host=/run/postgresql"
# tapegw.toml:  catalog_url = "postgresql://root@/tapegw?host=/run/postgresql"
systemctl start tapegw
tapegw status | head -3
```

Keys are stored with byte-order collation ("C"), as S3 requires. Back up with
`pg_dump -Fc tapegw > tapegw-$(date +%F).dump` instead of copying the SQLite file.

## Rebuilding the catalog from tape

If the catalog and its backups are lost, `tapegw catalog rebuild` builds a new catalog from the manifests
that every batch leaves on its cartridge (`manifests/*.json`: id, bucket, key, size, checksum, headers,
path and sequence of every object). tapegw must be stopped; the target catalog must be empty.

```
systemctl stop tapegw
sudo -u postgres createdb -O root -E UTF8 -T template0 tapegw_new     # or move the SQLite file away
tapegw catalog rebuild --to "postgresql://root@/tapegw_new?host=/run/postgresql" --dry-run
tapegw catalog rebuild --to "postgresql://root@/tapegw_new?host=/run/postgresql"
# tapegw.toml: catalog_url = ".../tapegw_new..."; then check with tapegw ls and start tapegw
```

* Without barcodes it loads every cartridge in the library whose barcode matches `barcode_regex`, using all
  drives in parallel, and reads only the manifests (minutes per cartridge, no data is read). Give barcodes
  to read only some cartridges. A copy of every manifest goes to `state_dir/rebuild-manifests/<time>/`.
* `--from-dir DIR` reads manifests copied off the cartridges instead (any layout, for example
  `DIR/<barcode>/*.json`), e.g. from offsite cartridges read on another machine with plain LTFS.
* The same object on several cartridges becomes several copies; for the same bucket and key the newest
  write wins and older versions count as dead space. Files still in the disk cache are marked as cached.
* Cartridges that are not in the library become `offsite`; blank cartridges become `new`; cartridges with
  object files but no manifest become `retired` with a note, so they are never formatted by accident.
* Deletions and bucket renames are not recorded on tape: deleted objects come back, and renamed buckets
  come back under their old name unless `--rename OLD=NEW` is given.
