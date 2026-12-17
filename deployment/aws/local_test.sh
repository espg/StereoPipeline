#!/bin/bash
# Exercise lambda_handler.py end to end inside the Lambda base image
# (public.ecr.aws/lambda/python:3.13-arm64) with local paths instead of S3:
# dem, then the pertile strategy (plan, one tile, mosaic), then the strips
# strategy (mapproject both strips, plan, the same tile, mosaic). Prints one
# JSON result per step. Needs network for the dem step (Copernicus tiles and
# PROJ's EGM2008 grid).
#
# usage: local_test.sh LAYER_DIR JOB_DIR DATA_DIR DEM TILE_INDEX [THREADS]
#   LAYER_DIR  holds layer1.zip and layer2.zip
#   JOB_DIR    scratch directory for the jobs (job prefixes are JOB_DIR/<name>)
#   DATA_DIR   left_P003.TIF/XML and right_P003.TIF/XML (SpaceNet Atlanta)
#   DEM        ellipsoid-height DEM for the plan/mapproject steps
#   TILE_INDEX tile to run (10 is the centre tile of the 4x4 test window)
set -u
LAYERS=$1; JOB=$2; DATA=$3; DEM=$4; TILE=$5; THREADS=${6:-6}
H="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lambda_handler.py"
python3 - "$LAYERS" <<'PY'
import glob, os, sys, zipfile
for z in sorted(glob.glob(os.path.join(sys.argv[1], 'layer*.zip'))):
    with zipfile.ZipFile(z) as f: f.extractall('/opt')
PY
chmod +x /opt/bin/*
export PATH=/opt/bin:$PATH CSM_PLUGIN_PATH=/opt/plugins/usgscsm GDAL_DATA=/opt/share/gdal PROJ_DATA=/opt/share/proj
export PROJ_NETWORK=ON CURL_CA_BUNDLE=/etc/pki/tls/certs/ca-bundle.crt SSL_CERT_FILE=/etc/pki/tls/certs/ca-bundle.crt
# No AWS credentials here: GDAL reads the public Copernicus bucket unsigned.
export AWS_NO_SIGN_REQUEST=YES
echo "image: $(. /etc/os-release; echo $PRETTY_NAME), $(python3 --version), $(nproc) cpus, layers $(du -sm /opt | cut -f1) MiB"
rm -rf "$JOB"; mkdir -p "$JOB"

COMMON=$(cat <<EOF
"left_image": "$DATA/left_P003.TIF", "right_image": "$DATA/right_P003.TIF",
"left_camera": "$DATA/left_P003.XML", "right_camera": "$DATA/right_P003.XML",
"dem": "$DEM", "t_srs": "EPSG:32616", "tr": 0.5, "projwin": [740250, 3719252, 742298, 3721300],
"tile_size": 1024, "tile_padding": 256, "point2dem_options": "--tr 1.0", "threads": $THREADS
EOF
)
step() { # name, event-json
  echo "##### $1"
  python3 "$H" "$2" > "$JOB/$1.out" 2>&1; rc=$?
  if [ $rc -ne 0 ]; then echo "FAILED (exit $rc):"; tail -30 "$JOB/$1.out"; return 1; fi
  # The result is the last JSON document printed (the handler's json.dumps line).
  python3 - "$JOB/$1.out" <<'PY'
import json, sys
lines = open(sys.argv[1]).read().splitlines()
res = next(json.loads(l) for l in reversed(lines) if l.startswith('{') and '"mode"' in l)
keep = {k: res[k] for k in ('mode', 'strategy', 'which', 'index', 'n_tiles', 'wall_s', 'max_rss_mb', 'timings_s', 'bytes', 'uploaded', 'tile_dir') if k in res}
print(json.dumps(keep, sort_keys=True))
PY
}

step dem "{\"mode\": \"dem\", \"job\": \"$JOB/demjob\", $COMMON}"

step pertile_plan "{\"mode\": \"plan\", \"strategy\": \"pertile\", \"job\": \"$JOB/pertile\", $COMMON}" && \
step pertile_tile "{\"mode\": \"tile\", \"job\": \"$JOB/pertile\", \"index\": $TILE, \"threads\": $THREADS}" && \
step pertile_mosaic "{\"mode\": \"mosaic\", \"job\": \"$JOB/pertile\", \"threads\": $THREADS}"

step strips_map_left "{\"mode\": \"mapproject\", \"which\": \"left\", \"job\": \"$JOB/strips\", $COMMON}" && \
step strips_map_right "{\"mode\": \"mapproject\", \"which\": \"right\", \"job\": \"$JOB/strips\", $COMMON}" && \
step strips_plan "{\"mode\": \"plan\", \"strategy\": \"strips\", \"job\": \"$JOB/strips\", $COMMON}" && \
step strips_tile "{\"mode\": \"tile\", \"job\": \"$JOB/strips\", \"index\": $TILE, \"threads\": $THREADS}" && \
step strips_mosaic "{\"mode\": \"mosaic\", \"job\": \"$JOB/strips\", \"threads\": $THREADS}"
echo "##### done; outputs under $JOB"
