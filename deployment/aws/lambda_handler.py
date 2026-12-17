"""ASP stereo tiles on AWS Lambda.

One function, dispatched on event["mode"]:

  dem         select the Copernicus GLO-30 tiles covering the strips' footprint,
              mosaic and clip them, convert EGM2008 heights to WGS84 ellipsoid
              heights (PROJ, network grid), write <job>/dem.tif
  mapproject  mapproject one full strip onto the DEM, write <job>/<which>_map.tif
              as a cloud-optimized GeoTIFF ("strips" strategy)
  plan        write the tile list and the per-image statistics that every tile
              shares, plus <job>/plan.json
  tile        run stereo_tile for one tile (pprc through point2dem), upload the
              tile DEM to <job>/tiles/<index>/ (more with "keep" and "ortho")
  mosaic      dem_mosaic over the tile DEMs, write <job>/mosaic/run-DEM.tif,
              then the catalog
  catalog     list the job's rasters in <job>/catalog.json for gridlook

Two strategies for how a tile gets its mapprojected pixels, chosen in the plan.
pertile is the one for production; strips waits for two whole-strip
mapprojections before the fan-out and is kept for testing and comparison:

  strips      the whole strips are mapprojected once (mapproject mode) and every
              tile reads its window plus padding straight from S3 through GDAL's
              /vsis3/ (about 27 MB per 1024 px tile with 256 px padding); the
              statistics come from stereo_pprc --stop-after-stats on the full
              mapprojected images, exactly as stereo_dist does
  pertile     each tile mapprojects only its own padded window, on a grid the
              plan fixed from mapproject_single --query-projection; the
              statistics come from a coarse mapprojection of the overlap

A job is a prefix, s3://bucket/jobs/<name>/ or a local directory (for tests
in the Lambda base image without AWS). All inputs may be s3:// URLs, http(s)
URLs or local paths; GDAL reads the remote ones through /vsis3/ and /vsicurl/.
Everything the C++ tools write lands in /tmp.

Only the standard library and boto3 (provided by the Lambda runtime) are
used; the ASP tools come from the two layers under /opt.
"""
import glob
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
import re
import resource
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

TMP = os.environ.get("ASP_LAMBDA_TMP", "/tmp")
VCPU_MB = 1769  # Lambda allocates one vCPU per 1769 MB of memory

# The conda-built GDAL/PROJ/curl stack has a CA bundle path baked in that
# does not exist outside the build machine; point it at the one we have.
for _ca in ("/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/certs/ca-certificates.crt"):
    if os.path.exists(_ca):
        os.environ.setdefault("CURL_CA_BUNDLE", _ca)
        os.environ.setdefault("SSL_CERT_FILE", _ca)
        break
os.environ.setdefault("HOME", TMP)
# libomp aborts probing the CPU topology in Lambda's microVM without this.
os.environ.setdefault("KMP_AFFINITY", "disabled")
os.environ.setdefault("PROJ_USER_WRITABLE_DIRECTORY", os.path.join(TMP, "proj"))
os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
os.environ.setdefault("CPL_VSIL_CURL_CHUNK_SIZE", "1048576")


def log(msg):
    print(msg, flush=True)


# --------------------------------------------------------------------------
# storage: s3://, http(s):// and local paths behind one small interface
# --------------------------------------------------------------------------
_s3 = None


def s3():
    global _s3
    if _s3 is None:
        import boto3
        _s3 = boto3.client("s3")
    return _s3


def is_s3(url):
    return url.startswith("s3://")


def is_http(url):
    return url.startswith(("http://", "https://"))


def split_s3(url):
    p = urllib.parse.urlparse(url)
    return p.netloc, p.path.lstrip("/")


def join(url, *parts):
    return url.rstrip("/") + "/" + "/".join(str(p).strip("/") for p in parts)


def gdal_path(url):
    """The path GDAL opens: /vsis3/ or /vsicurl/ for remote inputs."""
    if is_s3(url):
        b, k = split_s3(url)
        return f"/vsis3/{b}/{k}"
    if is_http(url):
        return "/vsicurl/" + url
    return url


def fetch(url, dst):
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    if is_s3(url):
        b, k = split_s3(url)
        s3().download_file(b, k, dst)
    elif is_http(url):
        urllib.request.urlretrieve(url, dst)
    else:
        shutil.copyfile(url, dst)
    return dst


def s3_size(url):
    b, k = split_s3(url)
    return s3().head_object(Bucket=b, Key=k)["ContentLength"]


def timed_fetch(url, dst):
    t0 = time.time()
    fetch(url, dst)
    return round(time.time() - t0, 2)


def put(src, url):
    if is_s3(url):
        b, k = split_s3(url)
        s3().upload_file(src, b, k)
    else:
        os.makedirs(os.path.dirname(url) or ".", exist_ok=True)
        shutil.copyfile(src, url)
    return url


def exists(url):
    if is_s3(url):
        b, k = split_s3(url)
        try:
            s3().head_object(Bucket=b, Key=k)
            return True
        except Exception as e:
            if "404" in str(e) or "Not Found" in str(e):
                return False
            # No credentials or no permission: public buckets answer an
            # unsigned HEAD on their website endpoint (S3 redirects to the
            # bucket's region; urllib follows).
            return exists(f"https://{b}.s3.amazonaws.com/{k}")
    if is_http(url):
        try:
            req = urllib.request.Request(url, method="HEAD")
            return urllib.request.urlopen(req, timeout=20).status == 200
        except Exception:
            return False
    return os.path.exists(url)


