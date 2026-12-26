"""Back up test-role recovery state to the Mac and restore assignments."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Generator, Mapping
from contextlib import ExitStack, contextmanager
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
from typing import TYPE_CHECKING, cast

from scripts.accounts import moves
from scripts.agents import remote
from scripts.agents.profile_switch_journal import ProfileSwitchJournal, ProfileSwitchStep, saved_switch_pane
from scripts.agents.stop_results import shutdown_state_root
from scripts.agents.staff_record import valid_staff_id
from scripts.backup.state_backup import (SHA256, BackupRefused, archive_checksum, checksum_path, extract_archive,
                                         private_file, settings, stage_file, verified_archive)
from scripts.direct import pass_record, phase_reservation, progress_history, recorder_state
from scripts.herdr import herdr, herdr_types
from scripts.lib import file_lock, machines, session_folder, unit_runs
from scripts.lib.atomic_file import sync_folder, write_bytes_atomic
from scripts.mac_test import eligibility
from scripts.production import staff, worker_admission
from scripts.production.development_roles import base_kind, is_test_kind


if TYPE_CHECKING:
    from scripts.agents.restart import ProfileSwitchPane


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

PEER_LIST = "create_backup_folder=0\n" + MAC_BACKUP_FOLDER + VERIFY_PEER_ARCHIVE + """\
number=1
for name in ./test-roles-*.tar.gz; do
    expected_name=$(printf 'test-roles-%012d.tar.gz' "$number")
    test "$name" = "./$expected_name" || break
    test -f "$name.sha256" && test ! -L "$name.sha256" || break
    checksum=$(cat "$name.sha256")
    verified_archive "$expected_name" "$checksum" || break
    printf '%s\n' "$checksum"
    number=$((number + 1))
done
"""

PEER_FETCH = "create_backup_folder=0\n" + MAC_BACKUP_FOLDER + VERIFY_PEER_ARCHIVE + """\
verified_archive "$2" "$3" || exit 5
cat "./$2"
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
    """Give each source workstation its own archive sequence."""
    workstations = machines.workstations()
    linux = next((workstation for workstation in workstations if workstation.platform == "linux"), None)
    if linux is None:
        raise BackupRefused("no Linux workstation is configured for the peer backup")
    host = staff.worktree_host(remote.local_machine())
    source = next((workstation for workstation in workstations
                   if workstation.platform == "darwin" and workstation.alias == host), linux)
    return f"~/backups/{source.alias}/test-role-state"


def peer_destination() -> PeerDestination:
    aws = settings()
    folder = peer_folder()
    peer_path = PurePosixPath(folder)
    aws_folder = aws.mac_folder
    if aws_folder.startswith("/"):
        aws_folder = "/" + aws_folder.lstrip("/")
    aws_path = PurePosixPath(aws_folder)
    if peer_path.is_relative_to(aws_path) or aws_path.is_relative_to(peer_path):
        raise BackupRefused("the peer backup folder must be separate from mac.folder")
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


def verified_peer_digests(destination: PeerDestination) -> tuple[str, ...]:
    command = shlex.join(["sh", "-c", PEER_LIST, "state-backup", destination.folder])
    output = subprocess.run(ssh_command(destination.connection, command), stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=300, check=False)
    if output.returncode:
        raise BackupRefused(f"peer revision verification failed with status {output.returncode}")
    digests: list[str] = []
    for number, line in enumerate(output.stdout.decode("ascii").splitlines(), 1):
        digest, separator, name = line.partition("  ")
        if not separator or not SHA256.fullmatch(digest) or name != revision_name(number):
            raise BackupRefused("the peer returned invalid revision proof")
        digests.append(digest)
    return tuple(digests)


def _peer_revision(destination: PeerDestination, digests: tuple[str, ...], number: int) -> VerifiedRevision:
    digest = digests[number - 1]
    name = revision_name(number)
    checksum = f"{digest}  {name}"
    folder = _peer_state_folder() / name.removesuffix(".tar.gz")
    if folder.is_dir() and not folder.is_symlink():
        try:
            local = read_revision(folder / name)
        except (OSError, ValueError, KeyError, tarfile.TarError):
            pass
        else:
            if local.digest == digest and local.previous == (digests[number - 2] if number > 1 else ""):
                return local
    command = shlex.join(["sh", "-c", PEER_FETCH, "state-backup", destination.folder, name, checksum])
    with TemporaryDirectory(prefix="peer-fetch-") as temporary:
        archive = Path(temporary) / name
        with private_file(archive) as data:
            fetched = subprocess.run(ssh_command(destination.connection, command), stdin=subprocess.DEVNULL,
                                     stdout=data, stderr=subprocess.PIPE, timeout=300, check=False)
        if fetched.returncode:
            raise BackupRefused(f"peer revision fetch failed with status {fetched.returncode}")
        _ = checksum_path(archive).write_text(checksum + "\n", encoding="ascii")
        revision = read_revision(archive)
    if revision.previous != (digests[number - 2] if number > 1 else ""):
        raise BackupRefused("the peer revision does not link to its predecessor")
    return revision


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
        raise BackupRefused("the peer backup folder must be separate from mac.folder")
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
    """Copy completed revisions in order under the copy lock."""
    with file_lock.exclusive(state / "copy.lock"):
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


class UnfencedPeerExport(Enum):
    UNFENCED = "unfenced"


@dataclass(frozen=True)
class ManagedPeerExport:
    operation: str

    def __post_init__(self) -> None:
        if not self.operation:
            raise BackupRefused("managed export requires an operation ID")


class RecorderWorkOrders(Enum):
    DERIVE = "derive work orders from the recorder"


@dataclass(frozen=True)
class PeerExport:
    run: Path
    members: tuple[staff.StaffId, ...]
    work_orders: tuple[Path, ...] | RecorderWorkOrders
    mode: ManagedPeerExport | UnfencedPeerExport = UnfencedPeerExport.UNFENCED


@dataclass(frozen=True)
class MemberOnlyExport:
    members: tuple[staff.StaffId, ...]


@dataclass(frozen=True)
class PeerRecoveryFence:
    operation: str
    claims: Mapping[staff.StaffId, int]
    finished: frozenset[staff.StaffId] = frozenset()


def _check_recovery_members(members: tuple[staff.StaffId, ...]) -> None:
    if not members or len(members) != len(set(members)):
        raise BackupRefused("the recovery operation needs distinct test members")
    record = staff.authority_snapshot()
    for member in members:
        _ = peer_member(record, member)


@contextmanager
def _lock_local_recovery_members(members: tuple[staff.StaffId, ...]) -> Generator[None]:
    _check_recovery_members(members)
    with ExitStack() as locks:
        # The authority checks remote owner writes in its own staff transaction.
        if staff.is_owner():
            for member in sorted(members):
                _ = locks.enter_context(staff.row_operation(member))
        yield


