# Security

## Reporting a problem

Please report security problems privately through GitHub's "Report a vulnerability" (Security tab of
this repository), not in a public issue.

## Deployment notes

* **Admin API (port 8334) has no authentication.** Keep `admin_listen` on `127.0.0.1`. Anyone who can
  reach it can flush, restore, export or reformat cartridges.
* **Monitoring page (port 8335):** read-only by default. Set `ui_user` / `ui_password` before switching on
  `ui_allow_restore` or `ui_allow_maintenance`, and give the password only to tape administrators.
* **S3 (port 8333):** the root key pair in `tapegw.toml` also opens versitygw's admin functions. Use TLS
  (`tls_cert`, `tls_key`) as soon as clients outside the server network connect.
* **`/etc/tapegw/tapegw.toml`** contains the S3 secret key: keep it mode 600, and backups of it readable for
  root only.
* The service runs as root (tape devices, FUSE mounts). Restrict who can log in to the server.
