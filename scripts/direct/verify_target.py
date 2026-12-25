"""Place local Verify Cargo output under the configured build root."""

from __future__ import annotations

from contextlib import ExitStack
import fcntl
from hashlib import sha256
import math
import os
from pathlib import Path
import sys

try:
    with (Path(__file__).parent / "../lib/package_root.py").open() as _package_root:
        exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from scripts.lib import build_folder_lock, build_folders, cargo_target_config, conf, copy_record, folder_publication


def prepare_folder(root: Path, path: Path) -> None:
    """Create the output without following links or crossing to another device."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as opened:
        directory = os.open(root, flags)
        _ = opened.callback(os.close, directory)
        device = os.fstat(directory).st_dev
        for component in path.relative_to(root).parts:
            try:
                os.mkdir(component, dir_fd=directory)
            except FileExistsError:
                pass
            directory = os.open(component, flags, dir_fd=directory)
            _ = opened.callback(os.close, directory)
            if os.fstat(directory).st_dev != device:
                raise ValueError(f"{path} is on another filesystem")
        if not os.access(".", os.W_OK | os.X_OK, dir_fd=directory):
            raise ValueError(f"{path} is not writable")


def placement_root(path: Path, root: Path, fixture: Path | None) -> Path | None:
    """Return the root that can hold the selected folder."""
    if path == root:
        raise ValueError(f"{path} names the build root itself")
    if path.is_relative_to(root):
        parts = path.relative_to(root).parts
        if not build_folders.excluded_build_root_child(parts[0]):
            for length in (2, 3):
                form = build_folders.parse_resolved_form(root.joinpath(*parts[:length]), root)
                if isinstance(form, (build_folders.WorktreeOutput, build_folders.BuildCopy,
                                     build_folders.MainOutput, build_folders.CiOutput)):
                    return root
            # The path of an old clone directly in the build root has no form. Its task record is the proof.
            if copy_record.in_build_clone(path):
                return root
        return None
    if fixture is not None and fixture in path.parents:
        return fixture
    return None


def allocate_output(checkout: Path, root: Path, owner: int) -> Path:
    """Allocate a stable output that the unused-folder sweep can assess."""
    try:
        repo = build_folders.repo_word(checkout)
    except build_folders.InvalidFolderForm:
        repo = build_folder_lock.VERIFY_REPO
    if build_folders.excluded_build_root_child(repo):
        repo = build_folder_lock.VERIFY_REPO
    # Dot units use the expiry rule for output without a managed worktree.
    unit = build_folders.unit_folder(repo, build_folder_lock.VERIFY_UNIT, root=root)
    name = build_folder_lock.VERIFY_PREFIX + sha256(os.fsencode(checkout)).hexdigest()
    request = build_folders.BuildFolderSpec(kind="target", parent=unit, purpose=name, suffix_length=0, owner_pid=owner)
    if build_folders.build_folder_path(request) != unit / name:
        raise ValueError("the Cargo target name does not match the worktree output layout")
    prepare_folder(root, unit)
    with build_folders.leased_build_folder(request) as path:
        prepare_folder(root, path)
        build_folders.mark_folder_use(path)
        return path


class OutputLockBusy(BlockingIOError):
    """Another process holds the build folder lock."""


class OutputLockChanged(ValueError):
    """The lock file was replaced during the wait."""


def mark_output_use(target: Path, root: Path) -> None:
    """Refresh the use mark, or make an empty one. Wait for the folder lock with no time limit, as Cargo does.

    An empty mark gives only the time. The assignment text in a mark is proof from cargo_folder.py.
    """
    timing = build_folder_lock.NO_WAIT
    lock_changed = False
    while True:
        try:
            with build_folder_lock.hold_named_lock(
                target, root, mode=fcntl.LOCK_SH, create=True, timing=timing,
                allocation_check=build_folders.allocation_parent_current,
                busy=OutputLockBusy(f"{target}: the build folder is held"),
                changed=OutputLockChanged(f"{target}: the build folder lock changed"),
            ):
                # A removal can end between the first preparation and this lock.
                prepare_folder(root, target)
                build_folders.mark_folder_use(target)
            return
        except OutputLockBusy:
            print(f"verify.sh: waiting for the lock of the build folder {target}", file=sys.stderr, flush=True)
            timing = build_folder_lock.ProbeTiming(math.inf, folder_publication.probe_timing().retry_seconds)
        except OutputLockChanged:
            # A holder that made the lock file removes it at its end. One more try uses the new file.
            if lock_changed:
                raise
            lock_changed = True


def cargo_folders(checkout: Path, root: Path, fixture: Path | None, owner: int) -> tuple[Path, Path]:
    """Keep safe Cargo settings and assign a folder to an unplaced checkout."""
    cwd = os.getcwd()
    settings = cargo_target_config.cargo_folder_settings([], cwd, os.environ)
    default = (checkout / "target").resolve()
    configured = settings.get("target-dir")
    target = (configured.base / configured.value).resolve() if configured else default
    # A fixture can name an explicit output in its private directory.
    parent = placement_root(target, root, fixture if configured else None)
    if parent is None:
        target, parent = default, placement_root(default, root, None)
    if parent is None:
        target, parent = allocate_output(checkout, root, owner), root
    else:
        prepare_folder(parent, target)
        if (isinstance(build_folders.parse_resolved_form(target, root),
                       (build_folders.WorktreeOutput, build_folders.MainOutput))
                and not build_folders.in_source_checkout(target)):
            mark_output_use(target, root)
    build = settings.get("build-dir")
    build_dir, build_parent = target, parent
    if build is not None:
        selected = Path(cargo_target_config.cargo_build_folder(
            build, [], cwd, cargo_target_config.cargo_home_folder(cwd, os.environ)))
        if (selected_parent := placement_root(selected, root, fixture)) is not None:
            build_dir, build_parent = selected, selected_parent
    if any("\n" in str(path) for path in (target, build_dir)):
        raise ValueError("Cargo output paths cannot contain a newline")
    if build_dir != target:
        prepare_folder(build_parent, build_dir)
    return target, build_dir


def main(arguments: list[str]) -> int:
    checkout = Path(arguments[0])
    try:
        run = folder_publication.publication_test_run()
        config = os.environ.get("CONF_DIR")
        fixture = (folder_publication.private_publication_tree(Path(config).resolve())
                   if run is not None and config else None)
        with conf.diagnostics(report=False):
            root = build_folders.build_root()
        if not root.is_absolute() or root.resolve() != root:
            raise ValueError(f"{root} must be an absolute build root without symbolic links")
        if fixture is not None and fixture in root.parents:
            root.mkdir(parents=True, exist_ok=True)
        target, build = cargo_folders(checkout.resolve(strict=True), root, fixture, int(arguments[1]))
    except (OSError, ValueError, RuntimeError, folder_publication.LiveBuildRootInTest) as error:
        print(f"verify.sh: cannot place Cargo output for {str(checkout)!r}: {' '.join(str(error).splitlines())}",
              file=sys.stderr)
        return 2
    print(target)
    print(build)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
