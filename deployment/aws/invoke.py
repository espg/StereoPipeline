#!/usr/bin/env python3
"""Drive the ASP stereo Lambda function through a whole job and report timings.

Steps (each one invocation of the function, see lambda_handler.py):
  dem -> sample, once per part (mapproject left and right with the strips strategy)
      -> plan -> tiles -> coarse (or mosaic)

Tiles run concurrently (synchronous invocations in a thread pool, so errors come
straight back). Every step's handler result is kept, and with --billing the
CloudWatch REPORT lines (billed duration, max memory used) are fetched so the
cost of the two strategies and of different memory sizes can be compared.

Examples
  # SpaceNet Atlanta test window, per-tile strategy, all 16 tiles
  python3 invoke.py --job s3://my-asp-results/jobs/atl-pertile --strategy pertile --billing
  (the defaults are the SpaceNet Atlanta P003 strips under $ASP_INPUTS and the 4096 px test window)

  # same inputs, strips strategy, only tile 10, at three memory sizes
  python3 invoke.py ... --strategy strips --tiles 10 --memory 4096 6144 10240

Only boto3 is needed. Credentials and region come from the environment / AWS_PROFILE.
"""
import argparse
import concurrent.futures as cf
import json
import os
import re
import sys
import threading
import time

import boto3
from botocore.config import Config

# The SpaceNet Atlanta WorldView-2 pair used throughout slim/NOTES.md: one
# DigitalGlobe product part (P003) of each strip, with the XML that describes
# exactly those pixels, copied into the job bucket. Do not point ASP at the
# bucket's "assembly_PAN" files: they are mosaics of several parts
# (36745 x 57947 px) distributed with the same per-part XML, so a camera model
# built from that XML is several parts off for them.
INPUTS = os.environ.get("ASP_INPUTS", "s3://asp-lambda-espg/inputs")
DEFAULT_LEFT = f"{INPUTS}/left_P003.TIF"
DEFAULT_LEFT_CAM = f"{INPUTS}/left_P003.XML"
DEFAULT_RIGHT = f"{INPUTS}/right_P003.TIF"
DEFAULT_RIGHT_CAM = f"{INPUTS}/right_P003.XML"


def parse_args():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--function", default=os.environ.get("ASP_FUNCTION", "asp-stereo"))
    p.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    p.add_argument("--job", required=True, help="job prefix, s3://bucket/jobs/<name>")
    p.add_argument("--strategy", choices=["pertile", "strips"], default="pertile")
    p.add_argument("--left", nargs="+", default=[DEFAULT_LEFT], help="left image; several for a scene in parts, in the same order as the others")
    p.add_argument("--left-cam", nargs="+", default=[DEFAULT_LEFT_CAM])
    p.add_argument("--right", nargs="+", default=[DEFAULT_RIGHT], help="right image; several for a scene in parts, in the same order as the others")
    p.add_argument("--right-cam", nargs="+", default=[DEFAULT_RIGHT_CAM])
    p.add_argument("--dem", help="existing ellipsoid-height DEM (s3://...); default: run the dem step")
    p.add_argument("--t-srs", default="EPSG:32616")
    p.add_argument("--tr", type=float, default=0.5)
    p.add_argument("--projwin", type=float, nargs=4, metavar=("XMIN", "YMIN", "XMAX", "YMAX"),
                   default=[740250, 3719252, 742298, 3721300], help="output window in t_srs; the default is the 4096 px test window")
    p.add_argument("--tile-size", type=int, default=2048, help="stereo_dist's default; 1024 was used for the 16-tile comparisons")
    p.add_argument("--padding", type=int, default=256)
    p.add_argument("--point2dem-options", default="--tr 1.0")
    p.add_argument("--dem-clip", type=int, default=16,
                   help="DEM pixels each tile DEM keeps past its own edge, for blending; -1 keeps the whole padding")
    p.add_argument("--stereo-options", nargs="*", help="override the default asp_mgm options")
    p.add_argument("--corr-memory-limit", type=int, metavar="MB",
                   help="cap on the correlator's buffers; default 1500 for tiles up to 1536 px, which keeps high-rise "
                        "tiles inside a 3008 MB function, and ASP's own default for larger tiles; 0 for ASP's default")
    p.add_argument("--map-ot", default="Float32", choices=["Float32", "Int16"],
                   help="type of the mapprojected images; Int16 rounds to whole DNs, for about a third of the size")
    p.add_argument("--ortho", nargs="+", default=[], choices=["left", "right"],
                   help="also upload each tile's mapprojected image(s), without padding (per-tile strategy)")
    p.add_argument("--keep", nargs="+", default=[], metavar="FILE",
                   help="tile products to upload besides the DEM, such as run-PC.tif run-F.tif")
    p.add_argument("--tiles", type=int, nargs="*", help="tile indices to run (default: all)")
    p.add_argument("--concurrency", type=int, default=16)
    p.add_argument("--threads", type=int, help="threads for the C++ tools (default: from memory)")
    p.add_argument("--memory", type=int, nargs="*", help="memory sizes (MB) to set on the function for the tile step; repeats the tiles at each")
    p.add_argument("--skip", nargs="*", default=[], choices=["dem", "mapproject", "sample", "plan", "tiles", "coarse"],
                   help="steps to skip (their outputs must already exist under --job)")
    p.add_argument("--mosaic", action="store_true",
                   help="merge the tile DEMs at full resolution too, in one invocation that needs a lot of memory")
    p.add_argument("--billing", action="store_true", help="fetch billed duration / max memory from CloudWatch Logs")
    p.add_argument("--sync", action="store_true", help="synchronous tile invocations (responses can be lost past ~5 min)")
    p.add_argument("--report", help="write all results as JSON here")
    return p.parse_args()


