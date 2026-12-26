"""A fresh copy of the List stores, and the bwrap box that runs programs on it.

The copy lasts for one `fresh_copy` block. Nothing from it goes back to the real stores.
The box has no network, no socket of the real system and no real home. Each store shows its copy at the real path,
so the List programs run in the box without a change. Only the copy folder is writable.
"""
from __future__ import annotations

import os
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Generator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path, PurePosixPath

from scripts.lib import cancellation, conf
from scripts.list_copy import base
from scripts.list_copy.manifest import CopySettings, Store, with_productions

CODE = Path(__file__).resolve().parents[2]
# The parts of the checkout that the List programs read. The box shows them read only at the installed place.
CODE_PARTS = ("CLAUDE.md", "commands", "config", "scripts", "skills")
# The production documents are not in the checkout, and the List programs write them. The box gets a writable copy.
DOCUMENTS = "docs"
HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
INSTALLED = HOME / ".claude"
SYSTEM_FILES = ("/etc/passwd", "/etc/group", "/etc/hosts", "/etc/nsswitch.conf", "/etc/localtime", "/etc/zoneinfo",
                "/etc/fonts", f"/etc/profiles/per-user/{HOME.name}")
# The box folder is outside each real path.
SEALED = Path("/sealed")
CLOCK_OFFSET = SEALED / "work/clock-offset"
OUTBOX = SEALED / "work/outbox.jsonl"
SEND_OUTCOME = SEALED / "work/send-outcome"
LIBRARY = SEALED / "work/library"
REPORT = SEALED / "work/report"
CONFIG = SEALED / "work/config"
REAL_CODE = SEALED / "code"
BOX_ADDRESS = "127.0.0.1"
STAND_INS = Path(__file__).resolve().parent / "stand_ins"
PROGRAMS = ("claude", "codex", "tailscale")
REPLACED = ("scripts/message/send.py", "scripts/notify/pushover.py")


@dataclass(frozen=True)
class Layer:
    shared: base.SharedStore
    upper: Path
    work: Path


@dataclass(frozen=True)
class SealedCopy:
    """The folder of one copy. `root` mirrors the real paths; `work` holds the outbox and the results."""
    folder: Path
    code: Path = CODE
    stores: tuple[Store, ...] = ()
    layers: tuple[Layer, ...] = ()

    @property
    def root(self) -> Path:
        return self.folder / "root"

    @property
    def work(self) -> Path:
        return self.folder / "work"

    def path(self, real: Path) -> Path:
        """Only the box shows the full view of a shared store at its real path."""
        return self.root / real.relative_to("/")

    def command(self, arguments: Sequence[str], *, environment: Mapping[str, str] | None = None) -> list[str]:
        """Give the bwrap command that runs one program on this copy."""
        binds = ["--ro-bind", "/nix/store", "/nix/store",
                 "--symlink", os.readlink("/run/current-system"), "/run/current-system"]
        for name in SYSTEM_FILES:
            binds.extend(("--ro-bind-try", name, name))
        for place in self._writable_places():
            binds.extend(("--bind", str(self.path(place)), str(place)))
        binds.extend(("--bind", str(self.folder / "tmp"), "/tmp", "--bind", str(self.work), str(SEALED / "work")))
        for layer in self.layers:
            binds.extend(("--overlay-src", str(layer.shared.source), "--overlay", str(layer.upper),
                          str(layer.work), str(layer.shared.store.path)))
        for part in CODE_PARTS:
            if (self.code / part).exists():
                for place in (INSTALLED, REAL_CODE):
                    binds.extend(("--ro-bind", str(self.code / part), str(place / part)))
        binds.extend(("--ro-bind", str(self.code / DOCUMENTS), str(REAL_CODE / DOCUMENTS)))
        binds.extend(("--ro-bind", str(STAND_INS), str(SEALED / "stand_ins")))
        for name in REPLACED:
            binds.extend(("--ro-bind", str(STAND_INS / "sender.py"), str(INSTALLED / name)))
        for name in PROGRAMS:
            binds.extend(("--ro-bind", str(STAND_INS / "program.sh"), str(SEALED / "bin" / name)))
        values = {
            "HOME": str(HOME), "USER": HOME.name, "LOGNAME": HOME.name, "LANG": "C.UTF-8", "SHELL": "/bin/sh",
            "PATH": f"{SEALED / 'bin'}:/etc/profiles/per-user/{HOME.name}/bin:/run/current-system/sw/bin",
            "TMPDIR": "/tmp", "PYTHONDONTWRITEBYTECODE": "1", "CLAUDE_PYTHON": str(Path(sys.executable).resolve()),
            "SEALED_PYTHON": str(Path(sys.executable).resolve()), **(environment or {}),
        }
        variables = [word for name, value in values.items() for word in ("--setenv", name, value)]
        return ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
                "--hostname", os.uname().nodename, "--dev", "/dev", "--proc", "/proc", *binds,
                "--symlink", f"{Path(os.path.realpath('/bin/sh'))}", "/bin/sh",
                "--symlink", f"{Path(os.path.realpath('/usr/bin/env'))}", "/usr/bin/env",
                "--remount-ro", "/", *variables, "--chdir", str(HOME), "--", *arguments]

    def validation_command(self, arguments: Sequence[str], start: datetime) -> list[str]:
        """Start the validation clock for this command and its children. They read a configuration that they can change."""
        set_clock(self.work / CLOCK_OFFSET.name, start)
        _ = shutil.copytree(self.code / "config", self.work / CONFIG.name, dirs_exist_ok=True)
        return self.command(arguments, environment={
            "PYTHONPATH": str(SEALED / "stand_ins/clock"), "CONF_DIR": str(CONFIG),
            # A key that is not in a changed file has the value of the repository, as in the live folder.
            conf.RECOVERY_REPOSITORY_FALLBACK_ENV: "1"})

    def run(self, arguments: Sequence[str], *, timeout: float, environment: Mapping[str, str] | None = None
            ) -> subprocess.CompletedProcess[str]:
        """Run one program in the box and wait for it."""
        return subprocess.run(self.command(arguments, environment=environment), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=timeout, check=False)

    def _writable_places(self) -> list[Path]:
        """Give the real paths that the copy holds: the home, then each store outside it."""
        listed = (self.folder / "outside-home").read_text(encoding="utf-8").splitlines()
        return [HOME, *map(Path, listed)]


