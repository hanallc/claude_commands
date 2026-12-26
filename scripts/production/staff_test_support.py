"""The shared owner/Mac staff fixture, source builders and real fake-SSH transport."""
from __future__ import annotations

import atexit
import fcntl
import io
import json
import os
import pwd
import runpy
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
from subprocess import run as run_fixture_git
import sys
import tempfile
import time
import traceback
import types
import unittest
from collections import deque
from collections.abc import Callable, Generator, Mapping, Sequence
from contextvars import ContextVar
from contextlib import AbstractContextManager, ExitStack, contextmanager, redirect_stderr, redirect_stdout
from io import IOBase
from datetime import UTC, datetime
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from types import CodeType
from typing import TYPE_CHECKING, IO, Literal, Protocol, TextIO, TypedDict, cast, override
from unittest import mock
from uuid import NAMESPACE_URL, uuid5

from scripts.lib.groups_file_test_support import checked_groups_file
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib import conf
from scripts.lib.conf_fixture import APPROVED_CLI_CHOICES
from scripts.lib.test_models_registry import write_registry
from scripts.lib.testing_marker import active_test_run_folder
from scripts.message import review_hold
from scripts.accounts import worker_names
from scripts.production import staff
from scripts.herdr import pane_launch
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.agents import member_launch, pane_record, remote, staff_record
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.production.development_roles import base_kind, staff_kind

if TYPE_CHECKING:
    from scripts.message import send

# A live worker moves only with an open task, so its tests are in test_worker_switch.py.
LIVE_DIRECTOR_KINDS: tuple[staff.Kind, ...] = ("producer", "showrunner", "unit")
_LOGIN_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
# The import makes no folder. The first fixture makes it below the run folder, when the run starts
# before the import. The cleanup of that folder removes it after a stop (List 6475). A TemporaryDirectory
# that is collected during a test writes a ResourceWarning into the stderr that the test reads (List 2840).
_FIXTURE_PARENT = active_test_run_folder() or Path(tempfile.gettempdir())
_FIXTURE_ACCOUNTS = _FIXTURE_PARENT / f"staff-test-accounts-{secrets.token_hex(8)}"
_ = atexit.register(shutil.rmtree, _FIXTURE_ACCOUNTS, ignore_errors=True)
_PRIVATE_STAFF_FILE: ContextVar[Path | None] = ContextVar("private_staff_file", default=None)


@contextmanager
def foreign_hostname() -> Generator[None]:
    """Use one foreign hostname in the test and its Python children."""
    with tempfile.TemporaryDirectory() as directory:
        startup = Path(directory) / "sitecustomize.py"
        _ = startup.write_text('import os, socket\nsocket.gethostname = lambda: os.environ.get("GATE_TEST_HOST", "gate-fixture")\n')
        pythonpath = os.pathsep.join((directory, os.environ.get("PYTHONPATH", "")))
        from scripts.production import production_lifecycle, update_registration
        from scripts.agents import shutdown, unit_retirement

        with (mock.patch.object(shutdown, "local_machine", side_effect=lambda: remote.local_machine()),
              mock.patch.object(unit_retirement, "local_machine", side_effect=lambda: remote.local_machine()),
              mock.patch.object(production_lifecycle, "local_machine", side_effect=lambda: remote.local_machine()),
              mock.patch.object(update_registration, "local_machine", side_effect=lambda: remote.local_machine()),
              mock.patch.object(socket, "gethostname", return_value="gate-fixture"),
              mock.patch.dict(os.environ, {"PYTHONPATH": pythonpath})):
            yield


def fixture_account_home(home: Path) -> Path:
    """Keep fixture sessions outside the login user's real account folders."""
    for candidate, login in ((Path(os.path.abspath(home)), _LOGIN_HOME), (home.resolve(), _LOGIN_HOME.resolve())):
        if candidate.parent == login and candidate.name.startswith((".claude", ".codex")):
            return _FIXTURE_ACCOUNTS / candidate.name
    return home


def _redirect_fixture_accounts() -> None:
    for variable, folder in (("CLAUDE_CONFIG_DIR", ".claude"), ("CODEX_HOME", ".codex")):
        home = Path(os.environ.get(variable) or Path.home() / folder)
        private_home = fixture_account_home(home)
        if private_home != home:
            os.environ[variable] = str(private_home)


_redirect_fixture_accounts()

FIXTURE_GIT: str = shutil.which("git") or "git"
CHECKOUT = Path(__file__).resolve().parents[2]
STAFF_SCRIPT = Path(__file__).with_name("staff.py")
SOURCES_SCRIPT = Path(__file__).with_name("staff_sources.py")
STAFF_OWNER_PARENT_CHECK_SECONDS = 1.0
FixtureMachine = Literal["natedev", "mac"]
UNFILLED_WORKTREE = staff.WorktreeUnfilled()
UNFILLED_DOC = staff.DocUnfilled()
CLAUDE_BACKEND = staff.ClaudeBackend()
DEFAULT_SHOWRUNNER_LOG = Path("production.log")


# These excerpts come from origin/main at 81e02e3ef661bc56228e0a62a426d8b276105ba2.
_PREVIOUS_MAIN_GUARD = '''GUARD_ENROLLMENT_FIELDS = frozenset(("schema", "rows"))


GUARD_UNRELATED_FIELDS = frozenset(("pending_retire", "inputs", "retirement_cleanup", "priority_request_proofs"))


def guard_member(fields: dict[str, object], session: str) -> MatchingShowrunner | GuardMembership:
    if fields.keys() - GUARD_ENROLLMENT_FIELDS - GUARD_UNRELATED_FIELDS:
        return GuardMembership.NEEDS_AUTHORITY
    rows = fields.get("rows")
    if not isinstance(rows, list):
        return GuardMembership.NEEDS_AUTHORITY

    def classify(value: object) -> MatchingShowrunner | GuardMembership | OtherMatchingMember:
        try:
            fields = staff_row_fields(value)
        except ValueError:
            return GuardMembership.NEEDS_AUTHORITY
        row = cast(dict[str, object], value)
        if fields.get("current_session", fields["id"]) != session:
            return GuardMembership.UNENROLLED
        return MatchingShowrunner(row) if fields["kind"] == "showrunner" else OtherMatchingMember.MATCH

    relevant = filter(lambda member: member is not GuardMembership.UNENROLLED,
                      map(classify, cast(list[object], rows)))
    first = next(relevant, GuardMembership.UNENROLLED)
    if first is GuardMembership.NEEDS_AUTHORITY or next(relevant, None) is not None:
        return GuardMembership.NEEDS_AUTHORITY
    return GuardMembership.UNENROLLED if first is OtherMatchingMember.MATCH else first
'''

_PREVIOUS_MAIN_WRITER = r'''def _store(rows: list[StaffRow], pending: set[StaffId], previous: StaffSnapshot, *,
           before_replace: Callable[[], None] | None = None) -> None:
    from scripts.lib import atomic_file

    retained = cast(dict[str, object], _decode(_file().read_text(encoding="utf-8"))) if _file().exists() else {}
    unknown = [row for row in cast(list[dict[str, object]], retained.get("rows", [])) if row["kind"] not in _KINDS]
    _validate(rows, unknown)
    document: StaffRecord = {"schema": 2, "rows": [row.to_json() for row in rows] + unknown}
    if pending:
        document["pending_retire"] = sorted(pending)
    if previous.retirement_cleanup:
        document["retirement_cleanup"] = _retirement_receipts_json(previous.retirement_cleanup)
    if previous.priority_request_proofs:
        document["priority_request_proofs"] = {key.value: outcome
                                               for key, outcome in previous.priority_request_proofs.items()}
    content = json.dumps(document, indent=2, sort_keys=True) + "\n"
    if before_replace is None:
        atomic_file.write_text_atomic(_file(), content)
    else:
        atomic_file.write_text_atomic(_file(), content, before_replace=before_replace)
    _copy_to_mac()
'''

_PREVIOUS_MAIN_SHOW_PARSER = '''def _parser() -> argparse.ArgumentParser:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    verbs = parser.add_subparsers(dest="verb", required=True)
    show = verbs.add_parser("show", help="show the production staff")
    _ = show.add_argument("--kind", choices=_KINDS)
    _ = show.add_argument("--live", action="store_true", help="show live member identities")
    _ = show.add_argument("--under", help="parent staff id or path")
    _ = show.add_argument("--snapshot", action="store_true", help=argparse.SUPPRESS)
    _ = show.add_argument("--gzip", action="store_true", help=argparse.SUPPRESS)
    _ = show.add_argument("--json", action="store_true")
    return parser
'''


def previous_main_guard_member(fields: dict[str, object], session: str) -> object:
    namespace = vars(staff_record).copy()
    exec(compile(_PREVIOUS_MAIN_GUARD, "<previous main guard>", "exec"), namespace)
    classify = cast(Callable[[dict[str, object], str], object], namespace["guard_member"])
    return classify(fields, session)


def previous_main_staff_store(path: Path, rows: list[staff.StaffRow], snapshot: staff.StaffSnapshot) -> None:
    namespace = {**vars(staff), "_file": lambda: path, "_copy_to_mac": lambda: None}
    exec(compile(_PREVIOUS_MAIN_WRITER, "<previous main staff writer>", "exec"), namespace)
    store = cast(Callable[[list[staff.StaffRow], set[staff.StaffId], staff.StaffSnapshot], None], namespace["_store"])
    store(rows, set(snapshot.pending_retire), snapshot)


def previous_main_show(arguments: list[str]) -> int:
    import argparse

    namespace = vars(staff).copy()
    exec(compile(_PREVIOUS_MAIN_SHOW_PARSER, "<previous main show parser>", "exec"), namespace)
    build_parser = cast(Callable[[], argparse.ArgumentParser], namespace["_parser"])
    _ = build_parser().parse_args(arguments)
    return 0


