#!/bin/bash
# Run the Phase 1 test case (mapproject both images, stereo_dist, compare the
# DEM with the reference) using the ASP tree whose bin/ directory is given.
#
# usage: run_test.sh BIN_DIR OUT_DIR REF_DEM [PROCESSES]
# Expects to run inside the work container with /work/run1 holding
# cop30-adj.tif and /work/data holding the P003 images and XMLs.
set -u
BIN=$1; OUT=$2; REF=$3; PROCS=${4:-4}
export PATH="$BIN:$PATH"
mkdir -p "$OUT" && cd "$OUT"
echo "tree: $BIN"; stereo_corr --version 2>&1 | head -1
for s in left right; do
  /usr/bin/time -f "mapproject $s: %e s, %M KB" mapproject --threads 8 --t_srs EPSG:32616 --tr 0.5 \
    --t_projwin 740250 3719252 742298 3721300 /work/run1/cop30-adj.tif \
    /work/data/${s}_P003.TIF /work/data/${s}_P003.XML ${s}_map.tif > mapproject_$s.log 2>&1 \
    || { echo "mapproject $s FAILED"; tail -5 mapproject_$s.log; exit 1; }
  grep "^mapproject" mapproject_$s.log
done
/usr/bin/time -f "stereo_dist: %e s, %M KB" stereo_dist --tile-size 1024 --tile-padding 256 \
  --processes $PROCS --threads-multiprocess 2 --threads-singleprocess 8 \
  --stereo-algorithm asp_mgm --corr-tile-size 1536 --point2dem-options "--tr 1.0" \
  --dem /work/run1/cop30-adj.tif left_map.tif right_map.tif \
  /work/data/left_P003.XML /work/data/right_P003.XML dist/run > stereo_dist.log 2>&1 \
  || { echo "stereo_dist FAILED"; grep -E "ERROR|Error|Traceback" stereo_dist.log | head -5; exit 1; }
grep "^stereo_dist" stereo_dist.log
ls dist/run-*_*/run-DEM.tif 2>/dev/null | wc -l | sed 's/^/tile DEMs: /'
geodiff --absolute dist/run-DEM.tif "$REF" -o diff > geodiff.log 2>&1
grep -E "Max|Mean|StdDev|Median" geodiff.log | head -4
gdalinfo -stats diff-diff.tif 2>/dev/null | grep -E "STATISTICS_(MAXIMUM|MEAN|VALID)"