def set_clock(path: Path, at: datetime) -> None:
    """Replace the offset in one write. The caller can also use the validation clock."""
    temporary = path.with_suffix(".new")
    offset = at.timestamp() - time.clock_gettime(time.CLOCK_REALTIME)
    _ = temporary.write_text(str(offset), encoding="ascii")
    _ = temporary.replace(path)


def _make_folder(source: Path, target: Path) -> None:
    """Make one folder with the mode of its source. Some programs refuse a private folder that others can read."""
    target.mkdir(parents=True, exist_ok=True)
    target.chmod(stat.S_IMODE(source.stat().st_mode) | stat.S_IRWXU)


def copy_store(store: Store, target: Path) -> None:
    """Copy one store. A file that its writer removes during the copy is not in the copy."""
    if not store.path.exists():
        raise FileNotFoundError(f"store {store.name} is missing: {store.path}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if store.path.is_file():
        _ = shutil.copy2(store.path, target)
        return
    for current, folders, files in os.walk(store.path):
        place = PurePosixPath(Path(current).relative_to(store.path).as_posix())
        folders[:] = [name for name in folders if not store.leaves_out(place / name)]
        # Copy Git refs before objects so a concurrent commit cannot leave a ref without its object.
        folders.sort(key=lambda name: name == "objects")
        _make_folder(Path(current), target / place)
        # A link to a folder is in `folders`, and the walk does not go into it.
        links = [name for name in folders if (Path(current) / name).is_symlink()]
        for name in (*files, *links):
            source = Path(current) / name
            if not store.holds(place / name) or source.is_socket() or source.is_fifo():
                continue
            try:
                _ = shutil.copy2(source, target / place / name, follow_symlinks=False)
            except FileNotFoundError:
                continue


def fetch_library(settings: CopySettings, folder: Path) -> None:
    """Get the library of the workflow page one time, before the box starts."""
    folder.mkdir()
    with urllib.request.urlopen(settings.library_address, timeout=settings.library_timeout) as reply:  # pyright: ignore[reportAny]
        content = reply.read()  # pyright: ignore[reportAny]
    if not isinstance(content, bytes) or not content:
        raise ValueError(f"the library address gave no file: {settings.library_address}")
    _ = (folder / "file").write_bytes(content)
    _ = (folder / "address").write_text(settings.library_address, encoding="utf-8")


def make_checkouts(copy: SealedCopy, settings: CopySettings) -> None:
    """Make the checkouts in the box, because Git saves the real path of a worktree."""
    for checkout in settings.checkouts:
        main = str(checkout.path)
        commands = [["git", "init", "--quiet", "--initial-branch=main", main],
                    ["git", "-C", main, "-c", "user.name=copy", "-c", "user.email=copy@localhost",
                     "commit", "--quiet", "--allow-empty", "--message", "Empty checkout of the sealed copy"]]
        commands.extend(["git", "-C", main, "worktree", "add", "--quiet", "-b", branch, str(path)]
                        for branch, path in checkout.worktrees)
        for command in commands:
            result = copy.run(command, timeout=60)
            if result.returncode:
                raise RuntimeError(f"{' '.join(command)} failed in the box: {result.stderr.strip()}")


@contextmanager
def same_start(copy: SealedCopy) -> Generator[SealedCopy]:
    """Give one more unused copy of the same starting records. Call it before the first run on `copy`.

    It reads only the copy, so a later change of the real List makes no difference.
    """
    run = ExitStack()
    try:
        name = run.enter_context(tempfile.TemporaryDirectory(prefix="list-copy-", dir=copy.folder.parent))
        folder = Path(name)
        layers = tuple(Layer(layer.shared, folder / layer.upper.relative_to(copy.folder),
                             folder / layer.work.relative_to(copy.folder)) for layer in copy.layers)
        pairs = [(copy.folder / part, folder / part) for part in ("root", "work", "tmp", "outside-home")]
        for source, target in (*pairs, *((old.upper, new.upper) for old, new in zip(copy.layers, layers, strict=True))):
            target.parent.mkdir(parents=True, exist_ok=True)
            _ = subprocess.run(["cp", "-a", "--reflink=auto", str(source), str(target)], check=True)
        for layer in layers:
            layer.work.mkdir(mode=0o700)
        yield replace(copy, folder=folder, layers=layers)
    finally:
        # A stop that comes during the removal takes effect after it.
        with cancellation.deferred_stops():
            run.close()


@contextmanager
def fresh_copy(settings: CopySettings, *, code: Path = CODE, with_library: bool = True,
               new_base: bool = False) -> Generator[SealedCopy]:
    """Make a copy from the manifest and remove it at the end of the block.

    The copy is in TMPDIR, so the end step of a detached run removes the copy of a killed run. The explicit folder
    stops the run when TMPDIR has no space or is missing. Without it, tempfile would use /tmp.
    """
    run = ExitStack()
    try:
        shared = run.enter_context(base.acquire(settings.base, copy_store, new_base=new_base))
        name = run.enter_context(tempfile.TemporaryDirectory(prefix="list-copy-", dir=os.environ.get("TMPDIR") or None))
        copy = SealedCopy(Path(name), code)
        for folder in (copy.path(INSTALLED), copy.work / REPORT.name, copy.folder / "tmp"):
            folder.mkdir(parents=True)
        _ = shutil.copytree(code / DOCUMENTS, copy.path(INSTALLED / DOCUMENTS), symlinks=True)
        for store in settings.stores:
            if store.name == "staff":
                copy_store(store, copy.path(store.path))
                settings = with_productions(settings, copy.path(store.path))
                break
        layers: list[Layer] = []
        for index, source in enumerate(shared):
            folder = copy.folder / "layers" / str(index)
            layer = Layer(source, folder / "upper", folder / "work")
            layer.upper.mkdir(parents=True, mode=0o700)
            layer.work.mkdir(mode=0o700)
            layers.append(layer)
        copy = replace(copy, stores=settings.stores, layers=tuple(layers))
        shared_stores = {source.store for source in shared}
        private = [store for store in copy.stores if store not in shared_stores]
        for store in private:
            if store.name != "staff":
                copy_store(store, copy.path(store.path))
        outside = [str(store.path) for store in private if not store.path.is_relative_to(HOME)]
        _ = (copy.folder / "outside-home").write_text("\n".join(outside), encoding="utf-8")
        (copy.work / OUTBOX.name).touch()
        if with_library:
            fetch_library(settings, copy.work / LIBRARY.name)
        make_checkouts(copy, settings)
        yield copy
    finally:
        # A stop that comes during the removal takes effect after it.
        with cancellation.deferred_stops():
            run.close()