def write_staff_launch_accounts(home: Path, *, claude: str = "claude2", codex: str = "codex1") -> None:
    """Supply numbered selections for a test with a private home."""
    legacy = worker_names.legacy_accounts_state(home).file
    accounts = worker_names.migrated_accounts_state(home).file
    groups = checked_groups_file(accounts.with_name("groups.json"))
    if home.resolve() == _LOGIN_HOME.resolve() or any(
        not path.resolve().is_relative_to(home.resolve()) for path in (legacy, accounts, groups)
    ):
        raise AssertionError(f"staff launch fixture needs a private home: {home}")
    if not groups.exists():
        write_text_atomic(groups, json.dumps(dict.fromkeys(("units", "showrunners", "producers"), claude)) + "\n")
    if not accounts.exists() and not legacy.exists():
        write_text_atomic(accounts, json.dumps({"workers": codex}) + "\n")


def create_staff_launch_claude_account(label: str, login: str) -> None:
    """Give a private launch fixture the base file and the numbered Claude account."""
    from scripts.whoami import note_file
    from scripts.whoami.account_test_support import create_claude_account

    home = Path.home().resolve()
    source = home / ".claude.json"
    if home == _LOGIN_HOME.resolve():
        raise AssertionError(f"staff launch fixture needs a private home: {home}")
    destinations = (source, home / f".{label}", note_file.note_path(label))
    for path in destinations:
        resolved = path.resolve()
        if not resolved.is_relative_to(home):
            raise AssertionError(f"staff launch fixture path {path} resolves to {resolved} outside {home}")
    if not source.exists():
        write_text_atomic(source, "{}\n")
    create_claude_account(label, login)


@contextmanager
def production_staff_record() -> Generator[None, None, None]:
    """Mark each fixture snapshot as production within one alert test."""
    read_snapshot = staff.snapshot

    def snapshot() -> staff.StaffSnapshot:
        return replace(read_snapshot(), production=True)

    with mock.patch.object(staff, "snapshot", side_effect=snapshot):
        yield


def fixture_runtime_id(label: str) -> str:
    """A fake backend returns one repeatable native id for this fixture label."""
    return str(uuid5(NAMESPACE_URL, "staff-test-backend:" + label))


def duty_holder_fixture(duty: staff.Duty, name: str = "duty-holder") -> staff.StaffRow:
    """Make a duty holder for a private staff snapshot."""
    return staff.StaffRow(staff.StaffId(fixture_runtime_id(name)), "producer", name, staff.StaffRoot(),
                          current_session=staff.StaffId(fixture_runtime_id(name + "-session")), duties=(duty,))


def build_fixture_sessions(fallback: str) -> dict[str, str]:
    """Keep the runner's session in children that build or test."""
    return {
        "CLAUDE_CODE_SESSION_ID": (os.environ.get("CLAUDE_CODE_SESSION_ID", "")
                                   if staff.caller_identity() else fallback),
        "CODEX_THREAD_ID": os.environ.get("CODEX_THREAD_ID", ""),
    }


def _claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def _fixture_session_path(identity: str, backend: staff.ClaudeBackend | staff.CodexBackend) -> Path:
    home = fixture_account_home(backend.codex_home if isinstance(backend, staff.CodexBackend) else _claude_home())
    return home / "sessions" / f"{identity}.jsonl" if isinstance(backend, staff.CodexBackend) else home / "projects/fixture" / f"{identity}.jsonl"


def _prepare_fixture_session(identity: str, backend: staff.ClaudeBackend | staff.CodexBackend) -> Path:
    if isinstance(backend, staff.ClaudeBackend):
        home = _claude_home()
        private_home = fixture_account_home(home)
        if private_home != home:
            os.environ["CLAUDE_CONFIG_DIR"] = str(private_home)
    path = _fixture_session_path(identity, backend)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def fixture_session(identity: str, backend: staff.ClaudeBackend | staff.CodexBackend) -> None:
    """Create the private session file that supplies the worker family."""
    path =_prepare_fixture_session(identity, backend)
    path.touch(exist_ok=True)
    if isinstance(backend, staff.CodexBackend):
        home = fixture_account_home(backend.codex_home)
        os.environ["CODEX_HOME"] = str(home)
        row = staff.initial_snapshot().by_current_session(identity)
        if row is None:
            entry = pane_launch.launch("fixture-" + identity, identity, str(home),
                                       {"CODEX_HOME": str(home)}, ["codex"], kind="codex")
            pane_launch.write(pane_launch.record_directory() / ("fixture-" + identity + ".json"), entry)
        elif row.home != staff.SessionHome(home):
            _ = staff.set_home(row.id, staff.SessionHome(home))


def transcript_fixture(row: staff.StaffRow, backend: staff.ClaudeBackend | staff.CodexBackend, *,
                       turns: int = 1, malformed: bool = False) -> tuple[Path, tuple[list[str], list[str], list[str]]]:
    """Write source evidence with private tool data between assignments and final replies."""
    path = _prepare_fixture_session(row.current_session, backend)
    family = backend.family
    assignments = [f"Assignment {index}: preserve this complete requirement. " + "detail " * 90
                   for index in range(turns)]
    replies = [f"Final {index}: completed the required change. " + "proof " * 90
               for index in range(turns)]
    files = [f"src/changed-{index}.py" for index in range(turns)]
    records: list[object] = []
    moved: list[str] = []
    for index, (assignment, reply, file) in enumerate(zip(assignments, replies, files, strict=True)):
        if family == "claude":
            records.extend([
                {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": assignment}]}},
                {"type": "assistant", "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "write", "name": "Edit",
                     "input": {"file_path": file, "content": "PRIVATE_TOOL_REQUEST"}}]}},
                {"type": "user", "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "write", "content": "PRIVATE_TOOL_OUTPUT"}]}},
                {"type": "assistant", "message": {"role": "assistant", "content": [
                    {"type": "text", "text": reply}], "stop_reason": "end_turn"}},
            ])
        else:
            moved.append(file + ".moved")
            patch = f"*** Begin Patch\n*** Update File: {file}\n*** Move to: {moved[-1]}\n+PRIVATE_TOOL_REQUEST\n*** End Patch"
            tool, arguments = ("apply_patch", patch) if index % 2 == 0 else (
                "exec", f"const example = 'tools.apply_patch(\"PRIVATE_TOOL_REQUEST\")'; await tools.apply_patch({json.dumps(patch)});")
            records.extend([
                {"type": "response_item", "payload": {"type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": assignment}]}},
                {"type": "response_item", "payload": {"type": "custom_tool_call", "name": tool, "input": arguments}},
                {"type": "response_item", "payload": {"type": "custom_tool_call_output",
                    "output": "PRIVATE_TOOL_OUTPUT"}},
                {"type": "event_msg", "payload": {"type": "agent_message", "message": reply}},
            ])
    lines = [json.dumps(record) for record in records]
    if malformed:
        lines.insert(1, '{"broken":')
        lines.insert(3, json.dumps({"type": "assistant", "message": None}))
        lines.insert(5, json.dumps(["unexpected record"]))
        lines.append('{"torn":')
    _ = path.write_text("\n".join(lines) + "\n")
    return path, (assignments, replies, files + moved)


def stopped_worker_module(directory: Path) -> Path:
    """Install a child-process lifecycle stub that records the source row.

    The stub patches `stop_resume` when a child imports it, so other children skip that import.
    """
    directory.mkdir()
    _ = (directory / "sitecustomize.py").write_text('''import json, os, sys
from importlib.machinery import PathFinder
from pathlib import Path
def stop(reference, kind=""):
    from scripts.production import staff
    from scripts.agents import stop_resume
    row = staff.by_id(staff.StaffId(reference))
    if os.environ.get("FIXTURE_STOPPED"):
        Path(os.environ["FIXTURE_STOPPED"]).write_text(json.dumps(row.to_json()))
    return stop_resume.Stopped(row.current_session, 987654)
class StopPatch:
    @classmethod
    def find_spec(cls, name, path, target=None):
        if name != "scripts.agents.stop_resume":
            return None
        sys.meta_path.remove(cls)
        spec = PathFinder.find_spec(name, path)
        load = spec.loader.exec_module
        def exec_module(module):
            load(module)
            module.stop = stop
        spec.loader.exec_module = exec_module
        return spec
sys.meta_path.insert(0, StopPatch)
''')
    return directory


def switch_backend_stub() -> str:
    """Create a native destination and check the staff row at dispatch."""
    return r'''import os, sys
from pathlib import Path
from unittest.mock import patch
from scripts.production import staff, worker_admission as admission
from scripts.production.staff_test_support import fixture_runtime_id, fixture_session
from scripts.agents import stop_resume
args = sys.argv[1:]
run = Path(args[args.index("--session-dir") + 1])
allowed = admission.admit(args[args.index("--name") + 1], run)
row = allowed.slot.row
def start(handoff):
    identity = fixture_runtime_id("destination:" + row.id + "codex")
    fixture_session(identity, staff.CodexBackend(Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))))
    return identity
def dispatch(published):
    assert staff.by_id(row.id) == published.row
    return admission.SwitchState.ASSIGNMENT_ACCEPTED
with patch.object(stop_resume, "stop", return_value=stop_resume.Stopped(row.current_session, 987654)):
    admission.switch_worker(allowed, "codex", start=start, dispatch=dispatch, cleanup=lambda identity: admission.NoDestinationToStop())
'''


