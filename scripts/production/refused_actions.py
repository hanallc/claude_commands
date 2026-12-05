"""File one For you question for a staff member's unresolved permission refusals."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, TypedDict, cast
from uuid import NAMESPACE_URL, uuid5

from scripts.for_you.action import ActionStore, UserAction
from scripts.lib import conf, transcripts
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.user_zone import user_zone
from scripts.message import rca, session_send, sessions
from scripts.production import staff

if TYPE_CHECKING:
    from scripts.production import update_registration

_FILE_CHANGES = frozenset(("Edit", "Write", "MultiEdit", "NotebookEdit"))
_GIT_PROGRESS = re.compile(r"^git(?: -C \S+)? (?:commit|merge|cherry-pick|push)\b")
_RECORD_MARKERS = (b'"tool_use"', b'"tool_result"', b'done:', b'gate:')


class WorkAction(TypedDict):
    cwd: str
    branch: str
    signature: str
    label: str
    match_text: str
    advances_work: bool


class RefusedAction(TypedDict):
    action: WorkAction
    at: float
    reason: str


class RefusalScan(TypedDict):
    source: str
    offset: int
    complete: bool
    calls: dict[str, WorkAction]
    refusals: dict[str, RefusedAction]
    covered: list[str]
    notices: list[str]


class RefusalNotice(NamedTuple):
    path: Path
    scan: RefusalScan
    key: str
    member: staff.StaffRow
    owner: staff.StaffRow


def _read_scan(path: Path) -> RefusalScan:
    try:
        state = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return RefusalScan(source="", offset=0, complete=False, calls={}, refusals={}, covered=[], notices=[])
    if not isinstance(state, dict):
        raise ValueError("The refusal scan record needs an object.")
    return cast(RefusalScan, cast(object, state))


def _save_scan(path: Path, state: RefusalScan) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, json.dumps(state) + "\n", new_file_mode=0o600)


def _work_action(entry: rca.TranscriptEntry, block: rca.ContentBlock) -> WorkAction:
    options = {name: value for name, value in block.get("input", {}).items() if name != "description"}
    name = block.get("name", "")
    command = options.get("command")
    path = options.get("file_path") or options.get("notebook_path")
    words = command if isinstance(command, str) else path if isinstance(path, str) else ""
    words = rca.one_line(words)
    signature = hashlib.sha256(json.dumps((name, options), sort_keys=True).encode()).hexdigest()
    return WorkAction(cwd=entry.get("cwd", ""), branch=entry.get("gitBranch", ""), signature=signature,
                      label=f"{name} {words[:300]}".strip(), match_text=words[:300],
                      advances_work=name in _FILE_CHANGES or name == "Bash" and bool(_GIT_PROGRESS.match(words)))


def _prune_recovered(state: RefusalScan, at: float, cwd: str, branch: str, signature: str = "") -> None:
    for identity, refusal in list(state["refusals"].items()):
        action = refusal["action"]
        if (refusal["at"] < at and (action["cwd"], action["branch"]) == (cwd, branch)
                and (not signature or action["signature"] == signature)):
            del state["refusals"][identity]


def _observe(state: RefusalScan, entry: rca.TranscriptEntry, session: str,
             shows_progress: Callable[[str], bool]) -> None:
    try:
        stamp = datetime.fromisoformat(entry.get("timestamp", ""))
    except ValueError:
        return
    if stamp.tzinfo is None:
        return
    at = stamp.timestamp()
    for block in rca.blocks_of(entry):
        if entry.get("type") == "assistant":
            if block.get("type") == "tool_use" and (tool_id := block.get("id")):
                state["calls"][tool_id] = _work_action(entry, block)
            elif block.get("type") == "text" and shows_progress(block.get("text", "")):
                _prune_recovered(state, at, entry.get("cwd", ""), entry.get("gitBranch", ""))
        elif entry.get("type") == "user" and block.get("type") == "tool_result":
            tool_id = block.get("tool_use_id", "")
            action = state["calls"].pop(tool_id, None)
            if action is None:
                continue
            if reason := rca.classifier_reason(entry, block):
                identity = f"{session}/{tool_id}"
                if identity not in state["covered"]:
                    state["refusals"][identity] = RefusedAction(action=action, at=at, reason=reason[:500])
            elif block.get("is_error") is not True:
                _prune_recovered(state, at, action["cwd"], action["branch"],
                                 "" if action["advances_work"] else action["signature"])


def _read_transcript(path: Path, state: RefusalScan, session: str, deadline: float,
                     shows_progress: Callable[[str], bool]) -> bool:
    stat = path.stat()
    source = f"{path}:{stat.st_dev}:{stat.st_ino}"
    compressed = path.suffix == ".zst"
    if compressed:
        source += f":{stat.st_mtime_ns}"
    if source != state["source"] or (not compressed and stat.st_size < state["offset"]):
        state.update(source=source, offset=0, complete=False, calls={})
    if (compressed and state["complete"]) or (not compressed and stat.st_size == state["offset"]):
        return True
    state["complete"] = False
    with transcripts.open_transcript(path) as stream:
        _ = stream.seek(state["offset"])
        while time.monotonic() < deadline:
            line = stream.readline()
            if not line:
                state["complete"] = True
                return True
            if not line.endswith(b"\n"):
                return False
            state["offset"] = stream.tell()
            if any(marker in line for marker in _RECORD_MARKERS):
                _observe(state, rca.transcript_entry(line), session, shows_progress)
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
        if "review_submission" in question.item or (question.asker != member.id and not _names_session(words, member)):
            continue
        since = datetime.fromisoformat(question.item["since"])
        if since.tzinfo is None:
            since = since.replace(tzinfo=user_zone())
        if since.timestamp() + 60 >= refusal["at"] and _mentions_action(words, refusal):
            return True
    return False


def _file_due(state: RefusalScan, member: staff.StaffRow, owner: staff.StaffRow, store: ActionStore,
              now: float, delay: float, machine: str) -> None:
    covered = set(state["covered"])
    due = {key: refusal for key, refusal in state["refusals"].items()
           if key not in covered and refusal["at"] + delay <= now and Path(refusal["action"]["cwd"]).is_absolute()}
    if not due:
        return
    from scripts.production import update_registration

    records = store.list()
    questions = update_registration.question_records_for_owner(owner.id, strict=True)
    if member.kind == "producer" and member.id != owner.id:
        questions.extend(update_registration.question_records_for_owner(member.id, strict=True))
    unasked = {key: refusal for key, refusal in due.items() if not _already_asked(refusal, member, records, questions)}
    if unasked:
        dedupe = f"permission-refusals:{member.id}"
        open_action = next((action for action in records
                            if action.status == "open" and action.dedupe_key == dedupe
                            and action.requested_by == member.id), None)
        first = min(unasked, key=lambda identity: (unasked[identity]["at"], identity))
        lines = [f"- {item['action']['label']}. {item['reason']}" for item in unasked.values()]
        reason = (open_action.reason if open_action is not None
                  else f"The permission check stopped work in the {member.name} session.")
        for line in dict.fromkeys(lines):
            if line not in reason.splitlines():
                reason += "\n" + line
        action = store.add(
            title=f"How should {member.name} proceed?",
            command="Tell the session how to proceed.",
            machine=machine, cwd=unasked[first]["action"]["cwd"], requested_by=member.id,
            reason=reason, waits=f"Work in the {member.name} session", concerns=owner.name, dedupe_key=dedupe,
            key=open_action.key if open_action is not None else str(uuid5(NAMESPACE_URL, first)),
        )
        if open_action is None and action.status == "open" and action.key not in state["notices"]:
            state["notices"].append(action.key)
    state["covered"].extend(due)
    for identity in due:
        del state["refusals"][identity]


def _send_notice(notice: RefusalNotice, send: Path, deadline: float) -> bool:
    key, member, owner = notice.key, notice.member, notice.owner
    seconds = min(rca.send_seconds(), deadline - time.monotonic())
    if seconds <= 0 or not owner.current_session:
        return False
    text = (f"For you has a question about a permission refusal in the {member.name} session. "
            f"Review {key} and check what work can continue.")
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
                notice.scan["notices"].remove(notice.key)
                _save_scan(notice.path, notice.scan)


def scan(now: float, *, projects: Path, folder: Path, send: Path, machine: str, deadline: float,
         shows_progress: Callable[[str], bool]) -> None:
    """Check local staff transcripts under the stall-watch lock."""
    delay = conf.read_or_repository("stall_watch", missing_keys_from_repository=True).whole("refusal_question_minutes") * 60
    members = staff.snapshot()
    store = ActionStore()
    notices: list[RefusalNotice] = []
    watched = (*staff.active(members, "unit"), *staff.active(members, "showrunner"), *staff.active(members, "producer"))
    for member in watched:
        if time.monotonic() >= deadline:
            break
        if not member.current_session or staff.member_machine(member) not in ("", machine):
            continue
        try:
            source = sessions.latest_transcript(member.current_session, projects)
            if source is None:
                continue
            path = folder / f"{member.id}.json"
            state = _read_scan(path)
            before = json.dumps(state)
            complete = _read_transcript(source, state, member.current_session, deadline, shows_progress)
            if json.dumps(state) != before:
                _save_scan(path, state)
            owner = _showrunner(member, members)
            if complete and time.monotonic() < deadline:
                before = json.dumps(state)
                _file_due(state, member, owner, store, now, delay, machine)
                if json.dumps(state) != before:
                    _save_scan(path, state)
            notices.extend(RefusalNotice(path, state, key, member, owner) for key in state["notices"])
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"stall-watch: refusal scan for {member.name}: {type(error).__name__}", file=sys.stderr)
    _send_notices(notices, send, deadline)
