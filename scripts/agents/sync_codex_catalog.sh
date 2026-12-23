#!/usr/bin/env bash
dir="$(dirname "$0")"
exec "$dir/../lib/py" "$dir/sync_codex_catalog.py" "$0" "$@"
