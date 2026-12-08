#!/bin/sh
set -e
DATA_DIR="${MUSE2API_DATA_DIR:-/app/data}"
mkdir -p "$DATA_DIR"
chown -R muse:muse "$DATA_DIR"
exec gosu muse "$@"
