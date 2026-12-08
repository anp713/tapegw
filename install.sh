#!/bin/bash
# tapegw installer for any Linux distribution with systemd.
#
#   tar xzf tapegw-<version>.tar.gz && cd tapegw-<version>
#   sudo ./install.sh                # install or update; never restarts a running tapegw
#   sudo ./install.sh --deps         # also install the OS packages (dnf, apt or zypper)
#
# Options:
#   --prefix DIR     program directory (default /opt/tapegw)
#   --python PATH    Python 3.11 or newer to use (default: the newest one found)
#   --deps           install required OS packages with the distribution's package manager
#   --no-systemd     do not install or reload the systemd unit
#   --root DIR       install into a staging tree (for tests and packagers); implies --no-systemd
#
# What goes where:
#   <prefix>/tapegw, deploy, versitygw-plugin   program, scripts, plugin source
#   <prefix>/libexec/versitygw, tapegw.so       prebuilt S3 server and plugin (glibc 2.34+, x86_64)
#   /usr/local/bin/tapegw                       command line
#   /etc/systemd/system/tapegw.service          service
#   /etc/tapegw/tapegw.example.toml             example config (tapegw.toml is created once, never overwritten)
#   /var/lib/tapegw                             state directory
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
VERSION=$(cat "$HERE/VERSION")
PREFIX=/opt/tapegw
PY=""
DEPS=0
SYSTEMD=1
ROOT=""

while [ $# -gt 0 ]; do
    case "$1" in
        --prefix) PREFIX=$2; shift 2;;
        --python) PY=$2; shift 2;;
        --deps) DEPS=1; shift;;
        --no-systemd) SYSTEMD=0; shift;;
        --root) ROOT=$(realpath -m "$2"); SYSTEMD=0; shift 2;;
        -h|--help) sed -n '2,22p' "$0"; exit 0;;
        *) echo "unknown option $1 (see --help)"; exit 2;;
    esac
done

say()  { echo "== $*"; }
warn() { echo "WARNING: $*" >&2; }
die()  { echo "ERROR: $*" >&2; exit 1; }

[ -n "$ROOT" ] || [ "$(id -u)" = 0 ] || die "run as root (or use --root DIR for a staging install)"

# ---------------------------------------------------------------- OS packages
pkg_manager() {
    for m in dnf apt-get zypper; do command -v $m >/dev/null && { echo $m; return; }; done
    echo none
}

install_deps() {
    local pm; pm=$(pkg_manager)
    say "OS packages ($pm)"
    case $pm in
        dnf)     dnf -y install python3.11 python3.11-psycopg2 mtx sg3_utils lsscsi fuse ;;
        apt-get) apt-get update -q && apt-get -y install python3 python3-psycopg2 mtx sg3-utils lsscsi fuse ;;
        zypper)  zypper -n install python311 python311-psycopg2 mtx sg3_utils lsscsi fuse ;;
        *)       warn "no dnf, apt-get or zypper: install by hand: Python 3.11+, psycopg2, mtx, sg3_utils, lsscsi, fuse" ;;
    esac
}
[ $DEPS = 1 ] && [ -z "$ROOT" ] && install_deps

