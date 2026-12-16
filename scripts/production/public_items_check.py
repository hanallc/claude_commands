"""Print the new public items a staged merge would need Nate's approval for."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.lib import public_items  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--repo", required=True, type=Path)
    _ = parser.add_argument("--base", required=True, help="the fetched origin/main commit")
    _ = parser.add_argument("--commit", required=True, help="the staged commit")
    namespace = parser.parse_args()
    repo = cast(Path, namespace.repo)
    base = cast(str, namespace.base)
    commit = cast(str, namespace.commit)

    def git(*arguments: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *arguments], check=True,
                              capture_output=True, text=True).stdout

    def blobs(identities: set[str]) -> dict[str, bytes]:
        return public_items.read_blobs(repo, identities, timeout=120, environment=dict(os.environ))

    result = public_items.check(git, blobs, public_items.MAIN_REF, base, commit)
    if isinstance(result, public_items.WaitingPromotion):
        for item in result.items:
            print(f"{item.name.crate} {item.file} {item.name.declaration.text()}")
        print(f"PUBLIC_ITEMS_WAITING {len(result.items)}")
        return 1
    print("PUBLIC_ITEMS_WAITING 0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
