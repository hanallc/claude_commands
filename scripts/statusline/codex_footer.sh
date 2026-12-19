#!/bin/sh
# Keep only the shell between MCP requests. Use the launcher's Python when available.
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)
python=${1:-python3}
while IFS= read -r request || [ -n "$request" ]; do
    printf '%s\n' "$request" | "$python" -I -B -S -c '
import sys
sys.path.insert(0, sys.argv[1])
from scripts.statusline.codex_footer import main
main()
' "$root"
    unset request
done