def list_files(url_prefix):
    """All objects under a prefix (recursive), as URLs."""
    if is_s3(url_prefix):
        b, k = split_s3(url_prefix)
        k = k.rstrip("/") + "/"
        out = []
        for page in s3().get_paginator("list_objects_v2").paginate(Bucket=b, Prefix=k):
            out += [f"s3://{b}/{o['Key']}" for o in page.get("Contents", [])]
        return out
    return [os.path.join(r, f) for r, _, fs in os.walk(url_prefix) for f in fs]


def put_json(obj, url):
    tmp = os.path.join(TMP, "put.json")
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True)
    return put(tmp, url)


def get_json(url):
    tmp = os.path.join(TMP, "get.json")
    fetch(url, tmp)
    with open(tmp) as f:
        return json.load(f)


# --------------------------------------------------------------------------
# running the ASP and GDAL tools
# --------------------------------------------------------------------------
def tool(name):
    for d in os.environ.get("PATH", "").split(os.pathsep) + ["/opt/bin"]:
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    raise RuntimeError(f"tool not found on PATH: {name}")


def run(cmd, cwd=None, logfile=None, check=True, env=None):
    """Run a command, append its output to logfile, return (seconds, output).
    env: extra environment variables for this command only."""
    cmd = [str(c) for c in cmd]
    log("+ " + " ".join(cmd))
    t0 = time.time()
    full_env = {**os.environ, **env} if env else None
    p = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=full_env)
    dt = time.time() - t0
    if logfile:
        with open(logfile, "a") as f:
            f.write("+ " + " ".join(cmd) + "\n" + p.stdout + f"\n[exit {p.returncode}, {dt:.1f} s]\n")
    if check and p.returncode != 0:
        tail = "\n".join(p.stdout.strip().splitlines()[-25:])
        raise RuntimeError(f"{os.path.basename(cmd[0])} failed ({p.returncode}) after {dt:.1f} s:\n{tail}")
    return dt, p.stdout


def parse_kv(output):
    """key,value lines from mapproject_single --query-projection and stereo_parse."""
    kv = {}
    for line in output.splitlines():
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*),(.*)$", line.strip())
        if m:
            kv[m.group(1)] = m.group(2).strip()
    return kv


def n_threads(event, context):
    if event.get("threads"):
        return int(event["threads"])
    if os.environ.get("ASP_LAMBDA_THREADS"):
        return int(os.environ["ASP_LAMBDA_THREADS"])
    mem = int(getattr(context, "memory_limit_in_mb", 0) or 0)
    return max(1, round(mem / VCPU_MB)) if mem else os.cpu_count() or 2


def max_rss_mb():
    """Peak resident size of the tools run so far, in MB (Linux reports KB)."""
    return resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024.0


class CpuClock:
    """CPU seconds consumed by the tools (children) since construction, and
    the mean number of cores they kept busy over the wall time."""

    def __init__(self):
        r = resource.getrusage(resource.RUSAGE_CHILDREN)
        self.cpu0, self.t0 = r.ru_utime + r.ru_stime, time.time()

    def report(self):
        r = resource.getrusage(resource.RUSAGE_CHILDREN)
        cpu, wall = r.ru_utime + r.ru_stime - self.cpu0, time.time() - self.t0
        return {"cpu_s": round(cpu, 1), "cores_busy": round(cpu / wall, 2) if wall else None}


def gdalinfo(path):
    """gdalinfo -json of a local path or URL."""
    p = subprocess.run([tool("gdalinfo"), "-json", gdal_path(path)], capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"gdalinfo failed on {path}:\n{p.stderr.strip()[-2000:]}")
    return json.loads(p.stdout)


def describe(path):
    """Grid, type and EPSG code of a raster. Raises if it carries no EPSG code:
    gridlook refuses a user-defined CRS, so no step may lose the code."""
    info = gdalinfo(path)
    epsg = info.get("stac", {}).get("proj:epsg")
    if not epsg:
        raise RuntimeError(f"{path} has no EPSG code in its georeference; set t_srs to EPSG:<code>")
    band = info["bands"][0]
    return {"size": info["size"], "epsg": int(epsg), "dtype": band["type"],
            "nodata": band.get("noDataValue"), "overviews": [o["size"] for o in band.get("overviews", [])]}


def cog(src, dst, extra=(), logfile=None):
    """Rewrite a raster as a cloud-optimized GeoTIFF with overviews, which
    gridlook uses as zoom levels. Returns the seconds it took."""
    dt, _ = run([tool("gdal_translate"), "-q", "-of", "COG", "-co", "COMPRESS=DEFLATE", "-co", "PREDICTOR=YES",
                 "-co", "BLOCKSIZE=256", "-co", "OVERVIEWS=AUTO", "-co", "BIGTIFF=IF_SAFER"] +
                list(extra) + [src, dst], logfile=logfile)
    return dt


def with_cog(options):
    """An ASP tool's option list with --cog, unless it is already there."""
    return list(options) if "--cog" in options else list(options) + ["--cog"]


