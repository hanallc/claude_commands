#!/usr/bin/env python3
"""Shared verify cache key and conservative workspace-input watcher.

--key [--with-tree-content] [--watch-start FILE] [--recheck-mend] [tree_key args]
prints the cache key.
--with-tree-content also prints the key without script files or lint tool identities.
--recheck-mend checks the current mend identity against the saved identity.
--watch-key [tree_key args] prints only the watched input key.
--watch-key --watch-finish START FIRED PARENT [tree_key args] checks one change.
Cargo metadata is supplied on stdin.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
from typing import NotRequired, TypedDict, cast

from scripts.lib.cargo_output import CargoOutputRoots, read_cargo_output_roots
from scripts.lib.git_blob import git_blob_id
from scripts.lib.process_group import send_process_group
from scripts.lib.process_start import read_process_parent


class Dependency(TypedDict, total=False):
    path: str | None


class Package(TypedDict):
    id: str
    name: str
    manifest_path: str
    dependencies: list[Dependency]


class Metadata(TypedDict):
    workspace_root: str
    packages: list[Package]
    workspace_members: list[str]
    target_directory: NotRequired[str]


def run(*args: str | bytes) -> bytes:
    return subprocess.check_output(list(args), stderr=subprocess.DEVNULL)


def read_lint_tool_output(command: tuple[str, ...]) -> bytes:
    return subprocess.check_output(command, stderr=subprocess.DEVNULL, timeout=10).strip()


def cargo_mend_build_info() -> bytes:
    """Read the build identity from the executable that Cargo selects."""
    info = read_lint_tool_output(("cargo", "mend", "--build-info"))
    if b"\0" in info:
        raise ValueError("invalid cargo-mend build info")
    lines = info.splitlines()
    for field in (b"git_hash:", b"build_id:"):
        values = [line[len(field):].strip() for line in lines if line.startswith(field)]
        if len(values) != 1 or values[0] in (b"", b"unknown"):
            raise ValueError("cargo-mend build identity is unavailable")
    return info


def lint_tool_versions(*, recheck_mend: bool = False) -> bytes:
    """Read lint tool identities and recheck mend when requested."""
    saved = os.environ.get("VERIFY_LINT_VERSIONS_FILE", "")
    if saved and Path(saved).exists():
        versions = Path(saved).read_bytes()
        if not versions:
            raise ValueError("lint tool versions are unavailable")
        if recheck_mend and cargo_mend_build_info() != versions.partition(b"\0")[0]:
            raise ValueError("cargo-mend build identity changed")
        return versions
    if recheck_mend:
        raise ValueError("lint tool versions are unavailable")
    try:
        # The first field is the mend identity used for the publication check.
        versions = bytearray(cargo_mend_build_info() + b"\0")
        for command in (("taplo", "--version"), ("cargo", "+nightly", "fmt", "--version"),
                        ("cargo", "clippy", "--version")):
            formatter = os.environ.get("VERIFY_LINT_RUSTFMT_VERSION_FILE", "") if command[1:2] == ("+nightly",) else ""
            if formatter and Path(formatter).exists():
                version = Path(formatter).read_bytes().strip()
            else:
                try:
                    version = read_lint_tool_output(command)
                except (OSError, subprocess.SubprocessError):
                    if formatter:
                        _ = Path(formatter).write_bytes(b"")
                    raise
                if formatter:
                    _ = Path(formatter).write_bytes(version)
            if not version:
                raise ValueError("lint tool returned no version: " + " ".join(command))
            versions.extend("\0".join(command).encode() + b"\0" + version + b"\0")
    except (OSError, ValueError, subprocess.SubprocessError):
        if saved:
            _ = Path(saved).write_bytes(b"")
        raise
    if saved:
        _ = Path(saved).write_bytes(versions)
    return bytes(versions)


def content(path: bytes) -> bytes:
    if os.path.islink(path):
        return b"link " + os.readlink(path)
    if os.path.isfile(path):
        with open(path, "rb") as handle:
            return hashlib.file_digest(handle, "sha256").digest()
    return b"absent"


def blob(path: bytes) -> bytes:
    """Git's entry for a present file; empty when absent."""
    if os.path.islink(path):
        return b"120000 blob " + git_blob_id(os.readlink(path)).encode()
    if not os.path.isfile(path):
        return b""
    with open(path, "rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        digest = hashlib.sha1(b"blob %d\0" % size, usedforsecurity=False)
        remaining = size
        while chunk := handle.read(min(256 * 1024, remaining)):
            digest.update(chunk)
            remaining -= len(chunk)
        if remaining or handle.read(1):
            raise OSError(f"file size changed while hashing: {os.fsdecode(path)}")
    mode = b"100755" if os.access(path, os.X_OK) else b"100644"
    return mode + b" blob " + digest.hexdigest().encode()


class TreeInputs:
    """One call's fixed scope, shared by cache records and the live watch."""

    def __init__(self, args: list[str], metadata: str) -> None:
        split = args.index("--")
        self.tree_content_key: str = ""
        self.files: list[str] = args[:split]
        self.words: list[str] = args[split + 1:]
        self.forwarded_result_environment: dict[str, str] = {}
        descriptor = os.environ.get("VERIFY_RESULT_ENVIRONMENT_FD", "")
        if self.words[:1] == ["test"] and descriptor:
            with os.fdopen(int(descriptor), "rb", closefd=False) as source:
                for entry in source.read().split(b"\0"):
                    if entry:
                        name, _, value = entry.partition(b"=")
                        self.forwarded_result_environment[os.fsdecode(name)] = os.fsdecode(value)
        self.package: str = self.files[1] if self.files[:1] == ["--package"] else ""
        if self.package:
            self.files = self.files[2:]
        self.top: bytes = run("git", "--no-optional-locks", "rev-parse", "--show-toplevel").strip()
        self.real_top: bytes = os.path.realpath(self.top)
        self.own: tuple[bytes, ...] = tuple(
            folder + b"/" for folder in (
                os.path.relpath(os.path.realpath(os.fsencode(name)), self.real_top)
                for name in {os.environ.get("UNIT_SESSION_DIR", ""), os.environ.get("UNIT_RUN_DIR", "")} if name
            ) if not folder.startswith(b"..") and folder != b"."
        )
        self.workspace_root: bytes = b""
        self.watch_entries: dict[str, str] = {}
        try:
            meta: Metadata = cast(Metadata, json.loads(metadata)) if metadata.strip() else {"workspace_root": "", "packages": [], "workspace_members": []}
            workspace_root = meta.get("workspace_root", "")
            if workspace_root:
                self.workspace_root = os.fsencode(os.path.realpath(workspace_root))
            packages = {
                os.fsencode(os.path.realpath(os.path.dirname(package["manifest_path"]))): package
                for package in meta["packages"] if package["id"] in meta["workspace_members"]
            }
        except (KeyError, TypeError, ValueError):
            if self.package:
                raise
            # Workspace cache keys have never depended on Cargo metadata.
            # Watch only the inputs whose location the metadata establishes.
            packages = {}
        self.members: list[bytes] = sorted(packages, key=len, reverse=True)
        self.built: set[bytes] = set()
        pending = [root for root, package in packages.items() if package["name"] == self.package] if self.package else []
        if self.package and not pending:
            raise ValueError("package missing from metadata")
        while pending:
            root = pending.pop()
            if root in self.built:
                continue
            self.built.add(root)
            for dependency in packages[root]["dependencies"]:
                path = dependency.get("path")
                if path:
                    dependency_root = os.fsencode(os.path.realpath(path))
                    if dependency_root in packages:
                        pending.append(dependency_root)

    def counts(self, path: bytes) -> bool:
        full = os.path.join(self.real_top, path)
        owner = next((root for root in self.members if full.startswith(root + b"/")), b"")
        return not self.package or not owner or owner in self.built or full == os.path.join(owner, b"Cargo.toml")

    def watched(self, path: bytes) -> bool:
        full = os.path.join(self.real_top, path)
        cargo_path = os.path.relpath(full, self.workspace_root) if self.workspace_root else b""
        cargo_root = cargo_path in (b"Cargo.toml", b"Cargo.lock", b"rust-toolchain", b"rust-toolchain.toml") or cargo_path.startswith(b".cargo/")
        return self.counts(path) and (cargo_root or any(full.startswith(root + b"/") for root in self.members))

    def keys(
        self, *, cache: bool = True, watch: bool = True, lint_versions: bool = True, recheck_mend: bool = False,
    ) -> tuple[str, str]:
        self.tree_content_key = ""
        # status never refreshes the index; diff does, even with no-optional-locks.
        status = run("git", "--no-optional-locks", "-C", self.top, "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames")
        changed = sorted({entry[3:] for entry in status.split(b"\0") if len(entry) > 3 and not entry[3:].startswith(self.own)})
        entries: dict[bytes, bytes] = {}
        package_cache = cache and bool(self.package)
        if package_cache or watch:
            try:
                tree = run("git", "--no-optional-locks", "-C", self.top, "ls-tree", "-r", "-z", "--full-tree", "HEAD")
            except subprocess.SubprocessError:
                if self.package:
                    raise
                # An unavailable watch snapshot must not break the old cache.
                watch, tree = False, b""
            for line in tree.split(b"\0"):
                if b"\t" in line:
                    entry, path = line.split(b"\t", 1)
                    entries[path] = entry
            for path in changed:
                if not ((package_cache and self.counts(path)) or (watch and self.watched(path))):
                    continue
                entry = blob(os.path.join(self.top, path))
                if entry:
                    entries[path] = entry
                else:
                    _ = entries.pop(path, None)
        watched = hashlib.sha256(self.top + b"\0")
        if watch:
            self.watch_entries = {}
            for path in sorted(filter(self.watched, entries)):
                self.watch_entries[os.fsdecode(path)] = entries[path].decode()
                watched.update(path + b"\0" + entries[path] + b"\0")
        watch_key = watched.hexdigest() if watch else ""
        if not cache:
            return "", watch_key
        if self.package:
            key = hashlib.sha256(self.top + b"\0")
            for path in sorted(filter(self.counts, entries)):
                key.update(path + b"\0" + entries[path] + b"\0")
        else:
            key = hashlib.sha256(self.top + b"\0" + run("git", "--no-optional-locks", "-C", self.top, "rev-parse", "HEAD^{tree}"))
            for path in changed:
                key.update(path + b"\0" + content(os.path.join(self.top, path)))
        key.update(run("rustc", "-vV"))
        tree_content = key.copy()
        for name in self.files:
            key.update(content(os.fsencode(name)))
        build_key = key.copy()
        words = iter(self.words)
        for word in words:
            if word == "--filter" or (word == "--env" and self.words[:1] == ["test"]):
                _ = next(words, None)
            else:
                build_key.update(b"\0" + word.encode())
        words = iter(self.words)
        for word in words:
            if word == "--env" and self.words[:1] == ["test"]:
                _ = next(words, None)
                continue
            key.update(b"\0" + word.encode())
            tree_content.update(b"\0" + word.encode())
        for name, value in sorted(os.environ.items()):
            if name.startswith(("RUST", "CARGO_", "NEXTEST_")) and name != "CARGO_MAKEFLAGS":
                key.update(("\0" + name + "=" + value).encode())
                tree_content.update(("\0" + name + "=" + value).encode())
                if not name.startswith("NEXTEST_") or name == "NEXTEST_CARGO_PROFILE":
                    build_key.update(("\0" + name + "=" + value).encode())
        if self.words[:1] == ["test"]:
            from scripts.direct.result_environment import read_policy

            policy = read_policy()
            environment = {name: value for name, value in os.environ.items() if policy.selects(name)}
            words = iter(self.words)
            for word in words:
                if word == "--env":
                    name = next(words, "")
                    if name in self.forwarded_result_environment:
                        environment[name] = self.forwarded_result_environment[name]
                    elif name in os.environ:
                        environment[name] = os.environ[name]
            environment.update(policy.fixed)
            for name, value in sorted(environment.items()):
                encoded = ("\0" + name + "=" + value).encode()
                key.update(encoded)
                tree_content.update(encoded)
        if self.package and os.environ.get("VERIFY_COMPUTE_TEST_BUILD") == "1":
            # Cargo resolves config, environment and workspace target paths.
            # An unknown destination proves no fresh build.
            output = os.environ.get("VERIFY_TEST_BUILD_INPUTS_FILE", "")
            if output and self.workspace_root:
                roots = read_cargo_output_roots(Path(os.fsdecode(self.workspace_root)))
                if isinstance(roots, CargoOutputRoots):
                    build_key.update(b"\0target=" + os.fsencode(roots.target_directory))
                    build_key.update(b"\0build=" + os.fsencode(roots.build_directory))
                    _ = Path(output).write_text("\n".join((build_key.hexdigest(),
                        str(roots.target_directory), str(roots.build_directory), "")))
        self.tree_content_key = tree_content.hexdigest()
        if lint_versions and self.words[:1] == ["lint"]:
            try:
                key.update(lint_tool_versions(recheck_mend=recheck_mend))
            except (OSError, ValueError, subprocess.SubprocessError):
                # Unknown tool identity prevents cache reuse and publication.
                return "", watch_key
        return key.hexdigest(), watch_key


def parent_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        stat = Path(f"/proc/{pid}/stat")
        return not stat.exists() or stat.read_text().rsplit(") ", 1)[1].split()[0] != "Z"
    except (ProcessLookupError, FileNotFoundError):
        return False
    except PermissionError:
        return True


def global_excludes_path(top: bytes) -> bytes:
    try:
        return run("git", "-C", top, "config", "--null", "--path", "--get", "core.excludesFile").removesuffix(b"\0")
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
    config = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return os.fsencode(Path(config) / "git/ignore")


def watch_stat_paths(inputs: TreeInputs, state: Path) -> list[bytes]:
    """Include directories that can gain inputs and files that can change Git's view."""
    top = inputs.real_top
    ignored = set(run("git", "-C", top, "ls-files", "-z", "--others", "--ignored",
                      "--directory", "--exclude-standard").split(b"\0"))
    tracked = run("git", "-C", top, "ls-files", "-z", "--cached").split(b"\0")
    excluded = os.fsencode(state.resolve())
    paths: set[bytes] = set()

    def add(path: bytes) -> None:
        while not os.path.lexists(path):
            path = os.path.dirname(path)
        paths.add(path)

    for folder, directories, files in os.walk(top):
        paths.add(folder)
        for name in directories.copy():
            full = os.path.join(folder, name)
            relative = os.path.relpath(full, top)
            if (name == b".git" or full == excluded or relative + b"/" in ignored
                    or (relative + b"/").startswith(inputs.own)):
                directories.remove(name)
            elif os.path.islink(full) and inputs.watched(relative):
                paths.add(full)
        for name in files:
            full = os.path.join(folder, name)
            relative = os.path.relpath(full, top)
            if (relative not in ignored and not relative.startswith(inputs.own)
                    and (name == b".gitignore" or inputs.watched(relative))):
                paths.add(full)
    for relative in tracked:
        if relative and not relative.startswith(inputs.own) and inputs.watched(relative):
            add(os.path.join(top, relative))
    git_paths: list[str | bytes] = ["HEAD", "index", "packed-refs", "info/exclude", "config", "config.worktree"]
    try:
        git_paths.append(run("git", "-C", top, "symbolic-ref", "-q", "HEAD").strip())
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
    for name in git_paths:
        add(run("git", "-C", top, "rev-parse", "--path-format=absolute", "--git-path", name).rstrip(b"\n"))
    if excludes := global_excludes_path(top):
        path = os.path.join(top, excludes)
        add(path)
        add(os.path.dirname(path))
        resolved = os.path.realpath(path)
        add(resolved)
        add(os.path.dirname(resolved))
    return sorted(paths)


def prepare_watch_stats(inputs: TreeInputs, start: Path) -> Path:
    state = Path(str(start) + ".stat")
    state.mkdir(exist_ok=True)
    paths = state / "next.paths"
    _ = paths.write_bytes(b"\0".join(watch_stat_paths(inputs, state)) + b"\0")
    with (state / "next.values").open("wb") as values:
        _ = subprocess.run([str(Path(__file__).with_suffix(".sh")), "--stat", str(paths)],
                           stdout=values, stderr=subprocess.DEVNULL, check=True)
    return state


def save_watch_stats(state: Path, inputs: TreeInputs) -> None:
    paths = state / "next.paths"
    covered = set(paths.read_bytes().split(b"\0"))
    if any(os.path.join(inputs.real_top, os.fsencode(path)) not in covered for path in inputs.watch_entries):
        (state / "values").unlink(missing_ok=True)
        return
    _ = paths.replace(state / "paths")
    _ = (state / "next.values").replace(state / "values")


def watch_stats(inputs: TreeInputs, start: Path) -> Path | None:
    try:
        return prepare_watch_stats(inputs, start)
    except (OSError, subprocess.SubprocessError):
        return None


def watch_interval() -> str:
    default = 5.0
    try:
        interval = float(os.environ.get("VERIFY_TREE_WATCH_S", str(default)))
    except ValueError:
        interval = default
    if not math.isfinite(interval) or interval <= 0:
        interval = default
    return format(Decimal(str(interval)), "f")


def stop_workload(registration: Path, parent: int) -> None:
    """Send TERM to the registered child or to the group it leads."""
    try:
        mode, pid_text, *supervisor = registration.read_text().split()
        pid = int(pid_text)
        if pid <= 1 or pid == parent or len(supervisor) > 1:
            return
        lineage = [pid, *(int(value) for value in supervisor), parent]
        for child, expected_parent in zip(lineage, lineage[1:]):
            if child <= 1 or child == expected_parent:
                return
            actual_parent = (read_process_parent(child).parent if sys.platform == "linux" else
                             int(run("ps", "-o", "ppid=", "-p", str(child))))
            if actual_parent != expected_parent:
                return
        if mode == "group" and os.getpgid(pid) == pid:
            send_process_group(pid, signal.SIGTERM)
        elif mode == "child":
            os.kill(pid, signal.SIGTERM)
    except (OSError, ValueError, subprocess.SubprocessError):
        # The child can exit before the watcher sends TERM.
        pass


def finish_watch(args: list[str], metadata: str) -> int:
    start_name, fired_file, parent_text = args[:3]
    start = Path(start_name)
    parent = int(parent_text)
    if not parent_alive(parent):
        return 3
    try:
        inputs = TreeInputs(args[3:], metadata)
        start_key = start.read_text().strip()
        if not start_key:
            return 3
        state = watch_stats(inputs, start)
        _, key = inputs.keys(cache=False)
        if not key:
            return 1
        if key == start_key:
            if state is not None:
                save_watch_stats(state, inputs)
            return 1
        if not parent_alive(parent):
            return 3
        start_entries = cast(dict[str, str], json.loads(Path(start_name + ".paths").read_text()))
        changed = next((path for path in sorted(start_entries.keys() | inputs.watch_entries.keys())
                        if start_entries.get(path) != inputs.watch_entries.get(path)), "")
        _ = Path(fired_file + ".path").write_text(changed + "\n")
        _ = Path(fired_file).write_text(key + "\n")
        stop_workload(Path(fired_file + ".workload"), parent)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 1
    return 0


def main(args: list[str]) -> int:
    if args[:1] == ["--recheck-mend"]:
        try:
            _ = lint_tool_versions(recheck_mend=True)
        except (OSError, ValueError, subprocess.SubprocessError):
            return 1
        return 0
    metadata = sys.stdin.read()
    if args[:2] == ["--watch-key", "--watch-finish"]:
        return finish_watch(args[2:], metadata)
    if args[0] in ("--key", "--watch-key"):
        mode, args = args[0], args[1:]
        paired = mode == "--key" and args[:1] == ["--with-tree-content"]
        if paired:
            args = args[1:]
        start = ""
        if args[:1] == ["--watch-start"]:
            start, args = args[1], args[2:]
        recheck_mend = args[:1] == ["--recheck-mend"]
        if recheck_mend:
            args = args[1:]
        lint_versions = args[:1] != ["--without-lint-versions"]
        if not lint_versions:
            args = args[1:]
        inputs = TreeInputs(args, metadata)
        state = watch_stats(inputs, Path(start)) if start else None
        cache, watched = inputs.keys(
            cache=mode == "--key", watch=bool(start) or mode == "--watch-key",
            lint_versions=lint_versions, recheck_mend=recheck_mend,
        )
        if start:
            _ = Path(start + ".paths").write_text(json.dumps(inputs.watch_entries))
            _ = Path(start + ".interval").write_text(watch_interval() + "\n")
            if state is not None:
                save_watch_stats(state, inputs)
            _ = Path(start).write_text(watched + "\n")
        print(cache if mode == "--key" else watched)
        if paired:
            print(inputs.tree_content_key)
        return 0
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