def fixture_unit_saved_name(row: staff.StaffRow, name: str) -> staff.StaffRow:
    """Seed an old unit name in the private staff file."""
    configured = os.environ.get("STAFF_FILE") or os.environ.get("STAFF_TEST_OWNER_FILE")
    if base_kind(row.kind) != "unit" or not configured:
        raise AssertionError("A saved unit name requires a private staff fixture.")
    path = Path(configured).resolve()
    temporary_roots = (Path(tempfile.gettempdir()), Path("/tmp"))
    if path != _PRIVATE_STAFF_FILE.get() and not any(path.is_relative_to(root.resolve()) for root in temporary_roots):
        raise AssertionError("The staff fixture must be in a temporary directory.")
    with path.with_name(path.name + ".lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        document = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        fields = next(value for value in cast(list[dict[str, object]], document["rows"]) if value["id"] == row.id)
        fields["name"] = name
        write_text_atomic(path, json.dumps(document, indent=2, sort_keys=True) + "\n")
    return replace(row, name=name)


def legacy_producer_fixture(identity: staff.StaffId, profile: str) -> staff.StaffRow:
    """Write a producer mark in the old fixture format."""
    path = staff.record_path()
    record = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
    for row in cast(list[dict[str, object]], record["rows"]):
        if row["id"] == identity:
            assert row["kind"] in ("producer", "test_producer")
            if profile:
                row[staff.LEGACY_PRODUCER_MARK] = profile
            else:
                _ = row.pop(staff.LEGACY_PRODUCER_MARK, None)
            write_text_atomic(path, json.dumps(record))
            return staff.StaffRow.from_json(row)
    raise AssertionError(f"no fixture producer {identity}")


def fixture_member(kind: staff.Kind, *, name: str,
                   parent: staff.StaffId | staff.ReportsTo | staff.StaffRoot | None = None,
                   worktree: staff.PresentWorktree | staff.RemovedWorktree | staff.WorktreeUnfilled = UNFILLED_WORKTREE,
                   doc: staff.LiveDoc | staff.WrappedDoc | staff.DocUnfilled = UNFILLED_DOC,
                   showrunner_log: staff.ShowrunnerLog | staff.ShowrunnerLogUnfilled = staff.SHOWRUNNER_LOG_UNFILLED,
                   runtime_id: str = "",
                   backend: staff.ClaudeBackend | staff.CodexBackend = CLAUDE_BACKEND) -> staff.StaffRow:
    """Publish the identity returned by the private fixture backend, never live evidence."""
    kind = staff.admission_kind(kind, name)
    relationship = (parent if isinstance(parent, (staff.ReportsTo, staff.StaffRoot)) else
                    staff.ReportsTo(parent) if parent is not None else staff.StaffRoot())
    parent_id = relationship.id if isinstance(relationship, staff.ReportsTo) else None
    existing = [row for row in staff.initial_snapshot().find(kind=kind, parent=parent_id)
                if row.name == name and row.parent == relationship]
    identity = runtime_id or (existing[0].current_session if len(existing) == 1 else
                              fixture_runtime_id(f"{kind}:{parent_id or ''}:{name}"))
    if (base_kind(kind) == "showrunner" and not isinstance(doc, staff.DocUnfilled)
            and isinstance(showrunner_log, staff.ShowrunnerLogUnfilled)
            and all(isinstance(row.showrunner_log, staff.ShowrunnerLogUnfilled) for row in existing)):
        showrunner_log = staff.ShowrunnerLog(DEFAULT_SHOWRUNNER_LOG)
    if base_kind(kind) == "worker":
        if parent_id is None:
            raise staff.StaffRefused("a fixture worker requires a parent")
        row = staff.ensure_worker(staff.native_id(identity), name, parent_id)
        fixture_session(identity, backend)
        return staff.by_id(row.id) or row
    if base_kind(kind) == "unit" and not existing:
        try:
            staff.validate_unit_name_for_write(name)
        except staff.StaffRefused:
            # Keep legacy test inputs while the real writer refuses new rows with these names.
            row = staff.ensure(kind, name=f"fixture-{identity}", parent=relationship,
                               worktree=worktree, doc=doc, runtime_id=identity)
            return fixture_unit_saved_name(row, name)
    return staff.ensure(kind, name=name, parent=relationship,
                        worktree=worktree, doc=doc, showrunner_log=showrunner_log, runtime_id=identity)


def fixture_list_producer(name: str = "list-producer") -> staff.StaffRow:
    """Publish a private List producer and name it in the private page.list.owner (List 3016).

    A producer rename or retire needs this row: the List producer check refuses it otherwise.
    """
    folder = conf.directory().resolve()
    shared = (Path("~/.claude/config").expanduser().resolve(), CHECKOUT / "config")
    if "CONF_DIR" not in os.environ or folder in shared:
        raise AssertionError(f"a fixture List producer needs a private CONF_DIR, not {folder}")
    row = fixture_member("producer", name=name)
    _ = write_config_fixture(folder / "console.conf", f"{staff.LIST_KEEPER_KEY}={row.id}\n")
    return row


def use_test_tree(root: staff.StaffRow) -> staff.StaffRow:
    """Mark one private fixture tree with test kinds."""
    path = staff.record_path()
    if (private := _PRIVATE_STAFF_FILE.get()) is None or path.resolve() != private:
        raise AssertionError("a test tree must use the private staff fixture")
    record = staff.initial_snapshot()
    members = {root.id}
    row = root
    while (parent := record.parent_of(row)) is not None:
        members.add(parent.id)
        row = parent
    while descendants := {row.id for row in record.rows if isinstance(row.parent, staff.ReportsTo)
                          and row.parent.id in members and row.id not in members}:
        members.update(descendants)
    changed = replace(record, rows=tuple(
        replace(row, kind=staff_kind(base_kind(row.kind), test=True)) if row.id in members else row
        for row in record.rows))
    write_text_atomic(path, changed.encode())
    result = changed.by_id(root.id)
    assert result is not None
    return result


def fixture_worker(name: str, parent: staff.StaffId, *, runtime_id: str = "",
                   backend: staff.ClaudeBackend | staff.CodexBackend = CLAUDE_BACKEND) -> staff.StaffRow:
    """Publish the fake worker backend's native identity through the real writer."""
    return fixture_member("worker", name=name, parent=parent, runtime_id=runtime_id, backend=backend)


def fixture_roster(entries: dict[str, object], parent: staff.StaffId,
                   codex_home: Path) -> dict[str, object]:
    """Publish private workers before a reader receives their roster references."""
    result: dict[str, object] = {}
    for name, value in entries.items():
        if not isinstance(value, dict):
            result[name] = value
            continue
        entry = dict(cast(dict[str, object], value))
        identity = entry.get("thread_id")
        if not isinstance(identity, str) or not identity:
            result[name] = entry
            continue
        try:
            native = staff.native_id(identity)
        except staff.StaffRefused:
            result[name] = entry
            continue
        fixture_session(native, staff.CodexBackend(codex_home))
        record = staff.initial_snapshot()
        row = record.by_current_session(native)
        if row is None:
            former = next((item for item in record.find(kind="worker", parent=parent)
                           if item.name == name), None)
            row = (staff.update_current_session(former.current_session, native)
                   if former is not None else
                   fixture_worker(name, parent, runtime_id=native,
                                  backend=staff.CodexBackend(codex_home)))
        entry["staff_id"] = row.id
        result[name] = entry
    from scripts.production.session_staff import stored_worker_records
    return stored_worker_records(result)


def fixture_worker_records(entries: dict[str, object], membership: staff.StaffSnapshot) -> dict[str, object]:
    """Read runtime identities for assertions from the current staff rows."""
    from scripts.production import session_staff

    result: dict[str, object] = {}
    for name, raw in entries.items():
        if not isinstance(raw, dict):
            result[name] = raw
            continue
        entry = dict(cast(dict[str, object], raw))
        member = session_staff.worker_row(entry, membership)
        if member is not None:
            entry.update(thread_id=member.current_session, session_id=member.current_session,
                         codex_home=session_staff.worker_home(entry, membership))
        result[name] = entry
    return result


def record_fixture_claude_start(arguments: list[str], *, remote_control: bool = True, messaging_socket: str = "") -> None:
    """The private backend records its own native identity before opening work."""
    from scripts.message import sessions

    identity = (arguments[arguments.index("--resume") + 1] if "--resume" in arguments
                else os.environ["FAKE_CLAUDE_SESSION_ID"])
    fixture_session(identity, CLAUDE_BACKEND)
    pid = int(os.environ["FAKE_CLAUDE_PID"])
    path = Path(os.environ["NOTIFIER_SESSIONS_DIR"]) / f"{pid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, json.dumps({
        "pid": pid, "procStart": sessions.process_start(pid), "sessionId": identity,
        "name": "fixture Claude", "updatedAt": 1, "formerNames": [], "tmux": "",
        "entrypoint": "cli", "messagingSocketPath": messaging_socket,
        "bridgeSessionId": "session_bridge" if remote_control else "",
    }) + "\n")


class ClaudeBackendFixture:
    """Observe launcher inputs and supply a native id before its opening callback."""

    def __init__(self, identity: str, configuration: Path) -> None:
        self.identity: str = identity
        self.configuration: Path = configuration
        self.arguments: list[str] = []
        self.environment: dict[str, str] = {}
        self.before_opening: staff.StaffSnapshot = staff.StaffSnapshot(())

    def launch(self, name: str, space: str, title: str, cwd: str, environment: dict[str, str],
               kind: str, agent_arguments: list[str], opening: object, timeout_ms: int, *,
               agent: str, configured: member_launch.ConfiguredLaunch | member_launch.LaunchWithoutStaff =
               member_launch.LAUNCH_WITHOUT_STAFF) -> object:
        from scripts.herdr import herdr

        del name, space, title, cwd, kind, timeout_ms, agent, configured
        if not isinstance(opening, herdr.OpeningPrompt):
            raise AssertionError("new Claude admission needs an opening prompt")
        self.arguments = list(agent_arguments)
        self.environment = dict(environment)
        fixture_session(self.identity, CLAUDE_BACKEND)
        _ = opening.before_prompt(herdr.SessionTranscript(self.configuration, self.identity))
        self.before_opening = staff.snapshot()
        return herdr.AgentLaunched("w1:p1", herdr.PromptSubmitted(datetime.fromtimestamp(0, UTC)))


@contextmanager
def private_publication_peer(root: Path) -> Generator[None]:
    """Answer peer checks when a fixture uses a different SSH transport."""
    from scripts.production.fake_ssh import publication_reply

    send = cast(Callable[..., object], getattr(staff, "_remote"))

    def route(arguments: list[str], *, input_text: str | None = None, machine: str = staff.OWNER_MACHINE) -> object:
        if arguments[0] != "publication-unmanaged":
            options = {} if input_text is None else {"input_text": input_text}
            return send(arguments, machine=machine, **options)
        reply = publication_reply([*arguments, "--json"], machine, root)
        if reply.status:
            raise staff.StaffRefused(reply.stderr.strip().removeprefix("StaffRefused: "))
        return cast(object, json.loads(reply.stdout))

    with mock.patch.object(staff, "_remote", side_effect=route):
        yield


# Programs such as cargo-style can keep a path after the fixture ends.
_PROGRAM_FOLDERS: dict[tuple[int, Path], Path] = {}


def _remove_program_folder(owner: int, folder: Path) -> None:
    # A fork also copies the exit callbacks.
    if os.getpid() == owner:
        shutil.rmtree(folder, ignore_errors=True)


