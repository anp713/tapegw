#!/bin/bash
# Build the release archive dist/tapegw-<version>.tar.gz from this checkout.
# Needs vendor/versitygw and vendor/tapegw.so (build them with deploy/build_versitygw.sh, then copy
# /opt/tapegw/libexec/{versitygw,tapegw.so} into vendor/ and run: (cd vendor && sha256sum versitygw tapegw.so > SHA256SUMS)).
set -euo pipefail
cd "$(dirname "$0")/.."
V=$(cat VERSION)
for f in vendor/versitygw vendor/tapegw.so; do [ -f "$f" ] || { echo "missing $f"; exit 1; }; done
(cd vendor && sha256sum -c --quiet SHA256SUMS)
rm -rf "dist/tapegw-$V" && mkdir -p "dist/tapegw-$V"
tar cf - --exclude=__pycache__ --exclude=.pytest_cache \
    README.md LICENSE NOTICE CHANGELOG.md SECURITY.md VERSION install.sh uninstall.sh \
    deploy docs tapegw tests vendor versitygw-plugin | (cd "dist/tapegw-$V" && tar xf -)
tar czf "dist/tapegw-$V.tar.gz" -C dist "tapegw-$V"
(cd dist && sha256sum "tapegw-$V.tar.gz" > "tapegw-$V.tar.gz.sha256")
rm -rf "dist/tapegw-$V"
echo "dist/tapegw-$V.tar.gz"
cat "dist/tapegw-$V.tar.gz.sha256"
