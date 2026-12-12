#!/bin/bash
# Host-only parser regression. Accept a pristine FFmpeg source tree or the CE archive.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
source_path=${1:-"$here/../../../../sources/ffmpeg/ffmpeg-8.1.4.tar.xz"}
source_path=$(realpath "$source_path")
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
if [[ -d "$source_path" ]]; then
  cp -R "$source_path"/. .
else
  tar -xf "$source_path" --strip-components=1
fi
patch -p1 --fuzz=0 < "$here/../patches/0011-truehd-initial-major-sync-timestamp.patch"
./configure --disable-all --disable-autodetect --disable-x86asm --disable-doc \
  --disable-debug --enable-avcodec --enable-parser=mlp >/dev/null
make -s -j"${JOBS:-4}" libavcodec/libavcodec.a libavutil/libavutil.a
"${CC:-cc}" -I. "$here/truehd-seek.c" libavcodec/libavcodec.a libavutil/libavutil.a -lm -pthread -o test
./test
