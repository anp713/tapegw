# tapegw plugin for versitygw

With this plugin, [versitygw](https://github.com/versity/versitygw) is tapegw's S3 server.
versitygw handles the whole S3 protocol: signatures (including every chunk of streaming
uploads), checksums, listings, multipart, accounts, HTTPS and its web GUI. tapegw keeps
the catalog, the disk cache, the two tape copies, recalls and cartridge maintenance.

```
S3 client ──> versitygw :8333 + tapegw.so ──unix socket──> tapegw ──> LTO-9
                     │                                        │
                     └──── object data: /data/tapegw-cache ────┘
```

Object data does not pass through tapegw. The plugin writes uploads straight into the
disk cache at paths tapegw hands out, and it reads cached objects straight from there.
For an object that is only on tape, tapegw first recalls it, which can take several
minutes, and then the plugin serves the file.

## Install

The tapegw archive ships versitygw and this plugin prebuilt (`vendor/`); `install.sh` puts them
in `/opt/tapegw/libexec`, and tapegw starts versitygw itself when tapegw.toml has
`s3_frontend = "versitygw"` and `versitygw_bin = "/opt/tapegw/libexec/versitygw"`.
To build them on the server instead (other CPU, older glibc, newer versitygw):
`/opt/tapegw/deploy/build_versitygw.sh`.

## Build by hand

The plugin must be built from the same versitygw source tree, with the same Go version
and the same build tags as the versitygw binary that loads it.

```
cp *.go /usr/local/src/versitygw/plugins/tapegw/
cd /usr/local/src/versitygw
go build -tags noasm -trimpath -o /opt/tapegw/libexec/versitygw ./cmd/versitygw
go build -tags noasm -trimpath -buildmode=plugin -o /opt/tapegw/libexec/tapegw.so ./plugins/tapegw
```

`-tags noasm` is required. Without it, the lz4 assembly in versitygw's dependencies cannot
be linked into a plugin.

## Config file (`-c`)

```
socket = /run/tapegw/backend.sock
fsync = true
```

The options to `versitygw plugin` go **before** the plugin path:
`versitygw plugin -c FILE tapegw.so`.

## What is supported

- Buckets: create, delete, list, ACLs, policies, ownership, CORS, website, tagging.
- Objects:
  - PutObject, GetObject and HeadObject, with ranges, conditional headers and partNumber=1
  - DeleteObject and DeleteObjects
  - GetObjectAttributes
  - GetObjectTagging (tags set on upload)
  - RestoreObject, which recalls the object from tape ahead of the GET
- Multipart: create, upload part, list parts, list uploads, complete and abort.
- Checksums: Content-MD5, x-amz-content-sha256, every x-amz-checksum-* algorithm, and the
  aws-chunked trailer that current AWS SDKs send by default. The checksum of a single-part
  upload is stored and returned with `x-amz-checksum-mode: ENABLED`.

## What is not supported

- Versioning and Object Lock.
- CopyObject and UploadPartCopy.
- Changing tags after upload.
- SSE-C.
- SelectObjectContent.

The gateway answers these with NotImplemented. The tape archive keeps one version of each
object, written as two copies on two cartridges.

## Tested

Tested with versitygw commit 5c08868 (4 Dec 2026) and Go 1.26.0, against tapegw with its
simulated library: `tests/test_versitygw_plugin.py`, run with the environment variables
VGW_BIN and VGW_PLUGIN set.
