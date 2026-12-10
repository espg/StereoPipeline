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
