#!/usr/bin/env python3
"""Save Astra assignments with explicit run and phase identity."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import hashlib
import os
import json
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from scripts.agents.member_launch import DOCUMENT_JOB_ENV as JOB_ENV
from scripts.direct import recorder_state
from scripts.lib import file_lock
from scripts.lib.atomic_file import create_text_atomic, write_text_atomic
from scripts.production.document_callers import SessionAddress, StaffCaller

if TYPE_CHECKING:
    from scripts.production.staff import DocumentJobRole, NativeFamily

JOB_FILE = "document-job.json"


@dataclass(frozen=True)
class JobLaunchNotStarted:
    """The journal permits the first native start."""


@dataclass(frozen=True)
class JobLaunchLocation:
    host: str
    started_at: str
    herdr_session: str
    account_home: str


@dataclass(frozen=True)
class JobLaunchUnproved(JobLaunchLocation):
    """A move keeps its terminal until the new client proves its identity."""

    pane: str = ""
    terminal: str = ""
    not_sent: bool = False


@dataclass(frozen=True)
class DocumentJobClient(JobLaunchLocation):
    native_id: str
    pane: str
    terminal: str
    session_store: str
    pid: int
    process_started: str = ""


@dataclass(frozen=True)
class JobBriefSubmitting(DocumentJobClient):
    """The native client may have received the brief."""


@dataclass(frozen=True)
class JobLaunchProved(DocumentJobClient):
    """The launcher verified the native client and delivered the brief."""


type JobLaunch = JobLaunchNotStarted | JobLaunchUnproved | JobBriefSubmitting | JobLaunchProved


@dataclass(frozen=True)
class DocumentRevision:
    path: str
    digest: str


@dataclass(frozen=True)
class DocumentBrief:
    caller: str
    request_id: str
    role: DocumentJobRole
    profile_name: str
    checkout: str
    prompt: str
    documents: tuple[DocumentRevision, ...]
    plan_paths: tuple[str, ...]
    prior_findings: tuple[str, ...] = ()
    rulings: tuple[str, ...] = ()
    nate_decisions: tuple[str, ...] = ()
    request_digest: str = ""
    caller_address: SessionAddress | StaffCaller = StaffCaller()

    def fields(self) -> dict[str, object]:
        """Give the saved fields. A brief of a caller with a staff row has no address field."""
        fields = asdict(self)
        del fields["caller_address"]
        if isinstance(self.caller_address, SessionAddress):
            fields["caller_address"] = str(self.caller_address)
        return fields

    @property
    def digest(self) -> str:
        fields = self.fields()
        if not self.request_digest:
            del fields["request_digest"]
        return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class JobProfile:
    family: NativeFamily
    model: str
    effort: str
    service_tier: str
    account: str


@dataclass(frozen=True)
class JobStillRunning:
    """No final outcome has been recorded."""


@dataclass(frozen=True)
class DocumentJobOutcome:
    status: Literal["completed", "interrupted"]
    reply: str
    notice_id: str
    accepted: bool = False
    cleaned: bool = False


@dataclass(frozen=True)
class DocumentJob:
    id: str
    brief: DocumentBrief
    profile: JobProfile
    launch: JobLaunch = field(default_factory=JobLaunchNotStarted)
    outcome: JobStillRunning | DocumentJobOutcome = field(default_factory=JobStillRunning)

    @property
    def name(self) -> str:
        return f"i1716-{self.id[:12]}-{self.brief.role}"


def document_jobs_root() -> Path:
    from scripts.production import staff

    return (staff.record_path().absolute().parent / "document-jobs").resolve()


def document_job_id(caller: str, request_id: str) -> str:
    return hashlib.sha256(json.dumps([caller, request_id]).encode()).hexdigest()


def job_folder(job_id: str) -> Path:
    if len(job_id) != 64 or any(character not in "0123456789abcdef" for character in job_id):
        raise ValueError("invalid document job ID")
    return document_jobs_root() / job_id


def job_path(checkout: Path, value: str) -> Path:
    source = Path(value)
    absolute = (checkout / source).absolute()
    path = absolute.resolve()
    if path != absolute or not path.is_relative_to(checkout):
        raise ValueError(f"{value}: use a canonical path inside the job checkout")
    return path


def job_revision(checkout: Path, value: str) -> DocumentRevision:
    path = job_path(checkout, value)
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        digest = "absent"
    return DocumentRevision(str(path), digest)


def job_input_revision(checkout: Path, folder: Path, value: str) -> DocumentRevision:
    """Bind an input in the checkout or in the caller's private receipt folder."""
    source = (checkout / value).absolute()
    root = folder if source.is_relative_to(folder) else checkout
    return job_revision(root, str(source))


