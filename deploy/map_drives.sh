#!/usr/bin/env bash
# map_drives.sh - find which /dev/sgN belongs to which "Data Transfer Element N".
#
# It loads one cartridge into each drive in turn, sees which drive device reports a
# loaded tape, writes the result as [[drive]] blocks for tapegw.toml, and puts the
# cartridge back. Loading only moves tapes; nothing is written to them.
#
# Usage: sudo ./map_drives.sh -c /dev/sg18 -H 16 [-n 7] [-m ULTRIUM-TD9] [-o drives.toml]
#   -c  changer device (sg or sch) of the partition
#   -H  SCSI host number of ONE HBA (the number before the first colon in lsscsi,
#       e.g. 16 for [16:0:2:0]). Use one HBA only, so each drive appears once.
#   -n  number of drives (default 7)
#   -m  only drives of this model (as lsscsi shows it, e.g. ULTRIUM-TD9), when drives of
#       another partition are zoned to the same HBA
# Do NOT use brand-new LTO-9 cartridges: their first load starts a calibration of up to ~2 h.
#   -o  output file (default: print to screen)
# Needs: mtx, mt, lsscsi. Takes a few minutes (robot moves are slow). No backup job may run.

set -uo pipefail
CHG=""; HBA=""; N=7; OUT=""; WAIT=240; MODEL=""
while getopts "c:H:n:o:m:" o; do
  case $o in c) CHG=$OPTARG;; H) HBA=$OPTARG;; n) N=$OPTARG;; o) OUT=$OPTARG;; m) MODEL=$OPTARG;; *) exit 2;; esac
done
[ -n "$CHG" ] && [ -n "$HBA" ] || { sed -n '2,15p' "$0"; exit 2; }
for c in mtx mt lsscsi; do command -v $c >/dev/null || { echo "$c missing" >&2; exit 1; }; done

# candidate drives on this HBA: "stdev sgdev"
mapfile -t CAND < <(lsscsi -g | awk -v h="$HBA" -v m="$MODEL" '$2=="tape" && index($1,"["h":")==1 && (m=="" || index($0,m)>0) {print $(NF-1)" "$NF}')
echo "candidates on host $HBA${MODEL:+ (model $MODEL)}: ${#CAND[@]}"; printf '  %s\n' "${CAND[@]}"
[ "${#CAND[@]}" -eq "$N" ] || { echo "expected $N drives on host $HBA, found ${#CAND[@]} (use -m MODEL to filter)" >&2; exit 1; }

online() { mt -f "$1" status 2>&1 | grep -q 'ONLINE'; }
# sg_inq prints the serial either on the "Unit serial number:" line or on the line after the heading.
# Take the last word of the last non-empty line and keep only letters and digits.
serial() { (command -v sg_inq >/dev/null && sg_inq -p sn "$1" 2>/dev/null | awk 'NF{l=$NF} END{print l}' | tr -cd 'A-Za-z0-9') || true; }

# every drive must be empty before we start
for c in "${CAND[@]}"; do set -- $c; if online "$1"; then echo "$1 already has a tape loaded; unload it first" >&2; exit 1; fi; done
inv=$(mtx -f "$CHG" status) || exit 1
echo "$inv" | grep -q 'Data Transfer Element.*Full' && { echo "a drive is not empty; unload it first" >&2; exit 1; }
mapfile -t SLOTS < <(echo "$inv" | awk '/Storage Element [0-9]+:Full/ {sub(":Full.*","",$0); n=$NF; print n}' | head -n "$N")
[ "${#SLOTS[@]}" -ge "$N" ] || { echo "need $N full storage slots" >&2; exit 1; }

RES=""; USED=" "
for ((i=0;i<N;i++)); do
  s=${SLOTS[$i]}
  echo "== drive $i: loading slot $s"
  mtx -f "$CHG" load "$s" "$i" || { echo "load failed" >&2; exit 1; }
  found=""
  for ((t=0;t<WAIT;t+=5)); do
    for c in "${CAND[@]}"; do
      set -- $c
      case "$USED" in *" $1 "*) continue;; esac
      if online "$1"; then found="$c"; break; fi
    done
    [ -n "$found" ] && break
    sleep 5
  done
  if [ -z "$found" ]; then
    echo "no device reported a loaded tape for drive $i" >&2
    mtx -f "$CHG" unload "$s" "$i"; exit 1
  fi
  set -- $found; USED="$USED$1 "
  sn=$(serial "$2")
  echo "   drive $i = $2 ($1) serial ${sn:-?}"
  RES+=$'[[drive]]\n'"index = $i"$'\n'"devname = \"$2\"   # $1, serial ${sn:-unknown}"$'\n'"mountpoint = \"/mnt/ltfs/drive$i\""$'\n\n'
  mt -f "$1" rewind >/dev/null 2>&1
  mtx -f "$CHG" unload "$s" "$i" || { echo "unload failed for drive $i; fix by hand" >&2; exit 1; }
done

echo; echo "# ---- paste into tapegw.toml (sg numbers can change after a reboot; re-run after hardware changes) ----"
if [ -n "$OUT" ]; then printf '%s' "$RES" > "$OUT"; echo "written to $OUT"; fi
printf '%s' "$RES"