class LogWatch:
    """Follow the function's START and REPORT lines, in one thread for all tiles:
    CloudWatch allows only a few log queries per second, so hundreds of tiles
    cannot each ask about their own run."""
    LINE = re.compile(r"(START|REPORT) RequestId: ([0-9a-f-]{36})|([0-9a-f-]{36})")

    def __init__(self, logs, group, every_s=15):
        self.logs, self.group, self.every_s = logs, group, every_s
        self.runs, self.lock, self.since = {}, threading.Lock(), None
        self.read_to = 0  # the log is known up to this time

    def begin(self, since):
        with self.lock:
            if self.since is None:
                self.since = since - 60
                threading.Thread(target=self._follow, daemon=True).start()

    def get(self, request_id):
        with self.lock:
            return dict(self.runs.get(request_id, {}))

    def _follow(self):
        while True:
            t = time.time()
            try:
                self._read()
                self.read_to = t
                self.since = t - 120  # lines can arrive late; reading one twice is harmless
            except Exception as e:
                print(f"    log query failed, will retry: {str(e)[:200]}", flush=True)
            time.sleep(self.every_s)

    def _read(self):
        pages = self.logs.get_paginator("filter_log_events").paginate(
            logGroupName=self.group, startTime=int(self.since * 1000),
            filterPattern='?"START RequestId" ?"REPORT RequestId" ?"Runtime exited" ?"Task timed out" ?OutOfMemory')
        for page in pages:
            for e in page["events"]:
                msg = e["message"].strip()
                m = self.LINE.search(msg)
                if not m:
                    continue
                with self.lock:
                    run = self.runs.setdefault(m[2] or m[3], {})
                    if m[1] == "START":
                        run["start"] = e["timestamp"] / 1000
                    elif m[1] == "REPORT":
                        run["report"] = msg.replace("\t", " ")
                        run.setdefault("report_seen", time.time())
                    elif msg[:300] not in run.setdefault("errors", []):
                        run["errors"].append(msg[:300])


