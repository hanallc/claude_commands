"""The Codex berth hook and its checkpoint backstop, against a fake cargo-berth and temp repos."""
from __future__ import annotations

import contextlib
import errno
import fcntl
import io
import json
import os
import runpy
import shutil
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from collections.abc import Callable, Mapping
from typing import TextIO, cast, override
from unittest import mock

from scripts.berth import holders, work_name
from scripts.direct import phase_reservation  # noqa: E402
from scripts.direct.test_phase_reservation import isolate_fixture_git, make_fixture_worktree, model_worktree_environment
from scripts.production import staff  # noqa: E402
from scripts.agents import member_launch  # noqa: E402
from scripts.astra import astra_work  # noqa: E402
from scripts.production.staff_test_support import (  # noqa: E402
    fixture_runtime_id, fixture_unit_location, isolated_staff_file, showrunner_relationship,
)
from scripts.hooks import berth_checked_record, berth_edit_check
from scripts.lib import berth_board, berth_bound, copy_record, hook_limit
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.lib.test_berth_board import envelope as board_envelope, snapshot as board_snapshot

HOOK = Path(__file__).with_name("pre-tool-use-berth.py")
SHELL_HOOK = Path(__file__).with_name("post-tool-use-berth.py")
# A copy of tests/fixtures/reader_compat/post-tool-use.json of cargo-berth b366cb7692.
ENGINE_ANSWER = Path(__file__).with_name("fixtures") / "cargo_berth_post_tool_use.json"
DIRECTOR = fixture_runtime_id("sid-director")
RESERVATION = "01a13f9c-0000-7000-8000-000000000001"
RUN = "01a13f9c-0000-7000-8000-0000000000aa"
HEAD = "0123456789abcdef0123456789abcdef01234567"
FAKE_BERTH = r'''#!__PYTHON__
import json, os, sys, time
if os.environ.get("FAKE_BERTH_WAITS") in (sys.argv[1], " ".join(sys.argv[1:])):
    time.sleep(600)
call = {"argv": sys.argv[1:], "cwd": os.getcwd(), "session": os.environ.get("CARGO_BERTH_SESSION_ID")}
if os.environ.get("CARGO_BERTH_NO_REMOTE_READ") != "1":
    call["remote_read"] = True
if sys.argv[1] == "hook":
    call["payload_session"] = json.loads(sys.stdin.read())["session_id"]
with open(os.environ["FAKE_BERTH_LOG"], "a") as log:
    log.write(json.dumps(call) + "\n")
if sys.argv[1] == "hook":
    # No hook answer file: the hook says nothing, as cargo-berth does when a command changed no file.
    if os.path.exists(os.environ["FAKE_BERTH_ANSWER"] + ".hook"):
        with open(os.environ["FAKE_BERTH_ANSWER"] + ".hook") as source:
            sys.stdout.write(source.read())
    sys.exit(int(os.environ.get("FAKE_BERTH_HOOK_EXIT", "0")))
if os.environ.get("FAKE_BERTH_BLOCKED") in sys.argv:
    print(json.dumps({"status": "blocked_by_overlap", "message": "held by reservation product-1"}))
    sys.exit()
board = os.environ["FAKE_BERTH_ANSWER"] + ".board"
with open(board if sys.argv[1] == "board" and os.path.exists(board) else os.environ["FAKE_BERTH_ANSWER"]) as source:
    answer = json.load(source)
if sys.argv[1] == "claim" and answer["status"] == "clear":
    data = answer["payload"]["data"]["acquisition"]
    data["session_mapping_publication"] = {"status": "published"}
    answer = {"status": "claimed", "payload": {"kind": "claim", "data": data}}
print(json.dumps(answer))
'''
AWAITING: dict[str, object] = {"kind": "enrolled_awaiting_first_touch", "phase": "15"}
EARLIER = "01a15ec6-0000-7000-8000-000000000001"
ACTIVE_EARLIER: dict[str, object] = {"kind": "active", "active_phase_reservation": {
    "reservation_id": EARLIER, "coordination_run_id": RUN, "phase": "15", "phase_start_head": "f" * 40}}

CAN_SKIP = "The next shell command can skip a file"


def full_disk() -> contextlib.AbstractContextManager[object]:
    """Each write of the record fails."""
    from scripts.lib import atomic_file

    return mock.patch.object(atomic_file, "write_text_atomic", side_effect=OSError(errno.ENOSPC, "No space left on device"))


def wait_for_the_limit(*_arguments: object) -> None:
    """Do not answer, so the time limit of the hook ends this step."""
    time.sleep(600)


def envelope(status: str, message: str = "", acquisition: dict[str, str] | None = None, *answered: str) -> dict[str, object]:
    data: dict[str, object] = {"acquisition": acquisition} if acquisition else {}
    if answered:
        data["answered"] = answered
    return {"verb": "check", "status": status, "message": message, "payload": {"kind": "check", "data": data}}


def acquired(reservation: str = RESERVATION) -> dict[str, str]:
    return {"kind": "appended", "reservation_id": reservation, "coordination_run_id": RUN, "phase_start_head": HEAD}


UNREAD_ALERT: dict[str, object] = {"kind": "holder_unread", "data": {
    "worktree": "/worktrees/hana/unit-b", "reservations": [RESERVATION], "failure": "Permission denied"}}
UNREAD_TEXT = ("cargo-berth cannot read the worktree /worktrees/hana/unit-b: Permission denied. The files that this worktree "
               + "changed but did not reserve have no protection. Send this alert to your showrunner.")


def with_alerts(answer: dict[str, object], *alerts: object) -> dict[str, object]:
    cast(dict[str, object], answer["payload"])["alerts"] = alerts
    return answer


def incursion(path: str) -> str:
    """The complete line of cargo-berth for a write into the paths of product-1."""
    return (f"INCURSION: reservation own-1 entered {path}, held by product-1; incident 7. STOP. Resolve with "
            + "`cargo-berth resolve own-1 --incursion 7` before making more changes.")


def patch_text(*headers: str) -> str:
    return "\n".join(["*** Begin Patch", *headers, "+line", "*** End Patch"])


# Only the private interpreter imports the hook dependencies. It never runs a case itself.
HOOK_PARENT = r"""
import importlib, io, json, os, sys, types
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).parents[2]))
from scripts.lib.fork_test_support import forked_main
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

programs = {}
for name in sys.argv[1:]:
    if name.endswith(".py"):
        programs[name] = compile(Path(name).read_bytes(), name, "exec")
    else:
        importlib.import_module(name)

def run():
    # A command that the hook starts must not read the request channel.
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    sys.stdin = io.StringIO(payload)
    module = types.ModuleType("__main__")
    module.__file__ = script
    sys.modules["__main__"] = module
    sys.path.insert(0, str(Path(script).parent))
    exec(programs[script], vars(module))

for line in sys.stdin:
    script, payload, environment, folder = json.loads(line)
    result = forked_main(run, [script], environment, Path(folder), timeout=TEST_HANG_GUARD_SECS)
    print(json.dumps([result.returncode, result.stdout, result.stderr]), flush=True)
"""


class HookParent:
    """Keep one clean interpreter for a module. Give each hook its own child."""

    def __init__(self, *imports: str) -> None:
        self.channel: TextIO | None = None
        self.imports: tuple[str, ...] = imports
        self.resources: contextlib.ExitStack = contextlib.ExitStack()

    def call(self, script: Path, payload: Mapping[str, object], environment: dict[str, str], folder: Path,
             *, real: bool) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, str(script)]
        data = json.dumps(payload)
        if real:
            return subprocess.run(command, input=data, capture_output=True, text=True, check=False,
                                  env=environment, cwd=folder, timeout=TEST_HANG_GUARD_SECS)
        if self.channel is None:
            client, server = socket.socketpair()
            _ = self.resources.enter_context(client)
            with server:
                parent = subprocess.Popen([sys.executable, "-c", HOOK_PARENT, *self.imports],
                                          stdin=server.fileno(), stdout=server.fileno(), env=environment, cwd=script.parents[2])
            _ = self.resources.callback(parent.wait, timeout=TEST_HANG_GUARD_SECS)
            _ = self.resources.callback(client.shutdown, socket.SHUT_WR)
            client.settimeout(TEST_HANG_GUARD_SECS)
            self.channel = self.resources.enter_context(client.makefile("rw", encoding="utf-8"))
        print(json.dumps([str(script), data, environment, str(folder)]), file=self.channel, flush=True)
        code, output, errors = cast(tuple[int, str, str], json.loads(self.channel.readline()))
        return subprocess.CompletedProcess(command, code, output, errors)


# This cargo-berth takes the claim of KILL_LEDGER and KILL_BOARD at KILL_VERB, and then it waits until a signal ends it.
KILLED_BERTH = '''#!__PYTHON__
import os, shutil, sys, time
if sys.argv[1] == os.environ.get("KILL_VERB"):
    with open(os.environ["KILL_PID"], "w") as pid:
        pid.write(str(os.getpid()))
    shutil.copytree(os.environ["KILL_LEDGER"], os.environ["KILL_LEDGER_TO"], dirs_exist_ok=True)
    os.replace(os.environ["KILL_BOARD"], os.environ["FAKE_BERTH_ANSWER"] + ".board")
    time.sleep(600)
os.execv(os.path.join(os.path.dirname(__file__), "answering-berth"), ["cargo-berth", *sys.argv[1:]])
'''

BERTH = HookParent(str(HOOK), str(SHELL_HOOK), "scripts.hooks.berth_edit_check")


def tearDownModule() -> None:
    BERTH.resources.close()


