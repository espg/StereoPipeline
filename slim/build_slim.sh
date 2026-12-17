#!/bin/bash
# Rebuild the slim ASP tree and the Lambda layer zips from scratch, inside
# the linux/arm64 work container (see Containerfile). Everything heavy goes
# in $VOL (a native filesystem: a podman volume, not a macOS bind mount, see
# NOTES.md). Downloads about 1.9 GB of dependency tarballs into $WORK.
#
# usage: [VOL=/vol] [WORK=/work] [SRC=/src] build_slim.sh
#   VOL   deps, sources, build trees, installs, layer output
#   WORK  tarball cache (kept between runs)
#   SRC   this StereoPipeline checkout (branch slim-build)
set -euo pipefail
VOL=${VOL:-/vol}; WORK=${WORK:-/work}; SRC=${SRC:-/src}
JOBS=${JOBS:-6}
DEPS_URL=https://github.com/NeoGeographyToolkit/BinaryBuilder/releases/download/asp_deps_linux_arm_v1
VW_REPO=https://github.com/visionworkbench/visionworkbench.git
HERE=$(cd "$(dirname "$0")" && pwd)

step() { echo; echo "##### $*"; }

step "dependencies"
mkdir -p "$WORK/deps" "$VOL/deps"
for t in asp_deps_p1.tar.gz python_isis10.tar.gz; do
  [ -s "$WORK/deps/$t" ] || curl -sSL -o "$WORK/deps/$t" "$DEPS_URL/$t"
done
if [ ! -x "$VOL/deps/asp_deps/bin/cmake" ]; then
  mkdir -p "$VOL/deps/asp_deps" "$VOL/deps/python_isis10"
  tar xzf "$WORK/deps/asp_deps_p1.tar.gz" -C "$VOL/deps/asp_deps" 2>/dev/null || true
  tar xzf "$WORK/deps/python_isis10.tar.gz" -C "$VOL/deps/python_isis10" 2>/dev/null || true
  # conda-unpack has a bare "python" shebang; the asp_deps env has none.
  PATH="$VOL/deps/python_isis10/bin:$PATH" python "$VOL/deps/asp_deps/bin/conda-unpack"
  PATH="$VOL/deps/python_isis10/bin:$PATH" python "$VOL/deps/python_isis10/bin/conda-unpack"