class Fn:
    def __init__(self, name, region):
        self.name = name
        cfg = Config(read_timeout=920, connect_timeout=30, retries={"max_attempts": 0})
        self.lam = boto3.client("lambda", region_name=region, config=cfg)
        self.logs = boto3.client("logs", region_name=region)
        self.watch = LogWatch(self.logs, f"/aws/lambda/{name}")
        try:
            self.event_age = self.lam.get_function_event_invoke_config(FunctionName=name).get("MaximumEventAgeInSeconds", 21600)
        except self.lam.exceptions.ResourceNotFoundException:
            self.event_age = 21600  # Lambda's default

    def invoke(self, event):
        t0 = time.time()
        r = self.lam.invoke(FunctionName=self.name, Payload=json.dumps(event).encode())
        wall = time.time() - t0
        body = json.loads(r["Payload"].read() or b"null")
        if r.get("FunctionError"):
            raise RuntimeError(f"{event.get('mode')} failed: {json.dumps(body)[:2000]}")
        body["client_wall_s"] = round(wall, 2)
        return body

    def invoke_async(self, event, result_url, timeout_s=950, poll_s=10, attempts=2):
        """Fire-and-forget invocation, then poll S3 for the result JSON the
        handler writes. Synchronous invocations that run longer than about
        five minutes have their idle HTTPS connection dropped by NATs on the
        way, so the response never arrives even though the function finished.

        Lambda queues an asynchronous call until a worker is free and drops it
        without a word after MaximumEventAgeInSeconds (template.yaml), so the
        timeout counts from the start of the run, and a call that never
        started is sent again."""
        s3 = boto3.client("s3", region_name=self.lam.meta.region_name)
        b, k = result_url[5:].split("/", 1)
        name = f"{event.get('mode')} {event.get('index', '')}".strip()
        try:
            s3.delete_object(Bucket=b, Key=k)  # stale result from a previous run
        except Exception:
            pass
        t0 = time.time()
        for attempt in range(1, attempts + 1):
            sent = time.time()
            r = self.lam.invoke(FunctionName=self.name, InvocationType="Event", Payload=json.dumps(event).encode())
            if r["StatusCode"] != 202:
                raise RuntimeError(f"async invoke of {name} returned {r['StatusCode']}")
            rid = r["ResponseMetadata"]["RequestId"]  # same id the function logs
            self.watch.begin(sent)
            while True:
                time.sleep(poll_s)
                try:
                    body = json.loads(s3.get_object(Bucket=b, Key=k)["Body"].read())
                except s3.exceptions.NoSuchKey:
                    run = self.watch.get(rid)
                    # A function killed by Lambda (out of memory, timeout)
                    # writes no result, so its REPORT line is the only sign.
                    # The grace period covers a result written just before it.
                    if run.get("report") and time.time() - run["report_seen"] > 2 * poll_s:
                        raise RuntimeError(f"{name} ended without a result: " +
                                           " | ".join(run.get("errors", [])[:1] + [run["report"][:300]]))
                    if run.get("start"):
                        if time.time() - run["start"] > timeout_s:
                            raise RuntimeError(f"{name}: no result at {result_url} {timeout_s} s after it started")
                    elif self.watch.read_to - sent > self.event_age + 60:
                        break  # dropped from the queue
                    elif time.time() - sent > self.event_age + timeout_s:
                        raise RuntimeError(f"{name}: no result at {result_url}, and the log cannot be read")
                    continue
                if body.get("error"):
                    raise RuntimeError(f"{event.get('mode')} failed: {body['error'][:2000]}")
                body["client_wall_s"] = round(time.time() - t0, 2)
                body["queue_s"] = round(max(0.0, self.watch.get(rid).get("start", sent) - sent), 2)
                body["attempts"] = attempt
                return body
            print(f"    {name}: never started (attempt {attempt} of {attempts})", flush=True)
        raise RuntimeError(f"{name}: Lambda never started it in {attempts} attempts")

    def memory(self):
        return self.lam.get_function_configuration(FunctionName=self.name)["MemorySize"]

    def set_memory(self, mb):
        self.lam.update_function_configuration(FunctionName=self.name, MemorySize=mb)
        self.lam.get_waiter("function_updated_v2").wait(FunctionName=self.name)

    def report(self, request_id, retries=12):
        """Lambda's REPORT line for a request: billed ms, max memory MB."""
        group = f"/aws/lambda/{self.name}"
        for _ in range(retries):
            ev = self.logs.filter_log_events(logGroupName=group, filterPattern=f'"REPORT RequestId: {request_id}"',
                                             startTime=int((time.time() - 3600) * 1000))
            for e in ev.get("events", []):
                fields = dict(kv.strip().split(": ", 1) for kv in e["message"].replace("\n", "\t").split("\t") if ": " in kv)
                return {"billed_ms": float(fields.get("Billed Duration", "0 ms").split()[0]),
                        "duration_ms": float(fields.get("Duration", "0 ms").split()[0]),
                        "max_memory_mb": float(fields.get("Max Memory Used", "0 MB").split()[0]),
                        "init_ms": float(fields.get("Init Duration", "0 ms").split()[0])}
            time.sleep(5)
        return {}