def clip_dem(options, plan, t):
    """point2dem options that write only the tile plus plan["dem_clip"] DEM
    pixels per side. The correlator needs the full padding, but heights near
    its outer edge are poor: neighbouring tiles disagree by over 1 m on a
    quarter or more of the pixels there, against 8% at the cut between tiles
    (NOTES.md). What is kept past the cut is for the mosaic to blend."""
    clip, grid = plan.get("dem_clip"), plan.get("grid")
    if clip is None or not grid or "--t_projwin" in options or "--t_srs" in options:
        return options
    if "--tr" not in options:
        log("WARNING: no --tr in the point2dem options, the tile DEM is not clipped")
        return options
    tr = plan["tr"]
    m = min(clip * float(options[options.index("--tr") + 1]), t["padding"] * tr)
    x0, y1 = grid["x0"] + t["x"] * tr, grid["y1"] - t["y"] * tr
    return options + ["--t_projwin"] + [repr(v) for v in (x0 - m, y1 - t["h"] * tr - m, x0 + t["w"] * tr + m, y1 + m)]


def fresh_workdir(name):
    """A clean work directory under /tmp; warm containers keep /tmp between invocations."""
    for d in glob.glob(os.path.join(TMP, "job-*")):
        shutil.rmtree(d, ignore_errors=True)
    d = os.path.join(TMP, "job-" + re.sub(r"[^A-Za-z0-9_.-]", "_", name))
    os.makedirs(os.path.join(d, "dist"), exist_ok=True)
    return d


def disk_free_mb(path):
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize / 2**20


# --------------------------------------------------------------------------
# shared pieces
# --------------------------------------------------------------------------
def dg_footprint(camera_xmls):
    """Lon/lat bounding box of DigitalGlobe strips from the corner tags of their XML."""
    lons, lats = [], []
    for path in camera_xmls:
        root = ET.parse(path).getroot()
        for corner in ("UL", "UR", "LR", "LL"):
            lon = root.find(f".//{corner}LON")
            lat = root.find(f".//{corner}LAT")
            if lon is None or lat is None:
                raise RuntimeError(f"{path}: no {corner}LON/{corner}LAT corner tags")
            lons.append(float(lon.text))
            lats.append(float(lat.text))
    return [min(lons), min(lats), max(lons), max(lats)]


CAMERA_DIR = os.path.join(TMP, "cameras")


def camera_local(url):
    """Fetch a camera file to a path that is the same in every invocation.

    ASP writes the camera path into the mapprojected image's metadata and
    loads the camera from that path again in the stereo steps, so the
    mapproject, plan and tile invocations must all see it at one place."""
    dst = os.path.join(CAMERA_DIR, os.path.basename(url))
    if not os.path.exists(dst):
        fetch(url, dst)
    return dst


def cameras_local(event, work=None):
    return [camera_local(event["left_camera"]), camera_local(event["right_camera"])]


def mapproject_cmd(threads, t_srs, tr, dem, image, camera, out, projwin=None, extra=(), ot="Float32"):
    """ot is the output type. Float32 keeps the interpolated values. Int16 is the
    integer type to use: it holds ASP's -32768 nodata, while the unsigned types
    turn it into 0, which valid pixels can also round to."""
    cmd = [tool("mapproject_single"), "--threads", threads, "--t_srs", t_srs, "--tr", tr, "--ot", ot]
    if projwin:
        cmd += ["--t_projwin"] + [repr(float(v)) for v in projwin]
    cmd += list(extra) + [gdal_path(dem), gdal_path(image), camera, out]
    return cmd


def default_stereo_options(tile_size, padding):
    # MGM needs the correlation tile to hold the whole padded tile (see NOTES).
    return ["--stereo-algorithm", "asp_mgm", "--corr-tile-size", str(tile_size + 2 * padding)]


# --------------------------------------------------------------------------
# mode: dem
# --------------------------------------------------------------------------
def cop30_tile_name(lat, lon):
    ns = "N" if lat >= 0 else "S"
    ew = "E" if lon >= 0 else "W"
    return f"Copernicus_DSM_COG_10_{ns}{abs(lat):02d}_00_{ew}{abs(lon):03d}_00_DEM"


