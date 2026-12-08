#!/usr/bin/env bash
# ltfs_build.sh - build and install the open-source LTFS (github.com/LinearTapeFileSystem/ltfs).
#
# No Linux distribution packages this LTFS, so it is built from source. Installs ltfs, mkltfs and
# ltfsck into /usr/local/bin (libraries into /usr/local/lib).
#
#   sudo ./ltfs_build.sh                 # latest LTFS from GitHub
#   sudo LTFS_REF=v2.4.8.2 ./ltfs_build.sh   # a given tag or commit
#
# Package managers: dnf (Rocky/RHEL/Alma 9, Fedora; tested on Rocky 9.4), apt-get (Debian 12,
# Ubuntu 22.04/24.04) and zypper (SUSE): the last two are not tested yet.
# Needs internet access to the distribution's repositories and to github.com. Without github.com:
# clone the repository on another machine (git clone --recursive ...), copy it to $SRC and run again.
# The script stops at the first error; the full output is kept in a log file.

set -euo pipefail

SRC=${SRC:-/usr/local/src/ltfs}
LTFS_REPO=${LTFS_REPO:-https://github.com/LinearTapeFileSystem/ltfs.git}
LTFS_REF=${LTFS_REF:-}
LOG=/var/tmp/ltfs_build_$(date +%Y%m%d_%H%M%S).log
[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }
exec > >(tee -a "$LOG") 2>&1
echo "log: $LOG"
trap 'echo "FAILED at line $LINENO. The last 40 lines of $LOG show why."' ERR

echo "== 1. build dependencies"
if command -v dnf >/dev/null; then
  if grep -qiE 'rhel|centos|rocky|alma' /etc/os-release; then
    dnf install -y epel-release dnf-plugins-core
    dnf config-manager --set-enabled crb 2>/dev/null || dnf config-manager --set-enabled powertools 2>/dev/null || true
  fi
  dnf install -y git gcc make autoconf automake libtool pkgconf-pkg-config diffutils \
      fuse fuse-devel libxml2-devel libicu-devel icu libuuid-devel net-snmp-devel \
      libattr-devel sg3_utils
  UTHASH_PKG=uthash-devel; PKG="dnf install -y"
elif command -v apt-get >/dev/null; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  # icu-devtools provides genrb, which the LTFS build needs for its message catalogs
  apt-get install -y git build-essential autoconf automake libtool pkg-config \
      fuse libfuse-dev libxml2-dev libicu-dev icu-devtools uuid-dev libsnmp-dev \
      libattr1-dev sg3-utils
  UTHASH_PKG=uthash-dev; PKG="apt-get install -y"
elif command -v zypper >/dev/null; then
  zypper -n install git gcc make autoconf automake libtool pkg-config \
      fuse fuse-devel libxml2-devel libicu-devel icu libuuid-devel net-snmp-devel \
      libattr-devel sg3_utils
  UTHASH_PKG=uthash-devel; PKG="zypper -n install"
else
  echo "no dnf, apt-get or zypper: install the build dependencies by hand (see the LTFS README)"; exit 1
fi

echo "== 2. fetch the source"
if [ ! -d "$SRC/.git" ] && [ ! -f "$SRC/configure.ac" ]; then
  git clone "$LTFS_REPO" "$SRC"
fi
cd "$SRC"
if [ -n "$LTFS_REF" ] && [ -d .git ]; then
  git fetch -q --tags origin
  git checkout -q --force "$LTFS_REF"
fi
git log -1 --format='commit %h %cd' 2>/dev/null || true
# LTFS keeps uthash as a git submodule; without it the build stops with
# "uthash_submodule/src/uthash.h: No such file or directory".
UT=src/libltfs/uthash_submodule/src/uthash.h
if [ ! -f "$UT" ] && [ -e .git ]; then
  git submodule update --init --recursive
fi
if [ ! -f "$UT" ]; then
  # sources copied without .git: use the distribution's uthash
  $PKG "$UTHASH_PKG"
  mkdir -p "$(dirname "$UT")"
  ln -sf /usr/include/uthash.h "$UT"
fi
[ -f "$UT" ] || { echo "uthash.h still missing"; exit 1; }

echo "== 3. configure"
# newer glibc marks pthread_yield deprecated; do not let warnings stop the build
export CFLAGS="-O2 -g -Wno-error -Wno-deprecated-declarations -Wno-implicit-function-declaration"
./autogen.sh
./configure --prefix=/usr/local

echo "== 4. compile and install"
make -j"$(nproc)"
make install
echo /usr/local/lib > /etc/ld.so.conf.d/ltfs.conf
ldconfig

echo "== 5. check"
/usr/local/bin/ltfs -V || true
/usr/local/bin/mkltfs --version || true
echo "--- ltfs -o device_list"
/usr/local/bin/ltfs -o device_list || true
echo "done: set ltfs_mount_cmd / ltfs_format_cmd in /etc/tapegw/tapegw.toml to /usr/local/bin/ltfs and mkltfs."