def main():
    a = parse_args()
    fn = Fn(a.function, a.region)
    results = {"job": a.job, "strategy": a.strategy, "function": a.function, "steps": []}
    if len({len(v) for v in (a.left, a.right, a.left_cam, a.right_cam)}) != 1:
        sys.exit("--left, --right, --left-cam and --right-cam need the same number of files")
    if len(a.left) == 1:
        images = {"left_image": a.left[0], "right_image": a.right[0], "left_camera": a.left_cam[0], "right_camera": a.right_cam[0]}
    else:
        images = {"left_images": a.left, "right_images": a.right, "left_cameras": a.left_cam, "right_cameras": a.right_cam}
    common = {"job": a.job, **images, "t_srs": a.t_srs, "tr": a.tr, "projwin": a.projwin,
              "tile_size": a.tile_size, "tile_padding": a.padding, "point2dem_options": a.point2dem_options,
              "map_ot": a.map_ot, "dem_clip": None if a.dem_clip < 0 else a.dem_clip}
    if a.stereo_options:
        common["stereo_options"] = a.stereo_options
    else:
        limit = a.corr_memory_limit
        if limit is None:
            # Ordinary 1536 px tiles need less than this, so it changes only the
            # few with a very wide search range. 2048 px tiles need more.
            limit = 1500 if a.tile_size <= 1536 else 0
        if limit:
            # The handler's default options plus the limit.
            common["stereo_options"] = ["--stereo-algorithm", "asp_mgm", "--corr-tile-size", str(a.tile_size + 2 * a.padding),
                                        "--corr-memory-limit-mb", str(limit)]
    if a.threads:
        common["threads"] = a.threads

    def step(name, event, result_url=None):
        print(f"--> {name}", flush=True)
        r = fn.invoke_async(event, result_url) if (result_url and not a.sync) else fn.invoke(event)
        if a.billing and r.get("request_id"):
            r["billing"] = fn.report(r["request_id"])
        r["step"] = name
        results["steps"].append(r)
        b = r.get("billing", {})
        extra = f", billed {b['billed_ms']/1000:.1f} s, max mem {b['max_memory_mb']:.0f} MB" if b else ""
        cores = f", {r['cores_busy']} cores busy" if r.get("cores_busy") is not None else ""
        print(f"    {name}: handler {r.get('wall_s')} s, client {r['client_wall_s']} s, "
              f"tools peak RSS {r.get('max_rss_mb')} MB{cores}{extra}", flush=True)
        return r

    if a.dem:
        common["dem"] = a.dem
    elif "dem" not in a.skip:
        r = step("dem", {"mode": "dem", **common})
        common["dem"] = r["dem"]
    else:
        common["dem"] = f"{a.job.rstrip('/')}/dem.tif"

    if a.strategy == "strips" and "mapproject" not in a.skip:
        with cf.ThreadPoolExecutor(2) as ex:
            list(ex.map(lambda w: step(f"mapproject_{w}", {"mode": "mapproject", "which": w, **common}), ["left", "right"]))

    if a.strategy == "pertile" and "sample" not in a.skip:
        with cf.ThreadPoolExecutor(len(a.left)) as ex:
            list(ex.map(lambda k: step(f"sample_{k}", {"mode": "sample", "part": k, **common},
                                       f"{a.job.rstrip('/')}/results/sample-{k}.json"), range(len(a.left))))

    if "plan" not in a.skip:
        plan = step("plan", {"mode": "plan", "strategy": a.strategy, **common})
        n_tiles = plan["n_tiles"]
    else:
        s3 = boto3.client("s3", region_name=a.region)
        b, k = a.job[5:].split("/", 1)
        n_tiles = json.loads(s3.get_object(Bucket=b, Key=k.rstrip("/") + "/plan.json")["Body"].read())["n_tiles"]
    tiles = a.tiles if a.tiles else list(range(n_tiles))

    if "tiles" not in a.skip:
        memories = a.memory or [None]
        original = fn.memory() if a.memory else None
        try:
            for mem in memories:
                if mem:
                    print(f"--> setting memory to {mem} MB", flush=True)
                    fn.set_memory(mem)
                label = f"tiles@{mem or fn.memory()}MB"
                t0 = time.time()
                with cf.ThreadPoolExecutor(a.concurrency) as ex:
                    futs = {ex.submit(step, f"tile_{i:04d}@{mem or 'cfg'}", {"mode": "tile", "job": a.job, "index": i,
                                                                            "ortho": a.ortho, "keep": a.keep,
                                                                            **({"threads": a.threads} if a.threads else {})},
                                      f"{a.job.rstrip('/')}/results/tile-{i:04d}.json"): i for i in tiles}
                    # One bad tile must not lose the rest of the run: note it,
                    # let the others finish, and mosaic what there is.
                    done, failed = [], {}
                    for f in cf.as_completed(futs):
                        try:
                            done.append(f.result())
                        except Exception as e:
                            failed[futs[f]] = str(e)
                            print(f"    tile_{futs[f]:04d} FAILED: {str(e)[:500]}", flush=True)
                if failed:
                    results.setdefault("failed_tiles", []).append({"memory_mb": mem or fn.memory(), "errors": failed})
                    print(f"    {label}: {len(failed)} of {len(tiles)} tiles failed: {sorted(failed)}", flush=True)
                if not done:
                    raise RuntimeError("every tile failed")
                walls = [d["wall_s"] for d in done]
                queued = [d["queue_s"] for d in done if "queue_s" in d]
                if queued:
                    print(f"    {label}: waited for a worker: mean {sum(queued)/len(queued):.1f} s, max {max(queued):.1f} s; "
                          f"{sum(d.get('attempts', 1) > 1 for d in done)} tiles sent again", flush=True)
                bill = [d["billing"]["billed_ms"] / 1000 for d in done if d.get("billing")]
                gbs = sum(bill) * (mem or fn.memory()) / 1024 if bill else None
                print(f"    {label}: {len(done)} tiles in {time.time()-t0:.0f} s wall; per tile mean {sum(walls)/len(walls):.1f} s, "
                      f"max {max(walls):.1f} s" + (f"; billed {sum(bill):.0f} s = {gbs:.0f} GB-s" if gbs else ""), flush=True)
                results.setdefault("sweeps", []).append({"memory_mb": mem or fn.memory(), "n": len(done), "wall_mean_s": sum(walls) / len(walls),
                                                         "wall_max_s": max(walls), "billed_s": sum(bill) if bill else None, "gb_s": gbs})
        finally:
            if original and fn.memory() != original:
                print(f"--> restoring memory to {original} MB", flush=True)
                fn.set_memory(original)

    if "coarse" not in a.skip:
        # The strips strategy lays its tiles from the images' corner, not on the
        # lattice the coarse file needs.
        mode = "coarse" if a.strategy == "pertile" else "catalog"
        step(mode, {"mode": mode, "job": a.job})
    if a.mosaic:
        step("mosaic", {"mode": "mosaic", "job": a.job})

    if a.report:
        with open(a.report, "w") as f:
            json.dump(results, f, indent=1, sort_keys=True)
        print(f"report written to {a.report}")
    return 1 if results.get("failed_tiles") else 0


if __name__ == "__main__":
    sys.exit(main())
