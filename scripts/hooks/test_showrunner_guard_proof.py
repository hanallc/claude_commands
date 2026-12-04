"""Prove the guard with linked accounts and private production state."""
from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import unittest
from collections.abc import Mapping
from contextlib import AbstractContextManager, redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from subprocess import CompletedProcess
from time import perf_counter
from typing import cast, override
from unittest.mock import patch

from scripts.accounts.accounts import ALWAYS_LINKED, SHARED, NamedAccount
from scripts.agents import remote
from scripts.herdr import herdr
from scripts.hooks.codex_hooks import HOOKS, SHOWRUNNER_GUARD, SHOWRUNNER_GUARD_POST
from scripts.hooks.test_codex_hooks import STUB
from scripts.hooks.test_showrunner_guard import (
    AGENT_REASON,
    CLAUDE_COMMANDS,
    CLAUDE_MATCHER,
    CODEX_COMMANDS,
    CODEX_MATCHER,
    ROOT,
    GuardReadinessFixture,
    guard_group,
    json_object,
)
from scripts.lib import build_folders
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import (
    add_showrunner, production_admission, production_doc, promote_showrunner,
    showrunners, staff, unit_lookup,
)
from scripts.production import production_lifecycle
from scripts.production.merge_checkpoint_test_support import DELIVERS, STARTED, TRIAL, MergeCheckpointFixture
from scripts.production.production_names import MOVE_RECORD
from scripts.production.staff_test_support import fixture_member
from scripts.production.test_production_doc import enrolled_document
from scripts.style import add_style, rules
from scripts.worktree import worktrees


RUN_FRONT = """
import runpy
import sys
from concurrent.futures import Future
from unittest.mock import patch

path, event, fault, *args = sys.argv[1:]
sys.argv = [path, *args]

if args:
    from scripts.hooks import hook_dispatch
    spec = hook_dispatch.SHOWRUNNER_GUARD if event == "PreToolUse" else hook_dispatch.SHOWRUNNER_GUARD_POST
    hook_dispatch.EVENTS[args[0]] = tuple(item for item in hook_dispatch.EVENTS[args[0]] if item == spec)
    run_front = hook_dispatch.main
else:
    def run_front():
        runpy.run_path(path, run_name="__main__")

if not fault:
    run_front()
elif fault == "mac":
    from scripts.hooks import showrunner_guard_writes
    with patch.object(sys, "platform", "darwin"):
        run_front()
elif event == "PreToolUse":
    effects = {"timeout": TimeoutError(), "error": RuntimeError("fixture policy error")}
    with patch.object(Future, "result", side_effect=effects.get(fault), return_value={}):
        run_front()
else:
    from scripts.hooks import showrunner_guard_writes
    effects = {"timeout": TimeoutError(), "error": RuntimeError("fixture report error")}
    with patch.object(showrunner_guard_writes, "_checkouts", side_effect=effects.get(fault), return_value=None):
        run_front()
"""

RUN_LINKED_EDITS = """
import importlib
import io
import json
import os
from pathlib import Path
import sys

from scripts.lib.fork_test_support import forked_main

source, path, timeout = sys.argv[1:]
front = compile(source, "<guard proof front>", "exec")
arguments = ["-c", path, "PreToolUse", "", "pre_tool_use"]
environment = os.environ.copy()
folder = Path.cwd()
importlib.import_module("scripts.hooks.hook_dispatch")
importlib.import_module("scripts.hooks.showrunner_guard")
importlib.import_module("scripts.production.production_doc")

def run_case():
    sys.stdin = io.StringIO(payload)
    exec(front, {"__name__": "__main__"})

results = []
for case in json.load(sys.stdin)["edits"]:
    payload = json.dumps(case)
    result = forked_main(run_case, arguments, environment, folder, timeout=float(timeout))
    results.append([result.returncode, result.stdout, result.stderr])
print(json.dumps(results))
"""

CODEX_TOOLS = ("Bash", "apply_patch")
OTHER_CLAUDE = guard_group("", CLAUDE_COMMANDS["PreToolUse"].replace("pre_tool_use", "stop"))
OTHER_CODEX = guard_group("Bash", "fixture-other-hook")


