# ASP stereo tiles on AWS Lambda

Runs the per-tile stage of `stereo_dist` as Lambda invocations, with the slim
aarch64 ASP build from `slim/` as two layers. No VPC, no EFS: tiles read their
inputs from S3 through GDAL's `/vsis3/` and keep everything else in `/tmp`.
Background and measurements are in `slim/NOTES.md`.

## Pieces

| file | role |
|---|---|
| `template.yaml` | CloudFormation: execution role, two ASP layers, one function, optional output bucket |
| `stand_up.sh` | stage the zips into a same-region bucket and deploy the stack (env-driven, `--yes` to skip the prompt) |
| `build_function.sh` | zip `lambda_handler.py` |
| `lambda_handler.py` | the function: modes `dem`, `mapproject`, `plan`, `tile`, `mosaic`, `catalog` |
| `invoke.py` | drive a whole job from a laptop, report timings and billing, sweep memory sizes |
| `local_test.sh` | run every mode in the Lambda base image with local files, no AWS |

## One function, six modes

The event's `mode` selects the step; a job is a prefix, `s3://bucket/jobs/<name>/`.

- `dem`: footprint from the camera XML corners, the covering Copernicus GLO-30
  tiles mosaicked and clipped with `gdalbuildvrt` and `gdalwarp`, EGM2008
  heights converted to WGS84 ellipsoid heights by PROJ with the grid fetched
  over its CDN. Writes `<job>/dem.tif`. Agrees with ASP's `dem_geoid` to a few
  millimetres (max 6 mm on the Atlanta tile).
- `mapproject` (strips strategy only): one full strip mapprojected onto the DEM
  and written as a cloud-optimized GeoTIFF, `<job>/<left|right>_map.tif`.
- `plan`: the tile list and the two statistics files every tile shares, plus
  `<job>/plan.json`. Two strategies:
  - `strips`, for testing and comparison: tiles read their window from the mapprojected strips on S3
    (about 27 MB per 1024 px tile with 256 px padding). The tile list comes
    from `stereo_parse --stereo-dist-tile-params` and the statistics from
    `stereo_pprc --stop-after-stats` on the full mapprojected images, exactly
    as `stereo_dist` does.
  - `pertile`, the default: the plan fixes one output grid from
    `mapproject_single --query-projection` on both strips and lays the tiles
    over the overlap; each tile mapprojects only its own padded window (about
    1.3 s per strip). The statistics come from a coarse mapprojection of the
    overlap (`stats_tr`, default 16 times `tr`).
    When the job covers at least half of the images, the plan downloads them to
    `/tmp` one after the other and mapprojects the first while the second
    arrives; otherwise, or when they do not fit, it reads them over `/vsis3/`.
    `fetch_images` true or false in the event decides it outright.
- `tile`: `stereo_tile` for one tile, pprc through point2dem. Uploads the tile
  DEM and the logs to `<job>/tiles/<index>/`, and a result JSON to
  `<job>/results/`. The DEM covers the tile plus `dem_clip` DEM pixels per side
  (driver: `--dem-clip`, default 16, -1 for the whole padding), which leaves the
  mosaic something to blend and drops the poor heights near the outer edge of
  the padding. The rest stays in `/tmp` unless asked for:
  - `keep` (driver: `--keep run-PC.tif run-F.tif`) adds tile products, such as
    the point cloud and the disparity, some 70 MB per 2048 px tile.
  - `ortho` (driver: `--ortho left right`, `pertile` only) adds the tile's
    mapprojected images, without padding, as `<left|right>_ortho.tif`.
- `mosaic`: `dem_mosaic` over the tile DEMs to `<job>/mosaic/run-DEM.tif`, then
  the catalog.
- `catalog`: `<job>/catalog.json`, the job's rasters in gridlook's catalog
  format. `mosaic` writes it; with `--no-mosaic` the driver runs this mode
  instead, and the job's product is its tile DEMs.