# ---------------------------------------------------------------- Python 3.11+
py_ok() { "$1" -c 'import sys, tomllib; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; }
if [ -z "$PY" ]; then
    for c in python3.14 python3.13 python3.12 python3.11 python3; do
        p=$(command -v $c 2>/dev/null) || continue
        if py_ok "$p"; then PY=$p; break; fi
    done
fi
[ -n "$PY" ] && py_ok "$PY" || die "tapegw needs Python 3.11 or newer (with tomllib). Install it (e.g. dnf install python3.11, apt install python3, zypper install python311) or run with --deps, then use --python PATH if it is not on PATH."
say "Python: $PY ($("$PY" -c 'import platform; print(platform.python_version())'))"
"$PY" -c "import psycopg2" 2>/dev/null || "$PY" -c "import psycopg" 2>/dev/null || \
    warn "no PostgreSQL driver for $PY: fine with the SQLite catalog; for catalog_url install psycopg2 for this Python"

# ---------------------------------------------------------------- program files
D="$ROOT$PREFIX"
say "program files -> $PREFIX (version $VERSION)"
install -d -m 0755 "$D" "$D/libexec"
for d in tapegw deploy versitygw-plugin; do
    rm -rf "$D/$d.new"
    cp -a "$HERE/$d" "$D/$d.new"
    find "$D/$d.new" -name __pycache__ -prune -exec rm -rf {} +
    rm -rf "$D/$d"
    mv "$D/$d.new" "$D/$d"
done
install -m 0644 "$HERE/README.md" "$HERE/VERSION" "$D/"
install -m 0755 "$HERE/install.sh" "$HERE/uninstall.sh" "$D/"
install -d -m 0755 "$D/licenses"
install -m 0644 "$HERE/vendor/versitygw-LICENSE" "$HERE/vendor/versitygw-NOTICE" "$D/licenses/"
for f in LICENSE NOTICE; do [ -f "$HERE/$f" ] && install -m 0644 "$HERE/$f" "$D/licenses/tapegw-$f"; done

# ---------------------------------------------------------------- prebuilt versitygw + plugin
glibc_ok() {
    local v; v=$(ldd --version 2>/dev/null | head -1 | grep -oE '[0-9]+\.[0-9]+$' || true)
    [ -n "$v" ] || return 1
    [ "$(printf '%s\n2.34\n' "$v" | sort -V | head -1)" = "2.34" ]
}
if [ ! -f "$HERE/vendor/versitygw" ] || [ ! -f "$HERE/vendor/tapegw.so" ]; then
    warn "no prebuilt versitygw in this copy (a git checkout has none). Use the release archive from"
    warn "https://github.com/anp713/tapegw/releases, build it with $PREFIX/deploy/build_versitygw.sh,"
    warn "or run tapegw with s3_frontend = \"builtin\"."
elif ! (cd "$HERE/vendor" && sha256sum -c --quiet SHA256SUMS); then
    die "vendor/ binaries are damaged (checksum mismatch)"
elif [ "$(uname -m)" = x86_64 ] && glibc_ok; then
    # both files are replaced together: a Go plugin only loads into the binary it was built with
    install -m 0755 "$HERE/vendor/versitygw" "$D/libexec/versitygw.new"
    install -m 0644 "$HERE/vendor/tapegw.so" "$D/libexec/tapegw.so.new"
    mv -f "$D/libexec/versitygw.new" "$D/libexec/versitygw"
    mv -f "$D/libexec/tapegw.so.new" "$D/libexec/tapegw.so"
    install -m 0644 "$HERE/vendor/BUILD-INFO" "$HERE/vendor/SHA256SUMS" "$D/libexec/"
    say "versitygw + plugin -> $PREFIX/libexec (prebuilt)"
else
    warn "the prebuilt versitygw needs x86_64 and glibc 2.34 or newer (this system: $(uname -m), $(ldd --version 2>/dev/null | head -1))."
    warn "Build it here with $PREFIX/deploy/build_versitygw.sh, or run tapegw with s3_frontend = \"builtin\"."
fi

# ---------------------------------------------------------------- command line
install -d -m 0755 "$ROOT/usr/local/bin"
cat > "$ROOT/usr/local/bin/tapegw" <<EOF
#!/bin/sh
# tapegw command line (installed by $PREFIX/install.sh)
export PYTHONPATH=$PREFIX\${PYTHONPATH:+:\$PYTHONPATH}
exec $PY -m tapegw "\$@"
EOF
chmod 0755 "$ROOT/usr/local/bin/tapegw"

# ---------------------------------------------------------------- config and state
install -d -m 0755 "$ROOT/etc/tapegw"
install -m 0644 "$HERE/deploy/tapegw.example.toml" "$ROOT/etc/tapegw/tapegw.example.toml"
if [ ! -e "$ROOT/etc/tapegw/tapegw.toml" ]; then
    install -m 0600 "$HERE/deploy/tapegw.example.toml" "$ROOT/etc/tapegw/tapegw.toml"
    say "created /etc/tapegw/tapegw.toml from the example: edit it before the first start"
else
    say "kept the existing /etc/tapegw/tapegw.toml"
    if grep -q '/usr/libexec/tapegw/' "$ROOT/etc/tapegw/tapegw.toml"; then
        warn "tapegw.toml still points to /usr/libexec/tapegw (RPM paths); use $PREFIX/libexec instead:"
        warn "  sed -i 's|/usr/libexec/tapegw/|$PREFIX/libexec/|g' /etc/tapegw/tapegw.toml"
    fi
fi
install -d -m 0750 "$ROOT/var/lib/tapegw"

# ---------------------------------------------------------------- systemd unit
install -d -m 0755 "$ROOT/etc/systemd/system"
cat > "$ROOT/etc/systemd/system/tapegw.service" <<EOF
[Unit]
Description=tapegw - S3 gateway for an LTFS tape library
After=network-online.target postgresql.service
Wants=network-online.target

[Service]
Type=simple
# SCSI generic devices, FUSE (LTFS) and mount points need root
User=root
Environment=PYTHONPATH=$PREFIX
WorkingDirectory=$PREFIX
ExecStart=$PY -m tapegw -c /etc/tapegw/tapegw.toml serve
# backend socket for versitygw
RuntimeDirectory=tapegw
RuntimeDirectoryMode=0750
RuntimeDirectoryPreserve=yes
Restart=on-failure
RestartSec=10
# a clean stop unmounts the cartridges so LTFS can write its index: that can take minutes
TimeoutStopSec=3600
KillMode=mixed
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
EOF

# ---------------------------------------------------------------- SELinux labels
if [ -z "$ROOT" ] && command -v restorecon >/dev/null; then
    restorecon -R "$PREFIX" /usr/local/bin/tapegw /etc/systemd/system/tapegw.service /etc/tapegw >/dev/null 2>&1 || true
fi

if [ $SYSTEMD = 1 ]; then
    systemctl daemon-reload
    if systemctl is-active -q tapegw; then
        say "tapegw $VERSION installed. The running service still uses the old version:"
        echo "   restart it when no tape job is running:  systemctl restart tapegw"
    else
        say "tapegw $VERSION installed. Start:  systemctl enable --now tapegw"
    fi
else
    say "tapegw $VERSION installed${ROOT:+ into $ROOT} (systemd not touched)"
fi
