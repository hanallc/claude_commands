"""Read the action count and render the status line in one process."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import sys
from scripts.statusline import assignment


def main() -> None:
    mode = (assignment.FooterMode.REMOTE_REFRESH if sys.argv.pop(1) == "--for-you-console"
            else assignment.FooterMode.LOCAL_REFRESH)
    assignment.render_status(mode=mode)


if __name__ == "__main__":
    main()
