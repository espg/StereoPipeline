#!/bin/bash
# Run inside public.ecr.aws/lambda/python:3.13-arm64 (AL2023, glibc 2.34,
# no /usr/bin/time, no cmp): unzip the layers under /opt, then run
# mapproject and one stereo tile with the image's own python3 and compare
# the outputs with a reference run.
#
# usage: lambda_test.sh LAYER_DIR RUN_DIR REF_DIR TILE_INDEX
#   LAYER_DIR  holds layer*.zip
#   RUN_DIR    copy of a stereo_dist run (prefix dist/run) whose tile dir
#              for TILE_INDEX has been removed; left_map.tif/right_map.tif there
#   REF_DIR    the untouched run to compare against
set -u
LAYERS=$1; RUN=$2; REF=$3; TILE=$4
python3 - "$LAYERS" <<'PY'
import glob, os, sys, zipfile
for z in sorted(glob.glob(os.path.join(sys.argv[1], 'layer*.zip'))):
    with zipfile.ZipFile(z) as f: f.extractall('/opt')
PY
chmod +x /opt/bin/*
echo "image: $(. /etc/os-release; echo $PRETTY_NAME), $(ldd --version | head -1), $(python3 --version), $(nproc) cpus"
echo "layers unzipped under /opt: $(du -sm /opt | cut -f1) MiB"
echo "LD_LIBRARY_PATH=$LD_LIBRARY_PATH"
echo -n "libraries resolved outside /opt by stereo_corr: "; ldd /opt/bin/stereo_corr | grep -v "/opt/lib\|ld-linux\|linux-vdso" | awk "{print \$3}" | tr "\n" " "; echo
export PATH=/opt/bin:$PATH CSM_PLUGIN_PATH=/opt/plugins/usgscsm
echo -n "unresolved libraries: "; for b in /opt/bin/*; do file "$b" 2>/dev/null | grep -q ELF && ldd "$b" | grep "not found"; done | sort -u | tee /dev/stderr | wc -l
stereo_corr --version | head -1 || { echo "stereo_corr does not start"; exit 1; }
cd "$RUN"
TIMEFORMAT='%R s wall'
# The mapproject Python driver runs its tiles through GNU parallel (Perl),
# which the Lambda image lacks; a function calls mapproject_single directly
# with the window it needs, as stereo_dist does.
echo -n "mapproject_single right image (6 threads): "; { time mapproject_single --threads 6 --t_srs EPSG:32616 --tr 0.5 \
  --t_projwin 740250 3719252 742298 3721300 /work/run1/cop30-adj.tif /work/data/right_P003.TIF /work/data/right_P003.XML \
  lambda_right_map.tif > lambda_mapproject.log 2>&1 ; } 2>&1 || { echo "mapproject_single FAILED"; tail -5 lambda_mapproject.log; }
python3 -c "import filecmp,sys; print('mapprojected image identical to reference:', filecmp.cmp('lambda_right_map.tif', '$REF/right_map.tif', shallow=False))"
TDIR=$(sed -n "$((TILE+1))p" dist/run-distTileList.txt | awk '{print "run-"$1"_"$2"_"$3"_"$4}')
echo -n "stereo_tile $TILE ($TDIR), 6 threads: "; { time python3 /opt/bin/stereo_tile --tile-index $TILE --entry-point 0 --stop-point 9 --threads 6 \
  --dem /work/run1/cop30-adj.tif "--point2dem-options=--tr 1.0" --stereo-algorithm asp_mgm --corr-tile-size 1536 \
  left_map.tif right_map.tif /work/data/left_P003.XML /work/data/right_P003.XML dist/run > lambda_tile.log 2>&1 ; } 2>&1 \
  || { echo "stereo_tile FAILED"; grep -E "ERROR|Error|Traceback" -A3 lambda_tile.log | head -20; }
python3 - "$TDIR" "$REF" <<'PY'
import filecmp, os, sys
d, ref = sys.argv[1], sys.argv[2]
for f in ['run-DEM.tif', 'run-PC.tif', 'run-F.tif']:
    a, b = f'dist/{d}/{f}', f'{ref}/dist/{d}/{f}'
    print(f'{f}: {os.path.getsize(a) if os.path.exists(a) else "missing"} bytes, identical to reference: {os.path.exists(a) and filecmp.cmp(a, b, shallow=False)}')
PY
# Peak memory of the tile run: the kernel's cgroup high-water mark, if visible.
for f in /sys/fs/cgroup/memory.peak /sys/fs/cgroup/memory/memory.max_usage_in_bytes; do [ -r $f ] && echo "container peak memory: $(($(cat $f)/1048576)) MiB"; done
