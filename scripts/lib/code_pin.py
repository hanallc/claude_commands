"""Keep a long run on the code version it started with when a promotion moves its own checkout.

A promotion fast-forwards the checkout that the run imports from. Without a pin, a module that the run imports
after the promotion comes from the new tree, while the modules imported before it stay old in memory.

A long run imports this module first, so it loads only the standard library.
"""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from importlib.abc import Loader, MetaPathFinder
from importlib.machinery import ModuleSpec
from pathlib import Path
from types import ModuleType, TracebackType
from typing import TYPE_CHECKING, NamedTuple, override

if TYPE_CHECKING:
    from collections.abc import Sequence

PACKAGE = "scripts"
CODE_ROOT = Path(__file__).resolve().parents[2]
# How many times one command starts again because its checkout moved during the start.
NEW_START_LIMIT = 3
# The next start reads its count here. record_run_start() removes the variable, so no child process gets it.
NEW_STARTS_ENV = "CODE_PIN_NEW_STARTS"


class CodeMoved(Exception):
    """The checkout moved during each permitted start, so the run stopped before it did any work."""


class RunStart(NamedTuple):
    """The command of a run, the commit of its first imports, and how many times it already started again."""

    command: str
    failed_status: int
    commit: str
    new_starts: int


# Empty in a process that did not call record_run_start().
_run_start: list[RunStart] = []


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


@contextmanager
def hold_checkout_code(mode: int) -> Generator[int]:
    """Use the lock that protects live checkout moves."""
    # A module of the package must not load before record_run_start() reads HEAD.
    from scripts.lib import checkout_move_lock, file_lock

    lock_path = checkout_move_lock.journal_path().with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.open_lock_file(lock_path) as lock, file_lock.recorded(lock.fileno(), lock_path):
        fcntl.flock(lock, mode)
        yield lock.fileno()


def record_run_start(command: str, *, failed_status: int = 1) -> None:
    """Record the commit of the first imports. Call it before the first import of another module of the package.

    Until pin_run() ends, an uncaught error first checks for a move of the checkout, then ends with failed_status.
    One limit stays: Python reads the program file before this call reads HEAD, so a move between them is not seen.
    """
    new_starts = int(os.environ.pop(NEW_STARTS_ENV, "0"))
    _run_start[:] = [RunStart(command, failed_status, _head(), new_starts)]
    sys.excepthook = _end_failed_start


def pin_run() -> None:
    """Pin the code of a run. Start its command again when the checkout moved after record_run_start()."""
    # Git writes the files before it moves HEAD, so only the lock shows a complete move.
    with hold_checkout_code(fcntl.LOCK_SH):
        pin = pin_code()
    if pin is not None and _run_start and pin.commit != _run_start[0].commit:
        _start_again(_run_start[0], pin.commit)
    sys.excepthook = sys.__excepthook__


def _end_failed_start(kind: type[BaseException], error: BaseException, trace: TracebackType | None) -> None:
    """Start the command again when the checkout moved, because the error can come from modules of two commits."""
    if not isinstance(error, Exception):
        sys.__excepthook__(kind, error, trace)
        return
    reason = error
    try:
        pin_run()
    except Exception as failure:
        # After a move, the lock modules can also be from another commit.
        reason = failure
    if not isinstance(reason, (CodeMoved, OSError)):
        sys.__excepthook__(kind, error, trace)
    print(f"{_run_start[0].command}: {reason}", file=sys.stderr, flush=True)
    raise SystemExit(_run_start[0].failed_status)


def _start_again(start: RunStart, commit: str) -> None:
    """Replace this process. The process id, arguments, standard input and inherited descriptors stay."""
    if start.new_starts >= NEW_START_LIMIT:
        raise CodeMoved(f"{CODE_ROOT} moved during each of {NEW_START_LIMIT + 1} starts; run the command again")
    print(f"code pin: {CODE_ROOT} moved from {start.commit[:12]} to {commit[:12]}; the command starts again",
          file=sys.stderr, flush=True)
    _ = sys.stdout.flush()
    # The startup hook removed itself from PYTHONPATH. Put it back, as scripts/lib/py does.
    paths = (str(CODE_ROOT / "scripts/lib/python_startup"), os.environ.get("PYTHONPATH", ""))
    os.execve(sys.executable, sys.orig_argv, {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, paths)),
                                              NEW_STARTS_ENV: str(start.new_starts + 1)})


def _head() -> str:
    """Read the commit of the checkout, or "" when Git finds none."""
    return subprocess.run(["git", "-C", str(CODE_ROOT), "rev-parse", "--verify", "HEAD"],
                          capture_output=True, text=True, check=False).stdout.strip()


def pin_running_code() -> PinnedCode | None:
    """Pin later imports of the package to the commit of its clean checkout.

    A checkout with local changes under the package keeps reading its working tree, because no commit holds the code
    that the run already imported.
    """
    root, package = CODE_ROOT, PACKAGE
    head = _head()
    changed = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no", "--", package],
                             capture_output=True, text=True, check=False)
    if not head or changed.returncode or changed.stdout.strip():
        print(f"code pin: off, {root} has no clean commit for {package}", file=sys.stderr, flush=True)
        return None
    pin = PinnedCode(root, head, package)
    sys.meta_path.insert(0, pin)
    return pin
