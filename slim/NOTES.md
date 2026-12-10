# Slim ASP build notes

Running log for the plan in `PLAN.md`. Every measurement, the command that
produced it, and anything surprising. Dates are 2026.

## Decisions (12-10)

- Host is macOS arm64 (Darwin 25.6.0, 64 GB RAM, 10 cores). All Linux work
  runs in podman linux/arm64 containers. The podman VM (applehv) was
  resized from 2 GB/5 CPUs to 16 GB/8 CPUs:
  `podman machine set --memory 16384 --cpus 8 podman-machine-default`.
- Work directory on the host: `~/ignore/asp-slim`, mounted at `/work`.
- Test case: SpaceNet Atlanta WorldView-2 crop. Build the fork's current
  master, not tag 3.7.0. Branch `slim-build`, one commit per Phase 4 change.
- If over 250 MB, continue to an S3 cold-start fetch design and report.

## Phase 0: environment

Probe (`podman run --rm --platform linux/arm64 ubuntu:24.04 ...`):

| item | value |
|---|---|
| arch | aarch64 (Linux, Ubuntu 24.04 image) |
| page size | 4096 (same as Lambda arm64) |
| glibc in work image | 2.39 (Lambda AL2023 is 2.34; only matters if we compiled with system gcc, which we will not) |
| cores | 8 |
| RAM | 15 GB visible |
| free disk on /work | 673 GB |

Missing in stock ubuntu image: patchelf, readelf, strip, zip. Added in
`Containerfile` (binutils, patchelf, zip, awscli, time).
