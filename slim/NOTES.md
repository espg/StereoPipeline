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

Helper: `~/ignore/asp-slim/asp.sh 'cmd'` runs `cmd` in the work image with
the stock ASP `bin/` on PATH, `/work` = `~/ignore/asp-slim`, `/src` = repo.

## Phase 1: baseline with the stock build

### Stock tarball

`StereoPipeline-3.7.0-2026-06-08-aarch64-Linux.tar.bz2`, 423 MB. Unpacked
into `/work/stock`. `tar` reported 10 "Cannot open" errors, all in
`share/terminfo`: case-insensitive APFS host filesystem collides on names
like `tek4027`/`TEK4027`. Harmless.

| dir | size (du -sk) |
|---|---|
| lib | 1,260,520 KB (1106 entries) |
| libexec | 44,508 KB (148 entries) |
| bin | 46,236 KB |
| share | 66,656 KB |
| plugins | 4,176 KB |
| total | 1.4 GB |

`bin/stereo_corr --version` fails on a bare Ubuntu image:
`libX11.so.6: cannot open shared object file`. `ldd` over all of `lib/*.so*`
and the per-tile `libexec` binaries shows exactly four unresolved libraries:
`libX11.so.6` (536 libs), `libXau.so.6` (305), `libICE.so.6` (3),
`libSM.so.6` (3). Adding `libx11-6 libxau6 libice6 libsm6` to the image
fixes it; `--version` prints `3.7.0, Build ID 4d34ce3`. The Lambda base
image will also lack these; they must ship in a layer.

### Test data

SpaceNet Atlanta, anonymous S3 access works (`--no-sign-request`). The
P001 PAN strips are 1.7 and 1.8 GiB; the P003 strips of the same two
catalogue IDs are 724 and 876 MiB and overlap each other over a 5 km
latitude band, so P003 was used:

- left: `1030010002B7D800/058332889010_01_P003_PAN/09DEC22163602-P1BS-058332889010_01_P003.{TIF,XML}`
  35180 x 10784, off-nadir 14.2 deg
- right: `1030010003CAF100/058332854010_01_P003_PAN/09DEC22163642-P1BS-058332854010_01_P003.{TIF,XML}`
  35180 x 13044, off-nadir 10.6 deg
- Both strips are from the same pass, 40 s apart, so the convergence angle
  is small (a few degrees). Fine for a size/time experiment, poor for DEM
  quality.
- Images are stripped TIFs (Block=35180x14), UInt16.
- DEM: Copernicus GLO-30 `Copernicus_DSM_COG_10_N33_00_W085_00_DEM.tif`
  (43 MB) from `s3://copernicus-dem-30m`, converted to ellipsoid heights:
  `dem_geoid --geoid EGM2008 --reverse-adjustment` -> `cop30-adj.tif`
  (3.9 s wall, 991 MB peak RSS).

Crop window: UTM 16N (EPSG:32616), 0.5 m, `--t_projwin 740250 3719252
742298 3721300` -> 4096 x 4096 px, centred on lon -84.40 lat 33.595.

### mapproject (stock, 8 threads, full strip -> 4096x4096 window)

```
mapproject --threads 8 --t_srs EPSG:32616 --tr 0.5 \
  --t_projwin 740250 3719252 742298 3721300 cop30-adj.tif \
  ../data/left_P003.TIF ../data/left_P003.XML left_map.tif
```

| image | wall | peak RSS |
|---|---|---|
| left | 14.5 s | 658 MB |
| right | 14.0 s | 682 MB |

Both outputs 100% valid pixels.

### stereo_dist

First attempt failed at once: `--point2dem-options` must include `--tr`.
Rerun with `--point2dem-options "--tr 1.0"`.

Second attempt: 16 tiles of 1024 px launched (4 processes), 5:22 wall, but
every tile failed in `stereo_corr`:

```
ERROR: Error: SGM processing is not permitted with a tile size smaller than the image!
Value of --corr-tile-size is 1024 but image size is Vector2(1280,1280).
```

`stereo_tile` passes `--sgm-collar-size <padding>` but never raises
`--corr-tile-size`, while `parallel_stereo` sets `--corr-tile-size` to the
padded tile size for SGM/MGM (`src/asp/Tools/parallel_stereo`, `tile_run`).
Same code in master (`src/asp/Tools/stereo_tile` line ~238). This is an
upstream bug in `stereo_dist` with `--stereo-algorithm asp_mgm`; see the
questions list. Workaround used here: pass `--corr-tile-size 1536`
(1024 + 2 x 256) to `stereo_dist`.

## Phase 3 prep (done early, while Phase 1 ran)

- BinaryBuilder release `asp_deps_linux_arm_v1` (2026-06-07) has
  `asp_deps_p1.tar.gz` (1.73 GB) and `python_isis10.tar.gz` (197 MB). No
  p2 part. The linux x86 set is `asp_deps_linux_v2` (2026-10-22), so the arm
  deps may be older than what master expects; check at configure time.
- Unpacked under `/work/deps/{asp_deps,python_isis10}`; asp_deps is 6.2 GB.
  `asp_deps/bin/conda-unpack` has a `#!/usr/bin/env python` shebang but the
  env has no `python`; run it with `python_isis10/bin/python`.
- The tarball was repacked on a Mac (libarchive `com.apple.provenance`
  xattr headers, 117k harmless tar warnings).
- Compilers: conda-forge gcc 14.3.0 (`aarch64-conda-linux-gnu-gcc`),
  cmake 3.27.9. Libs present: PCL 1.15.1, VTK 9.6, Qt 6.10.2, OpenCV 4.12,
  ISIS 10.
- VisionWorkbench cloned to `/work/src/visionworkbench` (master, 48c2ec42).
  Fork master == upstream HEAD (0035c7e7b).
- Master already has `CORE_ASP_ONLY` (commit 0f51a2c12, 2025-09-02): drops
  ISIS, OpenEXR, nabo, geoid, pointmatcher, FGR, MVE, texrecon, and the
  tools that need them. It does not touch PCL, Qt or the GUI. PCL is in
  `ASP_3RD_PARTY_LIBS`, which every ASP library links, so PCL (and through it
  VTK) is a dependency of `libAspCore` itself, not just of `AspPclIO`.
- Linker flags live in `CMakeLists.txt` (`CMAKE_EXE_LINKER_FLAGS`) and
  `src/vw/CMakeLists.txt` (gold, `--disable-new-dtags`); no `--as-needed`.

### Host bind mount cannot hold the dependency tree

Extracting `asp_deps_p1.tar.gz` onto the bind-mounted host directory
(virtiofs from the podman machine) left 1,166 entries as empty mode-000
files, including `sysroot/usr/lib`, `sysroot/usr/lib64` and the binutils
in `aarch64-conda-linux-gnu/bin`. `tar` reports "Cannot open: Permission
denied" for each; these are the hard-link and some symlink entries of the
conda-pack archive. Result: the compiler cannot find `libc_nonshared.a` and
cmake's compiler test fails.

