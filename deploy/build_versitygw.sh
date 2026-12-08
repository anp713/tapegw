#!/bin/bash
# Build versitygw and the tapegw plugin from source, for systems where the prebuilt pair in
# vendor/ does not run (not x86_64, or glibc older than 2.34), or to move to a newer versitygw.
#
#   sudo /opt/tapegw/deploy/build_versitygw.sh
#
# Needs internet access to go.dev, github.com and proxy.golang.org (if proxy.golang.org's
# downloads are blocked, run with GOPROXY=direct). Installs into <prefix>/libexec.
#
# For a release archive of your own, build into vendor/ of the source tree instead:
#   sudo OUT=$PWD/vendor ./deploy/build_versitygw.sh && ./deploy/make_release.sh
set -euo pipefail

GO_VERSION=${GO_VERSION:-1.26.0}
VGW_REPO=${VGW_REPO:-https://github.com/versity/versitygw.git}
VGW_REF=${VGW_REF:-5c08868c6f07264167017e69de05bedfdf784ac6}   # tested with the plugin, Dec 2026
SRC=${SRC:-/usr/local/src/versitygw}
PREFIX=${PREFIX:-/opt/tapegw}
OUT=${OUT:-}                       # set: write the pair (+ SHA256SUMS, BUILD-INFO) there instead
HERE=$(cd "$(dirname "$0")/.." && pwd)
[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }

echo "== build tools"
if command -v dnf >/dev/null; then dnf -y -q install git gcc tar make curl
elif command -v apt-get >/dev/null; then apt-get -y -q install git gcc tar make curl
elif command -v zypper >/dev/null; then zypper -n -q install git gcc tar make curl
else echo "install git, gcc, make and curl by hand"; fi

case "$(uname -m)" in x86_64) GOARCH=amd64;; aarch64) GOARCH=arm64;; *) echo "unsupported CPU $(uname -m)"; exit 1;; esac
echo "== Go $GO_VERSION ($GOARCH)"
if ! /usr/local/go/bin/go version 2>/dev/null | grep -q "go$GO_VERSION "; then
    curl -fsSL "https://go.dev/dl/go$GO_VERSION.linux-$GOARCH.tar.gz" -o /tmp/go.tgz
    rm -rf /usr/local/go && tar -C /usr/local -xzf /tmp/go.tgz && rm -f /tmp/go.tgz
fi
export PATH=/usr/local/go/bin:$PATH GOTOOLCHAIN=local CGO_ENABLED=1

echo "== versitygw source ($VGW_REF)"
[ -d "$SRC/.git" ] || git clone -q "$VGW_REPO" "$SRC"
git -C "$SRC" fetch -q origin
git -C "$SRC" checkout -q --force "$VGW_REF"
rm -rf "$SRC/plugins/tapegw" && mkdir -p "$SRC/plugins/tapegw"
cp "$HERE"/versitygw-plugin/*.go "$SRC/plugins/tapegw/"

echo "== build (same toolchain and tags for binary and plugin)"
# -tags noasm: the lz4 assembly in versitygw's dependencies cannot be linked into a plugin
cd "$SRC"
DEST=${OUT:-$PREFIX/libexec}
install -d "$DEST"
go build -tags noasm -trimpath -o "$DEST/versitygw.new" ./cmd/versitygw
go build -tags noasm -trimpath -buildmode=plugin -o "$DEST/tapegw.so.new" ./plugins/tapegw
mv -f "$DEST/versitygw.new" "$DEST/versitygw"
mv -f "$DEST/tapegw.so.new" "$DEST/tapegw.so"
if [ -n "$OUT" ]; then
    (cd "$DEST" && sha256sum versitygw tapegw.so > SHA256SUMS)
    printf 'versitygw  commit %s (github.com/versity/versitygw, Apache-2.0)\nplugin     versitygw-plugin/*.go from this package\ntoolchain  %s, CGO_ENABLED=1\nflags      -tags noasm -trimpath  (binary: ./cmd/versitygw; plugin: -buildmode=plugin)\nneeds      glibc %s or newer\nrebuild    deploy/build_versitygw.sh builds the same pair from source (any distro)\n' \
        "$VGW_REF" "$(go version | cut -d' ' -f3-)" "$(ldd --version | head -1 | grep -oE '[0-9]+\.[0-9]+$')" > "$DEST/BUILD-INFO"
    echo "== done: $DEST/versitygw and tapegw.so (+ SHA256SUMS, BUILD-INFO). Next: ./deploy/make_release.sh"
    exit 0
fi
command -v restorecon >/dev/null && restorecon -v "$DEST/versitygw" "$DEST/tapegw.so" || true
printf 'versitygw  %s (built here)\ntoolchain  %s\n' "$VGW_REF" "$(go version)" > "$DEST/BUILD-INFO"
echo "== done: $DEST/versitygw and tapegw.so. Restart tapegw when no tape job is running."