def _admitted_export_claim(operation: str, members: tuple[staff.StaffId, ...]) -> PeerRecoveryFence:
    """Read the admitted claim generation for each export member."""
    _check_recovery_members(members)
    claims: dict[staff.StaffId, int] = {}
    with moves.claim_lock():
        for member in members:
            admitted = moves.read_member_move_claims(member).admitted
            if (not isinstance(admitted, moves.MemberMoveClaim) or admitted.request.operation != operation
                    or admitted.request.driver is not moves.ProfileFamilyMove.SWITCH):
                raise BackupRefused(f"{member}: no admitted claim for the recovery operation")
            claims[member] = admitted.generation
    return PeerRecoveryFence(operation, claims)


def peer_member(record: staff.StaffSnapshot, member: staff.StaffId) -> staff.StaffRow:
    row = record.by_id(member)
    if (row is None or not is_test_kind(row.kind) or row.kind == "session"
            or isinstance(row.role, staff.KnownWorkerRole) and row.role.value in ("astra-designer", "astra-reviewer")):
        raise BackupRefused(f"{member}: no continuing test role")
    return row


def _work_root(run: Path) -> Path:
    """The folder that holds a run and its work folders. The run can be on the other machine, so use only its name."""
    return run.parent if run.name == session_folder.UNIT else run