Fix: dependencies, sources, build trees and the install prefix live in a
podman named volume `asp-slim-vol` (native ext4 in the VM), mounted at
`/vol`. Data, tarballs, run outputs, logs and notes stay on the host under
`~/ignore/asp-slim` (`/work`). The stock release tree on the bind mount has
1,074 such placeholders too (`find -perm 000`), but they are 1,036 terminfo
entries, 36 ncurses headers, `lib/terminfo` and
`share/python_compiler_compat/ld`: no shared library, binary or script.
The Phase 1 numbers stand.

The conda `activate.d` scripts set `CC`/`CXX` to
`aarch64-conda-linux-gnu-cc`/`-c++` and export `LDFLAGS` that already
contain `-Wl,--as-needed`. Neither VW nor ASP honours `LDFLAGS`: both set
`CMAKE_EXE_LINKER_FLAGS` explicitly, which is why the stock build links
everything.

### stereo_dist baseline (stock, with the workaround)

```
stereo_dist --verbose --tile-size 1024 --tile-padding 256 --processes 4 \
  --threads-multiprocess 2 --threads-singleprocess 8 \
  --stereo-algorithm asp_mgm --corr-tile-size 1536 \
  --point2dem-options "--tr 1.0" --dem cop30-adj.tif \
  left_map.tif right_map.tif ../data/left_P003.XML ../data/right_P003.XML dist/run
```

- 16 tiles, all produced `run-DEM.tif`; mosaic `dist/run-DEM.tif` is
  2045 x 2039 px at 1 m, 98.75% valid, heights 112 to 284 m (ellipsoid),
  mean 231.6 m, stddev 24.5 m. Small convergence angle, so the heights are
  noisy; good enough as a regression reference.
- Wall 9:22, peak RSS 1.26 GB (largest single process). This wall time is
  contended: the VisionWorkbench and ASP builds were compiling on the same
  8 cores at the time. The clean per-step profile is taken separately below.
- Reference copy kept at `/work/run1/dist_ref` (1.8 GB with intermediates).

### What the loader actually loads (LD_DEBUG=libs)