def mode_dem(event, context):
    """Ellipsoid-height DEM for the strips' footprint from Copernicus GLO-30 tiles."""
    job = event["job"]
    work = fresh_workdir("dem")
    logfile = os.path.join(work, "dem.log")
    t0 = time.time()
    clock = CpuClock()
    if event.get("footprint"):
        bbox = [float(v) for v in event["footprint"]]
    else:
        bbox = dg_footprint(cameras_local(event, work))
    margin = float(event.get("margin_deg", 0.01))
    bbox = [bbox[0] - margin, bbox[1] - margin, bbox[2] + margin, bbox[3] + margin]
    bucket = event.get("dem_bucket", "copernicus-dem-30m")
    # The Copernicus bucket is public and lives in eu-central-1. Read it
    # unsigned: a signed request carries the function's credentials, and an
    # account restricted to a few regions denies it (403) even though the
    # object is public. dem_signed=true in the event restores signed reads
    # for a private DEM bucket.
    gdal_env = None if event.get("dem_signed") else {"AWS_NO_SIGN_REQUEST": "YES"}
    names = [cop30_tile_name(lat, lon)
             for lat in range(math.floor(bbox[1]), math.floor(bbox[3]) + 1)
             for lon in range(math.floor(bbox[0]), math.floor(bbox[2]) + 1)]
    srcs = []
    for n in names:
        url = f"s3://{bucket}/{n}/{n}.tif"
        if exists(url):
            srcs.append(gdal_path(url))
        else:
            log(f"no DEM tile {n} (ocean or outside coverage)")
    if not srcs:
        raise RuntimeError(f"no Copernicus tiles found for footprint {bbox}")
    vrt = os.path.join(work, "dem.vrt")
    out = os.path.join(work, "dem.tif")
    timings = {}
    timings["buildvrt"], _ = run([tool("gdalbuildvrt"), "-q", vrt] + srcs, logfile=logfile, env=gdal_env)
    # Clip on the source pixel grid, so pixels are copied rather than
    # resampled onto a shifted grid: snap the window to the VRT's origin and
    # resolution (Copernicus tiles sit half a pixel off whole-degree lines,
    # so gdalwarp's -tap would not do). Horizontal CRS unchanged; the vertical
    # part goes from EGM2008 height (EPSG:3855) to WGS84 ellipsoid height
    # (EPSG:4979), with PROJ fetching the EGM2008 grid over its CDN
    # (PROJ_NETWORK=ON).
    _, info = run([tool("gdalinfo"), vrt], logfile=logfile, env=gdal_env)
    m = re.search(r"Origin = \(([-0-9.e]+),([-0-9.e]+)\)", info)
    r = re.search(r"Pixel Size = \(([-0-9.e]+),([-0-9.e]+)\)", info)
    if not m or not r:
        raise RuntimeError("could not read the DEM origin and pixel size from gdalinfo")
    ox, oy = float(m.group(1)), float(m.group(2))
    xres, yres = abs(float(r.group(1))), abs(float(r.group(2)))
    te = [ox + math.floor((bbox[0] - ox) / xres) * xres, oy - math.ceil((oy - bbox[1]) / yres) * yres,
          ox + math.ceil((bbox[2] - ox) / xres) * xres, oy - math.floor((oy - bbox[3]) / yres) * yres]
    warped = os.path.join(work, "dem_warp.tif")
    timings["warp"], _ = run([tool("gdalwarp"), "-q", "-overwrite",
                              "-te", te[0], te[1], te[2], te[3], "-tr", xres, yres,
                              "-s_srs", "EPSG:4326+3855", "-t_srs", "EPSG:4326+4979",
                              "-r", "near", "-of", "GTiff", vrt, warped], logfile=logfile, env=gdal_env)
    # gdalbuildvrt drops AREA_OR_POINT; Copernicus tiles are PixelIsPoint and
    # ASP applies a half-pixel shift to Point rasters, so the flag must follow
    # the source or every DEM sample lands half a pixel off.
    _, info = run([tool("gdalinfo"), srcs[0]], logfile=logfile, env=gdal_env)
    aop = re.search(r"AREA_OR_POINT=(\w+)", info)
    timings["finalize"] = cog(warped, out, ["-mo", f"AREA_OR_POINT={aop.group(1) if aop else 'Area'}"], logfile)
    dem_url = join(job, "dem.tif")
    put(out, dem_url)
    put(logfile, join(job, "logs", "dem.log"))
    return {"mode": "dem", "dem": dem_url, "footprint": bbox, "tiles": names,
            "bytes": os.path.getsize(out), "timings_s": timings,
            "wall_s": round(time.time() - t0, 2), "max_rss_mb": round(max_rss_mb()), **clock.report()}


# --------------------------------------------------------------------------
# mode: mapproject (one full strip, "strips" strategy)
# --------------------------------------------------------------------------
def mode_mapproject(event, context):
    job = event["job"]
    which = event["which"]  # left | right
    work = fresh_workdir("map-" + which)
    logfile = os.path.join(work, f"mapproject_{which}.log")
    threads = n_threads(event, context)
    t0 = time.time()
    clock = CpuClock()
    image = event[f"{which}_image"]
    cam = camera_local(event[f"{which}_camera"])
    dem = event.get("dem") or join(job, "dem.tif")
    raw = os.path.join(work, f"{which}_map_raw.tif")
    out = os.path.join(work, f"{which}_map.tif")
    timings = {}
    timings["mapproject"], _ = run(mapproject_cmd(threads, event.get("t_srs", "EPSG:32616"),
                                                  event.get("tr", 0.5), dem, image, cam,
                                                  raw if event.get("cog", True) else out,
                                                  event.get("projwin"), event.get("mapproject_options", []),
                                                  event.get("map_ot", "Float32")),
                                   cwd=work, logfile=logfile)
    if event.get("cog", True):
        # Stereo reads only the full resolution; the overviews are for viewing.
        timings["cog"] = cog(raw, out, logfile=logfile)
        os.remove(raw)
    url = join(job, f"{which}_map.tif")
    put(out, url)
    put(logfile, join(job, "logs", f"mapproject_{which}.log"))
    return {"mode": "mapproject", "which": which, "output": url, "bytes": os.path.getsize(out),
            "threads": threads, "timings_s": timings, "wall_s": round(time.time() - t0, 2),
            "max_rss_mb": round(max_rss_mb()), **clock.report()}


