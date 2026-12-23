"""Delete an origin branch at its expected commit. Save the commit first when origin main does not contain it."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))

from scripts.lib import origin_deletion
from scripts.worktree import worktree_records, worktrees


class Arguments(argparse.Namespace):
    repository: Path = Path()
    destination: str = ""
    ref: str = ""
    expected: str = ""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("repository", type=Path)
    _ = parser.add_argument("destination")
    _ = parser.add_argument("ref")
    _ = parser.add_argument("expected")
    args = parser.parse_args(namespace=Arguments())
    try:
        url = worktrees.git(args.repository, "remote", "get-url", "--push", args.destination).stdout.removesuffix("\n")
        saved = worktrees.save_tips_off_main(args.repository, args.ref.removeprefix("refs/heads/"), (args.expected,), url)
    except (OSError, worktree_records.Refused) as error:
        print(f"Kept origin ref {args.ref}: its commit is not saved: {error}", file=sys.stderr)
        return 1
    result = origin_deletion.delete(args.repository, args.destination, args.ref, args.expected)
    if isinstance(result, origin_deletion.Kept):
        failed = result.cause is origin_deletion.RetentionCause.GIT_FAILURE
        print(f"Kept origin ref {args.ref}: {result.reason}", file=sys.stderr if failed else sys.stdout)
        return int(failed)
    if isinstance(result, origin_deletion.Deleted):
        print(f"Deleted origin ref {args.ref}.{saved}")
    else:
        print(f"Origin ref {args.ref} is absent.{saved}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
