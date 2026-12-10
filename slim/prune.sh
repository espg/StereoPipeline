#!/bin/bash
# Prune unused direct DT_NEEDED entries from a set of ELF files, in place.
#
# usage: prune.sh LIBPATH FILE...
#   LIBPATH  colon-separated directories used to resolve dependencies (ldd)
#   FILE...  ELF files to prune (binaries and shared libraries)
#
# Repeats `ldd -u -r` + `patchelf --remove-needed` until nothing changes,
# then runs `ldd -r` on every file and reports undefined symbols, which
# would mean a file relied on a library it did not list (underlinking).
set -u
LIBPATH=$1; shift
export LD_LIBRARY_PATH="$LIBPATH"
round=0
while :; do
  round=$((round+1)); changed=0
  for f in "$@"; do
    # ldd -u prints "Unused direct dependencies:" then one path per line.
    unused=$(ldd -u -r "$f" 2>/dev/null | sed -n '/Unused direct dependencies/,$p' | tail -n +2 | awk '{print $1}')
    for u in $unused; do
      so=$(basename "$u")
      patchelf --remove-needed "$so" "$f" && changed=$((changed+1)) && echo "round $round: $(basename $f) -= $so"
    done
  done
  echo "round $round: removed $changed"
  [ "$changed" -eq 0 ] && break
done
echo "== relocation check"
bad=0
for f in "$@"; do
  out=$(ldd -r "$f" 2>&1 | grep -E "undefined symbol|not found")
  if [ -n "$out" ]; then bad=1; echo "$f:"; echo "$out" | head -5; fi
done
[ $bad -eq 0 ] && echo "no undefined symbols"
