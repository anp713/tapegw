#!/bin/bash
# Remove the tapegw program. Keeps the configuration (/etc/tapegw), the state directory
# (/var/lib/tapegw), the catalog database, the disk cache and of course the cartridges.
#   sudo /opt/tapegw/uninstall.sh [--prefix DIR]
set -euo pipefail
PREFIX=/opt/tapegw
[ "${1:-}" = "--prefix" ] && PREFIX=$2
[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }
case "$PREFIX" in /|/usr|/usr/local|/etc|/var|"") echo "refusing prefix $PREFIX"; exit 1;; esac

if systemctl list-unit-files tapegw.service >/dev/null 2>&1; then
    echo "== stopping tapegw (unmounts the cartridges; can take minutes)"
    systemctl disable --now tapegw || true
fi
rm -f /etc/systemd/system/tapegw.service /usr/local/bin/tapegw
systemctl daemon-reload || true
rm -rf "$PREFIX"
echo "== removed $PREFIX, the service and the command."
echo "   kept: /etc/tapegw, /var/lib/tapegw, the catalog database and the disk cache"