def _programs_without_courier(source: Path) -> str:
    key = (os.getpid(), source)
    folder = _PROGRAM_FOLDERS.get(key)
    if folder is None:
        folder = Path(tempfile.mkdtemp(prefix="programs-", dir=_FIXTURE_PARENT))
        _ = atexit.register(_remove_program_folder, key[0], folder)
        _PROGRAM_FOLDERS[key] = folder
    else:
        folder.mkdir(mode=0o700, exist_ok=True)
    present = set(os.listdir(folder))
    for name in os.listdir(source):
        if name != "cargo-courier" and name not in present:
            (folder / name).symlink_to(source / name)
    return str(folder)


def _hide_courier(variables: dict[str, str], root: Path, contexts: ExitStack) -> None:
    """Hide the machine's cargo-courier during the fixture. Keep programs below the test root visible."""
    if "PATH" not in variables:
        return
    # A nested fixture can already have the folder of links in PATH.
    originals: dict[str, deque[str]] = {}
    folders: list[str] = []
    for entry in variables["PATH"].split(os.pathsep):
        folder = entry
        if os.path.exists(os.path.join(entry, "cargo-courier")):
            source = Path(entry).resolve()
            if not source.is_relative_to(root):
                folder = _programs_without_courier(source)
        originals.setdefault(folder, deque()).append(entry)
        folders.append(folder)
    search = os.pathsep.join(folders)
    if search == variables["PATH"]:
        return
    variables["PATH"] = search

    def restore() -> None:
        # A folder that the caller added to PATH stays.
        if "PATH" in variables:
            variables["PATH"] = os.pathsep.join(
                originals[entry].popleft() if originals.get(entry) else entry
                for entry in variables["PATH"].split(os.pathsep)
            )

    _ = contexts.callback(restore)


@contextmanager
def isolated_staff_file(path: Path, environment: dict[str, str], *, private_model_config: bool = False,
                        message_root: Path | None = None) -> Generator[None]:
    """Use private staff and registry paths in this process and its fixture children."""
    environment["STAFF_FILE"] = str(path)
    root = (message_root or path.parent).resolve()
    from scripts.lib.python_startup.sitecustomize import startup_pythonpath

    home = Path(environment.get("HOME") or Path.home()).resolve()
    state = Path(environment.get("XDG_STATE_HOME") or os.environ.get("XDG_STATE_HOME") or home / ".local/state").resolve()
    if not state.is_relative_to(root):
        state = (root / "state").resolve()
    if not state.is_relative_to(root):
        raise AssertionError(f"Unsafe private state {state}")
    environment["HOME"] = str(home if home.is_relative_to(root) else root)
    environment["XDG_STATE_HOME"] = str(state)
    from scripts.lib.python_startup.message_guard_test_support import share_report

    share_report()
    environment["DEVTOOLS_TEST_MESSAGE_REPORT"] = os.environ.get("DEVTOOLS_TEST_MESSAGE_REPORT", "")
    environment["DEVTOOLS_TEST_MESSAGE_GUARD"] = "1"
    environment["PYTHONPATH"] = startup_pythonpath(environment.get("PYTHONPATH", os.environ.get("PYTHONPATH", "")))
    if "XDG_CONFIG_HOME" not in environment or environment["XDG_CONFIG_HOME"] == os.environ.get("XDG_CONFIG_HOME"):
        environment["XDG_CONFIG_HOME"] = str(path.parent / "config")
    _ = environment.setdefault("CLAUDE_CONFIG_DIR", str(path.parent / "claude"))
    _ = environment.setdefault("NOTIFIER_STATE_DIR", str(path.parent / "notifier"))
    for key, folder in (
        ("SHOWRUNNER_STATE_DIR", "showrunners"),
        ("NOTIFIER_SESSIONS_DIR", "sessions"),
        ("HERDR_PANE_RECORD_DIR", "panes"),
        # Session folders belong to staff members; a fixture member never makes one in the live root.
        ("SESSION_TEMP_ROOT", "session"),
    ):
        _ = environment.setdefault(key, str(path.parent / folder))
    # A row removal edits the restart record; a fixture never edits the live one.
    _ = environment.setdefault("SHUTDOWN_STATE_DIR", os.environ.get("SHUTDOWN_STATE_DIR", str(path.parent / "shutdown")))
    with ExitStack() as contexts:
        inherited = {"PATH": os.environ["PATH"]} if "PATH" in os.environ else {}
        for variables in (environment, inherited):
            _hide_courier(variables, root, contexts)
        configured = environment.get("CONF_DIR") or os.environ.get("CONF_DIR")
        # The gate selects the settings of the checkout for each module. A fixture writes to its own folder.
        if private_model_config or configured is None or Path(configured).resolve() == CHECKOUT / "config":
            root.mkdir(parents=True, exist_ok=True)
            configured = contexts.enter_context(tempfile.TemporaryDirectory(prefix="staff-config-", dir=root))
            folder = Path(configured)
            if private_model_config:
                _ = write_registry(folder / "models.conf")
                _ = (folder / "cli.conf").write_text(APPROVED_CLI_CHOICES, encoding="utf-8")
                _ = contexts.enter_context(cast(AbstractContextManager[object], mock.patch.dict(
                    os.environ, {"MODELS_CONFIG_FILE": str(folder / "models.conf")})))
            _ = config_environment(folder)
        configuration = Path(configured) / "staff.conf"
        models = configuration.with_name("models.conf")
        if not models.exists():
            _ = write_registry(models)
        if not configuration.exists():
            _ = write_config_fixture(configuration, "producer_workspace=producers\n")
            build_settings = configuration.with_name("build_folders.conf")
            if not build_settings.exists():
                from scripts.lint.memory_test_support import write_private_build_roots

                _ = write_config_fixture(build_settings)
                write_private_build_roots(build_settings, configuration.parent / "build")
        environment["CONF_DIR"] = configured
        _ = contexts.enter_context(cast(AbstractContextManager[object], mock.patch.dict(os.environ, {
            "STAFF_FILE": str(path),
            **inherited,
            "CLAUDE_CONFIG_DIR": environment["CLAUDE_CONFIG_DIR"],
            "NOTIFIER_STATE_DIR": environment["NOTIFIER_STATE_DIR"],
            "SHOWRUNNER_STATE_DIR": environment["SHOWRUNNER_STATE_DIR"],
            "NOTIFIER_SESSIONS_DIR": environment["NOTIFIER_SESSIONS_DIR"],
            "HERDR_PANE_RECORD_DIR": environment["HERDR_PANE_RECORD_DIR"],
            "XDG_CONFIG_HOME": environment["XDG_CONFIG_HOME"],
            "HOME": environment["HOME"],
            "PYTHONPATH": environment["PYTHONPATH"],
            "DEVTOOLS_TEST_MESSAGE_GUARD": "1",
            "XDG_STATE_HOME": environment["XDG_STATE_HOME"],
            "SESSION_TEMP_ROOT": environment["SESSION_TEMP_ROOT"],
            "SHUTDOWN_STATE_DIR": environment["SHUTDOWN_STATE_DIR"],
            "CODEX_HOME": environment.get("CODEX_HOME", os.environ.get("CODEX_HOME", "")),
            "CONF_DIR": environment["CONF_DIR"],
        })))
        for name in ("showrunners", "scripts.production.showrunners"):
            module = sys.modules.get(name)
            if module is not None:
                for key in ("NOTIFIER_STATE_DIR", "SHOWRUNNER_STATE_DIR"):
                    _ = contexts.enter_context(mock.patch.object(module, key, Path(environment[key])))
        for name in ("pane_record", "scripts.agents.pane_record"):
            module = sys.modules.get(name)
            if module is not None:
                _ = contexts.enter_context(mock.patch.object(
                    module, "RECORD_DIR", Path(environment["HERDR_PANE_RECORD_DIR"]),
                ))
        _ = contexts.enter_context(isolated_unread_requests(root))
        _ = contexts.callback(_PRIVATE_STAFF_FILE.reset, _PRIVATE_STAFF_FILE.set(path.resolve()))
        yield


def showrunner_relationship(name: str, parent: str = "") -> staff.StaffRow:
    """Find fixture identities by their short names, then set the desired edge."""
    with staff.operation():
        rows = {row.name: row for row in staff.initial_snapshot().rows if base_kind(row.kind) == "showrunner"}

        def intended_row(short_name: str) -> staff.StaffRow:
            if short_name not in rows:
                rows[short_name] = fixture_member("showrunner", name=short_name)
            return rows[short_name]

        child = intended_row(name)
        destination = staff.ReportsTo(intended_row(parent).id) if parent else staff.StaffRoot()
        return staff.move(child.id, destination) if child.parent != destination else child


def recorded_showrunner(name: str, doc: Path, parent: str = "", *,
                        log: Path = DEFAULT_SHOWRUNNER_LOG) -> staff.StaffRow:
    """Record the document that identifies one private production owner."""
    rows = [row for row in staff.initial_snapshot().find(kind=staff.admission_kind("showrunner", name)) if row.name == name]
    row = rows[0] if rows and not parent else showrunner_relationship(name, parent)
    location = staff.LiveDoc(remote.local_machine(), doc)
    if row.doc != location:
        row = staff.set_doc(row.id, location)
    if isinstance(row.showrunner_log, staff.ShowrunnerLog):
        return row
    return staff.ensure("showrunner", name=row.name, parent=row.parent, showrunner_log=staff.ShowrunnerLog(log))


def fixture_unit_location(owner: staff.StaffRow, unit: str, location: Path) -> staff.StaffRow:
    """Record a canonical unit and its explicit local location without changing files."""
    from scripts.production import unit_names

    row = fixture_member("unit", name=unit_names.name(unit), parent=owner.id)
    return staff.set_worktree(row.id, staff.PresentWorktree(remote.local_machine(), location), expected=row.worktree)


