#!/usr/bin/env python3
"""Read Mac claims without holding admission locks during a sweep."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, suppress
from dataclasses import dataclass, field
import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
import select
import shlex
import signal
import stat
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Protocol, cast

from scripts.lib import process_group

if TYPE_CHECKING:
    from scripts.lib import conf


class ClaimState(Protocol):
    lock: Path
    claims: Path


class HeldMacClaim(Protocol):
    record: Mapping[str, object]
    scope: object


class ClaimReader(Protocol):
    """The existing claim decoder and admission lock used by the lazy loader."""

    def state_paths(self, target: str = "") -> ClaimState: ...
    def locked(self, path: Path) -> AbstractContextManager[None]: ...
    def read_claims(self, paths: ClaimState) -> Sequence[HeldMacClaim]: ...
    def read_lost_mac_fences(self, paths: ClaimState) -> Sequence[HeldMacClaim]: ...


MIRROR_MARK = ".mac-test-mirror"
MIRROR_RECORD = ".copy-record.json"
MIRROR_SESSION = ".copy-session"
MIRROR_METADATA = (MIRROR_SESSION, MIRROR_MARK, MIRROR_RECORD)
MIRROR_REMOVAL_SUFFIX = ".copy-removing.json"
FIXED_RECEIVE_RECEIPT = "COPIES_FIXED_RECEIVE_RECEIPT"
MIRROR_LEASE_FDS = "COPIES_MIRROR_LEASE_FDS"
DIAGNOSTIC_FIELD_CHARS = 240
MIRROR_REFUSAL_KEY = "COPIES_MIRROR_REFUSAL_KEY"
MIRROR_REFUSAL_RESULT = "copies_mirror_refusal="


def mirror_refusal_command(command: str, key: str) -> str:
    """Request a separate refusal result from the mirror launcher."""
    return f"env {MIRROR_REFUSAL_KEY}={shlex.quote(key)} {command}"


def claim_display_field(value: str) -> str:
    """Clean and limit one claim field for display."""
    from scripts.lib.display_text import display_field

    return display_field(value)[:DIAGNOSTIC_FIELD_CHARS].rstrip()


def inherited_mirror_descriptors() -> tuple[int, ...]:
    """Carry the mirror lease through a remote Python entry point."""
    return tuple(int(value) for value in os.environ.get(MIRROR_LEASE_FDS, "").split(",") if value)


def read_mirror_record(path: Path) -> dict[str, object]:
    """Read mirror metadata or removal authority through the same decoder."""
    return cast(dict[str, object], json.loads(path.read_text()))


def mirror_local_path(path: str) -> Path:
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = Path.home() / candidate
    return candidate.absolute()


def mirror_lock_path(tree: Path) -> Path:
    # A sibling lock survives replacement or removal of the mirror itself.
    return tree.parent / ("." + tree.name + ".copy-lease")


def mirror_parent_lock_path(tree: Path) -> Path:
    """Keep the mirror lease outside a task parent that removal can delete."""
    from scripts.lib import copy_record

    real = tree.resolve()
    # A direct clone has no removable task parent. The build root can be directly under /.
    folder = real.parent if real.parent == copy_record.build_root() else real.parent.parent
    identity = hashlib.sha256(os.fsencode(real)).hexdigest()
    return folder / (".copy-parent-lease-" + identity)


def removal_authority_path(tree: Path) -> Path:
    return tree.parent / ("." + tree.name + MIRROR_REMOVAL_SUFFIX)


def record_lock_path(tree: Path) -> Path:
    return tree.parent / ("." + tree.name + ".copy-record.lock")


@dataclass(frozen=True)
class MirrorIdentity:
    """The host and configured path identify one mirror lease."""

    host: str
    path: str


@dataclass(frozen=True)
class HeldMirror:
    identity: MirrorIdentity
    session: str


@dataclass(frozen=True)
class RepositoryClaimHolder:
    """The session and work label of a repository claim."""

    session: str
    what: str


@dataclass(frozen=True)
class UnknownClaimHolder:
    """Removal is blocked without a known holder."""


type ClaimHolder = RepositoryClaimHolder | UnknownClaimHolder


@dataclass(frozen=True)
class UnknownWorktree:
    """The claim does not identify a work folder."""


@dataclass(frozen=True)
class WorktreeClaim:
    folder: Path | UnknownWorktree
    holder: ClaimHolder


def claim_worktrees(value: object) -> list[WorktreeClaim]:
    if not isinstance(value, list) or not value:
        raise ValueError("claim worktrees invalid")
    claims: list[WorktreeClaim] = []
    for entry in cast(list[object], value):
        if not isinstance(entry, dict):
            raise ValueError("claim worktree invalid")
        fields = cast(dict[str, object], entry)
        path = fields.get("path")
        session, what = fields.get("session", ""), fields.get("what", "")
        if not isinstance(session, str) or not isinstance(what, str):
            raise ValueError("worktree holder invalid")
        holder = RepositoryClaimHolder(session, what) if session.strip() else UnknownClaimHolder()
        if path is None:
            claims.append(WorktreeClaim(UnknownWorktree(), holder))
        elif isinstance(path, str) and "\0" not in path and Path(path).is_absolute():
            claims.append(WorktreeClaim(Path(path), holder))
        else:
            raise ValueError("claim worktree invalid")
    return claims


@dataclass(frozen=True)
class NoMatchingClaim:
    """No claim or mirror lease blocks this path."""


@dataclass(frozen=True)
class NoMirrorExemption:
    """Every active mirror lease protects its target."""


NO_MIRROR_EXEMPTION = NoMirrorExemption()


@dataclass(frozen=True)
class ClaimSnapshot:
    """Claims and mirror leases observed during one read."""

    repositories: frozenset[str]
    mirrors: tuple[HeldMirror, ...] = ()
    repository_holders: Mapping[str, RepositoryClaimHolder] = field(default_factory=dict[str, RepositoryClaimHolder])
    worktrees: tuple[WorktreeClaim, ...] = ()

    def clone_claim(self, canonical: Path, current: Path) -> ClaimHolder | NoMatchingClaim:
        if self.repositories and not self.worktrees:
            return UnknownClaimHolder()
        fallback: ClaimHolder | NoMatchingClaim = NoMatchingClaim()
        for claim in self.worktrees:
            if isinstance(claim.folder, UnknownWorktree):
                fallback = claim.holder
                continue
            try:
                resolved = Path(os.path.realpath(claim.folder, strict=os.path.ALLOW_MISSING))
            except (OSError, RuntimeError, ValueError):
                fallback = claim.holder
                continue
            if resolved.is_relative_to(canonical) or resolved.is_relative_to(current):
                return claim.holder
        return fallback

    def holds_checked_mirror(self, path: Path, current: Path, record: dict[str, object], *,
                             exemption: MirrorIdentity) -> bool:
        """Check a mirror with the record from its held directory."""
        repo = record.get("repo")
        if "*" in self.repositories or not isinstance(repo, str) or repo in self.repositories:
            return True
        for held in self.mirrors:
            if held.identity == exemption or held.identity.host != exemption.host:
                continue
            remote = mirror_local_path(held.identity.path)
            try:
                if path.is_relative_to(remote) or current.is_relative_to(remote.resolve()):
                    return True
            except (OSError, RuntimeError):
                return True
        return False

    def holds(self, target: str, mirror: Path, *,
              exemption: MirrorIdentity | NoMirrorExemption = NO_MIRROR_EXEMPTION) -> bool:
        return not isinstance(self.matching_claim(target, mirror, exemption=exemption), NoMatchingClaim)

    def matching_repository_claim(self, directory: int, layout: int | Path
                                  ) -> RepositoryClaimHolder | UnknownClaimHolder | NoMatchingClaim:
        """Check records and layout entries through directory descriptors."""
        if "*" in self.repositories:
            return UnknownClaimHolder()
        flags = os.O_RDONLY | os.O_DIRECTORY
        try:
            with ExitStack() as opened:
                current = directory
                ancestors: set[tuple[int, int]] = set()
                while True:
                    info = os.fstat(current)
                    identity = (info.st_dev, info.st_ino)
                    if identity in ancestors:
                        break
                    ancestors.add(identity)
                    try:
                        record = os.open(MIRROR_RECORD, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=current)
                    except FileNotFoundError:
                        current = os.open("..", flags | os.O_NOFOLLOW, dir_fd=current)
                        _ = opened.callback(os.close, current)
                        continue
                    with os.fdopen(record, encoding="utf-8") as source:
                        if not stat.S_ISREG(os.fstat(record).st_mode):
                            return UnknownClaimHolder()
                        fields = cast(object, json.load(source))
                    if not isinstance(fields, dict):
                        return UnknownClaimHolder()
                    name = cast(dict[str, object], fields).get("repo")
                    if not isinstance(name, str):
                        return UnknownClaimHolder()
                    if name in self.repositories:
                        return self.repository_holders.get(name, UnknownClaimHolder())
                    return NoMatchingClaim()

                if not self.repositories:
                    return NoMatchingClaim()
                if isinstance(layout, Path):
                    try:
                        layout = os.open(layout, flags)
                    except FileNotFoundError:
                        return NoMatchingClaim()
                    _ = opened.callback(os.close, layout)
                for name in self.repositories:
                    try:
                        claimed = os.stat(name, dir_fd=layout, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if stat.S_ISLNK(claimed.st_mode):
                        return UnknownClaimHolder()
                    if stat.S_ISDIR(claimed.st_mode) and (claimed.st_dev, claimed.st_ino) in ancestors:
                        return self.repository_holders.get(name, UnknownClaimHolder())
        except (OSError, ValueError):
            return UnknownClaimHolder()
        return NoMatchingClaim()

    def matching_claim(self, target: str, mirror: Path, *,
                       exemption: MirrorIdentity | NoMirrorExemption = NO_MIRROR_EXEMPTION
                       ) -> RepositoryClaimHolder | HeldMirror | UnknownClaimHolder | NoMatchingClaim:
        if "*" in self.repositories:
            return UnknownClaimHolder()
        try:
            path = Path(target).resolve(strict=True)
            for held in self.mirrors:
                if held.identity == exemption:
                    continue
                if isinstance(exemption, MirrorIdentity) and held.identity.host != exemption.host:
                    continue
                remote = mirror_local_path(held.identity.path)
                if path.is_relative_to(remote.resolve()):
                    return held if held.session.strip() else UnknownClaimHolder()
            directory = path if path.is_dir() else path.parent
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                return self.matching_repository_claim(descriptor, mirror)
            finally:
                os.close(descriptor)
        except (OSError, RuntimeError):
            return UnknownClaimHolder()


def read_claims(timeout: float, *, mirror_host: str = "", local_only: bool = False) -> ClaimSnapshot:
    """Read each required claim source before the deadline.

    With local_only, read only this machine's claims: a Mac sweep runs while natedev is offline (L2828 part 6).
    """
    from scripts.agents import worker_lifecycle
    from scripts.buildlog.store import host_name

    deadline = worker_lifecycle.effective_deadline(time.monotonic() + timeout)
    names: set[str] = set()
    mirrors: list[HeldMirror] = []
    holders: dict[str, RepositoryClaimHolder] = {}
    worktrees: list[WorktreeClaim] = []
    script = Path(__file__).resolve()
    commands = [[str(script.parents[1] / "lib/py"), str(script), "--serve", "--host", host_name()]]
    claim_host = "natedev"
    if not local_only and (host_name() != claim_host or mirror_host not in ("localhost", claim_host)):
        remote_source = script.read_text().replace(
            "from __future__ import annotations",
            "from __future__ import annotations\n"
            + "__file__ = __import__('os').path.expanduser('~/.claude/scripts/mac_test/floor_claims.py')",
            1,
        )
        commands.append(
            ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={max(1, int(timeout))}",
             "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=1", claim_host,
             f"~/.claude/scripts/lib/py -c {shlex.quote(remote_source)} --host {shlex.quote(host_name())}"])
    try:
        for command in commands:
            value = claim_reader_reply(command, deadline)
            if not isinstance(value, dict):
                raise ValueError("claim reply invalid")
            reply = cast(dict[str, object], value)
            repositories = reply.get("repositories")
            leases = reply.get("mirrors")
            raw_holders = reply.get("holders")
            reply_holders = cast(dict[str, object], raw_holders) if isinstance(raw_holders, dict) else {}
            if not isinstance(repositories, list) or not isinstance(leases, list):
                raise ValueError("claim reply invalid")
            for lease in cast(list[object], leases):
                if not isinstance(lease, dict):
                    raise ValueError("mirror lease invalid")
                fields = cast(dict[str, object], lease)
                host, path, session = fields.get("host"), fields.get("path"), fields.get("session")
                if not isinstance(host, str) or not isinstance(path, str) or not isinstance(session, str):
                    raise ValueError("mirror lease invalid")
                mirrors.append(HeldMirror(MirrorIdentity(host, path), session))
            fallback: ClaimHolder = UnknownClaimHolder()
            for name in cast(list[object], repositories):
                if not isinstance(name, str) or (name != "*" and (Path(name).name != name or name in (".", ".."))):
                    raise ValueError("claim scope invalid")
                names.add(name)
                holder = reply_holders.get(name)
                if isinstance(holder, dict):
                    fields = cast(dict[str, object], holder)
                    session, what = fields.get("session"), fields.get("what")
                    if name != "*" and isinstance(session, str) and session.strip() and isinstance(what, str):
                        fallback = RepositoryClaimHolder(session, what)
                        _ = holders.setdefault(name, fallback)
            if "worktrees" in reply:
                worktrees.extend(claim_worktrees(reply["worktrees"]))
            elif repositories:
                worktrees.append(WorktreeClaim(UnknownWorktree(), fallback))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        names = {"*"}
    if "*" in names:
        return ClaimSnapshot(frozenset(names), tuple(mirrors))
    return ClaimSnapshot(frozenset(names), tuple(mirrors), holders, tuple(worktrees))


def claim_reader_reply(command: list[str], deadline: float) -> object:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(command, 0)
    # Keep time to kill and reap the reader within the same deadline.
    reply_deadline = deadline - min(0.25, remaining / 10)
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, start_new_session=True)
    output = process.stdout
    assert output is not None
    try:
        line = bytearray()
        while True:
            remaining = reply_deadline - time.monotonic()
            if remaining <= 0 or not select.select([output], [], [], remaining)[0]:
                raise subprocess.TimeoutExpired(command, max(0, remaining))
            chunk = os.read(output.fileno(), 65536)
            before_newline, newline, _ = chunk.partition(b"\n")
            line.extend(before_newline)
            if newline or not chunk:
                break
        if process.wait(timeout=max(0, reply_deadline - time.monotonic())) != 0:
            raise ValueError("claim reader failed")
        return cast(object, json.loads(line))
    finally:
        try:
            if process.poll() is None:
                try:
                    process_group.send_process_group(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    with suppress(ProcessLookupError):
                        process.kill()
                _ = process.wait(timeout=max(0, deadline - time.monotonic()))
        finally:
            output.close()
            if process.stdin is not None:
                process.stdin.close()


@dataclass(frozen=True)
class ClaimSources:
    """The Mac targets whose claims a reader needs, and the hosts of the other Macs."""

    targets: tuple[str, ...]
    other_hosts: frozenset[str] = frozenset()


# macOS gives this name to each Mac with no name of its own, so it identifies no Mac.
SHARED_MAC_HOST = "Mac"


def mac_target_hosts(registry: conf.ConfigRead) -> dict[str, tuple[str, ...]]:
    """Give the host names of each Mac target."""
    from scripts.build_targets import target_config
    from scripts.buildlog import record

    values = registry.values()
    return {name: record._target_hosts(values, name) for name in target_config.macos_names(registry)}


def own_mac_targets(hosts: Mapping[str, tuple[str, ...]], host: str) -> tuple[str, ...]:
    """Give the targets of the Mac with this host name."""
    return tuple(name for name, aliases in hosts.items() if host in aliases and host != SHARED_MAC_HOST)


def unconfigured_claim_targets(registry: conf.ConfigRead) -> tuple[str, ...]:
    """Give each target with saved claims that the registry does not name as a Linux target."""
    from scripts.build_targets import target_config

    values = registry.values()
    root = target_config.build_targets_state_root()
    return tuple(sorted(folder.name for folder in (root.iterdir() if root.is_dir() else ())
                        if values.get(f"platform.{folder.name}") != "linux"
                        and any(any((folder / records).glob("*")) for records in ("claims", "lost-mac-fences"))))


def claim_sources(host: str) -> ClaimSources:
    """A Mac reads the claims of its own target. Each other reader takes the claims of every Mac (List 2782).

    A Mac that `targets` or the registry does not name can still hold a claim, so its saved claims count too.
    """
    from scripts.build_targets import target_config

    registry = target_config.read_registry(repository_if_fixture_missing=True)
    # An empty name reads the state folder of MAC_TARGET with no registry entry.
    names = {"" if name == target_config.MAC_TARGET else name: hosts
             for name, hosts in mac_target_hosts(registry).items()}
    own = own_mac_targets(names, host)
    if not own:
        return ClaimSources(tuple(dict.fromkeys((*names, *unconfigured_claim_targets(registry)))))
    return ClaimSources(own, frozenset(alias for name, hosts in names.items() if name not in own for alias in hosts))


def serve(host: str = "") -> int:
    """Use the claim writer's lock and decoder without deleting stale records."""
    from scripts.build_targets.target_config import ssh_target_state_directory
    from scripts.mac_test.claim_state import StatePaths

    mac_test = cast(ClaimReader, cast(object, import_module('scripts.mac_test.mac_test')))

    sources = claim_sources(host)
    held_remote_mirrors = cast(Callable[[], tuple[HeldMirror, ...]],
        import_module("scripts.copies.remote_copy_records").held_remote_mirrors)
    names: set[str] = set()
    holders: dict[str, dict[str, str]] = {}
    worktrees: list[dict[str, str]] = []
    leases: dict[HeldMirror, None] = {}
    for target in sources.targets:
        # Hold one lock at a time, so two targets cannot block each other.
        paths = (StatePaths(ssh_target_state_directory(target), target) if target
                 else mac_test.state_paths(target))
        with mac_test.locked(paths.lock):
            if paths.claims.exists():
                with os.scandir(paths.claims) as entries:
                    _ = list(entries)
            leases.update(dict.fromkeys(held_remote_mirrors()))
            claims = mac_test.read_claims(paths)
            fences = mac_test.read_lost_mac_fences(paths)
            for index, claim in enumerate((*claims, *fences)):
                record = claim.record
                # A fence or a remote job can outlive its owner.
                live = index >= len(claims) or "remote_host" in record
                if not live:
                    try:
                        os.kill(int(cast(int, record["pid"])), 0)
                        live = True
                    except ProcessLookupError:
                        pass
                    except OSError:
                        live = True
                if live:
                    name: object = getattr(claim.scope, "name", "*")
                    if not isinstance(name, str) or name == "*":
                        names.add("*")
                        continue
                    names.add(name)
                    entry: dict[str, str] = {}
                    path = record.get("worktree")
                    if isinstance(path, str) and "\0" not in path and Path(path).is_absolute():
                        entry["path"] = path
                    session = record.get("holder_session") or record.get("submitting_session")
                    what = record.get("what")
                    if isinstance(session, str) and isinstance(what, str):
                        clean_session = claim_display_field(session)
                        if clean_session:
                            holder = {"session": clean_session, "what": claim_display_field(what)}
                            _ = holders.setdefault(name, holder)
                            entry.update(holder)
                    worktrees.append(entry)
    mirrors = [{"host": held.identity.host, "path": held.identity.path, "session": claim_display_field(held.session)}
               for held in leases if held.identity.host not in sources.other_hosts]
    reply: dict[str, object] = {"repositories": sorted(names), "mirrors": mirrors}
    if worktrees and "*" not in names:
        reply["worktrees"] = worktrees
    if holders and "*" not in names:
        reply["holders"] = holders
    print(json.dumps(reply), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(serve(sys.argv[-1] if "--host" in sys.argv[:-1] else ""))
