#!/bin/bash
# One-time move from the tapegw RPM (1.0/1.1) to the tar installation. Run as root from the
# unpacked tar archive, when no tape job is running:
#   ./deploy/migrate_rpm_to_tar.sh
# Keeps /etc/tapegw/tapegw.toml, /var/lib/tapegw, the catalog database and the disk cache.
set -euo pipefail
HERE=$(cd "$(dirname "$0")/.." && pwd)
TOML=/etc/tapegw/tapegw.toml
[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }
rpm -q tapegw >/dev/null 2>&1 || { echo "no tapegw RPM installed; just run ./install.sh"; exit 1; }
case "$HERE" in /opt/tapegw|/opt/tapegw/*) echo "unpack the archive elsewhere (e.g. /root/src), not in /opt/tapegw"; exit 1;; esac

echo "== stop tapegw (unmounts the cartridges; can take minutes)"
systemctl stop tapegw
cp -a "$TOML" "$TOML.before-tar.$(date +%Y%m%d-%H%M%S)"

echo "== remove the RPM (config, state, catalog and cache stay)"
rpm -e tapegw

echo "== install from the tar archive"
"$HERE/install.sh"

echo "== tapegw.toml: RPM paths -> /opt/tapegw/libexec"
sed -i 's|/usr/libexec/tapegw/|/opt/tapegw/libexec/|g' "$TOML"
grep -E '^(s3_frontend|versitygw_bin|versitygw_plugin|catalog_url)' "$TOML" || true

echo "== start"
systemctl enable --now tapegw
hash -r
for i in $(seq 1 30); do /usr/local/bin/tapegw status 2>/dev/null | grep -q "^objects" && break; sleep 2; done
/usr/local/bin/tapegw status | head -5
echo "If your shell still runs /usr/bin/tapegw: run 'hash -r'."
