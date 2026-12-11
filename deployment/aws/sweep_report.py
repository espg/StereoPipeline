#!/usr/bin/env python3
"""Cost table from invoke.py report files: measured cost of the test window per
configuration, and the projected cost of a full strip pair.

usage: sweep_report.py [--output-mpx 16.7] [--strip-gpx 2.13] REPORT.json...

Each report may hold several "sweeps" (one per memory size the tiles ran at).
A row is (tile size, memory): tiles run, mean wall per tile, mean cores busy
(when the handler reported it), billed GB-s and dollars for the window, GB-s
per output megapixel, and the projection to --strip-gpx megapixels of output.

Prices: Lambda arm64 $0.0000133334 per GB-s (x86_64 would be 25% more);
requests and the sub-cent ephemeral-storage charge are ignored. The free tier
is 400,000 GB-s per month.
"""
import argparse
import json
import math

PRICE = 0.0000133334   # USD per GB-s, arm64
FREE = 400_000         # GB-s per month


def rows_from(report, output_mpx):
    strategy, tile = report["strategy"], None
    steps = report["steps"]
    # tile size from the plan step if present, else from a tile's record
    for s in steps:
        if s.get("step") == "plan" and "tile_size" in s.get("plan", {}):
            tile = s["plan"]["tile_size"]
    if tile is None:
        for s in steps:
            if s.get("mode") == "tile":
                tile = s["tile"]["w"]
                break
    out = []
    for sw in report.get("sweeps", []):
        mem = sw["memory_mb"]
        # Tiles of this level: the driver names them tile_NNNN@<memory>; fall
        # back to the memory the handler reported (absent in older result files).
        def level_of(st):
            tag = st.get("step", "").rsplit("@", 1)[-1]
            return int(tag) if tag.isdigit() else st.get("memory_limit_mb")
        tiles = [s for s in steps if s.get("mode") == "tile" and str(level_of(s)) == str(mem)]
        cores = [s["cores_busy"] for s in tiles if s.get("cores_busy") is not None]
        rss = [s["max_rss_mb"] for s in tiles if s.get("max_rss_mb")]
        # CloudWatch REPORT lines lag behind a burst of tiles, so the billed
        # totals the driver collected are often incomplete. The handler's wall
        # time is within a fraction of a second of Lambda's billed duration;
        # use wall x memory unless billing was captured for every tile.
        billed = [s["billing"]["billed_ms"] / 1000 for s in tiles if s.get("billing")]
        if len(billed) == len(tiles) and tiles:
            gbs, src = sum(billed) * mem / 1024, "billed"
        else:
            gbs, src = sum(s["wall_s"] for s in tiles) * mem / 1024, "wall"
        out.append({"strategy": strategy, "tile": tile, "memory_mb": mem, "n": sw["n"],
                    "wall_mean_s": sw["wall_mean_s"], "wall_max_s": sw["wall_max_s"],
                    "cores": sum(cores) / len(cores) if cores else None,
                    "rss_max_mb": max(rss) if rss else None,
                    "gb_s": gbs, "gb_s_src": src, "gb_s_per_mpx": gbs / output_mpx if gbs else None})
    return out


def fixed_steps(report):
    """Billed GB-s and client wall seconds of the non-tile steps."""
    out = {}
    for s in report["steps"]:
        if s.get("mode") != "tile" and s.get("billing"):
            mem = float(s.get("memory_limit_mb") or 10240)
            out[s["step"]] = (s["billing"]["billed_ms"] / 1000 * mem / 1024, s.get("client_wall_s", 0))
    return out


