#!/bin/sh
# Build the private FFmpeg and FFprobe used by the native fnOS package.
set -eu

if [ "$#" -ne 3 ] || [ "$(getconf GNU_LIBC_VERSION)" != 'glibc 2.36' ] || [ "$(uname -m)" != x86_64 ]; then
    echo 'Usage on Debian 12 x86_64: build-fnos-ffmpeg.sh INPUT_DIR OUTPUT_DIR JOBS' >&2
    exit 1
fi
inputs=$1
output=$2
jobs=$3
build=$(mktemp -d "$output/media-build.XXXXXXXX")
export LC_ALL=C TZ=UTC SOURCE_DATE_EPOCH=1700000000

dpkg-deb -x "$inputs/nasm_2.16.01-1_amd64.deb" "$build/nasm"
export PATH="$build/nasm/usr/bin:/usr/bin:/bin"
mkdir "$build/x264" "$build/ffmpeg"
tar -xf "$inputs/x264_0.164.3095+gitbaee400.orig.tar.gz" -C "$build/x264" --strip-components=1
tar -xf "$inputs/ffmpeg_5.1.9.orig.tar.xz" -C "$build/ffmpeg" --strip-components=1

cd "$build/x264"
./configure --prefix="$build/x264-out" --enable-static --disable-cli
make -j "$jobs"
make install-lib-static
export PKG_CONFIG_PATH="$build/x264-out/lib/pkgconfig"

cd "$build/ffmpeg"
./configure --disable-autodetect --enable-gpl --enable-libx264 --pkg-config-flags=--static \
    --disable-doc --disable-ffplay --disable-debug --disable-shared --enable-static \
    --disable-network --disable-devices
make -j "$jobs" ffmpeg ffprobe
install -m 755 ffmpeg ffprobe "$output"
install -m 644 COPYING.GPLv2 "$output/FFmpeg-COPYING"
install -m 644 "$build/x264/COPYING" "$output/x264-COPYING"
