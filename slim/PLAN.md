# Plan: a slim aarch64 build of Ames Stereo Pipeline that fits in AWS Lambda layers

Hand-off for a Claude Code agent running locally on an aarch64 Linux machine.
Written 2026-12-10.

## Goal

Produce the smallest working set of ASP files that can run one stereo tile
(`stereo_tile`: preprocessing, correlation, refinement, filtering,
triangulation, `point2dem`) plus `mapproject` on AWS Lambda arm64, and find
out whether that set fits in Lambda layers.

**Success:** total unzipped size of all layers plus function code is under
250 MB (Lambda's hard limit; at most 5 layers), and the slim build produces
the same tile DEM as the stock build on a test pair.

**Also valuable if it does not fit:** a measured number for how close each
approach gets, and which libraries are in the way.

## What is already known

Measured by static analysis of the stock release on an x86 machine (nothing
was executed, so runtime behaviour is unverified):

- Stock build: `StereoPipeline-3.7.0-2026-06-08-aarch64-Linux.tar.bz2`
  from `https://github.com/NeoGeographyToolkit/StereoPipeline/releases/download/3.7.0/`.
  423 MB compressed, 1.4 GB unpacked, `lib/` is 1.2 GB.
- The per-tile binaries live in `libexec/` (`stereo_parse`, `stereo_pprc`,
  `stereo_corr`, `stereo_rfne`, `stereo_fltr`, `stereo_tri`, `point2dem`,
  `mapproject_single`) and total 6 MB. `bin/` holds wrapper scripts.
- Their declared (`DT_NEEDED`, transitive) library closure is 349 libraries,
  962 MB. It is the same for every binary, because `libAspCore`,
  `libAspSessions` and `libAspCamera` each list nearly every dependency.
- Largest families in that closure: VTK 252 MB, PCL 137 MB, video codecs
  72 MB, ICU 41 MB, Qt6 41 MB, OpenCV 38 MB, GDAL 36 MB, Python 33 MB,
  ISIS 24 MB, OpenVINO 23 MB.
- `libX11.so.6` and `libXau.so.6` are needed by something in the closure but
  are not shipped in the tarball.
- ASP's own code uses PCL in exactly two files, and only to write files:
  - `src/asp/PclIO/PclIO.cc`: `pcl::io::savePLYFileBinary` (`PointXYZI`) and
    `pcl::io::savePCDFileBinary` (`PointNormal`), used by `pc_filter`.
  - `src/asp/Rig/RigUtils.cc`: one `savePCDFileBinary` (`PointNormal`,
    organized cloud, width x height) for the rig/voxblox tools.
- ASP's own code never includes VTK. It arrives only through PCL.
- Dependency chain that keeps PCL attached to stereo:
  `libAspCamera` -> `libAspRig` -> `libAspPclIO` -> PCL -> VTK.
  `libAspCamera` needs `Rig` for `jitter_solve`'s rig constraints.
- PDAL is used by core code (`Core/PointToDem.cc`, `Core/PdalUtils.cc`,
  `Tools/point2dem.cc`) and must stay.
- CMake today exposes only `USE_ISIS` and `USE_OPENEXR`. There is no switch
  for the GUI, SfM or point-cloud parts.
- The stats that `stereo_dist` shares between tiles are two tiny files
  (`*-stats.tif`, six floats each) plus `<prefix>-distTileList.txt`.

Can PDAL replace PCL for the three write calls? Checked against PDAL master
and the PDAL shipped in the tarball (which has `writers.ply` and
`writers.pcd`):

- **PLY: yes.** `writers.ply` supports `storage_mode` binary and arbitrary
  dimensions, and lowercases names, giving `x y z intensity` like PCL.
  `Intensity` defaults to uint16 in PDAL, so it must be requested as float
  (`dims="X=float,Y=float,Z=float,Intensity=float"`).
- **PCD: not a drop-in.** `writers.pcd` writes binary, but (1) it names the
  normal fields `normalx normaly normalz`, where PCL writes
  `normal_x normal_y normal_z`; (2) it always writes `HEIGHT 1`, so the
  organized cloud in `RigUtils.cc` would be flattened; (3) non-XYZ fields
  default to 8-byte doubles unless typed through `order`. A small hand-written
  binary PCD writer is the safer replacement.

Unrelated bug noticed in `Rig/RigUtils.cc` near line 556: `normal_y` is
assigned three times, so `normal_z` and `curvature` are never set. Note it
for upstream; do not fix it as part of this work unless asked.

## Ground rules

- Confirm `uname -m` prints `aarch64` and the OS is Linux before anything
  else. If not, stop and report.
- Work only inside one directory, `~/asp-slim` unless the user names another.
  Ask before installing system packages or changing shell config.
- No `git push`, no pull requests, no issues filed. Keep changes as local
  branches and patch files.
- Ask before any download over 2 GB.
- Keep a running `NOTES.md` in the work directory: every measurement, the
  command that produced it, and anything surprising.
- Stop and report at the end of each phase. Do not start the next phase if
  the current one failed its check.

## Phase 0: environment

1. Record `uname -a`, `getconf PAGESIZE`, glibc version (`ldd --version`),
   cores, RAM, free disk (need about 30 GB).
2. Note the page size. Lambda arm64 uses 4 KB pages. If this machine uses
   16 KB pages, record it and watch for allocator or loader failures in
   prebuilt binaries; that would be a local artefact, not a Lambda problem.
3. Check for `patchelf`, `readelf`, `strip`, `zip`, `/usr/bin/time`, and
   `podman` or `docker`. List what is missing and ask before installing.

## Phase 1: baseline with the stock build

1. Download and unpack the 3.7.0 aarch64 tarball. Confirm
   `bin/stereo_corr --version` runs.
2. Pick a test case and get the user's agreement on it. Preferred: a small
   crop (about 4096 x 4096 px) of a WorldView-2 pair from the public
   SpaceNet Atlanta data, catalogue IDs `1030010002B7D800` and
   `1030010003CAF100`, under
   `s3://spacenet-dataset/AOIs/AOI_6_Atlanta/metadata/` (`*P00[1-3]_PAN/`,
   the `.TIF` and `.XML`), plus a Copernicus 30 m DEM converted to ellipsoid
   heights with `dem_geoid`. If that is too heavy, use the smallest example
   under the tarball's `examples/` directory.
3. Run the chain on the test case: `mapproject` both images, then
   `stereo_dist` with `--tile-size 1024 --tile-padding 256` and
   `--stereo-algorithm asp_mgm`, single machine.
4. For one or two tiles, record wall time and peak memory per step with
   `/usr/bin/time -v`. This is the first real profile on aarch64.
5. Keep the output tile DEMs as the reference for later comparisons
   (`geodiff` against them; expect differences at float precision).
6. Run one tile's steps with `LD_DEBUG=libs` (and `LD_DEBUG=bindings` if the
   output is manageable) and record which libraries actually supply symbols.
   This is the lower bound on what a slim build must contain.

