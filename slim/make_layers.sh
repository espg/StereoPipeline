#!/bin/bash
# Assemble the minimal ASP tree one stereo tile needs and package it as
# Lambda layer zips.
#
# usage: [ICU_STUB=path/libicudata.so.NN] [NETLIB_DIR=prefix] [CC=compiler] make_layers.sh INSTALL_PREFIX VW_LIB_DIR DEPS_DIR OUT_DIR [MAX_LAYERS]
#
#   INSTALL_PREFIX  ASP install (bin/, lib/libAsp*.so, plugins/, libexec/*.py)
#   VW_LIB_DIR      directory with libVw*.so
#   DEPS_DIR        conda dependency prefix (lib/, share/gdal, share/proj)
#   OUT_DIR         where to write the tree (OUT_DIR/asp) and the zips
#
# Steps: copy the per-tile binaries and Python driver; compute their
# transitive DT_NEEDED closure with closure.py and copy each distinct real
# file once (no symlink chains); add share/gdal, share/proj, the CSM plugin
# directory and ASP's own plugins; strip; set RPATH to $ORIGIN/../lib;
# split lib/ into zips, each under 250 MiB unzipped, largest files first.
set -eu
PREFIX=$1; VWLIB=$2; DEPS=$3; OUT=$4; MAX_LAYERS=${5:-5}
HERE=$(cd "$(dirname "$0")" && pwd)
TREE=$OUT/asp
rm -rf "$TREE" "$OUT"/layer*.zip "$OUT"/renames.txt; mkdir -p "$TREE/bin" "$TREE/lib" "$TREE/libexec" "$TREE/share" "$TREE/plugins"

BINS="stereo_parse stereo_pprc stereo_corr stereo_rfne stereo_fltr stereo_tri point2dem mapproject_single dem_mosaic"
GDAL_TOOLS="gdalinfo gdalbuildvrt gdal_translate gdalwarp"  # mapproject driver; gdalwarp for the Lambda dem step
for b in $BINS; do cp "$PREFIX/bin/$b" "$TREE/bin/"; done
cp "$PREFIX/bin/stereo_tile" "$PREFIX/bin/stereo_dist" "$PREFIX/bin/mapproject" "$TREE/bin/"
for b in $GDAL_TOOLS; do cp "$DEPS/bin/$b" "$TREE/bin/"; done
cp "$PREFIX"/libexec/asp_*.py "$TREE/libexec/"

# Library closure, one copy per distinct real file, named by its SONAME.
LIBDIRS="--libdir $PREFIX/lib --libdir $VWLIB --libdir $DEPS/lib --libdir $DEPS/lib/csmplugins"
cd "$PREFIX"
python3 -I "$HERE/closure.py" $LIBDIRS --list $(for b in $BINS; do echo bin/$b; done) \
  | awk '/ MB  /{print $3}' > "$OUT/closure_names.txt"
declare -A seen
while read -r n; do
  for d in "$PREFIX/lib" "$VWLIB" "$DEPS/lib" "$DEPS/lib/csmplugins"; do
    if [ -e "$d/$n" ]; then
      real=$(readlink -f "$d/$n")
      if [ -z "${seen[$real]:-}" ]; then
        seen[$real]=1
        # Install under the SONAME so DT_NEEDED entries resolve directly.
        soname=$(readelf -d "$real" | awk -F'[][]' '/SONAME/{print $2}')
        cp "$real" "$TREE/lib/${soname:-$n}"
      fi
      # A NEEDED name that differs from the SONAME (e.g. libblas.so.3 ->
      # libopenblas.so.0) is recorded; consumers are rewritten below so the
      # tree needs no symlinks (and no duplicate copies).
      soname=$(readelf -d "$real" | awk -F'[][]' '/SONAME/{print $2}')
      [ -n "$soname" ] && [ "$soname" != "$n" ] && echo "$n $soname" >> "$OUT/renames.txt"
      break
    fi
  done
done < "$OUT/closure_names.txt"
# Libraries the closure needs but found neither in the ASP tree nor in the
# conda prefix (closure.py prints them as "missing"), e.g. libX11 for builds
# that still carry Qt. Take them from the conda prefix if it has them, else
# from the build image; they are absent in the Lambda image.
python3 -I "$HERE/closure.py" $LIBDIRS $(for b in $BINS; do echo bin/$b; done) \
  | awk '/^missing:/{for(i=2;i<=NF;i++) print $i}' > "$OUT/missing.txt"
while read -r l; do
  [ -e "$TREE/lib/$l" ] && continue
  src=$(ls "$DEPS/lib/$l" /lib/aarch64-linux-gnu/$l /usr/lib/aarch64-linux-gnu/$l 2>/dev/null | head -1)
  if [ -n "$src" ]; then cp -L "$src" "$TREE/lib/$l"; echo "added missing $l from $src"; else echo "WARNING: $l not found"; fi
done < "$OUT/missing.txt"

cp -rL "$DEPS/share/gdal" "$TREE/share/gdal"
cp -rL "$DEPS/share/proj" "$TREE/share/proj"
# ASP opens exactly plugins/usgscsm/libusgscsm.so (CsmModel.cc); the conda
# directory is a symlink chain to one file, so copy that one name only.
if [ -e "$DEPS/lib/csmplugins/libusgscsm.so" ]; then
  mkdir -p "$TREE/plugins/usgscsm" && cp -L "$DEPS/lib/csmplugins/libusgscsm.so" "$TREE/plugins/usgscsm/libusgscsm.so"
