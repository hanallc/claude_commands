"""Find Cargo output folders and read their recorded paths."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, field
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
from typing import cast

from scripts.buildlog.repository import GIT_DIR
from scripts.lib import conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.conf import UseConfiguredValue


CACHE_TAG = "CACHEDIR.TAG"
CARGO_TAG_LINE = "# This file is a cache directory tag created by cargo."
STYLE_TARGET_NAME = "style-sync-target"
FINGERPRINT_DIR = ".fingerprint"
RUSTC_INFO = ".rustc_info.json"
# The names that Cargo and the build tools here write at the top of a target folder.
CARGO_TARGET_FILES = frozenset((
    CACHE_TAG, RUSTC_INFO, ".rustdoc_fingerprint.json", ".claude-busy", ".lint-sweep-used",
))
CARGO_TARGET_DIRS = frozenset((
    "doc", "package", "tmp", "mend-analyzing", "mend-wrapper", "external-client", "rust-analyzer",
))
CARGO_PROFILES = frozenset(("debug", "release"))
CARGO_TARGET_TRIPLE = re.compile(r"[a-z0-9_]+(?:-[a-z0-9_]+){2,}")
NEXTEST_HANG_WRAPPER = "nextest-hang-wrapper"
SWEEP_STATE_ENV = "LINT_SWEEP_STATE_DIR"


def sweep_state_dir() -> Path:
    return Path(os.path.expanduser(os.environ.get(SWEEP_STATE_ENV) or "~/.local/state/lint-sweep"))


def cargo_output_cache_path(state_dir: Path | None = None) -> Path:
    return (sweep_state_dir() if state_dir is None else state_dir) / "cargo-output-roots.json"


@dataclass(frozen=True)
class CargoOutputRoots:
    """The paths identify the Cargo workspace, target directory, and build directory."""
    workspace_root: Path
    target_directory: Path
    build_directory: Path


@dataclass(frozen=True)
class CargoOutputUnavailable:
    """The reason explains why Cargo output paths are unavailable."""
    reason: str


def cargo_metadata_output_roots(text: str) -> CargoOutputRoots | CargoOutputUnavailable:
    """Decode the workspace and output folders in Cargo metadata."""
    try:
        metadata = cast(object, json.loads(text))
        if not isinstance(metadata, dict):
            return CargoOutputUnavailable("cargo metadata did not return an object")
        fields = cast(dict[str, object], metadata)
        workspace = fields.get("workspace_root")
        target = fields.get("target_directory")
        build = fields.get("build_directory", target)
        if not all(isinstance(value, str) and value.strip() for value in (workspace, target, build)):
            return CargoOutputUnavailable("cargo metadata has invalid output roots")
        paths = [Path(cast(str, value)) for value in (workspace, target, build)]
        if not all(path.is_absolute() for path in paths):
            return CargoOutputUnavailable("cargo metadata has relative output roots")
        return CargoOutputRoots(*(path.resolve() for path in paths))
    except (OSError, ValueError) as error:
        return CargoOutputUnavailable(str(error))


def read_cargo_output_roots(checkout: Path, *, cargo: Sequence[str] = ("cargo",), options: Sequence[str] = (),
                            environment: Mapping[str, str] | None = None
                            ) -> CargoOutputRoots | CargoOutputUnavailable:
    """Keep missing output directories in a valid Cargo mapping."""
    try:
        result = subprocess.run(
            [*cargo, "metadata", "--format-version", "1", "--no-deps", *options],
            cwd=checkout, capture_output=True, text=True, check=False,
            env=environment,
        )
        if result.returncode:
            return CargoOutputUnavailable(result.stderr.strip() or f"cargo metadata exited {result.returncode}")
        return cargo_metadata_output_roots(result.stdout)
    except (OSError, ValueError) as error:
        return CargoOutputUnavailable(str(error))


@dataclass(frozen=True)
class SavedOutputRoots:
    workspaces: tuple[CargoOutputRoots, ...] = ()
    history: tuple[CargoOutputRoots, ...] = ()


def _cargo_mapping_rows(rows: object) -> tuple[CargoOutputRoots, ...]:
    if not isinstance(rows, list):
        return ()
    mappings: list[CargoOutputRoots] = []
    for value in cast(list[object], rows):
        if not isinstance(value, dict):
            continue
        row = cast(dict[str, object], value)
        paths = [row.get(key) for key in ("workspace_root", "target_directory", "build_directory")]
        if all(isinstance(path, str) and os.path.isabs(path) for path in paths):
            mappings.append(CargoOutputRoots(*(Path(cast(str, path)) for path in paths)))
    return tuple(mappings)


def read_saved_output_roots(path: Path) -> SavedOutputRoots:
    try:
        rows = cast(object, json.loads(path.read_text()))
        if isinstance(rows, list):
            return SavedOutputRoots(_cargo_mapping_rows(cast(list[object], rows)))
        if isinstance(rows, dict):
            fields = cast(dict[str, object], rows)
            return SavedOutputRoots(_cargo_mapping_rows(fields.get("workspaces")),
                                    _cargo_mapping_rows(fields.get("history")))
    except (OSError, ValueError):
        pass
    return SavedOutputRoots()


def write_saved_output_roots(path: Path, workspaces: Sequence[CargoOutputRoots],
                            history: Sequence[CargoOutputRoots] = ()) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = read_saved_output_roots(path)
        merged = {item.workspace_root: item for item in saved.workspaces}
        merged_history = set(saved.history) | set(history)
        current: set[Path] = set()
        for item in workspaces:
            if item.workspace_root in current:
                merged_history.add(item)
                continue
            current.add(item.workspace_root)
            old = merged.get(item.workspace_root)
            if old is not None and old != item:
                merged_history.add(old)
            merged[item.workspace_root] = item

        def rows(mappings: Sequence[CargoOutputRoots]) -> list[dict[str, str]]:
            return [{"workspace_root": str(item.workspace_root), "target_directory": str(item.target_directory),
                     "build_directory": str(item.build_directory)} for item in mappings]
        write_text_atomic(path, json.dumps({
            "workspaces": rows([item for _, item in sorted(merged.items())]),
            "history": rows(sorted(merged_history, key=lambda item: (
                str(item.workspace_root), str(item.build_directory), str(item.target_directory)))),
        }) + "\n")


def build_trees(root: str, *, lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
                check_cancelled: Callable[[], None] = lambda: None) -> list[str]:
    """Directories under root that hold a .fingerprint/ dir."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    return find_build_trees(root, lint_settings.whole("sweep_max_tree_depth"),
                            lint_settings=lint_settings, check_cancelled=check_cancelled)