class LinkedGuardProofTests(GuardReadinessFixture):
    account: Path = Path()
    integration: Path = Path()
    owner_doc: Path = Path()
    state: Path = Path()
    proof: Path = Path()
    revision: str = ""
    before_guard: str = ""

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.commit_fixture_main()
        self.link_script_dependencies()
        _ = self.git("config", "user.name", "Fixture")
        _ = self.git("config", "user.email", "fixture@example.invalid")
        self.state = self.home / ".local/state/showrunner"
        self.proof = self.state / "guard-ready.json"
        (self.state / self.owner_notes.name).mkdir(parents=True)
        self.account = self.home / ".claude2"
        self.account.mkdir()
        configuration = self.main / "config"
        _ = (configuration / "user_zone.conf").write_text("zone=UTC\n", encoding="utf-8")
        staff_config = configuration / "staff.conf"
        _ = staff_config.write_bytes((ROOT / "config/staff.conf").read_bytes())
        _ = write_config_fixture(self.main / "config/user_zone.conf")
        self.environment.update({
            "CLAUDE_CONFIG_DIR": str(self.account),
            "SHOWRUNNER_STATE_DIR": str(self.state),
            "PYTHONPATH": str(self.main),
            "STAFF_CONFIG": str(staff_config),
        })
        self.owner_doc = self.main / "owner-production-live.md"
        self.integration = self.make_document(self.owner_doc, "integration", "owner-LOG.md")
        with self.owner_doc.open("a") as doc:
            _ = doc.write(f"- **Proposals:** `{self.root / 'proposals'}`\n> **Status: PRODUCTION — planned.**\n")

        settings = self.main / "settings.json"
        _ = settings.write_text(json.dumps({"hooks": {"Stop": [OTHER_CLAUDE]}}))
        for name in SHARED:
            target = self.main / name
            if name in ALWAYS_LINKED:
                target.mkdir(exist_ok=True)
            elif not target.exists():
                target.touch()
            (self.account / name).symlink_to(target)
        (self.main / "state").mkdir()
        dispatcher = self.main / "scripts/hooks/hook_dispatch.py"
        source = dispatcher.read_text()
        before = source.replace("    SHOWRUNNER_GUARD,\n", "").replace("    SHOWRUNNER_GUARD_POST,\n", "")
        _ = dispatcher.write_text(before)
        _ = self.git("add", "--", settings.name, "scripts/hooks/hook_dispatch.py")
        _ = self.git("commit", "-m", "Save the fixture settings without the guard")
        self.before_guard = self.git("rev-parse", "HEAD")
        _ = settings.write_text(json.dumps({"hooks": {
            "Stop": [OTHER_CLAUDE],
            **{event: [guard_group(CLAUDE_MATCHER, command)] for event, command in CLAUDE_COMMANDS.items()},
        }}))
        _ = dispatcher.write_text(source)
        _ = self.git("add", "--", "settings.json", "scripts/hooks/hook_dispatch.py")
        _ = self.git("commit", "-m", "Register the fixture guard")
        self.revision = self.git("rev-parse", "HEAD")
        _ = (self.codex_home / "hooks.json").write_text(json.dumps({"hooks": {
            guard.event: [guard_group(guard.matcher, guard.command), OTHER_CODEX]
            for guard in (SHOWRUNNER_GUARD, SHOWRUNNER_GUARD_POST)
        }}))
        self.prepare_app_server(STUB)
        self.trust_registrations((self.codex_home,))

    def link_script_dependencies(self) -> None:
        # Python loads all scripts from one checkout.
        for folder in ("scripts", "scripts/hooks", "scripts/lib"):
            for source in (ROOT / folder).iterdir():
                target = self.main / folder / source.name
                if not target.exists() and source.name != "__pycache__":
                    target.symlink_to(source)

    def make_document(self, doc: Path, branch: str, log: str) -> Path:
        checkout = self.root / branch
        _ = self.git("worktree", "add", "-qb", branch, str(checkout))
        enrolled_document(doc, checkout)
        with (self.main / ".git/info/exclude").open("a") as stream:
            _ = stream.write(f"\n/{doc.name}\n/{log}\n")
        return checkout

    def hook(self, client: str, tool: str, inputs: Mapping[str, object], *, cwd: Path | None = None,
             session: str = "", call: str = "", post: bool = False, fault: str = "") -> CompletedProcess[str]:
        event = "PostToolUse" if post else "PreToolUse"
        prefix = "post" if post else "pre"
        hooks = self.main / "scripts/hooks"
        path = hooks / ("hook_dispatch.py" if client == "Claude" else f"{prefix}-tool-use-showrunner-guard-codex.py")
        args = [f"{prefix}_tool_use"] if client == "Claude" else []
        return self.run_fixture(["-c", RUN_FRONT, str(path), event, fault, *args],
                                self.hook_payload(event, tool, inputs, cwd=cwd, session=session, call=call))

    def hook_payload(self, event: str, tool: str, inputs: Mapping[str, object], *, cwd: Path | None = None,
                     session: str = "", call: str = "") -> dict[str, object]:
        transcript = self.account / self.transcript.relative_to(self.main)
        return {
            "session_id": session or self.session_id, "tool_use_id": call,
            "cwd": str(cwd or self.integration), "transcript_path": str(transcript),
            "tool_name": tool, "tool_input": inputs, "hook_event_name": event,
        }

    def linked_edits(self, paths: tuple[Path, ...]) -> list[CompletedProcess[str]]:
        dispatcher = self.main / "scripts/hooks/hook_dispatch.py"
        edits = [self.hook_payload("PreToolUse", "Edit", {"file_path": str(path)}) for path in paths]
        arguments = ["-c", RUN_LINKED_EDITS, RUN_FRONT, str(dispatcher), str(TEST_HANG_GUARD_SECS)]
        run = self.run_fixture(arguments, {"edits": edits})
        self.assertEqual(run.returncode, 0, run.stderr)
        results = cast(list[tuple[int, str, str]], json.loads(run.stdout))
        return [CompletedProcess(arguments, code, output, errors) for code, output, errors in results]

    def record_fixture_ready(self) -> None:
        result = self.run_fixture([str(self.main / "scripts/hooks/showrunner_guard.py"), "record-ready"])
        self.assertEqual(result.returncode, 0, result.stderr)
        proof = json_object(cast(object, json.loads(self.proof.read_text())))
        self.assertEqual(proof["revision"], self.revision)
        self.assertCountEqual(cast(list[object], proof["claude"]), [
            {"settings": str(folder / "settings.json"), "event": event, "matcher": CLAUDE_MATCHER, "command": command}
            for folder in (self.main, self.account) for event, command in CLAUDE_COMMANDS.items()
        ])
        self.assertCountEqual(cast(list[object], proof["codex"]), [
            {"codex_home": str(self.codex_home), "event": event, "tool": tool,
             "matcher": CODEX_MATCHER, "command": command}
            for event, command in CODEX_COMMANDS.items() for tool in CODEX_TOOLS
        ])

    def test_linked_account_permits_each_owned_file_and_saves_project_memory(self) -> None:
        session = self.session_id
        team = self.account / "teams/team-one"
        team.mkdir()
        _ = (team / "config.json").write_text(json.dumps({"leadSessionId": session}))
        project = self.account / self.project.relative_to(self.main)
        memory = project / "memory/new.md"
        memory.parent.mkdir()
        self.assertFalse(memory.exists())
        self.assert_allow(self.hook("Claude", "Write", {"file_path": str(memory)}))
        _ = memory.write_text("First memory.\n")
        paths = (
            self.owner_doc, self.main / "owner-LOG.md", self.owner_notes / "note.md", memory,
            self.account / "plans/fixture-plan.md", self.account / "todos" / f"{session}.json",
            self.account / "tasks" / session / "1.json", team / "config.json",
            project / self.transcript.name, project / session / "tool-results/result.txt",
            self.account / "sessions" / f"{session}.json", self.main / "state" / session / "state.json",
            self.account / "history.jsonl", self.account / "file-history" / session / "edit",
            self.account / "session-env" / session / "env", self.account / "shell-snapshots/snapshot.sh",
            self.account / "paste-cache/paste.txt", self.account / "uploads/file.txt",
            self.main / "settings.local.json", self.integration / ".claude/settings.local.json",
        )
        for path, result in zip(paths, self.linked_edits(paths), strict=True):
            with self.subTest(path=path):
                self.assert_allow(result)
        _ = memory.write_text("Updated memory.\n")
        self.assertEqual((self.project / "memory/new.md").read_text(), "Updated memory.\n")

    def test_registered_fronts_allow_outside_and_unenrolled_calls(self) -> None:
        protected = self.main / "scripts/guard-target.py"
        _ = protected.write_text("fixture\n")
        alias = self.outside / "linked-note.py"
        alias.symlink_to(protected)
        foreign_state = self.main / "state" / self.other_session / "state.json"
        forbidden = tuple(self.main / folder / "new.md"
                          for folder in ("commands", "config", "hooks", "agents", "skills", "plugins"))
        for client in ("Claude", "Codex"):
            for session, target, expected in (
                *((self.session_id, path, path) for path in forbidden),
                (self.session_id, protected, protected),
                (self.session_id, alias, protected),
                (self.session_id, foreign_state, foreign_state),
                (self.session_id, self.outside / "note.md", None),
                (self.legacy_session, protected, None),
            ):
                with self.subTest(client=client, session=session, target=target):
                    if client == "Claude":
                        result = self.hook(client, "Write", {"file_path": str(target)}, session=session)
                    else:
                        result = self.hook(client, "apply_patch", {
                            "patch": f"*** Begin Patch\n*** Add File: {target}\n+fixture\n*** End Patch\n",
                        }, session=session)
                    if expected is not None:
                        self.assertIn(str(expected), self.assert_deny(result))
                    else:
                        self.assert_allow(result)
        self.assertIn(AGENT_REASON, self.assert_deny(self.hook("Claude", "Agent", {"subagent_type": "Explore"})))
        self.assert_allow(self.hook("Claude", "Agent", {"subagent_type": "Explore"}, session=self.legacy_session))

    def test_unenrolled_claude_can_edit_in_the_mac_layout(self) -> None:
        target = self.main / "scripts/hooks/hook_dispatch.py"
        inputs = self.edit_input("Edit", target)
        call = "mac-edit"
        with patch.dict(self.environment):
            del self.environment["STAFF_FILE"]
            self.assert_allow(self.hook("Claude", "Edit", inputs, session=self.legacy_session, call=call, fault="mac"))
            with target.open("a") as output:
                _ = output.write("\n# Mac fixture edit.\n")
            self.assert_allow(self.hook("Claude", "Edit", inputs, session=self.legacy_session,
                                        call=call, post=True, fault="mac"))
        self.assertTrue(target.read_text().endswith("# Mac fixture edit.\n"))

    def test_source_registrations_guard_edits_and_compare_the_snapshot(self) -> None:
        _ = shutil.copyfile(ROOT / "settings.json", self.main / "settings.json")
        _ = write_config_fixture(self.main / "config/copies.conf")
        config = self.main / "config/showrunner_write_guard.conf"
        _ = config.write_text(config.read_text().replace("report_budget_seconds=0.1", "report_budget_seconds=2"))
        registry = self.codex_home / "hooks.json"
        _ = registry.write_text(json.dumps({"hooks": {event: [OTHER_CODEX] for event in CODEX_COMMANDS}}))
        self.trust_registrations((self.codex_home,))
        installer = self.main / "scripts/hooks/codex_hooks.py"
        for action in ("install", "check"):
            result = self.run_fixture([str(installer), action])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        tracked = self.main / "scripts/hooks/showrunner_guard.py"
        outside = self.outside / "note.txt"
        report = self.state / self.owner_notes.name / "guard-writes.log"
        for client, tool, registry, commands in (
            ("Claude", "Edit", self.account / "settings.json", CLAUDE_COMMANDS),
            ("Codex", "apply_patch", self.codex_home / "hooks.json", CODEX_COMMANDS),
        ):
            hooks = json_object(json_object(cast(object, json.loads(registry.read_text())))["hooks"])
            for event, command in commands.items():
                with self.subTest(client=client, event=event):
                    groups = cast(list[dict[str, object]], hooks[event])
                    matchers = [str(group.get("matcher") or ".*") for group in groups
                                for handler in cast(list[dict[str, object]], group["hooks"])
                                if handler["command"] == command]
                    matcher, = matchers
                    self.assertIsNotNone(re.fullmatch(matcher, tool))
            protected = self.edit_input(tool, tracked)
            self.assertIn(str(tracked), self.assert_deny(self.hook(client, tool, protected)))
            inputs = self.edit_input(tool, outside)
            self.assert_allow(self.hook(client, tool, inputs, call=client))
            with tracked.open("a") as stream:
                _ = stream.write("\n# Fixture write.\n")
            self.assert_allow(self.hook(client, tool, inputs, call=client, post=True))
            line, = report.read_text().splitlines()
            entry = json_object(cast(object, json.loads(line)))
            self.assertEqual(entry["tool_use_id"], client)
            checkouts = json_object(entry["checkouts"])
            self.assertIn(tracked.relative_to(self.main).as_posix(),
                          cast(list[str], json_object(checkouts[str(self.main)])["worktree"]))
            report.unlink()

    def edit_input(self, tool: str, path: Path) -> dict[str, object]:
        if tool == "Edit":
            return {"file_path": str(path)}
        return {"patch": f"*** Begin Patch\n*** Add File: {path}\n+fixture\n*** End Patch\n"}

    def test_registered_fronts_report_timeout_error_and_invalid_results(self) -> None:
        config = self.main / "config/showrunner_write_guard.conf"
        _ = config.write_text(config.read_text().replace("report_budget_seconds=0.1", "report_budget_seconds=2"))
        snapshot = self.state / self.owner_notes.name / "session" / f"guard-snapshot-{self.session_id}.json"
        report = self.state / self.owner_notes.name / "guard-writes.log"
        blocked = {"command": f"git -C {shlex.quote(str(self.main))} add -- commands/new.md"}
        outside = {"command": f"git -C {shlex.quote(str(self.outside))} add -- note.md"}
        for client in ("Claude", "Codex"):
            for fault, detail in (("timeout", "timed out"), ("error", "fixture policy error"), ("invalid", "invalid")):
                with self.subTest(client=client, fault=fault):
                    self.assertIn(detail, self.assert_deny(self.hook(client, "Bash", blocked, fault=fault)))
                    self.assert_allow(self.hook(client, "Bash", outside, call=fault))
                    self.assertTrue(snapshot.is_file())
                    result = self.hook(client, "Bash", outside, call=fault, post=True, fault=fault)
                    self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
                    if fault == "timeout":
                        self.assertEqual(result.stderr, "")
                        line, = report.read_text().splitlines()
                        entry = json_object(cast(object, json.loads(line)))
                        self.assertEqual((entry["event"], entry["reason"]), ("partial coverage", "report budget expired"))
                        report.unlink()
                    else:
                        self.assertRegex(result.stderr, r"^showrunner guard report: [^\n]+\n\Z")
                        self.assertIn("fixture report error" if fault == "error" else "NoneType", result.stderr)
                        self.assertFalse(report.exists())

    def test_unit_write_and_commit_pass_in_an_unprotected_checkout(self) -> None:
        unit = self.outside / "unit"
        _ = self.git("worktree", "add", "-qb", "unit", str(unit))
        repo = shlex.quote(str(unit))
        note = unit / "work.md"
        self.assert_allow(self.hook("Claude", "Write", {"file_path": str(note)}, cwd=unit))
        _ = note.write_text("Unit work.\n")
        self.assert_allow(self.hook("Codex", "Bash", {"command": f"git -C {repo} add -- work.md && "
                                    + f"git -C {repo} commit -m 'Unit work'"}, cwd=unit))
        _ = self.git("-C", str(unit), "add", "--", note.name)
        _ = self.git("-C", str(unit), "commit", "-m", "Unit work")
        self.assertEqual(self.git("-C", str(unit), "show", "HEAD:work.md"), "Unit work.")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.revision)

    def test_registered_guard_allows_named_writers(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            merge_unit = fixture_member("unit", name="natemerge", parent=staff.native_id(self.owner_notes.name))
        routes = (
            ("registration LOG", self.session_id, "production/update_registration.py",
             "log", "--production", "owner", "Keep the production LOG."),
            ("load", self.session_id, "production/production_lifecycle.py", "load", "--production", "owner"),
            ("open", self.session_id, "production/production_lifecycle.py", "open", "--production", "owner"),
            ("launch", self.session_id, "production/add_unit.py", "--production", "owner", "fixture-unit"),
            ("checkpoint tests", self.session_id, "production/gate.py", "--tests-only"),
            ("CI point", self.session_id, "production/ci_points.py", "ci", "collect",
             "--production", "owner", "--state-dir", str(self.state)),
            ("question record", self.session_id, "production/update_registration.py",
             "ask", "--production", "owner", "--ask", "Check the fixture?"),
            ("Review page", self.session_id, "review_links/serve.py", "--list-fixture", str(self.outside)),
            ("checkpoint publication", merge_unit.current_session, "production/merge_checkpoint.py",
             "--production", "owner", "--batch", str(self.outside / "checkpoints.txt")),
        )
        for route, session, script, *arguments in routes:
            command = shlex.join(["scripts/lib/py", f"scripts/{script}", *arguments])
            for client in ("Claude", "Codex"):
                with self.subTest(route=route, client=client):
                    result = self.hook(client, "Bash", {"command": command}, session=session, cwd=self.main)
                    self.assert_allow(result)

    def test_the_guard_allows_the_approved_move_files_route(self) -> None:
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(showrunners, "SHOWRUNNER_STATE_DIR", self.state),
              redirect_stdout(io.StringIO())):
            owner = staff.by_current_session(self.session_id)
            assert owner is not None
            sdlc = self.prepare_move("sdlc")
            spacetime = self.prepare_move("Spacetime")
            _ = production_admission.capture_rollout_inventory((sdlc.id, spacetime.id))
        live_doc = self.check_approved_move(sdlc, owner)
        with patch.dict(os.environ, self.environment, clear=True):
            sdlc = staff.set_doc(sdlc.id, staff.LiveDoc(remote.local_machine(), live_doc))
        _ = self.check_approved_move(spacetime, sdlc)

    def prepare_move(self, name: str) -> staff.StaffRow:
        branch = name.lower()
        legacy = self.root / branch
        _ = self.git("worktree", "add", "-qb", branch, str(legacy))
        document, log = legacy / f"{branch}-production.md", legacy / f"{branch}-log.md"
        _ = document.write_text(f"# {name}\n\n- **Merge branch:** `{branch}`\n")
        _ = log.write_text("Original LOG.\n")
        return fixture_member("showrunner", name=name, doc=staff.LiveDoc(remote.local_machine(), document),
                              showrunner_log=staff.ShowrunnerLog(Path(log.name)))

    def check_approved_move(self, owner: staff.StaffRow, executor: staff.StaffRow) -> Path:
        assert isinstance(owner.doc, staff.LiveDoc)
        assert isinstance(owner.showrunner_log, staff.ShowrunnerLog)
        document = owner.doc.path
        legacy = document.parent
        log = legacy / owner.showrunner_log.path
        live_doc, live_log = self.main / f"{document.stem}-live.md", self.main / log.name
        with (self.main / ".git/info/exclude").open("a") as output:
            _ = output.write(f"\n/{live_doc.name}\n/{live_log.name}\n")
        approval = self.state / owner.id / MOVE_RECORD
        lifecycle = self.main / "scripts/production/production_lifecycle.py"
        approval_before = self.approve_fixture_move(lifecycle, owner, executor, approval)
        self.check_move_notes(lifecycle, owner, legacy)
        command = ["scripts/lib/py", str(lifecycle), "move-files", "--production", owner.name]
        for path in (live_doc, live_log, self.main / "unapproved.txt"):
            result = self.hook("Claude", "Edit", {"file_path": str(path)}, session=executor.current_session)
            self.assertIn(str(path), self.assert_deny(result))
        inputs = {"command": shlex.join(command)}
        self.check_move_guard(inputs, approval, approval_before, executor.current_session)
        with patch.dict(self.environment, {"CLAUDE_CODE_SESSION_ID": executor.current_session}):
            moved = self.run_fixture(command[1:])
            self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
            closed = approval.read_bytes()
            saved = json_object(cast(object, json.loads(closed)))
            self.assertEqual(json_object(saved["status"])["kind"], "closed")
            retry = self.run_fixture(command[1:])
            self.assertNotEqual(retry.returncode, 0, retry.stdout)
            self.assertIn("requires an open approval within its window", retry.stdout + retry.stderr)
        for client in ("Claude", "Codex"):
            with self.subTest(client=client, approval="closed"):
                reason = self.assert_deny(self.hook(client, "Bash", inputs, session=executor.current_session))
                self.assertIn("requires an open approval within its window", reason)
        self.assertEqual(approval.read_bytes(), closed)
        self.assertIn(f"`{legacy}`", live_doc.read_text())
        self.assertEqual(live_log.read_bytes(), log.read_bytes())
        self.assertEqual(self.git("rev-parse", "HEAD"), self.revision)
        if owner.name == "sdlc":
            self.rehearse_resume_rollback(owner, legacy, live_doc)
        return live_doc

    def rehearse_resume_rollback(self, owner: staff.StaffRow, legacy: Path, live_doc: Path) -> None:
        assert isinstance(owner.doc, staff.LiveDoc)
        main_tip = self.git("rev-parse", "main")
        old_document = owner.doc.path.read_bytes()
        new_binding = staff.LiveDoc(remote.local_machine(), live_doc)
        command = ["-c", """
import subprocess
import sys
from pathlib import Path
from scripts.production import session_staff, staff

owner = staff.by_id(staff.native_id(sys.argv[1]))
assert owner is not None and isinstance(owner.doc, staff.LiveDoc)
folder = session_staff.showrunner_folder(owner.doc.path, machine=owner.doc.machine)
client = 'import sys; from pathlib import Path; print(Path.cwd()); sys.exit(Path.cwd() != Path(sys.argv[1]))'
raise SystemExit(subprocess.run([sys.executable, "-c", client, sys.argv[2]], cwd=folder, check=False).returncode)
""", owner.id, str(legacy)]
        with patch.dict(os.environ, self.environment, clear=True):
            _ = staff.set_doc(owner.id, new_binding, expected=owner.doc)
            failed = self.run_fixture(command)
            self.assertEqual((failed.returncode, failed.stdout.strip()), (1, str(self.main)), failed.stderr)
            _ = staff.set_doc(owner.id, owner.doc, expected=new_binding)
            self.assertEqual(staff.by_id(owner.id), owner)
        resumed = self.run_fixture(command)
        self.assertEqual((resumed.returncode, resumed.stdout.strip()), (0, str(legacy)), resumed.stderr)
        self.assertEqual(self.git("rev-parse", "main"), main_tip)
        self.assertEqual(owner.doc.path.read_bytes(), old_document)

    def approve_fixture_move(self, lifecycle: Path, owner: staff.StaffRow, executor: staff.StaffRow,
                             approval: Path) -> bytes:
        now = datetime.now(UTC)
        arguments = [str(lifecycle), "approve-move", "--production", owner.name, "--executor", executor.name,
                     "--window-start", (now - timedelta(minutes=1)).isoformat(),
                     "--window-end", (now + timedelta(minutes=10)).isoformat()]
        terminal, stream = os.openpty()
        try:
            approved = subprocess.run([sys.executable, *arguments], stdin=stream, stdout=stream, stderr=stream,
                                      env=self.environment, cwd=self.main, check=False, timeout=TEST_HANG_GUARD_SECS)
            os.set_blocking(terminal, False)
            try:
                output = os.read(terminal, 8192).decode()
            except BlockingIOError:
                output = ""
        finally:
            os.close(stream)
            os.close(terminal)
        self.assertEqual(approved.returncode, 0, output)
        original = approval.read_bytes()
        saved = json_object(cast(object, json.loads(original)))
        self.assertEqual((saved["production"], saved["target_staff_id"], saved["executor_staff_id"]),
                         (owner.name, owner.id, executor.id))
        with patch.dict(self.environment, {"CLAUDE_CODE_SESSION_ID": executor.current_session}):
            refused = self.run_fixture(arguments)
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("outside an agent session", refused.stdout + refused.stderr)
        self.assertEqual(approval.read_bytes(), original)
        return original

    def check_move_guard(self, inputs: dict[str, str], approval: Path, original: bytes, executor: str) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            other = staff.by_current_session(self.other_session)
            assert other is not None
            name = "other-executor-production-live.md"
            other_doc = self.main / name
            if not other_doc.exists():
                _ = self.make_document(other_doc, "other-executor", "other-LOG.md")
                _ = staff.set_doc(other.id, staff.LiveDoc(remote.local_machine(), other_doc))
        for client in ("Claude", "Codex"):
            with self.subTest(client=client, approval="open"):
                self.assert_allow(self.hook(client, "Bash", inputs, session=executor))
            with self.subTest(client=client, approval="wrong executor"):
                result = self.hook(client, "Bash", inputs, session=self.other_session)
                self.assertIn("approval", self.assert_deny(result))
        saved = json_object(cast(object, json.loads(original)))
        destinations = json_object(saved["destinations"])
        now = datetime.now(UTC)
        expired = {**saved, "approved_at": (now - timedelta(minutes=3)).isoformat(),
                   "window_start": (now - timedelta(minutes=2)).isoformat(),
                   "window_end": (now - timedelta(minutes=1)).isoformat()}
        wrong_paths = {**saved, "destinations": {**destinations, "log": str(self.main / "unapproved.txt")}}
        try:
            for fields, reason in ((expired, "requires an open approval within its window"),
                                   (wrong_paths, "approval must name both move destinations")):
                _ = approval.write_text(json.dumps(fields))
                for client in ("Claude", "Codex"):
                    with self.subTest(client=client, reason=reason):
                        self.assertIn(reason, self.assert_deny(self.hook(client, "Bash", inputs, session=executor)))
        finally:
            _ = approval.write_bytes(original)

    def check_move_notes(self, lifecycle: Path, owner: staff.StaffRow, legacy: Path) -> None:
        notes = Path(".showrunner-notes") / owner.id / "note.md"
        (legacy / notes).parent.mkdir(parents=True)
        _ = (legacy / notes).write_text("Keep these notes.\n")
        stage_command = [str(lifecycle), "stage-notes", "--production", owner.name]
        with patch.dict(self.environment, {"CLAUDE_CODE_SESSION_ID": self.session_id}):
            refused = self.run_fixture(stage_command)
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("only the owning showrunner can stage its notes", refused.stdout + refused.stderr)
        self.assertFalse((self.main / notes).exists())
        with patch.dict(self.environment, {"CLAUDE_CODE_SESSION_ID": owner.current_session}):
            staged = self.run_fixture(stage_command)
        self.assertEqual(staged.returncode, 0, staged.stdout + staged.stderr)
        self.assertEqual((self.main / notes).read_bytes(), (legacy / notes).read_bytes())
        self.assertEqual(self.git("check-ignore", "--", notes.as_posix()), notes.as_posix())


    def test_creation_routes_require_the_generated_proof_after_recovery(self) -> None:
        child = self.main / "child-production-live.md"
        unit_checkout = self.make_document(child, "child", "child-log.md")
        _ = self.git("remote", "add", "origin", str(self.root / "fixture.git"))
        _ = self.enterContext(cast(AbstractContextManager[object], patch.dict(os.environ, self.environment, clear=True)))
        _ = self.enterContext(patch.object(production_doc, "GUARD_REPOSITORY", self.main))
        _ = self.enterContext(patch.object(showrunners, "SHOWRUNNER_STATE_DIR", self.state))
        _ = self.enterContext(patch.object(showrunners, "own_name", return_value="owner"))
        _ = self.enterContext(patch.object(add_showrunner, "account_for_launch", return_value=NamedAccount("fixture", self.account)))
        _ = self.enterContext(patch.object(add_showrunner, "running", return_value=False))
        _ = self.enterContext(patch.object(add_showrunner, "herdr_tab_open", return_value=False))
        _ = self.enterContext(patch.object(promote_showrunner, "check_director"))
        _ = self.enterContext(patch.object(promote_showrunner, "showrunner_account_directory", return_value=self.account))
        production = production_doc.read_production("owner")
        owner = production.owner
        unit = fixture_member("unit", name="unit", parent=owner.id,
                              worktree=staff.PresentWorktree(remote.local_machine(), unit_checkout))
        claude = unit_lookup.LiveClaude("fixture", unit.current_session, "", 1)
        marked = unit_lookup.LabeledSession("unit", claude, herdr.HerdrPlace("fixture", "pane"))
        _ = self.enterContext(patch.object(unit_lookup, "labeled_session", return_value=marked))
        _ = self.enterContext(patch.object(staff, "serving_merge_unit", return_value=unit))
        _ = self.enterContext(patch.object(build_folders, "worktree_path", return_value=self.outside / "style"))
        _ = self.enterContext(patch.object(worktrees, "pending_checkout", return_value=True))
        _ = self.enterContext(patch.object(rules, "load_rules", return_value=()))
        receipt = production_admission.admission_folder() / f"{owner.id}.json"
        registry = self.codex_home / "hooks.json"
        registered = registry.read_bytes()
        for proof in ("missing", "valid", "cleared", "restored"):
            with self.subTest(proof=proof):
                if proof == "cleared":
                    self.recover()
                elif proof == "restored":
                    _ = self.git("restore", "--source", self.revision, "--", "settings.json", "scripts/hooks/hook_dispatch.py")
                    _ = registry.write_bytes(registered)
                    self.trust_registrations((self.codex_home,))
                allows = proof in ("valid", "restored")
                if allows:
                    self.record_fixture_ready()
                    self.assertIsInstance(production_doc.read_guard_ready(), production_doc.GuardReady)
                with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                    code = add_showrunner.main(["--production", "child", "--doc", str(child), "--model", "fixture",
                                               "--effort", "high", "--check"])
                self.assertEqual(code, 0 if allows else 2, output.getvalue() + errors.getvalue())
                self.assertIn("would start child" if allows else self.proof.name,
                              output.getvalue() if allows else errors.getvalue())
                with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                    code = add_style.main(["--production", "owner", "--model", "fixture", "--effort", "high", "--check"])
                self.assertEqual(code, 0 if allows else 2, output.getvalue() + errors.getvalue())
                self.assertIn("write missing production doc" if allows else self.proof.name,
                              output.getvalue() if allows else errors.getvalue())
                lines = self.owner_doc.read_text().splitlines()
                if allows:
                    self.assertEqual(promote_showrunner.checked("unit", "child", child).child.doc, child)
                    with redirect_stdout(io.StringIO()) as output:
                        production_lifecycle.load(production, lines, False, None)
                    self.assertIn("production doc read", output.getvalue())
                    self.assertEqual(json_object(cast(object, json.loads(receipt.read_text())))["basis"],
                                     "guard and document")
                    receipt.unlink()
                else:
                    with self.assertRaisesRegex(production_doc.Refusal, self.proof.name):
                        _ = promote_showrunner.checked("unit", "child", child)
                    with self.assertRaisesRegex(production_doc.Refusal, self.proof.name):
                        production_lifecycle.load(production, lines, False, None)
                    self.assertFalse(receipt.exists())

    def recover(self) -> None:
        _ = self.proof.write_text("{}\n")
        _ = self.git("restore", "--source", self.before_guard, "--", "settings.json", "scripts/hooks/hook_dispatch.py")
        result = self.run_fixture([str(ROOT / "scripts/hooks/codex_hooks.py"), "remove-showrunner-guard"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_recovery_restores_claude_and_preserves_other_codex_trust(self) -> None:
        self.record_fixture_ready()
        state = Path(self.environment["STUB_STATE"])
        before = json_object(cast(object, json.loads(state.read_text())))
        before_trust = json_object(before["trust"])
        stem = str(self.codex_home / "hooks.json")
        expected_trust = {f"{stem}:{event}:0:0": before_trust[f"{stem}:{event}:1:0"]
                          for event in ("pre_tool_use", "post_tool_use")}
        self.recover()
        for file in ("settings.json", "scripts/hooks/hook_dispatch.py"):
            self.assertEqual((self.main / file).read_text().rstrip("\n"), self.git("show", f"{self.before_guard}:{file}"))
        self.assertEqual((self.account / "settings.json").read_text(), (self.main / "settings.json").read_text())
        self.assertEqual(json_object(cast(object, json.loads((self.codex_home / "hooks.json").read_text()))),
                         {"hooks": {event: [OTHER_CODEX] for event in CODEX_COMMANDS}})
        self.assertEqual(json_object(cast(object, json.loads(state.read_text())))["trust"], expected_trust)
        self.assertEqual(self.proof.read_text(), "{}\n")

    def measure_hook_time(self) -> None:
        target = self.outside / "timed-edit.txt"
        for client, tool in (("Claude", "Edit"), ("Codex", "apply_patch")):
            for enrollment, session in (("enrolled", self.session_id), ("unenrolled", self.legacy_session)):
                self.measure_tool_events(client, tool, enrollment, session, target)

    def measure_tool_events(self, client: str, tool: str, enrollment: str, session: str, target: Path) -> None:
        inputs = self.edit_input(tool, target)
        relative = "scripts/hooks/hook_dispatch.py"
        dispatcher = self.main / relative
        original = dispatcher.read_bytes()
        before_guard = self.git("show", f"{self.before_guard}:{relative}") + "\n"
        samples: dict[tuple[bool, bool], list[float]] = {
            (post, installed): [] for post in (False, True) for installed in (False, True)
        }
        for attempt in range(7):
            for installed in ((False, True) if attempt % 2 == 0 else (True, False)):
                call = f"timed-{attempt}-{installed}"
                if client == "Claude":
                    _ = dispatcher.write_bytes(original if installed else before_guard.encode())
                for post in (False, True):
                    event = "PostToolUse" if post else "PreToolUse"
                    payload = self.hook_payload(event, tool, inputs, session=session, call=call)
                    start = perf_counter()
                    if client == "Codex":
                        self.run_codex_event(event, tool, payload, installed)
                    elif installed or post:
                        self.run_timed_hook(CLAUDE_COMMANDS[event], payload)
                    samples[post, installed].append((perf_counter() - start) * 1000)
                    if not post:
                        _ = target.write_text(call)
        _ = dispatcher.write_bytes(original)
        for post in (False, True):
            before, after = (median(samples[post, installed]) for installed in (False, True))
            event = "PostToolUse" if post else "PreToolUse"
            print(f"{client} {tool} {enrollment} {event} median: {before:.1f} ms before, {after:.1f} ms after, "
                  + f"{after - before:+.1f} ms added", flush=True)

    def run_codex_event(self, event: str, tool: str, payload: dict[str, object], installed: bool) -> None:
        for hook in HOOKS:
            if hook.event != event or (hook.matcher != "*" and re.fullmatch(hook.matcher, tool) is None):
                continue
            if not installed and hook in (SHOWRUNNER_GUARD, SHOWRUNNER_GUARD_POST):
                continue
            self.run_timed_hook(hook.command, payload)

    def run_timed_hook(self, command: str, payload: dict[str, object]) -> None:
        result = subprocess.run(command, shell=True, env=self.environment, cwd=self.integration,
                                input=json.dumps(payload), text=True, capture_output=True, check=False,
                                timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class TerminalRecoveryProofTests(MergeCheckpointFixture):
    def test_terminal_lands_the_guard_revert_after_natemerge_is_refused(self) -> None:
        installed = self.install_recovery_guard()
        runner = self.prepare_recovery_production()
        _ = self.git("merge", "--ff-only", installed, cwd=self.unit)
        _ = self.git("revert", "--no-edit", installed, cwd=self.unit)
        _ = self.git("push", "origin", "alpha-branch", cwd=self.unit)
        prepared = self.git("rev-parse", "HEAD", cwd=self.unit)
        batch = self.root / "revert-batch.txt"
        _ = batch.write_text(shlex.join([
            "alpha", "2", prepared, "--started", STARTED, "--review-trial", TRIAL, "--delivers", DELIVERS,
        ]) + "\n")
        arguments = ["--production", "sdlc", "--batch", str(batch)]
        command = shlex.join(["scripts/lib/py", "scripts/production/merge_checkpoint.py", *arguments])

        self.assert_natemerge_refused(runner, command)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), installed)
        files = ("settings.json", "scripts/hooks/hook_dispatch.py")
        _ = self.git("restore", "--source", f"{installed}^", "--staged", "--worktree", "--", *files,
                     cwd=self.promote)
        _ = self.git("restore", "--source", installed, "--staged", "--worktree", "--", *files, cwd=self.promote)
        _ = self.env.pop("CLAUDE_CODE_SESSION_ID", None)
        _ = self.env.pop("CODEX_THREAD_ID", None)
        landed = self.invoke(arguments)
        self.assertEqual(landed.returncode, 0, landed.stdout + landed.stderr)
        main = self.git("rev-parse", "HEAD", cwd=self.promote)
        self.assertEqual(main, self.git("rev-parse", "main", cwd=self.origin))
        self.assertEqual(self.git("merge-base", "--is-ancestor", prepared, main, cwd=self.promote), "")
        self.assertEqual(self.git("status", "--porcelain", cwd=self.promote), "")
        for file in files:
            self.assertEqual(self.git("show", f"{main}:{file}", cwd=self.promote),
                             self.git("show", f"{installed}^:{file}", cwd=self.promote))

    def install_recovery_guard(self) -> str:
        settings = "settings.json"
        dispatcher = "scripts/hooks/hook_dispatch.py"
        policy = "scripts/hooks/showrunner_guard.py"
        installed = (ROOT / dispatcher).read_text()
        before = installed.replace("    SHOWRUNNER_GUARD,\n", "").replace("    SHOWRUNNER_GUARD_POST,\n", "")
        self.write(self.promote, settings, '{"hooks":{}}\n')
        self.write(self.promote, dispatcher, before)
        self.write(self.promote, policy, (ROOT / policy).read_text())
        _ = self.git("add", "--", settings, dispatcher, policy, cwd=self.promote)
        _ = self.git("commit", "-m", "Record the dispatcher before the guard", cwd=self.promote)
        self.write(self.promote, settings, json.dumps({"hooks": {
            event: [guard_group(CLAUDE_MATCHER, command)] for event, command in CLAUDE_COMMANDS.items()
        }}) + "\n")
        self.write(self.promote, dispatcher, installed)
        _ = self.git("add", "--", settings, dispatcher, cwd=self.promote)
        _ = self.git("commit", "-m", "Install the guard", cwd=self.promote)
        _ = self.git("push", "origin", "main", cwd=self.promote)
        return self.git("rev-parse", "HEAD", cwd=self.promote)

    def prepare_recovery_production(self) -> staff.StaffRow:
        _ = self.git("merge", "--ff-only", "main")
        _ = self.git("push", "origin", "production")
        _ = self.doc.write_text(self.doc.read_text() + f"\n- **Promote:** {self.promote}\n")
        example = showrunners.owner_for("example")
        _ = staff.rename(example.id, "sdlc")
        checkout = self.root / "natemerge-main"
        integration = self.root / "natemerge-integration"
        _ = self.git("clone", "-b", "main", str(self.origin), str(checkout))
        _ = self.git("worktree", "add", "-qb", "natemerge", str(integration), cwd=checkout)
        live_doc = checkout / "natemerge-production-live.md"
        enrolled_document(live_doc, integration)
        with (checkout / ".git/info/exclude").open("a") as output:
            _ = output.write(f"\n/{live_doc.name}\n/natemerge-log.md\n")
        return fixture_member("showrunner", name="natemerge", doc=staff.LiveDoc(remote.local_machine(), live_doc),
                              showrunner_log=staff.ShowrunnerLog(Path("natemerge-log.md")))

    def assert_natemerge_refused(self, runner: staff.StaffRow, command: str) -> None:
        dispatcher = self.promote / "scripts/hooks/hook_dispatch.py"
        event = "PreToolUse"
        settings = json_object(cast(object, json.loads((self.promote / "settings.json").read_text())))
        groups = cast(list[dict[str, object]], json_object(settings["hooks"])[event])
        group, = groups
        self.assertIsNotNone(re.fullmatch(cast(str, group["matcher"]), "Bash"))
        _ = shutil.copyfile(ROOT / "config/showrunner_write_guard.conf", self.root / "showrunner_write_guard.conf")
        result = subprocess.run(
            [sys.executable, "-c", RUN_FRONT, str(dispatcher), event, "", "pre_tool_use"],
            input=json.dumps({"hook_event_name": event, "session_id": runner.current_session, "tool_name": "Bash",
                              "tool_input": {"command": command}, "cwd": str(self.checkout)}),
            text=True, capture_output=True, check=False, env={**self.env, "PYTHONPATH": str(ROOT)},
            cwd=self.checkout, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.strip(), result.stderr)
        response = json_object(cast(object, json.loads(result.stdout)))
        self.assertIn("hookSpecificOutput", response, result.stdout + result.stderr)
        decision = json_object(response["hookSpecificOutput"])
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn("serving merge unit", cast(str, decision["permissionDecisionReason"]))


if __name__ == "__main__":
    timing = unittest.TextTestRunner(verbosity=2).run(LinkedGuardProofTests("measure_hook_time"))
    raise SystemExit(0 if timing.wasSuccessful() else 1)