def recorded_unit(showrunner: str, unit: str, worktree: Path, doc: Path, *,
                  plan: str = "standby") -> staff.StaffRow:
    """Record private unit locations and configuration through the shared fixture writers."""
    _ = recorded_showrunner(showrunner, doc)
    row = unit_membership(showrunner, unit)
    row = staff.set_worktree(row.id, staff.PresentWorktree(remote.local_machine(), worktree), expected=row.worktree)
    worktree.mkdir(parents=True, exist_ok=True)
    if not (worktree / ".git").exists():
        _ = run_fixture_git([FIXTURE_GIT, "init", "-b", "fixture", str(worktree)],
                            check=True, capture_output=True)
    head = run_fixture_git([FIXTURE_GIT, "-C", str(worktree), "rev-parse", "--verify", "HEAD"],
                           check=False, capture_output=True)
    if head.returncode:
        _ = run_fixture_git([FIXTURE_GIT, "-C", str(worktree), "-c", "user.name=Fixture",
                             "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-m", "fixture"],
                            check=True, capture_output=True)
    write_text_atomic(worktree / ".unit.toml", f"plan = {json.dumps(plan)}\nresponsibilities = []\n")
    return row


def showrunner_launch(row: staff.StaffRow, session_id: str, environment: dict[str, str]) -> None:
    """Pin timer identities when several fixture timers share one production doc."""
    launch =pane_record.launch(f"fixture:{session_id}", session_id, str(CHECKOUT), {}, ["claude", "-n", row.name])
    with mock.patch.object(pane_record, "RECORD_DIR", Path(environment["HERDR_PANE_RECORD_DIR"])):
        pane_record.write("agents", launch)


def unit_membership(showrunner: str, unit: str) -> staff.StaffRow:
    """Add an intended fixture member using its displayed short name."""
    from scripts.production import unit_names

    parents = [row for row in staff.initial_snapshot().find(kind=staff.admission_kind("showrunner", showrunner)) if row.name == showrunner]
    parent = parents[0] if parents else fixture_member("showrunner", name=showrunner)
    return fixture_member("unit", name=unit_names.name(unit), parent=parent.id)


def production_membership(showrunner: str, *units: str) -> None:
    """Seed the current members of a fixture production, including an empty one."""
    _ = showrunner_relationship(showrunner)
    for unit in units:
        _ = unit_membership(showrunner, unit)


def source_environment(source: Path) -> dict[str, str]:
    return {key: str(source / folder) for key, folder in (
        ("NOTIFIER_STATE_DIR", "notifier"), ("SHOWRUNNER_STATE_DIR", "showrunners"),
        ("HERDR_PANE_RECORD_DIR", "panes"), ("NOTIFIER_SESSIONS_DIR", "sessions"),
        ("XDG_CONFIG_HOME", "config"),
        ("UNIT_WORKERS_STATE", "unit-workers"), ("ROSTER_RUN_ROOT", "runs"),
        ("ASTRA_REVIEW_DIR", "astra-runs"),
    )}


OWNER_CLI = """import os, runpy, sys
from pathlib import Path
with open(Path(os.environ['STAFF_TEST_CHECKOUT']) / "scripts/lib/package_root.py") as package_root:
    exec(package_root.read(), {"__file__": package_root.name})
from scripts.production.staff_test_support import STAFF_SCRIPT, isolated_source_readers, observe_operation_lock
observe_operation_lock()
# Import platform-dependent Python support before selecting fake Mac transport.
from scripts.production import staff_sources
from scripts.agents import remote
from unittest import mock
sys.platform = os.environ.get('STAFF_TEST_PLATFORM', 'linux')
script = sys.argv.pop(1)
sys.argv[0] = script
# Retire/check verbs discover processes too, even without --live.
with isolated_source_readers(), mock.patch.object(
    remote, 'local_machine', return_value='mac' if sys.platform == 'darwin' else 'natedev',
):
    if script == str(STAFF_SCRIPT):
        from scripts.production import staff
        raise SystemExit(staff.main())
    runpy.run_path(script, run_name='__main__')
"""


def observe_operation_lock() -> None:
    """Let a lock test know a child has reached the real operation flock call."""
    notice = os.environ.get("STAFF_TEST_LOCK_NOTICE", "")
    if not notice:
        return
    watched = Path(os.environ["STAFF_TEST_LOCK_TARGET"])
    original = fcntl.flock
    reported = False

    def report_then_lock(lock_file: int | IOBase, operation: int) -> None:
        nonlocal reported
        if not reported and operation & fcntl.LOCK_EX and watched.exists():
            descriptor = lock_file if isinstance(lock_file, int) else lock_file.fileno()
            opened, target = os.fstat(descriptor), watched.stat()
            if (opened.st_dev, opened.st_ino) == (target.st_dev, target.st_ino):
                with socket.socket(socket.AF_UNIX) as signal:
                    signal.connect(notice)
                    signal.sendall(b"operation")
                reported = True
        original(lock_file, operation)

    _ = mock.patch("fcntl.flock", side_effect=report_then_lock).start()


@contextmanager
def stop_at_staff_write(verb: Literal["rename", "move"], *, after: bool) -> Generator[None]:
    """Stop one writer just before or just after its real staff transaction."""
    original = cast(Callable[..., staff.StaffRow], getattr(staff, verb))

    def stop(*args: object, **kwargs: object) -> staff.StaffRow:
        if after:
            _ = original(*args, **kwargs)
        raise OSError("stopped at staff step")

    with mock.patch.object(staff, verb, side_effect=stop):
        yield


@contextmanager
def isolated_source_readers() -> Generator[None]:
    """Redirect import-bound source paths and prevent live session discovery."""
    from scripts.lib import unit_runs
    from scripts.message import process_table

    with ExitStack() as contexts:
        _ = contexts.enter_context(mock.patch.object(unit_runs, "ASTRA_RUN_ROOT", Path(os.environ["ASTRA_REVIEW_DIR"])))
        # Process-evidence cases install their own private snapshot inside this boundary.
        _ = contexts.enter_context(mock.patch.object(process_table, "snapshot", return_value={}))
        for module_name, attributes in (
            ("showrunners", {
                "NOTIFIER_STATE_DIR": Path(os.environ["NOTIFIER_STATE_DIR"]),
                "SHOWRUNNER_STATE_DIR": Path(os.environ["SHOWRUNNER_STATE_DIR"]),
            }),
            ("pane_record", {"RECORD_DIR": Path(os.environ["HERDR_PANE_RECORD_DIR"])}),
        ):
            qualified = "scripts.production.showrunners" if module_name == "showrunners" else "scripts.agents.pane_record"
            for name in (module_name, qualified):
                module = sys.modules.get(name)
                if module is not None:
                    for attribute, value in attributes.items():
                        _ = contexts.enter_context(mock.patch.object(module, attribute, value))
                    if module_name == "showrunners":
                        _ = contexts.enter_context(mock.patch.object(module, "socket_for", return_value=None))
        for name in ("unit_lookup", "scripts.production.unit_lookup"):
            module = sys.modules.get(name)
            if module is not None:
                _ = contexts.enter_context(mock.patch.object(module, "labeled_sessions", return_value={}))
        yield


# Execute the real CLI against a different temp file: this is the owner, not a
# canned response, so remote reads, writes, and error mapping must all agree.
FAKE_SSH = """import os, runpy, socket, sys
from pathlib import Path
with open(Path(os.environ['STAFF_TEST_CHECKOUT']) / "scripts/lib/package_root.py") as package_root:
    exec(package_root.read(), {"__file__": package_root.name})
from scripts.lib import process_group
from scripts.production.fake_ssh import ColdOwnerCall, answer
reply = answer(sys.argv[1:], os.environ, os.getcwd(), sys.stdin.read)
if not isinstance(reply, ColdOwnerCall):
    sys.stdout.write(reply.stdout)
    sys.stderr.write(reply.stderr)
    raise SystemExit(reply.status)
socket.gethostname = lambda: 'natedev'
from scripts.production.staff_test_support import source_environment
os.environ['STAFF_FILE'] = os.environ['STAFF_TEST_OWNER_FILE']
source = Path(os.environ['STAFF_TEST_OWNER_SOURCE'])
os.environ.update(source_environment(source))
sys.platform = 'linux'
sys.argv = [os.environ['STAFF_TEST_SCRIPT'], *reply.arguments]
from scripts.production.staff_test_support import isolated_source_readers, observe_operation_lock
from scripts.production import staff_sources
observe_operation_lock()
with isolated_source_readers():
    runpy.run_path(sys.argv[0], run_name='__main__')
"""


@dataclass(frozen=True)
class RowProductionFixture:
    """The row locations differ from the timer name."""

    runner: staff.StaffRow
    unit: staff.StaffRow
    worker: staff.StaffRow
    doc: Path
    worktree: Path
    name: str


class StaffOwnerRequest(TypedDict):
    arguments: list[str]
    environment: dict[str, str]
    directory: str
    stdin: str


@dataclass(frozen=True)
class CompiledScript:
    """A script that the warm owner compiles once, and the file state at that read."""

    path: str
    state: tuple[int, int, int, int]
    code: CodeType


def script_state(path: str) -> tuple[int, int, int, int]:
    """Identify one version of a file. A write to the file sets a new change time."""
    status = os.stat(path)
    return (status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns)


def compile_script(path: str) -> CompiledScript:
    """Compile a script as runpy.run_path does, so that each request child does not compile it again."""
    absolute = os.path.abspath(path)
    state = script_state(absolute)
    with io.open_code(absolute) as source:
        return CompiledScript(absolute, state, compile(source.read(), absolute, "exec"))


def run_compiled_main(script: CompiledScript) -> None:
    """Run a compiled script as __main__ with the module fields that runpy.run_path sets."""
    module = types.ModuleType("__main__")
    module.__dict__.update(__file__=script.path, __cached__=None, __loader__=None, __package__="", __spec__=None)
    previous_main, previous_name = sys.modules.get("__main__"), sys.argv[0]
    sys.modules["__main__"], sys.argv[0] = module, script.path
    try:
        exec(script.code, module.__dict__)
    finally:
        sys.argv[0] = previous_name
        if previous_main is not None:
            sys.modules["__main__"] = previous_main