def _relocated_root(source: Path, run: Path) -> tuple[Path, Path]:
    """Map the saved run to this run. Two unit folders also map their work folders."""
    both = source.name == run.name == session_folder.UNIT
    return (source.parent, run.parent) if both else (source, run)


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
    return {
        "owner": {key: fields[key] for key in owner_fields if key in fields},
        "profiles": profiles,
        "claim_generation": claims.generation,
        "claim": admitted,
        "pending_request": pending,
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
    record: dict[str, object] = {
        "key": asdict(saved.key), "record": saved.record, "artifacts": artifacts,
        "evidence": staff.delivery_evidence_json(saved.evidence),
    }
    if isinstance(saved.catch_up, Path):
        record["catch_up"] = str(saved.catch_up)
    files[f"{prefix}/record.json"] = json_bytes(record)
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
        if (not original.is_relative_to(_work_root(source)) or ".." in original.parts or not isinstance(name, str)
                or not name.startswith(f"{prefix}/artifacts/") or name not in revision.files):
            raise BackupRefused("the saved assignment has invalid artifact paths")
        content = revision.files[name]
        artifacts[original] = progress_history.SavedAssignmentArtifact(content, sha256(content).hexdigest())
    context: Path | progress_history.NoSavedCatchUp = progress_history.NoSavedCatchUp.NONE
    if "catch_up" in fields:
        context = Path(required_text(fields, "catch_up"))
        if context not in artifacts:
            raise BackupRefused("the saved catch-up context has no verified artifact")
    return progress_history.SavedAssignment(key, cast(dict[str, object], record), artifacts,
                                           staff.read_delivery_evidence(fields.get("evidence")), context)


def assignment_worktree_file(run: Path, phase: Mapping[str, object]) -> Path:
    folder = phase_reservation.phase_directory(run, pass_record.string(phase.get("id")))
    return folder / phase_reservation.WORKTREE_FILE


def _recorded_work_orders(run: Path, state: dict[str, object], director: staff.StaffId,
                          record: staff.StaffSnapshot) -> dict[Path, None]:
    orders: dict[Path, None] = {}
    for passed in (*pass_record.pass_slots(state).values(), *pass_record.retained_passes(state).values()):
        worker = record.by_id(staff.StaffId(pass_record.string(passed.get("worker_id"))))
        if worker is None or base_kind(worker.kind) != "worker" or not worker.reports_to(director) or not is_test_kind(worker.kind):
            continue
        phase = pass_record.object_dict(passed.get("phase")) or {}
        if order := pass_record.string(phase.get("work_order_file")):
            orders[run / order] = None
    return orders


def _export_members(members: tuple[staff.StaffRow, ...], profiles: Mapping[staff.StaffId, list[dict[str, object]]]
                    ) -> dict[str, bytes]:
    return {f"members/{row.id}.json": json_bytes(export_member(row, profiles.get(row.id, []))) for row in members}


def _check_export_rows(record: staff.StaffSnapshot, members: tuple[staff.StaffRow, ...]) -> None:
    if any(record.by_id(member.id) != member for member in members):
        raise BackupRefused("the selected staff or assignment changed during export")


def _read_export_recorder(run_path: Path) -> tuple[bytes, dict[str, object]]:
    state_file = pass_record.state_path(run_path)
    recorder_bytes = approved_file(state_file, run_path)
    state = read_object(recorder_bytes, "recorder state")
    recorder_state.require_current_shape(state_file, state)
    return recorder_bytes, state


def _export_run_owner(state: Mapping[str, object], record: staff.StaffSnapshot, members: tuple[staff.StaffRow, ...],
                      *, managed: bool, work_orders: tuple[Path, ...] | RecorderWorkOrders) -> staff.StaffRow:
    run_owner = unit_runs.recorded_run_owner(state, record)
    if not isinstance(run_owner, staff.StaffRow) or base_kind(run_owner.kind) != "unit" or not is_test_kind(run_owner.kind):
        raise BackupRefused("the run has no selected test unit director")
    if all(row.id != run_owner.id for row in members):
        matches = tuple(row for row in members if base_kind(row.kind) == "worker" and row.reports_to(run_owner.id))
        if not managed or not matches or (work_orders is not RecorderWorkOrders.DERIVE and len(matches) != len(members)):
            raise BackupRefused("the run has no selected test unit director")
    return run_owner


def _capture_export_assignments(run: Path, members: tuple[staff.StaffId, ...], *, read_only: bool = False
                                ) -> Generator[progress_history.SavedAssignment]:
    for key in progress_history.assignment_recovery_keys(run, read_only=read_only):
        if key.staff_id not in members:
            continue
        saved = progress_history.capture_assignment(run, key, read_only=read_only)
        if isinstance(saved, progress_history.NoVerifiedRevision):
            raise BackupRefused(saved.reason)
        yield saved


def export_peer_files(request: PeerExport) -> dict[str, bytes]:
    run_path = request.run.resolve(strict=True)
    work_root = _work_root(run_path)
    record = staff.authority_snapshot()
    members = tuple(peer_member(record, member) for member in request.members)
    if not members or len(set(request.members)) != len(members):
        raise BackupRefused("select distinct continuing test roles to export")
    recorder_bytes, state = _read_export_recorder(run_path)
    managed = isinstance(request.mode, ManagedPeerExport)
    run_owner = _export_run_owner(state, record, members, managed=managed, work_orders=request.work_orders)
    files: dict[str, bytes] = {}
    profiles: dict[staff.StaffId, list[dict[str, object]]] = {member.id: [] for member in members}
    director_profile = pass_record.object_dict(state.get("frozen_main_agent")) or pass_record.object_dict(state.get("main_agent"))
    if director_profile and run_owner.id in profiles:
        profiles[run_owner.id].append({"agent": director_profile})
    prefixes: list[str] = []
    work_orders = (_recorded_work_orders(run_path, state, run_owner.id, record)
                   if request.work_orders is RecorderWorkOrders.DERIVE and run_owner.id in request.members else {})
    contexts: dict[staff.StaffId, bytes] = {}
    for saved in _capture_export_assignments(run_path, request.members):
        key = saved.key
        if managed and isinstance(saved.catch_up, progress_history.NoSavedCatchUp):
            if key.staff_id not in contexts:
                contexts[key.staff_id] = worker_admission.catch_up_context(peer_member(record, key.staff_id))
            if context := contexts[key.staff_id]:
                # A later task of the same worker keeps its own context.
                path = run_path / f"{key.completion_id}.catch-up.md"
                artifact = progress_history.SavedAssignmentArtifact(context, sha256(context).hexdigest())
                saved = replace(saved, artifacts={**saved.artifacts, path: artifact}, catch_up=path)
        phase_fields = pass_record.object_dict(saved.record.get("phase")) or {}
        if order := pass_record.string(phase_fields.get("work_order_file")):
            work_orders[run_path / order] = None
        if profile := pass_record.object_dict(saved.record.get("frozen_called_agent")):
            profiles[key.staff_id].append({"instance_id": key.instance_id, "agent": profile})
        worktree_file = assignment_worktree_file(run_path, phase_fields)
        try:
            content = approved_file(worktree_file, work_root)
        except FileNotFoundError:
            pass
        else:
            worktree = progress_history.SavedAssignmentArtifact(content, sha256(content).hexdigest())
            saved = replace(saved, artifacts={**saved.artifacts, worktree_file: worktree})
        prefix = f"assignments/{len(prefixes) + 1}"
        files.update(encode_assignment(saved, prefix))
        prefixes.append(prefix)
    if request.work_orders is not RecorderWorkOrders.DERIVE:
        requested = {path if path.is_absolute() else run_path / path for path in request.work_orders}
        if not work_orders or requested != work_orders.keys():
            raise BackupRefused("select the work orders saved in the recorder passes")
    files.update(_export_members(members, profiles))
    run_artifacts: dict[str, str] = {}
    for index, phase in enumerate(recorder_state.open_phase_ids(state), 1):
        folder = phase_reservation.phase_directory(run_path, phase)
        path = folder / phase_reservation.STATE_FILE
        try:
            name = f"phases/{index}/mapping.json"
            files[name] = approved_file(path, work_root)
            run_artifacts[str(path.relative_to(work_root))] = name
        except FileNotFoundError:
            pass
    for index, path in enumerate(work_orders, 1):
        name = f"work-orders/{index}.md"
        files[name] = approved_file(path, work_root)
        run_artifacts[str(path.relative_to(work_root))] = name
    _check_export_rows(staff.authority_snapshot(), members)
    if approved_file(pass_record.state_path(run_path), run_path) != recorder_bytes:
        raise BackupRefused("the selected staff or assignment changed during export")
    scope: dict[str, object] = {
        "source_run": str(run_path), "members": list(request.members), "assignments": prefixes,
    }
    if isinstance(request.mode, ManagedPeerExport):
        scope["run_artifacts"] = run_artifacts
    if request.work_orders is RecorderWorkOrders.DERIVE:
        scope["run_id"] = required_text(state, "run_id")
    files[RECOVERY_SCOPE] = json_bytes(scope)
    return files


def backup_peer(state: Path, request: PeerExport) -> None:
    destination = peer_destination()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock.exclusive(state / "run.lock"):
        if isinstance(request.mode, ManagedPeerExport):
            fence = _admitted_export_claim(request.mode.operation, request.members)
            staged = _staged_operation_revision(queued_revisions(state), fence.operation)
            if staged is None:
                _stage_fenced_export(state, request, fence)
            else:
                revision, scope = staged
                if (request.work_orders is RecorderWorkOrders.DERIVE
                        or scope.get("source_run") != str(request.run.resolve())
                        or scope.get("claim_generations") != fence.claims
                        or scope.get("requested_work_orders") != sorted(map(str, request.work_orders))):
                    raise BackupRefused("a verified export already uses this recovery operation")
                _ = _verified_operation_members(revision, fence)
        else:
            _ = stage_revision(state, export_peer_files(request))
    print_peer_progress(copy_peer_revisions(state, destination))


def _staged_operation_revision(archives: list[Path], operation: str) -> tuple[VerifiedRevision, dict[str, object]] | None:
    for archive in reversed(archives):
        revision = read_revision(archive)
        scope = read_object(revision.files[RECOVERY_SCOPE], "recovery scope")
        if scope.get("operation") == operation:
            return revision, scope
    return None


def _stage_fenced_export(state: Path, request: PeerExport | MemberOnlyExport, fence: PeerRecoveryFence) -> None:
    with _lock_local_recovery_members(tuple(fence.claims)):
        _recheck_recovery_claims(fence)
        record = staff.authority_snapshot()
        members = tuple(peer_member(record, identity) for identity in fence.claims)
        if any(not isinstance(row.ownership, staff.RecordedOwnership) for row in members):
            raise BackupRefused("an operation member has no native owner generation")
        fenced = tuple(staff.fence_switch_owner(row) for row in members)
    if isinstance(request, MemberOnlyExport):
        files = _export_members(fenced, {})
        _check_export_rows(staff.authority_snapshot(), fenced)
        scope: dict[str, object] = {"members": list(request.members), "switch_export": True}
    else:
        files = export_peer_files(request)
        scope = read_object(files[RECOVERY_SCOPE], "recovery scope")
        if request.work_orders is RecorderWorkOrders.DERIVE:
            scope["switch_export"] = True
        else:
            scope["requested_work_orders"] = sorted(map(str, request.work_orders))
    scope.update(operation=fence.operation, claim_generations=fence.claims)
    files[RECOVERY_SCOPE] = json_bytes(scope)
    _recheck_recovery_claims(fence)
    _ = stage_revision(state, files)


def _restore_saved_assignment(saved: progress_history.SavedAssignment, source: Path, run: Path,
                              paths: Mapping[Path, Path], *, allow_in_place: bool = False) -> (
        progress_history.RestoredAssignment | progress_history.NoVerifiedRevision | progress_history.UncertainDispatch):
    old, new = _relocated_root(source, run)
    relocation = {old: new, **paths}
    phase = pass_record.object_dict(saved.record.get("phase")) or {}
    worktree_file = assignment_worktree_file(source, phase)
    if worktree_file in saved.artifacts:
        relocation[worktree_file] = assignment_worktree_file(run, phase)
    return progress_history.restore_assignment(run, saved.key, saved, relocation, allow_in_place=allow_in_place)


@dataclass(frozen=True)
class VerifiedOperationMembers:
    rows: tuple[staff.StaffRow, ...]
    rolled_back: frozenset[staff.StaffId]


def _verified_operation_members(revision: VerifiedRevision, fence: PeerRecoveryFence) -> VerifiedOperationMembers:
    record = staff.authority_snapshot()
    members: list[staff.StaffRow] = []
    rolled_back: set[staff.StaffId] = set()
    for identity in fence.claims:
        saved = read_object(revision.files[f"members/{identity}.json"], "saved member")
        owner_fields = pass_record.object_dict(saved.get("owner")) or {}
        source = staff.StaffRow.from_json(owner_fields)
        row = peer_member(record, identity)
        if (row.id, row.name, row.kind, row.parent) != (source.id, source.name, source.kind, source.parent):
            raise BackupRefused(f"{row.id}: the saved owner identity changed")
        if not isinstance(source.ownership, staff.RecordedOwnership) or not source.ownership.fenced:
            raise BackupRefused(f"{row.id}: the backup has no fenced owner generation")
        if saved.get("claim_generation") != fence.claims[identity]:
            raise BackupRefused(f"{row.id}: the saved claim generation changed")
        owner = row.ownership
        if not isinstance(owner, staff.RecordedOwnership):
            raise BackupRefused(f"{row.id}: the saved owner generation changed")
        if row.current_session == source.current_session:
            if not owner.fenced and _matches_switch_rollback(row, fence.operation, source):
                rolled_back.add(identity)
            elif owner != source.ownership or identity in fence.finished:
                raise BackupRefused(f"{row.id}: the saved owner identity changed")
        elif owner.fenced or not _matches_switch_destination(row, fence.operation, row.current_session, source=source):
            raise BackupRefused(f"{row.id}: the saved owner identity changed")
        members.append(row)
    return VerifiedOperationMembers(tuple(members), frozenset(rolled_back))


@dataclass(frozen=True)
class ProvedRestoreOwner:
    row: staff.StaffRow
    destination: staff.StaffId
    proof: staff.NativeOwnerStart
    home: staff.SessionHome


def _switch_journal(row: staff.StaffRow, operation: str) -> ProfileSwitchJournal:
    path = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation) / moves.native_row_key(row.id)
    return ProfileSwitchJournal.read(path, row)


