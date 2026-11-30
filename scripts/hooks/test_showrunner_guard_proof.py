"""Prove the guard with linked accounts and private production state."""
from __future__ import annotations

import io
import json
import os
import shlex
from collections.abc import Mapping
from contextlib import AbstractContextManager, redirect_stderr, redirect_stdout
from pathlib import Path
from subprocess import CompletedProcess
from typing import cast, override
from unittest.mock import patch

from scripts.accounts.accounts import ALWAYS_LINKED, SHARED, NamedAccount
from scripts.agents import remote
from scripts.herdr import herdr
from scripts.hooks.codex_hooks import SHOWRUNNER_GUARD, SHOWRUNNER_GUARD_POST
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
    add_showrunner, production_admission, production_doc, production_lifecycle, promote_showrunner,
    showrunners, staff, unit_lookup,
)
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
        _ = self.git("add", "--", settings.name)
        _ = self.git("commit", "-m", "Save the fixture settings without the guard")
        self.before_guard = self.git("rev-parse", "HEAD")
        _ = settings.write_text(json.dumps({"hooks": {
            "Stop": [OTHER_CLAUDE],
            **{event: [guard_group(CLAUDE_MATCHER, command)] for event, command in CLAUDE_COMMANDS.items()},
        }}))
        source = dispatcher.read_text()
        registrations = (
            "PRE_TOOL_USE = (*PRE_TOOL_USE, SHOWRUNNER_GUARD)\n"
            + "POST_TOOL_USE = (*POST_TOOL_USE, SHOWRUNNER_GUARD_POST)\n"
        )
        self.assertIn("EVENTS = ", source)
        _ = dispatcher.write_text(source.replace("EVENTS = ", registrations + "EVENTS = ", 1))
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
        enrolled_document(doc, self.main, checkout, branch, log=log)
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
        protected = self.main / "commands/new.md"
        for client in ("Claude", "Codex"):
            for session, target, denied in (
                (self.session_id, protected, True),
                (self.session_id, self.outside / "note.md", False),
                (self.legacy_session, protected, False),
            ):
                with self.subTest(client=client, session=session, target=target):
                    if client == "Claude":
                        result = self.hook(client, "Write", {"file_path": str(target)}, session=session)
                    else:
                        result = self.hook(client, "apply_patch", {
                            "patch": f"*** Begin Patch\n*** Add File: {target}\n+fixture\n*** End Patch\n",
                        }, session=session)
                    if denied:
                        self.assertIn(str(target), self.assert_deny(result))
                    else:
                        self.assert_allow(result)
        self.assertIn(AGENT_REASON, self.assert_deny(self.hook("Claude", "Agent", {"subagent_type": "Explore"})))
        self.assert_allow(self.hook("Claude", "Agent", {"subagent_type": "Explore"}, session=self.legacy_session))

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

    def test_creation_routes_require_the_generated_proof_after_recovery(self) -> None:
        child = self.main / "child-production-live.md"
        unit_checkout = self.make_document(child, "child", "child-LOG.md")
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
        for proof in ("missing", "valid", "cleared"):
            with self.subTest(proof=proof):
                if proof == "valid":
                    self.record_fixture_ready()
                    self.assertIsInstance(production_doc.read_guard_ready(), production_doc.GuardReady)
                elif proof == "cleared":
                    self.recover()
                allows = proof == "valid"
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
