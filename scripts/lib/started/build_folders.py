#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Start the program of the same name from its bytecode.

Python compiles the source of the script that it starts each time, but it loads an imported module from bytecode.
This file has the program's name, so the command line and the usage text stay the same.
"""
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import sys

from scripts.lib.build_folders import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