def _foreground_account(pane: ProfileSwitchPane, destination: staff.StaffId, family: staff.NativeFamily) -> str:
    client = herdr.Herdr(herdr.shared_session())
    launch = pane.observe(client, family, native=destination)
    variable = "CODEX_HOME" if family == "codex" else "CLAUDE_CONFIG_DIR"
    return launch.process.environment.get(variable, "")


PEER_SWITCH_ACCOUNT = """\
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path.home() / ".claude"))
from scripts.agents.restart import ProfileSwitchPane
from scripts.backup.state_backup_peer import _foreground_account

session, pane, terminal, destination, family = sys.argv[1:]
print(json.dumps(_foreground_account(ProfileSwitchPane(session, pane, terminal), destination, family)))
"""


def _observe_switch_home(journal: ProfileSwitchJournal, row: staff.StaffRow, destination: staff.StaffId,
                         proof: staff.NativeOwnerStart) -> staff.SessionHome:
    try:
        pane = saved_switch_pane(journal, row, proof.family)
    except ValueError as error:
        raise BackupRefused(f"{destination}: {error}") from error
    host = staff.worktree_host(proof.host)
    if host == staff.worktree_host(remote.local_machine()):
        try:
            value = _foreground_account(pane, destination, proof.family)
        except (ValueError, herdr_types.HerdrFailure) as error:
            raise BackupRefused(f"{destination}: the destination is not proved live: {error}") from error
    else:
        workstation = next((item for item in machines.workstations() if item.platform == "darwin"), None)
        if workstation is None or host != workstation.alias:
            raise BackupRefused(f"{destination}: the destination host has no peer route")
        command = '"$HOME/.claude/scripts/lib/py" ' + shlex.join(["-c", PEER_SWITCH_ACCOUNT, pane.session, pane.pane,
                                                                  pane.terminal, destination, proof.family])
        observed = subprocess.run(ssh_command(peer_destination().connection, command), stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=30, check=False)
        if observed.returncode:
            raise BackupRefused(f"{destination}: the peer did not prove the destination is live")
        value = cast(object, json.loads(observed.stdout))
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise BackupRefused(f"{destination}: the proved destination has no account home")
    return staff.SessionHome(Path(value))


def _prove_restore_owner(row: staff.StaffRow, operation: str) -> ProvedRestoreOwner:
    journal = _switch_journal(row, operation)
    owner = row.ownership
    if not isinstance(owner, staff.RecordedOwnership) or not journal.destination:
        raise BackupRefused(f"{row.id}: the switch has no proved destination")
    destination = staff.native_id(journal.destination)
    if not _matches_switch_destination(row, operation, destination):
        raise BackupRefused(f"{row.id}: the switch has no proved destination")
    family: staff.NativeFamily = "codex" if owner.family == "claude" else "claude"
    proof = staff.NativeOwnerStart(family, owner.host, journal.started)
    return ProvedRestoreOwner(row, destination, proof, _observe_switch_home(journal, row, destination, proof))


def _operation_generations(scope: Mapping[str, object], assignments: tuple[progress_history.SavedAssignment, ...]
                           ) -> dict[staff.StaffId, int]:
    generations = pass_record.object_dict(scope.get("claim_generations")) or {}
    if (not generations
            or set(generations) != set(pass_record.string_list(scope.get("members")))
            or any(saved.key.staff_id not in generations for saved in assignments)):
        raise BackupRefused("the peer revision does not identify its operation members")
    verified: dict[staff.StaffId, int] = {}
    for member, generation in generations.items():
        if not valid_staff_id(member) or type(generation) is not int or generation < 1:
            raise BackupRefused("the peer revision has an invalid claim generation")
        verified[staff.StaffId(member)] = generation
    return verified


@dataclass(frozen=True)
class VerifiedRecovery:
    revision: VerifiedRevision
    scope: Mapping[str, object]
    source: Path
    assignments: tuple[progress_history.SavedAssignment, ...]


@dataclass(frozen=True)
class VerifiedMemberOnlyRecovery:
    revision: VerifiedRevision
    scope: Mapping[str, object]


def _decode_recovery(revision: VerifiedRevision, scope: Mapping[str, object]) -> VerifiedRecovery:
    source = Path(required_text(scope, "source_run"))
    if not source.is_absolute() or ".." in source.parts:
        raise BackupRefused("the recovery source is not an absolute run path")
    prefixes = scope.get("assignments")
    if not isinstance(prefixes, list):
        raise BackupRefused("the recovery scope has no assignment list")
    assignments: list[progress_history.SavedAssignment] = []
    for index, prefix in enumerate(cast(list[object], prefixes), 1):
        expected = f"assignments/{index}"
        if prefix != expected:
            raise BackupRefused("the recovery scope has an invalid assignment member")
        assignments.append(decode_assignment(revision, expected, source))
    return VerifiedRecovery(revision, scope, source, tuple(assignments))


