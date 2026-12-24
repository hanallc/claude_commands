"""Mark or clear one open AWS launch problem."""
from __future__ import annotations

import argparse
import re
import sys
import time
from typing import cast

from scripts.aws_target import launch_watch
from scripts.lib.file_lock import exclusive


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    mark = commands.add_parser("mark")
    _ = mark.add_argument("key")
    flags = mark.add_mutually_exclusive_group(required=True)
    _ = flags.add_argument("--bug")
    _ = flags.add_argument("--duplicate")
    clear = commands.add_parser("clear")
    _ = clear.add_argument("key")
    args = parser.parse_args(arguments)
    key = cast(str, args.key)
    marking: launch_watch.Mark | None = None
    if cast(str, args.command) == "mark":
        bug, duplicate = cast(str | None, args.bug), cast(str | None, args.duplicate)
        item = bug if bug is not None else duplicate
        if item is None or re.fullmatch(r"L[0-9]+", item) is None:
            parser.error("use an item number of the form L<N>")
        marking = {"kind": "bug" if bug is not None else "duplicate", "item": item}

    directory = launch_watch.state_directory()
    try:
        if directory.is_dir():
            with exclusive(directory / launch_watch.PROBLEMS_LOCK):
                state = launch_watch.read_state(directory)
                matches = [full for full in state["causes"] if key and full.startswith(key)]
                if len(matches) > 1:
                    print(f"AWS launch problems: more than one cause starts with {key}", file=sys.stderr)
                    return 1
                if matches:
                    key, = matches
                    if marking is None:
                        cause = state["causes"][key]
                        state.setdefault("cleared", {})[key] = max(time.time(), cause["last_at"])
                        del state["causes"][key]
                    else:
                        state["causes"][key]["mark"] = marking
                    launch_watch.save_state(directory, state)
                    if marking is None:
                        launch_watch.record_active(state)
                    return 0
    except (OSError, ValueError) as error:
        print(f"AWS launch problems: {error}", file=sys.stderr)
        return 1
    print(f"AWS launch problems: no open cause with key {key}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