fi
export CONDA_PREFIX="$VOL/deps/asp_deps"; export PATH="$CONDA_PREFIX/bin:$PATH"
# Sets CC/CXX to the conda compilers and LDFLAGS (which carries --as-needed).
# The activation scripts test variables that may be unset (PDAL_DRIVER_PATH),
# which set -u would turn into a fatal error, so relax it around the loop.
set +u
for f in "$CONDA_PREFIX"/etc/conda/activate.d/*.sh; do . "$f" > /dev/null 2>&1 || true; done
set -u
echo "CC=$CC"
# The conda curl has a CA bundle path from its build machine baked in; point
# it at the container's bundle, as the Lambda handler does for GDAL.
[ -s /etc/ssl/certs/ca-certificates.crt ] && export CURL_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt

step "glibc 2.34 sysroot (Amazon Linux 2023)"
# The asp_deps toolchain carries a glibc 2.39 sysroot; code built with it
# needs GLIBC_2.38 symbols that AL2023 (2.34) lacks. Compile and link
# against conda-forge's 2.34 sysroot instead; the dependencies themselves
# need only glibc 2.17.
SYSROOT_PKG=sysroot_linux-aarch64-2.34-ha02d93b_3.conda
[ -s "$WORK/deps/$SYSROOT_PKG" ] || curl -sSL -o "$WORK/deps/$SYSROOT_PKG" "https://conda.anaconda.org/conda-forge/noarch/$SYSROOT_PKG"
# The sysroot package depends on kernel-headers_linux-aarch64 (linux/*.h).
KH_PKG=kernel-headers_linux-aarch64-5.14.0-h05a177a_3.conda
[ -s "$WORK/deps/$KH_PKG" ] || curl -sSL -o "$WORK/deps/$KH_PKG" "https://conda.anaconda.org/conda-forge/noarch/$KH_PKG"
if [ ! -e "$VOL/sysroot234/aarch64-conda-linux-gnu/sysroot/usr/include/linux/errno.h" ]; then
  mkdir -p "$VOL/sysroot234" && cd "$VOL/sysroot234"
  for p in "$SYSROOT_PKG" "$KH_PKG"; do
    unzip -qo "$WORK/deps/$p" -d pkg && tar --use-compress-program=unzstd -xf pkg/pkg-*.tar.zst && rm -rf pkg
  done
fi
SR="--sysroot=$VOL/sysroot234/aarch64-conda-linux-gnu/sysroot"
# Passing the linker flags explicitly replaces CMake's LDFLAGS seeding, so
# repeat $LDFLAGS (it carries -Wl,--as-needed).
FLAGS=(-DCMAKE_C_FLAGS="$SR" -DCMAKE_CXX_FLAGS="$SR" -DCMAKE_EXE_LINKER_FLAGS="$LDFLAGS $SR" -DCMAKE_SHARED_LINKER_FLAGS="$LDFLAGS $SR")

step "VisionWorkbench"
mkdir -p "$VOL/src" "$VOL/build/vw"
# ASP master tracks VisionWorkbench master; an old clone fails to compile
# (vw/BundleAdjustment/Tracks.h is needed since the rig tracks commit).
if [ -d "$VOL/src/visionworkbench" ]; then
  git -C "$VOL/src/visionworkbench" pull -q --ff-only
else
  git clone -q "$VW_REPO" "$VOL/src/visionworkbench"
fi
echo "VisionWorkbench $(git -C "$VOL/src/visionworkbench" log -1 --format='%h %ad' --date=short)"
# Always configure a fresh tree: a tree first configured without the sysroot
# recorded $CONDA_PREFIX/include as an implicit compiler path and CMake then
# omits it, so boost headers go missing once --sysroot is in effect.
rm -rf "$VOL/build/vw"; mkdir -p "$VOL/build/vw"; cd "$VOL/build/vw"
cmake "$VOL/src/visionworkbench" -DASP_DEPS_DIR="$CONDA_PREFIX" -DCMAKE_INSTALL_PREFIX="$VOL/install-vw" "${FLAGS[@]}" > cmake.log
make -j"$JOBS" > make.log 2>&1 || { echo "VisionWorkbench build failed:"; grep -E "error|Error" make.log | head -20; exit 1; }
make install > install.log

step "StereoPipeline: stereo-only, no ISIS, no PCL"
rm -rf "$VOL/build/asp-slim"; mkdir -p "$VOL/build/asp-slim"; cd "$VOL/build/asp-slim"
# VW gets its own prefix: an ASP install in the same prefix would shadow the
# generated asp_config.h through VISIONWORKBENCH_INSTALL_DIR/include.
cmake "$SRC" -DASP_DEPS_DIR="$CONDA_PREFIX" -DCMAKE_INSTALL_PREFIX="$VOL/install-slim" \
      -DVISIONWORKBENCH_INSTALL_DIR="$VOL/install-vw" -DASP_STEREO_ONLY=ON -DUSE_ISIS=OFF "${FLAGS[@]}" > cmake.log
make -j"$JOBS" > make.log 2>&1 || { echo "StereoPipeline build failed:"; grep -E "error|Error" make.log | head -20; exit 1; }
make install > install.log
# Binaries look for share/gdal and share/proj next to bin/ (Core/EnvUtils.cc).
mkdir -p "$VOL/install-slim/share"
for d in gdal proj; do [ -e "$VOL/install-slim/share/$d" ] || ln -s "$CONDA_PREFIX/share/$d" "$VOL/install-slim/share/$d"; done
ISISROOT= "$VOL/install-slim/bin/stereo_corr" --version | head -1

step "ICU data stand-in"
mkdir -p "$VOL/icustub"
ICU_MAJOR=$(ls "$CONDA_PREFIX"/lib/libicudata.so.?? | sed -E 's/.*\.so\.//' | head -1)
"$CC" -O2 -shared -fPIC -DICU_MAJOR="$ICU_MAJOR" -Wl,-soname,libicudata.so."$ICU_MAJOR" \
      -o "$VOL/icustub/libicudata.so.$ICU_MAJOR" "$HERE/icudata_stub.c"

step "netlib BLAS/LAPACK"
# Reference BLAS/LAPACK (6.4 MiB) instead of OpenBLAS (23 MiB); every ASP tool
# runs BLAS single-threaded anyway (VW init_blas), see NOTES.md.
mkdir -p "$VOL/netlib"
for p in libblas-3.9.0-16_h0656d3e_netlib.conda libcblas-3.9.0-16_h9d0cc24_netlib.conda liblapack-3.9.0-16_hf8808b6_netlib.conda; do
  [ -s "$WORK/deps/$p" ] || curl -sSL -o "$WORK/deps/$p" "https://conda.anaconda.org/conda-forge/linux-aarch64/$p"
  (cd "$VOL/netlib" && unzip -qo "$WORK/deps/$p" -d pkg && tar --use-compress-program=unzstd -xf pkg/pkg-*.tar.zst && rm -rf pkg)
done

step "layers"
mkdir -p "$VOL/layers"
# Defaults: real ICU data, netlib BLAS/LAPACK. USE_ICU_STUB=1 swaps in the
# 70 KB ICU stand-in; USE_OPENBLAS=1 keeps OpenBLAS (then the tree is over
# the limit with real ICU data).
[ "${USE_ICU_STUB:-0}" = 1 ] && export ICU_STUB="$VOL/icustub/libicudata.so.$ICU_MAJOR"
[ "${USE_OPENBLAS:-0}" = 1 ] || export NETLIB_DIR="$VOL/netlib"
CC="$CC $SR" "$HERE/make_layers.sh" "$VOL/install-slim" "$VOL/install-vw/lib" "$CONDA_PREFIX" "$VOL/layers" 5
mkdir -p "$WORK/layers" && cp "$VOL"/layers/layer*.zip "$WORK/layers/"
(cd "$WORK/layers" && sha256sum layer*.zip > sha256.txt)
echo "layer zips in $WORK/layers"