# --------------------------------------------------------------------------
# mode: plan
# --------------------------------------------------------------------------
def fetch_whole_images(event, images, boxes, height, work):
    """Whether the plan should download the images rather than read them over
    /vsis3: they are on S3, fit in /tmp with room to spare, and the job covers
    at least half of them (a small test window needs only a few of the rows).
    event["fetch_images"] true or false decides it outright."""
    if event.get("fetch_images") is not None:
        return bool(event["fetch_images"])
    if not all(is_s3(u) for u in images) or any(height < 0.5 * (b[3] - b[1]) for b in boxes):
        return False
    need = sum(s3_size(u) for u in images) / 2**20
    if need + 1024 > disk_free_mb(work):
        log(f"images need {need:.0f} MB, too much for /tmp; reading them over /vsis3")
        return False
    return True


def mode_plan(event, context):
    job = event["job"]
    strategy = event.get("strategy", "pertile")
    work = fresh_workdir("plan")
    dist = os.path.join(work, "dist")
    logfile = os.path.join(work, "plan.log")
    threads = n_threads(event, context)
    t0 = time.time()
    clock = CpuClock()
    lcam, rcam = cameras_local(event, work)
    dem = event.get("dem") or join(job, "dem.tif")
    t_srs = event.get("t_srs", "EPSG:32616")
    tr = float(event.get("tr", 0.5))
    T = int(event.get("tile_size", 2048))    # stereo_dist's defaults; padding
    P = int(event.get("tile_padding", 256))  # must cover the residual disparity
    stereo_options = event.get("stereo_options") or default_stereo_options(T, P)
    projwin = event.get("projwin")
    timings = {}
    plan = {"job": job, "strategy": strategy, "dem": dem, "t_srs": t_srs, "tr": tr,
            "tile_size": T, "tile_padding": P, "stereo_options": stereo_options,
            "point2dem_options": event.get("point2dem_options", "--tr 1.0"),
            "left_camera": event["left_camera"], "right_camera": event["right_camera"],
            "left_image": event.get("left_image"), "right_image": event.get("right_image"),
            "mapproject_options": event.get("mapproject_options", []),
            "map_ot": event.get("map_ot", "Float32"),
            "dem_clip": event.get("dem_clip", 16)}  # DEM pixels; None keeps the whole padded tile

    if strategy == "strips":
        # Mapprojected strips written by the mapproject mode.
        lmap, rmap = join(job, "left_map.tif"), join(job, "right_map.tif")
        for u in (lmap, rmap):
            if not exists(u):
                raise RuntimeError(f"strips strategy needs {u}; run mode=mapproject first")
        describe(lmap)  # no EPSG code: stop here, not after the tiles have run
        common = [gdal_path(lmap), gdal_path(rmap), lcam, rcam, "dist/run", "--dem", gdal_path(dem)] + stereo_options
        # stereo_parse writes dist/run-distTileList.txt from the overlap of the two georefs.
        timings["tile_list"], _ = run([tool("stereo_parse")] + common +
                                      ["--stereo-dist-tile-params", T, P], cwd=work, logfile=logfile)
        # Image statistics over the full mapprojected images, as stereo_dist does.
        timings["stats"], _ = run([tool("stereo_pprc"), "--stop-after-stats", "--threads", threads] + common,
                                  cwd=work, logfile=logfile)
        tiles = []
        with open(os.path.join(dist, "run-distTileList.txt")) as f:
            for i, line in enumerate(l for l in f if l.strip()):
                x, y, w, h, p = [int(v) for v in line.split()]
                tiles.append({"index": i, "x": x, "y": y, "w": w, "h": h, "padding": p})
        g = gdalinfo(lmap)["geoTransform"]  # the tile list counts pixels from this corner
        plan.update({"left_map": lmap, "right_map": rmap, "grid": {"x0": g[0], "y1": g[3]}})
    elif strategy == "pertile":
        # Fix one output grid from the two strips' projected boxes, lay the
        # tiles over their overlap, and record each tile's padded window in
        # projected coordinates for its own mapproject_single call.
        boxes = []
        for img, cam in ((event["left_image"], lcam), (event["right_image"], rcam)):
            dt, out = run([tool("mapproject_single"), "--query-projection", "--t_srs", t_srs, "--tr", tr,
                           gdal_path(dem), gdal_path(img), cam, os.path.join(work, "q.tif")],
                          cwd=work, logfile=logfile)
            timings["query_" + os.path.basename(img)] = dt
            kv = parse_kv(out)
            boxes.append([float(kv["proj_box_xmin"]), float(kv["proj_box_ymin"]),
                          float(kv["proj_box_xmax"]), float(kv["proj_box_ymax"])])
        box = [max(boxes[0][0], boxes[1][0]), max(boxes[0][1], boxes[1][1]),
               min(boxes[0][2], boxes[1][2]), min(boxes[0][3], boxes[1][3])]
        if projwin:
            pw = [float(v) for v in projwin]
            box = [max(box[0], pw[0]), max(box[1], pw[1]), min(box[2], pw[2]), min(box[3], pw[3])]
        if box[0] >= box[2] or box[1] >= box[3]:
            raise RuntimeError(f"strips do not overlap (boxes {boxes}, projwin {projwin})")
        x0 = math.floor(box[0] / tr) * tr
        y1 = math.ceil(box[3] / tr) * tr
        W = int(math.ceil((box[2] - x0) / tr))
        H = int(math.ceil((y1 - box[1]) / tr))
        grid = {"x0": x0, "y1": y1, "width": W, "height": H, "projwin": [x0, y1 - H * tr, x0 + W * tr, y1]}
        tiles = []
        for iy in range(math.ceil(H / T)):
            for ix in range(math.ceil(W / T)):
                x, y = ix * T, iy * T
                w, h = min(T, W - x), min(T, H - y)
                tiles.append({"index": len(tiles), "x": x, "y": y, "w": w, "h": h, "padding": P,
                              # xmin ymin xmax ymax of the padded window, on the grid
                              "projwin": [x0 + (x - P) * tr, y1 - (y + h + P) * tr,
                                          x0 + (x + w + P) * tr, y1 - (y - P) * tr]})
        with open(os.path.join(dist, "run-distTileList.txt"), "w") as f:
            for t in tiles:
                f.write(f"{t['x']} {t['y']} {t['w']} {t['h']} {P}\n")
        # Statistics from a coarse mapprojection of the overlap (stereo_dist
        # samples about a million pixels of the full-resolution images; this
        # samples the same scene at stats_tr). Output names must be
        # left_map/right_map: stereo_pprc names the stats after the image.
        stats_tr = float(event.get("stats_tr", tr * 16))
        # The coarse mapprojection reads every row of the images and, over
        # /vsis3, spends most of its time waiting for them. Download them
        # instead, one after the other because they share the function's
        # bandwidth, and mapproject the first while the second arrives.
        images = [event["left_image"], event["right_image"]]
        pool, fetches = ThreadPoolExecutor(max_workers=1), [None, None]
        if fetch_whole_images(event, images, boxes, y1 - box[1], work):
            s3()  # create the shared boto3 client before the thread needs it
            local = [os.path.join(work, f"{which}_image.tif") for which in ("left", "right")]
            fetches = [pool.submit(timed_fetch, u, f) for u, f in zip(images, local)]
            images = local
        # ASP's default 1 GB image cache only adds memory here.
        extra = list(plan["mapproject_options"])
        if "--cache-size-mb" not in extra:
            extra += ["--cache-size-mb", "256"]
        try:
            for which, img, cam, fut in zip(("left", "right"), images, (lcam, rcam), fetches):
                if fut:
                    timings[f"fetch_{which}"] = fut.result()
                timings[f"coarse_map_{which}"], _ = run(
                    mapproject_cmd(threads, t_srs, stats_tr, dem, img, cam, os.path.join(work, f"{which}_map.tif"),
                                   grid["projwin"], extra), cwd=work, logfile=logfile)
        finally:
            pool.shutdown(cancel_futures=True)
        describe(os.path.join(work, "left_map.tif"))  # no EPSG code: stop here, not after the tiles have run
        timings["stats"], _ = run([tool("stereo_pprc"), "--stop-after-stats", "--threads", threads,
                                   "left_map.tif", "right_map.tif", lcam, rcam, "dist/run",
                                   "--dem", gdal_path(dem)] + stereo_options, cwd=work, logfile=logfile)
        for f in glob.glob(os.path.join(work, "*_image.tif")):
            os.remove(f)  # some 4 GB that a reused sandbox would otherwise keep
        plan.update({"grid": grid, "stats_tr": stats_tr, "proj_boxes": boxes})
    else:
        raise RuntimeError(f"unknown strategy {strategy!r} (strips | pertile)")

    shared = {}
    for f in ("run-distTileList.txt", "run-left_map-stats.tif", "run-right_map-stats.tif"):
        p = os.path.join(dist, f)
        if not os.path.exists(p):
            raise RuntimeError(f"plan did not produce {f}")
        shared[f] = put(p, join(job, "shared", f))
    plan.update({"tiles": tiles, "shared": shared, "n_tiles": len(tiles)})
    put_json(plan, join(job, "plan.json"))
    put(logfile, join(job, "logs", "plan.log"))
    return {"mode": "plan", "strategy": strategy, "n_tiles": len(tiles), "plan": join(job, "plan.json"),
            "threads": threads, "timings_s": timings, "wall_s": round(time.time() - t0, 2),
            "max_rss_mb": round(max_rss_mb()), **clock.report()}