def find_build_trees(root: str, depth: int, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    check_cancelled: Callable[[], None],
    profile_markers: tuple[str, ...] = (FINGERPRINT_DIR,),
) -> list[str]:
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    trees: list[str] = []
    frontier = [root]
    for _ in range(depth + 1):
        next_frontier: list[str] = []
        for directory in frontier:
            check_cancelled()
            if directory != root and is_cargo_target(directory, lint_settings=lint_settings, check_cancelled=check_cancelled):
                continue
            if any(os.path.isdir(os.path.join(directory, marker)) for marker in profile_markers):
                trees.append(directory)
                continue
            try:
                with os.scandir(directory) as entries:
                    next_frontier.extend(
                        entry.path for entry in entries if entry.is_dir(follow_symlinks=False)
                    )
            except OSError:
                continue
        frontier = next_frontier
    return trees


def has_cargo_tag(directory: str) -> bool:
    """Check whether the cache tag identifies Cargo output."""
    try:
        with open(os.path.join(directory, CACHE_TAG), "rb") as handle:
            return CARGO_TAG_LINE in handle.read(512).decode("utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return False


def is_cargo_target(directory: str, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    check_cancelled: Callable[[], None] = lambda: None,
) -> bool:
    """Check whether Cargo built output in this directory."""
    return (os.path.isfile(os.path.join(directory, RUSTC_INFO))
            or (os.path.isfile(os.path.join(directory, CACHE_TAG)) and has_cargo_tag(directory)
                and bool(build_trees(directory, lint_settings=lint_settings, check_cancelled=check_cancelled))))


@dataclass
class TargetRootSearch:
    """One directory branch, with its targets and Cargo build-tree exclusions."""

    frontier: list[tuple[str, int]]
    owned_trees: set[str] = field(default_factory=set)
    targets: set[str] = field(default_factory=set)
    checkouts: list[str] = field(default_factory=list)
    known_trees: dict[str, list[str]] = field(default_factory=dict)


DISCOVERY_BRANCH_LEVELS = 3


def target_dirs(roots: Sequence[str], *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    checkouts: list[str] | UseConfiguredValue = UseConfiguredValue.CURRENT,
    known_trees: dict[str, list[str]] | UseConfiguredValue = UseConfiguredValue.CURRENT,
    check_cancelled: Callable[[], None] = lambda: None,
) -> list[str]:
    """Every cargo target directory under roots."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    found: set[str] = set()
    owned_trees: set[str] = set()
    search_depth = lint_settings.whole("sweep_floor_search_depth")
    tree_depth = lint_settings.whole("sweep_max_tree_depth")
    skipped = frozenset(lint_settings.words("sweep_floor_skip"))
    marker_names = frozenset(("Cargo.toml", RUSTC_INFO, CACHE_TAG))

    def visit(search: TargetRootSearch, directory: str, depth: int) -> None:
        check_cancelled()
        if directory in search.owned_trees:
            return
        children: list[os.DirEntry[str]] = []
        markers: set[str] = set()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name
                    if entry.is_dir(follow_symlinks=False):
                        if name == GIT_DIR:
                            markers.add(GIT_DIR)
                        if name not in skipped:
                            children.append(entry)
                    elif name in marker_names and entry.is_file():
                        markers.add(name)
        except OSError:
            # Marker reads can still succeed when the directory cannot be listed.
            markers.update(name for name in marker_names if os.path.isfile(os.path.join(directory, name)))
            git_directory = os.path.join(directory, GIT_DIR)
            if os.path.isdir(git_directory) and not os.path.islink(git_directory):
                markers.add(GIT_DIR)
        if "Cargo.toml" in markers:
            search.checkouts.append(directory)
        if RUSTC_INFO in markers or (CACHE_TAG in markers and has_cargo_tag(directory)):
            trees = find_build_trees(directory, tree_depth, lint_settings=lint_settings, check_cancelled=check_cancelled)
            if RUSTC_INFO in markers or trees:
                target = os.path.realpath(directory)
                search.targets.add(target)
                search.known_trees[target] = trees
                # Exclude Cargo build trees when searching for nested targets.
                depth = 0
                search.owned_trees.update(trees)
                if directory in search.owned_trees:
                    return
        if depth < search_depth:
            # Style keeps its cache under .git. Do not search Git objects.
            retained = os.path.join(directory, GIT_DIR, STYLE_TARGET_NAME)
            if (GIT_DIR in markers
                    and not os.path.islink(retained)
                    and is_cargo_target(retained, lint_settings=lint_settings, check_cancelled=check_cancelled)):
                search.targets.add(os.path.realpath(retained))
            search.frontier.extend((entry.path, depth + 1) for entry in children if entry.path not in search.owned_trees)

    def search_branch(search: TargetRootSearch) -> TargetRootSearch:
        while search.frontier:
            directory, depth = search.frontier.pop()
            visit(search, directory, depth)
        return search

    def collect(search: TargetRootSearch) -> None:
        found.update(search.targets)
        owned_trees.update(search.owned_trees)
        if isinstance(known_trees, dict):
            known_trees.update(search.known_trees)
        if isinstance(checkouts, list):
            checkouts.extend(search.checkouts)

    # Branches share no directory traversal state. Preserve the depth from each configured root.
    with ThreadPoolExecutor(max_workers=lint_settings.whole("sweep_discovery_workers")) as workers:
        for root in roots:
            search = TargetRootSearch([(os.path.expanduser(root), 0)], set(owned_trees))
            for _ in range(DISCOVERY_BRANCH_LEVELS):
                frontier, search.frontier = search.frontier, []
                for directory, depth in frontier:
                    visit(search, directory, depth)
            collect(search)
            branches = (TargetRootSearch([branch], set(search.owned_trees)) for branch in search.frontier)
            futures = [workers.submit(copy_context().run, search_branch, branch) for branch in branches]
            for future in futures:
                collect(future.result())
    return sorted(found)