class BerthHookTests(unittest.TestCase):
    root: Path = Path()
    main: Path = Path()
    repo: Path = Path()
    session_dir: Path = Path()
    bin_dir: Path = Path()
    environment: dict[str, str] = {}
    held_head: str = ""
    owner_id: staff.StaffId = staff.StaffId(fixture_runtime_id("berth-unit"))

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        isolate_fixture_git(self, self.root)
        self.main = self.root / "rust" / "fixture"
        (self.main / "src").mkdir(parents=True)
        for command in (["init", "-q", "-b", "main"], ["config", "user.name", "t"], ["config", "user.email", "t@example.invalid"],
                        ["config", "gc.auto", "0"], ["config", "maintenance.auto", "false"]):
            _ = subprocess.run(["git", "-C", str(self.main), *command], check=True, capture_output=True)
        _ = (self.main / "src" / "lib.rs").write_text("fn a() {}\n")
        _ = subprocess.run(["git", "-C", str(self.main), "add", "-A"], check=True, capture_output=True)
        _ = subprocess.run(["git", "-C", str(self.main), "commit", "-q", "-m", "base"], check=True, capture_output=True)
        self.session_dir = self.root / "unit" / "run-1"
        self.session_dir.mkdir(parents=True)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        fake = self.bin_dir / "cargo-berth"
        _ = fake.write_text(FAKE_BERTH.replace("__PYTHON__", sys.executable))
        fake.chmod(0o755)
        self.environment = {
            **os.environ,
            "PATH": f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "CLAUDE_CODE_SESSION_ID": DIRECTOR,
            "STAFF_FILE": str(self.root / "unit" / "staff.json"),
            "FAKE_BERTH_LOG": str(self.root / "berth.log"),
            "FAKE_BERTH_ANSWER": str(self.root / "answer.json"),
            **model_worktree_environment(self.root, self.root / "config"),
            "HERDR_BIN": MISSING_HERDR_BIN,
        }
        with mock.patch.dict(os.environ, self.environment, clear=True):
            self.repo = make_fixture_worktree(self.main, "design-unit", "home")
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", self.environment))
        production = self.main / "production.md"
        _ = production.write_text("# Demo fixture\n")
        parent = staff.set_doc(showrunner_relationship("demo").id, staff.LiveDoc("natedev", production))
        owner = fixture_unit_location(parent, "design-unit", self.repo)
        owner = staff.update_current_session(owner.id, staff.native_id(DIRECTOR))
        _ = staff.set_run(owner.id, staff.OpenRun(self.session_dir))
        self.owner_id = owner.id
        self.recorder_phases("15")
        _ = self.environment.pop("CARGO_BERTH_SESSION_ID", None)
        # A test run from inside a seat inherits its run; each test names the run it wants.
        _ = self.environment.pop("UNIT_RUN_DIR", None)
        self.answer(envelope("clear", acquisition=acquired()))
        _ = self.state(AWAITING)

    def answer(self, value: dict[str, object]) -> None:
        _ = (self.root / "answer.json").write_text(json.dumps(value))

    def state(self, value: dict[str, object] | None = None, phase: str = "15") -> dict[str, object]:
        directory = phase_reservation.phase_directory(self.session_dir, phase)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / phase_reservation.STATE_FILE
        if value is not None:
            _ = path.write_text(json.dumps(value))
            _ = (directory / work_name.WORK_NAME_FILE).write_text(work_name.legacy_work_name(DIRECTOR, phase))
        return cast(dict[str, object], json.loads(path.read_text()))

    def open_second_phase(self) -> None:
        """Phase 16 opens beside 15; each lists its files."""
        _ = self.state({"kind": "enrolled_awaiting_first_touch", "phase": "16"}, phase="16")
        self.recorder_phases("15", "16")
        _ = (phase_reservation.phase_directory(self.session_dir, "15") / phase_reservation.FILES_FILE).write_text(
            "src/lib.rs\n")
        _ = (phase_reservation.phase_directory(self.session_dir, "16") / phase_reservation.FILES_FILE).write_text(
            "./src/panels/\ndocs/panels.md\n")

    def make_phase_worktree(self, phase: str) -> Path:
        with mock.patch.dict(os.environ, self.environment, clear=True):
            return make_fixture_worktree(self.main, "design-unit", f"p{phase}")

    def claim_phase_worktree(self, phase: str, root: Path) -> None:
        directory = phase_reservation.phase_directory(self.session_dir, phase)
        state = directory / phase_reservation.STATE_FILE
        before = state.read_bytes()
        state.unlink()
        try:
            with mock.patch.dict(os.environ, self.environment, clear=True), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as errors:
                code = phase_reservation.main(["claim", "--session-dir", str(self.session_dir),
                                               "--phase", phase, "--repo", str(root)])
            self.assertEqual(code, 0, errors.getvalue())
        finally:
            _ = state.write_bytes(before)

    def berth_calls(self) -> list[dict[str, object]]:
        log = self.root / "berth.log"
        lines = log.read_text().splitlines() if log.exists() else []
        return [cast(dict[str, object], json.loads(line)) for line in lines]

    def test_document_job_checks_the_plan_before_requesting_a_berth(self) -> None:
        repo = self.repo.resolve()
        allowed = repo / "plan.md"
        folder = self.root / "fresh-job"
        brief = astra_work.DocumentBrief("i1716-berth-5a-caller", "edit-plan", "designer", "", str(repo),
                                        "Edit the plan.", (), (str(allowed),))
        profile = astra_work.JobProfile("codex", "gpt-test", "high", "", "codex1")
        _ = astra_work.reserve_document_job(folder, brief, profile)
        self.environment[member_launch.DOCUMENT_JOB_ENV] = str(folder)
        accepted = self.hook("*** Begin Patch\n*** Add File: plan.md\n+# Plan\n*** End Patch", cwd=repo)
        self.assertEqual((accepted.returncode, accepted.stdout, accepted.stderr), (0, "", ""))
        refused = self.hook("*** Begin Patch\n*** Add File: outside.md\n+# Outside\n*** End Patch", cwd=repo)
        self.assertEqual(refused.returncode, 0, refused.stderr)
        self.assertIn("outside the named plan paths", refused.stdout)
        self.assertEqual(self.berth_calls(), [])

    def hook(self, patch: str, tool: str = "apply_patch", cwd: Path | None = None, *,
             real: bool = False) -> subprocess.CompletedProcess[str]:
        payload = {"tool_name": tool, "cwd": str(cwd or self.repo), "tool_input": {"command": patch}}
        return BERTH.call(HOOK, payload, self.environment, Path.cwd(), real=real)

    def test_a_path_a_sibling_phase_holds_allows_the_edit_and_records_nothing(self) -> None:
        # The engine names the sibling's reservation and leaves this phase's session unmapped.
        answer = envelope("clear", acquisition=acquired())
        data = cast(dict[str, object], cast(dict[str, object], answer["payload"])["data"])
        cast(dict[str, object], data["acquisition"])["session_mapping_publication"] = {"status": "left_unmapped"}
        self.answer(answer)
        before = self.state()
        result = self.hook(patch_text("*** Update File: lib.rs"), cwd=self.repo / "src")
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.state(), before)

    def answer_left_unmapped(self) -> None:
        """The engine names a reservation another session of the run holds, and leaves the phase's unmapped."""
        answer = envelope("clear", acquisition=acquired())
        data = cast(dict[str, object], cast(dict[str, object], answer["payload"])["data"])
        cast(dict[str, object], data["acquisition"])["session_mapping_publication"] = {"status": "left_unmapped"}
        self.answer(answer)

    def map_director_session(self, reservation: str = RESERVATION) -> None:
        """cargo-berth's session map names `reservation` for the director's bare session id."""
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir()
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({"identities": {
            DIRECTOR: {"coordination_run_id": RUN, "reservation_id": reservation}}}))

    def test_with_one_open_phase_the_directors_own_reservation_is_recorded_active(self) -> None:
        # The director edited the plan doc itself, so its reservation is mapped to the bare session id.
        self.answer_left_unmapped()
        self.map_director_session()
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        code, written = self.backstop()
        self.assertEqual(code, 0)
        self.assertIn(f"Active, reservation {RESERVATION}", written)
        self.assertEqual(cast(dict[str, str], self.state()["active_phase_reservation"])["reservation_id"], RESERVATION)

    def test_the_hook_records_the_directors_own_reservation_with_one_open_phase(self) -> None:
        self.answer_left_unmapped()
        self.map_director_session()
        result = self.hook(patch_text("*** Update File: lib.rs"), cwd=self.repo / "src")
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.state()["kind"], "active")

    def test_a_left_unmapped_reservation_needs_the_directors_mapping_not_a_single_open_phase(self) -> None:
        self.answer_left_unmapped()
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        for case in ("another reservation mapped", "a sibling phase open"):
            with self.subTest(case=case):
                if case == "another reservation mapped":
                    self.map_director_session(reservation="01a13f9c-0000-7000-8000-000000000002")
                else:
                    shutil.rmtree(self.main / ".git" / phase_reservation.LEDGER_DIRECTORY)
                    self.map_director_session()
                    self.open_second_phase()
                code, written = self.backstop()
                self.assertEqual(code, 0)
                if case == "another reservation mapped":
                    self.assertIn(f"the reservation is not mapped to a session: {RESERVATION}", written)
                    self.assertEqual(self.state(), AWAITING)
                else:
                    self.assertIn(f"Active, reservation {RESERVATION}", written)
                    self.assertEqual(self.state()["active_phase_reservation"], {
                        "reservation_id": RESERVATION, "coordination_run_id": RUN,
                        "phase": "15", "phase_start_head": HEAD})
                    self.assertEqual(self.state(phase="16"), {
                        "kind": "enrolled_awaiting_first_touch", "phase": "16"})

    def test_a_siblings_active_reservation_is_not_recorded_from_the_directors_mapping(self) -> None:
        self.assert_sibling_reservation_stays_unrecorded(phase_reservation.ACTIVE)

    def test_a_siblings_pending_release_is_not_recorded_from_the_directors_mapping(self) -> None:
        self.assert_sibling_reservation_stays_unrecorded(phase_reservation.PENDING)

    def test_a_siblings_mapped_reservation_is_not_recorded_from_the_directors_mapping(self) -> None:
        self.assert_sibling_reservation_stays_unrecorded("mapped")

    def test_the_directors_mapping_must_name_the_acquired_run(self) -> None:
        self.answer_left_unmapped()
        self.open_second_phase()
        self.map_director_session()
        path = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY / phase_reservation.SESSION_MAP_FILE
        _ = path.write_text(json.dumps({"identities": {
            DIRECTOR: {"reservation_id": RESERVATION, "coordination_run_id": "another-run"}}}))
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        code, written = self.backstop()
        self.assertEqual(code, 0)
        self.assertIn(f"the reservation is not mapped to a session: {RESERVATION}", written)
        self.assertEqual(self.state(), AWAITING)

    def test_a_siblings_different_reservation_does_not_block_the_directors_reservation(self) -> None:
        self.answer_left_unmapped()
        self.open_second_phase()
        self.map_director_session()
        sibling = self.state({"kind": phase_reservation.ACTIVE, "active_phase_reservation": {
            "reservation_id": EARLIER, "coordination_run_id": RUN,
            "phase": "16", "phase_start_head": HEAD}}, phase="16")
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        code, written = self.backstop()
        self.assertEqual(code, 0)
        self.assertIn(f"Active, reservation {RESERVATION}", written)
        self.assertEqual(self.state()["kind"], phase_reservation.ACTIVE)
        self.assertEqual(self.state(phase="16"), sibling)

    def assert_sibling_reservation_stays_unrecorded(self, holding: str) -> None:
        self.answer_left_unmapped()
        self.map_director_session()
        self.open_second_phase()
        if holding == "mapped":
            path = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY / phase_reservation.SESSION_MAP_FILE
            _ = path.write_text(json.dumps({"identities": {
                DIRECTOR: {"reservation_id": RESERVATION, "coordination_run_id": RUN},
                work_name.legacy_work_name(DIRECTOR, "16"): {
                    "reservation_id": RESERVATION, "coordination_run_id": RUN}}}))
        else:
            field = "active_phase_reservation" if holding == phase_reservation.ACTIVE else phase_reservation.PENDING_FIELD
            _ = self.state({"kind": holding, field: {
                "reservation_id": RESERVATION, "coordination_run_id": RUN, "phase": "16",
                "phase_start_head": HEAD, "checkpoint_commit": "b" * 40}}, phase="16")
        sibling_before = self.state(phase="16")
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        code, written = self.backstop()
        self.assertEqual(code, 0)
        self.assertIn("a sibling phase's reservation holds every changed path", written)
        self.assertEqual(self.state(), AWAITING)
        self.assertEqual(self.state(phase="16"), sibling_before)

    def test_the_hook_records_the_directors_reservation_when_the_sibling_holds_nothing(self) -> None:
        self.answer_left_unmapped()
        self.map_director_session()
        self.open_second_phase()
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.state()["active_phase_reservation"], {
            "reservation_id": RESERVATION, "coordination_run_id": RUN,
            "phase": "15", "phase_start_head": HEAD})
        self.assertEqual(self.state(phase="16"), {"kind": "enrolled_awaiting_first_touch", "phase": "16"})

    def test_claim_records_the_directors_reservation_when_the_sibling_holds_nothing(self) -> None:
        self.answer_left_unmapped()
        self.map_director_session()
        self.open_second_phase()
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.environment, clear=True), contextlib.redirect_stdout(output):
            code = phase_reservation.main(["claim", "--session-dir", str(self.session_dir), "--phase", "15",
                                           "--repo", str(self.repo)])
        self.assertEqual(code, 0)
        self.assertIn(f"Active, reservation {RESERVATION}", output.getvalue())
        self.assertEqual(self.state()["kind"], phase_reservation.ACTIVE)
        self.assertEqual(self.state(phase="16"), {"kind": "enrolled_awaiting_first_touch", "phase": "16"})

    def test_a_seat_first_touch_checks_its_paths_and_records_active(self) -> None:
        result = self.hook(patch_text("*** Add File: new.rs", "*** Update File: lib.rs"), cwd=self.repo / "src", real=True)
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.berth_calls(), [{"argv": ["check", "src/new.rs", "src/lib.rs", "--json"],
                                               "cwd": str(self.repo), "session": work_name.legacy_work_name(DIRECTOR, "15")}])
        self.assertEqual(self.state(), {"kind": "active", "active_phase_reservation": {
            "reservation_id": RESERVATION, "coordination_run_id": RUN, "phase": "15", "phase_start_head": HEAD,
        }})

    def side_run(self) -> Path:
        """A second run of the same director, its phase 7 open; the marker still names run-1."""
        run = self.root / "unit" / "run-2"
        directory = phase_reservation.phase_directory(run, "7")
        directory.mkdir(parents=True)
        _ = (directory / phase_reservation.STATE_FILE).write_text(json.dumps(
            {"kind": "enrolled_awaiting_first_touch", "phase": "7"}))
        _ = (directory / work_name.WORK_NAME_FILE).write_text(work_name.legacy_work_name(DIRECTOR, "7"))
        _ = (run / "progress_history_state.json").write_text(json.dumps({
            "owner_staff_id": self.owner_id, "open_phases": [{"id": "7", "status": "active"}]}))
        return run

    def test_a_seat_of_a_side_run_checks_its_own_runs_phase_not_the_markers(self) -> None:
        run = self.side_run()
        self.environment["UNIT_RUN_DIR"] = str(run)
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual([call["session"] for call in self.berth_calls()], [work_name.legacy_work_name(DIRECTOR, "7")])
        state_path = phase_reservation.phase_directory(run, "7") / phase_reservation.STATE_FILE
        self.assertEqual(cast(dict[str, object], json.loads(state_path.read_text()))["kind"], "active")
        self.assertEqual(self.state(), AWAITING)

    def test_without_a_board_dir_the_marker_names_the_run(self) -> None:
        _ = self.side_run()
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual([call["session"] for call in self.berth_calls()], [work_name.legacy_work_name(DIRECTOR, "15")])
        self.assertEqual(self.state()["kind"], "active")

    def test_a_board_dir_that_is_gone_falls_back_to_the_marker(self) -> None:
        _ = self.side_run()
        self.environment["UNIT_RUN_DIR"] = str(self.root / "unit" / "ended-run")
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual([call["session"] for call in self.berth_calls()], [work_name.legacy_work_name(DIRECTOR, "15")])
        self.assertEqual(self.state()["kind"], "active")

    def test_an_active_phase_keeps_the_reservation_its_check_still_names(self) -> None:
        _ = self.state(ACTIVE_EARLIER | {"active_phase_reservation": {
            "reservation_id": RESERVATION, "coordination_run_id": RUN, "phase": "15", "phase_start_head": HEAD}})
        before = self.state()
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(len(self.berth_calls()), 1)
        self.assertEqual(self.state(), before)

    def test_an_active_phase_follows_a_new_reservation_after_berth_released_its_own(self) -> None:
        """cargo-liner handler-unit phase 22: berth released 01a15ec6 at a shrink checkpoint, the next
        seat edit acquired 01a15ec8, and the record still named 01a15ec6, so drift exited 5."""
        _ = self.state(ACTIVE_EARLIER)
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(cast(dict[str, str], self.state()["active_phase_reservation"]),
                         {"reservation_id": RESERVATION, "coordination_run_id": RUN, "phase": "15",
                          "phase_start_head": HEAD})

    def test_a_blocked_check_refuses_the_edit_with_the_engine_reason(self) -> None:
        message = "src/lib.rs is held by reservation 01a1 of run hana"
        for punctuation in ("", "."):
            with self.subTest(punctuation=punctuation):
                self.answer(envelope("blocked_by_overlap", message + punctuation))
                result = self.hook(patch_text("*** Update File: src/lib.rs"))
                self.assertEqual(result.returncode, 0, result.stderr)
                output = cast(dict[str, dict[str, str]], json.loads(result.stdout))["hookSpecificOutput"]
                self.assertEqual((output["hookEventName"], output["permissionDecision"]), ("PreToolUse", "deny"))
                self.assertIn(f"blocked_by_overlap: {message}. Do not retry", output["permissionDecisionReason"])
                self.assertEqual(self.state(), AWAITING)

    def test_an_unenrolled_repository_is_allowed_silently(self) -> None:
        self.answer(envelope("unconfigured", "this repository has no cargo-berth configuration"))
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.state(), AWAITING)

    def test_an_unreadable_ledger_allows_the_edit_as_the_engine_does(self) -> None:
        # A scratch clone carries the berth configuration but no ledger (hana, 2026-10-20).
        self.answer(envelope("ledger_unreadable", "cargo-berth could not establish edit safety; "
                             + "editing is allowed because ledger loss fails open."))
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.state(), AWAITING)

    def test_a_codex_session_that_is_no_seat_is_never_checked(self) -> None:
        self.environment["CLAUDE_CODE_SESSION_ID"] = "sid-not-a-unit"
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        _ = self.environment.pop("CLAUDE_CODE_SESSION_ID")
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.berth_calls(), [])

    def test_other_tools_and_paths_outside_the_repository_are_not_checked(self) -> None:
        self.assertEqual(self.hook(patch_text("*** Update File: src/lib.rs"), tool="shell").stdout, "")
        outside = self.hook(patch_text(f"*** Add File: {self.root / 'scratch' / 'notes.md'}"))
        self.assertEqual((outside.returncode, outside.stdout), (0, ""), outside.stderr)
        self.assertEqual(self.berth_calls(), [])

    def shell_hook(self, cwd: Path | None = None, remote: bool = False, *, real: bool = False) -> subprocess.CompletedProcess[str]:
        # Every required field of Codex 0.177's post-tool-use.command.input schema, for a shell command.
        payload = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "cwd": str(cwd or self.repo),
                   "session_id": "codex-thread-1", "model": "gpt-test", "permission_mode": "bypassPermissions",
                   "tool_input": {"command": "python3 - <<'EOF'"}, "tool_response": {"exit_code": 0},
                   "tool_use_id": "call-1", "transcript_path": None, "turn_id": "turn-1",
                   "tool_target_is_remote": remote}
        return BERTH.call(SHELL_HOOK, payload, self.environment, Path.cwd(), real=real)

    def hook_answer(self, text: str, *, stop: bool, **verdict: list[str]) -> None:
        """cargo-berth's PostToolUse hook answers with this notice and stop verdict."""
        self.hook_reply({"continue": True, "systemMessage": text, "hookSpecificOutput": {
            "hookEventName": "PostToolUse", "additionalContext": text, "berth": {"stop": stop, **verdict}}})

    def hook_reply(self, value: dict[str, object]) -> None:
        _ = (self.root / "answer.json.hook").write_text(json.dumps(value))

    def test_a_shell_command_that_berth_finds_unchanged_prints_nothing(self) -> None:
        # List 5877: a read-only Codex command claims nothing; cargo-berth's fingerprint finds no change.
        self.environment["CARGO_BERTH_SESSION_ID"] = work_name.legacy_work_name(DIRECTOR, "15")
        result = self.shell_hook(cwd=self.repo / "src", real=True)
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.berth_calls(), [{"argv": ["hook", "post-tool-use"], "cwd": str(self.repo / "src"),
                                               "session": work_name.legacy_work_name(DIRECTOR, "15"),
                                               "payload_session": work_name.legacy_work_name(DIRECTOR, "15")}])
        self.assertEqual(self.state(), AWAITING)

    def test_a_shell_write_berth_claims_reaches_the_worker_as_context(self) -> None:
        line = f"cargo-berth reserved src/new.rs for this worktree (new reservation {RESERVATION})"
        self.hook_answer(line, stop=False)
        result = self.shell_hook()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "systemMessage": line, "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": line}})
        self.assertEqual([call["payload_session"] for call in self.berth_calls()], ["codex-thread-1"])

    def test_a_berth_stop_stops_the_worker_at_each_command(self) -> None:
        # An overlap beside another cause keeps the stop.
        cause = "DRIFT ATTRIBUTION REQUIRED: src/lib.rs needs one of two reservations."
        self.hook_answer(f"{incursion('src/a.rs')}\n{cause}", stop=True)
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                result = self.shell_hook()
                self.assertEqual(result.returncode, 0, result.stderr)
                output = cast(dict[str, object], json.loads(result.stdout))
                self.assertEqual((output["continue"], output["decision"]), (False, "block"))
                self.assertIn(cause, str(output["stopReason"]))
                self.assertEqual(len(self.berth_calls()), attempt)

    def test_an_answer_without_the_stop_field_keeps_the_earlier_check(self) -> None:
        # List 5877: an older cargo-berth states no berth.stop, so the hook keeps its earlier check.
        # List 6006: an overlap in this check is a notice too.
        old = "cargo-berth drift notice"
        self.hook_reply({"continue": True, "systemMessage": old,
                         "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": old}})
        self.answer(envelope("blocked_by_overlap", "src/lib.rs is held by reservation 01a1 of run hana"))
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                self.assert_overlap_notice("src/lib.rs: src/lib.rs is held by reservation 01a1 of run hana. Continue")
                self.assertEqual([call["argv"] for call in self.berth_calls()][-3:],
                                 [["hook", "post-tool-use"], ["board", "--json"], ["check", "src/lib.rs", "--json"]])
        self.assertEqual(self.state(), AWAITING)

    def test_a_silent_success_claims_no_changed_file(self) -> None:
        # List 5974: a read-only command in a worktree with changed files. The board read claims no path.
        self.assert_silent_success_claims_nothing(board_envelope())

    def own_board(self, lifecycle: dict[str, object], last_activity: str, status: str = "blocking") -> dict[str, object]:
        """This worktree holds src. The holder root is a symlink to the worktree root."""
        alias = self.root / "alias"
        if not alias.is_symlink():
            alias.symlink_to(self.repo)
        text = json.dumps(board_envelope(lifecycle=lifecycle)).replace("/tmp/worker", str(alias)).replace("src/module", "src")
        text = text.replace('"source": ', f'"freshness": {{"status": "fresh", "last_activity_at": "{last_activity}"}}, "source": ')
        text = text.replace('"edit_blocking_status": "blocking"', f'"edit_blocking_status": "{status}"')
        return cast(dict[str, object], json.loads(text))

    def released_now(self, lifecycle: dict[str, object] | None = None, status: str = "blocking", *,
                     changed: Path | None = None) -> dict[str, object]:
        """This worktree released src after the last change of src/lib.rs, which is still not committed."""
        written = (changed or self.repo / "src" / "lib.rs").lstat().st_ctime_ns
        release = datetime.fromtimestamp(0, UTC) + timedelta(microseconds=written // 1000 + 1)
        return self.own_board(lifecycle or {"stage": "outstanding", "protected_tip": HEAD}, release.isoformat(), status)

    def test_a_silent_success_does_not_claim_a_file_that_this_worktree_holds(self) -> None:
        self.assert_silent_success_claims_nothing(self.own_board({"stage": "active"}, "2026-12-22T09:14:06.582Z"))

    def test_a_silent_success_claims_a_released_file_only_after_a_later_write(self) -> None:
        # List 5974: a read claims nothing. cargo-berth says nothing for a write to a file of a released reservation.
        lib = self.repo / "src" / "lib.rs"
        _ = lib.write_text("fn b() {}\n")
        self.assert_silent_success_claims_nothing(self.released_now(), write=False)
        for change in ("write", "delete"):
            with self.subTest(change=change):
                _ = lib.write_text("fn c() {}\n") if change == "write" else lib.unlink()
                result = self.shell_hook()
                self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
                self.assertEqual([call["argv"] for call in self.berth_calls()][-3:-1],
                                 [["hook", "post-tool-use"], ["board", "--json"]])
                self.assertEqual(self.berth_calls()[-1]["argv"], ["check", "src/lib.rs", "--json"])
                before = len(self.berth_calls())
                self.assertEqual(self.shell_hook().stdout, "")
                self.assertEqual([call["argv"] for call in self.berth_calls()][before:], [["hook", "post-tool-use"]])
                self.forget_checked_files()
                _ = self.state(AWAITING)

    def test_a_kept_or_abandoned_release_counts_as_a_release(self) -> None:
        # List 5974: these releases end the block. A read claims nothing, and a write of the next session is claimed.
        lib = self.repo / "src" / "lib.rs"
        for kind in ("kept_on_branch", "abandoned"):
            with self.subTest(kind=kind):
                _ = lib.write_text(f"fn {kind}() {{}}\n")
                released = self.released_now({"stage": "released", "disposition": {"kind": kind, "evidence": "why"}},
                                             status="clear")
                self.assert_silent_success_claims_nothing(released, write=False)
                self.forget_checked_files()
                _ = lib.write_text(f"fn {kind}_again() {{}}\n")
                self.assertEqual(self.shell_hook().stdout, "")
                self.assertEqual(self.berth_calls()[-1]["argv"], ["check", "src/lib.rs", "--json"])
                self.forget_checked_files()
                _ = self.state(AWAITING)

    def test_a_released_file_with_the_same_content_is_not_claimed(self) -> None:
        # List 6006: a touch, a mode that Git does not record and a change beside a deleted file each change the time.
        lib = self.repo / "src" / "lib.rs"
        for kind in ("write", "delete"):
            with self.subTest(kind=kind):
                _ = lib.write_text("fn b() {}\n") if kind == "write" else lib.unlink()
                released = self.released_now() if kind == "write" else self.released_now(changed=lib.parent)
                self.assert_silent_success_claims_nothing(released, write=False)
                if kind == "write":
                    lib.touch()
                    lib.chmod(0o600)
                else:
                    (lib.parent / "beside.rs").mkdir()
                before = len(self.berth_calls())
                self.assertEqual(self.shell_hook().stdout, "")
                self.assertEqual([call["argv"] for call in self.berth_calls()][before:], [["hook", "post-tool-use"]])
                # The next write is claimed, also when the board states no time.
                (self.root / "answer.json.board").unlink()
                _ = (self.root / "answer.json.board").write_text(json.dumps(released).replace("last_activity_at", "other"))
                _ = lib.write_text("fn c() {}\n")
                self.assertEqual(self.shell_hook().stdout, "")
                self.assertEqual(self.berth_calls()[-1]["argv"], ["check", "src/lib.rs", "--json"])
                self.forget_checked_files()
                _ = self.state(AWAITING)

    def shell_hook_here(self, seconds: float = berth_bound.BERTH_HOOK_SECONDS) -> dict[str, object]:
        """Run the hook in this process, with this limit of Codex."""
        decide = cast(Callable[[str], int], runpy.run_path(str(SHELL_HOOK))["decide"])
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.environment, clear=True), contextlib.redirect_stdout(output), \
                mock.patch.object(berth_bound, "BERTH_HOOK_SECONDS", seconds):
            self.assertEqual(decide(json.dumps(
                {"tool_name": "Bash", "session_id": "codex-thread-1", "cwd": str(self.repo)})), 0)
        return cast(dict[str, object], json.loads(output.getvalue() or "{}"))

    def edit_hook_here(self, seconds: float) -> str:
        """Run the edit hook in this process, with this limit of Codex. Return its reason for a refusal."""
        decide = cast(Callable[[str], int], runpy.run_path(str(HOOK))["decide"])
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.environment, clear=True), contextlib.redirect_stdout(output), \
                mock.patch.object(berth_bound, "BERTH_HOOK_SECONDS", seconds):
            self.assertEqual(decide(json.dumps({"tool_name": "apply_patch", "cwd": str(self.repo), "tool_input": {
                "command": patch_text("*** Update File: src/lib.rs")}})), 0)
        answer = cast(dict[str, dict[str, str]], json.loads(output.getvalue()))["hookSpecificOutput"]
        self.assertEqual((answer["hookEventName"], answer["permissionDecision"]), ("PreToolUse", "deny"))
        return answer["permissionDecisionReason"]

    def test_no_cargo_berth_command_of_a_hook_makes_a_network_read(self) -> None:
        # List 5687: a later cargo-berth reads the remote repository in board, claim and release without this variable.
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        _ = (directory / phase_reservation.BASELINE_FILE).write_text(phase_reservation.commit_id(self.repo, "HEAD") + "\n")
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        _ = (self.root / "answer.json.board").write_text(json.dumps(board_envelope(populated=False)))
        # An answer with no stop field makes the shell hook check each changed file.
        self.hook_reply({"continue": True})
        edit = {"tool_name": "apply_patch", "cwd": str(self.repo), "tool_input": {
            "command": patch_text("*** Update File: src/lib.rs")}}
        shell = {"tool_name": "Bash", "session_id": "codex-thread-1", "cwd": str(self.repo)}
        for script, payload, expected in ((HOOK, edit, {"claim", "check"}), (SHELL_HOOK, shell, {"hook", "board", "claim", "check"})):
            with self.subTest(script=script.name):
                before, verbs = len(self.berth_calls()), set[str]()
                for explicit in (True, False):
                    _ = self.state(AWAITING)
                    self.forget_checked_files()
                    main = cast(Callable[[], int], runpy.run_path(str(script))["main"])
                    with (mock.patch.dict(os.environ, self.environment, clear=True), mock.patch("sys.argv", [str(script)]),
                          mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), contextlib.redirect_stdout(io.StringIO()),
                          mock.patch.object(phase_reservation, "_uses_explicit_claim", return_value=explicit),
                          # The age of the test process is not the age of a hook process.
                          mock.patch.object(hook_limit, "process_age", return_value=0)):
                        self.assertEqual(main(), 0)
                for call in self.berth_calls()[before:]:
                    verbs.add(cast(list[str], call["argv"])[0])
                    self.assertNotIn("remote_read", call)
                self.assertLessEqual(expected, verbs)

    def test_the_edit_hook_refuses_before_codex_allows_the_edit(self) -> None:
        # List 6170: Codex allows an edit when its hook does not end in time.
        self.environment["FAKE_BERTH_WAITS"] = "check"
        self.assertIn("did not finish in 1 seconds, so this edit was not made", self.edit_hook_here(seconds=6))
        self.assertEqual(self.state(), AWAITING)
        del self.environment["FAKE_BERTH_WAITS"]
        again = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((again.returncode, again.stdout), (0, ""), again.stderr)
        self.assertEqual(self.state()["kind"], "active")

    def test_the_same_edit_records_the_claim_that_the_time_limit_left_unrecorded(self) -> None:
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        _ = (directory / phase_reservation.BASELINE_FILE).write_text(phase_reservation.commit_id(self.repo, "HEAD") + "\n")
        with (mock.patch.object(phase_reservation, "_uses_explicit_claim", return_value=True),
              mock.patch.object(phase_reservation, "_record_own_acquisition_locked", wait_for_the_limit)):
            self.assertIn("did not finish", self.edit_hook_here(seconds=8))
        self.assertEqual(self.state(), AWAITING)
        self.hold_phase()
        again = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((again.returncode, again.stdout), (0, ""), again.stderr)
        self.assertEqual(cast(dict[str, str], self.state()["active_phase_reservation"])["reservation_id"], RESERVATION)

    def test_the_time_limit_ends_cargo_berth_and_the_same_edit_records_its_claim(self) -> None:
        # List 6170: the time limit ends cargo-berth just after it took the claim.
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        board = Path(self.environment["FAKE_BERTH_ANSWER"] + ".board")
        fake, answering = self.bin_dir / "cargo-berth", self.bin_dir / "answering-berth"
        _ = fake.rename(answering)
        _ = fake.write_text(KILLED_BERTH.replace("__PYTHON__", sys.executable))
        fake.chmod(0o755)
        for verb in ("claim", "check"):
            with self.subTest(verb=verb):
                _ = self.state(AWAITING)
                self.hold_phase()
                saved, saved_board, pid = (self.root / f"{name}-{verb}" for name in ("ledger", "board", "pid"))
                _ = ledger.rename(saved)
                _ = board.rename(saved_board)
                self.environment |= {"KILL_VERB": verb, "KILL_PID": str(pid), "KILL_LEDGER": str(saved),
                                     "KILL_LEDGER_TO": str(ledger), "KILL_BOARD": str(saved_board)}
                with mock.patch.object(phase_reservation, "_uses_explicit_claim", return_value=verb == "claim"):
                    self.assertIn("did not finish", self.edit_hook_here(seconds=10))
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pid.read_text()), 0)
                self.assertEqual(self.state(), AWAITING)
                del self.environment["KILL_VERB"]
                again = self.hook(patch_text("*** Update File: src/lib.rs"))
                self.assertEqual((again.returncode, again.stdout), (0, ""), again.stderr)
                self.assertEqual(self.state()["kind"], "active")

    def test_the_hook_ends_before_codex_ends_it(self) -> None:
        # List 6006: each step can wait. The hook says so, records nothing, and the next command checks the file.
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        for step in ("hook", "board", "check"):
            with self.subTest(step=step):
                self.environment["FAKE_BERTH_WAITS"] = step
                answer = self.shell_hook_here(seconds=6)
                self.assertEqual(answer.keys(), {"systemMessage", "hookSpecificOutput"})
                self.assertIn("did not finish in 1 seconds", str(answer["systemMessage"]))
                del self.environment["FAKE_BERTH_WAITS"]
                self.assertEqual(self.shell_hook().stdout, "")
                self.assertEqual(self.berth_calls()[-1]["argv"], ["check", "src/lib.rs", "--json"])
                self.forget_checked_files()
                _ = self.state(AWAITING)

    def test_the_time_limit_counts_the_start_of_the_process(self) -> None:
        # Codex counts from the start of the process. A start of 24 seconds leaves 1 second for the steps.
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        payload = json.dumps({"tool_name": "Bash", "session_id": "codex-thread-1", "cwd": str(self.repo)})
        main = cast(Callable[[], int], runpy.run_path(str(SHELL_HOOK))["main"])
        for step in ("hook", "board"):
            with self.subTest(step=step):
                self.environment["FAKE_BERTH_WAITS"] = step
                began = time.monotonic()
                with (mock.patch.dict(os.environ, self.environment, clear=True), mock.patch("sys.stdin", io.StringIO(payload)),
                      mock.patch.object(hook_limit, "process_age", return_value=24),
                      contextlib.redirect_stdout(io.StringIO()) as output):
                    self.assertEqual(main(), 0)
                self.assertIn("did not finish in 25 seconds", output.getvalue())
                self.assertLess(time.monotonic() - began, 20)

    def test_a_claim_that_the_time_limit_left_unrecorded_is_recorded_by_the_next_check(self) -> None:
        # List 6006: the limit can end the hook after cargo-berth took the claim and before the run state is written.
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        _ = (directory / phase_reservation.BASELINE_FILE).write_text(phase_reservation.commit_id(self.repo, "HEAD") + "\n")
        with (mock.patch.object(phase_reservation, "_uses_explicit_claim", return_value=True),
              mock.patch.object(phase_reservation, "_record_own_acquisition_locked", wait_for_the_limit)):
            answer = self.shell_hook_here(seconds=8)
        self.assertIn("did not finish", str(answer["systemMessage"]))
        self.assertEqual(self.state(), AWAITING)
        self.assertIn("claim", [cast(list[str], call["argv"])[0] for call in self.berth_calls()])
        self.hold_phase()
        before = len(self.berth_calls())
        with mock.patch.object(phase_reservation, "_uses_explicit_claim", return_value=True):
            self.assertEqual(self.shell_hook_here(), {})
        self.assertNotIn("claim", [cast(list[str], call["argv"])[0] for call in self.berth_calls()[before:]])
        self.assertEqual(cast(dict[str, str], self.state()["active_phase_reservation"])["reservation_id"], RESERVATION)

    def test_ad_hoc_work_names_its_files_before_the_claim_and_drops_them_after_a_refusal(self) -> None:
        # List 6006: with a claim that the time limit left unrecorded, the release must still know the files.
        self.recorder_phases("final")
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        with mock.patch.object(phase_reservation, "_record_own_acquisition_locked", wait_for_the_limit):
            self.assertIn("did not finish", str(self.shell_hook_here(seconds=8)["systemMessage"]))
        directory, = (self.session_dir / phase_reservation.PHASES_DIR).glob(phase_reservation.EDIT_WORK_PREFIX + "*")
        files = directory / phase_reservation.FILES_FILE
        self.assertEqual(files.read_text(), "src/lib.rs\n")
        self.answer(envelope("blocked_by_overlap", "held elsewhere"))
        _ = (self.repo / "src" / "other.rs").write_text("fn b() {}\n")
        self.assertIn("held elsewhere", str(self.shell_hook_here()["systemMessage"]))
        self.assertEqual(files.read_text(), "src/lib.rs\n")
        files.unlink()
        self.assertIn("held elsewhere", str(self.shell_hook_here()["systemMessage"]))
        self.assertFalse(files.exists())

    def test_a_released_file_with_no_readable_time_is_checked_again(self) -> None:
        # List 6006: two times that are not readable are not "unchanged". The read claims nothing, a later write is claimed.
        lib = self.repo / "src" / "lib.rs"
        lstat = os.lstat

        def refuse(place: str | Path, **options: int) -> os.stat_result:
            if str(place).endswith("src/lib.rs"):
                raise PermissionError("fixture")
            return lstat(place, **options)

        for recorded in (False, True):
            with self.subTest(recorded=recorded):
                _ = lib.write_text("fn b() {}\n")
                self.environment["CARGO_BERTH_SESSION_ID"] = work_name.legacy_work_name(DIRECTOR, "15")
                _ = (self.root / "answer.json.board").write_text(json.dumps(self.released_now()))
                if recorded:
                    self.assertEqual(self.shell_hook_here(), {})
                before = len(self.berth_calls())
                with mock.patch.object(os, "lstat", refuse):
                    for _attempt in range(2):
                        self.assertEqual(self.shell_hook_here(), {})
                self.assertEqual([call["argv"] for call in self.berth_calls()][before:],
                                 [["hook", "post-tool-use"], ["board", "--json"]] * 2)
                _ = lib.write_text("fn c() {}\n")
                self.assertEqual(self.shell_hook_here(), {})
                self.assertEqual(self.berth_calls()[-1]["argv"], ["check", "src/lib.rs", "--json"])
                self.forget_checked_files()
                _ = self.state(AWAITING)

    def test_a_silent_success_records_no_order_with_another_holder(self) -> None:
        # List 6006: a claim for a blocked file put this work after its holder, also when the command only read.
        # The board is not readable here, so the claim finds the overlap. With a `default_answer` in berth.toml the
        # claim is answered. Without it, the claim is blocked.
        self.answer({"status": "answered", "message": "", "payload": {"kind": "claim", "data": {"blockers": [EARLIER]}}})
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        _ = (directory / phase_reservation.BASELINE_FILE).write_text(HEAD + "\n")
        (self.repo / "src" / "module").mkdir()
        _ = (self.repo / "src" / "module" / "new.rs").write_text("fn b() {}\n")
        # The worker continues with a notice, and the next command checks the file again.
        for attempt in (1, 2, 3):
            if attempt == 3:
                self.answer({"status": "blocked_by_overlap", "message": f"Overlapping holders are {EARLIER}.",
                             "blocked_by": [EARLIER], "payload": {"kind": "claim", "data": {"status": "blocked"}}})
            with (self.subTest(attempt=attempt),
                  mock.patch.object(phase_reservation, "_uses_explicit_claim", return_value=True)):
                answer = self.shell_hook_here()
                self.assertEqual(answer.keys(), {"systemMessage", "hookSpecificOutput"})
                self.assertIn(f"src/module/new.rs: Overlapping holders are {EARLIER}. Continue your work.",
                              str(answer["systemMessage"]))
                claims = [argv for call in self.berth_calls() if (argv := cast(list[str], call["argv"]))[0] == "claim"]
                self.assertEqual(len(claims), attempt)
                self.assertNotIn("--after", claims[-1])
                self.assertEqual(self.state(), AWAITING)

    def forget_checked_files(self) -> None:
        """Start as a new Codex session, which has no record."""
        git_dir = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "--absolute-git-dir"],
                                 check=True, capture_output=True, text=True).stdout.strip()
        for record in Path(git_dir).glob("berth-shell-checked-*.json"):
            record.unlink()

    def assert_silent_success_claims_nothing(self, board: dict[str, object], *, write: bool = True) -> None:
        _ = (self.root / "answer.json.board").write_text(json.dumps(board))
        self.environment["CARGO_BERTH_SESSION_ID"] = work_name.legacy_work_name(DIRECTOR, "15")
        if write:
            _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        for calls in ([["hook", "post-tool-use"], ["board", "--json"]], [["hook", "post-tool-use"]]):
            with self.subTest(calls=calls):
                before = len(self.berth_calls())
                result = self.shell_hook()
                self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
                self.assertEqual([call["argv"] for call in self.berth_calls()][before:], calls)
        self.assertEqual(self.state(), AWAITING)

    def test_a_file_that_another_unit_holds_gives_a_notice_and_no_stop(self) -> None:
        # List 6006: product-1 of another worktree holds src/module. The worker continues, and no call claims a path or
        # records an order. An active reservation of this phase changes nothing.
        with mock.patch.dict(os.environ, self.environment, clear=True):
            holder = copy_record.worktree_root() / "demo" / "other-unit" / "l12"
        self.other_unit_holds(holder)
        self.answer(envelope("blocked_by_overlap", "no call may ask this"))
        (self.repo / "src" / "module").mkdir()
        for state in (AWAITING, ACTIVE_EARLIER):
            for attempt in (1, 2):
                with self.subTest(state=state["kind"], attempt=attempt):
                    _ = self.state(state)
                    _ = (self.repo / "src" / "module" / "new.rs").write_text(f"fn b{attempt}() {{}}\n")
                    _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
                    before = len(self.berth_calls())
                    if attempt == 1:
                        self.assert_overlap_notice(
                            "src/module/new.rs: held by unit other-unit (branch product-worker, reservation product-1). Continue")
                    else:
                        self.assert_silent()
                    calls = [call["argv"] for call in self.berth_calls()][before:]
                    self.assertIn(["board", "--json"], calls)
                    self.assertEqual([argv for argv in calls if argv != ["board", "--json"]], [["hook", "post-tool-use"]])
                    self.assertEqual(self.state(), state)
            self.forget_checked_files()

    POST_WRITE: str = (
        "Post-write detection found changed paths src/module/new.rs inside foreign reservations product-1. The write already "
        + "happened; stop and resolve the incursion before making more changes. Run `cargo-berth board --json` to identify "
        + "the affected reservations.")

    def checked_file(self) -> str:
        """Write a file that the hook records as checked, then let product-1 of another worktree hold its folder."""
        new = "src/module/new.rs"
        (self.repo / "src" / "module").mkdir()
        _ = (self.repo / new).write_text("fn b() {}\n")
        _ = (self.root / "answer.json.board").write_text(json.dumps(board_envelope(populated=False)))
        self.assertEqual(self.shell_hook().stdout, "")
        self.other_unit_holds(Path("/tmp/worker"))
        self.hook_answer(incursion(new), stop=True)
        return new

    def assert_next_command_names(self, path: str) -> None:
        """cargo-berth tells the overlap one time. The next silent command checks the path again."""
        (self.root / "answer.json.hook").unlink()
        self.assert_overlap_notice(f"{path}: held by /tmp/worker")

    def test_a_stop_with_an_unknown_cause_stays_a_stop(self) -> None:
        new = "src/module/new.rs"
        for text in (f"{incursion(new)}\nNEW CAUSE: reservation own-1 has a new fault.",
                     f"{incursion(new)} NEW CAUSE: reservation own-1 has a new fault.",
                     f"POST-WRITE INCURSION: nothing was reserved. {self.POST_WRITE} Another run holds this worktree.",
                     "STOP: the PostToolUse drift response named an incursion, but a board read could not confirm it.",
                     "cargo-berth added src/free.rs to reservation own-1"):
            with self.subTest(text=text):
                self.hook_answer(text, stop=True)
                output = cast(dict[str, object], json.loads(self.shell_hook().stdout))
                self.assertEqual((output["continue"], output["decision"]), (False, "block"))
                self.assertIn(text, str(output["stopReason"]))

    def test_the_stop_causes_of_cargo_berth_decide_the_stop(self) -> None:
        # List 6143: the hook reads the causes and not the text.
        added = "cargo-berth added src/free.rs to reservation own-1"
        for causes in (["incursion"], ["scope_overlap"], ["incursion", "scope_overlap"]):
            for text in (added, "a new form of the overlap line"):
                with self.subTest(causes=causes, text=text):
                    self.hook_answer(text, stop=True, stop_causes=causes)
                    self.assert_overlap_notice(text)
        for causes in ([], ["incursion_unverified"], ["incursion", "attribution_required"], ["a_new_cause"]):
            with self.subTest(causes=causes):
                self.hook_answer(incursion("src/lib.rs"), stop=True, stop_causes=causes)
                output = cast(dict[str, object], json.loads(self.shell_hook().stdout))
                self.assertEqual((output["continue"], output["decision"]), (False, "block"))

    def test_a_file_that_another_unit_takes_later_gives_a_notice(self) -> None:
        # List 6143: this hook checked the file before, and no command writes it again.
        new = self.checked_file()
        self.quiet_answer(new)
        self.assert_overlap_notice(f"{new}: held by /tmp/worker")
        self.assert_silent()
        line = "cargo-berth added src/free.rs to reservation own-1"
        self.hook_answer(line, stop=False, foreign_held_files=[new])
        self.assert_overlap_notice(line)
        self.assertEqual(self.shell_hook_here()["systemMessage"], line)
        self.quiet_answer(new)
        for ids, fresh in ((("product-1", "other-2"), "other-2"), (("product-1", "other-2"), ""),
                           (("other-2",), ""), (("product-1", "other-2"), "product-1")):
            with self.subTest(ids=ids, fresh=fresh):
                self.board_of(*(board_snapshot(key) for key in ids))
                if fresh:
                    output = self.shell_hook().stdout
                    self.assertIn(f"reservation {fresh}", output)
                    self.assertNotIn("reservation " + next(key for key in ids if key != fresh), output)
                else:
                    self.assert_silent()

    def test_a_holder_returns_after_the_hook_retries_a_failed_release_write(self) -> None:
        from scripts.lib import atomic_file

        new = self.checked_file()
        self.quiet_answer(new)
        self.assert_overlap_notice(new)
        self.board_of()
        self.quiet_answer()
        write = atomic_file.write_text_atomic
        first = True

        def fail_once(path: Path, text: str) -> None:
            nonlocal first
            if first:
                first = False
                raise OSError("disk full")
            write(path, text)

        with mock.patch.object(atomic_file, "write_text_atomic", fail_once):
            self.assertIn("its record was not written", str(self.shell_hook_here()["systemMessage"]))
        self.assert_silent()
        self.other_unit_holds(Path("/tmp/worker"))
        self.quiet_answer(new)
        self.assert_overlap_notice(f"{new}: held by /tmp/worker")

    def test_the_next_command_checks_a_path_cleared_during_the_board_read(self) -> None:
        new = self.checked_file()
        self.quiet_answer()
        _ = (self.repo / "src/lib.rs").write_text("fn b() {}\n")
        read_board = berth_board.read_board

        def clear_checked(repo: Path) -> berth_board.Board | berth_board.BoardUnavailable:
            self.forget_checked_files()
            return read_board(repo)

        with mock.patch.object(berth_board, "read_board", clear_checked):
            self.assertEqual(self.shell_hook_here(), {})
        self.assert_overlap_notice(f"{new}: held by /tmp/worker")

    def test_a_damaged_record_keeps_the_good_notices(self) -> None:
        new = self.checked_file()
        self.quiet_answer(new)
        other = "src/module/other.rs"
        _ = (self.repo / other).write_text("text")
        self.assert_overlap_notice(new)
        record = next(self.main.rglob("berth-shell-checked-*.json"))
        _ = record.write_text(json.dumps({"": {other: ["product-1"], new: "product-1"}}))
        output = self.shell_hook().stdout
        self.assertIn(new, output)
        self.assertNotIn(other, output)
        _ = record.write_text("{")
        self.assert_overlap_notice(new)

    def test_a_late_notice_write_keeps_a_cleared_path_clear(self) -> None:
        new = self.checked_file()
        pending: berth_checked_record.Pending = {}
        with mock.patch.dict(os.environ, self.environment, clear=True):
            orders = holders.default_orders(self.repo, [new], answered=("product-1",), after=())
        _ = berth_checked_record.new_orders({"session_id": "codex-thread-1"}, orders, pending)
        self.hook_answer("stop", stop=True, stop_causes=["attribution_required"])
        self.assertEqual(self.shell_hook_here()["continue"], False)
        berth_checked_record.remember(pending)
        (self.root / "answer.json.hook").unlink()
        self.assert_silent()
        self.assertEqual(self.berth_calls()[-1]["argv"], ["board", "--json"])

    def test_the_edit_and_shell_hooks_share_the_notice_of_each_file(self) -> None:
        new = self.checked_file()
        other = "src/module/other.rs"
        _ = (self.repo / other).write_text("text")
        self.answer(envelope("clear", "", acquired(), "product-1"))

        def edit(path: str) -> str:
            payload = {"session_id": "codex-thread-1", "tool_name": "apply_patch", "cwd": str(self.repo),
                       "tool_input": {"command": patch_text(f"*** Update File: {path}")}}
            result = BERTH.call(HOOK, payload, self.environment, Path.cwd(), real=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        self.assertIn("reservation product-1", edit(new))
        self.quiet_answer(new, other)
        output = self.shell_hook().stdout
        self.assertIn(other, output)
        self.assertNotIn(new, output)
        self.assertEqual(edit(other), "")
        self.assertIn([other], self.checks())

    def test_a_clear_check_ends_the_checks_until_another_unit_takes_the_file_again(self) -> None:
        new = self.checked_file()
        own = json.dumps(self.own_board({"stage": "active"}, "2026-12-22T09:14:06.582Z")).replace("product-1", "own-1")
        board = board_envelope()
        self.board_entries(board).extend(self.board_entries(cast(dict[str, object], json.loads(own))))
        _ = (self.root / "answer.json.board").write_text(json.dumps(board))
        self.answer(envelope("clear", acquisition=acquired()))
        hook, check = ["hook", "post-tool-use"], [["board", "--json"], ["check", new, "--json"]]
        for held, calls in (([new], check), ([new], []), ([], []), ([], []), ([new], check), ([new], [])):
            with self.subTest(held=held, calls=calls):
                self.quiet_answer(*held)
                before = len(self.berth_calls())
                self.assertEqual(self.shell_hook().stdout, "")
                self.assertEqual([call["argv"] for call in self.berth_calls()][before:], [hook, *calls])

    def test_a_report_with_no_held_file_lets_the_next_holder_give_a_notice(self) -> None:
        new = self.checked_file()
        _ = (self.root / "answer.json.board").write_text(json.dumps(board_envelope(populated=False)))
        self.quiet_answer(new)
        self.assertEqual(self.shell_hook().stdout, "")
        line = "cargo-berth added src/free.rs to reservation own-1"
        self.hook_answer(line, stop=False, foreign_held_files=[])
        self.assert_overlap_notice(line)
        self.other_unit_holds(Path("/tmp/worker"))
        self.quiet_answer(new)
        self.assert_overlap_notice(f"{new}: held by /tmp/worker")

    def test_a_write_after_the_release_of_a_reported_claim_is_checked(self) -> None:
        lib = self.repo / "src" / "lib.rs"
        self.environment["CARGO_BERTH_SESSION_ID"] = work_name.legacy_work_name(DIRECTOR, "15")
        line = f"cargo-berth reserved src/lib.rs for this worktree (new reservation {RESERVATION})"
        for held in ([], ["src/held.rs"]):
            with self.subTest(held=held):
                _ = lib.write_text("fn b() {}\n")
                active = self.own_board({"stage": "active"}, "2026-12-22T09:14:06.582Z")
                _ = (self.root / "answer.json.board").write_text(json.dumps(active))
                self.hook_answer(line, stop=False, foreign_held_files=held)
                self.assert_overlap_notice(line)
                _ = (self.root / "answer.json.board").write_text(json.dumps(self.released_now()))
                _ = lib.write_text("fn c() {}\n")
                self.quiet_answer()
                self.assertEqual(self.shell_hook().stdout, "")
                self.assertEqual(self.berth_calls()[-1]["argv"], ["check", "src/lib.rs", "--json"])
                self.forget_checked_files()
                _ = self.state(AWAITING)

    def test_a_refusal_keeps_the_overlap_report_of_cargo_berth(self) -> None:
        # List 6006: the command also changed a file that no files list has.
        from scripts.lib import atomic_file

        self.open_second_phase()
        files = phase_reservation.phase_directory(self.session_dir, "15") / phase_reservation.FILES_FILE
        _ = files.write_text("src/lib.rs\nsrc/module/\n")
        new = self.checked_file()
        unlisted = self.repo / "src" / "unlisted.rs"
        _ = unlisted.write_text("fn b() {}\n")
        refusal = "src/unlisted.rs is in no single open phase's files list"
        with self.subTest("full disk"), full_disk():
            output = self.shell_hook_here()
            self.assertEqual((output.get("continue"), output.get("decision")), (False, "block"))
            for text in (incursion(new), refusal, "could not clear its record", "No space left on device", CAN_SKIP):
                self.assertIn(text, str(output["stopReason"]))
        output = cast(dict[str, object], json.loads(self.shell_hook().stdout))
        self.assertEqual((output["continue"], output["decision"]), (False, "block"))
        self.assertIn(incursion(new), str(output["stopReason"]))
        self.assertIn(refusal, str(output["stopReason"]))
        unlisted.unlink()
        self.assert_next_command_names(new)

        self.board_of()
        _ = unlisted.write_text("fn b() {}\n")
        for fault in full_disk(), mock.patch.object(atomic_file, "write_text_atomic", side_effect=hook_limit.OutOfTime):
            with fault:
                output = self.shell_hook_here()
            self.assertEqual((output.get("continue"), output.get("decision")), (False, "block"))
            self.assertIn(refusal, str(output["stopReason"]))
        self.assertIn(refusal, str(self.shell_hook_here()["stopReason"]))
        unlisted.unlink()
        self.other_unit_holds(Path("/tmp/worker"))
        self.assert_overlap_notice(f"{new}: held by /tmp/worker (branch product-worker, reservation product-1)")

    def test_the_time_limit_keeps_the_overlap_report_of_cargo_berth(self) -> None:
        new = self.checked_file()
        self.environment["FAKE_BERTH_WAITS"] = "board"
        answer = str(self.shell_hook_here(seconds=6)["systemMessage"])
        self.assertIn(incursion(new), answer)
        self.assertIn("did not finish in 1 seconds", answer)
        del self.environment["FAKE_BERTH_WAITS"]
        self.assert_next_command_names(new)

    def test_the_time_limit_after_the_check_keeps_the_first_notice(self) -> None:
        from scripts.lib import atomic_file

        new = self.checked_file()
        self.quiet_answer(new)
        with mock.patch.object(atomic_file, "write_text_atomic", side_effect=hook_limit.OutOfTime):
            output = self.shell_hook_here()
        self.assertIn("did not finish", str(output["systemMessage"]))
        self.assertNotIn("reservation product-1", str(output))
        self.assert_overlap_notice(f"{new}: held by /tmp/worker")

    def test_no_late_end_or_fault_loses_the_answer_of_cargo_berth(self) -> None:
        # List 6006: the limit can end in the write of the record or just after the answer is read, and a check can fail.
        from scripts.lib import atomic_file

        new = self.checked_file()
        write, timer = atomic_file.write_text_atomic, signal.setitimer
        writes: list[Path] = []

        def write_late(path: Path, text: str) -> None:
            writes.append(path)
            if len(writes) == 1:
                wait_for_the_limit()
            write(path, text)

        def end_at_once(which: int, seconds: float, interval: float = 0) -> tuple[float, float]:
            return timer(which, min(seconds, 0.000001), interval)

        fault = RuntimeError("the recorder state is old")
        unknown = f"{incursion(new)}\nNEW CAUSE: reservation own-1 has a new fault."
        for name, change, told in (
                ("the write of the record", mock.patch.object(atomic_file, "write_text_atomic", write_late), "did not finish"),
                ("just after the answer", mock.patch.object(signal, "setitimer", end_at_once), "did not finish"),
                ("a fault", mock.patch.object(berth_edit_check, "check_edit", side_effect=fault), str(fault))):
            for text in (unknown, incursion(new)):
                with self.subTest(name=name, text=text):
                    self.forget_checked_files()
                    (self.root / "answer.json.hook").unlink()
                    _ = (self.root / "answer.json.board").write_text(json.dumps(board_envelope(populated=False)))
                    self.assertEqual(self.shell_hook().stdout, "")
                    self.other_unit_holds(Path("/tmp/worker"))
                    self.hook_answer(text, stop=True)
                    writes.clear()
                    with change:
                        answer = self.shell_hook_here(seconds=6)
                    if text == unknown:
                        self.assertEqual((answer["continue"], answer["decision"]), (False, "block"))
                        self.assertIn(text, str(answer["stopReason"]))
                    else:
                        self.assertEqual(answer.keys(), {"systemMessage", "hookSpecificOutput"})
                        self.assertIn(text, str(answer["systemMessage"]))
                        self.assertIn(told, str(answer["systemMessage"]))
                    if name == "the write of the record":
                        # List 6006: the hook does not start the write again. It could wait after the end of the limit.
                        self.assertEqual(len(writes), 1)
                    # The record can still have the file, but cargo-berth names it in the next answer.
                    self.quiet_answer(new)
                    self.assert_overlap_notice(f"{new}: held by /tmp/worker")
                    self.hook_answer(text, stop=True)

    def test_a_stop_says_that_the_clear_of_the_record_did_not_end(self) -> None:
        from scripts.lib import atomic_file

        _ = self.checked_file()
        cause = "DRIFT ATTRIBUTION REQUIRED: src/lib.rs needs one of two reservations."
        self.hook_answer(cause, stop=True, stop_causes=["attribution_required"])
        with mock.patch.object(atomic_file, "write_text_atomic", wait_for_the_limit):
            answer = self.shell_hook_here(seconds=6)
        self.assertEqual((answer["continue"], answer["decision"]), (False, "block"))
        for text in (cause, "did not finish in 1 seconds. The next shell command can skip a file"):
            self.assertIn(text, str(answer["stopReason"]))

    def test_the_clear_after_the_time_limit_or_a_fault_has_its_own_limit(self) -> None:
        from scripts.lib import atomic_file

        def wait_with_a_limit(*_arguments: object) -> None:
            # Without a limit, this write ends at once, and the answer has no CAN_SKIP.
            if signal.getitimer(signal.ITIMER_REAL)[0] > 0:
                wait_for_the_limit()

        _ = self.checked_file()
        (self.root / "answer.json.hook").unlink()
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        fault = RuntimeError("the recorder state is old")
        for waits, seconds, told in (("hook", berth_bound.ANSWER_SECONDS + 0.1, "did not finish in 0.1 seconds"),
                                     ("", berth_bound.BERTH_HOOK_SECONDS, str(fault))):
            with (self.subTest(told=told),
                  mock.patch.dict(self.environment, {"FAKE_BERTH_WAITS": waits}),
                  mock.patch.object(berth_edit_check, "check_edit", side_effect=fault),
                  mock.patch.object(berth_bound, "CLEAR_SECONDS", 0.1),
                  mock.patch.object(atomic_file, "write_text_atomic", wait_with_a_limit)):
                answer = str(self.shell_hook_here(seconds)["systemMessage"])
                self.assertIn(told, answer)
                self.assertIn(CAN_SKIP, answer)

    def test_a_failed_write_of_the_record_reaches_the_worker(self) -> None:
        new = self.checked_file()

        def assert_told(field: str, *texts: str) -> None:
            with full_disk():
                answer = str(self.shell_hook_here().get(field))
            for text in (*texts, "No space left on device"):
                self.assertIn(text, answer)
            for text in (CAN_SKIP, "Tell your unit director"):
                self.assertEqual(answer.count(text), 1, answer)

        with self.subTest("the clear at a stop"):
            cause = "DRIFT ATTRIBUTION REQUIRED: src/lib.rs needs one of two reservations."
            self.hook_answer(cause, stop=True, stop_causes=["attribution_required"])
            assert_told("stopReason", cause)
        with self.subTest("the clear and the record at an overlap stop"):
            _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
            self.hook_answer(incursion(new), stop=True)
            assert_told("systemMessage", incursion(new), "could not clear its record", "its record was not written")
        with self.subTest("the record after an overlap"):
            self.quiet_answer(new)
            assert_told("systemMessage", f"{new}: held by /tmp/worker")
        with self.subTest("the end of the protection by other work"):
            _ = (self.root / "answer.json.board").write_text(json.dumps(board_envelope(populated=False)))
            self.assertEqual(self.shell_hook().stdout, "")
            self.quiet_answer()
            assert_told("systemMessage", "The check of the changed files failed")

    def test_a_fault_in_the_check_reaches_the_worker(self) -> None:
        # List 6006: check_edit can raise OldRecorderState. The hook ended with a traceback and no answer.
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        with mock.patch.object(berth_edit_check, "check_edit", side_effect=RuntimeError("the recorder state is old")):
            self.assertIn("RuntimeError: the recorder state is old", str(self.shell_hook_here()["systemMessage"]))
        self.assertEqual(self.shell_hook().stdout, "")
        self.assertEqual(self.berth_calls()[-1]["argv"], ["check", "src/lib.rs", "--json"])

    def test_a_committed_overlap_keeps_the_report_beside_another_file(self) -> None:
        # List 6006: the command wrote and committed the file, so Git status does not name it.
        new, other = self.checked_file(), "src/module/other.rs"
        for command in (["add", new], ["commit", "-q", "-m", "new"]):
            _ = subprocess.run(["git", "-C", str(self.repo), *command], check=True, capture_output=True)
        _ = (self.repo / other).write_text("fn b() {}\n")
        self.assert_overlap_notice(incursion(new), f"{other}: held by /tmp/worker")
        self.assert_overlap_notice(incursion(new), absent=": held by")

    def test_an_unreadable_ledger_keeps_the_overlap_report_of_cargo_berth(self) -> None:
        new = self.checked_file()
        (self.root / "answer.json.board").unlink()
        self.answer(envelope("ledger_unreadable", "journal line 9 is not valid"))
        self.assert_overlap_notice(incursion(new))
        self.other_unit_holds(Path("/tmp/worker"))
        self.assert_next_command_names(new)

    def blocked_and_free_file(self) -> str:
        """One request has a file that two worktrees hold, and src/lib.rs, which only this worktree holds."""
        new = "src/module/new.rs"
        own = json.dumps(self.own_board({"stage": "active"}, "2026-12-22T09:14:06.582Z")).replace("product-1", "own-1")
        board = board_envelope()
        self.board_entries(board).extend(self.board_entries(cast(dict[str, object], json.loads(own))))
        _ = (self.root / "answer.json.board").write_text(json.dumps(board))
        self.environment["FAKE_BERTH_BLOCKED"] = new
        old = "cargo-berth drift notice"
        self.hook_reply({"continue": True, "systemMessage": old,
                         "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": old}})
        (self.repo / "src" / "module").mkdir()
        _ = (self.repo / new).write_text("fn b() {}\n")
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        return new

    def checks(self) -> list[list[str]]:
        """The paths of each `cargo-berth check`."""
        return [argv[1:-1] for call in self.berth_calls() if (argv := cast(list[str], call["argv"]))[0] == "check"]

    def test_an_overlap_names_only_the_blocked_file_and_claims_the_free_one(self) -> None:
        new = self.blocked_and_free_file()
        for asked in ([["src/lib.rs", new], ["src/lib.rs"]], [[new]]):
            with self.subTest(asked=asked):
                before = len(self.checks())
                if before:
                    self.assert_silent()
                else:
                    self.assert_overlap_notice(f"this worktree changed. {new}: held by reservation product-1. Continue")
                self.assertEqual(self.checks()[before:], asked)
                self.assertEqual(self.state()["kind"], "active")

    DEFAULT_ORDER: str = "The default answer of this repository recorded that the first ready checkpoint merges first."

    def test_the_order_of_a_default_answer_is_a_notice_one_time(self) -> None:
        new = self.blocked_and_free_file()
        del self.environment["FAKE_BERTH_BLOCKED"]
        self.answer(envelope("clear", "", acquired(), "product-1"))
        # The check has two files, and the holder has only one of them.
        self.assert_overlap_notice(f"Other work also holds these files. {new}: held by /tmp/worker (branch "
                                   + f"product-worker, reservation product-1). {self.DEFAULT_ORDER} Continue your work. "
                                   + "Tell your unit director.")
        self.assertEqual(self.checks(), [["src/lib.rs", new]])
        self.answer(envelope("clear", acquisition=acquired()))
        self.assertEqual(self.shell_hook().stdout, "")
        self.forget_checked_files()
        self.assertEqual(self.shell_hook().stdout, "")
        self.assertEqual(self.checks(), [["src/lib.rs", new]] * 2)

    def test_the_order_of_a_default_answer_beside_an_overlap_keeps_both_texts(self) -> None:
        new = self.blocked_and_free_file()
        self.answer(envelope("clear", "", acquired(), "other-1"))
        # The board does not have other-1, so the notice has its id.
        self.assert_overlap_notice(f"src/lib.rs: held by reservation other-1. {self.DEFAULT_ORDER} Continue your work. Tell "
                                   + "your unit director. Other work holds files that this worktree changed. "
                                   + f"{new}: held by reservation product-1. Continue your work.")
        self.assertEqual(self.checks(), [["src/lib.rs", new], ["src/lib.rs"]])

    def test_the_order_of_a_default_answer_keeps_the_report_of_cargo_berth(self) -> None:
        new = self.blocked_and_free_file()
        del self.environment["FAKE_BERTH_BLOCKED"]
        self.answer(envelope("clear", "", acquired(), "product-1"))
        self.hook_answer(incursion(new), stop=True)
        answer = str(self.shell_hook_here()["systemMessage"])
        self.assertIn(incursion(new), answer)
        self.assertIn(self.DEFAULT_ORDER, answer)

    def test_the_edit_hook_allows_the_edit_and_names_the_order_of_a_default_answer(self) -> None:
        self.answer(envelope("clear", "", acquired(), "product-1"))
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual(result.returncode, 0, result.stderr)
        notice = ("Other work also holds these files. src/lib.rs: held by reservation product-1. "
                  + f"{self.DEFAULT_ORDER} Continue your work. Tell your unit director.")
        self.assertEqual(json.loads(result.stdout), {
            "systemMessage": notice, "hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": notice}})

    def test_the_edit_hook_shows_each_alert_and_allows_the_edit(self) -> None:
        # List 6465: cargo-berth gives this alert one time in 24 hours.
        known: dict[str, object] = {"kind": "merge_extent_unavailable", "data": {"reservation_id": "r9", "failure": "busy"}}
        later: dict[str, object] = {"kind": "later_kind", "data": {"path": "a\nb"}}
        unknown = 'cargo-berth gave an alert that this tool does not know: {"kind": "later_kind", "data": {"path": "a\\nb"}}'
        order = ("Other work also holds these files. src/lib.rs: held by reservation product-1. "
                 + f"{self.DEFAULT_ORDER} Continue your work. Tell your unit director.")
        for answered, alerts, notice in (
                ((), (known,), ""), ((), (UNREAD_ALERT, known, UNREAD_ALERT), UNREAD_TEXT), ((), (later,), unknown),
                (("product-1",), (UNREAD_ALERT,), f"{order} {UNREAD_TEXT}")):
            with self.subTest(notice=notice):
                self.answer(with_alerts(envelope("clear", "", acquired(), *answered), *alerts))
                result = self.hook(patch_text("*** Update File: src/lib.rs"))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout or "{}"), {"systemMessage": notice, "hookSpecificOutput": {
                    "hookEventName": "PreToolUse", "additionalContext": notice}} if notice else {})

    def test_a_refusal_after_an_alert_keeps_the_alert(self) -> None:
        self.answer(with_alerts(envelope("clear", "", acquired()), UNREAD_ALERT))
        for stopped, reason in ((ValueError("the record is not readable"), "the record is not readable"),
                                (hook_limit.OutOfTime(), "did not finish in"), (RuntimeError("a fault"), "a fault")):
            with (self.subTest(reason=reason),
                  mock.patch.object(phase_reservation, "_record_own_acquisition_locked", side_effect=stopped)):
                refusal = self.edit_hook_here(berth_bound.BERTH_HOOK_SECONDS)
                self.assertIn(reason, refusal)
                self.assertTrue(refusal.endswith(UNREAD_TEXT), refusal)

    def test_an_unread_worktree_refuses_the_edit_and_names_its_reservations(self) -> None:
        message = "cargo-berth cannot read the worktree /worktrees/hana/unit-b, which reserved src/lib.rs: Permission denied."
        self.answer({**envelope("holder_unread", message), "exit_code": 6, "blocked_by": [RESERVATION, EARLIER]})
        self.assertIn(f"holder_unread: {message} Open reservations of that worktree: {RESERVATION}, {EARLIER}.",
                      self.edit_hook_here(berth_bound.BERTH_HOOK_SECONDS))
        self.assertEqual(self.state(), AWAITING)

    def test_the_shell_hook_shows_an_alert_beside_each_answer(self) -> None:
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        self.hook_reply({"continue": True})
        self.answer(with_alerts(envelope("clear", "", acquired()), UNREAD_ALERT))
        self.assertEqual(self.shell_hook_here(), {"systemMessage": UNREAD_TEXT, "hookSpecificOutput": {
            "hookEventName": "PostToolUse", "additionalContext": UNREAD_TEXT}})
        self.forget_checked_files()
        self.answer(with_alerts(envelope("holder_unread", "The worktree moved."), UNREAD_ALERT))
        stopped = self.shell_hook_here()
        self.assertEqual(stopped["continue"], False)
        self.assertIn("holder_unread: The worktree moved.", str(stopped["stopReason"]))
        self.assertTrue(str(stopped["stopReason"]).endswith(UNREAD_TEXT))

    def test_the_first_edit_of_a_phase_names_the_order_that_its_claim_recorded_one_time(self) -> None:
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        _ = (directory / phase_reservation.BASELINE_FILE).write_text(phase_reservation.commit_id(self.repo, "HEAD") + "\n")
        decide = cast(Callable[[str], int], runpy.run_path(str(HOOK))["decide"])
        payload = json.dumps({"tool_name": "apply_patch", "cwd": str(self.repo), "tool_input": {
            "command": patch_text("*** Update File: src/lib.rs")}})
        overlap = (phase_reservation.CheckAnswer("answered", "", None), {"blockers": [EARLIER]})
        held = phase_reservation.CheckAnswer(phase_reservation.CLEAR, "", phase_reservation.Acquisition(RESERVATION, RUN, HEAD))
        refused = phase_reservation.CheckAnswer("ordering_cycle", "A cycle", None)
        notice = (f"Other work also holds these files. src/lib.rs: held by reservation {EARLIER}. The claim recorded that this "
                  + "work merges after these holders. Continue your work. Tell your unit director.")

        def edit() -> str:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(decide(payload), 0)
            return output.getvalue()

        with (mock.patch.dict(os.environ, self.environment, clear=True),
              mock.patch.object(phase_reservation, "_uses_explicit_claim", return_value=True),
              mock.patch.object(phase_reservation, "_run_claim", side_effect=[overlap, (refused, {}), overlap, (held, {})])):
            # The refused retry records no order.
            refusal = edit()
            self.assertIn("ordering_cycle", refusal)
            self.assertNotIn("also holds these files", refusal)
            self.assertEqual(json.loads(edit()), {"systemMessage": notice, "hookSpecificOutput": {
                "hookEventName": "PreToolUse", "additionalContext": notice}})
            self.assertEqual(edit(), "")

    def test_the_notice_groups_the_paths_by_their_holders(self) -> None:
        def entry(name: str, *scopes: str) -> berth_board.Reservation:
            return berth_board.Reservation(name, "main", Path("/tmp") / name, f"refs/heads/{name}", scopes, "active", "blocking",
                                           merge_extent=berth_board.MergeProtected(scopes))

        board = berth_board.Board((entry("h1", "file:a", "file:b"), entry("h2", "file:b", "file:c"), entry("h3", "file:c")))
        with (mock.patch.dict(os.environ, self.environment, clear=True),
              mock.patch.object(berth_board, "read_board", return_value=board)):
            orders = holders.default_orders(self.repo, ["a", "b", "c", "d"], answered=("h1", "h2", "gone"), after=("h3",))
        first, second, third = (f"/tmp/{name} (branch {name}, reservation {name})" for name in ("h1", "h2", "h3"))
        self.assertEqual(holders.default_order_notice(orders, ""), (
            f"Other work also holds these files. a: held by {first}. b: held by {first} and {second}. c: held by {second}. "
            + f"a, b, c, d: held by reservation gone. {self.DEFAULT_ORDER} "
            + f"Other work also holds these files. c: held by {third}. The claim recorded that this work merges after these holders."))
        # The short form does not count a holder that the board does not show for the file.
        config = self.root / "notice-config"
        config.mkdir()
        size = len(holders.default_order_notice(orders, ""))
        with mock.patch.dict(os.environ, {"CONF_DIR": str(config)}):
            for limit, expected in ((1, "files: 4 files. "), (size, "files. a: held by"),
                                    (size - 1, "files: a (1 holder), b (2 holders), c (1 holder), d. ")):
                _ = (config / "production.conf").write_text(f"# whole: 1..\nberth_notice_max_chars={limit}\n")
                with self.subTest(limit=limit):
                    self.assertIn(expected, holders.default_order_notice(orders, ""))

    # Four files and the numbers of the 25 reservations that hold each one.
    MANY_HOLDERS: dict[str, tuple[int, ...]] = {
        "crates/hana/src/tool/geometry.rs": tuple(range(20)), "docs/hana/hana-organon-design.md": tuple(range(15, 24)),
        "crates/hana/src/tool/mod.rs": (3, 4, 24), "docs/hana/one.md": (24,)}
    MANY_HELD: str = ("crates/hana/src/tool/geometry.rs (20 holders), docs/hana/hana-organon-design.md (9 holders), "
                      + "crates/hana/src/tool/mod.rs (3 holders), docs/hana/one.md (1 holder)")

    def many_holders(self) -> tuple[str, ...]:
        """Write the four files and a board with their holders. Return the reservation ids."""
        for path in self.MANY_HOLDERS:
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            _ = (self.repo / path).write_text("text\n")
        entries: list[object] = []
        names = tuple(f"01a25692-9bbe-7182-b112-{number:012d}" for number in range(25))
        for number, name in enumerate(names):
            scopes = [{"kind": "file", "path": path} for path, held in self.MANY_HOLDERS.items() if number in held]
            entries.append({**board_snapshot(name), "scopes": scopes,
                            "merge_extent": {"status": "not_derived", "protection": scopes}})
        self.board_of(*entries)
        return names

    def board_of(self, *entries: object) -> None:
        board = board_envelope(populated=False)
        payload = cast(dict[str, object], board["payload"])
        cast(dict[str, object], payload["data"])["targets"] = [{"reservations": list(entries)}]
        _ = (self.root / "answer.json.board").write_text(json.dumps(board))

    def holders_command(self, command: str, stdout: int = subprocess.PIPE) -> tuple[int, str, str]:
        """Run this command text in a shell whose ~/.claude is this checkout."""
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        if not (home / ".claude").is_symlink():
            (home / ".claude").symlink_to(HOOK.parents[2])
        environment = {**self.environment, "HOME": str(home), "CLAUDE_PYTHON": sys.executable}
        result = subprocess.run(["sh", "-c", command], stdout=stdout, stderr=subprocess.PIPE, text=True, check=False,
                                cwd=self.root, env=environment, timeout=TEST_HANG_GUARD_SECS)
        return result.returncode, result.stdout or "", result.stderr

    def test_the_holders_command_is_quiet_when_its_reader_ends_early(self) -> None:
        self.board_of()
        reader, writer = os.pipe()
        os.close(reader)
        try:
            _, _, errors = self.holders_command(holders.show_holders([self.repo]).split("`")[1], stdout=writer)
        finally:
            os.close(writer)
        self.assertEqual(errors, "")

    def test_the_edit_notice_of_many_holders_is_short_and_its_command_shows_them(self) -> None:
        names = self.many_holders()
        self.answer(envelope("clear", "", acquired(), *names))
        result = self.hook(patch_text(*(f"*** Update File: {path}" for path in self.MANY_HOLDERS)))
        self.assertEqual(result.returncode, 0, result.stderr)
        notice = str(cast(dict[str, object], json.loads(result.stdout))["systemMessage"])
        command = holders.show_holders([self.repo])
        self.assertEqual(notice, f"Other work also holds these files: {self.MANY_HELD}. {self.DEFAULT_ORDER} "
                         + f"Continue your work. Tell your unit director. {command}")
        self.assertLessEqual(len(notice), holders.notice_limit())
        code, output, errors = self.holders_command(notice.split("`")[1])
        self.assertEqual(code, 0, errors)
        lines = output.splitlines()
        self.assertEqual([line for line in lines if not line.startswith("  ")], sorted(self.MANY_HELD.split(", ")))
        self.assertEqual(len(lines), 4 + 20 + 9 + 3 + 1)
        self.assertEqual(lines[-1], f"  /tmp/worker (branch product-worker, reservation {names[24]})")

    def test_a_refusal_keeps_the_limit_for_the_order_of_many_holders(self) -> None:
        self.open_second_phase()
        names = self.many_holders()
        _ = (phase_reservation.phase_directory(self.session_dir, "15") / phase_reservation.FILES_FILE).write_text(
            "".join(f"{path}\n" for path in self.MANY_HOLDERS))
        self.answer(envelope("clear", "", acquired(), *names))
        self.environment["FAKE_BERTH_BLOCKED"] = "src/panels/a.rs"
        result = self.hook(patch_text(*(f"*** Update File: {path}" for path in self.MANY_HOLDERS),
                                      "*** Add File: src/panels/a.rs"))
        output = cast(dict[str, dict[str, str]], json.loads(result.stdout))["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        added = output["permissionDecisionReason"].partition("reservation product-1. ")[2].partition(" Do not retry")[0]
        self.assertEqual(added, f"Other work also holds these files: {self.MANY_HELD}. {self.DEFAULT_ORDER} "
                         + holders.show_holders([self.repo]))
        self.assertLessEqual(len(added), holders.notice_limit())

    def test_the_shell_notice_of_many_holders_is_short_beside_a_long_refusal(self) -> None:
        blocked = self.blocked_and_free_file()
        own = cast(object, json.loads(json.dumps(board_snapshot("own-1")).replace("/tmp/worker", str(self.repo))))
        both = board_snapshot("product-1")
        _ = self.many_holders()
        board = cast(dict[str, object], json.loads((self.root / "answer.json.board").read_text()))
        self.board_of(own, both, *self.board_targets(board))
        self.answer(envelope("reservation_limit_reached", "The limit is 192. " * 200))
        answer = cast(dict[str, object], json.loads(self.shell_hook().stdout))
        notice = str(answer["systemMessage"])
        self.assertLessEqual(len(notice), holders.notice_limit())
        for text in ("Other work holds files that this worktree changed: ", "crates/hana/src/tool/geometry.rs (20 holders)",
                     "The check of src/lib.rs was not clear: reservation_limit_reached: The limit is 192. The limit",
                     "... Continue your work. Both changes stay in the files. No claim and no order was recorded for these "
                     + "files. Send your unit director these file names and the name of the holder. The director decides "
                     + "the order. The next shell command checks these files again and names only a new holder. "
                     + holders.show_holders([self.repo])):
            self.assertIn(text, notice)
        self.assertNotIn(f"{blocked} (", notice)

    def test_a_short_shell_notice_keeps_all_of_the_refusal_of_an_unread_worktree(self) -> None:
        _ = self.blocked_and_free_file()
        own = cast(object, json.loads(json.dumps(board_snapshot("own-1")).replace("/tmp/worker", str(self.repo))))
        self.board_of(own, board_snapshot("product-1"))
        message = "cargo-berth cannot read a worktree. " * 30 + "Repair the worktree and try again."
        self.answer({**envelope("holder_unread", message), "exit_code": 6, "blocked_by": [RESERVATION]})
        notice = str(cast(dict[str, object], json.loads(self.shell_hook().stdout))["systemMessage"])
        self.assertIn(holders.show_holders([self.repo]), notice)
        self.assertIn(f"holder_unread: {message} Open reservations of that worktree: {RESERVATION}.", notice)

    def board_targets(self, board: dict[str, object]) -> list[object]:
        payload = cast(dict[str, object], board["payload"])
        targets = cast(list[dict[str, list[object]]], cast(dict[str, object], payload["data"])["targets"])
        return targets[0]["reservations"]

    def order(self, recorded: holders.RecordedOrder, *held: tuple[str, int]) -> list[holders.DefaultOrder]:
        return [holders.DefaultOrder(self.repo, (path,), holders.KnownHolders(tuple(
            f"unit other-unit (branch b{number}, reservation 01a25692-9bbe-7182-b112-{number:012d})"
            for number in range(count))), recorded) for path, count in held]

    def test_a_notice_at_the_limit_is_complete_and_a_longer_one_is_short(self) -> None:
        limit = holders.notice_limit()
        first = holders.RecordedOrder.FIRST_READY
        room = limit - len(holders.default_order_notice(self.order(first, ("a", 1)))) + 1
        complete = holders.default_order_notice(self.order(first, ("a" * room, 1)))
        self.assertEqual(len(complete), limit)
        self.assertIn(f"these files. {'a' * room}: held by unit other-unit", complete)
        short = holders.default_order_notice(self.order(first, ("a" * (room + 1), 1)))
        self.assertLessEqual(len(short), limit)
        self.assertIn("Other work also holds these files: ", short)
        prefixed = holders.default_order_notice(self.order(first, ("a" * room, 1)), prefix="phase reservation:")
        self.assertTrue(prefixed.startswith("phase reservation: Other work also holds these files: "))
        self.assertLessEqual(len(prefixed), limit)

    def test_a_short_notice_counts_the_files_that_do_not_fit(self) -> None:
        first, after = holders.RecordedOrder
        paths = [f"scripts/folder/file_{number:02d}.py" for number in range(60)]
        many = self.order(first, *((path, 2) for path in paths))
        notice = holders.default_order_notice(many)
        shown = notice.count("(2 holders)")
        self.assertGreater(shown, 3)
        self.assertIn(f"{', '.join(f'{path} (2 holders)' for path in paths[:shown])} and {60 - shown} more files. "
                      + self.DEFAULT_ORDER, notice)
        long = "a" * 5000
        for orders, expected in (
                (self.order(first, (long, 1)), "these files: 1 file. "),
                (self.order(first, (long, 1), ("b", 1)), "these files: b (1 holder) and 1 more file. "),
                # Each order names its own files and its own count.
                ([*many, *self.order(after, *((path, 1) for path in paths))],
                 f"{self.DEFAULT_ORDER} Other work also holds these files: {paths[0]} (1 holder), ")):
            with self.subTest(expected=expected):
                text = holders.default_order_notice(orders, prefix="phase reservation:")
                self.assertIn(expected, text)
                self.assertLessEqual(len(text), holders.notice_limit())
                self.assertTrue(text.endswith(f"Continue your work. Tell your unit director. {holders.show_holders([self.repo])}"))

    def test_the_command_shows_the_holders_of_the_files_and_the_folders_of_a_worktree(self) -> None:
        def entry(name: str, root: Path, scope: str) -> dict[str, object]:
            kind, path = scope.split(":")
            scopes = [{"kind": kind, "path": path}]
            return {**board_snapshot(name), "scopes": scopes, "merge_extent": {"status": "not_derived", "protection": scopes},
                    "holder": {"worktree_root": str(root), "branch": {"kind": "attached", "reference": f"refs/heads/{name}"}}}

        other = Path("/tmp/worker")
        self.board_of(entry("own", self.repo, "tree:src"), entry("h1", other, "file:src/a.rs"), entry("h2", other, "tree:src/b"),
                      entry("h3", other, "file:docs/c.md"), entry("h4", other, "file:src/a.rs"), entry("h5", other, "file:d"),
                      entry("h6", other, "file:new/b/x.rs"))
        (self.repo / "docs").mkdir()
        (self.repo / "link").symlink_to("docs")
        _ = (self.repo / "docs/c.md").write_text("text\n")

        def held(path: str, *names: str) -> str:
            return "\n".join([path, *(f"  /tmp/worker (branch {name}, reservation {name})" for name in names), ""])

        command = holders.show_holders([self.repo]).split("`")[1]
        for files, expected in (
                ("", held("docs/c.md (1 holder)", "h3") + held("src/a.rs (2 holders)", "h1", "h4") + held("src/b/ (1 holder)", "h2")),
                (" d free.rs", held("d (1 holder)", "h5")),
                (" src/b/deep/", held("src/b/deep/ (1 holder)", "h2")),
                (f" {shlex.quote(str(self.repo / 'docs/c.md'))}", held("docs/c.md (1 holder)", "h3")),
                (" docs", held("docs/c.md (1 holder)", "h3")),
                (" link/", held("docs/c.md (1 holder)", "h3")),
                # This folder is not on disk here.
                (" new/b", held("new/b/x.rs (1 holder)", "h6")),
                (" src/b/deep.rs", held("src/b/deep.rs (1 holder)", "h2")),
                (f" {shlex.quote(str(self.repo / 'docs'))}", held("docs/c.md (1 holder)", "h3")),
                (" free.rs", "No other work holds these files.\n")):
            with self.subTest(files=files):
                self.assertEqual(self.holders_command(command + files), (0, expected, ""))
        self.assertEqual({str(call["argv"]) for call in self.berth_calls()}, {"['board', '--json']"})
        for outside in ("/elsewhere/a.rs", "../a.rs"):
            with self.subTest(outside=outside):
                self.assertEqual(self.holders_command(f"{command} {outside}"),
                                 (1, "", f"{outside}: not in the worktree {self.repo.resolve()}\n"))
        _ = (self.root / "answer.json.board").write_text(json.dumps({"verb": "board", "status": "ledger_unreadable"}))
        code, output, errors = self.holders_command(command)
        self.assertEqual((code, output), (1, ""))
        self.assertIn("the board is not readable", errors)

    def test_a_refusal_after_the_order_of_a_default_answer_names_both(self) -> None:
        self.open_second_phase()
        self.answer(envelope("clear", "", acquired(), "product-1"))
        self.environment["FAKE_BERTH_BLOCKED"] = "src/panels/a.rs"
        result = self.hook(patch_text("*** Update File: src/lib.rs", "*** Add File: src/panels/a.rs"))
        output = cast(dict[str, dict[str, str]], json.loads(result.stdout))["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn("blocked_by_overlap: held by reservation product-1. Other work also holds these files. "
                      + f"src/lib.rs: held by reservation product-1. {self.DEFAULT_ORDER} Do not retry",
                      output["permissionDecisionReason"])

    def test_a_free_file_that_gets_no_claim_beside_an_overlap_is_named(self) -> None:
        new = self.blocked_and_free_file()
        self.answer(envelope("reservation_limit_reached", "The limit is 192"))
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                before = len(self.checks())
                self.assert_overlap_notice(f"{new}: held by reservation product-1. The check of src/lib.rs was not clear: "
                                           + "reservation_limit_reached: The limit is 192. Continue")
                # One more check only. The next command asks for both files again.
                self.assertEqual(self.checks()[before:], [["src/lib.rs", new], ["src/lib.rs"]])
        self.assertEqual(self.state(), AWAITING)
        self.answer(envelope("clear", acquisition=acquired()))
        self.assert_silent()
        self.assertEqual(self.checks()[-2:], [["src/lib.rs", new], ["src/lib.rs"]])
        self.assertEqual(self.state()["kind"], "active")

    def test_the_time_limit_covers_the_check_of_the_free_files(self) -> None:
        new = self.blocked_and_free_file()
        self.environment["FAKE_BERTH_WAITS"] = "check src/lib.rs --json"
        self.assertIn("did not finish in 1 seconds", str(self.shell_hook_here(seconds=6)["systemMessage"]))
        del self.environment["FAKE_BERTH_WAITS"]
        self.assert_overlap_notice(f"{new}: held by reservation product-1. Continue")
        self.assertEqual(self.checks()[-1], ["src/lib.rs"])

    def test_a_stop_only_for_an_overlap_is_a_notice(self) -> None:
        # List 6006: with an active reservation of this worktree, cargo-berth itself says stop.
        (self.repo / "src" / "module").mkdir()
        new = "src/module/new.rs"
        _ = (self.repo / new).write_text("fn b() {}\n")
        # The board of the first command names no holder, so the path is recorded.
        _ = (self.root / "answer.json.board").write_text(json.dumps(board_envelope(populated=False)))
        self.assertEqual(self.shell_hook().stdout, "")
        told = incursion(new)
        collision = (f"COLLISION: reservation own-1 could not widen to {new} because product-1 now holds the path. "
                     + "STOP and resolve the overlap before making more changes.")
        after_write = (f"POST-WRITE INCURSION: nothing was reserved. {self.POST_WRITE}")
        widened = f"{told}\ncargo-berth added src/free.rs to reservation own-1"
        alert = f"{told}\nTARGET MISSING: reservation own-1 targets x, which no longer resolves. Run `cargo-berth retarget`."
        self.other_unit_holds(Path("/tmp/worker"))
        for text in (told, collision, after_write, widened, alert):
            with self.subTest(text=text):
                self.hook_answer(text, stop=True)
                if text != told:
                    self.forget_checked_files()
                self.assert_overlap_notice(text, f"{new}: held by /tmp/worker (branch product-worker, reservation product-1). Continue")
                self.assert_overlap_notice(text, absent=f"{new}: held by")
        (self.root / "answer.json.hook").unlink()
        self.assert_silent()
        # The holder is gone from the board: the report of cargo-berth reaches the worker, without the stop.
        self.hook_answer(told, stop=True)
        _ = (self.root / "answer.json.board").write_text(json.dumps(board_envelope(populated=False)))
        self.assert_overlap_notice(told)

    def test_the_real_cargo_berth_without_a_default_answer_stops_no_worker(self) -> None:
        # List 6006: the berth.toml of this repository has no `default_answer`.
        real = shutil.which("cargo-berth")
        if real is None:
            self.skipTest("cargo-berth is not installed on this machine")
        work = work_name.legacy_work_name(DIRECTOR, "15")
        self.environment["PATH"] = f"{Path(real).parent}{os.pathsep}{self.environment['PATH']}"
        self.environment["CARGO_BERTH_SESSION_ID"] = work
        with mock.patch.dict(os.environ, self.environment, clear=True):
            holder = make_fixture_worktree(self.main, "other-unit", "l12")

        def berth(folder: Path, *arguments: str, session: str = work) -> None:
            result = subprocess.run([real, *arguments], cwd=folder, env={**self.environment, "CARGO_BERTH_SESSION_ID": session},
                                    capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        def journal() -> list[object]:
            lines = (self.main / ".git" / "cargo-berth" / "journal.ndjson").read_text().splitlines()
            return [cast(dict[str, object], json.loads(line))["op"] for line in lines]

        berth(self.main, "init")
        self.assertNotIn("default_answer", (self.main / ".claude" / "config" / "berth.toml").read_text())
        other = "other-unit.2026-12-23.09:00:00"
        berth(holder, "claim", "--path", "file:src/lib.rs", "--path", "file:src/new.rs", "--json", session=other)
        for name in ("lib.rs", "new.rs"):
            _ = (holder / "src" / name).write_text("fn other() {}\n")
        berth(holder, "drift", session=other)
        claims = journal().count("claim")
        lib, new = self.repo / "src" / "lib.rs", self.repo / "src" / "new.rs"
        # The phase waits for its first touch.
        _ = lib.write_text("fn b() {}\n")
        self.assert_overlap_notice("src/lib.rs: held by unit other-unit (branch ")
        self.assertEqual(journal().count("claim"), claims)
        # The worktree has an active reservation. cargo-berth itself says stop for a write to a held file.
        berth(self.repo, "claim", "--path", "file:src/free.rs", "--json")
        _ = new.write_text("fn c() {}\n")
        self.assert_overlap_notice("this worktree changed. src/new.rs: held by unit other-unit (branch ",
                                   absent="src/lib.rs: held by unit other-unit")
        self.assertIn("incursion", journal())
        # A read checks the paths again. No call records an order.
        self.assert_silent()
        self.assertEqual((lib.read_text(), new.read_text()), ("fn b() {}\n", "fn c() {}\n"))
        self.assertEqual((journal().count("claim"), set(journal()) & {"answer", "widen", "sequence"}), (claims + 1, set()))
        self.assertEqual(self.berth_calls(), [])

    def test_a_holder_with_a_staff_row_has_its_staff_name(self) -> None:
        board = berth_board.Reservation("r1", "main", self.repo / "src", "refs/heads/b1", (), "active", "blocking")
        with mock.patch.dict(os.environ, self.environment, clear=True):
            name = holders.holder_name(board)
        self.assertEqual(name, "unit design-unit (branch b1, reservation r1)")

    def other_unit_holds(self, holder: Path) -> None:
        """Reservation product-1 of this holder has src/module."""
        _ = (self.root / "answer.json.board").write_text(json.dumps(board_envelope()).replace("/tmp/worker", str(holder)))

    def assert_silent(self) -> None:
        result = self.shell_hook()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")

    def assert_overlap_notice(self, text: str, *also: str, absent: str = "") -> None:
        """The worker gets this text and continues."""
        result = self.shell_hook()
        self.assertEqual(result.returncode, 0, result.stderr)
        answer = cast(dict[str, object], json.loads(result.stdout))
        self.assertEqual(answer.keys(), {"systemMessage", "hookSpecificOutput"})
        for part in (text, *also):
            self.assertIn(part, str(answer["systemMessage"]))
        if absent:
            self.assertNotIn(absent, str(answer["systemMessage"]))

    def test_a_file_name_that_is_not_utf_8_keeps_the_notice_for_a_blocked_file(self) -> None:
        # List 5974: Git prints the bytes of the file name, and the hook must read the other paths too.
        new = "src/module/new.rs"
        _ = (self.root / "answer.json.board").write_text(json.dumps(board_envelope()))
        (self.repo / "src" / "module").mkdir()
        _ = (self.repo / new).write_text("fn b() {}\n")
        _ = (self.repo / "src" / os.fsdecode(b"bad\xff.rs")).write_text("fn b() {}\n")
        self.assert_overlap_notice(new)
        # The recorded name is the same at the next command.
        _ = (self.root / "answer.json.board").write_text(json.dumps(board_envelope(populated=False)))
        self.assertEqual(self.shell_hook().stdout, "")
        calls = len(self.berth_calls())
        self.assertEqual(self.shell_hook().stdout, "")
        self.assertEqual([call["argv"] for call in self.berth_calls()][calls:], [["hook", "post-tool-use"]])

    def quiet_answer(self, *held: str) -> None:
        """The real answer without its message: a newer cargo-berth has nothing new to report. Other work protects `held`."""
        answer = cast(dict[str, object], json.loads(ENGINE_ANSWER.read_text()))
        del answer["systemMessage"]
        detail = cast(dict[str, object], answer["hookSpecificOutput"])
        del detail["additionalContext"]
        cast(dict[str, object], detail["berth"])["foreign_held_files"] = list(held)
        self.hook_reply(answer)

    def test_the_real_answer_of_cargo_berth_reaches_the_worker_as_context(self) -> None:
        answer = cast(dict[str, object], json.loads(ENGINE_ANSWER.read_text()))
        self.hook_reply(answer)
        result = self.shell_hook()
        self.assertEqual(result.returncode, 0, result.stderr)
        line = answer["systemMessage"]
        self.assertEqual(json.loads(result.stdout), {
            "systemMessage": line, "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": line}})

    def test_a_quiet_answer_checks_a_file_that_two_worktrees_hold(self) -> None:
        # List 5974: this worktree and product-1 both hold the file. The empty list of cargo-berth does not name it.
        # The check is clear when an order was recorded, and only then the notice ends.
        new = "src/module/new.rs"
        own = json.dumps(self.own_board({"stage": "active"}, "2026-12-22T09:14:06.582Z")).replace("product-1", "own-1")
        board = board_envelope()
        self.board_entries(board).extend(self.board_entries(cast(dict[str, object], json.loads(own))))
        _ = (self.root / "answer.json.board").write_text(json.dumps(board))
        self.answer(envelope("blocked_by_overlap", f"{new} is held by reservation product-1"))
        (self.repo / "src" / "module").mkdir()
        _ = (self.repo / new).write_text("fn b() {}\n")
        self.quiet_answer()
        self.assert_overlap_notice(f"{new}: {new} is held by reservation product-1. Continue")
        self.assertEqual([call["argv"] for call in self.berth_calls()],
                         [["hook", "post-tool-use"], ["board", "--json"], ["check", new, "--json"]])
        self.assertEqual(self.state(), AWAITING)
        self.answer(envelope("clear", acquisition=acquired()))
        self.assertEqual(self.shell_hook().stdout, "")

    def board_entries(self, board: dict[str, object]) -> list[object]:
        data = cast(dict[str, dict[str, dict[str, list[object]]]], board["payload"])["data"]
        return data["ready_now"]["entries"]

    def test_a_quiet_answer_keeps_the_other_checks_of_a_silent_one(self) -> None:
        self.quiet_answer()
        lib = self.repo / "src" / "lib.rs"
        _ = lib.write_text("fn b() {}\n")
        self.assert_silent_success_claims_nothing(self.released_now(), write=False)
        _ = lib.write_text("fn c() {}\n")
        self.assertEqual(self.shell_hook().stdout, "")
        self.assertEqual(self.berth_calls()[-1]["argv"], ["check", "src/lib.rs", "--json"])
        self.forget_checked_files()
        _ = self.state(AWAITING)
        self.open_second_phase()
        _ = (self.repo / "src" / "unlisted.rs").write_text("fn b() {}\n")
        before = len(self.berth_calls())
        self.assertIn("src/unlisted.rs is in no single open phase's files list", self.shell_hook().stdout)
        self.assertNotIn("check", [cast(list[str], call["argv"])[0] for call in self.berth_calls()[before:]])

    def assert_silent_stop(self, reason: str) -> None:
        """Each silent command stops the turn with this reason, and no call can claim a path."""
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                result = self.shell_hook()
                self.assertEqual(result.returncode, 0, result.stderr)
                output = cast(dict[str, object], json.loads(result.stdout))
                self.assertEqual((output["continue"], output["decision"]), (False, "block"))
                self.assertIn(reason, str(output["stopReason"]))
        self.assertEqual({cast(list[str], call["argv"])[0] for call in self.berth_calls()}, {"hook", "board"})

    def test_a_silent_success_keeps_the_stop_for_a_path_in_no_files_list(self) -> None:
        # List 5974: no other worktree has this path. Two open phases share the checkout.
        _ = (self.root / "answer.json.board").write_text(json.dumps(board_envelope()))
        self.open_second_phase()
        _ = (self.repo / "src" / "unlisted.rs").write_text("fn b() {}\n")
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        self.assert_silent_stop("src/unlisted.rs is in no single open phase's files list")
        self.assertEqual(self.state(), AWAITING)

    def test_a_silent_success_keeps_the_stop_for_a_lost_record(self) -> None:
        _ = (self.root / "answer.json.board").write_text(json.dumps(board_envelope()))
        self.map_phase_session("15")
        (phase_reservation.phase_directory(self.session_dir, "15") / phase_reservation.STATE_FILE).unlink()
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        self.assert_silent_stop("phase reservation record missing")

    def test_a_silent_success_keeps_the_stop_for_a_bound_role(self) -> None:
        # The director is no test role, so a bound process has no verified Berth owner.
        _ = (self.root / "answer.json.board").write_text(json.dumps(board_envelope()))
        self.environment[phase_reservation.BOUND_PHASE_ENVIRONMENT] = "1"
        self.environment["UNIT_RUN_DIR"] = str(self.session_dir)
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        self.assert_silent_stop("the Berth owner is not available")

    def test_a_silent_success_with_no_readable_board_keeps_the_earlier_check(self) -> None:
        # The answer of `board` has no board facts here, so each changed path goes to `cargo-berth check`, which passes.
        lib = self.repo / "src" / "lib.rs"
        decide = cast(Callable[[str], int], runpy.run_path(str(SHELL_HOOK))["decide"])
        payload = json.dumps({"tool_name": "Bash", "session_id": "codex-thread-1", "cwd": str(self.repo)})
        for bound in ("1", "0"):
            with self.subTest(bound=bound):
                _ = lib.write_text(f"fn b{bound}() {{}}\n")
                self.environment[phase_reservation.BOUND_PHASE_ENVIRONMENT] = bound
                self.environment["UNIT_RUN_DIR"] = str(self.session_dir)
                before = len(self.berth_calls())
                output = io.StringIO()
                # The fixture has no test role, so the work name of the bound role is given here.
                with mock.patch.dict(os.environ, self.environment, clear=True), contextlib.redirect_stdout(output), \
                        mock.patch.object(phase_reservation, "phase_berth_session",
                                          return_value=work_name.legacy_work_name(DIRECTOR, "15")):
                    self.assertEqual(decide(payload), 0)
                self.assertEqual(output.getvalue(), "")
                self.assertEqual([call["argv"] for call in self.berth_calls()][before:],
                                 [["hook", "post-tool-use"], ["board", "--json"], ["check", "src/lib.rs", "--json"]])
                self.forget_checked_files()
                _ = self.state(AWAITING)

    def test_a_silent_success_keeps_the_stop_for_an_unconfirmed_release(self) -> None:
        _ = (self.root / "answer.json.board").write_text(json.dumps(board_envelope()))
        self.recorder_phases()
        directory = phase_reservation.phase_directory(
            self.session_dir, phase_reservation.EDIT_WORK_PREFIX + sha256(os.fsencode(self.repo.resolve())).hexdigest())
        directory.mkdir(parents=True)
        _ = (directory / phase_reservation.STATE_FILE).write_text(json.dumps(AWAITING))
        _ = (directory / phase_reservation.RELEASED_FILE).write_text(HEAD + "\n")
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        self.assert_silent_stop("confirm the pending release before editing")

    def test_a_failed_or_unreadable_answer_keeps_the_earlier_check(self) -> None:
        self.answer(envelope("ordering_cycle", "src/lib.rs has no order"))
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        for status, output in (("1", ""), ("0", "not JSON")):
            with self.subTest(status=status, output=output):
                self.environment["FAKE_BERTH_HOOK_EXIT"] = status
                _ = (self.root / "answer.json.hook").write_text(output)
                result = self.shell_hook()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(cast(dict[str, object], json.loads(result.stdout))["decision"], "block")
                self.assertEqual([call["argv"] for call in self.berth_calls()][-3:],
                                 [["hook", "post-tool-use"], ["board", "--json"], ["check", "src/lib.rs", "--json"]])

    def test_an_answer_with_the_stop_field_skips_the_earlier_check(self) -> None:
        line = f"cargo-berth reserved src/lib.rs for this worktree (new reservation {RESERVATION})"
        self.hook_answer(line, stop=False)
        self.answer(envelope("blocked_by_overlap", "src/lib.rs is held by reservation 01a1 of run hana"))
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        result = self.shell_hook()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(cast(dict[str, object], json.loads(result.stdout))["systemMessage"], line)
        self.assertEqual([call["argv"] for call in self.berth_calls()], [["hook", "post-tool-use"]])

    def test_a_worker_pane_without_a_director_session_reaches_berth(self) -> None:
        # List 5877: the pane launch removes CLAUDE_CODE_SESSION_ID; a worker pane has only its work name.
        _ = self.environment.pop("CLAUDE_CODE_SESSION_ID")
        work = work_name.legacy_work_name(DIRECTOR, "15")
        self.environment["CARGO_BERTH_SESSION_ID"] = work
        self.hook_answer("SCOPE ACQUISITION REFUSED: src/lib.rs. STOP.", stop=True)
        result = self.shell_hook()
        self.assertEqual(result.returncode, 0, result.stderr)
        output = cast(dict[str, object], json.loads(result.stdout))
        self.assertEqual((output["continue"], output["decision"]), (False, "block"))
        self.assertEqual([call["payload_session"] for call in self.berth_calls()], [work])

    def test_a_codex_director_reaches_berth(self) -> None:
        # The pane launch gives a staff member on Codex its staff id, and no Claude session.
        _ = self.environment.pop("CLAUDE_CODE_SESSION_ID")
        self.environment["STAFF_ID"] = DIRECTOR
        self.hook_answer("cargo-berth reserved src/lib.rs for this worktree", stop=False)
        result = self.shell_hook()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("cargo-berth reserved src/lib.rs", result.stdout)
        self.assertEqual([call["payload_session"] for call in self.berth_calls()], ["codex-thread-1"])

    def test_a_worker_pane_shell_write_that_berth_allows_is_not_stopped(self) -> None:
        # List 2818: the real pane environment of a unit worker; no false stop on a clear change.
        _ = self.environment.pop("CLAUDE_CODE_SESSION_ID")
        self.environment["CARGO_BERTH_SESSION_ID"] = work_name.legacy_work_name(DIRECTOR, "15")
        self.environment["UNIT_RUN_DIR"] = str(self.session_dir)
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        for answer in ("silent", "notice"):
            with self.subTest(answer=answer):
                if answer == "notice":
                    self.hook_answer("cargo-berth reserved src/lib.rs for this worktree", stop=False)
                result = self.shell_hook()
                self.assertEqual(result.returncode, 0, result.stderr)
                output = cast(dict[str, object], json.loads(result.stdout)) if result.stdout else {}
                self.assertNotIn("continue", output)
                self.assertNotIn("decision", output)

    def test_a_shell_command_outside_a_unit_or_this_filesystem_asks_no_berth(self) -> None:
        self.assertEqual(self.shell_hook(remote=True).stdout, "")
        _ = self.environment.pop("CLAUDE_CODE_SESSION_ID")
        self.assertEqual(self.shell_hook().stdout, "")
        self.assertEqual(self.berth_calls(), [])

    def test_a_missing_engine_refuses_the_edit(self) -> None:
        git_only = self.root / "git-only"
        git_only.mkdir()
        git = shutil.which("git")
        assert git is not None
        (git_only / "git").symlink_to(git)
        self.environment["PATH"] = str(git_only)
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        output = cast(dict[str, dict[str, str]], json.loads(result.stdout))["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn("not_installed: the cargo-berth binary is not on PATH.", output["permissionDecisionReason"])

    def recorder_phases(self, *phases: str) -> None:
        records = [{"id": phase, "status": "active"} for phase in phases]
        _ = (self.session_dir / "progress_history_state.json").write_text(json.dumps({
            "owner_staff_id": self.owner_id,
            "open_phases": records}))

    def map_phase_session(self, phase: str) -> None:
        """Berth's session map names the phase's own session, as a check acquired under it leaves it."""
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir(exist_ok=True)
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({"identities": {
            work_name.legacy_work_name(DIRECTOR, phase): {"reservation_id": RESERVATION,
                                                                   "coordination_run_id": RUN}}}))

    def hold_phase(self) -> None:
        """Phase 15's own session maps to a reservation the board shows active, with the phase baseline written."""
        self.map_phase_session("15")
        self.board("active", reservation=RESERVATION)
        self.held_head = phase_reservation.commit_id(self.repo, "HEAD")
        _ = (phase_reservation.phase_directory(self.session_dir, "15") / phase_reservation.BASELINE_FILE).write_text(
            self.held_head + "\n")

    def assert_held_without_a_check(self) -> None:
        self.assertEqual([call["argv"] for call in self.berth_calls()],
                         [["board", "--reservation", RESERVATION, "--json"]])
        self.assertEqual(self.state()["active_phase_reservation"], {
            "reservation_id": RESERVATION, "coordination_run_id": RUN, "phase": "15", "phase_start_head": self.held_head})

    def test_an_edit_in_a_phase_that_holds_its_reservation_runs_no_berth_check(self) -> None:
        # The check took 77 s on 2026-10-29; Codex stops this hook at 30 s and refused the edit.
        self.hold_phase()
        self.answer(envelope("timed_out", "cargo-berth check did not answer"))
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assert_held_without_a_check()

    def test_a_live_reservation_checks_a_file_outside_its_exact_claim(self) -> None:
        self.environment["HOME"] = str(self.root)
        self.hold_phase()
        self.answer(envelope("blocked", "a peer holds src/new.rs"))
        result = self.hook(patch_text("*** Add File: src/new.rs"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("a peer holds src/new.rs", result.stdout)
        self.assertEqual([call["argv"] for call in self.berth_calls()], [
            ["board", "--reservation", RESERVATION, "--json"], ["check", "src/new.rs", "--json"],
        ])
        self.assertEqual(self.berth_calls()[-1]["session"], work_name.legacy_work_name(DIRECTOR, "15"))

    def test_a_claim_for_a_phase_that_holds_its_reservation_runs_no_berth_check(self) -> None:
        self.hold_phase()
        _ = (phase_reservation.phase_directory(self.session_dir, "15") / phase_reservation.FILES_FILE).write_text(
            "src/lib.rs\n")
        self.answer(envelope("timed_out", "cargo-berth check did not answer"))
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.environment, clear=True), contextlib.redirect_stdout(output):
            code = phase_reservation.main(["claim", "--session-dir", str(self.session_dir), "--phase", "15",
                                           "--repo", str(self.repo)])
        self.assertEqual(code, 0)
        self.assertIn(f"Active, reservation {RESERVATION}", output.getvalue())
        self.assert_held_without_a_check()

    def test_a_check_waits_ninety_seconds_for_berth(self) -> None:
        self.recorder_phases("15")
        phase = phase_reservation.open_phases(self.session_dir)[0]
        timeouts: list[object] = []
        run = subprocess.run

        def stop_berth(argv: list[str], **options: object) -> object:
            if argv[0] != "cargo-berth":
                return run(argv, **options)  # pyright: ignore[reportCallIssue, reportArgumentType, reportUnknownVariableType]
            timeouts.append(options["timeout"])
            raise subprocess.TimeoutExpired(argv, 90)

        with mock.patch.object(subprocess, "run", side_effect=stop_berth):
            answer = phase_reservation.phase_check(self.repo, ["src/lib.rs"], DIRECTOR, phase)
        self.assertEqual((answer.status, timeouts), ("timed_out", [90]))

    def assert_named_adhoc_claim(self) -> None:
        directory, = (self.session_dir / phase_reservation.PHASES_DIR).glob(phase_reservation.EDIT_WORK_PREFIX + "*")
        name = work_name.read_work_name(directory)
        self.assertTrue(name.startswith("design-unit."))
        self.assertTrue(work_name.has_start_time(name))
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)
        head = phase_reservation.commit_id(self.repo, "HEAD")
        self.assertEqual(self.berth_calls(), [
            {"argv": ["claim", "--target", "main", "--head", head, "--path", "file:src/lib.rs", "--json"],
             "cwd": str(self.repo), "session": name},
            {"argv": ["check", "--path", "file:src/lib.rs", "--json"],
             "cwd": str(self.repo), "session": name},
        ])

    def test_a_recorder_phase_never_enrolled_checks_under_named_adhoc_work(self) -> None:
        # FinalGate's `final` phase starts with no reservation: no state file and no berth mapping.
        self.recorder_phases("final")
        directory = phase_reservation.phase_directory(self.session_dir, "final")
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assert_named_adhoc_claim()
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
        # Once berth maps the phase's own session, the missing state file is a lost record.
        self.map_phase_session("final")
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertTrue(result.stdout, "the ad hoc claim cannot mask the lost record")
        output = cast(dict[str, dict[str, str]], json.loads(result.stdout))["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn(phase_reservation.repair_command(self.session_dir, "final", self.repo),
                      output["permissionDecisionReason"])
        self.assert_named_adhoc_claim()

    def test_an_unreadable_recorder_state_checks_the_held_phases_without_a_traceback(self) -> None:
        state = self.session_dir / "progress_history_state.json"
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.repo) + "\n")
        for content in ("not JSON", "[1]", "\udcff"):
            with self.subTest(content=content):
                _ = state.write_bytes(content.encode("utf-8", "surrogateescape"))
                result = self.hook(patch_text("*** Update File: src/lib.rs"))
                self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.berth_calls()[-1]["session"], work_name.legacy_work_name(DIRECTOR, "15"))
                self.assertEqual(self.state()["kind"], "active")

    def test_a_checkpoint_released_phase_does_not_own_edits_during_plan_review(self) -> None:
        self.open_second_phase()
        self.recorder_phases("15", "16")
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        _ = phase_reservation.record_active(directory, phase_reservation.Acquisition(RESERVATION, RUN, HEAD))
        phase_reservation.committed(directory, HEAD)
        self.assertTrue(phase_reservation.clear(directory, HEAD))
        # Phase 16 alone owns both the released phase's old file and an unlisted new file.
        result = self.hook(patch_text("*** Update File: src/lib.rs", "*** Add File: docs/new.md"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual([call["session"] for call in self.berth_calls()], [work_name.legacy_work_name(DIRECTOR, "16")])
        self.assertEqual(self.state(phase="16")["kind"], "active")
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_reading_open_phases_starts_no_process(self) -> None:
        self.recorder_phases("15")
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("process started")):
            phases = phase_reservation.open_phases(self.session_dir)
        self.assertEqual([phase.phase for phase in phases], ["15"])

    def test_a_lone_open_phase_owns_paths_once_listed_by_finished_phases(self) -> None:
        self.open_second_phase()
        directory = phase_reservation.phase_directory(self.session_dir, "16")
        (directory / phase_reservation.STATE_FILE).unlink()
        _ = (directory / phase_reservation.FILES_FILE).write_text("src/other.rs\n")
        self.recorder_phases("15")
        result = self.hook(patch_text("*** Add File: src/other.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual([call["session"] for call in self.berth_calls()], [work_name.legacy_work_name(DIRECTOR, "15")])
        self.assertEqual(self.state()["kind"], "active")
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_between_phases_a_finished_directory_is_not_a_lost_record(self) -> None:
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        (directory / phase_reservation.STATE_FILE).unlink()
        self.recorder_phases()
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assert_named_adhoc_claim()
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_a_lone_open_phase_with_a_lost_record_owns_unlisted_paths(self) -> None:
        self.open_second_phase()
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        (directory / phase_reservation.STATE_FILE).unlink()
        finished = phase_reservation.phase_directory(self.session_dir, "16")
        (finished / phase_reservation.STATE_FILE).unlink()
        self.recorder_phases("15")
        self.map_phase_session("15")
        result = self.hook(patch_text("*** Add File: src/other.rs"))
        self.assertTrue(result.stdout, "the lost record must refuse the edit")
        output = cast(dict[str, dict[str, str]], json.loads(result.stdout))["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn(phase_reservation.repair_command(self.session_dir, "15", self.repo),
                      output["permissionDecisionReason"])
        self.assertNotIn("--phase 16", output["permissionDecisionReason"])
        self.assertEqual(self.berth_calls(), [])

    def test_a_mapping_of_another_folder_is_no_lost_record_here(self) -> None:
        # List 6018: each edit in a new folder was refused, and the printed repair took the reservation of the old one.
        self.recorder_phases("15")
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        (directory / phase_reservation.STATE_FILE).unlink()
        name = "design-unit.2026-12-04.00:33:25"
        _ = (directory / work_name.WORK_NAME_FILE).write_text(name + "\n")
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir()
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({"identities": {
            name: {"reservation_id": RESERVATION, "coordination_run_id": RUN}}}))
        journal = ledger / phase_reservation.JOURNAL_FILE
        for folder, refused in ((self.repo, True), (self.root / "other folder", False)):
            with self.subTest(folder=folder.name):
                _ = journal.write_text(json.dumps({"op": "claim", "reservation_id": RESERVATION,
                                                   "worktree_root": str(folder)}) + "\n")
                result = self.hook(patch_text("*** Update File: src/lib.rs"))
                self.assertEqual(("phase reservation record missing" in result.stdout, result.returncode),
                                 (refused, 0), result.stderr)
        self.assert_named_adhoc_claim()
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_a_waiting_phase_with_the_mapping_of_another_folder_takes_no_edit_here(self) -> None:
        # List 6018: berth refuses the work name of the phase here, and a path that the old reservation covers was recorded on it.
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        name = "design-unit.2026-12-04.00:33:25"
        _ = (directory / work_name.WORK_NAME_FILE).write_text(name + "\n")
        _ = (directory / phase_reservation.BASELINE_FILE).write_text(HEAD + "\n")
        self.board("active", reservation=RESERVATION)
        ledger = self.main / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir()
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({"identities": {
            name: {"reservation_id": RESERVATION, "coordination_run_id": RUN}}}))
        _ = (ledger / phase_reservation.JOURNAL_FILE).write_text(json.dumps({
            "op": "claim", "reservation_id": RESERVATION, "worktree_root": str(self.root / "other folder")}) + "\n")
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assert_named_adhoc_claim()
        self.assertEqual(phase_reservation.read_state(directory), AWAITING)

    def test_a_missing_phase_record_refuses_with_the_ledger_repair_command(self) -> None:
        for sibling_open in (False, True):
            with self.subTest(sibling_open=sibling_open):
                _ = self.state(AWAITING)
                if sibling_open:
                    self.open_second_phase()
                self.recorder_phases(*(["15", "16"] if sibling_open else ["15"]))
                self.map_phase_session("15")
                directory = phase_reservation.phase_directory(self.session_dir, "15")
                (directory / phase_reservation.STATE_FILE).unlink()
                result = self.hook(patch_text("*** Update File: src/lib.rs"))
                output = cast(dict[str, dict[str, str]], json.loads(result.stdout))["hookSpecificOutput"]
                self.assertEqual(output["permissionDecision"], "deny")
                command = shlex.join(["python3", str(Path(__file__).resolve().parents[1] / "direct" / "phase_reservation.py"), "repair",
                                      "--session-dir", str(self.session_dir), "--phase", "15",
                                      "--repo", str(self.repo)])
                self.assertIn(command, output["permissionDecisionReason"])
                self.assertEqual(self.berth_calls(), [])
                self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_a_completed_phases_files_do_not_block_an_explicit_live_owner(self) -> None:
        self.open_second_phase()
        self.recorder_phases("15")
        directory = phase_reservation.phase_directory(self.session_dir, "16")
        (directory / phase_reservation.STATE_FILE).unlink()
        _ = (directory / phase_reservation.FILES_FILE).write_text("src/lib.rs\n")
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.state()["kind"], "active")

    def test_patch_paths_names_every_written_deleted_and_moved_path_once(self) -> None:
        patch = patch_text("*** Update File: a.rs", "*** Move to: b.rs", "*** Delete File: c.rs",
                           "*** Add File: a.rs", "*** Update File: d.rs")
        self.assertEqual(phase_reservation.patch_paths(patch), ["a.rs", "b.rs", "c.rs", "d.rs"])

    def test_two_open_phases_each_record_active_from_the_paths_their_files_list_owns(self) -> None:
        self.open_second_phase()
        reservation_16 = "01a13f9c-0000-7000-8000-000000000016"
        self.answer(envelope("clear", acquisition=acquired(reservation_16)))
        result = self.hook(patch_text("*** Add File: src/panels/info.rs", "*** Update File: docs/panels.md"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual([call["argv"] for call in self.berth_calls()],
                         [["check", "src/panels/info.rs", "docs/panels.md", "--json"]])
        self.assertEqual(self.state(), AWAITING)
        self.assertEqual(cast(dict[str, str], self.state(phase="16")["active_phase_reservation"]),
                         {"reservation_id": reservation_16, "coordination_run_id": RUN, "phase": "16",
                          "phase_start_head": HEAD})
        result = self.hook(patch_text("*** Update File: src/lib.rs", "*** Update File: src/panels/info.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual([call["argv"] for call in self.berth_calls()[1:]],
                         [["check", "src/lib.rs", "--json"], ["check", "src/panels/info.rs", "--json"]])
        self.assertEqual(cast(dict[str, str], self.state()["active_phase_reservation"])["phase"], "15")

    def test_same_path_in_two_worktrees_checks_only_that_worktrees_phase(self) -> None:
        self.open_second_phase()
        other = self.make_phase_worktree("16")
        self.claim_phase_worktree("15", self.repo)
        self.claim_phase_worktree("16", other)
        directory = phase_reservation.phase_directory(self.session_dir, "16")
        _ = (directory / phase_reservation.FILES_FILE).write_text("src/lib.rs\n")
        untouched = (directory / phase_reservation.STATE_FILE).read_bytes()

        first = self.hook(patch_text("*** Update File: src/lib.rs"), cwd=self.repo)

        self.assertEqual((first.returncode, first.stdout), (0, ""), first.stderr)
        self.assertEqual(cast(dict[str, str], self.state()["active_phase_reservation"])["phase"], "15")
        self.assertEqual((directory / phase_reservation.STATE_FILE).read_bytes(), untouched)
        first_state = self.state()
        reservation_16 = "01a13f9c-0000-7000-8000-000000000016"
        self.answer(envelope("clear", acquisition=acquired(reservation_16)))

        second = self.hook(patch_text("*** Update File: src/lib.rs"), cwd=other)

        self.assertEqual((second.returncode, second.stdout), (0, ""), second.stderr)
        self.assertEqual(self.state(), first_state)
        self.assertEqual(cast(dict[str, str], self.state(phase="16")["active_phase_reservation"]),
                         {"reservation_id": reservation_16, "coordination_run_id": RUN, "phase": "16",
                          "phase_start_head": HEAD})
        self.assertEqual(self.berth_calls(), [
            {"argv": ["check", "src/lib.rs", "--json"], "cwd": str(self.repo), "session": work_name.legacy_work_name(DIRECTOR, "15")},
            {"argv": ["check", "src/lib.rs", "--json"], "cwd": str(other), "session": work_name.legacy_work_name(DIRECTOR, "16")},
        ])

    def test_first_touch_checks_under_the_phase_lock(self) -> None:
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        lock_path = directory / (phase_reservation.BASELINE_FILE + ".lock")
        check = phase_reservation.check

        def check_locked(root: Path, paths: list[str], session: str) -> phase_reservation.CheckAnswer:
            with lock_path.open("a") as contender, self.assertRaises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return check(root, paths, session)

        decide = cast(Callable[[str], int], runpy.run_path(str(HOOK))["decide"])
        payload = json.dumps({"tool_name": "apply_patch", "cwd": str(self.repo), "tool_input": {
            "command": patch_text("*** Update File: src/lib.rs")}})
        with mock.patch.dict(os.environ, self.environment, clear=True), mock.patch.object(phase_reservation, "check", check_locked):
            self.assertEqual(decide(payload), 0)
        self.assertEqual(self.state()["kind"], phase_reservation.ACTIVE)

    def test_first_touch_refuses_a_checkout_that_moves_after_attribution(self) -> None:
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        other = self.make_phase_worktree("15")
        attribute = phase_reservation.attribute

        def move_after_attribution(phases: list[phase_reservation.OpenPhase], paths: list[str], root: Path
                                   ) -> phase_reservation.Attribution | phase_reservation.NoOpenPhaseHere:
            attributed = attribute(phases, paths, root)
            _ = (directory / phase_reservation.WORKTREE_FILE).write_text(f"{other}\n")
            return attributed

        decide = cast(Callable[[str], int], runpy.run_path(str(HOOK))["decide"])
        payload = json.dumps({"tool_name": "apply_patch", "cwd": str(self.repo), "tool_input": {
            "command": patch_text("*** Update File: src/lib.rs")}})
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.environment, clear=True), contextlib.redirect_stdout(output), \
                mock.patch.object(phase_reservation, "attribute", side_effect=move_after_attribution):
            self.assertEqual(decide(payload), 0)
        self.assertIn(f"Phase 15 now uses {other}.", output.getvalue())
        self.assertEqual(self.berth_calls(), [])
        self.assertEqual(self.state(), AWAITING)

    def test_edit_outside_all_claimed_phase_worktrees_checks_under_named_adhoc_work(self) -> None:
        other = self.make_phase_worktree("15")
        self.claim_phase_worktree("15", other)
        directory = phase_reservation.phase_directory(self.session_dir, "15")
        before = {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}

        result = self.hook(patch_text("*** Update File: src/lib.rs"), cwd=self.repo)

        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assert_named_adhoc_claim()
        self.assertEqual({path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}, before)

    def test_record_active_outside_the_phases_worktree_keeps_its_state(self) -> None:
        other = self.make_phase_worktree("15")
        self.claim_phase_worktree("15", other)
        _ = (self.repo / "src/lib.rs").write_text("fn changed() {}\n")

        code, output = self.backstop()

        self.assertEqual(code, 0, output)
        self.assertEqual(self.berth_calls(), [])
        self.assertEqual(self.state(), AWAITING)

    def test_with_two_open_phases_a_path_neither_files_list_owns_is_refused(self) -> None:
        self.open_second_phase()
        result = self.hook(patch_text("*** Update File: src/lib.rs", "*** Add File: src/other.rs"))
        output = cast(dict[str, dict[str, str]], json.loads(result.stdout))["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn("src/other.rs is in no single open phase's files list (open phases: 15, 16)",
                      output["permissionDecisionReason"])
        self.assertEqual((self.berth_calls(), self.state()), ([], AWAITING))

    def test_a_session_from_before_phase_directories_moves_its_files_into_its_phase(self) -> None:
        shutil.rmtree(self.session_dir / phase_reservation.PHASES_DIR)
        phase = phase_reservation.phase_directory(self.session_dir, "15")
        phase.mkdir(parents=True)
        _ = (phase / work_name.WORK_NAME_FILE).write_text(work_name.legacy_work_name(DIRECTOR, "15"))
        _ = (self.session_dir / phase_reservation.STATE_FILE).write_text(json.dumps(AWAITING))
        _ = (self.session_dir / phase_reservation.BASELINE_FILE).write_text(HEAD + "\n")
        _ = (self.session_dir / phase_reservation.BASELINE_STATUS_FILE).write_text("")
        result = self.hook(patch_text("*** Update File: src/lib.rs"))
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(cast(dict[str, str], self.state()["active_phase_reservation"])["reservation_id"], RESERVATION)
        self.assertEqual(sorted(path.name for path in phase.iterdir()),
                         [work_name.WORK_NAME_FILE, phase_reservation.STATE_FILE, phase_reservation.BASELINE_FILE,
                          phase_reservation.BASELINE_FILE + ".lock", phase_reservation.BASELINE_STATUS_FILE])
        self.assertEqual(sorted(path.name for path in self.session_dir.iterdir()), [phase_reservation.PHASES_DIR, "progress_history_state.json"])

    def backstop(self, phase: str = "15") -> tuple[int, str]:
        _ = (phase_reservation.phase_directory(self.session_dir, phase) / phase_reservation.BASELINE_FILE).write_text(
            subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"], check=True,
                           capture_output=True, text=True).stdout)
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.environment, clear=True), contextlib.redirect_stdout(output):
            code = phase_reservation.main(["record-active", "--session-dir", str(self.session_dir),
                                           "--phase", phase, "--repo", str(self.repo)])
        return code, output.getvalue()

    def test_the_backstop_records_active_from_every_change_since_the_baseline(self) -> None:
        code, unchanged = self.backstop()
        self.assertEqual(code, 0)
        self.assertIn("still awaiting first touch", unchanged)
        self.assertEqual(self.berth_calls(), [])
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        _ = (self.repo / "src" / "added.rs").write_text("fn c() {}\n")
        code, written = self.backstop()
        self.assertEqual(code, 0)
        self.assertIn(f"Active, reservation {RESERVATION}", written)
        # List 5687: only a hook turns off the network read.
        self.assertEqual(self.berth_calls(), [{"argv": ["check", "src/lib.rs", "src/added.rs", "--json"], "remote_read": True,
                                               "cwd": str(self.repo), "session": work_name.legacy_work_name(DIRECTOR, "15")}])
        self.assertEqual(cast(dict[str, str], self.state()["active_phase_reservation"])["phase"], "15")

    def test_the_backstop_checks_only_the_paths_its_phase_owns(self) -> None:
        self.open_second_phase()
        (self.repo / "src" / "panels").mkdir()
        _ = (self.repo / "src" / "panels" / "info.rs").write_text("fn p() {}\n")
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        code, written = self.backstop(phase="16")
        self.assertEqual(code, 0)
        self.assertIn(f"Active, reservation {RESERVATION}", written)
        self.assertEqual([call["argv"] for call in self.berth_calls()], [["check", "src/panels/info.rs", "--json"]])
        self.assertEqual((self.state(), self.state(phase="16")["kind"]), (AWAITING, "active"))

    def test_the_backstop_leaves_every_other_state_alone(self) -> None:
        unenrolled: dict[str, object] = {"kind": "repository_not_enrolled", "phase": "15"}
        _ = self.state(unenrolled)
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        code, output = self.backstop()
        self.assertEqual((code, self.state(), self.berth_calls()), (0, unenrolled, []))
        self.assertIn("repository_not_enrolled; nothing to record", output)

    def board(self, status: str, *, reservation: str = EARLIER) -> None:
        _ = (self.root / "answer.json.board").write_text(json.dumps(
            {"verb": "board", "status": "board_ready", "payload": {"kind": "reservation", "data": {
                "reservation_id": reservation, "lifecycle": {"status": status},
                "race_extent": {"status": "editing", "scopes": [{"kind": "file", "path": "src/lib.rs"}]}}}}))

    def test_the_backstop_keeps_an_active_record_whose_reservation_is_live(self) -> None:
        _ = self.state(ACTIVE_EARLIER)
        self.board("active")
        code, output = self.backstop()
        self.assertEqual((code, self.state()), (0, ACTIVE_EARLIER))
        self.assertIn(f"reservation {EARLIER} is active on the board", output)
        self.assertEqual([call["argv"] for call in self.berth_calls()],
                         [["board", "--reservation", EARLIER, "--json"]])

    def test_the_backstop_moves_a_released_reservation_to_the_phases_live_one(self) -> None:
        _ = self.state(ACTIVE_EARLIER)
        self.board("released")
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        code, output = self.backstop()
        self.assertEqual(code, 0)
        self.assertIn(f"Active, reservation {RESERVATION}; reservation {EARLIER} is released on the board", output)
        self.assertEqual(cast(dict[str, str], self.state()["active_phase_reservation"])["reservation_id"], RESERVATION)
        self.assertEqual(self.berth_calls()[1]["argv"], ["check", "src/lib.rs", "--json"])

    def test_the_backstop_fails_when_no_live_reservation_replaces_a_released_one(self) -> None:
        _ = self.state(ACTIVE_EARLIER)
        self.board("released")
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            code, _ = self.backstop()
        self.assertEqual((code, self.state()), (1, ACTIVE_EARLIER))
        self.assertIn(f"reservation {EARLIER} is released on the board, and nothing of this phase changed",
                      errors.getvalue())

    def test_the_backstop_names_the_order_of_a_default_answer_one_time(self) -> None:
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        self.answer(envelope("clear", "", acquired(), "product-1"))
        code, output = self.backstop()
        self.assertEqual(code, 0)
        self.assertEqual(output.splitlines(), [
            "phase reservation: Other work also holds these files. src/lib.rs: held by reservation product-1. "
            + f"{self.DEFAULT_ORDER} Continue your work. Decide the order if this is wrong. "
            + "Use `cargo-berth claim --reservation`, with `--replace` for an order after a holder.",
            f"phase reservation: Active, reservation {RESERVATION}"])
        _ = self.state(AWAITING)
        self.answer(envelope("clear", acquisition=acquired()))
        self.assertEqual(self.backstop(), (0, f"phase reservation: Active, reservation {RESERVATION}\n"))

    def test_the_backstop_fails_on_a_refused_check(self) -> None:
        self.answer(envelope("blocked_by_overlap", "held elsewhere"))
        _ = (self.repo / "src" / "lib.rs").write_text("fn b() {}\n")
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            code, _ = self.backstop()
        self.assertEqual(code, 1)
        self.assertIn("answered blocked_by_overlap: held elsewhere", errors.getvalue())
        self.assertEqual(self.state(), AWAITING)


if __name__ == "__main__":
    _ = unittest.main()