# --------------------------------------------------------------------------
# mode: tile
# --------------------------------------------------------------------------
def mode_tile(event, context):
    job = event["job"]
    index = int(event["index"])
    plan = event.get("plan") or get_json(join(job, "plan.json"))
    t = plan["tiles"][index]
    work = fresh_workdir(f"tile-{index:04d}")
    dist = os.path.join(work, "dist")
    logfile = os.path.join(work, "tile.log")
    threads = n_threads(event, context)
    t0 = time.time()
    clock = CpuClock()
    timings = {}
    cams = [camera_local(plan["left_camera"]), camera_local(plan["right_camera"])]
    dem = gdal_path(plan["dem"])
    P = t["padding"]

    if plan["strategy"] == "strips":
        left, right = gdal_path(plan["left_map"]), gdal_path(plan["right_map"])
        fetch(plan["shared"]["run-distTileList.txt"], os.path.join(dist, "run-distTileList.txt"))
        tile_index = index
    else:
        # Mapproject just this tile's padded window; inside that small image
        # the tile sits at (P, P), so stereo_tile gets a one-line tile list.
        for which, img, cam in (("left", plan["left_image"], cams[0]), ("right", plan["right_image"], cams[1])):
            timings[f"mapproject_{which}"], _ = run(
                mapproject_cmd(threads, plan["t_srs"], plan["tr"], plan["dem"], img, cam,
                               os.path.join(work, f"{which}_map.tif"), t["projwin"], plan.get("mapproject_options", []),
                               plan.get("map_ot", "Float32")),
                cwd=work, logfile=logfile)
        with open(os.path.join(dist, "run-distTileList.txt"), "w") as f:
            f.write(f"{P} {P} {t['w']} {t['h']} {P}\n")
        left, right = "left_map.tif", "right_map.tif"
        tile_index = 0

    # The image statistics every tile shares. Fetched after the windows are
    # mapprojected: stereo_pprc ignores a statistics file older than its image
    # and would normalize each tile by the tile's own statistics instead.
    for name, url in plan["shared"].items():
        if name.endswith("-stats.tif"):
            fetch(url, os.path.join(dist, name))

    cmd = [sys.executable, tool("stereo_tile"), "--tile-index", tile_index,
           "--entry-point", int(event.get("entry_point", 0)), "--stop-point", int(event.get("stop_point", 9)),
           "--threads", threads, "--dem", dem,
           "--point2dem-options=" + " ".join(with_cog(clip_dem(plan["point2dem_options"].split(), plan, t)))]
    cmd += plan["stereo_options"] + [left, right, cams[0], cams[1], "dist/run"]
    timings["stereo_tile"], out = run(cmd, cwd=work, logfile=logfile)
    shared_stats = out.count("Reading statistics from file") >= 2
    if not shared_stats:
        log("WARNING: stereo_pprc did not report reading the shared statistics")

    # Upload the DEM and the logs; the point cloud (run-PC.tif) and disparity
    # (run-F.tif) are some 70 MB per 2048 px tile and nothing downstream reads
    # them, so they stay in /tmp unless "keep" asks for them.
    tile_dirs = [d for d in glob.glob(os.path.join(dist, "run-*_*_*_*")) if os.path.isdir(d)]
    if len(tile_dirs) != 1:
        raise RuntimeError(f"expected one tile directory, found {tile_dirs}")
    tdir = tile_dirs[0]
    keep = ["run-DEM.tif"] + list(event.get("keep", []))
    out_prefix = join(job, "tiles", f"{index:04d}")
    uploaded = {}
    for f in sorted(os.listdir(tdir)):
        p = os.path.join(tdir, f)
        if os.path.isfile(p) and not os.path.islink(p) and (f in keep or f.endswith(".txt")):
            uploaded[f] = os.path.getsize(p)
            put(p, join(out_prefix, f))
    # Optional orthoimages of the tile without its padding, so that neighbours
    # meet edge to edge on the plan's grid. The strips strategy has the whole
    # strips in the job already.
    if plan["strategy"] == "pertile":
        for which in event.get("ortho", []):
            name = f"{which}_ortho.tif"
            p = os.path.join(work, name)
            timings[f"ortho_{which}"] = cog(os.path.join(work, f"{which}_map.tif"), p,
                                            ["-srcwin", P, P, t["w"], t["h"]], logfile)
            uploaded[name] = os.path.getsize(p)
            put(p, join(out_prefix, name))
    put(logfile, join(out_prefix, "tile.log"))
    result = {"mode": "tile", "index": index, "strategy": plan["strategy"], "tile": t,
              "tile_dir": os.path.basename(tdir), "output": out_prefix, "uploaded": uploaded,
              "shared_stats": shared_stats,
              "threads": threads, "timings_s": timings, "wall_s": round(time.time() - t0, 2),
              "max_rss_mb": round(max_rss_mb()), "tmp_free_mb": round(disk_free_mb(TMP)), **clock.report()}
    return result