def _check_relocation(source: Path, run: Path, paths: Mapping[Path, Path], *, allow_in_place: bool = False) -> None:
    if (not allow_in_place or source != run) and (run.is_relative_to(source) or source.is_relative_to(run)):
        raise BackupRefused("the recovery run overlaps the source run")
    if any(old == source or not old.is_relative_to(_work_root(source)) or ".." in old.parts
           or not new.is_absolute() or ".." in new.parts or not new.resolve().is_relative_to(_work_root(run))
           for old, new in paths.items()):
        raise BackupRefused("an artifact mapping leaves its recovery run")


def _restore_run_artifacts(recovery: VerifiedRecovery, run: Path, paths: Mapping[Path, Path]) -> None:
    source_root, target_root = _relocated_root(recovery.source, run)
    names = pass_record.object_dict(recovery.scope.get("run_artifacts")) or {}
    files = recovery.revision.files
    expected = {name for name in files if name.startswith(("work-orders/", "phases/"))}
    targets: dict[Path, bytes] = {}
    seen: set[str] = set()
    for relative, name in names.items():
        source = source_root / relative
        if not isinstance(name, str) or name not in expected or name in seen:
            raise BackupRefused("the peer revision has an invalid run artifact mapping")
        root = next((candidate for candidate in sorted(paths, key=lambda path: len(path.parts), reverse=True)
                     if source.is_relative_to(candidate)), source_root)
        target = paths.get(root, target_root) / source.relative_to(root)
        if (not source.is_relative_to(source_root) or ".." in source.parts or target in targets
                or target == run or not target.resolve().is_relative_to(target_root)):
            raise BackupRefused("a run artifact mapping leaves the recovery run")
        seen.add(name)
        targets[target] = files[name]
    if seen != expected:
        raise BackupRefused("the peer revision lacks a mapping for a saved run artifact")
    for target, content in targets.items():
        try:
            current = approved_file(target, target_root)
        except FileNotFoundError:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_bytes_atomic(target, content, mode=0o600)
            current = approved_file(target, target_root)
        if current != content:
            raise BackupRefused(f"{target}: the run artifact has different bytes")


def _check_recovery_claims(operation: str, generations: Mapping[staff.StaffId, int]) -> frozenset[staff.StaffId]:
    """Check the generations and return the members without admitted claims."""
    no_claim: set[staff.StaffId] = set()
    with moves.claim_lock():
        for member, generation in generations.items():
            claims = moves.read_member_move_claims(member)
            if claims.generation != generation:
                raise BackupRefused("the peer revision belongs to an earlier operation generation")
            admitted = claims.admitted
            if isinstance(admitted, moves.MemberMoveClaim):
                if (admitted.generation != generation or admitted.request.operation != operation
                        or admitted.request.driver is not moves.ProfileFamilyMove.SWITCH):
                    raise BackupRefused(f"{member}: the admitted switch claim changed")
            else:
                no_claim.add(member)
    return frozenset(no_claim)


@contextmanager
def _verified_recovery_operation(recovery: VerifiedRecovery | VerifiedMemberOnlyRecovery) -> Generator[PeerRecoveryFence]:
    assignments = recovery.assignments if isinstance(recovery, VerifiedRecovery) else ()
    generations = _operation_generations(recovery.scope, assignments)
    operation = required_text(recovery.scope, "operation")
    if isinstance(recovery, VerifiedMemberOnlyRecovery):
        member_files = {f"members/{member}.json" for member in generations}
        if set(recovery.revision.files) != {RECOVERY_SCOPE, *member_files}:
            raise BackupRefused("the peer revision does not match its member-only scope")
    _check_recovery_members(tuple(generations))
    state = _peer_state_folder()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock.exclusive(state / "run.lock"):
        finished = _check_recovery_claims(operation, generations)
        if finished:
            record = staff.authority_snapshot()
            for member in finished:
                if _switch_journal(peer_member(record, member), operation).step not in (
                        ProfileSwitchStep.WORK_CONFIRMED, ProfileSwitchStep.ROLLED_BACK):
                    raise BackupRefused(f"{member}: no admitted or finished switch claim")
        yield PeerRecoveryFence(operation, generations, finished)


def _recheck_recovery_claims(fence: PeerRecoveryFence) -> None:
    if _check_recovery_claims(fence.operation, fence.claims) != fence.finished:
        raise BackupRefused("an admitted switch claim changed during recovery")


def _publish_recovery_owner(owner: ProvedRestoreOwner, fence: PeerRecoveryFence) -> None:
    with _lock_local_recovery_members((owner.row.id,)):
        _recheck_recovery_claims(fence)
        if not _matches_switch_destination(owner.row, fence.operation, owner.destination, proof=owner.proof):
            raise BackupRefused("the proved destination changed")
        journal = _switch_journal(owner.row, fence.operation)
        if _observe_switch_home(journal, owner.row, owner.destination, owner.proof) != owner.home:
            raise BackupRefused("the live destination account home differs from the proved home")
        _recheck_recovery_claims(fence)
        _ = staff.publish_switch_owner(owner.row, owner.destination, owner.proof, home=owner.home)


def _import_member_only_recovery(revision: VerifiedRevision, members: tuple[staff.StaffRow, ...]) -> None:
    fenced = tuple(row for row in members if isinstance(row.ownership, staff.RecordedOwnership) and row.ownership.fenced)
    for row in fenced:
        saved = read_object(revision.files[f"members/{row.id}.json"], "saved member")
        source = staff.StaffRow.from_json(pass_record.object_dict(saved.get("owner")) or {})
        evidence = {**source.pending_deliveries,
                    **{key: staff.DeliveryReceiptEvidence(stamp) for key, stamp in source.delivery_receipts.items()}}
        for delivery, entry in evidence.items():
            result = staff.import_assignment_delivery(row.id, delivery, entry)
            if result is staff.DeliveryEvidenceUnavailable.ROLE_CHANGED:
                raise BackupRefused(result.value)


