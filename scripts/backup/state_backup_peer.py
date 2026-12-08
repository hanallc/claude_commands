"""Back up test-role recovery state to the Mac and restore assignments."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from enum import Enum
from hashlib import file_digest, sha256
from io import BytesIO
import json
from math import ceil
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import stat
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from typing import cast

from scripts.accounts import moves
from scripts.agents.staff_record import valid_staff_id
from scripts.backup.state_backup import (SHA256, BackupRefused, archive_checksum, checksum_path, extract_archive,
                                         private_file, settings, stage_file, verified_archive)
from scripts.direct import pass_record, phase_reservation, progress_history, recorder_state
from scripts.lib import conf, file_lock, machines, unit_runs
from scripts.lib.atomic_file import sync_folder
from scripts.mac_test import eligibility
from scripts.production import session_staff, staff
from scripts.production.development_roles import is_test_role


PEER_ARCHIVE = re.compile(r"test-roles-([0-9]{12})\.tar\.gz")
PEER_MANIFEST = "manifest.json"
RECOVERY_SCOPE = "recovery.json"

MAC_BACKUP_FOLDER = """\
set -eu
umask 077
case "$1" in
    '~/'*) test ! -L "$HOME" || exit 4; cd -P "$HOME"; remaining=${1#??} ;;
    /*) cd /; remaining=${1#/} ;;
    *) exit 4 ;;
esac
while test -n "$remaining"; do
    part=${remaining%%/*}
    case "$remaining" in
        */*) remaining=${remaining#*/} ;;
        *) remaining= ;;
    esac
    case "$part" in
        ''|.) continue ;;
        ..) exit 4 ;;
    esac
    test ! -L "./$part" || exit 4
    if test ! -d "./$part"; then
        if test "${create_backup_folder-1}" = 0; then
            test ! -e "./$part" || exit 4
            exit 0
        fi
        mkdir -m 700 "./$part"
    fi
    test ! -L "./$part" && test -d "./$part" || exit 4
    expected="${PWD%/}/$part"
    cd -P "./$part"
    test "$PWD" = "$expected" || exit 4
done
"""

VERIFY_PEER_ARCHIVE = """\
verified_archive() {
    test -f "./$1" && test ! -L "./$1" || return 1
    test -f "./$1.sha256" && test ! -L "./$1.sha256" || return 1
    test "$(cat "./$1.sha256")" = "$2" || return 1
    verified_hash=$(shasum -a 256 "./$1") || return 1
    test "${verified_hash%% *}  $1" = "$2"
}
"""

PEER_PROBE = "create_backup_folder=0\n" + MAC_BACKUP_FOLDER + VERIFY_PEER_ARCHIVE + """\
while IFS= read -r expected; do
    verified_archive "${expected#*  }" "$expected" || break
    printf '%s\\n' "$expected"
