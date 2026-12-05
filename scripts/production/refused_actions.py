"""File one For you question for a staff member's unresolved permission refusals."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import NamedTuple, TypedDict, cast
from uuid import NAMESPACE_URL, uuid5

from scripts.for_you.action import ActionStore, UserAction
from scripts.lib import conf, git_files, transcripts
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.user_zone import user_zone
from scripts.message import rca, session_send
from scripts.production import staff, update_registration

_FILE_CHANGES = frozenset(("Edit", "Write", "MultiEdit", "NotebookEdit"))
_GIT_PROGRESS = frozenset(("add", "checkout", "cherry-pick", "commit", "merge", "push", "reset", "restore"))
_FILE_COMMANDS = frozenset(("cp", "mv", "rm", "mkdir", "touch"))
_RECORD_MARKERS = (b'"tool_use"', b'"tool_result"', b'done:', b'gate:')


class WorkAction(TypedDict):
    cwd: str
    checkout: str
    targets: list[str]
    status_targets: list[str]
    signature: str
    label: str
    match_text: str
    advances_work: bool


class RefusedAction(TypedDict):
    action: WorkAction
    at: float
    reason: str


class TranscriptPosition(TypedDict):
    source: str
    offset: int
    complete: bool
    calls: dict[str, WorkAction]


class RefusalScan(TypedDict):
    sessions: list[str]
    positions: dict[str, TranscriptPosition]
    progress: dict[str, float]
    refusals: dict[str, RefusedAction]
    covered: list[str]
    notices: dict[str, str]
    announced: list[str]


class RefusalNotice(NamedTuple):
    path: Path
    scan: RefusalScan
    key: str
    question: str
    member: staff.StaffRow
    owner: staff.StaffRow


def _read_scan(path: Path) -> RefusalScan:
    try:
        state = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return RefusalScan(sessions=[], positions={}, progress={}, refusals={}, covered=[], notices={}, announced=[])
    if not isinstance(state, dict):
        raise ValueError("The refusal scan record needs an object.")
    fields = cast(dict[str, object], state)
    if "positions" not in fields:
        return RefusalScan(sessions=[], positions={}, progress={}, refusals={},
                           covered=cast(list[str], fields.get("covered", [])),
                           notices=dict.fromkeys(cast(list[str], fields.get("notices", [])), ""), announced=[])
    return cast(RefusalScan, cast(object, state))


def _save_scan(path: Path, state: RefusalScan) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, json.dumps(state) + "\n", new_file_mode=0o600)


@cache
def _repository(folder: str) -> str:
    if not Path(folder).is_absolute():
        return ""
    try:
        return str(git_files.locate(Path(folder)).toplevel)
    except (OSError, git_files.GitFilesError):
        return folder


def _scope(folder: str, branch: str) -> str:
    return json.dumps((_repository(folder), branch))


def _path_target(cwd: str, path: str) -> str:
    return os.path.normpath(os.path.join(cwd, path))


class CommandTargets(NamedTuple):
    folder: str
    targets: list[str]
    status_targets: list[str]
    changes_work: bool


def _command_targets(command: str, cwd: str) -> CommandTargets:
    try:
        words = shlex.split(command, comments=True)
    except ValueError:
        return CommandTargets(cwd, [], [], False)
    if not words or re.search(r"[;&|<>$`\n]", command):
        return CommandTargets(cwd, [], [], False)
    tool, *args = words
    if tool in _FILE_COMMANDS:
        paths = [_path_target(cwd, word) for word in args if not word.startswith("-")]
        return CommandTargets(cwd, paths, paths, True)
    if tool != "git":
        return CommandTargets(cwd, [], [], False)
    while len(args) >= 2 and args[0] == "-C":
        cwd = _path_target(cwd, args[1])
        args = args[2:]
    if not args or args[0] not in _GIT_PROGRESS:
        return CommandTargets(cwd, [], [], False)
    operation, *args = args
    if "--" in args and operation in ("add", "checkout", "commit", "reset", "restore"):
        index = args.index("--")
        paths = [_path_target(cwd, word) for word in args[index + 1:]]
        return CommandTargets(cwd, paths, paths, True)
    if operation in ("add", "restore"):
        paths = [_path_target(cwd, word) for word in args if not word.startswith("-")]
        return CommandTargets(cwd, paths, paths, True)
    if any(word.startswith("-") and word not in ("--", "--hard", "--soft", "--mixed", "--force", "--force-with-lease")
           for word in args):
        return CommandTargets(cwd, [], [], False)
    refs = [word for word in args if not word.startswith("-")]
    remote = refs.pop(0) if operation == "push" and refs else ""
    return CommandTargets(cwd, [f"{operation}:{remote}:{ref}" for ref in refs], refs, True)


def _work_action(entry: transcripts.TranscriptEntry, block: transcripts.ContentBlock) -> WorkAction:
    options = {name: value for name, value in block.get("input", {}).items() if name != "description"}
    name = block.get("name", "")
    command = options.get("command")
    path = options.get("file_path") or options.get("notebook_path")
    cwd = entry.get("cwd", "")
    if name == "Bash" and isinstance(command, str):
        scope = _command_targets(command, cwd)
    elif isinstance(path, str):
        paths = [_path_target(cwd, path)]
        scope = CommandTargets(cwd, paths, paths, name in _FILE_CHANGES)
    else:
        scope = CommandTargets(cwd, [], [], False)
    words = command if isinstance(command, str) else path if isinstance(path, str) else ""
    words = rca.one_line(words)
    signature = hashlib.sha256(json.dumps((name, options), sort_keys=True).encode()).hexdigest()
    return WorkAction(cwd=cwd, checkout=_scope(scope.folder, entry.get("gitBranch", "")), signature=signature,
                      targets=scope.targets, status_targets=scope.status_targets, label=f"{name} {words[:300]}".strip(),
                      match_text=words[:300], advances_work=scope.changes_work)


def _progress_key(checkout: str, kind: str, target: str) -> str:
    return json.dumps((checkout, kind, target))


def _record_progress(state: RefusalScan, checkout: str, kind: str, targets: list[str], at: float) -> None:
    for target in targets:
        key = _progress_key(checkout, kind, target)
        state["progress"][key] = max(at, state["progress"].get(key, 0))


def _recovered(state: RefusalScan, refusal: RefusedAction) -> bool:
    action = refusal["action"]
    checkout = action["checkout"]
    keys = [_progress_key(checkout, "retry", action["signature"])]
    keys.extend(_progress_key(checkout, "work", target) for target in action["targets"])
    keys.extend(_progress_key(checkout, "status", target) for target in action["status_targets"])
    return any(state["progress"].get(key, 0) > refusal["at"] for key in keys)


def _classifier_reason(entry: transcripts.TranscriptEntry, block: transcripts.ContentBlock) -> str:
    """Read the reason for a classifier refusal from its tool result."""
    if entry.get("toolDenialKind") != "automode-blocked" or block.get("is_error") is not True:
        return ""
    body = block.get("content")
    if not isinstance(body, str) or not body.startswith(rca.CLASSIFIER_REFUSAL):
        return ""
    reason = body.removeprefix(rca.CLASSIFIER_REFUSAL).strip().removeprefix("Reason: ")
    return rca.one_line(reason.partition(" If you")[0]) or "The permission check refused the action."


def _observe(state: RefusalScan, position: TranscriptPosition, entry: transcripts.TranscriptEntry, session: str,
             shows_progress: Callable[[str], bool]) -> None:
    try:
        stamp = datetime.fromisoformat(entry.get("timestamp", ""))
    except ValueError:
        return
    if stamp.tzinfo is None:
        return
    at = stamp.timestamp()
    for block in transcripts.blocks_of(entry):
        if entry.get("type") == "assistant":
            if block.get("type") == "tool_use" and (tool_id := block.get("id")):
                position["calls"][tool_id] = _work_action(entry, block)
            elif block.get("type") == "text":
                for line in block.get("text", "").splitlines():
                    if shows_progress(line):
                        cwd = entry.get("cwd", "")
                        targets = [match.group().rstrip(".") for match in re.finditer(r"[\w./-]+", line)]
                        targets.extend(_path_target(cwd, word) for word in tuple(targets) if word)
                        _record_progress(state, _scope(cwd, entry.get("gitBranch", "")), "status", targets, at)
        elif entry.get("type") == "user" and block.get("type") == "tool_result":
            tool_id = block.get("tool_use_id", "")
            action = position["calls"].pop(tool_id, None)
            if action is None:
                continue
            if reason := _classifier_reason(entry, block):
                identity = f"{session}/{tool_id}"
                if identity not in state["covered"]:
                    state["refusals"][identity] = RefusedAction(action=action, at=at, reason=reason[:500])
            elif block.get("is_error") is not True:
                _record_progress(state, action["checkout"], "retry", [action["signature"]], at)
                if action["advances_work"]:
                    _record_progress(state, action["checkout"], "work", action["targets"], at)


def _decoded_path(path: Path, target: Path, deadline: float) -> Path:
    if target.is_file():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=target.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            transcripts.decompress_transcript(path, output, timeout=max(0.001, deadline - time.monotonic()))
        _ = temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def _read_transcript(path: Path, state: RefusalScan, session: str, deadline: float, cache_dir: Path,
                     shows_progress: Callable[[str], bool]) -> bool:
    stat = path.stat()
    source = f"{path}:{stat.st_dev}:{stat.st_ino}"
    compressed = path.suffix == ".zst"
    if compressed:
        source += f":{stat.st_mtime_ns}"
    position = state["positions"].setdefault(str(transcripts.uncompressed_path(path)),
                                             TranscriptPosition(source="", offset=0, complete=False, calls={}))
    if source != position["source"] or (not compressed and stat.st_size < position["offset"]):
        position.update(source=source, offset=0, complete=False, calls={})
    if (compressed and position["complete"]) or (not compressed and stat.st_size == position["offset"]):
        return True
    position["complete"] = False
    decoded = _decoded_path(path, cache_dir / hashlib.sha256(source.encode()).hexdigest(), deadline) if compressed else path
    with decoded.open("rb") as stream:
        _ = stream.seek(position["offset"])
        while time.monotonic() < deadline:
            line = stream.readline()
            if not line:
                position["complete"] = True
                if compressed:
                    decoded.unlink(missing_ok=True)
                return True
            if not compressed and not line.endswith(b"\n"):
                return False
            position["offset"] = stream.tell()
            if any(marker in line for marker in _RECORD_MARKERS):
                _observe(state, position, transcripts.transcript_entry(line), session, shows_progress)
    return False


def _showrunner(member: staff.StaffRow, members: staff.StaffSnapshot) -> staff.StaffRow:
    owner = member
    while owner.kind != "showrunner" and (parent := members.parent_of(owner)) is not None:
        owner = parent
    return owner


def _mentions_action(text: str, refusal: RefusedAction) -> bool:
    action = refusal["action"]
    if action["match_text"]:
        return action["match_text"] in text
    return bool(action["label"] and action["label"] in text and refusal["reason"] in text)


def _names_session(text: str, member: staff.StaffRow) -> bool:
    return (member.current_session in text
            or re.search(rf"(?<![\w-]){re.escape(member.name)}(?![\w-])", text, re.IGNORECASE) is not None)


def _already_asked(refusal: RefusedAction, member: staff.StaffRow, actions: tuple[UserAction, ...],
                   questions: list[update_registration.QuestionRecord]) -> bool:
    for action in actions:
        words = f"{action.title}\n{action.command}\n{action.reason}\n{action.waits}"
        if (not action.dedupe_key.startswith("permission-refusals:")
                and datetime.fromisoformat(action.created_at).timestamp() >= refusal["at"]
                and _mentions_action(words, refusal)
                and (action.requested_by in (member.id, member.current_session, member.name)
                     or _names_session(words, member))):
            return True
    for question in questions:
        words = question.item["text"] + "\n" + question.item.get("question", "")
        if ("review_submission" in question.item or "permission_refusals" in question.item
                or (question.asker != member.id and not _names_session(words, member))):
            continue
        since = datetime.fromisoformat(question.item["since"])
        if since.tzinfo is None:
            since = since.replace(tzinfo=user_zone())
        if since.timestamp() + 60 >= refusal["at"] and _mentions_action(words, refusal):
            return True
    return False


def _file_due(state: RefusalScan, due: dict[str, RefusedAction], member: staff.StaffRow, owner: staff.StaffRow,
              store: ActionStore, actions: tuple[UserAction, ...], questions: list[update_registration.QuestionRecord],
              now: float, machine: str) -> None:
    unasked = {key: refusal for key, refusal in due.items() if not _already_asked(refusal, member, actions, questions)}
    if unasked:
        title = f"How should {member.name} proceed?"
        body = {key: f"- {item['action']['label']}. {item['reason']}" for key, item in unasked.items()}
        since = datetime.fromtimestamp(now, user_zone()).strftime("%Y-%m-%dT%H:%M")
        question = update_registration.file_refusal_question(owner.id, member.id, title, since, body, questions)
        if question.status == "open":
            number = question.item.get("review_id", "")
            first = min(unasked, key=lambda identity: (unasked[identity]["at"], identity))
            reason = (f"The permission check stopped work in the {member.name} session. Answer {number} in Review.\n"
                      + question.item.get("question", "").partition("\n\n")[2])
            action = store.add(
                title=title, command="Tell the session how to proceed.",
                machine=machine, cwd=unasked[first]["action"]["cwd"], requested_by=member.id,
                reason=reason, waits=f"Work in the {member.name} session", concerns=owner.name,
                dedupe_key=f"permission-refusals:{member.id}", key=str(uuid5(NAMESPACE_URL, f"{owner.id}/{number}")),
                match_key_only=True,
            )
            if action.status == "open" and action.key not in state["announced"]:
                state["notices"][action.key] = number
    state["covered"].extend(due)
    for identity in due:
        del state["refusals"][identity]


def _send_notice(notice: RefusalNotice, send: Path, deadline: float) -> bool:
    key, member, owner = notice.key, notice.member, notice.owner
    seconds = min(rca.send_seconds(), deadline - time.monotonic())
    if seconds <= 0 or not owner.current_session:
        return False
    text = (f"For you has a question about a permission refusal in the {member.name} session. "
            f"Check {notice.question or key} in Review and {key} in For you.")
    command = session_send.send_argv("--to", f"session:{owner.current_session}", "--from", "stall-watch",
                                    "--key", f"permission-refusal:{key}", "--once-per-key",
                                    "--text", text, send_script=send)
    try:
        return subprocess.run(command, capture_output=True, check=False, timeout=seconds).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _send_notices(notices: list[RefusalNotice], send: Path, deadline: float) -> None:
    if not notices or time.monotonic() >= deadline:
        return
    with ThreadPoolExecutor(max_workers=len(notices)) as workers:
        futures = [workers.submit(_send_notice, notice, send, deadline) for notice in notices]
        for notice, future in zip(notices, futures, strict=True):
            if future.result():
                del notice.scan["notices"][notice.key]
                notice.scan["announced"].append(notice.key)
                _save_scan(notice.path, notice.scan)


def scan_seconds() -> float:
    return conf.read_or_repository("stall_watch", missing_keys_from_repository=True).number("refusal_scan_seconds")


def _session_transcripts(projects: Path, session: str) -> list[Path]:
    return [*transcripts.transcript_paths(projects, f"*/{session}.jsonl"),
            *transcripts.claude_helper_transcripts(projects, session)]


def scan(now: float, *, projects: Path, folder: Path, send: Path, machine: str, deadline: float,
         shows_progress: Callable[[str], bool], filing_reserve: float = 0) -> None:
    """Check local staff transcripts under the stall-watch lock."""
    minutes = conf.read_or_repository("stall_watch", missing_keys_from_repository=True).whole("refusal_question_minutes")
    delay = max(0, minutes * 60 - filing_reserve)
    members = staff.snapshot()
    store = ActionStore()
    actions: tuple[UserAction, ...] | None = None
    questions: dict[staff.StaffId, list[update_registration.QuestionRecord]] = {}
    notices: list[RefusalNotice] = []
    watched = (*staff.active(members, "unit"), *staff.active(members, "showrunner"), *staff.active(members, "producer"))
    for member in watched:
        if time.monotonic() >= deadline:
            break
        if not member.current_session or staff.member_machine(member) not in ("", machine):
            continue
        try:
            path = folder / f"{member.id}.json"
            state = _read_scan(path)
            before = json.dumps(state)
            if member.current_session not in state["sessions"]:
                state["sessions"].append(member.current_session)
            complete = True
            try:
                for session in state["sessions"]:
                    for source in _session_transcripts(projects, session):
                        if not _read_transcript(source, state, session, deadline, folder / "decoded", shows_progress):
                            complete = False
                        if time.monotonic() >= deadline:
                            break
                    if time.monotonic() >= deadline:
                        break
            finally:
                if json.dumps(state) != before:
                    _save_scan(path, state)
            owner = _showrunner(member, members)
            if complete and time.monotonic() < deadline:
                before = json.dumps(state)
                for key, refusal in list(state["refusals"].items()):
                    if _recovered(state, refusal):
                        del state["refusals"][key]
                due = {key: refusal for key, refusal in state["refusals"].items()
                       if refusal["at"] + delay <= now and Path(refusal["action"]["cwd"]).is_absolute()}
                if due:
                    if actions is None:
                        actions = store.list()
                    if owner.id not in questions:
                        document = owner.doc.path if isinstance(owner.doc, (staff.LiveDoc, staff.WrappedDoc)) else None
                        questions[owner.id] = update_registration.question_records_for_owner(
                            owner.id, strict=True, document=document)
                    _file_due(state, due, member, owner, store, actions, questions[owner.id], now, machine)
                if json.dumps(state) != before:
                    _save_scan(path, state)
            notices.extend(RefusalNotice(path, state, key, number, member, owner)
                           for key, number in state["notices"].items())
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError,
                update_registration.RegistrationFailure) as error:
            print(f"stall-watch: refusal scan for {member.name}: {type(error).__name__}: {error}", file=sys.stderr)
    _send_notices(notices, send, deadline)
