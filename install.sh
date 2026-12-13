#!/bin/sh
# Resolution - Install (Linux / macOS)
#   Usage: sh install.sh [--data-root DIR] [--portable] [--no-venv]
#   All logic lives in packaging/resolution_env.py (shared by all platforms).
_SELF=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
. "$_SELF/packaging/_bootstrap.sh"
rslv_run_root setup "$_SELF" "$@"