# --------------------------------------------------------------------------
# mode: mosaic
# --------------------------------------------------------------------------
def mode_mosaic(event, context):
    job = event["job"]
    product = event.get("product", "DEM")
    work = fresh_workdir("mosaic")
    logfile = os.path.join(work, "mosaic.log")
    threads = n_threads(event, context)
    t0 = time.time()
    clock = CpuClock()
    urls = sorted(u for u in list_files(join(job, "tiles")) if u.endswith(f"run-{product}.tif"))
    if not urls:
        raise RuntimeError(f"no tile products run-{product}.tif under {join(job, 'tiles')}")
    # Pull the tile products in parallel: a strip pair has about 500 of them
    # and a serial fetch would spend minutes of the 900 s budget on downloads.
    s3()  # create the shared boto3 client before the threads race for it
    def dest(u):
        return os.path.join(work, "in", f"{u.rstrip('/').split('/')[-2]}-{product}.tif")
    with ThreadPoolExecutor(max_workers=int(event.get("fetch_workers", 16))) as pool:
        local = list(pool.map(lambda u: fetch(u, dest(u)), urls))
    timings = {"fetch": round(time.time() - t0, 2)}
    lst = os.path.join(work, "dem_list.txt")
    with open(lst, "w") as f:
        f.write("\n".join(local) + "\n")
    out = os.path.join(work, f"run-{product}.tif")
    timings["dem_mosaic"], _ = run([tool("dem_mosaic"), "--threads", threads, "--dem-list", lst, "-o", out] +
                                   with_cog(event.get("dem_mosaic_options", [])), cwd=work, logfile=logfile)
    url = put(out, join(job, "mosaic", f"run-{product}.tif"))
    put(logfile, join(job, "logs", f"mosaic_{product}.log"))
    t1 = time.time()
    catalog = write_catalog(job)
    timings["catalog"] = round(time.time() - t1, 2)
    return {"mode": "mosaic", "product": product, "n_inputs": len(urls), "output": url, "catalog": catalog["catalog"],
            "bytes": os.path.getsize(out), "threads": threads, "timings_s": timings,
            "wall_s": round(time.time() - t0, 2), "max_rss_mb": round(max_rss_mb()), **clock.report()}