def write_document_job(folder: Path, job: DocumentJob) -> None:
    launch = job.launch
    launch_state = ("proved" if isinstance(launch, JobLaunchProved)
                    else "submitting" if isinstance(launch, JobBriefSubmitting)
                    else "unproved" if isinstance(launch, JobLaunchUnproved) else "not-started")
    fields = {**asdict(job), "brief": job.brief.fields(), "input_digest": job.brief.digest, "launch_state": launch_state}
    write_text_atomic(folder / JOB_FILE, json.dumps(fields, sort_keys=True) + "\n", new_file_mode=0o600)


def read_document_job(folder: Path) -> DocumentJob:
    fields = _object(cast(object, json.loads((folder / JOB_FILE).read_text(encoding="utf-8"))))
    saved = _object(fields["brief"])
    profile = _object(fields["profile"])
    role = saved["role"]
    family = profile["family"]
    if role not in ("designer", "reviewer") or family not in ("claude", "codex"):
        raise ValueError("invalid document job role or family")
    documents = tuple(DocumentRevision(_text(row, "path"), _text(row, "digest"))
                      for value in cast(list[object], saved["documents"]) if (row := _object(value)))
    brief = DocumentBrief(_text(saved, "caller"), _text(saved, "request_id"), role,
        cast(str, saved["profile_name"]), _text(saved, "checkout"), _text(saved, "prompt"), documents,
        tuple(cast(list[str], saved["plan_paths"])), tuple(cast(list[str], saved["prior_findings"])),
        tuple(cast(list[str], saved["rulings"])), tuple(cast(list[str], saved["nate_decisions"])),
        cast(str, saved.get("request_digest", "")),
        SessionAddress.read(_text(saved, "caller_address")) if "caller_address" in saved else StaffCaller())
    identity = _text(fields, "id")
    if brief.digest != fields.get("input_digest") or identity != document_job_id(brief.caller, brief.request_id):
        raise ValueError("document job identity or brief changed")
    launch_fields = _object(fields["launch"])
    launch: JobLaunch
    match fields["launch_state"]:
        case "not-started":
            launch = JobLaunchNotStarted()
        case "unproved" | "submitting" | "proved" as state:
            base = (_text(launch_fields, "host"), _text(launch_fields, "started_at"),
                    _text(launch_fields, "herdr_session"), _text(launch_fields, "account_home"))
            if state == "unproved":
                launch = JobLaunchUnproved(*base)
                if launch_fields.get("pane"):
                    launch = JobLaunchUnproved(*base, _text(launch_fields, "pane"), _text(launch_fields, "terminal"),
                                               launch_fields.get("not_sent") is True)
            else:
                client_state = JobBriefSubmitting if state == "submitting" else JobLaunchProved
                launch = client_state(*base, _text(launch_fields, "native_id"), _text(launch_fields, "pane"),
                    _text(launch_fields, "terminal"), cast(str, launch_fields["session_store"]), cast(int, launch_fields["pid"]),
                    cast(str, launch_fields.get("process_started", "")))
        case _:
            raise ValueError("invalid document job launch")
    outcome_fields = _object(fields["outcome"])
    outcome: JobStillRunning | DocumentJobOutcome = JobStillRunning()
    if outcome_fields:
        status = outcome_fields.get("status")
        if status not in ("completed", "interrupted"):
            raise ValueError("invalid document job outcome")
        outcome = DocumentJobOutcome(status,
            _text(outcome_fields, "reply"), _text(outcome_fields, "notice_id"),
            outcome_fields.get("accepted") is True, outcome_fields.get("cleaned") is True)
    return DocumentJob(identity, brief,
        JobProfile(family, _text(profile, "model"), _text(profile, "effort"),
                   cast(str, profile["service_tier"]), _text(profile, "account")), launch, outcome)


