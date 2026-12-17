# Lambda deployment notes

Running log for `deployment/aws/`. Build and sizing of the layers themselves
is in `slim/NOTES.md`.

## Design decisions (2026-12-10)

- zagg's pattern: CloudFormation stack from pre-built zips, `stand_up.sh`
  wrapper, one function dispatching on the event, CI on native arm runners.
- No VPC, no EFS. The probe in `slim/NOTES.md` showed `stereo_tile` reads
  only its window from remote mapprojected images through `/vsis3/` once two
  one-line fixes in `Core/FileUtils.cc` are in (27.5 MB per 1024 px tile).
  Shared state is 12 floats (the statistics) and a tile-list line.
- Two input strategies, both implemented so they can be compared: `strips`
  (mapproject the whole strips once, tiles read windows) and `pertile` (each
  tile mapprojects its own padded window; statistics from a coarse
  mapprojection).
- One function at 10 GB memory and 10 GB `/tmp`; the memory sweep in
  `invoke.py` measures wall time and GB-seconds at other sizes.
- DEM prepared on the fly per job from Copernicus GLO-30 (eu-central-1, the
  only public S3 copy) with `gdalwarp` and PROJ's EGM2008 grid over the CDN,
  instead of shipping `dem_geoid` and its 12 MB grid.
- Account: personal (free tier: 400,000 GB-s and 1M requests per month,
  about $5.33 of arm64 compute, roughly 600 tiles at 10 GB x 65 s).

## Things found while building

- The conda-built curl inside GDAL and PROJ has a CA bundle path from the
  build machine baked in; every HTTPS request fails with "error adding trust
  anchors" until `CURL_CA_BUNDLE`/`SSL_CERT_FILE` point at the image's
  bundle (`/etc/pki/tls/certs/ca-bundle.crt` on Amazon Linux 2023).
- ASP records the camera file path in the mapprojected image and loads the
  camera from that path again in stereo_parse/stereo_pprc (session
  `dgmapdg`). Cameras are therefore fetched to the fixed
  `/tmp/cameras/<name>` in every invocation.
- `gdalbuildvrt` drops `AREA_OR_POINT`. Copernicus tiles (and `dem_geoid`
  output) are PixelIsPoint; ASP shifts Point rasters by half a pixel, so a
  clipped DEM written as Area compares 29 m off on slopes while every GDAL
  sample agrees to a millimetre. The dem step reads the flag from the source
  tile and writes it back with `gdal_translate -mo`. Also snap the clip
  window to the source grid: Copernicus origins sit half a pixel off whole
  degrees, so `gdalwarp -tap` misaligns.
- `boto3.head_object` needs credentials even for a public bucket; the
  existence check falls back to an unsigned HTTPS HEAD.
- `stereo_tile` forwards unknown options to the stereo tools, so
  `--accept-provided-mapproj-dem` is available if the DEM path string ever
  differs between mapprojection and stereo; the handler avoids the need by
  using the same `gdal_path()` string in both.

## PROJ vs dem_geoid (EGM2008 -> ellipsoid), Atlanta tile N33 W085

| conversion | max abs diff | mean abs diff |
|---|---|---|
| `gdalwarp -s_srs EPSG:4326+3855 -t_srs EPSG:4326+4979`, full tile | 6.3 mm | 1.3 mm |
| dem step (clip to footprint + margin, Point flag kept) | 3.4 mm | 1.5 mm |