# --------------------------------------------------------------------------
# mode: catalog
# --------------------------------------------------------------------------
# Rasters of a job that the catalog lists, in this order: path under the job
# (regular expression), product tag, title.
CATALOG = [(r"mosaic/run-(\w+)\.tif", "mosaic", "{} mosaic"),
           (r"dem\.tif", "input-dem", "Input DEM"),
           (r"(left|right)_map\.tif", "strip", "Mapprojected {} strip"),
           (r"tiles/(\d+)/run-DEM\.tif", "tile-dem", "Tile {} DEM"),
           (r"tiles/(\d+)/(left|right)_ortho\.tif", "tile-ortho", "Tile {} {} orthoimage")]


def write_catalog(job):
    """Write <job>/catalog.json, a gridlook catalog (docs/catalogs.md in the
    gridlook repository) of the rasters that exist under the job."""
    root = job.rstrip("/") + "/"
    found = []
    for url in sorted(list_files(job)):
        for rank, (pattern, product, title) in enumerate(CATALOG):
            m = re.fullmatch(pattern, url[len(root):])
            if m:
                found.append((rank, url, product, title.format(*m.groups())))
    found.sort()
    with ThreadPoolExecutor(max_workers=16) as pool:
        infos = list(pool.map(lambda f: describe(f[1]), found))
    datasets = []
    for (_, url, product, title), d in zip(found, infos):
        levels = ", ".join(f"{w} x {h}" for w, h in d["overviews"]) or "none"
        # gridlook keeps string tags only, and makes a filter of each one
        datasets.append({"title": title, "url": url,
                         "tags": {"product": product, "epsg": str(d["epsg"]), "dtype": d["dtype"]},
                         "description": f"{d['size'][0]} x {d['size'][1]} px, nodata {d['nodata']}, overviews: {levels}"})
    url = put_json({"type": "gridlook_catalog", "title": root.rstrip("/").split("/")[-1], "datasets": datasets},
                   join(job, "catalog.json"))
    return {"catalog": url, "n_datasets": len(datasets)}


def mode_catalog(event, context):
    t0 = time.time()
    return {"mode": "catalog", **write_catalog(event["job"]), "wall_s": round(time.time() - t0, 2)}


MODES = {"dem": mode_dem, "mapproject": mode_mapproject, "plan": mode_plan,
         "tile": mode_tile, "mosaic": mode_mosaic, "catalog": mode_catalog}


def result_url(event):
    """Where this invocation's result JSON goes: <job>/results/<mode>[-<which|index>].json.
    The driver polls it for asynchronous invocations, so a failure is written
    there too (with an "error" field) rather than only raised."""
    mode = event.get("mode")
    tag = event.get("which") if mode == "mapproject" else event.get("index") if mode == "tile" else None
    name = f"{mode}-{int(tag):04d}" if mode == "tile" else f"{mode}-{tag}" if tag else mode
    return join(event["job"], "results", name + ".json")


def handler(event, context=None):
    mode = event.get("mode")
    if mode not in MODES:
        raise ValueError(f"event.mode must be one of {sorted(MODES)}, got {mode!r}")
    log(f"mode={mode} job={event.get('job')} memory={getattr(context, 'memory_limit_in_mb', '?')} MB "
        f"request={getattr(context, 'aws_request_id', '-')}")
    meta = {"memory_limit_mb": getattr(context, "memory_limit_in_mb", None),
            "request_id": getattr(context, "aws_request_id", None)}
    try:
        result = MODES[mode](event, context)
    except Exception as e:
        err = {"mode": mode, "error": f"{type(e).__name__}: {e}", **meta}
        if event.get("job"):
            try:
                put_json(err, result_url(event))
            except Exception as e2:
                log(f"could not write the error result: {e2}")
        raise
    result.update(meta)
    put_json(result, result_url(event))
    log(json.dumps(result, sort_keys=True))
    return result


if __name__ == "__main__":
    # Local use: python3 lambda_handler.py '<json event>' (or a path to a JSON file).
    arg = sys.argv[1]
    ev = json.load(open(arg)) if os.path.exists(arg) else json.loads(arg)
    print(json.dumps(handler(ev), indent=1, sort_keys=True))
