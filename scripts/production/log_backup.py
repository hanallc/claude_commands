#!/usr/bin/env python3
"""Save production files locally and publish their history to the Mac."""

from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import fcntl
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from types import FrameType
from enum import Enum
from functools import cache

from scripts.agents import remote
from scripts.alerts import switch
from scripts.lib import conf, git_files
from scripts.lib.atomic_file import create_text_atomic, prepared_replacement, sync_folder, write_text_atomic
from scripts.lib.process_group import run_process_group
from scripts.message import session_send
from scripts.production import duty_alert, showrunners, staff
from scripts.production.production_doc import (
    EnrolledPaths, Refusal, production_backup_checkout, production_backup_root, read_production, resolve_production_paths,
    staged_notes_directory,
)
from scripts.production.production_names import BACKUP_DOCUMENT_DIRECTORY, BACKUP_ROOT, LEGACY_COPIES, MAC_BACKUP_REPOSITORY


SNAPSHOT_FOLDERS = (BACKUP_DOCUMENT_DIRECTORY, "log", "notes")
BACKUP_BRANCH = "refs/heads/main"
# A peer that stops answering ends ssh in about a minute, so the backup lock never stays held.
SSH_OPTIONS = ("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=15",
               "-o", "ServerAliveCountMax=4")
BACKUP_MARKER = ".production-backup"
PEER_STATUS = "log_backup-status="
SETUP_READY = "log_backup-setup-ready="
SETUP_FAILED = "log_backup-setup-failed="
BACKUP_MARKER_TEXT = "production backup checkout\n"
HOURLY_ACTIVE = ".hourly-active"
FAILURE_ALERT_TEXT = "The hourly production backup failed. Read ~/.local/state/notifier/production-backup/run.log."
# A Mac step error with one of these texts means the Mac did not answer, so the run skips the other Mac pushes.
MAC_UNREACHABLE = re.compile(r"ssh: connect to host|timed out|No route to host|Could not resolve hostname|passed its \d+ s limit")


class MacMirrorFailed(OSError):
    """A Mac mirror step failed. The local backup is saved, and the failure alone sends no alert."""


class NoStagedNotes(Enum):
    ABSENT = "the production has no staged notes directory"


@dataclass(frozen=True)
class BackupSources:
    document: Path
    log: Path
    notes: Path | NoStagedNotes


@dataclass(frozen=True)
class BackupMirror:
    """One production's bare repository on the Mac; collect repacks it."""
    destination: str
    collect: Callable[[], None]
    ssh: tuple[str, ...] = SSH_OPTIONS


@dataclass(frozen=True)
class MirrorSetup:
    """The result of one setup call: the backups whose mirror is ready, and the error of each other backup."""
    ready: frozenset[staff.StaffId]
    failures: Mapping[staff.StaffId, str]


@dataclass(frozen=True)
class MacPeer:
    """The Mac steps of a run; prepare and measure each cover all backups in one call."""
    mirror: Callable[[staff.StaffId], BackupMirror]
    prepare: Callable[[Sequence[staff.StaffId]], MirrorSetup]
    measure: Callable[[Sequence[staff.StaffId]], str]


@cache
def step_timeout() -> int:
    """Seconds each git, ssh or du step may take, from production_backup.conf."""
    return conf.read("production_backup").whole("command_timeout_seconds")


