#!/bin/sh
# Resolution - Uninstall (Linux / macOS)
#   Usage: sh uninstall.sh [--yes]
#   All logic lives in packaging/resolution_env.py (shared by all platforms).
_SELF=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
. "$_SELF/packaging/_bootstrap.sh"
rslv_run_root uninstall "$_SELF" "$@"