def reserve_document_job(folder: Path, brief: DocumentBrief, profile: JobProfile) -> DocumentJob:
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock.exclusive(folder / "document-job.lock"):
        try:
            current = read_document_job(folder)
        except FileNotFoundError:
            current = DocumentJob(document_job_id(brief.caller, brief.request_id), brief, profile)
            write_document_job(folder, current)
        if current.brief != brief:
            raise ValueError("the saved document job has different inputs")
        return current


def job_from_environment(environment: Mapping[str, str] = os.environ) -> Path | None:
    raw = environment.get(JOB_ENV)
    if raw:
        folder = Path(raw)
        if folder.is_absolute() and folder.resolve() == folder:
            return folder
        raise ValueError("invalid document job folder")
    return None


def document_job_tool_denial(folder: Path, fields: dict[str, object], family: NativeFamily) -> str:
    """Allow only reads and edits to the job's named plans."""
    job = read_document_job(folder)
    tool = fields.get("tool_name")
    raw = fields.get("tool_input")
    inputs = cast(dict[str, object], raw) if isinstance(raw, dict) else {}
    checkout = Path(job.brief.checkout)
    working = fields.get("cwd")
    if not isinstance(working, str) or Path(working).resolve() != checkout:
        return "The document job tool is outside its checkout."
    paths: list[str]
    readable = {revision.path for revision in job.brief.documents} | set(job.brief.plan_paths)
    if tool in ("Read", "Grep", "Glob", "read_file", "list_dir", "grep_files"):
        paths = [value for key in ("file_path", "path") if isinstance(value := inputs.get(key), str)]
        return "" if paths and all(job_read_path(checkout, path, folder, readable) for path in paths) else "Read only the job documents."
    if family == "codex" and tool in ("Bash", "shell_command", "exec_command"):
        return "Use the document job read and edit tools."
    if job.brief.role == "reviewer":
        return "This reviewer has read-only access."
    if tool in ("Edit", "Write") and family == "claude" and isinstance(path := inputs.get("file_path"), str):
        paths = [path]
    elif tool == "apply_patch" and family == "codex" and isinstance(patch := inputs.get("command"), str):
        from scripts.direct import phase_reservation

        if any(line.startswith("*** Move to:") for line in patch.splitlines()):
            return "A document job cannot rename a plan."
        paths = phase_reservation.patch_paths(patch)
    else:
        return "Edit only the named plan paths."
    if not paths:
        return "The edit has no plan path."
    for path in paths:
        canonical = (checkout / path).absolute()
        if (str(canonical) not in job.brief.plan_paths or canonical.resolve() != canonical
                or (canonical.exists() and (not canonical.is_file() or canonical.stat().st_nlink != 1))):
            return "The edit is outside the named plan paths."
    return ""


def job_read_path(checkout: Path, path: str, folder: Path, readable: set[str]) -> bool:
    source = (checkout / path).absolute()
    return (source.resolve() == source and source.is_file() and source.stat().st_nlink == 1
            and (source in (folder / "brief.md", folder / "full-brief.md", folder / "documents.md") or str(source) in readable))


AstraRole = Literal["astra-designer", "astra-reviewer"]


@dataclass(frozen=True)
class PhaseWork:
    run_directory: str
    run_id: str
    phase_id: str
    phase_instance_id: str
    history_file: str
    kind: Literal["phase"] = field(default="phase", init=False)


@dataclass(frozen=True)
class StandaloneWork:
    kind: Literal["standalone"] = field(default="standalone", init=False)


@dataclass(frozen=True)
class AstraWork:
    role: AstraRole
    member: str
    document: str
    assigned_at_utc: str
    reply_path: str
    work: PhaseWork | StandaloneWork
    schema: Literal[1] = field(default=1, init=False)


@dataclass(frozen=True)
class HeaderMissing:
    path: str


@dataclass(frozen=True)
class HeaderInvalid:
    path: str
    reason: str


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return cast(dict[str, object], value)


def _text(value: dict[str, object], key: str) -> str:
    text = value.get(key)
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"missing or invalid {key}")
    return text


def phase_work(run_directory: str | Path, phase_id: str) -> PhaseWork:
    directory = Path(run_directory).expanduser().resolve()
    try:
        state = recorder_state.read_state(directory / recorder_state.STATE_FILENAME)
        matches = [phase for phase in recorder_state.open_phases(state) if phase.get("id") == phase_id]
        if not phase_id or len(matches) != 1:
            raise ValueError(f"phase {phase_id} does not resolve to one open phase")
        return PhaseWork(str(directory), _text(state, "run_id"), phase_id,
                         _text(matches[0], "instance_id"), _text(state, "history_file"))
    except (OSError, UnicodeError, ValueError) as error:
        raise ValueError(f"cannot resolve phase {phase_id} in {directory}: {error}") from error


