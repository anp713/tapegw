#!/usr/bin/env bash
# ltfs_build_rocky9.sh - build and install the open-source LTFS (LinearTapeFileSystem/ltfs) on Rocky Linux 9.
#
# UNTESTED on Rocky 9.4: nobody I could find reports a verified build of the current LTFS on EL9.
# v2: fetches the uthash submodule (first attempt failed with a missing uthash_submodule/src/uthash.h).
# The script stops at the first error and keeps the full output in a log file, so you can
# send me the failing step. It installs to /usr/local (ltfs, mkltfs, ltfsck in /usr/local/bin).
#
# Run as root on the tapegw server:  ./ltfs_build_rocky9.sh
# Needs: internet access to the Rocky/EPEL repositories and to github.com.
# If github.com is not reachable, clone the repository on another machine, copy the directory to
# /usr/local/src/ltfs here, and run the script again (it skips the clone when the directory exists).

set -euo pipefail

SRC=/usr/local/src/ltfs
LOG=/var/tmp/ltfs_build_$(date +%Y%m%d_%H%M%S).log
exec > >(tee -a "$LOG") 2>&1
echo "log: $LOG"
trap 'echo "FAILED at line $LINENO. Send the last 40 lines of $LOG"' ERR

echo "== 1. build dependencies"
dnf install -y epel-release dnf-plugins-core
dnf config-manager --set-enabled crb
dnf install -y git gcc make autoconf automake libtool pkgconf-pkg-config diffutils \
    fuse fuse-devel libxml2-devel libicu-devel icu libuuid-devel net-snmp-devel \
    libattr-devel sg3_utils

echo "== 2. fetch the source"
if [ ! -d "$SRC/.git" ] && [ ! -f "$SRC/configure.ac" ]; then
  git clone https://github.com/LinearTapeFileSystem/ltfs.git "$SRC"
fi
cd "$SRC"
git log -1 --format='commit %h %cd' 2>/dev/null || true
# LTFS keeps uthash as a git submodule; without it the build stops with
# "uthash_submodule/src/uthash.h: No such file or directory".
UT=src/libltfs/uthash_submodule/src/uthash.h
if [ ! -f "$UT" ] && [ -e .git ]; then
  git submodule update --init --recursive
fi
if [ ! -f "$UT" ]; then
  # fallback when the sources were copied without .git: use the distribution's uthash
  dnf install -y uthash-devel
  mkdir -p "$(dirname "$UT")"
  ln -sf /usr/include/uthash.h "$UT"
fi
[ -f "$UT" ] || { echo "uthash.h still missing"; exit 1; }

echo "== 3. configure"
# glibc 2.34+ marks pthread_yield deprecated; do not let that stop the build.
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
echo "done. Next: point tapegw at /usr/local/bin/ltfs and /usr/local/bin/mkltfs (see my message)."