**Check:** reference DEM exists; timings and memory are in `NOTES.md`.

## Phase 2: prune the stock binaries (fast experiment)

Goal: find out how small the stock build gets without recompiling.

1. Copy the per-tile binaries and all `libAsp*`/`libVw*` libraries to a
   scratch tree.
2. For each, list unused direct dependencies with `ldd -u -r`, remove them
   with `patchelf --remove-needed`, and repeat until nothing changes.
3. Recompute the transitive closure. Report size raw, after `strip
   --strip-unneeded`, and zipped.
4. Re-run the Phase 1 test case with the pruned tree and compare DEMs.
5. Report which heavy libraries survive and what holds each one in (which
   library needs it, and through which symbol).

**Check:** a table of closure size before and after, and a pass or fail on
the DEM comparison.

## Phase 3: reproduce the source build, then add `--as-needed`

1. Read `docs/building_asp.rst` in the ASP repo. Dependencies come as
   prebuilt tarballs from the `NeoGeographyToolkit/BinaryBuilder` GitHub
   releases; find the Linux aarch64 set. If there is none, build the
   dependency environment with conda from the `nasa-ames-stereo-pipeline`
   and `conda-forge` channels (linux-aarch64 packages for 3.7.0 exist).
2. Build VisionWorkbench and StereoPipeline at tag `3.7.0`, unmodified, with
   the compilers from the dependency environment. Do not use the system
   compiler: binaries must run on Amazon Linux 2023 (glibc 2.34), and a
   newer local glibc would break that.
