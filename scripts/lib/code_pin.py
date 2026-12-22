"""Keep a long run on the code version it started with when a promotion moves its own checkout.

A promotion fast-forwards the checkout that the run imports from. Without a pin, a module that the run imports
after the promotion comes from the new tree, while the modules imported before it stay old in memory.
"""

from __future__ import annotations

import subprocess
import sys
from importlib.abc import Loader, MetaPathFinder
from importlib.machinery import ModuleSpec
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, override

if TYPE_CHECKING:
    from collections.abc import Sequence

PACKAGE = "scripts"
CODE_ROOT = Path(__file__).resolve().parents[2]


class _PinnedLoader(Loader):
    """Run module source read from the pinned commit, with the module's real path as its origin."""

    def __init__(self, source: bytes, origin: Path) -> None:
        self.source: bytes = source
        self.origin: Path = origin

    @override
    def create_module(self, spec: ModuleSpec) -> ModuleType | None:
        return None

    @override
    def exec_module(self, module: ModuleType) -> None:
        exec(compile(self.source, str(self.origin), "exec", dont_inherit=True), module.__dict__)


class PinnedCode(MetaPathFinder):
    """Find each module of the package in one commit of the checkout, not in its working tree."""

    def __init__(self, root: Path, commit: str, package: str) -> None:
        self.root: Path = root
        self.commit: str = commit
        self.package: str = package

    def _blob(self, path: str) -> bytes | None:
        shown = subprocess.run(["git", "-C", str(self.root), "cat-file", "blob", f"{self.commit}:{path}"],
                               capture_output=True, check=False)
        return shown.stdout if shown.returncode == 0 else None

    @override
    def find_spec(self, fullname: str, path: Sequence[str] | None, target: ModuleType | None = None) -> ModuleSpec | None:
        if fullname != self.package and not fullname.startswith(self.package + "."):
            return None
        relative = "/".join(fullname.split("."))
        source = self._blob(relative + ".py")
        if source is None:
            # A namespace package has no file; the path finder makes it, and this finder loads its modules.
            return None
        origin = self.root / (relative + ".py")
        spec = ModuleSpec(fullname, _PinnedLoader(source, origin), origin=str(origin))
        spec.has_location = True
        return spec


def pin_before_move(checkout: Path) -> PinnedCode | None:
    """Pin the running code before a promotion moves the checkout that it imports from."""
    if checkout.resolve() != CODE_ROOT.resolve():
        return None
    return pin_code()


def pin_code() -> PinnedCode | None:
    """Pin later imports of the package one time: a second call keeps the first pin."""
    return next((finder for finder in sys.meta_path if isinstance(finder, PinnedCode)), None) or pin_running_code()


def pin_running_code() -> PinnedCode | None:
    """Pin later imports of the package to the commit of its clean checkout.

    A checkout with local changes under the package keeps reading its working tree, because no commit holds the code
    that the run already imported.
    """
    root, package = CODE_ROOT, PACKAGE
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
                          capture_output=True, text=True, check=False)
    changed = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no", "--", package],
                             capture_output=True, text=True, check=False)
    if head.returncode or changed.returncode or changed.stdout.strip():
        print(f"code pin: off, {root} has no clean commit for {package}", file=sys.stderr, flush=True)
        return None
    pin = PinnedCode(root, head.stdout.strip(), package)
    sys.meta_path.insert(0, pin)
    return pin
