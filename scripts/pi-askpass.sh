#!/bin/sh
set -eu

case "${1-}" in
    *"assword:"*|*"assword for "*)
        project_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
        exec cat "$project_dir/.secrets/pi-ssh-password"
        ;;
    *) exit 1 ;;
esac