def _import_verified_recovery(recovery: VerifiedRecovery, members: VerifiedOperationMembers, run: Path,
                              paths: Mapping[Path, Path], *, allow_in_place: bool = False) -> (
        tuple[progress_history.RestoredAssignment, ...] | progress_history.NoVerifiedRevision
        | progress_history.UncertainDispatch):
    assignments = tuple(saved for saved in recovery.assignments if saved.key.staff_id not in members.rolled_back)
    keys = tuple(saved.key for saved in assignments)
    digest = recovery.revision.digest
    current = tuple(row for row in members.rows if row.id not in members.rolled_back)
    fenced = tuple(row for row in current if isinstance(row.ownership, staff.RecordedOwnership) and row.ownership.fenced)
    if len(fenced) != len(current) and not progress_history.has_peer_revision(run, digest, keys):
        raise BackupRefused("the owner left the fence before this revision was restored")
    restored: list[progress_history.RestoredAssignment] = []
    for saved in assignments:
        result = _restore_saved_assignment(replace(saved, peer_revision=digest), recovery.source, run, paths,
                                           allow_in_place=allow_in_place)
        if not isinstance(result, progress_history.RestoredAssignment):
            return result
        restored.append(result)
    if not progress_history.has_peer_revision(run, digest, keys):
        raise BackupRefused("the recorder does not prove the complete recovery revision")
    if not allow_in_place:
        _restore_run_artifacts(recovery, run, paths)
    return tuple(restored)


def _restore_under_claim(recovery: VerifiedRecovery, run: Path, paths: Mapping[Path, Path],
                         selected: progress_history.SavedAssignment) -> (
        progress_history.RestoredAssignment | progress_history.NoVerifiedRevision | progress_history.UncertainDispatch):
    revision = recovery.revision
    with _verified_recovery_operation(recovery) as fence:
        current = _verified_operation_members(revision, fence)
        if selected.key.staff_id in current.rolled_back:
            raise BackupRefused("the selected member resumed its original owner")
        result = _import_verified_recovery(recovery, current, run, paths)
        if not isinstance(result, tuple):
            return result
        try:
            proved = tuple(_prove_restore_owner(row, fence.operation) for row in _verified_operation_members(revision, fence).rows
                           if isinstance(row.ownership, staff.RecordedOwnership) and row.ownership.fenced)
            for owner in proved:
                _publish_recovery_owner(owner, fence)
        except BackupRefused as error:
            return progress_history.UncertainDispatch(str(error))
        return next(restored for restored in result if restored.key == selected.key)


def restore_peer(archive: Path, run: Path, completion: str, paths: Mapping[Path, Path], *, operation: str = "") -> (
        progress_history.RestoredAssignment | progress_history.NoVerifiedRevision | progress_history.UncertainDispatch):
    """Restore a single selected assignment from a complete peer revision."""
    try:
        revision = read_revision(archive)
        scope = read_object(revision.files[RECOVERY_SCOPE], "recovery scope")
        recovery = _decode_recovery(revision, scope)
        run = run.resolve()
        _check_relocation(recovery.source, run, paths)
        matches = [item for item in recovery.assignments if item.key.completion_id == completion]
        if len(matches) != 1:
            raise BackupRefused("the peer revision has no unique assignment for that completion ID")
        saved = matches[0]
        if operation and scope.get("operation") != operation:
            raise BackupRefused("the revision does not belong to the requested recovery operation")
        if "operation" in scope:
            destination = peer_destination()
            digests = verified_peer_digests(destination)
            if (revision.number > len(digests) or digests[revision.number - 1] != revision.digest
                    or revision.previous != (digests[revision.number - 2] if revision.number > 1 else "")):
                raise BackupRefused("the peer has not verified these revision bytes")
            for number in range(len(digests), revision.number, -1):
                newer = _peer_revision(destination, digests, number)
                if read_object(newer.files[RECOVERY_SCOPE], "recovery scope").get("operation") == scope["operation"]:
                    raise BackupRefused("a newer verified revision exists for the recovery operation")
            return _restore_under_claim(recovery, run, paths, saved)
        membership = staff.authority_snapshot()
        row = peer_member(membership, saved.key.staff_id)
        director = membership.parent_of(row)
        if (isinstance(staff.resolve_owner(membership, row.id), staff.OwnerFenced)
                or director is not None and isinstance(staff.resolve_owner(membership, director.id), staff.OwnerFenced)):
            return progress_history.UncertainDispatch("the assignment owner is fenced by a recovery operation")
        return _restore_saved_assignment(saved, recovery.source, run, paths)
    except (OSError, ValueError, RuntimeError, KeyError, tarfile.TarError, staff.StaffRefused,
            subprocess.TimeoutExpired) as error:
        return progress_history.NoVerifiedRevision(str(error))


def _matches_switch_destination(row: staff.StaffRow, operation: str, destination: staff.StaffId, *,
                                source: staff.StaffRow | None = None,
                                proof: staff.NativeOwnerStart | None = None) -> bool:
    journal = _switch_journal(row, operation)
    if (journal.step not in (ProfileSwitchStep.DESTINATION_PROVED, ProfileSwitchStep.WORK_CONFIRMED)
            or journal.destination != destination or journal.source.current_session == destination
            or proof is not None and journal.started != proof.started_at):
        return False
    if source is not None and (journal.source.current_session, journal.source.ownership) != (
            source.current_session, source.ownership):
        return False
    owner = row.ownership
    source_owner = journal.source.ownership
    if not isinstance(owner, staff.RecordedOwnership) or not isinstance(source_owner, staff.RecordedOwnership):
        return False
    if owner.fenced:
        return source_owner.fenced and (row.current_session, owner) == (journal.source.current_session, source_owner)
    return (row.current_session == destination and source_owner.fenced and owner.generation == source_owner.generation + 1
            and staff.OwnerReceipt(row.id, destination, owner.family, owner.host, journal.started) in row.owner_receipts
            and (proof is None or proof == staff.NativeOwnerStart(owner.family, owner.host, journal.started)))


def _matches_switch_rollback(row: staff.StaffRow, operation: str, source: staff.StaffRow) -> bool:
    journal = _switch_journal(row, operation)
    owner = row.ownership
    original = source.ownership
    rollback = journal.rollback_owner
    if (journal.step is not ProfileSwitchStep.ROLLED_BACK or journal.destination != source.current_session
            or (journal.source.current_session, journal.source.ownership) != (source.current_session, original)
            or not isinstance(owner, staff.RecordedOwnership) or not isinstance(original, staff.RecordedOwnership)
            or not isinstance(rollback, staff.StaffRow) or not isinstance(rollback.ownership, staff.RecordedOwnership)):
        return False
    generation = original.generation if rollback.current_session == source.current_session else original.generation + 1
    return (rollback.id == row.id and rollback.ownership.generation == generation and owner.generation == generation + 1
            and owner.family == original.family and staff.worktree_host(owner.host) == staff.worktree_host(original.host)
            and row.home == journal.source.home
            and staff.OwnerReceipt(row.id, row.current_session, owner.family, owner.host, journal.started) in row.owner_receipts)


def _switch_recovery_claim(row: staff.StaffRow, destination: staff.StaffId, proof: staff.NativeOwnerStart
                           ) -> moves.MemberMoveClaim:
    with moves.claim_lock():
        claim = moves.read_member_move_claims(row.id).admitted
    if (isinstance(claim, moves.MemberMoveClaim) and claim.request.driver is moves.ProfileFamilyMove.SWITCH
            and _matches_switch_destination(row, claim.request.operation, destination, proof=proof)):
        return claim
    raise BackupRefused(f"{destination}: no proved destination for the member's admitted switch")