Both against `dem_geoid --geoid EGM2008 --reverse-adjustment` (NGA's spline
interpolation of the same 2.5' grid; PROJ interpolates bilinearly).

## Local end-to-end test, Lambda base image (`local_test.sh`)

`public.ecr.aws/lambda/python:3.13-arm64`, 6 threads, local files, SpaceNet
Atlanta 4096 px window, tile 10. Handler wall times and peak RSS of the tools.

| step | wall | peak RSS | notes |
|---|---|---|---|
| dem | 7.9 s | 82 MB | 738 x 285 px, buildvrt 1.9 s, warp 3.0 s (grid over the CDN) |
| plan, pertile | 3.3 s | 871 MB | 2 query-projection 0.4 s, coarse maps 0.9 + 1.3 s, stats 0.3 s |
| tile, pertile | 64.3 s | 1,191 MB | mapproject windows 1.27 + 1.27 s, stereo_tile 61.7 s |
| mosaic | 0.3 s | 131 MB | one tile |
| mapproject left / right (strips) | 8.0 / 8.3 s | 521 / 552 MB | 7.1 s mapproject + 0.8 s COG, 72 MB each |
| plan, strips | 1.2 s | 367 MB | stereo_parse tile list 0.2 s, stats 1.0 s |
| tile, strips | 61.9 s | 1,200 MB | |

Outputs against the master build's tile 10 (`run_master`):

| strategy | DEM vs master |
|---|---|
| strips | byte-identical (DEM, PC, F) |
| pertile | mean abs diff 1.1 cm, max 1.19 m, same 97.29% valid |

Statistics (min max median nmad p2 p98), pertile coarse vs strips full:

| | left | right |
|---|---|---|
| strips (full res) | -89.1 2363.0 271.1 99.3 157.0 679.4 | -19.6 2319.5 303.3 104.9 171.9 740.9 |
| pertile (8 m) | -57.7 1997.1 270.5 98.9 157.3 678.2 | 57.9 2171.7 302.3 104.3 172.2 739.1 |

The normalization uses the robust columns (median, NMAD, percentiles), which
agree to about 0.3%; min and max differ because the coarse sample misses the
extremes.

## First runs on the real service (2026-12-10/11)

> Correction (2026-12-16): every per-tile figure below, and the pertile row
> above, was run with the statistics bug described in "Per-tile and strips
> agree" at the end. The window's edge adds to the difference too. Do not read
> them as the accuracy of the per-tile strategy.

Stack `asp-lambda`, us-east-1, personal account; function `asp-stereo`,
10,240 MB (6 vCPU), 10 GB /tmp, python3.13 arm64. Three things broke on the
way to the first clean run, none of them in the handler logic:

1. **libomp affinity assertion.** `mapproject_single` aborted at startup with
   `OMP: Error #13: Assertion failure at kmp_affinity.cpp(3211)`. LLVM's
   OpenMP runtime probes the CPU topology inside Lambda's Firecracker microVM
   and fails; podman on the laptop exposes a normal topology, so the local
   Lambda-image test never hit it. ASP only uses OpenMP in RANSAC, bundle
   adjustment and the rig code, but `libomp.so` is linked by AspCore,
   AspCamera, AspSessions, VwMath and conda's OpenCV, CHOLMOD and muparser,
   so it initializes in every process. `KMP_AFFINITY=disabled` (template env
   and handler default).
2. **Third plain-filesystem existence check.** `StereoSession.cc` checked
   the `--dem` path with `boost::filesystem::exists`; switched to
   `asp::fileExists` (commit on `slim-build`, merged here).
3. **SpaceNet "assembly" strips are not what their XML describes.** The
   bucket's `AOIs/AOI_6_Atlanta/<catid>/PAN/*_assembly_PAN{,_cog}.tif` are
   36745 x 57947 px mosaics of several DigitalGlobe product parts, but the
   XML beside them is byte-identical (md5) to the P003 part's XML, which
   describes 35180 x 13044 px. Mapprojecting the assembly with that camera
   puts it several parts off: every tile correlated with a search range
   starting near (340, 450) px and the DEMs came out 500 to 800 m wrong.
   The P003 parts themselves are no longer at the public paths recorded in
   `slim/NOTES.md`; the local copies were uploaded to
   `s3://asp-lambda-espg/inputs/` and are the driver's defaults.

### Per-tile strategy, P003 inputs, 16 tiles of 1024 px, padding 256

| step | handler wall | billed | notes |
|---|---|---|---|
| dem | 5.8 s | 5.8 s | Copernicus tiles from eu-central-1, PROJ grid from the CDN |
| plan | 21.0 s | 21.0 s | query-projection x2, coarse maps x2 of the striped raw TIFs over S3, stats |
| 16 tiles, concurrent | 92 to 135 s each, 149 s wall | 1,926 s = 19,262 GB-s | mapproject windows 4.0 to 4.8 s per strip, stereo_tile 83 to 125 s |
| mosaic | 7.4 s | 7.4 s | |

Cold-start sandboxes report 1.7 to 2.3 GB max memory for a tile (warm ones
re-used from the failed run report their earlier peak, up to 5.3 GB, which
is a property of Lambda's REPORT line, not of this run). Tile 10's
full-resolution search range: Min (-3, -15), 12 x 32 px.

Against the master build's tiles (`run_master`): mean abs difference 2 to
30 cm per tile, mosaic mean 12.6 cm, 98.46% valid vs 98.50%; isolated
pixels differ by up to 27 m. The 16 tiles cost about $0.26 of compute at the
arm64 rate, 4.8% of the monthly free tier.

Compared with the laptop (same Lambda base image, 6 threads): the stereo
stage takes about twice as long (118 s vs 62 s) and the window
mapprojection three times (4.4 s vs 1.3 s, striped TIFF rows over S3), so
a Lambda vCPU is roughly half a laptop core here.

### Strips strategy, P003 inputs, 16 tiles of 1024 px, padding 256

| step | handler wall | billed | notes |
|---|---|---|---|
| dem | 6.0 s | 6.0 s | |
| mapproject left / right | 23.0 / 23.5 s | 46.4 s | 4096 px window at 0.5 m from the striped raw TIFs on S3 (8 s on the laptop), COG written |
| plan | 6.0 s | 6.0 s | stereo_parse tile list + stats on the strips via /vsis3 |
| 16 tiles, concurrent | 67 to 124 s each, 137 s wall | 1,585 s = 15,849 GB-s | windows read from the strips via /vsis3 |
| mosaic | 6.8 s | 6.8 s | |

Against the master tiles: mean abs difference 1 to 23 cm per tile, mosaic
mean 5.8 cm, 98.53% valid. Not byte-identical (the laptop strips test was):
the DEM is now the dem step's product, 3 mm from the workstation file.

Per-tile vs strips at 1024: tiles 19,262 vs 15,849 GB-s (strips 18% less on
the tile stage, plus 464 GB-s of strip mapprojection it needs first); DEM
agreement with master equivalent (12.6 vs 5.8 cm mosaic mean). Per-tile has
no serial step before the fan-out.

### CPU utilization per stage (laptop, Lambda base image, 6 threads, tile 10)

| stage | wall | user+sys | cores busy |
|---|---|---|---|
| stereo_pprc | 4.2 s | 10.3 s | 2.5 |
| stereo_corr (MGM, one correlation block) | 55.1 s | 113.3 s | 2.1 |
| stereo_blend | 0.3 s | 0.3 s | 0.9 |
| stereo_rfne | 1.1 s | 1.0 s | 0.9 |
| stereo_fltr | 1.7 s | 4.7 s | 2.8 |
| stereo_tri | 4.0 s | 15.9 s | 3.9 |
| point2dem | 3.0 s | 9.6 s | 3.2 |

Correlation is 80% of the tile and keeps about two cores busy: with
`asp_mgm` the whole padded tile is one correlation block
(`--corr-tile-size` = tile + 2 x padding, ASP refuses smaller), and ASP's
parallelism for SGM/MGM comes from processing several blocks, as
`stereo_dist --processes` does with separate stereo_tile processes. So a
10 GB function (6 vCPU) runs a tile on about 2.2 cores. Options: size the
function near 4 GB (about 2.3 vCPU) and keep one tile per invocation, or
keep 10 GB and run three tiles per invocation as concurrent subprocesses.
Bigger tiles do not change the utilization. The handler now reports
`cpu_s` and `cores_busy` per invocation (children's rusage).

### 2048 px tiles, padding 256 (4 tiles for the window), 10,240 MB

| strategy | tiles | tile stage billed | mosaic vs master | notes |
|---|---|---|---|---|
| strips | 175 to 253 s each, 266 s wall | 928 s = 9,284 GB-s | mean 19 cm, max 21 m, 98.27% valid | plus 2 x 23 s strip mapprojection |
| pertile | 220 to 322 s each | 1,184 s = 11,840 GB-s | mean 24 cm, max 24 m, 98.17% valid | window mapprojection 9 to 11 s per strip per tile |

Against 1024 px tiles (16 tiles, strips): 9,284 vs 15,849 GB-s, 41% less for
the same window, as the padding overhead ratio predicts (1.56 vs 2.25).
Peak memory 2.5 to 3.5 GB per tile. 2048/256 is now the default.

4096 px tiles were not run: about 8 GB and roughly 800 s per tile by the
measured scaling (0.3 GB and about 37 s per Mpx of padded tile on top of a
fixed part), too close to the 900 s ceiling, and the required memory forces
paying for vCPUs MGM does not use.

### Driver: synchronous invocations lose responses past about five minutes

Three of the four 2048 per-tile invocations completed on the service (321 s,
results written to S3) but the synchronous `lambda:Invoke` call never got
the response; the idle HTTPS connection was dropped on the way and botocore
waited out its 920 s read timeout. Tiles are now invoked asynchronously
(`InvocationType=Event`, retries pinned to 0 in the stack) and the driver
polls S3 for the result JSON the handler writes, zagg's pattern.

### Budget

After the 1024 and 2048 runs of both strategies and the mis-registered
first run: 103 invocations, 96,888 GB-s, 24.2% of the monthly free tier,
$1.29 at the arm64 rate if it were billed.

## Memory sweep: tile size x Lambda size (strips job tiles, 4096 px window)

Generated by `deployment/aws/sweep_report.py` from the driver reports
(`~/ignore/asp-slim/lambda_runs/sweep-*.json`). Tile stage only; the window
is 16.8 Mpx of output; the strip-pair column projects to 2.13 Gpx (the
SpaceNet assembly's size) at the measured GB-s per Mpx. Per-tile-strategy
tiles additionally mapproject their own windows (2 x 4.4 s at 1024,
2 x 9 to 11 s at 2048), which these strips-job rows do not include.

Test window: 16.8 Mpx of output. Strip pair projection: 2,129 Mpx (2.13 Gpx), tile stage only. Price $0.0000133334/GB-s (arm64), free tier 400,000 GB-s/month.

| strategy | tile px | memory MB | vCPU | tiles | wall/tile mean (max) s | cores busy | peak RSS MB | window GB-s | window $ | window wall | GB-s per Mpx | strip pair $ | strip pairs free / month | strip pair tiles | strip pair wall |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| strips | 1024 | 3538 | 2.0 | 16 | 146 (187) | 1.50 | 1318 | 8,069* | $0.108 | 187 s | 481 | $13.65 | 0.39 | 2,031 (3 waves) | 11.8 min |
| strips | 1024 | 5307 | 3.0 | 16 | 114 (158) | 1.77 | 1312 | 9,456* | $0.126 | 158 s | 564 | $16.00 | 0.33 | 2,031 (3 waves) | 10.3 min |
| strips | 1024 | 7076 | 4.0 | 16 | 102 (131) | 2.15 | 1316 | 11,291* | $0.151 | 131 s | 673 | $19.11 | 0.28 | 2,031 (3 waves) | 9.0 min |
| strips | 1024 | 10240 | 5.8 | 16 | 92 (110) | 2.23 | 1318 | 14,759* | $0.197 | 110 s | 880 | $24.98 | 0.21 | 2,031 (3 waves) | 7.9 min |
| strips | 2048 | 3538 | 2.0 | 4 | 368 (396) | 1.58 | 2579 | 5,088* | $0.068 | 396 s | 303 | $8.61 | 0.62 | 508 (1 wave) | 9.1 min |
| strips | 2048 | 4096 | 2.3 | 4 | 333 (395) | 1.60 | 2588 | 5,328* | $0.071 | 395 s | 318 | $9.02 | 0.59 | 508 (1 wave) | 9.0 min |
| strips | 2048 | 5307 | 3.0 | 4 | 279 (320) | 1.88 | 2598 | 5,783* | $0.077 | 320 s | 345 | $9.79 | 0.55 | 508 (1 wave) | 7.8 min |
| strips | 2048 | 7076 | 4.0 | 4 | 226 (262) | 2.31 | 2601 | 6,251* | $0.083 | 262 s | 373 | $10.58 | 0.50 | 508 (1 wave) | 6.8 min |
| strips | 2048 | 10240 | 5.8 | 4 | 218 (259) | 2.46 | 2597 | 8,707* | $0.116 | 259 s | 519 | $14.73 | 0.36 | 508 (1 wave) | 6.8 min |

* GB-s from handler wall x memory (CloudWatch billing incomplete for that level); billed and wall agree to about 0.5%.

Strip pair wall = 27 s dem+plan (per-tile strategy, measured) + waves x slowest tile (concurrency 1000) + 120 s mosaic (ASSUMED, not measured at strip scale). Per-tile strategy tiles also mapproject their own windows: measured 2 x 4.4 s at 1024, 2 x 9 to 11 s at 2048, not included in rows taken from strips-job sweeps.

Fixed steps for this window (billed GB-s, client wall s):

Reading it:

- 2048 px tiles beat 1024 px by 30 to 40% per output pixel at every memory
  size (padding overhead 1.56 vs 2.25).
- Cores busy stays between 1.5 and 2.5 whatever the size: MGM runs one
  correlation block per tile on about two threads, so vCPUs beyond 2 to 3
  mostly idle. Wall time per 2048 tile: 368 s at 2 vCPU, 279 s at 3, 226 s
  at 4, 218 s at 5.8.
- Cheapest: 2048 px at 3538 MB (2 vCPU), 303 GB-s per Mpx, $8.61 per strip
  pair, 0.62 strip pairs per month inside the free tier, 9.1 min end to end.
  5307 MB (3 vCPU) costs 14% more ($9.79) and is 1.3 min faster (7.8 min).
  Above that, time barely improves and cost climbs.
- Peak RSS of a 2048 tile is 2.6 GB, so 3538 MB leaves about 900 MB of
  headroom; tiles with a wide disparity search range need more (the
  mis-registered run reached 5.3 GB at 1024 px), which argues for 4096 or
  5307 MB in production, or for the handler to retry a killed tile at a
  larger size.
- Strip-pair wall is one wave of 508 tiles at 2048 px (concurrency 1000),
  so it is set by the slowest tile plus plan and mosaic; the full-strip
  mosaic time is assumed (120 s), not measured.

## Per-tile and strips agree (2026-12-16)

The earlier runs put the per-tile strategy further from the master build than
strips (12.6 vs 5.8 cm at 1024 px, 24 vs 19 cm at 2048 px). Neither cause is
the strategy itself.

1. **Statistics bug, fixed in `mode_tile`.** The handler fetched the shared
   statistics before it mapprojected the tile's window. `stereo_pprc` ignores a
   statistics file older than its image, so each per-tile run normalized by its
   own statistics: medians from 256 to 338 over the four 2048 px tiles, where
   strips used 271 and 303 for all of them. They are now fetched after
   the mapprojection, and the tile result reports `shared_stats`. Only our
   handler had this: `stereo_dist` computes them after mapprojecting.
2. **The test window's edge.** The strips stop at the window, so a strips tile
   there has no image under its outer padding, and a per-tile one does. In the
   16-tile runs above (with the bug) the two strategies differ by 2.1 cm mean
   over the 4 interior tiles and 13 cm over the 12 edge tiles. All four 2048 px
   tiles touch the edge. Compare strategies on interior tiles only.

The mapprojected pixels are identical in both. Interior 1024 px tiles, x86_64
daily build of 2026-12-16, mean absolute difference from the strips DEM:

| per-tile run | tile 5 | tile 10 |
|---|---|---|
| with the bug | 0.8 cm | 5.1 cm |
| fixed | 0.3 cm | 0.1 cm |
| fixed, given the strips statistics | byte-identical | byte-identical |

What remains is the plan's statistics coming from an 8 m mapprojection. Two
tiles of one scene, run locally; not repeated on Lambda yet.

## Storage type of the mapprojected images (2026-12-16)

One 768 m window, 1 m DEM, mean absolute difference from the Float32 result:

| | search range chosen by ASP | range fixed at 14 x 32 px |
|---|---|---|
| Int16 | 2.8 cm | 8.6 cm |
| Int16, DN x 10 | 1.9 cm | 7.1 cm |
| UInt16 | 12.5 cm | 12.8 cm |

For scale, Float32 moves by 7.1 cm when only the search range changes, from 13 x
31 to 14 x 32 px. Float32 stays the default: per-tile windows never leave `/tmp`.
A 4096 px strip as a COG with overviews (Deflate, predictor) is 66.7 MB as
Float32, 34.9 as Int16 x 10, 25.9 as Int16.

## Mosaic inputs over /vsis3/ (2026-12-16)

`dem_mosaic` reads tile DEMs by `/vsis3/` path unchanged: the four 2048 px
tiles give the same pixels as local copies, and the same mosaic made as four
pieces (`--tile-size 1024 --tile-index N`) has no differing pixel. Run from a
laptop, not on Lambda. The handler still downloads the tiles.

## Full strips do not fit the strips strategy

Extrapolated, not measured: mapprojecting 16.8 Mpx took 23 s, so a 2.13 Gpx
strip needs about 49 minutes against the 15 minute limit, and its two Float32
copies about 18 GB against 10 GB of `/tmp`. Per-tile is the production
strategy; strips is for testing.

## Tile DEMs are clipped to the tile plus 16 m (2026-12-16)

Height difference between neighbouring tiles on their shared pixels, all 738
seams of P001 (1536 px tiles, 256 px padding, 1 m DEM), by distance from the
cut between the two tiles:

| distance from the cut | median | mean | over 1 m |
|---|---|---|---|
| within 2 m | 0.10 m | 0.34 m | 8.1% |
| 2 to 32 m | 0.10 m | 0.35 m | 8.2% |
| 32 to 64 m | 0.11 m | 0.37 to 0.39 m | 9.3% |
| 64 to 96 m | 0.13 to 0.15 m | 0.47 to 0.48 m | 13% |
| 96 to 112 m | 0.20 to 0.24 m | 0.66 m | 19 to 20% |
| last 4 m of the padding | 0.38 to 0.71 m | 0.92 to 1.18 m | 26 to 39% |

The difference is flat to about 32 m and grows towards the edge of the padding,
so point2dem now writes the tile plus 16 DEM pixels per side (`--t_projwin`).
The kept pixels are identical to those of the unclipped DEM, and the tile's
area is 61% of what it was. Clipping does not lower peak memory, which is set by
`stereo_corr` on the padded images. It does not hide every seam either: over a
hard cut 8.5% of pixels step by more than 1 m, against 0.7% between neighbouring
pixels inside a tile.
