#!/bin/sh
# Build the Go image phash helper into ../../bin/ for Linux and Windows (amd64).
# Needs any Go 1.21 or newer: the go command downloads the pinned toolchain itself.
#
#   sh tools/imagephash/build.sh            # both
#   sh tools/imagephash/build.sh linux      # just one: linux, windows, linux-arm64
#
# GO_TOOLCHAIN overrides the pinned Go version. Use the version your Stash release
# was built with (its docker/compiler/Dockerfile); v0.32.0 used go1.25.9.
set -e
cd "$(dirname "$0")"
export GOTOOLCHAIN="${GO_TOOLCHAIN:-go1.25.9}"
export CGO_ENABLED=0
out=../../bin
build() {
    echo "Building $out/$3 ($1/$2, $GOTOOLCHAIN)"
    GOOS=$1 GOARCH=$2 go build -trimpath -ldflags "-s -w" -o "$out/$3" .
}
targets="${1:-linux windows}"
for t in $targets; do
    case $t in
        linux)       build linux amd64 imagephash-linux ;;
        windows)     build windows amd64 imagephash-windows.exe ;;
        linux-arm64) build linux arm64 imagephash-linux-arm64 ;;
        *) echo "unknown target $t (linux, windows, linux-arm64)"; exit 2 ;;
    esac
done