def run_staff_owner_request(connection: socket.socket, request: StaffOwnerRequest,
                            compiled: CompiledScript | None = None) -> None:
    """Run one CLI request in its own child of the warm owner.

    A request for the compiled script runs that code while the file keeps the compiled state.
    """
    environment = request["environment"]
    environment["STAFF_FILE"] = environment["STAFF_TEST_OWNER_FILE"]
    environment.update(source_environment(Path(environment["STAFF_TEST_OWNER_SOURCE"])))
    os.environ.clear()
    os.environ.update(environment)
    tempfile.tempdir = None
    os.chdir(request["directory"])
    sys.argv = request["arguments"]
    sys.stdin = io.StringIO(request["stdin"])
    sys.platform = "linux"
    output, errors = io.StringIO(), io.StringIO()
    status = 0
    with (redirect_stdout(output), redirect_stderr(errors), isolated_source_readers(),
          mock.patch.object(socket, "gethostname", return_value=staff.OWNER_MACHINE)):
        observe_operation_lock()
        try:
            if (compiled is not None and os.path.abspath(sys.argv[0]) == compiled.path
                    and script_state(compiled.path) == compiled.state):
                run_compiled_main(compiled)
            else:
                _ = runpy.run_path(sys.argv[0], run_name="__main__")
        except SystemExit as result:
            status = result.code if isinstance(result.code, int) else 0 if result.code is None else 1
            if isinstance(result.code, str):
                print(result.code, file=sys.stderr)
        except BaseException:
            traceback.print_exc()
            status = 1
    with connection.makefile("wb") as channel:
        _ = channel.write(json.dumps(dict(status=status, stdout=output.getvalue(), stderr=errors.getvalue())).encode() + b"\n")
        channel.flush()


STAFF_OWNER_SERVER = r'''
import json
import os
import select
import signal
import socket
import sys
from contextlib import suppress
from pathlib import Path

# The launch guardian is the parent. It ends this server when the test ends, and the server stops when it is gone.
parent_pid = os.getppid()
close_token = os.environ.pop('STAFF_TEST_OWNER_CLOSE_TOKEN')
with open(Path(os.environ['STAFF_TEST_CHECKOUT']) / "scripts/lib/package_root.py") as package_root:
    exec(package_root.read(), {"__file__": package_root.name})
from scripts.production.staff_test_support import STAFF_OWNER_PARENT_CHECK_SECONDS, compile_script, run_staff_owner_request
from scripts.production import staff_sources

# Each request child runs this code and does not compile the staff script again.
compiled = compile_script(os.environ['STAFF_TEST_SCRIPT']) if os.environ.get('STAFF_TEST_SCRIPT') else None

# Report a matching close request through the request child's exit status.
STOP_REQUEST_EXIT_STATUS = 75

def fork_request(listener, connection, notices, wake):
    pid = os.fork()
    if pid:
        return pid
    status = 0
    try:
        signal.set_wakeup_fd(-1)
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        notices.close()
        wake.close()
        listener.close()
        connection.setblocking(True)
        with connection.makefile('rb') as channel:
            line = channel.readline()
        if line:
            request = json.loads(line)
            if request == {'close': close_token}:
                status = STOP_REQUEST_EXIT_STATUS
            elif isinstance(request, dict) and 'close' not in request:
                run_staff_owner_request(connection, request, compiled)
    finally:
        connection.close()
        os._exit(status)

children = set()
notices, wake = socket.socketpair()
closing = False
with notices, wake:
    # Wake select when a request exits, including during a normal close.
    wake.setblocking(False)
    signal.signal(signal.SIGCHLD, lambda *_: None)
    signal.set_wakeup_fd(wake.fileno(), warn_on_full_buffer=False)
    try:
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            listener.setblocking(False)
            print(listener.getsockname()[1], flush=True)
            while os.getppid() == parent_pid:
                for pid in tuple(children):
                    finished, status = os.waitpid(pid, os.WNOHANG)
                    if not finished:
                        continue
                    children.remove(pid)
                    if os.waitstatus_to_exitcode(status) == STOP_REQUEST_EXIT_STATUS:
                        listener.close()
                        closing = True
                if closing and not children:
                    break
                readers = [notices] if closing else [listener, notices]
                ready, _, _ = select.select(readers, [], [], STAFF_OWNER_PARENT_CHECK_SECONDS)
                if notices in ready:
                    notices.recv(4096)
                    continue
                if listener not in ready or os.getppid() != parent_pid:
                    continue
                try:
                    connection, _ = listener.accept()
                except BlockingIOError:
                    continue
                with connection:
                    children.add(fork_request(listener, connection, notices, wake))
    finally:
        signal.set_wakeup_fd(-1)
        for pid in children:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        for pid in children:
            os.waitpid(pid, 0)
'''


def owner_ssh_in_process(fake: Path, run: Callable[..., subprocess.CompletedProcess[str]]) -> Callable[..., subprocess.CompletedProcess[str]]:
    """Answer an owner call of the fake ssh in this process when the warm owner takes it; start each other command.

    The answer is the one that the fake ssh program gives. The warm owner still runs the staff command in its own child.
    """
    from scripts.production import fake_ssh

    def route(args: object, *positional: object, **options: object) -> subprocess.CompletedProcess[str]:
        stdin = options.get("stdin")
        text = options.get("input")
        if (not positional and isinstance(args, list) and args[:1] == ["ssh"]
                and options.get("capture_output") is True and options.get("text") is True and not options.get("check")
                and options.get("env") is None and options.get("cwd") is None
                and (isinstance(text, str) or (text is None and stdin == subprocess.DEVNULL))
                and fake_ssh.owner_forwarded(os.environ) and shutil.which("ssh") == str(fake)):
            command = [str(item) for item in cast(list[object], args)]
            timeout = options.get("timeout")
            reply = fake_ssh.answer(command[1:], os.environ, os.getcwd(), lambda: text if isinstance(text, str) else "",
                                    float(timeout) if isinstance(timeout, (int, float)) else None)
            if isinstance(reply, fake_ssh.ColdOwnerCall):
                raise AssertionError("the warm owner takes every forwarded call")
            return subprocess.CompletedProcess(command, reply.status, reply.stdout, reply.stderr)
        return run(args, *positional, **options)

    return route


def use_direct_git_locks() -> None:
    """Run short Git lock commands with the same timeout and publication descriptors."""
    from scripts.lib import process_supervisor

    supervised = process_supervisor.run

    def run(command: Sequence[str], *, timeout: float, cwd: Path | None = None, env: Mapping[str, str] | None = None,
            stdin: int | IO[bytes] | IO[str] | None = None, pass_fds: Sequence[int] = (),
            ) -> subprocess.CompletedProcess[str]:
        if command[:2] == ["git", "-C"] and command[3:5] in (["worktree", "lock"], ["worktree", "unlock"]):
            return subprocess.run(command, timeout=timeout, cwd=cwd, env=env, stdin=stdin, pass_fds=pass_fds,
                                  capture_output=True, text=True, check=False)
        return supervised(command, timeout=timeout, cwd=cwd, env=env, stdin=stdin, pass_fds=pass_fds)

    _ = unittest.enterModuleContext(mock.patch.object(process_supervisor, "run", run))