For tiles up to 1536 px the driver caps the correlator's buffers at 1500 MB
(`--corr-memory-limit`, 0 for ASP's own default). ASP then narrows the search of
its least certain pixels when a tile would need more, and skips some of them.
Without the cap, tiles over tall buildings ran out of memory at 3008 MB.

## Outputs for viewing

Every raster of a job is a cloud-optimized GeoTIFF with overviews, which gridlook
uses as zoom levels, and carries an EPSG code. A `t_srs` without one stops the
job in `plan`, before the tiles run.

Mapprojected images are Float32. `map_ot` (driver: `--map-ot Int16`) stores
them as whole DNs at about a third of the size, for a strip that would not fit
in `/tmp` or for orthoimages to view. Use Int16 rather than UInt16: ASP's nodata
value, -32768, becomes 0 in an unsigned type, which valid pixels can round to.

Shared state between tiles is twelve floats (the statistics) and one tile-list
line. Cameras are fetched to `/tmp/cameras/<name>` in every invocation because
ASP records the camera path in the mapprojected image and reloads it from
there in later steps.

## Stand up

```bash
export AWS_PROFILE=...            # an identity that can create IAM roles
REGION=us-east-1 CREATE_BUCKET=true \
OUTPUT_BUCKET=my-asp-results ARTIFACT_BUCKET=my-asp-artifacts \
LAYER_DIR=~/ignore/asp-slim/layers deployment/aws/stand_up.sh
```

In an account whose IAM grants allow creating roles only with a permissions
boundary attached, also set `PERMISSIONS_BOUNDARY_ARN` to that policy's ARN
(for example `arn:aws:iam::<account>:policy/asp-lambda-boundary`); the role's
effective permissions become the intersection of its inline policy and the
boundary. Leave it unset elsewhere.

`LAYER_DIR` holds `layer1.zip` and `layer2.zip` from `slim/build_slim.sh`.
Without it, set `DIST_BUCKET` (and `DIST_PREFIX`, `VERSION`) to a distribution
bucket populated by the release workflow. The script checks the unzipped total
against Lambda's 250 MiB limit before touching AWS.

## Run a job

The driver needs only boto3. A profile created by `aws login` (the browser
sign-in, stored as a `login_session`) is understood by boto3 1.40 or later
with the CRT extra installed: `pip install "boto3" "botocore[crt]"`. Older
boto3 releases report "Unable to locate credentials" for such a profile
even though the AWS CLI works.

```bash
python3 deployment/aws/invoke.py --job s3://my-asp-results/jobs/atl-pertile \
    --strategy pertile --billing --report pertile.json
python3 deployment/aws/invoke.py --job s3://my-asp-results/jobs/atl-strips \
    --strategy strips --tiles 10 --memory 4096 6144 10240 --billing
```

The defaults are the SpaceNet Atlanta WorldView-2 pair and the 4096 px test
window used throughout `slim/NOTES.md` (4 tiles of 2048 px with 256 px padding; `--tile-size 1024` gives the 16-tile layout of the comparisons).
`--billing` adds Lambda's billed duration and max memory from CloudWatch Logs
to every step; `--memory` repeats the tile step at each size and restores the
original setting.

## Test without AWS

```bash
podman run --rm --entrypoint bash --memory 10g --cpus 6 \
  -v asp-slim-vol:/vol -v "$PWD":/src:ro -v ~/ignore/asp-slim:/work \
  public.ecr.aws/lambda/python:3.13-arm64 \
  /src/deployment/aws/local_test.sh /vol/layers-vsi /work/lambda_local /work/data /work/run1/cop30-adj.tif 10 6
```

## Environment the function relies on

Set in `template.yaml`: `CSM_PLUGIN_PATH`, `GDAL_DATA`, `PROJ_DATA`,
`PROJ_NETWORK=ON`, `CURL_CA_BUNDLE` and `SSL_CERT_FILE` (the conda-built curl
has a CA path baked in that does not exist on Amazon Linux; without these every
HTTPS request, hence all of S3, fails), `GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR`,
a 1 MiB `/vsis3/` read chunk, and `HOME=/tmp`.