def header_line(work: AstraWork) -> str:
    return "<!-- astra_work " + json.dumps(asdict(work), ensure_ascii=False, separators=(",", ":")) + " -->"


def read_header(path: str | Path) -> AstraWork | HeaderMissing | HeaderInvalid:
    source = Path(path)
    try:
        with source.open(encoding="utf-8") as stream:
            first = stream.readline().rstrip("\r\n")
        prefix = "<!-- astra_work "
        if not first.startswith(prefix):
            return HeaderMissing(str(source))
        if not first.endswith(" -->"):
            raise ValueError("header has no closing marker")
        record = _object(cast(object, json.loads(first[len(prefix):-4])))
        if set(record) != {"schema", "role", "member", "document", "assigned_at_utc", "reply_path", "work"}:
            raise ValueError("header has missing or extra fields")
        if type(record["schema"]) is not int or record["schema"] != 1:
            raise ValueError("unknown header schema")
        role = record["role"]
        if role not in ("astra-designer", "astra-reviewer"):
            raise ValueError("unknown Astra role")
        assignment = _object(record["work"])
        kind = assignment.get("kind")
        if kind == "standalone" and set(assignment) == {"kind"}:
            work = StandaloneWork()
        elif kind == "phase" and set(assignment) == {
            "kind", "run_directory", "run_id", "phase_id", "phase_instance_id", "history_file",
        }:
            work = PhaseWork(*(_text(assignment, key) for key in (
                "run_directory", "run_id", "phase_id", "phase_instance_id", "history_file")))
        else:
            raise ValueError("invalid work context")
        stamp = _text(record, "assigned_at_utc")
        assigned = datetime.fromisoformat(stamp)
        if assigned.utcoffset() != timezone.utc.utcoffset(assigned):
            raise ValueError("assigned_at_utc must be UTC")
        return AstraWork(role, _text(record, "member"), _text(record, "document"), stamp,
                         _text(record, "reply_path"), work)
    except FileNotFoundError:
        return HeaderMissing(str(source))
    except (OSError, UnicodeError, ValueError) as error:
        return HeaderInvalid(str(source), str(error))


@dataclass
class BriefArguments(argparse.Namespace):
    command: str = ""
    run_directory: str = ""
    phase: str = ""
    member: str = ""
    document: str = ""
    round: int = 0
    text_file: str = ""


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    brief = commands.add_parser("brief")
    for name in ("run-directory", "phase", "member", "document", "text-file"):
        _ = brief.add_argument(f"--{name}", required=True)
    _ = brief.add_argument("--round", type=int, required=True)
    args = parser.parse_args(arguments, namespace=BriefArguments())
    try:
        if args.round < 1 or args.phase in (".", "..") or "/" in args.phase or "\\" in args.phase:
            raise ValueError("brief needs a positive round and a phase file name")
        work = phase_work(args.run_directory, args.phase)
        text = Path(args.text_file).expanduser().read_text(encoding="utf-8")
        folder = Path(work.run_directory) / "design" / f"phase{args.phase}"
        destination = folder / f"round{args.round}_brief.md"
        reply = folder / f"round{args.round}_reply.md"
        if reply.exists():
            raise ValueError(f"reply already exists: {reply}")
        assignment = AstraWork("astra-designer", args.member, str(Path(args.document).expanduser().resolve()),
                               datetime.now(timezone.utc).isoformat(), str(reply), work)
        folder.mkdir(parents=True, exist_ok=True)
        if not create_text_atomic(destination, header_line(assignment) + "\n" + text):
            saved = read_header(destination)
            if (not isinstance(saved, AstraWork) or replace(saved, assigned_at_utc=assignment.assigned_at_utc) != assignment
                    or destination.read_text(encoding="utf-8").partition("\n")[2] != text):
                raise ValueError(f"brief already exists with different or incomplete content: {destination}")
        print(destination)
    except recorder_state.OldRecorderState as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, UnicodeError, ValueError) as error:
        print(f"astra_work: {str(error).replace(chr(10), ' ')}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