def limited(arguments: tuple[str, ...], env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run one step with the step limit; past it, end the step's process group and raise OSError."""
    timeout = step_timeout()
    # Its own process group, so a step past its limit ends with every child, such as the ssh of a push.
    try:
        return run_process_group(arguments, timeout=timeout, env=env)
    except subprocess.TimeoutExpired as error:
        raise OSError(f"{arguments[0]} passed its {timeout} s limit") from error


def command(*arguments: str, env: Mapping[str, str] | None = None) -> str:
    result = limited(arguments, env)
    if result.returncode:
        raise OSError(result.stderr.strip() or f"{arguments[0]} exited with code {result.returncode}")
    return result.stdout.strip()


def on_peer(peer: str, script: str, ssh: tuple[str, ...] = SSH_OPTIONS) -> str:
    """Run a shell script on the peer and return its output; the status line it prints decides, not ssh.

    ssh to the Mac always exits 0 (Tailscale SSH runs each command under login).
    """
    result = limited((*ssh, peer, f"(\n{script}\n)\nprintf '\\n{PEER_STATUS}%s\\n' \"$?\""))
    body, _, status = result.stdout.rstrip("\n").rpartition("\n")
    if result.returncode or status != f"{PEER_STATUS}0":
        raise OSError(result.stderr.strip() or f"{peer}: the script ended with {status or 'no status line'}")
    return body.strip()


def git(repository: Path, *arguments: str) -> str:
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    return command("git", "-C", str(repository), "-c", "gc.auto=0", "-c", "core.autocrlf=false",
                   "-c", "core.hooksPath=/dev/null", *arguments, env=environment)


def _check_directory(path: Path) -> None:
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise OSError(f"{path}: expected a private backup directory")


def _check_backup_marker(repository: Path) -> None:
    _check_directory(repository.parent)
    _check_directory(repository)
    marker = repository / BACKUP_MARKER
    if marker.is_symlink() or not marker.is_file() or marker.read_text() != BACKUP_MARKER_TEXT:
        raise OSError(f"{repository}: no production backup marker")


def _check_backup_checkout(repository: Path) -> None:
    _check_backup_marker(repository)
    git_dir = repository / ".git"
    _check_directory(git_dir)
    _check_directory(git_dir / "info")
    checkout = git_files.at(repository)
    if checkout.git_dir != git_dir.resolve() or checkout.common_dir != checkout.git_dir:
        raise OSError(f"{repository}: expected a separate backup Git repository")


def _prepare_backup_checkout(repository: Path) -> None:
    _check_directory(repository.parent)
    _check_directory(repository)
    repository.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not any(repository.iterdir()):
        write_text_atomic(repository / BACKUP_MARKER, BACKUP_MARKER_TEXT, new_file_mode=0o600)
    _check_backup_marker(repository)
    git_dir = repository / ".git"
    _check_directory(git_dir)
    if not git_dir.exists():
        _ = git(repository, "init", "--initial-branch=main")
    _check_backup_checkout(repository)


@contextmanager
def _backup_lock(root: Path) -> Generator[None]:
    _check_directory(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(root / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)


def _save_legacy_copy(target: Path, content: bytes) -> None:
    with prepared_replacement(target, content, mode=0o600) as temporary:
        os.link(temporary, target, follow_symlinks=False)
    sync_folder(target.parent)


def _copy_legacy_logs(source: Path, destination: Path) -> None:
    if not os.path.lexists(source):
        return
    _check_directory(source)
    _check_directory(destination.parent)
    _check_directory(destination)
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    sync_folder(destination.parent.parent)
    sync_folder(destination.parent)
    for entry in source.iterdir():
        target = destination / entry.name
        if entry.is_symlink() or not entry.is_file() or target.is_symlink():
            raise OSError(f"{entry}: legacy LOG backup must be a regular file")
        content = entry.read_bytes()
        if target.exists():
            if target.is_file() and target.read_bytes() == content:
                continue
            raise OSError(f"{target}: legacy LOG backup differs from {entry}")
        _save_legacy_copy(target, content)
        if target.read_bytes() != content or entry.read_bytes() != content:
            raise OSError(f"{entry}: cannot verify the legacy LOG copy")


def backup_during_check(root: Path, state: Path, reference: str) -> None:
    """Keep dated LOG copies until the hourly job verifies migration."""
    marker = root / HOURLY_ACTIVE
    if not marker.is_symlink() and marker.is_file():
        return
    with _backup_lock(root):
        if not marker.is_symlink() and marker.is_file():
            return
        owner = showrunners.owner_for(reference, staff.authority_snapshot())
        if not isinstance(owner.doc, staff.LiveDoc) or owner.doc.machine != remote.local_machine():
            return
        production = read_production(owner)
        try:
            content = production.log.read_bytes()
        except FileNotFoundError:
            return
        if not content.strip():
            return
        directory = state / production.owner.id / LEGACY_COPIES
        _check_directory(directory.parent)
        _check_directory(directory)
        kept = sorted(directory.glob("log-*.md"))
        if kept and kept[-1].read_bytes() == content:
            return
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(production.zone).strftime("%Y%m%dT%H%M%S%f")
        target = directory / f"log-{stamp}.md"
        _save_legacy_copy(target, content)


def preserve_legacy_logs(state: Path, owner: staff.StaffId) -> None:
    """Verify and remove old LOG copies before cleanup removes their state."""
    root = production_backup_root()
    source = state / owner / LEGACY_COPIES
    with _backup_lock(root):
        if os.path.lexists(source):
            _check_directory(source.parent)
            _copy_legacy_logs(source, root / owner / LEGACY_COPIES)
            shutil.rmtree(source)
            sync_folder(source.parent)


def production_sources(row: staff.StaffRow, doc: Path) -> BackupSources:
    paths = resolve_production_paths(doc)
    if isinstance(paths, EnrolledPaths):
        return BackupSources(paths.live_doc, paths.log, paths.notes)
    production = read_production(row)
    notes = staged_notes_directory(production.doc)
    return BackupSources(production.doc, production.log, notes if notes is not None else NoStagedNotes.ABSENT)


def backup(sources: BackupSources, repository: Path) -> None:
    """Copy the selected files and commit their exact bytes when they change."""
    if not sources.document.is_file() or not sources.log.is_file():
        raise OSError("production document or LOG is missing")
    notes = sources.notes
    if isinstance(notes, Path):
        if notes.exists() and not notes.is_dir():
            raise OSError(f"{notes}: expected a notes directory")
        if any(path.name.casefold() == ".git" for path in notes.rglob("*")):
            raise OSError(f"{notes}: nested Git metadata cannot be backed up")
    _prepare_backup_checkout(repository)
    # Override attributes in the snapshot so a checkout restores the same bytes.
    write_text_atomic(repository / ".git/info/attributes", "* -filter -text -ident -working-tree-encoding -crlf\n")
    for folder in SNAPSHOT_FOLDERS:
        target = repository / folder
        if target.exists():
            shutil.rmtree(target)
        if folder == "notes":
            if isinstance(notes, Path) and notes.is_dir():
                _ = shutil.copytree(notes, target, symlinks=True)
        else:
            source = sources.document if folder == BACKUP_DOCUMENT_DIRECTORY else sources.log
            target.mkdir()
            _ = shutil.copyfile(source, target / source.name)
    # Include tracked paths that disappeared and exclude incidental files.
    tracked = git(repository, "ls-files", "--", *SNAPSHOT_FOLDERS)
    selected = tuple(folder for folder in SNAPSHOT_FOLDERS if (repository / folder).exists()
                     or any(path.startswith(folder + "/") for path in tracked.splitlines()))
    _ = git(repository, "add", "-A", "-f", "--", *selected)
    if git(repository, "diff", "--cached", "--name-only"):
        _ = git(repository, "-c", "user.name=Production Backup", "-c", "user.email=backup@localhost",
                "commit", "-m", "Save production files")


def mirror_setup(home: str, root: PurePosixPath, identity: staff.StaffId) -> str:
    """Make the bare mirror if absent: owner-only folders, no symbolic link on the path, no rewrites, deletes or auto gc."""
    def under_home(path: PurePosixPath) -> str:
        return f"{home}/{shlex.quote(path.as_posix())}"

    parents = " ".join(under_home(parent) for parent in reversed(root.parents) if parent.parts)
    private = " ".join(under_home(path) for path in (root, root / identity, root / identity / MAC_BACKUP_REPOSITORY))
    repository = under_home(root / identity / MAC_BACKUP_REPOSITORY)
    return "\n".join((
        "set -eu", "umask 077",
        f"for entry in {parents} {private}; do",
        '  if [ -L "$entry" ]; then echo "log_backup: $entry is a symbolic link" >&2; exit 1; fi',
        '  [ -d "$entry" ] || mkdir -- "$entry"', "done",
        # No "--": the Mac's chmod reads each word after the mode as a path. Each entry is absolute.
        f"for entry in {private}; do", '  chmod 0700 "$entry"', "done",
        f"[ -f {repository}/HEAD ] || git init --quiet --bare --initial-branch=main {repository}",
        *(f"git --git-dir={repository} config {name} {value}" for name, value in (
            ("receive.denyNonFastForwards", "true"), ("receive.denyDeletes", "true"),
            ("receive.autogc", "false"), ("gc.auto", "0"))),
    ))


@contextmanager
def shared_connection(peer: str) -> Generator[tuple[str, ...]]:
    """Yield ssh options that share one connection to the peer, and close that connection at the end.

    A new ssh session to the Mac takes about 3 s; a session on the shared connection takes about 1 s.
    """
    with tempfile.TemporaryDirectory(prefix="log_backup-") as folder:
        # A short socket name keeps the path inside the Unix socket path limit.
        path = f"ControlPath={folder}/c"
        # Past the step limit with no session, the connection closes itself, also after a killed run.
        ssh = (*SSH_OPTIONS, "-o", "ControlMaster=auto", "-o", path, "-o", f"ControlPersist={step_timeout()}")
        try:
            yield ssh
        finally:
            with suppress(OSError):
                _ = limited((*SSH_OPTIONS, "-o", path, "-O", "exit", peer))


def isolated_setup(script: str, identity: staff.StaffId) -> str:
    """Run one backup's setup in its own subshell, so its failure stops no other setup; print its result line."""
    name = shlex.quote(identity)
    # A plain statement, not an if condition: sh ignores set -e inside a tested command.
    return "\n".join((
        f"error=$( ( {script}\n) 2>&1 >/dev/null )",
        # Not "status": zsh, the Mac login shell, keeps that name read-only.
        "setup_status=$?",
        f"if [ \"$setup_status\" -eq 0 ]; then printf '%s%s\\n' {SETUP_READY} {name}",
        f"else printf '%s%s: %s\\n' {SETUP_FAILED} {name} \"$(printf '%s' \"$error\" | tr '\\n' ' ')\"; fi",
    ))


def read_mirror_setup(output: str) -> MirrorSetup:
    """Read the result lines of isolated_setup. A backup with no ready line gets no push."""
    ready: set[staff.StaffId] = set()
    failures: dict[staff.StaffId, str] = {}
    for line in output.splitlines():
        if line.startswith(SETUP_READY):
            ready.add(staff.StaffId(line.removeprefix(SETUP_READY)))
        elif line.startswith(SETUP_FAILED):
            identity, _, error = line.removeprefix(SETUP_FAILED).partition(": ")
            failures[staff.StaffId(identity)] = error.strip() or "the setup failed"
    return MirrorSetup(frozenset(ready), failures)


def mac_peer(peer: str, ssh: tuple[str, ...]) -> MacPeer:
    def remote_path(identity: staff.StaffId) -> str:
        return '"$HOME"/' + shlex.quote((BACKUP_ROOT / identity / MAC_BACKUP_REPOSITORY).as_posix())

    def mirror(identity: staff.StaffId) -> BackupMirror:
        path = remote_path(identity)

        def collect() -> None:
            _ = on_peer(peer, f"test -d {path}/objects && git --git-dir={path} gc --no-prune", ssh)

        return BackupMirror(f"{peer}:{(BACKUP_ROOT / identity / MAC_BACKUP_REPOSITORY).as_posix()}", collect, ssh)

    def prepare(identities: Sequence[staff.StaffId]) -> MirrorSetup:
        root = PurePosixPath(BACKUP_ROOT.as_posix())
        return read_mirror_setup(on_peer(peer, "\n".join(
            isolated_setup(mirror_setup('"$HOME"', root, identity), identity) for identity in identities), ssh))

    def measure(identities: Sequence[staff.StaffId]) -> str:
        return on_peer(peer, f"du -sk -- {' '.join(remote_path(identity) for identity in identities)}", ssh)

    return MacPeer(mirror, prepare, measure)


def _repack_marker(repository: Path, location: str) -> Path:
    return repository / ".git" / f"backup-repack-{location}"


def _repack_due(repository: Path, location: str, total: int, repack_after_commits: int) -> bool:
    try:
        previous = int(_repack_marker(repository, location).read_text(encoding="utf-8"))
    except FileNotFoundError:
        previous = 0
    return total - previous >= repack_after_commits


def _history(repository: Path) -> tuple[str, int]:
    """The tip of the backup branch and its commit count."""
    _check_backup_checkout(repository)
    tip = git(repository, "log", "-1", "--format=%H", BACKUP_BRANCH)
    return tip, int(git(repository, "rev-list", "--count", tip))


def publish_local(repository: Path, repack_after_commits: int) -> None:
    """Repack the local history when due and print its size."""
    _, total = _history(repository)
    repack = _repack_due(repository, "local", total, repack_after_commits)
    if repack:
        _ = git(repository, "gc", "--no-prune")
    size = command("du", "-sk", "--", str(repository))
    if repack:
        write_text_atomic(_repack_marker(repository, "local"), f"{total}\n")
    print(f"local: {size}", flush=True)


def publish_mac(repository: Path, mirror: BackupMirror, repack_after_commits: int) -> None:
    """Push the tip to the prepared Mac mirror and repack the mirror when due."""
    tip, total = _history(repository)
    repack = _repack_due(repository, "mac", total, repack_after_commits)
    try:
        _ = git(repository, "-c", f"core.sshCommand={shlex.join(mirror.ssh)}",
                "push", "--", mirror.destination, f"{tip}:{BACKUP_BRANCH}")
        if repack:
            mirror.collect()
    except OSError as error:
        raise MacMirrorFailed(str(error)) from error
    if repack:
        write_text_atomic(_repack_marker(repository, "mac"), f"{total}\n")


def publish_all_mac(published: Sequence[tuple[staff.StaffId, Path]], peer: MacPeer, repack_after_commits: int) -> int:
    """Push each backup with one Mac setup call and one Mac size call for all; return the count of local failures."""
    if not published:
        return 0
    try:
        setup = peer.prepare([identity for identity, _ in published])
    except OSError as error:
        print(f"log_backup: Mac mirror: {error}", file=sys.stderr)
        return 0
    failures = 0
    pushed: list[staff.StaffId] = []
    mac_answers = True
    for identity, repository in published:
        if not mac_answers:
            print(f"log_backup: {identity}: Mac mirror skipped: the Mac did not answer", file=sys.stderr)
            continue
        if identity not in setup.ready:
            error = setup.failures.get(identity, "the setup gave no result")
            print(f"log_backup: {identity}: Mac mirror: setup: {error}", file=sys.stderr)
            continue
        try:
            publish_mac(repository, peer.mirror(identity), repack_after_commits)
            pushed.append(identity)
        except MacMirrorFailed as error:
            print(f"log_backup: {identity}: Mac mirror: {error}", file=sys.stderr)
            mac_answers = MAC_UNREACHABLE.search(str(error)) is None
        except (OSError, ValueError) as error:
            print(f"log_backup: {identity}: {error}", file=sys.stderr)
            failures += 1
    if pushed:
        try:
            for line in peer.measure(pushed).splitlines():
                print(f"mac: {line}", flush=True)
        except OSError as error:
            print(f"log_backup: Mac mirror: {error}", file=sys.stderr)
    return failures


def backup_all(root: Path, state: Path, record: staff.StaffSnapshot, peer: MacPeer, repack_after_commits: int, *,
               hourly: bool = False) -> int:
    standard_root = production_backup_root()
    failures = 0
    published: list[tuple[staff.StaffId, Path]] = []
    with _backup_lock(root):
        owners = {row.id: row for row in record.find(kind="showrunner")
                  if isinstance(row.doc, staff.LiveDoc) and row.doc.machine == remote.local_machine()}
        identities = owners.keys() | {staff.StaffId(path.name) for path in root.iterdir() if path.is_dir()}
        identities |= {staff.StaffId(path.parent.name) for path in state.glob(f"*/{LEGACY_COPIES}")}
        for identity in sorted(identities):
            if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", identity):
                continue
            repository = root / production_backup_checkout(identity).relative_to(standard_root)
            folder = repository.parent
            try:
                _copy_legacy_logs(state / identity / LEGACY_COPIES, folder / LEGACY_COPIES)
                owner = owners.get(identity)
                if owner is not None and isinstance(owner.doc, staff.LiveDoc):
                    backup(production_sources(owner, owner.doc.path), repository)
            except (OSError, ValueError, Refusal) as error:
                print(f"log_backup: {identity}: {error}", file=sys.stderr)
                failures += 1
            if (repository / ".git").is_dir():
                try:
                    publish_local(repository, repack_after_commits)
                    published.append((identity, repository))
                except (OSError, ValueError) as error:
                    print(f"log_backup: {identity}: {error}", file=sys.stderr)
                    failures += 1
        # The Mac steps follow the local ones, so one setup call and one size call cover every backup.
        failures += publish_all_mac(published, peer, repack_after_commits)
        if hourly and not failures:
            _ = create_text_atomic(root / HOURLY_ACTIVE, "legacy LOG migration verified\n")
    return int(failures != 0)


def failure_alert() -> tuple[str, ...]:
    """The send.py arguments of the failure alert, from production_backup.conf."""
    settings = conf.read("production_backup")
    recipient = duty_alert.configured(settings, "failure_alert_recipient")
    return ("--to", recipient.address, "--program", "--from", "production-backup",
            "--key", "production-backup-failed",
            "--repeat-minutes", str(settings.whole("failure_alert_repeat_minutes")),
            "--text", recipient.message(FAILURE_ALERT_TEXT))


# The Production backup row on the Alerts page (scripts/alerts/registry.py).
BACKUP_ALERT = 43


def alert_failure() -> None:
    """Tell the configured session while the hourly backup fails; a failed send prints one line."""
    if not switch.allowed(BACKUP_ALERT):
        return
    scripts = Path(__file__).resolve().parents[1]
    try:
        result = limited(tuple(session_send.send_argv(
            *failure_alert(), urgent=False, send_script=scripts / "message/send.py", python_interpreter=scripts / "lib/py",
        )))
    except (OSError, ValueError) as error:
        print(f"log_backup: the failure alert did not send: {error}", file=sys.stderr)
        return
    if result.returncode:
        print(f"log_backup: the failure alert did not send: exit {result.returncode}", file=sys.stderr)


def main(arguments: list[str]) -> int:
    if arguments != ["--hourly"]:
        return run(arguments)
    late = False

    def time_limit(_signal: int, _frame: FrameType | None) -> None:
        # The notifier sends TERM at its time limit and waits. Let the run finish: a killed git or ssh
        # step can leave a lock or a half-made checkout. Each step has its own limit (step_timeout).
        nonlocal late
        late = True

    previous = signal.signal(signal.SIGTERM, time_limit)
    try:
        failed = run(arguments)
        # The run is over: a later TERM changes nothing and cannot end the process before the alert.
        _ = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if late:
            print("log_backup: the run passed the notifier time limit", file=sys.stderr)
        if failed or late:
            alert_failure()
    finally:
        _ = signal.signal(signal.SIGTERM, previous)
    return int(failed != 0 or late)


def run(arguments: list[str]) -> int:
    if len(arguments) > 1 or (arguments and arguments[0].startswith("-") and arguments != ["--hourly"]):
        print("usage: log_backup.py [--hourly | <production>]", file=sys.stderr)
        return 2
    try:
        root = production_backup_root()
        state = Path(os.environ.get("SHOWRUNNER_STATE_DIR") or Path.home() / ".local/state/showrunner")
        if arguments and arguments != ["--hourly"]:
            backup_during_check(root, state, arguments[0])
            return 0
        if sys.platform != "linux":
            print("log_backup: run this job on natedev", file=sys.stderr)
            return 1
        peer = remote.other_machine()
        repack_after_commits = conf.read("production_backup").whole("repack_after_commits")
        with shared_connection(peer) as ssh:
            return backup_all(root, state, staff.local_snapshot(), mac_peer(peer, ssh),
                              repack_after_commits, hourly=arguments == ["--hourly"])
    except BlockingIOError:
        print("log_backup: another backup is active", file=sys.stderr)
        return 1
    except (OSError, ValueError, Refusal, staff.StaffRefused, staff.StaffUnreadable) as error:
        print(f"log_backup: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