class SharedStaffOwner:
    """Keep one import cache and own all request children for the fixture."""

    def __init__(self, root: Path) -> None:
        self.root: Path = root
        self.lifetime: ExitStack = ExitStack()
        self.pid: int | None = None

    @cached_property
    def port(self) -> str:
        from scripts.lib.process_supervisor import launch as start_staff_owner

        close_token = secrets.token_hex()
        script = self.root / "fake-staff-owner.py"
        write_text_atomic(script, STAFF_OWNER_SERVER)
        errors = self.lifetime.enter_context((self.root / "fake-staff-owner.log").open("w"))
        process = self.lifetime.enter_context(start_staff_owner(
            [sys.executable, str(script)], cwd=self.root,
            env={**os.environ, "TMPDIR": str(self.root), "STAFF_TEST_OWNER_CLOSE_TOKEN": close_token},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors, text=True,
        ))
        self.pid = process.pid
        port = ""

        def stop() -> None:
            from scripts.lib import process_group

            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            try:
                if port:
                    with socket.create_connection(("127.0.0.1", int(port)), timeout=TEST_HANG_GUARD_SECS) as connection:
                        connection.settimeout(max(0, deadline - time.monotonic()))
                        connection.sendall(json.dumps({"close": close_token}).encode() + b"\n")
                _ = process.wait(timeout=max(0, deadline - time.monotonic()))
            except (OSError, subprocess.TimeoutExpired):
                try:
                    process_group.send_process_group(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                _ = process.wait()

        _ = self.lifetime.callback(stop)
        port = cast(TextIO, process.stdout).readline().strip()
        if not port:
            raise RuntimeError(f"The staff owner did not report its port. See {errors.name}.")
        return port

    def close(self) -> None:
        self.lifetime.close()


# A nested fixture replaces the outer guard until its own cleanup.
_release_inbox = review_hold.release_inbox
_release_request = review_hold.release_request


class _NoticeWriter(Protocol):
    def __call__(self, target: str, sender: str, body: str, reason: str, receipt: str, *,
                 print_archive: bool = True) -> send.Result: ...


@contextmanager
def guard_message_paths(root: Path) -> Generator[None]:
    """Check the active fixture before a release or a failed notice writes a file."""
    from scripts.message import send

    private = root.resolve()
    failures: list[str] = []
    writer: _NoticeWriter = send.save_failed_message
    # A nested fixture replaces the outer bound. Keep any writer that the test supplied.
    if isinstance(writer, types.FunctionType) and "fixture_writer" in vars(writer):
        writer = cast(_NoticeWriter, vars(writer)["fixture_writer"])

    def check(path: Path, *, notice: bool = False) -> None:
        if not path.resolve().is_relative_to(private):
            detail = "Unsafe unread notice path. " if notice else ""
            caller = traceback.extract_stack(limit=3)[0]
            failures.append(f"{detail}Unsafe message write {path} outside {private}, caller {caller.filename}:{caller.lineno}")
            raise AssertionError(failures[-1])

    for state_root in review_hold.state_roots():
        if state_root.resolve().is_relative_to(private):
            state_root.mkdir(parents=True, exist_ok=True)

    def inbox() -> Path:
        check(review_hold.message_state_directory() / "releases")
        directory = _release_inbox()
        check(directory)
        return directory

    def request(command: list[str]) -> tuple[Path, str]:
        path, payload = _release_request(command)
        check(path)
        return path, payload

    def notice(target: str, sender: str, body: str, reason: str, receipt: str, *,
               print_archive: bool = True) -> send.Result:
        for path in (send.STATE, review_hold.message_state_directory(), review_hold.release_log_directory(), Path.home()):
            check(path, notice=True)
        check(send.STATE / "undelivered-messages", notice=True)
        return writer(target, sender, body, reason, receipt, print_archive=print_archive)

    setattr(notice, "fixture_writer", writer)
    try:
        with (mock.patch.object(review_hold, "release_inbox", inbox),
              mock.patch.object(review_hold, "release_request", request),
              mock.patch.object(send, "save_failed_message", notice)):
            yield
    finally:
        if failures:
            raise AssertionError(failures[0])


def guard_unread_notices(test: unittest.TestCase, root: Path) -> None:
    _ = test.enterContext(guard_message_paths(root))


@contextmanager
def isolated_unread_requests(root: Path) -> Generator[None]:
    """Save each unread request in the fixture without a worker."""
    from scripts.message import send

    with (mock.patch.object(send, "STATE", review_hold.message_state_directory()),
          guard_message_paths(root),
          mock.patch.object(review_hold, "request_unread_delivery", save_unread_request)):
        yield


def save_unread_request(identity: staff.StaffId, previous: staff.StaffId, host: str = "", restarted: str = "") -> None:
    """Save the release request that request_unread_delivery saves, without its worker."""
    path, payload = review_hold.release_request(review_hold.unread_command(identity, previous, host, restarted))
    write_text_atomic(path, payload)


class StaffTestCase(unittest.TestCase):
    private_model_config: bool = False
    root: Path = Path()
    staff_file: Path = Path()
    mac_file: Path = Path()
    ssh_log: Path = Path()

    @cached_property
    def shared_owner(self) -> SharedStaffOwner:
        owner = SharedStaffOwner(self.root)
        self.addCleanup(owner.close)
        return owner

    def staff_state(self) -> tuple[bytes, int]:
        return self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns

    def assert_only_current_session_changed(self, before: bytes, old: staff.StaffRow, identity: str) -> None:
        self.assertEqual(self.staff_file.read_bytes(), before.replace(
            f'"current_session": "{old.current_session}"'.encode(),
            f'"current_session": "{identity}"'.encode(), 1))

    @override
    def setUp(self) -> None:
        from scripts.lib.git_test_support import fixture_git_environment
        from scripts.lib.py_floor_test_support import interpreter_cache_environment
        from scripts.lib.testing_folders import run_environment

        _ = self.enterContext(redirect_stdout(io.StringIO()))
        _ = self.enterContext(redirect_stderr(io.StringIO()))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_staff_launch_accounts(self.root / "home")
        self.staff_file = self.root / "owner" / "staff.json"
        self.mac_file = self.root / "mac" / ".local/state/staff/staff.json"
        self.ssh_log = self.root / "ssh.jsonl"
        binaries = self.root / "bin"
        binaries.mkdir()
        ssh = binaries / "ssh"
        write_text_atomic(ssh, f"#!{sys.executable}\n{FAKE_SSH}")
        ssh.chmod(0o755)
        _ = self.enterContext(cast(AbstractContextManager[object], mock.patch.dict(os.environ, {
            # The run marker and private roots keep staff children off the live state.
            **run_environment(),
            **fixture_git_environment(self.root),
            "HOME": str(self.root / "home"),
            "XDG_STATE_HOME": str(self.root / "state"),
            **interpreter_cache_environment(self.root / "cache"),
            "PATH": f"{binaries}{os.pathsep}{os.environ.get('PATH', '')}",
            "STAFF_TEST_SSH_LOG": str(self.ssh_log),
            "STAFF_TEST_OWNER_FILE": str(self.staff_file),
            "STAFF_TEST_CHECKOUT": str(CHECKOUT),
            "STAFF_TEST_SCRIPT": str(STAFF_SCRIPT),
            "STAFF_TEST_SSH_FAIL": "", "STAFF_TEST_OWNER_PORT": "",
            "STAFF_TEST_SSH_EXIT": "255",
            "STAFF_TEST_SSH_REASON": "ssh: connection refused",
            "STAFF_TEST_PLATFORM": "linux",
            "STAFF_TEST_OWNER_SOURCE": str(self.root / "natedev-sources"),
            "STAFF_TEST_LOCK_NOTICE": "",
            "PYTHONDONTWRITEBYTECODE": "1",
        }, clear=True)))
        _ = os.environ.pop("CLAUDE_PYTHON", None)
        _ = self.enterContext(isolated_staff_file(
            self.staff_file, {}, private_model_config=self.private_model_config, message_root=self.root))
        owner_lock = self.enterContext((review_hold.release_inbox() / "owner").open("a"))
        fcntl.flock(owner_lock, fcntl.LOCK_EX)
        _ = self.enterContext(self.machine("natedev"))
        _ = self.enterContext(mock.patch.object(subprocess, "run", owner_ssh_in_process(ssh, subprocess.run)))

    def bind_message_state(self) -> None:
        _ = self.enterContext(isolated_unread_requests(self.root))

    @property
    def source_root(self) -> Path:
        return Path(os.environ["STAFF_TEST_SOURCE_ROOT"])

    @contextmanager
    def machine(self, machine: FixtureMachine) -> Generator[None]:
        """Select this machine's source folders and lock; SSH retains owner state."""
        source = self.root / f"{machine}-sources"
        environment = source_environment(source)
        for folder in environment.values():
            Path(folder).mkdir(parents=True, exist_ok=True)
        environment.update({
            "STAFF_TEST_SOURCE_ROOT": str(source),
            "STAFF_TEST_PLATFORM": "linux" if machine == "natedev" else "darwin",
            "HERDR_SESSION": "agents",
        })
        if machine == "mac":
            environment["STAFF_TEST_OWNER_PORT"] = self.shared_owner.port
        with ExitStack() as contexts:
            _ = contexts.enter_context(isolated_staff_file(
                self.staff_file if machine == "natedev" else self.mac_file, environment, message_root=self.root,
            ))
            _ = contexts.enter_context(cast(AbstractContextManager[object], mock.patch.dict(os.environ, environment)))
            _ = contexts.enter_context(mock.patch(
                "scripts.agents.remote.other_machine", return_value="mac" if machine == "natedev" else "natedev",
            ))
            for module in {remote, sys.modules.get("remote", remote)}:
                _ = contexts.enter_context(mock.patch.object(module, "local_machine", return_value=machine))
            _ = contexts.enter_context(isolated_source_readers())
            if machine == "mac":
                _ = os.environ.pop("STAFF_FILE", None)
                home = self.root / "mac"
                write_staff_launch_accounts(home)
                os.environ["HOME"] = str(home)
            yield

    def tree(self) -> tuple[staff.StaffRow, staff.StaffRow, staff.StaffRow]:
        showrunner = fixture_member("showrunner", name="sdlc")
        unit = fixture_member("unit", name="models", parent=showrunner.id)
        worker = fixture_member("worker", name="impl1", parent=unit.id)
        return showrunner, unit, worker

    def cli(self, *arguments: str, code: int = 0) -> subprocess.CompletedProcess[str]:
        return self.script(STAFF_SCRIPT, *arguments, code=code)

    def script(self, script: Path, *arguments: str, code: int = 0, input: str | None = None) -> subprocess.CompletedProcess[str]:
        completed = subprocess.run(
            [str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", OWNER_CLI, str(script), *arguments],
            cwd=CHECKOUT, input=input, capture_output=True, text=True, check=False,
            timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(completed.returncode, code, completed.stderr)
        return completed

    def write_document(self, document: object) -> bytes:
        self.write_json(self.staff_file, document)
        return self.staff_file.read_bytes()

    def staff_config(self, *, lock_seconds: float = 0.2,
                     remote_seconds: float = 2.0) -> Path:
        """Write private limits that the staff writer reads at each use."""
        path = Path(os.environ["CONF_DIR"]) / "staff.conf"
        _ = write_config_fixture(path, "".join(
            f"# range: 5e-324..\n{key}={value}\n" for key, value in (
                ("operation_lock_seconds", lock_seconds),
                ("remote_seconds", remote_seconds),
            )
        ))
        return path

    def forget_rows(self, *identities: staff.StaffId) -> None:
        """Model a missing legacy identity; production retirement deliberately keeps owners."""
        record = staff.snapshot()
        _ = self.write_document({"schema": record.schema,
            "rows": [row.to_json() for row in record.rows if row.id not in identities],
            "pending_retire": [identity for identity in record.pending_retire if identity not in identities]})

    def write_json(self, path: Path, value: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, json.dumps(value, indent=2, sort_keys=True) + "\n")

    def production(self, production_name: str, *units: str, workspace: str = "", parent: str = "") -> Path:
        """Write real timer/doc sources; each listed unit has a staff row and a folder."""
        doc = self.source_root / f"{production_name}-production.md"
        self.write_production_doc(doc, workspace=workspace or production_name)
        self.register_production(production_name, doc, name=workspace or production_name)
        for unit in units:
            _ = self.worktree(unit)
            owner = fixture_runtime_id("showrunner::" + (workspace or production_name))
            from scripts.production import unit_names

            identity = fixture_runtime_id("unit:" + owner + ":" + unit_names.name(unit))
            # A test can make or rename the row first; keep that row.
            if staff.initial_snapshot().by_id(staff.StaffId(identity)) is None:
                _ = unit_membership(workspace or production_name, unit)
            self.pane(f"fixture:{production_name}/{unit}", session_id=identity,
                      environment={"CLAUDE_CODE_SESSION_ID": identity},
                      written_at="2026-10-01T00:00:00+00:00")
        if parent:
            parent_file = Path(os.environ["SHOWRUNNER_STATE_DIR"]) / production_name / "parent"
            parent_file.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(parent_file, parent + "\n")
        return doc

    def register_production(self, production_name: str, doc: Path, *, name: str = "") -> None:
        """Register an existing fixture document without making a second production."""
        row = recorded_showrunner(name or production_name, doc)
        timer = Path(os.environ["NOTIFIER_STATE_DIR"]) / f"showrunner-{row.id}" / "conf"
        timer.parent.mkdir(parents=True, exist_ok=True)
        identity = row.id
        write_text_atomic(timer, f"TARGET=session:{identity}\nCHECK=zsh /fixture/production_check.sh {row.id}\n")

    def record_production(self, production_name: str, doc: Path, *, log: Path = DEFAULT_SHOWRUNNER_LOG) -> staff.StaffRow:
        """Register the timer and record its private owner document."""
        row = recorded_showrunner(production_name, doc, log=log)
        self.register_production(production_name, doc, name=row.name)
        return row

    def write_production_doc(self, doc: Path, *, workspace: str) -> None:
        del workspace
        write_text_atomic(doc, "# Fixture production\n")

    def worktree(self, unit: str) -> Path:
        folder = self.source_root / "worktrees" / unit
        folder.mkdir(parents=True, exist_ok=True)
        write_text_atomic(folder / ".git", "gitdir: /fixture/linked-worktree\n")
        return folder

    def fixture_git(self, folder: Path, *arguments: str) -> str:
        """Run Git only inside one of this fixture's private repositories."""
        self.assertTrue(folder.is_relative_to(self.root))
        result = subprocess.run(
            ["git", "-C", str(folder), *arguments], capture_output=True, text=True,
            check=True, timeout=TEST_HANG_GUARD_SECS,
        )
        return result.stdout.strip()

    def fill_production(self, production_name: str, *units: str) -> Path:
        """Build a timer doc and real linked worktrees for the live fill."""
        repository = self.source_root / "repositories" / production_name
        repository.mkdir(parents=True)
        _ = self.fixture_git(repository, "init", "-b", "main")
        _ = self.fixture_git(repository, "config", "user.email", "fixture@example.invalid")
        _ = self.fixture_git(repository, "config", "user.name", "Fixture")
        _ = self.fixture_git(repository, "commit", "--allow-empty", "-m", "fixture")
        for unit in units:
            folder = self.source_root / "worktrees" / unit
            folder.parent.mkdir(parents=True, exist_ok=True)
            _ = self.fixture_git(repository, "worktree", "add", "-b", unit, str(folder))
            write_text_atomic(folder / ".unit.toml", 'plan = "standby"\nresponsibilities = []\n')
        doc = repository / "docs" / f"{production_name}-production.md"
        doc.parent.mkdir()
        self.write_production_doc(doc, workspace=production_name)
        self.register_production(production_name, doc)
        production_membership(production_name, *units)
        for unit in units:
            row = unit_membership(production_name, unit)
            _ = staff.set_worktree(row.id, staff.PresentWorktree(remote.local_machine(), self.source_root / "worktrees" / unit),
                                   expected=row.worktree)
        # Do not import the checkout's real showrunner registry into the fill.
        registry = Path(os.environ["CONF_DIR"]) / "showrunners.conf"
        _ = write_config_fixture(registry, "always=quota-notices\n")
        return doc

    def row_production(self) -> RowProductionFixture:
        """Create private git evidence and conflicting legacy metadata."""
        production_name = "timer-alias"
        repository = self.source_root / "repositories" / production_name
        repository.mkdir(parents=True)
        _ = self.fixture_git(repository, "init", "-b", "merge-from-git")
        _ = self.fixture_git(repository, "config", "user.email", "fixture@example.invalid")
        _ = self.fixture_git(repository, "config", "user.name", "Fixture")
        _ = self.fixture_git(repository, "commit", "--allow-empty", "-m", "fixture")
        folder = self.source_root / "worktrees" / "folder-is-not-the-unit-name"
        folder.parent.mkdir(parents=True)
        _ = self.fixture_git(repository, "worktree", "add", "-b", "branch-from-git", str(folder))
        write_text_atomic(folder / ".unit.toml", 'plan = "docs/plans/from-config.md"\n'
                          + 'port = 4317\nresponsibilities = ["shared-fixture"]\n')
        doc = repository / "docs" / "row-production.md"
        doc.parent.mkdir()
        write_text_atomic(doc, "# Production\n")
        runner = fixture_member("showrunner", name="row-owner", doc=staff.LiveDoc(remote.local_machine(), doc))
        unit = fixture_member("unit", name="member", parent=runner.id,
                              worktree=staff.PresentWorktree(remote.local_machine(), folder))
        worker = fixture_worker("reader", unit.id)
        runner = staff.update_current_session(runner.current_session, staff.native_id(fixture_runtime_id("row-owner-current")))
        unit = staff.update_current_session(unit.current_session, staff.native_id(fixture_runtime_id("row-member-current")))
        current = staff.native_id(fixture_runtime_id("row-worker-current"))
        fixture_session(current, CLAUDE_BACKEND)
        worker = staff.update_current_session(worker.current_session, current)
        timer = Path(os.environ["NOTIFIER_STATE_DIR"]) / f"showrunner-{runner.id}" / "conf"
        timer.parent.mkdir(parents=True)
        write_text_atomic(timer, f"TARGET=session:{runner.id}\n"
                          + f"CHECK=zsh /fixture/production_check.sh {runner.id}\n")
        return RowProductionFixture(runner, unit, worker, doc, folder, runner.name)

    def separated_unit_folders(self) -> RowProductionFixture:
        """Add a log path to the document in the showrunner checkout."""
        fixture = self.row_production()
        text = fixture.doc.read_text().replace("# Production\n", "# Production\n")
        _ = fixture.doc.write_text(text)
        return fixture

    def pane(self, pane_id: str, *, session_id: str, environment: dict[str, str], written_at: str = "2026-10-30T09:00:00+00:00") -> None:
        path = Path(os.environ["HERDR_PANE_RECORD_DIR"]) / "agents.json"
        entries = cast(dict[str, object], json.loads(path.read_text())) if path.exists() else {}
        entries[pane_id] = {
            "pane_id": pane_id, "session_id": session_id, "config_dir": "/fixture/account", "cwd": str(self.source_root),
            "name": "old-tab-name", "model": "", "remote_control": False, "environment": environment,
            "flags_read": True, "ended": False, "written_at": written_at,
        }
        self.write_json(path, entries)

    def session_transcript(self, session_id: str, folder: Path, *, home: Path | None = None) -> Path:
        """Write one interactive transcript under its actual project directory."""
        from scripts.worktree import worktree_links

        path = (home or Path.home()) / ".claude/projects" / worktree_links.project_folder(folder) / f"{session_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, json.dumps({"cwd": str(folder), "entrypoint": "cli"}) + "\n")
        return path

    def session_record(self, session_id: str, name: str) -> Path:
        """A registry record tied to this test's real, private process identity."""
        from scripts.message import sessions

        path = Path(os.environ["NOTIFIER_SESSIONS_DIR"]) / f"{session_id}.json"
        self.write_json(path, {
            "sessionId": session_id, "name": name, "pid": os.getpid(),
            "procStart": sessions.process_start(os.getpid()), "messagingSocketPath": "",
            "updatedAt": 1, "formerNames": [], "tmux": "", "entrypoint": "cli",
        })
        return path

    def worker_run(self, production_name: str, unit: str, director: str, *,
                   passes: tuple[dict[str, object], ...] = (), director_run: bool = False) -> Path:
        """Create private run evidence for a director and its worker passes."""
        run = Path(os.environ["ROSTER_RUN_ROOT"]) / f"{production_name}-{unit}"
        run.mkdir(parents=True, exist_ok=True)
        record = staff.local_snapshot()
        owner = record.by_current_session(director)
        if owner is None:
            owner = next(row for row in record.find(kind=staff.admission_kind("unit", unit)) if row.name == unit)
        participants: dict[str, object] = {}
        for passed in passes:
            reference = passed.get("worker_id")
            member = (record.by_id(staff.StaffId(reference)) if isinstance(reference, str) else
                      next((row for row in record.children(owner.id, "worker")
                            if row.name == passed.get("worker_name")), None))
            if member is not None and member.parent == staff.ReportsTo(owner.id):
                participants[str(passed.get("team_slot") or member.id)] = {
                    **{key: value for key, value in passed.items() if key != "worker_name"}, "worker_id": member.id}
        self.write_json(run / "progress_history_state.json", {
            "owner_staff_id": owner.id, "pass": participants,
        })
        write_text_atomic(run / "director", director + "\n")
        if director_run:
            owner = staff.local_snapshot().by_current_session(director)
            assert owner is not None
            _ = staff.set_run(owner.id, staff.OpenRun(run))
        return run

    @contextmanager
    def lock_notice(self, lock: Path) -> Generator[socket.socket]:
        from scripts.lib.socket_test_support import shared_socket_directory

        with shared_socket_directory() as directory, socket.socket(socket.AF_UNIX) as listener:
            path = Path(directory) / "operation-notice.sock"
            listener.bind(str(path))
            listener.listen()
            listener.settimeout(TEST_HANG_GUARD_SECS)
            with mock.patch.dict(os.environ, {"STAFF_TEST_LOCK_NOTICE": str(path), "STAFF_TEST_LOCK_TARGET": str(lock)}):
                yield listener

    def start_script(self, script: Path, *arguments: str) -> subprocess.Popen[str]:
        pending = subprocess.Popen(
            [str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", OWNER_CLI, str(script), *arguments], cwd=CHECKOUT,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

        def clean_up() -> None:
            if pending.returncode is None:
                pending.terminate()
                _ = pending.communicate(timeout=TEST_HANG_GUARD_SECS)

        self.addCleanup(clean_up)
        return pending

    def assert_operation_blocks(self, pending: subprocess.Popen[str], listener: socket.socket) -> None:
        connection = listener.accept()[0]
        with connection:
            self.assertEqual(connection.recv(9), b"operation")
        with self.assertRaises(subprocess.TimeoutExpired):
            _ = pending.communicate(timeout=0.1)

    def ssh_commands(self) -> list[list[str]]:
        commands: list[list[str]] = []
        for line in self.ssh_log.read_text().splitlines():
            arguments = cast(list[str], json.loads(line))
            self.assertEqual(arguments[:2], ["-o", "BatchMode=yes"])
            self.assertEqual(arguments[2], "natedev")
            command = shlex.split(arguments[3]) if len(arguments) == 4 else arguments[3:]
            self.assertEqual(command[:2], ["~/.claude/scripts/lib/py", "~/.claude/scripts/production/staff.py"])
            self.assertIn("--json", command[2:])
            commands.append(command[2:])
        return commands
