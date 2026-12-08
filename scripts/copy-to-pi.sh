#!/bin/sh
set -eu

if [ "$#" -ne 1 ]; then
    echo "Usage: $0 user@raspberry-pi" >&2
    exit 2
fi

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
bundle_dir="$project_dir/build/arm64/bundle"
host=$1

if [ ! -x "$bundle_dir/radio-link" ] || [ ! -x "$bundle_dir/gettingstarted" ] || [ ! -f "$bundle_dir/librf24.so.1" ]; then
    echo "Run scripts/build.sh first." >&2
    exit 1
fi

ssh -- "$host" 'mkdir -p "$HOME/phys-radio/backend"'
scp -- "$bundle_dir/gettingstarted" "$bundle_dir/radio-link" "$bundle_dir/librf24.so.1" "$host:phys-radio/"
scp -- "$project_dir/backend/server.py" "$project_dir/backend/pipeline.py" "$host:phys-radio/backend/"
exec scp -r -- "$project_dir/frontend" "$host:phys-radio/"
