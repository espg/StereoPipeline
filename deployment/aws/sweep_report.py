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
        tiles = [s for s in steps if s.get("mode") == "tile" and s.get("memory_limit_mb") in (mem, str(mem))]
        cores = [s["cores_busy"] for s in tiles if s.get("cores_busy") is not None]
        rss = [s["max_rss_mb"] for s in tiles if s.get("max_rss_mb")]
        gbs = sw.get("gb_s")
        out.append({"strategy": strategy, "tile": tile, "memory_mb": mem, "n": sw["n"],
                    "wall_mean_s": sw["wall_mean_s"], "wall_max_s": sw["wall_max_s"],
                    "cores": sum(cores) / len(cores) if cores else None,
                    "rss_max_mb": max(rss) if rss else None,
                    "gb_s": gbs, "gb_s_per_mpx": gbs / output_mpx if gbs else None})
    return out


def fixed_steps(report):
    """Billed GB-s of the non-tile steps (dem, mapproject, plan, mosaic)."""
    out = {}
    for s in report["steps"]:
        if s.get("mode") != "tile" and s.get("billing"):
            mem = float(s.get("memory_limit_mb") or 10240)
            out[s["step"]] = s["billing"]["billed_ms"] / 1000 * mem / 1024
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("reports", nargs="+")
    ap.add_argument("--output-mpx", type=float, default=4096 * 4096 / 1e6, help="output megapixels of the test window")
    ap.add_argument("--strip-gpx", type=float, default=36745 * 57947 / 1e9, help="output gigapixels of a full strip pair")
    a = ap.parse_args()
    rows, fixed = [], {}
    for path in a.reports:
        r = json.load(open(path))
        rows += rows_from(r, a.output_mpx)
        fixed[(r["strategy"], path)] = fixed_steps(r)
    rows.sort(key=lambda x: (x["tile"] or 0, x["memory_mb"]))
    strip_mpx = a.strip_gpx * 1000
    print(f"Test window: {a.output_mpx:.1f} Mpx of output. Strip pair projection: {strip_mpx:,.0f} Mpx "
          f"({a.strip_gpx:.2f} Gpx), tile stage only. Price ${PRICE:.10f}/GB-s (arm64), free tier {FREE:,} GB-s/month.\n")
    print("| strategy | tile px | memory MB | vCPU | tiles | wall/tile mean (max) s | cores busy | peak RSS MB | window GB-s | window $ | GB-s per Mpx | strip pair $ | strip pairs free / month |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for x in rows:
        vcpu = x["memory_mb"] / 1769
        gpm = x["gb_s_per_mpx"]
        strip_gbs = gpm * strip_mpx if gpm else None
        print(f"| {x['strategy']} | {x['tile']} | {x['memory_mb']} | {vcpu:.1f} | {x['n']} | "
              f"{x['wall_mean_s']:.0f} ({x['wall_max_s']:.0f}) | "
              f"{x['cores']:.2f} | " if x["cores"] is not None else
              f"| {x['strategy']} | {x['tile']} | {x['memory_mb']} | {vcpu:.1f} | {x['n']} | "
              f"{x['wall_mean_s']:.0f} ({x['wall_max_s']:.0f}) | n/a | ", end="")
        print(f"{x['rss_max_mb'] or 'n/a'} | {x['gb_s']:,.0f} | ${x['gb_s'] * PRICE:.3f} | {gpm:,.0f} | "
              f"${strip_gbs * PRICE:,.2f} | {FREE / strip_gbs:.2f} |" if x["gb_s"] else "n/a | n/a | n/a | n/a | n/a |")
    print("\nFixed steps (billed GB-s, this window; the strips mapprojection scales with strip size, the per-tile plan does not):")
    for (strategy, path), f in fixed.items():
        if f:
            print(f"  {strategy:8s} {path}: " + ", ".join(f"{k} {v:,.0f}" for k, v in f.items()))


if __name__ == "__main__":
    main()