def _peer_state_folder() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "state-backup" / "test-role-peer"


def _switch_directors(record: staff.StaffSnapshot, rows: tuple[staff.StaffRow, ...]) -> tuple[staff.StaffRow, ...]:
    directors: dict[staff.StaffId, staff.StaffRow] = {}
    for row in rows:
        if base_kind(row.kind) == "worker" and isinstance(row.parent, staff.ReportsTo):
            director = record.by_id(row.parent.id)
        else:
            director = row
        if director is not None and base_kind(director.kind) == "unit":
            directors[director.id] = director
    return tuple(directors.values())


def _switch_export_members(record: staff.StaffSnapshot, members: tuple[staff.StaffId, ...]) -> tuple[staff.StaffRow, ...]:
    other_members: list[str] = []
    for identity in members:
        row = record.by_id(identity)
        if row is None:
            other_members.append(identity)
        elif not is_test_kind(row.kind):
            other_members.append(row.name)
    if len(other_members) == len(members):
        return ()
    if other_members:
        raise BackupRefused(f"the switch mixes test roles with live or unknown members: {', '.join(other_members)}")
    if len(members) != len(set(members)):
        raise BackupRefused("the recovery operation needs distinct test members")
    return tuple(peer_member(record, member) for member in members)


def _switch_export_directors(record: staff.StaffSnapshot, selected: tuple[staff.StaffRow, ...]) -> tuple[staff.StaffRow, ...]:
    directors = _switch_directors(record, selected)
    if any(not is_test_kind(director.kind) for director in directors):
        raise BackupRefused("the switch has a worker with a live unit director")
    return directors


def _switch_export_run(directors: tuple[staff.StaffRow, ...]) -> staff.OpenRun | staff.NoRun:
    runs = [row.run for row in directors if isinstance(row.run, staff.OpenRun)]
    if len(runs) > 1:
        raise BackupRefused("the switch has no unique source run for the peer revision")
    return runs[0] if runs else staff.NoRun()


def _switch_crosses_hosts(record: staff.StaffSnapshot, members: tuple[staff.StaffRow, ...]) -> bool:
    for row in members:
        launch_host = staff.member_machine(row)
        if not launch_host and base_kind(row.kind) == "worker" and (parent := record.parent_of(row)) is not None:
            launch_host = staff.worktree_machine(parent)
        if launch_host and isinstance(row.ownership, staff.RecordedOwnership):
            if not staff.same_worktree_host(launch_host, row.ownership.host):
                return True
    return False


