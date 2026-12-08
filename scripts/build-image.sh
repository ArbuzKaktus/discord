#!/bin/sh
set -eu

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
exec docker build --platform linux/arm64 --tag phys-radio-build:trixie "$project_dir"
