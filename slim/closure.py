#!/usr/bin/env python3
"""Transitive DT_NEEDED closure of ELF files, resolved against given lib dirs.

usage: closure.py [--libdir DIR]... [--family] [--who LIB] [--list] FILE...

Prints the number of libraries in the closure and their total size. With
--family, groups the sizes by a coarse library family. With --who LIB, prints
which members of the closure declare LIB as a direct dependency. With --list,
prints every member with its size. Libraries not found in any lib dir are
reported as missing (the system libc family is expected to be missing).
"""
import argparse, os, re, subprocess, sys
from collections import defaultdict

SYSTEM = {'libc.so.6', 'libm.so.6', 'libdl.so.2', 'libpthread.so.0', 'librt.so.1',
          'ld-linux-aarch64.so.1', 'libutil.so.1', 'libresolv.so.2', 'libgcc_s.so.1'}

FAMILIES = [
    ('vtk', r'^libvtk'), ('pcl', r'^libpcl_'), ('codecs', r'^lib(av|sw|x26|vpx|aom|dav1d|opus|vorbis|theora|mp3lame|SvtAv1|rav1e|openh264|xvid|opencore|vo-amr|speex|gsm|ogg|snappy|zvbi|ass|srt|bluray|openjp|rsvg|harfbuzz|freetype|fontconfig|fribidi|pixman|cairo|pango|gdk|glib|gobject|gio|gmodule|gthread|soxr|mpg123|FLAC|sndfile|vmaf|xml2|lcms|webp)'),
    ('icu', r'^libicu'), ('qt', r'^libQt6|^libqwt'), ('opencv', r'^libopencv'),
    ('gdal', r'^libgdal|^libproj|^libgeotiff|^libgeos|^libtiledb|^libnetcdf|^libhdf|^libkea|^libpoppler|^libxerces|^libspatialite|^libsqlite|^libpq|^libcurl|^libarrow|^libparquet|^libaws|^libs2n|^libblosc|^libarchive|^libzstd|^liblz4|^libodbc|^libexpat|^libopenjp2|^libpng|^libjpeg|^libtiff|^libz\.|^libwebp|^libdeflate|^liblerc|^libgif|^libjson-c|^libminizip|^libqhull|^libfreexl|^libxml2|^libcfitsio|^libgeos'),
    ('python', r'^libpython'), ('isis', r'^libisis|^libcspice|^libSpiceQL|^libale|^libembree|^libarmadillo|^libprotobuf|^libnanoflann|^libbullet|^libhighfive'),
    ('openvino', r'^libopenvino|^libtbb|^libopencl|^libOpenCL'), ('boost', r'^libboost'),
    ('ceres', r'^libceres|^libglog|^libgflags|^libsuitesparse|^libcholmod|^libspqr|^libcxsparse|^libamd|^libcamd|^libccolamd|^libcolamd|^libmetis|^libopenblas|^libblas|^liblapack|^libgfortran|^libgomp'),
    ('pdal', r'^libpdal|^liblaszip|^libe57'), ('asp', r'^libAsp|^libVw|^libvw'),
    ('x11', r'^libX|^libxcb|^libICE|^libSM|^libGL|^libEGL|^libdrm|^libgbm|^libwayland|^libxkb'),
    ('crypto', r'^libssl|^libcrypto|^libgnutls|^libnettle|^libhogweed|^libgmp|^libp11|^libtasn|^libidn|^libunistring|^libffi|^libkrb|^libgss|^libk5|^libcom_err|^libsasl|^libldap|^liblber|^libnghttp|^libssh|^libbrotli|^libpsl|^libkeyutils'),
]

def family(name):
    for fam, pat in FAMILIES:
        if re.search(pat, name):
            return fam
    return 'other'

def needed(path):
    out = subprocess.run(['readelf', '-d', path], capture_output=True, text=True).stdout
    return re.findall(r'\(NEEDED\)\s+Shared library: \[([^\]]+)\]', out)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--libdir', action='append', default=[])
    ap.add_argument('--family', action='store_true')
    ap.add_argument('--who', action='append', default=[])
    ap.add_argument('--list', action='store_true')
    ap.add_argument('files', nargs='+')
    a = ap.parse_args()
    index = {}
    for d in a.libdir:
        for f in sorted(os.listdir(d)):
            p = os.path.join(d, f)
            if os.path.isfile(p) and '.so' in f and f not in index:
                index[f] = p
    closure, missing, rev = {}, set(), defaultdict(set)
    stack = list(a.files)
    seen_roots = set(os.path.basename(f) for f in a.files)
    while stack:
        p = stack.pop()
        for n in needed(p):
            rev[n].add(os.path.basename(p))
            if n in closure or n in seen_roots:
                continue
            if n in index:
                closure[n] = index[n]
                stack.append(index[n])
            elif n not in SYSTEM:
                missing.add(n)
    sizes = {n: os.stat(os.path.realpath(p)).st_size for n, p in closure.items()}
    # Count each real file once (symlink chains like .so.1 -> .so.1.2.3).
    real = {}
    for n, p in closure.items():
        real[os.path.realpath(p)] = sizes[n]
    total = sum(real.values())
    print(f'closure: {len(real)} libraries, {total/1e6:.1f} MB')
    if missing:
        print('missing:', ' '.join(sorted(missing)))
    if a.family:
        fam = defaultdict(int); cnt = defaultdict(int)
        for n, p in closure.items():
            fam[family(n)] += sizes[n]; cnt[family(n)] += 1
        for k, v in sorted(fam.items(), key=lambda kv: -kv[1]):
            print(f'  {k:10s} {v/1e6:8.1f} MB  {cnt[k]:4d} libs')
    if a.list:
        for n, s in sorted(sizes.items(), key=lambda kv: -kv[1]):
            print(f'  {s/1e6:8.2f} MB  {n}')
    for w in a.who:
        print(f'{w} is needed by: ' + ' '.join(sorted(rev.get(w, []))))

if __name__ == '__main__':
    main()