done
"""

# Check the staged archive before publication. Publish its checksum first.
PEER_RECEIVE = """\
set -eu
mac_home=$(cd -P "$HOME" && pwd)
peer_folder="${mac_home%/}/${1#??}"
case "$5" in
    '~/'*) aws_folder="${mac_home%/}/${5#??}" ;;
    /*) aws_folder=$5 ;;
    *) exit 4 ;;
esac
case "$peer_folder/" in "$aws_folder/"*) exit 6 ;; esac
case "$aws_folder/" in "$peer_folder/"*) exit 6 ;; esac
create_backup_folder=1
""" + MAC_BACKUP_FOLDER + VERIFY_PEER_ARCHIVE + """\
name=$2
checksum=$3
previous=${4-}
chmod 700 .
stage=$(mktemp -d "./.incoming.XXXXXXXX")
trap 'rm -f "$stage/archive" "$stage/checksum"; rmdir "$stage"' EXIT
trap 'exit 1' HUP INT TERM
cat > "$stage/archive"
printf '%s\\n' "$checksum" > "$stage/checksum"
actual=$(shasum -a 256 "$stage/archive")
actual=${actual%% *}
printf '%s\\n' "$actual"
test "$actual" = "${checksum%% *}" || exit 3
if test -n "$previous"; then
    prior=${previous#*  }
    verified_archive "$prior" "$previous" || exit 5
fi
if verified_archive "$name" "$checksum"; then
    exit 0
fi
# Replace an incomplete copy with the verified bytes from the sender.
test ! -L "./$name" && test ! -d "./$name" || exit 5
test ! -L "./$name.sha256" && test ! -d "./$name.sha256" || exit 5
mv -f "$stage/checksum" "./$name.sha256"
mv -f "$stage/archive" "./$name"
exit 0
"""


@dataclass(frozen=True)
class PeerDestination:
    connection: eligibility.SshConnectionSettings
    folder: str
    aws_folder: str


@dataclass(frozen=True)
class VerifiedRevision:
    number: int
    digest: str
    created: datetime
    previous: str
    files: Mapping[str, bytes]


@dataclass(frozen=True)
class PeerCopyProgress:
    revision: VerifiedRevision
    pending_revisions: int


class NoVerifiedPeerCopy(Enum):
    NONE = "no verified peer revision"


def peer_folder() -> str:
    """Use the source workstation alias on either host."""
    source = next(workstation.alias for workstation in machines.workstations() if workstation.platform == "linux")
    return f"~/backups/{source}/test-role-state"


def peer_destination() -> PeerDestination:
    aws = settings()
    folder = conf.read("state_backup").text("peer.folder", recover_invalid=False)
    peer_path = PurePosixPath(folder)
    aws_folder = aws.mac_folder
    if aws_folder.startswith("/"):
        aws_folder = "/" + aws_folder.lstrip("/")
    aws_path = PurePosixPath(aws_folder)
    expected = peer_folder()
    if folder != expected:
        raise BackupRefused(f"peer.folder must be {expected}")
    if peer_path.is_relative_to(aws_path) or aws_path.is_relative_to(peer_path):
        raise BackupRefused("peer.folder must be separate from mac.folder")
    return PeerDestination(aws.mac_connection, folder, str(aws_path))


def read_object(content: bytes, description: str) -> dict[str, object]:
    raw = cast(object, json.loads(content))
    if not isinstance(raw, dict):
        raise BackupRefused(f"{description} must be a JSON object")
    return cast(dict[str, object], raw)


def json_bytes(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, allow_nan=False, default=enum_value) + "\n").encode()


def revision_name(number: int) -> str:
    return f"test-roles-{number:012d}.tar.gz"


def revision_number(archive: Path) -> int:
    match = PEER_ARCHIVE.fullmatch(archive.name)
    if match is None or int(match[1]) < 1:
        raise BackupRefused("invalid peer revision archive name")
    return int(match[1])


def read_revision(archive: Path) -> VerifiedRevision:
    number = revision_number(archive)
    if archive.is_symlink() or checksum_path(archive).is_symlink():
        raise BackupRefused("the peer revision archive or checksum is a symlink")
    with TemporaryDirectory(prefix="peer-verify-") as temporary:
        stage = Path(temporary)
        with verified_archive(archive) as (data, digest):
            extract_archive(data, stage)
        manifest = read_object((stage / PEER_MANIFEST).read_bytes(), "peer manifest")
        previous, created_text = manifest.get("previous"), manifest.get("created")
        if (manifest.get("version") != 1 or manifest.get("revision") != number
                or not isinstance(created_text, str) or not isinstance(previous, str)
                or (previous != "" if number == 1 else not SHA256.fullmatch(previous))):
            raise BackupRefused("invalid peer revision identity")
        created = datetime.fromisoformat(created_text)
        if created.utcoffset() is None:
            raise BackupRefused("peer revision time has no offset")
        files = {path.relative_to(stage).as_posix(): path.read_bytes()
                 for path in stage.rglob("*") if path.is_file() and path != stage / PEER_MANIFEST}
        if {name: sha256(content).hexdigest() for name, content in files.items()} != manifest.get("files"):
            raise BackupRefused("the peer revision files do not match the manifest")
    return VerifiedRevision(number, digest, created, previous, files)


def queued_revisions(state: Path) -> list[Path]:
    archives = [
        folder / (folder.name + ".tar.gz")
        for folder in sorted(state.glob("test-roles-*")) if folder.is_dir() and not folder.is_symlink()
    ]
    if any(revision_number(path) != number for number, path in enumerate(archives, 1)):
        raise BackupRefused("the peer revision queue has a gap")
    return archives


def stage_revision(state: Path, files: Mapping[str, bytes]) -> VerifiedRevision:
    """Stage a complete revision while the caller holds the backup lock."""
    pending = queued_revisions(state)
    if pending:
        latest = read_revision(pending[-1])
        if latest.files == files:
            return latest
        previous = latest.digest
    else:
        previous = ""
    number = len(pending) + 1
    name = revision_name(number)
    created = datetime.now(UTC)
    with TemporaryDirectory(prefix=".peer-stage-", dir=state) as temporary:
        stage = Path(temporary) / name.removesuffix(".tar.gz")
        stage.mkdir(mode=0o700)
        archive = stage / name
        hashes: dict[str, str] = {}
        with private_file(archive) as data, tarfile.open(fileobj=data, mode="w:gz") as bundle:
            for relative, content in sorted(files.items()):
                path = PurePosixPath(relative)
                if (path.as_posix() != relative or path.is_absolute() or not path.parts
                        or ".." in path.parts or relative == PEER_MANIFEST):
                    raise BackupRefused("invalid peer revision member")
                with BytesIO(content) as source, BytesIO() as checked:
                    hashes[relative] = stage_file(source, checked, path)
                    add_peer_file(bundle, relative, checked.getvalue())
            add_peer_file(bundle, PEER_MANIFEST, json_bytes({
                "version": 1, "revision": number, "created": created.isoformat(),
                "previous": previous, "files": hashes,
            }))
        with archive.open("rb") as source:
            digest = file_digest(source, "sha256").hexdigest()
            os.fsync(source.fileno())
        with private_file(checksum_path(archive)) as checksum:
            _ = checksum.write(f"{digest}  {name}\n".encode("ascii"))
            checksum.flush()
            os.fsync(checksum.fileno())
        sync_folder(stage)
        os.rename(stage, state / stage.name)
        sync_folder(state)
    return VerifiedRevision(number, digest, created, previous, files)


def add_peer_file(bundle: tarfile.TarFile, name: str, content: bytes) -> None:
    member = tarfile.TarInfo(name)
    member.mode = 0o600
    member.size = len(content)
    with BytesIO(content) as source:
        bundle.addfile(member, source)


def ssh_command(connection: eligibility.SshConnectionSettings, command: str) -> list[str]:
    connect_timeout = ceil(connection.connect_timeout_s)
    return ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect_timeout}", "--", connection.host, command]


def receive_archive(destination: PeerDestination, archive: Path, digest: str, predecessor: str) -> None:
    checksum = checksum_path(archive).read_text(encoding="ascii").rstrip("\n")
    receiver = f'test "$1" = {shlex.quote(peer_folder())} || exit 4\n' + PEER_RECEIVE
    command = shlex.join(["sh", "-c", receiver, "state-backup-peer", destination.folder,
                         archive.name, checksum, predecessor, destination.aws_folder])
    connection = destination.connection
    with archive.open("rb") as data:
        result = subprocess.run(ssh_command(connection, command), stdin=data,
                                capture_output=True, timeout=300, check=False)
    if result.returncode == 3 or (result.returncode == 0 and result.stdout.strip() != digest.encode("ascii")):
        raise BackupRefused("the Mac SHA-256 does not match the archive")
    if result.returncode == 4:
        raise BackupRefused("the Mac backup path has a symlink or changed during setup")
    if result.returncode == 5:
        raise BackupRefused("the peer revision or its predecessor has different bytes")
    if result.returncode == 6:
        raise BackupRefused("peer.folder must be separate from mac.folder")
    if result.returncode:
        raise BackupRefused(f"SSH to {connection.host} failed with status {result.returncode}")


def peer_verified_count(archives: list[Path], destination: PeerDestination) -> int:
    if not archives:
        return 0
    expected = [f"{archive_checksum(archive)}  {archive.name}".encode("ascii") for archive in archives]
    command = shlex.join(["sh", "-c", PEER_PROBE, "state-backup", destination.folder])
    try:
        result = subprocess.run(ssh_command(destination.connection, command), input=b"\n".join(expected) + b"\n",
                                capture_output=True, timeout=300, check=False)
    except subprocess.TimeoutExpired as error:
        raise BackupRefused("peer verification timed out") from error
    if result.returncode:
        raise BackupRefused(f"SSH to {destination.connection.host} failed with status {result.returncode}")
    actual = result.stdout.splitlines()
    if actual != expected[:len(actual)]:
        raise BackupRefused("the peer returned invalid revision proof")
    return len(actual)


def peer_copy_progress(archives: list[Path], verified: int) -> PeerCopyProgress | NoVerifiedPeerCopy:
    if not verified:
        return NoVerifiedPeerCopy.NONE
    return PeerCopyProgress(read_revision(archives[verified - 1]), len(archives) - verified)


def copy_peer_revisions(state: Path, destination: PeerDestination) -> PeerCopyProgress | NoVerifiedPeerCopy:
    """Copy completed revisions in order while the caller holds the backup lock."""
    archives = queued_revisions(state)
    after = peer_verified_count(archives, destination)
    previous = archive_checksum(archives[after - 1]) if after else ""
    for archive in archives[after:]:
        revision = read_revision(archive)
        if revision.previous != previous:
            raise BackupRefused("the peer revision does not link to its predecessor")
        predecessor = f"{previous}  {revision_name(revision.number - 1)}" if previous else ""
        receive_archive(destination, archive, revision.digest, predecessor)
        previous = revision.digest
    return peer_copy_progress(archives, len(archives))


def print_peer_progress(progress: PeerCopyProgress | NoVerifiedPeerCopy, pending: int = 0) -> None:
    if isinstance(progress, NoVerifiedPeerCopy):
        print(f"{progress.value} ({pending} pending)")
        return
    revision = progress.revision
    age = max(0, int((datetime.now(UTC) - revision.created).total_seconds()))
    print(f"verified peer revision {revision.number} {revision.digest} "
          + f"({progress.pending_revisions} pending, {age}s since export)")


@dataclass(frozen=True)
class PeerExport:
    run: Path
    members: tuple[staff.StaffId, ...]
    work_orders: tuple[Path, ...]


def peer_member(record: staff.StaffSnapshot, member: staff.StaffId) -> staff.StaffRow:
    row = record.by_id(member)
    if (row is None or not is_test_role(row.name) or row.kind == "session"
            or isinstance(row.role, staff.KnownWorkerRole) and row.role.value in ("astra-designer", "astra-reviewer")):
        raise BackupRefused(f"{member}: no continuing test role")
    return row


def approved_file(path: Path, root: Path) -> bytes:
    if path.is_symlink() or not path.resolve().is_relative_to(root):
        raise BackupRefused("the recovery file is outside its approved folder")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise BackupRefused("the recovery file is not a regular file")
        return source.read()


def export_member(member: staff.StaffRow, profiles: list[dict[str, object]]) -> dict[str, object]:
    claims = moves.read_member_move_claims(member.id)
    pending = asdict(claims.pending) if isinstance(claims.pending, moves.MemberMoveRequest) else {}
    admitted = asdict(claims.admitted) if isinstance(claims.admitted, moves.MemberMoveClaim) else {}
    # Claim variants use plain enum values when they have no separate fields.
    fields = member.to_json()
    owner_fields = ("id", "name", "kind", "parent", "current_session", "role", "run", "worktree", "doc",
                    *staff.OWNERSHIP_FIELDS, "owner_receipts", "delivery_ids", "pending_deliveries")
    inbox = session_staff.inbox_path(member.id)
    try:
        messages = read_object(approved_file(inbox, staff.record_path().absolute().parent.resolve()), "staff inbox")
    except FileNotFoundError:
        messages = {}
    return {
        "owner": {key: fields[key] for key in owner_fields if key in fields},
        "profiles": profiles,
        "claim_generation": claims.generation,
        "claim": admitted,
        "pending_request": pending,
        "messages": messages,
    }


def enum_value(value: object) -> str:
    if isinstance(value, Enum) and isinstance(result := cast(object, value.value), str):
        return result
    raise TypeError("unsupported claim field")


def encode_assignment(saved: progress_history.SavedAssignment, prefix: str) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    artifacts: dict[str, str] = {}
    for number, (path, artifact) in enumerate(sorted(saved.artifacts.items()), 1):
        name = f"{prefix}/artifacts/{number}"
        if sha256(artifact.content).hexdigest() != artifact.sha256:
            raise BackupRefused("the captured artifact digest does not match")
        files[name] = artifact.content
        artifacts[str(path)] = name
    files[f"{prefix}/record.json"] = json_bytes({
        "key": asdict(saved.key), "record": saved.record, "artifacts": artifacts,
        "evidence": staff.delivery_evidence_json(saved.evidence),
    })
    return files


def required_text(fields: Mapping[str, object], key: str) -> str:
    if not isinstance(value := fields.get(key), str) or not value:
        raise BackupRefused(f"the recovery record needs {key}")
    return value


def decode_assignment(revision: VerifiedRevision, prefix: str, source: Path) -> progress_history.SavedAssignment:
    fields = read_object(revision.files[f"{prefix}/record.json"], "saved assignment")
    key_fields, record, names = (fields.get(name) for name in ("key", "record", "artifacts"))
    if not isinstance(key_fields, dict) or not isinstance(record, dict) or not isinstance(names, dict):
        raise BackupRefused("the saved assignment has invalid fields")
    key_fields = cast(dict[str, object], key_fields)
    member = required_text(key_fields, "staff_id")
    if not valid_staff_id(member):
        raise BackupRefused("the saved assignment has an invalid staff ID")
    key = pass_record.AssignmentRecoveryKey(
        required_text(key_fields, "run_id"), required_text(key_fields, "phase_instance"), staff.StaffId(member),
        required_text(key_fields, "slot"), required_text(key_fields, "instance_id"),
        required_text(key_fields, "completion_id"),
    )
    artifacts: dict[Path, progress_history.SavedAssignmentArtifact] = {}
    for path, name in cast(dict[str, object], names).items():
        original = Path(path)
        if (not original.is_relative_to(source) or ".." in original.parts or not isinstance(name, str)
                or not name.startswith(f"{prefix}/artifacts/") or name not in revision.files):
            raise BackupRefused("the saved assignment has invalid artifact paths")
        content = revision.files[name]
        artifacts[original] = progress_history.SavedAssignmentArtifact(content, sha256(content).hexdigest())
    return progress_history.SavedAssignment(
        key, cast(dict[str, object], record), artifacts, staff.read_delivery_evidence(fields.get("evidence")),
    )


def assignment_worktree_file(run: Path, phase: Mapping[str, object]) -> Path:
    folder = phase_reservation.phase_directory(run, pass_record.string(phase.get("id")))
    return folder / phase_reservation.WORKTREE_FILE


def export_peer_files(request: PeerExport) -> dict[str, bytes]:
    run_path = request.run.resolve(strict=True)
    record = staff.authority_snapshot()
    members = tuple(peer_member(record, member) for member in request.members)
    if not members or len(set(request.members)) != len(members):
        raise BackupRefused("select distinct continuing test roles to export")
    state_file = pass_record.state_path(run_path)
    recorder_bytes = approved_file(state_file, run_path)
    state = read_object(recorder_bytes, "recorder state")
    recorder_state.require_current_shape(state_file, state)
    run_owner = unit_runs.recorded_run_owner(state, record)
    if not isinstance(run_owner, staff.StaffRow) or run_owner.id not in request.members or run_owner.kind != "unit":
        raise BackupRefused("the run has no selected test unit director")
    files: dict[str, bytes] = {}
    profiles: dict[staff.StaffId, list[dict[str, object]]] = {member.id: [] for member in members}
    director_profile = pass_record.object_dict(state.get("frozen_main_agent")) or pass_record.object_dict(state.get("main_agent"))
    if director_profile:
        profiles[run_owner.id].append({"agent": director_profile})
    prefixes: list[str] = []
    work_orders: dict[Path, None] = {}
    keys = progress_history.assignment_recovery_keys(run_path)
    for key in keys:
        if key.staff_id not in request.members:
            continue
        saved = progress_history.capture_assignment(run_path, key)
        if isinstance(saved, progress_history.NoVerifiedRevision):
            raise BackupRefused(saved.reason)
        phase_fields = pass_record.object_dict(saved.record.get("phase")) or {}
        order = Path(required_text(phase_fields, "work_order_file"))
        work_orders[order if order.is_absolute() else run_path / order] = None
        if profile := pass_record.object_dict(saved.record.get("frozen_called_agent")):
            profiles[key.staff_id].append({"instance_id": key.instance_id, "agent": profile})
        worktree_file = assignment_worktree_file(run_path, phase_fields)
        try:
            content = approved_file(worktree_file, run_path)
        except FileNotFoundError:
            pass
        else:
            worktree = progress_history.SavedAssignmentArtifact(content, sha256(content).hexdigest())
            saved = replace(saved, artifacts={**saved.artifacts, worktree_file: worktree})
        prefix = f"assignments/{len(prefixes) + 1}"
        files.update(encode_assignment(saved, prefix))
        prefixes.append(prefix)
    requested = {path if path.is_absolute() else run_path / path for path in request.work_orders}
    if not work_orders or requested != work_orders.keys():
        raise BackupRefused("select the work orders saved in the recorder passes")
    for member in members:
        files[f"members/{member.id}.json"] = json_bytes(export_member(member, profiles[member.id]))
    for index, phase in enumerate(recorder_state.open_phase_ids(state), 1):
        folder = phase_reservation.phase_directory(run_path, phase)
        path = folder / phase_reservation.STATE_FILE
        try:
            files[f"phases/{index}/mapping.json"] = approved_file(path, run_path)
        except FileNotFoundError:
            pass
    for index, path in enumerate(work_orders, 1):
        files[f"work-orders/{index}.md"] = approved_file(path, run_path)
    current = staff.authority_snapshot()
    if (any(current.by_id(member.id) != member for member in members)
            or approved_file(state_file, run_path) != recorder_bytes):
        raise BackupRefused("the selected staff or assignment changed during export")
    files[RECOVERY_SCOPE] = json_bytes({
        "source_run": str(run_path), "members": list(request.members), "assignments": prefixes,
    })
    return files


def backup_peer(state: Path, request: PeerExport) -> None:
    destination = peer_destination()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock.exclusive(state / "run.lock"):
        _ = stage_revision(state, export_peer_files(request))
        print_peer_progress(copy_peer_revisions(state, destination))


def restore_peer(archive: Path, run: Path, completion: str, paths: Mapping[Path, Path]) -> (
        progress_history.RestoredAssignment | progress_history.NoVerifiedRevision | progress_history.UncertainDispatch):
    """Restore a single selected assignment from a complete peer revision."""
    try:
        revision = read_revision(archive)
        scope = read_object(revision.files[RECOVERY_SCOPE], "recovery scope")
        source = Path(required_text(scope, "source_run"))
        run = run.resolve()
        if not source.is_absolute() or ".." in source.parts or run.is_relative_to(source) or source.is_relative_to(run):
            raise BackupRefused("the recovery run overlaps the source run")
        if any(old == source or not old.is_relative_to(source) or ".." in old.parts
               or not new.is_absolute() or ".." in new.parts or not new.resolve().is_relative_to(run)
               for old, new in paths.items()):
            raise BackupRefused("an artifact mapping leaves its recovery run")
        prefixes = scope.get("assignments")
        if not isinstance(prefixes, list):
            raise BackupRefused("the recovery scope has no assignment list")
        assignments: list[progress_history.SavedAssignment] = []
        for index, prefix in enumerate(cast(list[object], prefixes), 1):
            expected = f"assignments/{index}"
            if prefix != expected:
                raise BackupRefused("the recovery scope has an invalid assignment member")
            assignments.append(decode_assignment(revision, expected, source))
        matches = [item for item in assignments if item.key.completion_id == completion]
        if len(matches) != 1:
            raise BackupRefused("the peer revision has no unique assignment for that completion ID")
        saved = matches[0]
        _ = peer_member(staff.authority_snapshot(), saved.key.staff_id)
    except (OSError, ValueError, RuntimeError, KeyError, tarfile.TarError) as error:
        return progress_history.NoVerifiedRevision(str(error))
    relocation = {source: run, **paths}
    phase = pass_record.object_dict(saved.record.get("phase")) or {}
    worktree_file = assignment_worktree_file(source, phase)
    if worktree_file in saved.artifacts:
        relocation[worktree_file] = assignment_worktree_file(run, phase)
    return progress_history.restore_assignment(run, saved.key, saved, relocation)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    peer_export = commands.add_parser("peer-export")
    _ = peer_export.add_argument("--run", type=Path, required=True)
    _ = peer_export.add_argument("--member", action="append", required=True)
    _ = peer_export.add_argument("--work-order", type=Path, action="append", required=True)
    _ = commands.add_parser("peer-copy")
    _ = commands.add_parser("peer-status")
    peer_restore = commands.add_parser("peer-restore")
    _ = peer_restore.add_argument("archive", type=Path)
    _ = peer_restore.add_argument("--into", type=Path, required=True)
    _ = peer_restore.add_argument("--completion-id", required=True)
    _ = peer_restore.add_argument("--map", type=Path, nargs=2, action="append", default=[])
    args = parser.parse_args(argv)
    command = cast(str, args.command)
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "state-backup"
    try:
        peer_state = state / "test-role-peer"
        if command == "peer-export":
            members = tuple(map(staff.StaffId, cast(list[str], args.member)))
            backup_peer(peer_state, PeerExport(cast(Path, args.run), members, tuple(cast(list[Path], args.work_order))))
            return 0
        if command == "peer-copy":
            peer_state.mkdir(mode=0o700, parents=True, exist_ok=True)
            with file_lock.exclusive(peer_state / "run.lock"):
                _ = copy_peer_revisions(peer_state, peer_destination())
            return 0
        if command == "peer-status":
            archives = queued_revisions(peer_state)
            try:
                verified = peer_verified_count(archives, peer_destination())
            except BackupRefused:
                print_peer_progress(NoVerifiedPeerCopy.NONE, len(archives))
                raise
            print_peer_progress(peer_copy_progress(archives, verified), len(archives))
            return 0
        if command == "peer-restore":
            mappings = cast(list[tuple[Path, Path]], args.map)
            paths = dict(mappings)
            if len(paths) != len(mappings):
                raise BackupRefused("an artifact source has more than one mapping")
            result = restore_peer(cast(Path, args.archive), cast(Path, args.into), cast(str, args.completion_id), paths)
            if isinstance(result, progress_history.NoVerifiedRevision):
                print(f"no verified revision: {result.reason}", file=sys.stderr)
                return 1
            if isinstance(result, progress_history.UncertainDispatch):
                print(f"uncertain dispatch: {result.reason}", file=sys.stderr)
                return 2
            print(f"restored {result.key.completion_id} ({result.delivery_state.value})")
            return 0
    except (OSError, ValueError, RuntimeError, tarfile.TarError, subprocess.TimeoutExpired) as error:
        print(f"state_backup: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
