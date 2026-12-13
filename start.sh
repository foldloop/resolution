#!/bin/sh
# Resolution - Start Web Admin (Linux / macOS)
#   Usage: sh start.sh [--port 8765] [--open]
#   All logic lives in packaging/resolution_env.py (shared by all platforms).
_SELF=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
. "$_SELF/packaging/_bootstrap.sh"
rslv_run_root start "$_SELF" "$@"
