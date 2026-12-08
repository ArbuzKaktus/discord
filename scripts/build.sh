#!/bin/sh
set -eu

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
"$project_dir/scripts/build-image.sh"

exec docker run --rm --platform linux/arm64 \
    --user "$(id -u):$(id -g)" \
    --mount "type=bind,source=$project_dir,target=/workspace" \
    phys-radio-build:trixie sh -ec '
        cmake -S . -B build/arm64 -DCMAKE_BUILD_TYPE=Release
        cmake --build build/arm64 --parallel
        cmake --install build/arm64 --prefix /workspace/build/arm64/bundle
    '