fi
cp -rL "$PREFIX/plugins/." "$TREE/plugins/" 2>/dev/null || true
# IsisPreferences is only looked up by builds with ISIS.
[ -e "$DEPS/IsisPreferences" ] && [ -e "$TREE/lib/libisis.so" ] && cp "$DEPS/IsisPreferences" "$TREE/"

# Optional: replace the ICU data library with the small stand-in (see icudata_stub.c).
if [ -n "${ICU_STUB:-}" ]; then
  for f in "$TREE"/lib/libicudata.so.*; do [ -L "$f" ] || cp "$ICU_STUB" "$f"; done
  echo "ICU data replaced by $ICU_STUB"
fi
if [ -s "$OUT/renames.txt" ]; then
  sort -u "$OUT/renames.txt" -o "$OUT/renames.txt"
  for f in "$TREE"/lib/*.so* "$TREE"/bin/*; do
    file "$f" | grep -q ELF || continue
    while read -r old new; do
      readelf -d "$f" | grep -q "\[$old\]" && patchelf --replace-needed "$old" "$new" "$f"
    done < "$OUT/renames.txt"
  done
  echo "rewrote NEEDED: $(tr '\n' ' ' < "$OUT/renames.txt")"
fi
# Optional: ship the netlib reference BLAS/LAPACK (NETLIB_DIR/lib) instead of
# OpenBLAS, behind a libopenblas.so.0 shim (see openblas_shim.c). Consumers
# keep their NEEDED libopenblas.so.0; the shim pulls in the three netlib
# libraries, from which the BLAS/LAPACK symbols then resolve.
if [ -n "${NETLIB_DIR:-}" ]; then
  rm -f "$TREE/lib/libopenblas.so.0"
  for l in libblas.so.3 libcblas.so.3 liblapack.so.3; do cp -L "$NETLIB_DIR/lib/$l" "$TREE/lib/$l"; done
  ${CC:-cc} -O2 -shared -fPIC -Wl,-soname,libopenblas.so.0 -o "$TREE/lib/libopenblas.so.0" \
    "$HERE/openblas_shim.c" -L"$NETLIB_DIR/lib" -Wl,--no-as-needed -llapack -lcblas -lblas
  echo "OpenBLAS replaced by netlib BLAS/LAPACK behind a libopenblas.so.0 shim"
fi
echo "raw tree: $(du -sm "$TREE" | cut -f1) MiB"
strip --strip-unneeded "$TREE"/lib/*.so* "$TREE"/plugins/*/*.so* $(for b in $BINS $GDAL_TOOLS; do echo "$TREE/bin/$b"; done) 2>/dev/null || true
# DT_RPATH (--force-rpath), not RUNPATH: Lambda exports LD_LIBRARY_PATH with
# /lib64 ahead of /opt/lib, and LD_LIBRARY_PATH overrides RUNPATH but not
# RPATH. Without this the image's libjson-c, libpcre2 and libstdc++ would
# shadow the layer's copies.
for b in $BINS $GDAL_TOOLS; do patchelf --force-rpath --set-rpath '$ORIGIN/../lib' "$TREE/bin/$b"; done
for f in "$TREE"/lib/*.so*; do patchelf --force-rpath --set-rpath '$ORIGIN' "$f" 2>/dev/null || true; done
echo "stripped tree: $(du -sm "$TREE" | cut -f1) MiB"
echo "highest glibc symbol version required: $(for f in "$TREE"/lib/*.so* "$TREE"/bin/*; do objdump -T "$f" 2>/dev/null | grep -oE 'GLIBC_2\.[0-9]+'; done | sort -t. -k2 -n -u | tail -1) (Amazon Linux 2023 has 2.34)"
du -sm "$TREE"/* | sort -rn | awk '{printf "  %5d MiB  %s\n", $1, $2}'

# Split: layer1 = everything but lib/; the rest = lib/ files, first-fit by size.
cd "$OUT"
LIMIT=262144000   # Lambda: 250 MiB unzipped, all layers plus function code
python3 - "$TREE" "$OUT" "$MAX_LAYERS" "$LIMIT" <<'PY'
import os, sys, subprocess
tree, out, maxl, limit = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
def size(p):
    if os.path.isdir(p):
        return sum(os.lstat(os.path.join(r, f)).st_size for r, _, fs in os.walk(p) for f in fs)
    return os.lstat(p).st_size
base = [d for d in os.listdir(tree) if d != 'lib']
layers = [[os.path.join(tree, d) for d in base]]
libs = sorted((os.path.join(tree, 'lib', f) for f in os.listdir(os.path.join(tree, 'lib'))), key=size, reverse=True)
bins = [[]]; fill = [0]
for l in libs:
    s = size(l)
    for i, b in enumerate(bins):
        if fill[i] + s <= limit: b.append(l); fill[i] += s; break
    else:
        bins.append([l]); fill.append(s)
layers += bins
total = size(tree)
MiB = 1024*1024
print(f'total unzipped: {total/MiB:.1f} MiB of 250 MiB, layers: {len(layers)} (limit {maxl})')
for i, files in enumerate(layers, 1):
    zp = os.path.join(out, f'layer{i}.zip')
    rel = [os.path.relpath(f, tree) for f in files]
    subprocess.run(['zip', '-q', '-r', '-9', '-y', zp] + rel, cwd=tree, check=True)
    print(f'  layer{i}.zip: {sum(size(f) for f in files)/MiB:7.1f} MiB unzipped, {os.path.getsize(zp)/MiB:7.1f} MiB zipped, {len(files)} entries')
print('FITS' if total <= limit and len(layers) <= maxl else 'DOES NOT FIT')
PY