def _check_switch_peer() -> None:
    connection = peer_destination().connection
    try:
        result = subprocess.run(ssh_command(connection, "true"), stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=ceil(connection.connect_timeout_s), check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise BackupRefused(f"the switch peer {connection.host} is unreachable") from error
    if result.returncode:
        raise BackupRefused(f"the switch peer {connection.host} is unreachable")


def preflight_for_switch(*, members: tuple[staff.StaffId, ...]) -> None:
    """Verify the export inputs before stopping a test role."""
    try:
        record = staff.authority_snapshot()
        selected = _switch_export_members(record, members)
        if not selected:
            return
        run = _switch_export_run(_switch_export_directors(record, selected))
        if isinstance(run, staff.OpenRun):
            path = run.path.resolve(strict=True)
            _, state = _read_export_recorder(path)
            _ = _export_run_owner(state, record, selected, managed=True, work_orders=RecorderWorkOrders.DERIVE)
            for _ in _capture_export_assignments(path, members, read_only=True):
                pass
        if _switch_crosses_hosts(record, selected):
            _check_switch_peer()
    except (OSError, ValueError, RuntimeError, KeyError, staff.StaffRefused) as error:
        if isinstance(error, BackupRefused):
            raise
        raise BackupRefused(str(error)) from error


def export_for_switch(*, operation: str, members: tuple[staff.StaffId, ...]) -> None:
    """Export the stopped test members before the switch starts a destination."""
    try:
        if not _switch_export_members(staff.authority_snapshot(), members):
            return
        mode = ManagedPeerExport(operation)
        state = _peer_state_folder()
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with file_lock.exclusive(state / "run.lock"):
            record = staff.authority_snapshot()
            selected = tuple(peer_member(record, member) for member in members)
            directors = _switch_export_directors(record, selected)
            crosses_hosts = _switch_crosses_hosts(record, selected)
            archives = queued_revisions(state)
            staged = _staged_operation_revision(archives, operation)
            if staged is not None:
                _, scope = staged
                if set(pass_record.string_list(scope.get("members"))) != set(members):
                    raise BackupRefused("a verified export already uses this recovery operation")
            else:
                fence = _admitted_export_claim(operation, members)
                run = _switch_export_run(directors)
                request = (PeerExport(run.path, members, RecorderWorkOrders.DERIVE, mode)
                           if isinstance(run, staff.OpenRun) else MemberOnlyExport(members))
                _stage_fenced_export(state, request, fence)
        if not crosses_hosts:
            return
        destination = peer_destination()
        if staged is not None:
            revision, _ = staged
            if peer_verified_count(archives[:revision.number], destination) == revision.number:
                return
            fence = _admitted_export_claim(operation, members)
            _ = _verified_operation_members(revision, fence)
        _ = copy_peer_revisions(state, destination)
    except (OSError, ValueError, RuntimeError, KeyError, tarfile.TarError, subprocess.TimeoutExpired,
            staff.StaffRefused) as error:
        if isinstance(error, BackupRefused):
            raise
        raise BackupRefused(str(error)) from error


def _decode_switch_recovery(revision: VerifiedRevision, scope: dict[str, object]) -> VerifiedRecovery | VerifiedMemberOnlyRecovery:
    if scope.get("switch_export") is True and "source_run" not in scope:
        return VerifiedMemberOnlyRecovery(revision, scope)
    return _decode_recovery(revision, scope)


def _local_switch_recovery(operation: str) -> VerifiedRecovery | VerifiedMemberOnlyRecovery:
    # Each switch operation has one revision.
    previous = ""
    try:
        for archive in queued_revisions(_peer_state_folder()):
            revision = read_revision(archive)
            if revision.previous != previous:
                raise BackupRefused("the revision does not link to its predecessor")
            scope = read_object(revision.files[RECOVERY_SCOPE], "recovery scope")
            if scope.get("operation") == operation:
                return _decode_switch_recovery(revision, scope)
            previous = revision.digest
    except (OSError, ValueError, RuntimeError, KeyError, tarfile.TarError) as error:
        raise BackupRefused(f"local switch revision verification failed: {error}") from error
    raise BackupRefused("the switch has no verified local revision")


def _switch_recovery_revision(operation: str, *, same_host: bool) -> VerifiedRecovery | VerifiedMemberOnlyRecovery:
    if same_host:
        return _local_switch_recovery(operation)
    destination = peer_destination()
    digests = verified_peer_digests(destination)
    for number in range(len(digests), 0, -1):
        revision = _peer_revision(destination, digests, number)
        scope = read_object(revision.files[RECOVERY_SCOPE], "recovery scope")
        if scope.get("operation") == operation:
            return _decode_switch_recovery(revision, scope)
    raise BackupRefused("the switch has no verified peer revision")


def _switch_recovery_run(recovery: VerifiedRecovery, members: tuple[staff.StaffRow, ...]) -> Path:
    run_ids = {saved.key.run_id for saved in recovery.assignments}
    directors = tuple(row for row in members if base_kind(row.kind) == "unit")
    if recovery.scope.get("switch_export") is True:
        run_ids.add(required_text(recovery.scope, "run_id"))
        directors = tuple(row for row in _switch_directors(staff.authority_snapshot(), members) if is_test_kind(row.kind))
    elif all(base_kind(row.kind) == "worker" for row in members):
        parents = {row.parent for row in members}
        if len(parents) != 1:
            raise BackupRefused("the switch workers have no shared test unit director")
        parent, = parents
        if not isinstance(parent, staff.ReportsTo):
            raise BackupRefused("the switch workers have no shared test unit director")
        directors = (peer_member(staff.authority_snapshot(), parent.id),)
    runs: list[Path] = []
    for row in directors:
        if base_kind(row.kind) == "unit" and isinstance(row.run, staff.OpenRun):
            run = row.run.path.resolve()
            fields = unit_runs.read_run_fields(run, strict=True)
            if fields.get("run_id") in run_ids and fields.get(unit_runs.OWNER_FIELD) == row.id:
                runs.append(run)
    if len(run_ids) != 1 or len(runs) != 1:
        raise BackupRefused("the switch has no unique destination run for the verified revision")
    return runs[0]


def restore_for_switch(*, member: staff.StaffId, destination: staff.StaffId, native_start: str, account_home: Path) -> None:
    """Import the verified peer revision before publishing the proved switch owner."""
    try:
        current = staff.authority_snapshot().by_id(member)
        if current is None or not is_test_kind(current.kind):
            return
        _ = staff.native_id(destination)
        proof = staff.NativeOwnerStart.decode(native_start)
        if not account_home.is_absolute():
            raise BackupRefused("the proved destination account home must be absolute")
        claim = _switch_recovery_claim(current, destination, proof)
        operation = claim.request.operation
        source_owner = _switch_journal(current, operation).source.ownership
        same_host = (isinstance(source_owner, staff.RecordedOwnership)
                     and staff.same_worktree_host(proof.host, source_owner.host))
        recovery = _switch_recovery_revision(operation, same_host=same_host)
        with _verified_recovery_operation(recovery) as fence:
            if fence.claims.get(member) != claim.generation:
                raise BackupRefused("the switch claim generation changed")
            members = _verified_operation_members(recovery.revision, fence)
            row = next(row for row in members.rows if row.id == member)
            if not _matches_switch_destination(row, operation, destination, proof=proof):
                raise BackupRefused("the proved destination changed")
            home = staff.SessionHome(account_home)
            if not isinstance(row.ownership, staff.RecordedOwnership):
                raise BackupRefused("the proved destination owner changed")
            if not row.ownership.fenced and row.home != home:
                raise BackupRefused("the published destination account home changed")
            if isinstance(recovery, VerifiedMemberOnlyRecovery):
                _import_member_only_recovery(recovery.revision, members.rows)
            else:
                run = _switch_recovery_run(recovery, members.rows)
                in_place = run == recovery.source and same_host
                _check_relocation(recovery.source, run, {}, allow_in_place=in_place)
                result = _import_verified_recovery(recovery, members, run, {}, allow_in_place=in_place)
                if not isinstance(result, tuple):
                    raise BackupRefused(result.reason)
            if row.ownership.fenced:
                if recovery.scope.get("switch_export") is not True and not all(base_kind(other.kind) == "worker" for other in members.rows):
                    for other in members.rows:
                        if (other.id != row.id and isinstance(other.ownership, staff.RecordedOwnership)
                                and other.ownership.fenced):
                            _ = _prove_restore_owner(other, operation)
                _publish_recovery_owner(ProvedRestoreOwner(row, destination, proof, home), fence)
    except (OSError, ValueError, RuntimeError, KeyError, tarfile.TarError, subprocess.TimeoutExpired,
            staff.StaffRefused) as error:
        if isinstance(error, BackupRefused):
            raise
        raise BackupRefused(str(error)) from error


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    peer_export = commands.add_parser("peer-export")
    _ = peer_export.add_argument("--run", type=Path, required=True)
    _ = peer_export.add_argument("--member", action="append", required=True)
    _ = peer_export.add_argument("--work-order", type=Path, action="append", required=True)
    _ = peer_export.add_argument("--operation")
    _ = commands.add_parser("peer-copy")
    _ = commands.add_parser("peer-status")
    peer_restore = commands.add_parser("peer-restore")
    _ = peer_restore.add_argument("archive", type=Path)
    _ = peer_restore.add_argument("--into", type=Path, required=True)
    _ = peer_restore.add_argument("--completion-id", required=True)
    _ = peer_restore.add_argument("--operation", default="")
    _ = peer_restore.add_argument("--map", type=Path, nargs=2, action="append", default=[])
    args = parser.parse_args(argv)
    command = cast(str, args.command)
    try:
        peer_state = _peer_state_folder()
        if command == "peer-export":
            members = tuple(map(staff.StaffId, cast(list[str], args.member)))
            export_operation = cast(str | None, args.operation)
            mode = (UnfencedPeerExport.UNFENCED if export_operation is None else ManagedPeerExport(export_operation))
            backup_peer(peer_state, PeerExport(cast(Path, args.run), members, tuple(cast(list[Path], args.work_order)), mode))
            return 0
        if command == "peer-copy":
            peer_state.mkdir(mode=0o700, parents=True, exist_ok=True)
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
            result = restore_peer(cast(Path, args.archive), cast(Path, args.into), cast(str, args.completion_id), paths,
                                  operation=cast(str, args.operation))
            if isinstance(result, progress_history.NoVerifiedRevision):
                print(f"no verified revision: {result.reason}", file=sys.stderr)
                return 1
            if isinstance(result, progress_history.UncertainDispatch):
                print(f"uncertain dispatch: {result.reason}", file=sys.stderr)
                return 2
            print(f"restored {result.key.completion_id} ({result.delivery_state.value})")
            return 0
    except (OSError, ValueError, RuntimeError, tarfile.TarError, subprocess.TimeoutExpired, staff.StaffRefused) as error:
        print(f"state_backup: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