One tile (`stereo_tile --tile-index 5`, all steps) plus one `mapproject`,
run with `LD_DEBUG=libs LD_DEBUG_OUTPUT=...`, one file per process
(306 processes, mostly the Python driver's children). Libraries for which
the loader reports `calling init:`

| set | libraries |
|---|---|
| tile (pprc .. point2dem) | 381 |
| mapproject | 401 |
| union | 409 |

Of these, 390 are in the ASP `lib/` and sum to 965 MB, i.e. the whole
static closure. Nothing is lazy: every library in the closure is a direct
`DT_NEEDED` of `libAspCore`/`libAspSessions`/`libAspCamera`, so the loader
maps and initializes all of them in every process. `LD_DEBUG=libs` is
therefore not a lower bound here; `LD_DEBUG=bindings` (which libraries
actually supply symbols) is the useful measurement, see below.

System libraries used outside the ASP tree: libc family, `libX11.so.6`,
`libXau.so.6`, `libtinfo`, `libselinux`, `libpcre2-8`, `libacl`,
`libcrypt`, plus Perl modules (GNU `parallel` is a Perl script, used by
`stereo_dist`; `stereo_tile` itself does not need it).

## Phase 3: source build of master (unmodified)

Built in the volume with the conda compilers (gcc 14.3.0), VW master
48c2ec42 then ASP master (fork `slim-build` = upstream 0035c7e7b, reports
itself as 3.8.0-alpha).

| step | wall | peak RSS |
|---|---|---|
| VW `make -j6` | 2:24 | 0.9 GB |
| ASP `make -j6` | 6:09 | 1.7 GB |

Install: 96 tools in `bin/` (Python drivers are plain `#!/usr/bin/env
python` scripts, no `libexec` wrapper), 12 `libAsp*.so`, 11 `libVw*.so`,
90 MB. Binaries need `ISISROOT=/vol/deps/asp_deps` (for
`IsisPreferences`) even to print `--version`, and `CSM_PLUGIN_PATH`.
RPATH points at `/vol/deps/asp_deps/lib` and `$ORIGIN/../lib`.

### The conda environment already links with --as-needed

The conda `activate.d` scripts export
`LDFLAGS="-Wl,-O2 -Wl,--sort-common -Wl,--as-needed -Wl,-z,relro -Wl,-z,now ..."`.
CMake seeds `CMAKE_{EXE,SHARED,MODULE}_LINKER_FLAGS` from `LDFLAGS`, and
both VW and ASP *append* to `CMAKE_EXE_LINKER_FLAGS` rather than replace
it, so every link line in this build carries `--as-needed` (verified in
`CMakeCache.txt` and `link.txt`). The 3.7.0 release does not: its
`libAspCore.so` has ~340 `DT_NEEDED` entries against 24 here. So the plan's
Phase 3 step 4 is what the documented build procedure already produces when
the conda env is activated; the release builder evidently does not activate
it.

### Static closure of the per-tile binaries, source build

`closure.py --libdir install/lib --libdir asp_deps/lib`:

| binary | libs | MB |
|---|---|---|
| stereo_parse/pprc/corr/rfne/fltr/tri, mapproject_single | 270 | 722.6 |
| point2dem | 89 | 244.0 |
| union (incl. usgscsm plugin dir) | 272 | 724.3 |

By family (stereo_corr): VTK 249.8, ceres+sparse+BLAS 97.5, other 80.6,
GDAL stack 74.0, codecs 53.3, ISIS 43.2, Qt 42.3, ICU 41.4, Python 33.5,
ASP+VW 27.2, OpenCV 18.5, PDAL 13.7, crypto 12.8, X11 7.4, PCL 3.3,
Boost 1.8, TBB 0.6.

Who holds what in (direct `DT_NEEDED` edges):

- `libpcl_io` (-> all 34 VTK libs, 250 MB): `libAspRig.so` and `libisis.so`.
- `libQt6Core`: `libAspCamera`, `libAspIsisIO`, `libAspSessions`, `libisis`.
- `libQt6Gui` (-> Qt widgets/OpenGL/DBus, X11): `libisis.so` and `libqwt`.
- `libisis.so`: only `libAspIsisIO.so`.
- `libpython3.13`: only `libale.so.0` (ISIS's ALE).
- `libicuuc` (41 MB): Qt6Core, boost_regex, boost_iostreams, sqlite3,
  xerces-c, libxml2. Xerces (DG camera XML) keeps ICU regardless.
- `libopencv_core`: AspCore, AspCamera, AspRig, VW Image/InterestPoint/
  Stereo, libisis. Only 7 OpenCV libs remain (18.5 MB).
- `libavcodec`: no longer in the closure at all (was 72 MB of codecs via
  opencv_videoio in the release).
- `libtbb`: VTK, embree (ISIS), texture_reconstruction.

So after `--as-needed`, ISIS is the single largest lever: `USE_ISIS=OFF`
removes libisis (43 MB), ALE+Python (34 MB), embree, and its hold on
`libpcl_io`/VTK and `libQt6Gui`. VTK then hangs only on `libAspRig`.

## Phase 2: prune the stock binaries (no recompile)

`slim/prune.sh` on a copy of the stock tree in the volume (`/vol/pruned`):
the 8 per-tile binaries plus the 23 real `libAsp*.so`/`libVw*.so` files
(31 ELF files). `ldd -u -r` found 1,760 unused direct dependencies, all
removed with `patchelf --remove-needed` in round 1; round 2 removed none.
`ldd -r` afterwards reports no undefined symbols. Pruned + stripped
`stereo_corr --version` runs (needs `ASP_DEPS_DIR` pointing at the tree
for `IsisPreferences`).

| measure | before | after |
|---|---|---|
| closure (per-tile binaries) | 346 libs, 962.1 MB | 268 libs, 721.5 MB |
| `libAspCore` direct NEEDED | ~340 | 24 |
| `libAspCamera` direct NEEDED | ~340 | 34 |
| closure files, stripped (`--strip-unneeded`), distinct by content | | 520.5 MB (276 files) |
| same, `zip -9` | | 166.6 MB |

Pruning converges to the same closure as the as-needed source build
(Phase 3), as expected: both remove exactly the libraries no symbol is
taken from. What remains and why (direct edges):

- VTK 249.8 MB (34 libs) <- `libpcl_io` <- `libAspRig`, `libisis`
- ISIS 43.2 MB + Python 33.5 MB (via `libale`) <- `libAspIsisIO`,
  `libAspCamera`
- Qt 42.3 MB: `Qt6Core` <- AspCamera/AspSessions/AspIsisIO/libisis;
  `Qt6Gui`+Widgets+OpenGL+DBus <- `libisis`, `libqwt`
- ICU 41.4 MB <- Qt6Core, xerces-c, boost_regex, sqlite3, libxml2
- ceres+SuiteSparse+BLAS 97.5 MB, GDAL stack 74 MB, PDAL 13.7 MB: needed
- codecs 53.3 MB: image codecs behind GDAL/OpenCV (aom, dav1d, openjpeg,
  webp, ...), no longer ffmpeg
- gone entirely: OpenVINO (24 MB), ffmpeg (72 MB), 18 of 25 OpenCV libs,
  14 of 17 PCL libs

Largest stripped files: `libvtkCommonCore` 76 MB, `libicudata` 33 MB,
`libgdal` 32 MB, `libvtkFiltersCore` 29 MB, `libblas` 24 MB, `libisis`
21 MB, `libvtkRenderingCore` 14 MB, `libpdalcpp` 12 MB.

Stripped and zipped, the pruned stock closure is 167 MB: under the 250 MB
*zipped* upload limit per layer set, but the limit that matters is 250 MB
*unzipped*, and 520 MB is twice that. Removing VTK alone (250 MB raw,
roughly 190 MB stripped) is necessary but not quite sufficient on its own;
ISIS + Python + Qt (about 120 MB raw) is the second cut.

DEM comparison with the pruned tree: pending (run after the timing below).

## Phase 4: cut PCL and the unused components

### 4.1 PCL replaced by a small writer (commit "Replace PCL with a small binary PCD/PLY writer")

ASP called PCL in two places only, both to write files:
`PclIO/PclIO.cc` (`savePLYFileBinary` of `PointXYZI`, `savePCDFileBinary`
of `PointNormal`, for `pc_filter`) and `Rig/RigUtils.cc` (one
`savePCDFileBinary` of an organized `PointNormal` cloud for voxblox).

New `PclIO/PointCloudWriter.{h,cc}`: `writePcdBinary(file, width, height,
points)` and `writePlyBinary(file, points)` with packed 7-float and 4-float
point structs. They reproduce PCL's output exactly, including the
`element face 0` / `element camera 1` block (17 floats, 2 ints = viewport
N x 1, 2 floats) PCL appends to binary PLY. The three `normal_y`
assignments in `RigUtils.cc` were kept as they are (upstream bug, not
fixed here); `normal_z` and `curvature` are set to 0 explicitly, which is
what PCL's default-constructed `PointNormal` gave.

Verification: `pc_filter` from the stock release and from the new build on
the same tile cloud (`run-PC.tif`, `run-L.tif`, 2,248,739 points):

| file | old (PCL) | new | cmp |
|---|---|---|---|
| `.ply` | 35,980,577 B | 35,980,577 B | identical |
| `.pcd` | 62,964,929 B | 62,964,929 B | identical |

CMake: removed the `find_external_library(PCL ...)` block, `PCL_LIBRARIES`
from `ASP_3RD_PARTY_LIBS`, and `pcl_*` from `ASP_PCLIO_LIB_DEPENDENCIES`;
dropped `ASP_HAVE_PKG_PCL` from `asp_config.h.in`. Build: 5:34, same as
before.

Closure of the per-tile binaries after 4.1: 263 libs, 713 MB (ASP's own
libs 16.6 MB instead of 27.2). `libpcl_io` (and so all of VTK, 250 MB)
is now held in by `libisis.so` alone; no ASP library needs PCL.

### 4.4 USE_ISIS=OFF (first attempt failed for a local reason)

`cmake -DUSE_ISIS=OFF` configures fine (`ISIS not found. Some features will
be disabled.`, `ASP_HAVE_PKG_ISIS` undefined in the generated
`asp_config.h`), but `Camera/BundleAdjustIO.cc` failed with `Cube.h: No
such file` from the `#if ASP_HAVE_PKG_ISIS` block. Cause: VW and the first
ASP build shared `/vol/install`, so `/vol/install/include/asp/asp_config.h`
(installed by the ISIS-enabled build) shadowed the build tree's generated
header through `VISIONWORKBENCH_INSTALL_DIR/include`. Not an ASP bug; the
documented procedure uses one prefix for both and so would hit the same
thing only when rebuilding with different options. Fixed locally by
reinstalling VW to its own prefix `/vol/install-vw`.

Qt note: no ASP source outside `GUI/`, `SfmView/`, `stereo_gui.cc` and
`sfm_view.cc` includes Qt. `libAspCamera`/`libAspSessions` still carry
`DT_NEEDED libQt6Core` after `--as-needed` because ISIS headers (QString
in the API) are included by the ISIS-guarded code in those libraries.

### 4.3 ASP_STEREO_ONLY CMake option (default OFF)

New cache option `ASP_STEREO_ONLY` in the top-level `CMakeLists.txt`.
When ON: no `find_package(Qt6 ...)` with its 17 components and no QWT
(with `USE_ISIS` still ON, only `Qt6::Core`/`Core5Compat` are looked up,
because ISIS headers use QString); `Qt6::Core`/QWT leave
`ASP_3RD_PARTY_LIBS` unless ISIS needs Core; the nabo/geoid/pointmatcher/
FastGlobalRegistration and MVE/rayint/texrecon lookups are skipped (same
as `CORE_ASP_ONLY`); the `GUI`, `SfmView`, `SfS` and `PcAlign` libraries
are not built; the tools `stereo_gui`, `sfm_view`, `sfs`,
`undistort_image_texrecon`, `rig_calibrator`, `dem_geoid`, `pc_align`,
`n_align` are not built. `Rig` and `OpenMVG` stay because `AspCamera`
(jitter_solve rig constraints) needs them. Orthogonal to `USE_ISIS`.
Configure with `-DASP_STEREO_ONLY=ON` passes; 51 tool targets instead of
58, no GUI/SfmView/SfS/PcAlign directories in the build tree.

### LD_DEBUG=bindings is not a lower bound either

Same tile and mapproject under `LD_DEBUG=bindings` (1.9 GB of trace,
300 processes). 387 libraries in the ASP tree appear as symbol providers,
i.e. essentially the whole closure, with absurd counts (665k bindings
"into" `libpcl_features`, 392k into `libisis`). Reason: the conda
dependencies are linked with `-z now`, so every relocation in every loaded
library is resolved at load time, including each library's own internal
references. The trace therefore records what is linked, not what is
called. The static `--as-needed` analysis (Phases 2 and 3) is the usable
measurement; a true call-level lower bound would need `LD_BIND_NOT`-style
instrumentation or perf tracing and is not needed for the sizing question.

## Phase 5 prep: the Lambda base image

`public.ecr.aws/lambda/provided:al2023-arm64`: aarch64, Amazon Linux 2023,
glibc 2.34, 4 KB pages, 89 RPMs, 204 files in `/usr/lib64`. Present:
`libstdc++.so.6.0.33` (GCC 14.2), `libgcc_s`, `libz`, `libtinfo`,
`libselinux`, `libpcre2-8`, `libacl`, `libxml2`. Absent: Python, Perl,
`libX11`, `libXau`, `libICE`, `libSM`, `libcrypt`, `libgomp`. So:

- No `parallel` (Perl) and no Python: `stereo_dist` cannot run as-is in the
  function; `stereo_tile` needs a Python. Either ship the conda Python
  (`libpython3.13` 33.5 MB + stdlib) or run the function on the
  `python3.12`/`python3.13` managed runtime and call the ASP scripts with
  the runtime's interpreter. `stereo_tile` and the `asp_*_utils.py` modules it imports use only the
  standard library (`numpy` appears only in `asp_rig_utils.py`, which
  `stereo_tile` does not import; `psutil` only in a timeout path that is
  not used), so the managed runtime works.
- The conda toolchain's `libstdc++` (GCC 14.3) is newer than AL2023's
  (14.2.1); ship `libstdc++.so.6` and `libgcc_s.so.1` from the conda tree
  in a layer and put the layer's `lib` first on `LD_LIBRARY_PATH`.

### 4.4 USE_ISIS=OFF: two real build breaks in master, fixed
(commit "Guard the remaining ISIS uses so USE_ISIS=OFF builds")

- `Tools/bundle_adjust.cc` and `Tools/jitter_solve.cc` call
  `asp::loadIsisCnet`, `saveIsisCnet`, `saveUpdatedIsisCnet` (defined in
  `libAspIsisIO`, not built without ISIS) unconditionally: link error.
  Now inside `#if ASP_HAVE_PKG_ISIS`, with a `vw_throw` telling the user
  the build has no ISIS when `--isis-cnet` or `--output-cnet-type
  isis-cnet` is requested.
- `Tools/cam_gen.cc` declares an `IsisCameraModel const*` outside the
  guard that defines the type: compile error. Restructured so the whole
  ISIS-frame branch is guarded.

After the fix `make` completes with `-DUSE_ISIS=OFF`.

### CORE_ASP_ONLY's source filter never matched

`list(FILTER ASP_RIG_SRC_FILES EXCLUDE REGEX "texture")` is case-sensitive
and the file is `TextureProcessing.cc`, so `CORE_ASP_ONLY` (and the first
`ASP_STEREO_ONLY` build) still compiled it and failed on
`mve/mesh_io_ply.h`. `RigOptimizer.cc` includes `TextureProcessing.h` and
is used only by `rig_calibrator`. Filter changed to
`"TextureProcessing|RigOptimizer"`.

## DEM comparisons (run_test.sh: mapproject both images + stereo_dist, 16 tiles)

Reference A = stock 3.7.0 tarball run (`run1/dist_ref`). Reference B =
unmodified master source build (`run_master`). `geodiff --absolute`.

| tree | vs | max abs diff | mean abs diff | valid % | stereo_dist wall (contended) |
|---|---|---|---|---|---|
| pruned stock (Phase 2) | A | 0.98 m | 0.0014 m | 98.75 | 593 s, 2 procs |
| master source build (Phase 3) | A | 26.1 m | 0.113 m | 98.50 | 508 s, 2 procs |
| no-PCL build (4.1) | A | 26.1 m | 0.113 m | 98.50 | 495 s, 2 procs |
| no-PCL build (4.1) | B | 0 | 0 | | `cmp`: byte-identical |

Pruning the stock binaries passes (the sub-metre maximum is a handful of
edge pixels, mean 1 mm). Master differs from 3.7.0 by up to 26 m in
places: a code-version difference, present identically in every master
variant, so the Phase 4 variants are compared against B. The PCL-free
build produces a byte-identical DEM mosaic to master.

## Per-step profile of one tile (stock 3.7.0, idle machine)

`stereo_tile --tile-index 5` (interior tile 1024 x 1024 px with 256 px
collar = 1536 x 1536 processed), `--threads 8`, asp_mgm, each step run on
its own with `/usr/bin/time`, nothing else running:

| step | wall | user CPU | peak RSS |
|---|---|---|---|
| pprc | 7.4 s | 12.9 s | 457 MB |
| corr (MGM) | 34.9 s | 82.1 s | 1,341 MB |
| blend | 2.6 s | 2.5 s | 220 MB |
| rfne | 3.7 s | 3.7 s | 337 MB |
| fltr | 6.6 s | 11.6 s | 417 MB |
| tri | 7.4 s | 15.6 s | 414 MB |
| cleanup | 1.9 s | 2.1 s | 220 MB |
| dem (point2dem) | 5.7 s | 9.4 s | 593 MB |
| total per tile | 70 s | 140 s | 1.34 GB peak |
| mapproject (full strip -> 4096 px window, 8 threads) | 18.0 s | 56.8 s | 662 MB |

Each step is a separate process that reloads the full library closure;
Python start plus loading 390 shared libraries costs about 1 s per step
(the failed first attempt measured exactly that: 1.0 to 1.2 s and 197 MB
for an immediate exit). Correlation is 50% of the tile time and sets the
memory requirement: a 1.4 GB peak at 8 threads for a 1536 px tile, so a
Lambda with 2 to 3 GB would do; 10 GB is far more than needed for this
tile size.

### Runtime layout the binaries expect (Core/EnvUtils.cc)

At start every tool computes `base_dir`: with ISIS, the directory holding
`IsisPreferences` (exe/.., then compile-time `ASP_DEPS_DIR`, then env
`ASP_DEPS_DIR`); without ISIS, exe/.. unless it has neither `plugins/` nor
`lib/qt6/plugins`, in which case the compile-time `ASP_DEPS_DIR`. It then
*overrides* `GDAL_DATA`, `GDAL_DRIVER_PATH`, `PROJ_LIB` and
`QT_PLUGIN_PATH` to `base_dir/share/gdal`, `base_dir/lib`, `base_dir/share/
proj`, and aborts if `share/gdal` or `share/proj` is missing. A plain
`make install` without ISIS therefore fails at once ("Cannot find GDAL data
in <prefix>/share/gdal") because `plugins/` (ASP's correlation plugins) is
installed but `share/gdal` is not; the release tarball copies them in.
Consequence for Lambda: the layer must be one tree with `bin/`, `lib/`,
`plugins/`, `share/gdal`, `share/proj` (and `IsisPreferences` if ISIS is
kept); environment variables alone cannot redirect the data lookup.

### 4.3 result: ASP_STEREO_ONLY builds

With ISIS on: `make -j6` 3:04 (was 5:34), 79 tools, 8 ASP libraries,
63 MB install. Per-tile closure unchanged (270 libs, 721.7 MB), as
expected: `--as-needed` had already dropped the GUI libraries from the
stereo binaries; the option saves build time, dependencies and install
size, not closure size.

### 4.4 result: USE_ISIS=OFF closure (no-PCL tree)

After the two fixes the per-tile closure is 162 libraries, 362 MB raw
(see the layer assembly below for stripped numbers). Gone with ISIS:
all of VTK, PCL, Qt (no `libQt6*` left at all), ISIS, embree, SPICE,
most of Python's hold (`libpython3.13` stays, 6 MB stripped, because
`libale`, needed by usgscsm, links it).

### What is left and why (stripped, no-ISIS tree)

| family | MB | held in by |
|---|---|---|
| GDAL stack (gdal, proj, geos, spatialite, tiff, curl, hdf5, netcdf, ...) | 60.8 | VW FileIO, ASP Core |
| ICU (icudata 33.2, icuuc, icui18n) | 40.0 | xerces-c, libxml2, sqlite3 |
| Ceres + SuiteSparse + OpenBLAS (24.1) | 35.1 | VW Math, ASP Camera/Core |
| ASP + VW | 20.6 | |
| other (jxl, OpenEXR, kml, lzma, csm/usgscsm, mve+texrecon 2) | 20.6 | gdal, imgcodecs, AspRig |
| image codecs (avif/aom/SvtAv1/dav1d/rav1e/webp/xml2) | 17.2 | `libopencv_imgcodecs` <- `libAspRig` |
| OpenCV (7 libs) | 15.7 | VW Image, ASP |
| PDAL | 12.2 | point2dem |
| crypto/krb5/ssl | 11.2 | libcurl <- gdal, pdal |
| Python | 6.2 | libale <- usgscsm |
| X11 (libX11, libXau) | 1.6 | ? (checked below) |

`libopencv_imgcodecs` (and so ~20 MB of AV1/webp/jasper/OpenEXR codecs)
is needed only by `libAspRig`: `RigImageIO.cc` (`cv::imread`/`imwrite`,
used by `RigIo.cc` `readImageEntry` and `ImageLookup.cc`
`adjustImageSize`, both reachable from jitter_solve's rig code) and
`MergeMaps.cc`. Replacing those reads with VW's GDAL-based image I/O would
remove the chain; that is an upstream refactor, not done here.

### ICU data stand-in (slim/icudata_stub.c)

`libicudata.so.78` is a 33 MB data blob. ASP reaches ICU only through
xerces-c (DG camera XML), libxml2 and sqlite3's ICU extension. A 70 KB
replacement exporting `icudt78_dat` as a valid empty `CmnD` package was
built and tested against the real `libicuuc`: `u_init` succeeds and
`ucnv_open` works for UTF-8, UTF-16, ISO-8859-1, US-ASCII and the alias
"utf8" (the algorithmic converters need no data). Locale, collation and
break-iteration data are absent; nothing on the stereo path uses them.
Validation on the full test case is below.

| no-ISIS build (4.4) | B | 0 | 0 | 98.63 | 714 s, 2 procs (contended) | `cmp`: byte-identical |

(Row for the DEM comparison table above: the ISIS-free build also gives a
byte-identical DEM mosaic to master. Valid 98.63% here vs 98.50% in the
earlier master row is the same mosaic; the earlier figure came from the
diff raster, which is masked where either DEM is nodata.)

### Combined variant: ASP_STEREO_ONLY=ON + USE_ISIS=OFF (+ no PCL)

Build 5:44, 79 tools, 7 ASP libraries, 63 MB install. Per-tile closure
125 libraries, 349.3 MB raw. Families (raw): ceres+BLAS 97.5, GDAL 68.4,
other 64.5, codecs 48.4, ICU 41.4, Python 33.5, ASP+VW 27.0, OpenCV 18.5,
PDAL 13.7, crypto 12.8. Gone compared with the no-ISIS build: MVE,
texrecon, X11 (nothing needs `libX11` any more).

## Phase 5: layers

`slim/make_layers.sh install-slim install-vw/lib asp_deps OUT`: copies the
8 per-tile binaries, `mapproject`, `stereo_tile`, `stereo_dist`, the
`asp_*.py` modules, each distinct library of the closure once under its
SONAME (consumers whose NEEDED name differs, `libblas.so.3`,
`libcblas.so.3`, `liblapack.so.3` -> `libopenblas.so.0`, are rewritten
with `patchelf --replace-needed`, so the tree has no symlinks),
`share/gdal` (4 MB), `share/proj` (10 MB, `proj.db` 9.7 MB), `plugins/`
(ASP correlation plugins 1 MB, usgscsm 5 MB); strips everything; sets
RPATH to `$ORIGIN/../lib` / `$ORIGIN`; splits `lib/` into zips first-fit
by size.

Lambda's limit is 262,144,000 bytes = 250 MiB unzipped for the function
code plus all layers; sizes below are MiB (`du -sm`).

| tree | raw | stripped, unzipped total | lib zip |
|---|---|---|---|
| no-ISIS, not stereo-only (first run) | 345 | 252 (incl. 1 IsisPreferences, 2 mve/texrecon) | 89 |
| stereo-only + no-ISIS, real ICU data | 345 | 252.8 | 88.4 |
| stereo-only + no-ISIS, ICU stand-in | 315 | **221.2** | 76.2 |

(An earlier printout said "334 MB"/"301 MB": a counting bug, the three
BLAS symlinks were sized as full copies. The script now rewrites the
consumers' NEEDED entries with `patchelf --replace-needed` instead of
making symlinks, uses `lstat`, and reports MiB.)

With the genuine ICU data the tree is 2.8 MiB over the limit before any
function code. With the stand-in it is 221 MiB: **fits**, with 29 MiB to
spare, as 2 layers (`layer1.zip`: bin, libexec, plugins, share, 20 MiB
unzipped / 5 MiB zipped; `layer2.zip`: lib, 201 MiB unzipped / 76 MiB
zipped). The 76 MiB zip is above the 50 MB direct-upload limit, so publish
it from S3 (or split `lib/` into two zips; `make_layers.sh` splits by
unzipped size only). Zips: `~/ignore/asp-slim/layers/`.


## Phase 5 blocker found and fixed: glibc 2.39 sysroot

Unzipping the two layers under `/opt` in `public.ecr.aws/lambda/python:3.13-arm64`
(AL2023, glibc 2.34) and running `stereo_corr`:

```
/lib64/libc.so.6: version `GLIBC_2.38' not found (required by /opt/lib/libVwFileIO.so)
/lib64/libm.so.6: version `GLIBC_2.35' not found (required by /opt/lib/libVwCamera.so)
```

The `asp_deps_linux_arm_v1` toolchain ships `sysroot_linux-aarch64 2.39`
(`conda-meta/sysroot_linux-aarch64-2.39-h934ec21_6.json`; its
`sysroot/lib64/libc.so.6` is glibc 2.39). Code compiled with it binds
`strtol`/`sscanf` to the C23 wrappers `__isoc23_strtol@GLIBC_2.38`,
`__isoc23_sscanf@GLIBC_2.38` and `hypot@GLIBC_2.35`. Every ASP and VW
library we built, and the stereo binaries, need GLIBC_2.38. The conda-forge
dependency libraries (gdal, opencv, ceres, openblas, proj, ...) need only
GLIBC_2.17, so the problem is confined to what the ASP toolchain compiles.

**The stock 3.7.0 aarch64 release has the same requirement**: its
`libAspCore.so`/`libVwFileIO.so` need GLIBC_2.38 and
`libexec/constants.sh` has `BAKED_LIBC_VERSION="2.39"`. Stock ASP for
aarch64 therefore cannot run on Amazon Linux 2023 at all (nor on RHEL 9 /
Ubuntu 22.04). That is a question for upstream (added to the list).

The build image also contributed: `make_layers.sh` copied Ubuntu 24.04's
`libX11`/`libXau`/`libcrypt` (glibc 2.38) unconditionally; nothing in the
slim closure needs them. Now only libraries `closure.py` reports as missing
are added, preferring the conda prefix.

Fix: conda-forge has `sysroot_linux-aarch64` 2.17, 2.28, 2.34 and 2.39.
Rebuild VW and ASP with `--sysroot=<sysroot 2.34>` (exactly AL2023's glibc)
in the compiler and linker flags. Dependencies stay as they are.

(Added to the upstream list:)

10. The aarch64 Linux release (and `asp_deps_linux_arm_v1`) is built
    against a glibc 2.39 sysroot (`BAKED_LIBC_VERSION="2.39"`), so it needs
    GLIBC_2.38 symbols and does not start on Amazon Linux 2023, RHEL 9 or
    Ubuntu 22.04 (glibc 2.34/2.35). The x86-64 release should be checked
    too. conda-forge offers `sysroot_linux-aarch64` 2.17/2.28/2.34;
    BinaryBuilder could pin 2.28 or 2.34 as the x86 builds historically
    did with 2.17.

### Validation of the assembled stand-in tree (full test case)

`run_test.sh` with the assembled tree's `bin/` (stereo-only, no ISIS, no
PCL, ICU stand-in, 2.39-sysroot build) in the work container: mapproject
of both strips OK (9.2 s / 8.0 s), all 16 tile DEMs produced and **byte-
identical to the master build's tiles**. The run stopped only at the final
mosaic because `dem_mosaic` was not in the tree; it is now shipped (1 MB).
So the DG camera XML parses correctly through xerces-c with an ICU that has
no data, and nothing else on the tile path misses it.

### Final build: 2.34 sysroot

`sysroot_linux-aarch64-2.34-ha02d93b_3` + its dependency
`kernel-headers_linux-aarch64-5.14.0-h05a177a_3` extracted to
`/vol/sysroot234`; VW and the slim ASP rebuilt with
`--sysroot=<that>/aarch64-conda-linux-gnu/sysroot` in
`CMAKE_{C,CXX}_FLAGS` and in both linker flag sets (passing the linker
flags explicitly replaces CMake's `LDFLAGS` seeding, so `$LDFLAGS` is
repeated to keep `--as-needed`). VW `make -j6` 111 s, ASP 240 s. Highest
glibc symbol version in every ASP/VW library and binary: **GLIBC_2.34**.

Final layer set (`/vol/layers-final`, zips in `~/ignore/asp-slim/layers`),
stereo-only + no ISIS + no PCL + ICU stand-in + `dem_mosaic`:

| | unzipped | zipped |
|---|---|---|
| layer1.zip: bin (11 tools, incl. python drivers), libexec (10 .py), plugins (stereo 1 MiB, usgscsm 5), share (gdal 4, proj 10) | 21.3 MiB | 5.1 MiB |
| layer2.zip: lib, 125 files | 201.8 MiB | 75.3 MiB |
| **total** | **223.1 MiB of 250 MiB** | 80.4 MiB |

Highest glibc version required anywhere in the tree: GLIBC_2.34. No
symlinks, RPATH `$ORIGIN/../lib`; nothing from the build image.

## Summary table (per-tile closure of the 8 stereo binaries + mapproject_single)

| step | libs | raw MB (decimal) | stripped + data, MiB | notes |
|---|---|---|---|---|
| stock 3.7.0 release | 346 | 962 | (whole tarball 1.4 GB) | needs GLIBC_2.38; libX11 missing |
| pruned stock binaries (`patchelf`, Phase 2) | 268 | 722 | 520 (libs only) | DEM identical to stock (max 0.98 m edge px) |
| master source build with conda env (`--as-needed`, Phase 3) | 270 | 723 | | same closure as pruning |
| no PCL (4.1) | 263 | 713 | | DEM byte-identical to master |
| stereo-only (4.3) | 270 | 722 | | closure unchanged; build 3 min, install 63 MB |
| no ISIS (4.4) | 162 | 362 | 252 (first assembly) | DEM byte-identical to master; VTK, PCL, Qt, ISIS, X11 gone |
| stereo-only + no ISIS | 125 | 349 | 252.8 | mve/texrecon gone |
| + ICU data stand-in | 125 | 318 | **221 to 223** | 16 tile DEMs byte-identical to master |
| + rebuilt on glibc 2.34 sysroot | 125 | | **223.1** | runs on Amazon Linux 2023 |

What is left (stripped MiB, of 203 in `lib/`): GDAL stack 58, Ceres +
SuiteSparse + OpenBLAS 33, ASP + VW 20, codecs via OpenCV imgcodecs 16,
OpenCV 15, PDAL 12, crypto/curl/krb5 11, ICU without data 7, Python (via
ALE/usgscsm) 6, boost 1.

Not done: the "fetch part of the tree from S3 at cold start" design was
not needed; the result fits. If the ICU stand-in were rejected, the real
`libicudata` (33 MiB) alone would push the total to 253 MiB, and fetching
only that one file into `/tmp` at cold start (with `LD_LIBRARY_PATH`
prepended) would be the minimal fallback.

## Phase 5 result: one tile in the Lambda base image

`slim/lambda_test.sh` in `public.ecr.aws/lambda/python:3.13-arm64`
(Amazon Linux 2023, glibc 2.34, Python 3.13.18, no `time`, `cmp` or
`which`), `--memory 10g --cpus 6`, the two final zips unzipped under
`/opt`, the image's own `python3` running `/opt/bin/stereo_tile`:

| | result |
|---|---|
| unresolved libraries in `/opt/bin/*` | 0 |
| `stereo_tile --tile-index 10` (2048_2048 interior tile), 6 threads, all steps incl. point2dem | 70.7 s wall |
| container peak memory (cgroup `memory.peak`) | 1,539 MiB |
| `run-DEM.tif`, `run-PC.tif`, `run-F.tif` | byte-identical to the master build's tile |

The `mapproject` Python driver cannot run in the Lambda image: it shells
out to `which` (fixed: `shutil.which`, commit "Find tools with shutil.which
instead of the which command"), runs `gdalinfo`/`gdalbuildvrt`/
`gdal_translate` (now shipped, 590 KB), and drives its tiles through GNU
`parallel`, a Perl program the image does not have. A Lambda function
therefore calls `mapproject_single --t_projwin ...` directly, which is what
`stereo_dist` does internally; `stereo_tile` needs none of this. Final
layer set with the GDAL tools and `dem_mosaic`: 223.3 MiB unzipped
(layer1 21.5 / 5.2 MiB zipped, layer2 201.8 / 75.3 MiB zipped). Second
tile run in the image: 68.3 s wall, 1,523 MiB peak, outputs identical.

### dem_mosaic is not run-to-run reproducible

The final mosaic from the assembled tree differed from the master run's
mosaic (max 4.9 m, mean 0.002 m) although all 16 tile DEMs are
byte-identical. Re-running only the mosaic step (`stereo_dist
--entry-point 8`) on master's own tiles with master's own `dem_mosaic`
gave a mosaic differing from master's first one by up to 12.4 m (mean
0.015 m) and from the slim one by the same amount. So `dem_mosaic`'s
blending is not deterministic between runs (thread scheduling in the
weighted blend, most likely); this is independent of the slim build.
Per-tile outputs are the right comparison unit, and they match exactly.
(Added as upstream question 11.)

11. `dem_mosaic` output differs between runs on identical inputs (max 12 m
    at tile seams for a 2 km mosaic here, mean 0.015 m); the weighted
    blend appears to depend on thread scheduling. Expected?
12. `asp_system_utils.checkIfToolExists` ran `which`; replaced with
    `shutil.which` (minimal images have no `which`). The `mapproject` and
    `stereo_dist` drivers need GNU `parallel` even for single-machine runs;
    a `--processes 1`/no-parallel path would help container use.
13. `Core/FileUtils.cc` defines `isVsiPath`/`fileExists` for GDAL virtual
    paths, but `separate_images_from_cameras` and `first_is_newer` used
    `boost::filesystem` directly, so `/vsis3/` inputs were rejected and,
    once accepted, made `stereo_pprc` recompute the image statistics over
    the whole remote image instead of reading the cached stats file. Fixed
    here in two one-line commits; **to be offered upstream** (user decision
    2026-12-10).

### mapproject_single in the Lambda image

`mapproject_single --threads 6 --t_projwin ...` on the right strip in the
Lambda image: 10.3 s. Its output is not byte-identical to the master
run's `right_map.tif` because the `mapproject` driver produces that file
through a VRT and `gdal_translate`; `geodiff` between the two: max 6.1e-5
DN, mean 2.4e-11, 100% valid, i.e. identical to float precision.

### LD_LIBRARY_PATH in Lambda overrides RUNPATH

The first run in the image printed `/lib64/libjson-c.so.5: no version
information available (required by /opt/lib/libgdal.so.38)` although the
tree contains `libjson-c.so.5` and `libpcre2-8.so.0`. The Lambda runtime
exports `LD_LIBRARY_PATH` with `/lib64` and `/usr/lib64` *before*
`/opt/lib`, and the conda libraries carry `DT_RUNPATH`, which
`LD_LIBRARY_PATH` overrides. Any library present both in the image and in
the layer (json-c, pcre2, libstdc++, libgcc_s, libz, libxml2, sqlite3,
curl, crypto, ...) would be taken from the image, including a libstdc++
older than the one the layer was built with. `make_layers.sh` now sets
`DT_RPATH` (`patchelf --force-rpath`), which the loader consults before
`LD_LIBRARY_PATH`, on every binary and library in the tree.

### Final run in the Lambda image (DT_RPATH tree)

Final zips (`~/ignore/asp-slim/layers`): `layer1.zip` 5.5 MB
(sha256 6d2c4e84...), `layer2.zip` 78.9 MB (sha256 05b4377f...); 223.3 MiB
unzipped in total. In `public.ecr.aws/lambda/python:3.13-arm64`,
`--memory 10g --cpus 6`, `LD_LIBRARY_PATH` as Lambda sets it
(`/var/lang/lib:/lib64:/usr/lib64:...:/opt/lib`):

- every library of `stereo_corr` resolves from `/opt/lib` except libc,
  libm, libdl, libpthread, librt, libutil, libresolv from `/lib64`; no
  "version information" warnings; 0 unresolved
- `mapproject_single` right strip, 6 threads: 8.1 s
- `stereo_tile --tile-index 10`, 6 threads, pprc through point2dem:
  66.9 s wall; `run-DEM.tif`, `run-PC.tif`, `run-F.tif` byte-identical to
  the master build's
- container peak memory 1,883 MiB for mapproject_single + tile together
  (tile alone measured 1,523 to 1,539 MiB in the two earlier runs)

**Phase 5 check: pass.** 223 MiB of 250 MiB, 2 of 5 layers, a tile runs
in the Lambda base image with the managed Python runtime.

## Follow-up: real ICU data, usgscsm dedup, netlib BLAS/LAPACK

Request: keep the genuine ICU data (other providers' metadata may declare
table-driven encodings such as windows-1252, which the empty stand-in
cannot convert), leave `share/gdal` complete (NITF may be needed), and
find the room elsewhere.

### Breakdown of the 223.3 MiB stand-in tree (331 files)

| family | MiB | note |
|---|---|---|
| Ceres + SuiteSparse + OpenBLAS + gfortran | 32.8 | OpenBLAS alone 23.0 |
| GDAL core | 30.4 | |
| image codecs + compression | 26.3 | 20.1 via OpenCV imgcodecs (aom, SVT-AV1, rav1e, dav1d, avif, OpenEXR, JasPer, OpenJPH); JPEG-XL also via GDAL |
| GDAL vector/geo helpers | 21.6 | spatialite 7.6, GEOS 3.6, PROJ 4.4, libkml, rttopo, freexl, sqlite, expat, json-c |
| ASP libraries | 16.0 | Core 7.7, Camera 5.2, Sessions 1.4, Rig 1.3 |
| OpenCV | 15.8 | |
| PDAL + libarchive | 12.6 | |
| TLS / curl / Kerberos | 10.7 | |
| share/proj | 9.4 | proj.db 9.2 |
| VisionWorkbench | 9.0 | |
| ICU code libs + stand-in | 6.6 | |
| XML (xerces-c, libxml2, iconv) | 6.5 | |
| libpython 3.13 | 5.9 | only via ALE (usgscsm) |
| ASP binaries | 5.1 | |
| plugins/usgscsm | 4.1 | three unstripped copies of one file |
| runtime (libstdc++, libomp, tbb) | 3.8 | |
| share/gdal | 2.8 | 161 files |
| CSM / usgscsm / ALE | 1.7 | |
| other | 2.1 | |

No tests, headers, docs or static libraries are in the tree.

Dependency chains that matter (`closure.py --who`): `libopencv_imgcodecs`
is needed only by `libAspRig`, which `libAspCamera` links for
`RigConfig.h`/`TransformUtils.h`; the codec stack hangs off that one edge.
`libpdalcpp` is needed by `libAspCore` and `point2dem`. `libpython` is
needed only by `libale`. `libopenblas` is needed by VwMath, VwFileIO,
opencv_core, ceres, cholmod, spqr; VwFileIO's reference is
`openblas_set_num_threads`, opencv_core's are `cblas_[sdcz]gemm`.

### usgscsm dedup

`CsmModel::find_csm_plugins` opens exactly `plugins/usgscsm/libusgscsm.so`
by name. The conda `lib/csmplugins/` is a symlink chain to one file, and
`cp -rL` had turned it into three full unstripped copies (3 x 1.36 MiB).
`make_layers.sh` now copies that one name and strips it: 1.19 MiB. No
runtime effect.

### Real ICU data

`libicudata.so.78` is 31.6 MiB. Tree with real ICU data and the dedup,
from the glibc 2.34 builds: **252.0 MiB, does not fit** (2 MiB over).

### OpenBLAS -> netlib reference BLAS/LAPACK

conda-forge `libblas/libcblas/liblapack 3.9.0 build 16, netlib`,
linux-aarch64: 0.33 + 0.13 + 5.95 = 6.4 MiB, GLIBC_2.17, need
`libgfortran.so.5` (already in the tree). OpenBLAS: 23.0 MiB.

VisionWorkbench `FileIO/FileUtils.cc`: `init_blas()` calls
`openblas_set_num_threads(1)` ("Must use just one thread in BLAS in each
thread of our software") and is called from `create_out_dir`, i.e. by every
tool at startup. So ASP already runs BLAS single-threaded by design; it
parallelises over tiles itself. Nothing is lost by a single-threaded BLAS.

The call is a hard `extern "C"` reference, so with `BIND_NOW` every tool
needs the symbol at load time. `slim/openblas_shim.c` is a 67 KB
`libopenblas.so.0` that defines `openblas_set_num_threads` (no-op) and
`openblas_get_num_threads`, and declares the three netlib libraries as
its own NEEDED (`-Wl,--no-as-needed`). Consumers keep their NEEDED
`libopenblas.so.0`; the BLAS/LAPACK symbols resolve from the netlib
libraries through the global scope. `make_layers.sh NETLIB_DIR=...`
builds it. `ldd -r` on every binary: 0 unresolved.

Tree with real ICU data, dedup and netlib: **235.2 MiB, fits** (2 layers:
18.6 + 216.6 MiB; zipped 4.3 + 82.5 MB; 128 lib entries).

### Benchmark: OpenBLAS (A) vs netlib (B), `slim/bench_tile.sh`

Work container, 6 threads, tile 10, alternating A B A B A B, same inputs
as the Lambda test; `/usr/bin/time` wall seconds and peak RSS (KB).

| run | A mapproject | B mapproject | A tile | B tile |
|---|---|---|---|---|
| 1 | 7.35 s, 569,412 | 7.35 s, 564,740 | 65.65 s, 1,230,428 | 65.82 s, 1,227,136 |
| 2 | 7.63 s, 569,084 | 7.55 s, 564,664 | 66.53 s, 1,228,316 | 69.31 s, 1,227,080 |
| 3 | 7.48 s, 567,652 | 7.43 s, 568,312 | 65.75 s, 1,231,392 | 65.03 s, 1,230,564 |
| mean | 7.49 s | 7.44 s | 65.98 s | 66.72 s |

The difference is inside run-to-run noise (B's run 2 is the one outlier,
A and B each span about 1 s otherwise). Memory equal. Outputs: A and B
`run-DEM.tif`, `run-PC.tif`, `run-F.tif` byte-identical to the master
build's tile; A and B mapproject outputs byte-identical to each other.
So on this path LAPACK is used only for small dense problems and the two
implementations agree to the bit.

### Lambda image check of the final tree (real ICU data, netlib, dedup)

`public.ecr.aws/lambda/python:3.13-arm64`, `--memory 10g --cpus 6`,
`lambda_test.sh`: 236 MiB unzipped under /opt, 0 unresolved libraries;
`mapproject_single` 8.0 s; `stereo_tile 10` 65.4 s with DEM, PC and F
byte-identical to the master build; container peak 1,813 MiB.

Final zips (`~/ignore/asp-slim/layers`, the stand-in zips moved to
`layers-icustub`): `layer1.zip` 4549371 bytes (sha256 557e2637...), `layer2.zip`
86486918 bytes (sha256 fcee7ab9...); **235.2 MiB unzipped, 2 of 5 layers.**
Not done, by request: `share/gdal` prune (NITF may be needed). Open
option: the AspRig split (about 18 MiB more).

## Probe: tile inputs over GDAL virtual paths (for a Lambda design without EFS)

Question: can `stereo_tile` read the two mapprojected images and the DEM
from S3 through GDAL's `/vsis3/` instead of a shared filesystem? Tested with
`/vsicurl/http://127.0.0.1:8008/...` against a Range-capable HTTP server
(`RangeHTTPServer`; Python's `http.server` has no Range support and GDAL
refuses it) in the work container, netlib tree, tile 10, 6 threads.

- `mapproject_single` with the DEM and the raw image as `/vsicurl/` URLs:
  works unchanged. 7.8 s (7.4 s local), output pixel checksum identical to
  the local run; only the recorded input paths in the metadata differ.
- `stereo_tile` with `/vsicurl/` images: "Cannot find the file".
  `asp::separate_images_from_cameras` (`Core/FileUtils.cc`) used
  `fs::exists`, although the same file already defines `isVsiPath` and
  `fileExists` (via `VSIStatExL`). One-line fix: use `fileExists`.
  Commit "Accept GDAL virtual paths when checking that stereo inputs exist".
- With that, the tile runs and DEM, PC and F are byte-identical to master
  (66.8 s vs 63.5 s local, same memory), but it fetched 145 MB, the whole
  of both 72 MB images. Per step (loopback bytes): pprc 145.2 MB, corr 0.2,
  blend/rfne/fltr/tri/point2dem 0.1 each. Cause: `first_is_newer` (same
  file) used `boost::filesystem` for the stats-file freshness check, which
  reports a URL as absent, so `stereo_pprc` recomputed the image statistics
  over the full images ("Computing statistics for /vsicurl/...") instead of
  reading the symlinked stats. Fix: `fileModTime` helper using `VSIStatL`,
  `first_is_newer` uses `fileExists`/`fileModTime`. Commit "Use GDAL
  virtual stat in the stats-file freshness check".
- Final: full tile over `/vsicurl/`, 63.3 s, **27.5 MB fetched** for a
  1024 px tile with 256 px padding (18 MB uncompressed window; the images
  are 256x256-tiled LZW GeoTIFFs), stats read from file, DEM/PC/F
  byte-identical to master.
- Not an issue in production: giving `--dem` as a URL while the mapprojected
  images record a local DEM path trips "The DEM used for map projection is
  different from the one provided currently"; the same DEM string in both
  steps avoids it, or `--accept-provided-mapproj-dem` (stereo_tile forwards
  unknown options to the stereo tools).

Consequence: per-tile reads are windowed, so tiles can read their inputs
directly from S3 and the shared state is 12 floats plus one tile-list
line. EFS is not needed for the tile step.