def window_wall(report, tiles_wave_s):
    """End-to-end wall for the window: dem, mapproject (parallel pair), plan,
    the tile wave, mosaic; steps absent from a --skip run count as 0."""
    w = {s["step"]: s.get("client_wall_s", 0) for s in report["steps"] if s.get("mode") != "tile"}
    maps = max([v for k, v in w.items() if k.startswith("mapproject")] or [0])
    return w.get("dem", 0) + maps + w.get("plan", 0) + tiles_wave_s + w.get("mosaic", 0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("reports", nargs="+")
    ap.add_argument("--output-mpx", type=float, default=4096 * 4096 / 1e6, help="output megapixels of the test window")
    ap.add_argument("--strip-gpx", type=float, default=36745 * 57947 / 1e9, help="output gigapixels of a full strip pair")
    ap.add_argument("--concurrency", type=int, default=1000, help="account concurrency limit (tiles per wave)")
    ap.add_argument("--plan-s", type=float, default=27, help="dem + plan wall for the strip-pair projection (per-tile strategy, measured)")
    ap.add_argument("--mosaic-s", type=float, default=120, help="ASSUMED full-strip mosaic wall; not measured")
    a = ap.parse_args()
    rows, fixed, walls = [], {}, {}
    for path in a.reports:
        r = json.load(open(path))
        new = rows_from(r, a.output_mpx)
        for x in new:
            x["window_wall_s"] = window_wall(r, x["wall_max_s"])
        rows += new
        fixed[(r["strategy"], path)] = fixed_steps(r)
    rows.sort(key=lambda x: (x["tile"] or 0, x["memory_mb"]))
    strip_mpx = a.strip_gpx * 1000
    print(f"Test window: {a.output_mpx:.1f} Mpx of output. Strip pair projection: {strip_mpx:,.0f} Mpx "
          f"({a.strip_gpx:.2f} Gpx), tile stage only. Price ${PRICE:.10f}/GB-s (arm64), free tier {FREE:,} GB-s/month.\n")
    print("| strategy | tile px | memory MB | vCPU | tiles | wall/tile mean (max) s | cores busy | peak RSS MB "
          "| window GB-s | window $ | window wall | GB-s per Mpx | strip pair $ | strip pairs free / month | strip pair tiles | strip pair wall |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for x in rows:
        vcpu = x["memory_mb"] / 1769
        gpm = x["gb_s_per_mpx"]
        cores = f"{x['cores']:.2f}" if x["cores"] is not None else "n/a"
        head = (f"| {x['strategy']} | {x['tile']} | {x['memory_mb']} | {vcpu:.1f} | {x['n']} | "
                f"{x['wall_mean_s']:.0f} ({x['wall_max_s']:.0f}) | {cores} | {x['rss_max_mb'] or 'n/a'} | ")
        if not x["gb_s"]:
            print(head + "n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a |")
            continue
        strip_gbs = gpm * strip_mpx
        n_strip_tiles = math.ceil(strip_mpx * 1e6 / (x["tile"] ** 2))
        waves = math.ceil(n_strip_tiles / a.concurrency)
        strip_wall = a.plan_s + waves * x["wall_max_s"] + a.mosaic_s
        print(head + f"{x['gb_s']:,.0f}{'' if x['gb_s_src'] == 'billed' else '*'} | ${x['gb_s'] * PRICE:.3f} | {x['window_wall_s']:.0f} s | {gpm:,.0f} | "
              f"${strip_gbs * PRICE:,.2f} | {FREE / strip_gbs:.2f} | {n_strip_tiles:,} ({waves} wave{'s' if waves > 1 else ''}) | "
              f"{strip_wall / 60:.1f} min |")
    print("\n* GB-s from handler wall x memory (CloudWatch billing incomplete for that level); billed and wall agree to about 0.5%.")
    print(f"\nStrip pair wall = {a.plan_s:.0f} s dem+plan (per-tile strategy, measured) + waves x slowest tile "
          f"(concurrency {a.concurrency}) + {a.mosaic_s:.0f} s mosaic (ASSUMED, not measured at strip scale). "
          "Per-tile strategy tiles also mapproject their own windows: measured 2 x 4.4 s at 1024, 2 x 9 to 11 s at 2048, "
          "not included in rows taken from strips-job sweeps.")
    print("\nFixed steps for this window (billed GB-s, client wall s):")
    for (strategy, path), f in fixed.items():
        if f:
            print(f"  {strategy:8s} {path.split('/')[-1]}: " + ", ".join(f"{k} {g:,.0f} GB-s / {w:.0f} s" for k, (g, w) in f.items()))


if __name__ == "__main__":
    main()
