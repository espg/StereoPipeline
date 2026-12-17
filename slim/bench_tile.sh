#!/bin/bash
# A/B timing of one stereo tile and one mapproject_single between two
# assembled trees, in the work container. Runs alternate A, B, A, B ... so
# machine drift affects both equally. Outputs are compared byte-for-byte
# with a reference run, and with geodiff when they differ.
#
# usage: bench_tile.sh TREE_A TREE_B RUN_SRC REF TILE N OUT
#   TREE_A/B  assembled trees (with bin/)
#   RUN_SRC   a stereo_dist run layout: left_map.tif right_map.tif dist/run-*
#   REF       untouched run to compare against (REF/right_map.tif, REF/dist/TDIR)
#   TILE      tile index into dist/run-distTileList.txt
#   N         repetitions per tree
#   OUT       work directory
set -u
A=$1; B=$2; SRC=$3; REF=$4; TILE=$5; N=$6; OUT=$7
THREADS=${THREADS:-6}
GEODIFF=$(ls /vol/install/bin/geodiff /vol/install-slim234/bin/geodiff 2>/dev/null | head -1)
mkdir -p "$OUT"
TDIR=$(sed -n "$((TILE+1))p" "$SRC/dist/run-distTileList.txt" | awk '{print "run-"$1"_"$2"_"$3"_"$4}')
for t in A B; do
  d="$OUT/run_$t"; rm -rf "$d"; mkdir -p "$d/dist"
  cp "$SRC/left_map.tif" "$SRC/right_map.tif" "$d/"
  find "$SRC/dist" -maxdepth 1 -type f ! -name 'run-DEM.tif*' ! -name '*-log-*' -exec cp {} "$d/dist/" \;
done
echo "tile $TILE ($TDIR), $THREADS threads, $N repetitions each; A=$A B=$B"
echo "lib totals: A $(du -sm $A/lib | cut -f1) MiB, B $(du -sm $B/lib | cut -f1) MiB"
printf "%-4s %-3s %12s %10s %12s %10s\n" tree run mapproj_s mapproj_KB tile_s tile_KB
for i in $(seq 1 "$N"); do
  for t in A B; do
    tree=$([ $t = A ] && echo "$A" || echo "$B"); d="$OUT/run_$t"
    export PATH="$tree/bin:$PATH" CSM_PLUGIN_PATH="$tree/plugins/usgscsm"
    cd "$d"; rm -rf "dist/$TDIR" right_bench.tif
    /usr/bin/time -f "%e %M" -o time_m.txt "$tree/bin/mapproject_single" --threads $THREADS --t_srs EPSG:32616 --tr 0.5 \
        --t_projwin 740250 3719252 742298 3721300 /work/run1/cop30-adj.tif /work/data/right_P003.TIF /work/data/right_P003.XML \
        right_bench.tif > mapproject.log 2>&1; m=$(tail -1 time_m.txt)
    /usr/bin/time -f "%e %M" -o time_s.txt python3 "$tree/bin/stereo_tile" --tile-index $TILE --entry-point 0 --stop-point 9 --threads $THREADS \
        --dem /work/run1/cop30-adj.tif "--point2dem-options=--tr 1.0" --stereo-algorithm asp_mgm --corr-tile-size 1536 \
        left_map.tif right_map.tif /work/data/left_P003.XML /work/data/right_P003.XML dist/run > tile.log 2>&1; s=$(tail -1 time_s.txt)
    printf "%-4s %-3s %12s %10s %12s %10s\n" $t $i $(echo $m | cut -d' ' -f1) $(echo $m | cut -d' ' -f2) $(echo $s | cut -d' ' -f1) $(echo $s | cut -d' ' -f2)
    PATH=${PATH#"$tree/bin:"}
  done
done
echo "--- output comparison with $REF (last repetition)"
for t in A B; do
  d="$OUT/run_$t"
  printf "%s mapproject: %s\n" $t "$(cmp -s $d/right_bench.tif $REF/right_map.tif && echo identical || echo DIFFERENT)"
  for f in run-DEM.tif run-PC.tif run-F.tif; do
    if cmp -s "$d/dist/$TDIR/$f" "$REF/dist/$TDIR/$f"; then echo "$t $f: identical"; else
      echo "$t $f: DIFFERENT"
      if [ "$f" = run-DEM.tif ] && [ -n "$GEODIFF" ]; then
        (cd "$d" && "$GEODIFF" --absolute "dist/$TDIR/$f" "$REF/dist/$TDIR/$f" -o geodiff_$t > geodiff_$t.log 2>&1; grep -E "Max|Mean|StdDev" geodiff_$t.log | tr "\n" " "; echo)
      fi
    fi
  done
done