3. Confirm the unmodified build passes the Phase 1 comparison.
4. Add `-Wl,--as-needed` to the shared-library and executable linker flags
   in both projects. Rebuild, measure the closure, re-run the comparison.

**Check:** closure size with `--as-needed`, and the list of heavy libraries
that remain.

## Phase 4: cut PCL and the unused components

1. Replace the three PCL write calls:
   - PLY: PDAL's `writers.ply`, or a small binary writer.
   - PCD: a small binary writer that reproduces PCL's header (field names
     `x y z normal_x normal_y normal_z curvature`, float32, and the original
     `WIDTH`/`HEIGHT`).
   Verify by writing the same cloud with the old and new code and comparing
   field by field.
2. Remove PCL from the link lists (`ASP_RIG_LIB_DEPENDENCIES`,
   `AspPclIO`, and wherever `PCL_LIBRARIES` appears) and confirm VTK drops
   out of the closure.
3. Add one CMake option, default off, for a stereo-only build that skips the
   GUI (`GUI`, `SfmView`, Qt), MVE and texture reconstruction, and the tools
   that depend on them. Keep `Rig` if `libAspCamera` still needs it.
4. Try `-DUSE_ISIS=OFF` as a separate measurement. WorldView processing does
   not need ISIS, but confirm the `dg` and `csm` sessions still work.
5. Rebuild, measure, compare DEMs.

Keep each change as its own commit on a local branch so the pieces can be
offered upstream separately.

**Check:** closure size after each step, in one table.

## Phase 5: package as layers and test in a Lambda-like environment

1. Assemble only what a tile needs: the `libexec` binaries, the pruned
   library closure, `share/proj`, `share/gdal`, the CSM plugin directory,
   and the Python driver scripts (`stereo_tile`, `stereo_dist`,
   `asp_*_utils.py`). Decide whether Lambda's own Python runtime can run the
   scripts so the bundled Python can be left out.
2. Strip, then split into at most 5 zip files. Report unzipped and zipped
   sizes against the 250 MB limit.
3. Test locally in the AWS base image
   `public.ecr.aws/lambda/provided:al2023-arm64` with the layers unpacked
   under `/opt`, a 10 GB memory cap and 6 CPUs. This container is only a
   test harness; the deliverable is still layers.
4. Check that every library resolves (`ldd` shows no "not found",
   including `libX11`), then run one tile end to end and record time and
   peak memory.

**Check:** pass or fail on the 250 MB limit, and a tile that runs in the
Lambda base image.

## Deliverables

- `NOTES.md` with a size table (stock, pruned, `--as-needed`, no PCL,
  stereo-only, no ISIS) and the per-step time and memory profile.
- A script that rebuilds the slim tree from scratch.
- Local git branches or patch files for VisionWorkbench and StereoPipeline.
- The layer zips, if they fit.
- A short list of questions for the ASP maintainers, for example whether a
  stereo-only CMake option and a PCL-free writer would be accepted upstream.

## Questions to bring back to the user

- Is the SpaceNet Atlanta crop acceptable as the test case, and where should
  the data live?
- If the result lands a little over 250 MB, is fetching part of it from S3
  at cold start acceptable, or is that the point to fall back to a
  container image?
- Target ASP version: stay on 3.7.0, or move to a current daily build to get
  `cam_gen --linescan-crop`?
