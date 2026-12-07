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
from contextlib import AbstractContextManager, ExitStack, redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from subprocess import CompletedProcess
from time import perf_counter
from typing import Literal, cast, override
from unittest.mock import patch

from scripts.accounts.accounts import ALWAYS_LINKED, CODEX_ALWAYS_LINKED, CODEX_WRITE_THROUGH, SHARED, NamedAccount
from scripts.agents import member_account, member_launch, pane_record, remote, stop_resume
from scripts.herdr import herdr, pane_launch, test_worker_panes, worker_panes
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
from scripts.lib import build_folders, models_registry, unit_runs
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import sessions
from scripts.notify import review
from scripts.production import (
    add_showrunner, production_admission, production_doc, promote_showrunner,
    showrunners, staff, staff_test_support, unit_lookup, update_registration, worker,
)
from scripts.production import add_unit_test_support, production_lifecycle
from scripts.production.ci_points import REQUIRED_CI_JOB
from scripts.production.cli_fixture import invoke_cli
from scripts.production.issues import frontmatter
from scripts.production.merge_checkpoint_test_support import DELIVERS, STARTED, TRIAL, MergeCheckpointFixture
from scripts.production.production_names import CARGO_LINER_PRODUCTION, MOVE_RECORD
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, isolated_staff_file
from scripts.production.test_production_doc import enrolled_document
from scripts.style import add_style, rules
from scripts.worktree import worktrees


RUN_FRONT = """
import os
import runpy
import sys
from concurrent.futures import Future
from unittest.mock import patch

path, event, fault, *args = sys.argv[1:]
sys.argv = [path, *args]

if machine := os.environ.get("GUARD_PROOF_MACHINE"):
    from scripts.agents import remote
    remote.local_machine = lambda: machine
if platform := os.environ.get("GUARD_PROOF_PLATFORM"):
    from scripts.lib import machines
    machines._platform = lambda: platform

if args:
    from scripts.hooks import hook_dispatch
    if setup_seconds := os.environ.get("GUARD_PROOF_SETUP_SECONDS"):
        hook_dispatch.HOOK_SETUP_SECONDS = float(setup_seconds)
    spec = hook_dispatch.SHOWRUNNER_GUARD if event == "PreToolUse" else hook_dispatch.SHOWRUNNER_GUARD_POST
    hook_dispatch.EVENTS[args[0]] = tuple(item for item in hook_dispatch.EVENTS[args[0]] if item == spec)
    run_front = hook_dispatch.main
else:
    def run_front():
        runpy.run_path(path, run_name="__main__")

if not fault:
    run_front()
elif fault == "staff import":
    import builtins

    read_module = builtins.__import__

    def import_without_staff(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "scripts.production" and "staff" in fromlist:
            raise ImportError("fixture staff import failed")
        return read_module(name, globals, locals, fromlist, level)

    with patch.object(builtins, "__import__", import_without_staff):
        run_front()
elif fault == "discovery deadline":
    from scripts.hooks import showrunner_guard_deadline, showrunner_guard_writes
    from scripts.production import production_doc

    resolve = production_doc.resolve_production_paths

    def expire_discovery(document):
        if document.name == "other-executor-production-live.md":
            raise showrunner_guard_deadline.EnrollmentDeadline("fixture discovery deadline")
        return resolve(document)

    def expire_checkout(root, home, environment, deadline):
        return showrunner_guard_writes._remaining(0)

    with (patch.object(production_doc, "resolve_production_paths", expire_discovery),
          patch.object(showrunner_guard_writes, "_checkout", expire_checkout)):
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

LOAD_RECOVERY_FRONT = """
import importlib.util
import sys
from pathlib import Path
from scripts import hooks

folder = Path(sys.argv[1]).parent
for name in ("showrunner_guard", "hook_dispatch"):
    qualified = f"scripts.hooks.{name}"
    spec = importlib.util.spec_from_file_location(qualified, folder / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[qualified] = module
    setattr(hooks, name, module)
    spec.loader.exec_module(module)
"""

CODEX_TOOLS = ("Bash", "apply_patch")
OTHER_CLAUDE = guard_group("", CLAUDE_COMMANDS["PreToolUse"].replace("pre_tool_use", "stop"))
OTHER_CODEX = guard_group("Bash", "fixture-other-hook")


def allow_slow_guard_fixture(environment: dict[str, str]) -> None:
    # Allow for a slow, loaded guest in tests that do not check the deadline.
    config = Path(environment["CONF_DIR"]) / "showrunner_write_guard.conf"
    _ = write_config_fixture(config, "hook_io_overhead_seconds=15\n")
    environment["GUARD_PROOF_SETUP_SECONDS"] = "30"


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
        if self._testMethodName not in {
            "measure_hook_time",
            "test_registered_fronts_report_timeout_error_and_invalid_results",
            "test_registered_fronts_report_unresolved_scope_and_discovery_deadlines",
        }:
            allow_slow_guard_fixture(self.environment)
        _ = (configuration / "user_zone.conf").write_text("zone=UTC\n", encoding="utf-8")
        staff_config = configuration / "staff.conf"
        _ = staff_config.write_bytes((ROOT / "config/staff.conf").read_bytes())
        _ = write_config_fixture(self.main / "config/user_zone.conf")
        self.use_fixture_python(self.environment)
        self.environment.update({
            "CLAUDE_CONFIG_DIR": str(self.account),
            "SHOWRUNNER_STATE_DIR": str(self.state),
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
        _ = self.git("add", "--", settings.name, "scripts/hooks/hook_dispatch.py", "config/showrunner_write_guard.conf")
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
        self.enroll_other_executor()

    def use_fixture_python(self, environment: dict[str, str]) -> None:
        _ = environment.pop("PYTHONDONTWRITEBYTECODE", None)
        environment.update(PYTHONPATH=str(self.main), PYTHONPYCACHEPREFIX=str(self.root / "pycache"))

    def link_script_dependencies(self) -> None:
        # Python loads all scripts from one checkout.
        for folder in ("scripts", "scripts/agents", "scripts/hooks", "scripts/lib"):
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
        for path in paths:
            with self.subTest(client="Codex", path=path):
                self.assert_allow(self.hook("Codex", "apply_patch", self.edit_input("apply_patch", path)))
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
                    tool = "Write" if client == "Claude" else "apply_patch"
                    inputs = {"file_path": str(target)} if client == "Claude" else self.edit_input(tool, target)
                    result = self.hook(client, tool, inputs, session=session, call="scope")
                    if expected is not None:
                        self.assertIn(str(expected), self.assert_deny(result))
                    else:
                        self.assert_allow(result)
                        if session == self.legacy_session:
                            self.assert_allow(self.hook(client, tool, inputs, session=session, call="scope", post=True))
        self.assertIn(AGENT_REASON, self.assert_deny(self.hook("Claude", "Agent", {"subagent_type": "Explore"})))
        self.assert_allow(self.hook("Claude", "Agent", {"subagent_type": "Explore"}, session=self.legacy_session))

    def test_unenrolled_claude_can_edit_in_the_mac_layout(self) -> None:
        target = self.main / "scripts/hooks/hook_dispatch.py"
        inputs = self.edit_input("Edit", target)
        call = "mac-edit"
        configuration = Path(self.environment["CONF_DIR"])
        _ = write_config_fixture(configuration / "machines.conf")
        with patch.dict(self.environment, {"GUARD_PROOF_MACHINE": "mac", "GUARD_PROOF_PLATFORM": "darwin"}):
            del self.environment["STAFF_FILE"]
            self.assert_allow(self.hook("Claude", "Edit", inputs, session=self.legacy_session, call=call))
            with target.open("a") as output:
                _ = output.write("\n# Mac fixture edit.\n")
            self.assert_allow(self.hook("Claude", "Edit", inputs, session=self.legacy_session,
                                        call=call, post=True))
        self.assertTrue(target.read_text().endswith("# Mac fixture edit.\n"))

    def test_alternate_hostname_protects_the_same_checkout_as_the_machine_alias(self) -> None:
        config = Path(self.environment["CONF_DIR"]) / "machines.conf"
        owner_machine = staff.OWNER_MACHINE
        _ = write_config_fixture(config, f"{owner_machine}.hosts={owner_machine} staff-alternate\n")
        with patch.dict(os.environ, self.environment, clear=True):
            owner = staff.by_current_session(self.session_id)
            assert owner is not None
            _ = staff.set_doc(owner.id, staff.LiveDoc(owner_machine, self.owner_doc))
        record = Path(self.environment["XDG_STATE_HOME"]) / "staff/staff.json"
        record.parent.mkdir(parents=True, exist_ok=True)
        _ = shutil.copyfile(self.environment["STAFF_FILE"], record)
        target = self.main / "settings.json"
        for client, tool in (("Claude", "Edit"), ("Codex", "apply_patch")):
            refusals: list[str] = []
            for host in (owner_machine, "staff-alternate"):
                with self.subTest(client=client, host=host), patch.dict(self.environment, {
                    "GUARD_PROOF_MACHINE": host, "GUARD_PROOF_PLATFORM": "linux",
                }):
                    del self.environment["STAFF_FILE"]
                    denial = self.assert_deny(self.hook(client, tool, self.edit_input(tool, target)))
                    self.assertIn(str(target), denial)
                    refusals.append(denial)
            self.assertEqual(refusals[:1], refusals[1:])

    def test_exact_document_remains_protected_when_foreign_alias_lookup_fails(self) -> None:
        owner_machine = staff.OWNER_MACHINE
        with patch.dict(os.environ, self.environment, clear=True):
            owner = staff.by_current_session(self.session_id)
            other = staff.by_current_session(self.other_session)
            assert owner is not None and other is not None and isinstance(other.doc, staff.LiveDoc)
            _ = staff.set_doc(owner.id, staff.LiveDoc(owner_machine, self.owner_doc))
            _ = staff.set_doc(other.id, staff.LiveDoc("mac", other.doc.path))
        (Path(self.environment["CONF_DIR"]) / "machines.conf").mkdir()
        target = self.main / "settings.json"
        with patch.dict(self.environment, {"GUARD_PROOF_MACHINE": owner_machine}):
            result = self.hook("Claude", "Edit", self.edit_input("Edit", target))
        self.assertIn(str(target), self.assert_deny(result))
        self.assertEqual(result.stderr, "")

    def test_exact_document_binding_wins_over_alias_in_both_row_orders(self) -> None:
        config = Path(self.environment["CONF_DIR"]) / "machines.conf"
        owner_machine = staff.OWNER_MACHINE
        alias_host = "staff-alternate"
        _ = write_config_fixture(config, f"{owner_machine}.hosts={owner_machine} {alias_host}\n")
        staff_file = Path(self.environment["STAFF_FILE"])
        record = json_object(cast(object, json.loads(staff_file.read_text())))
        rows = cast(list[dict[str, object]], record["rows"])
        target = self.main / "settings.json"
        # The staff reader sorts by ID. Swap the bindings to test both orders.
        for exact_session, alias_session in ((self.session_id, self.other_session),
                                             (self.other_session, self.session_id)):
            hosts = {exact_session: owner_machine, alias_session: alias_host}
            revised: list[dict[str, object]] = []
            for row in rows:
                session = cast(str, row["current_session"])
                if session in hosts:
                    binding = {"state": "live", "machine": hosts[session], "path": str(self.owner_doc)}
                    row = {**row, "doc": binding}
                revised.append(row)
            _ = staff_file.write_text(json.dumps({**record, "rows": revised}))
            with self.subTest(exact_session=exact_session), patch.dict(self.environment, {
                "GUARD_PROOF_MACHINE": owner_machine,
            }):
                result = self.hook("Claude", "Edit", self.edit_input("Edit", target), session=exact_session)
                self.assertIn(str(target), self.assert_deny(result))
                self.assertEqual(result.stderr, "")
                with (patch.dict(os.environ, self.environment, clear=True),
                      patch.object(remote, "local_machine", return_value=owner_machine)):
                    owner = staff.by_current_session(exact_session)
                    paths = production_doc.resolve_production_paths(self.owner_doc)
                assert owner is not None and isinstance(paths, production_doc.EnrolledPaths)
                self.assertEqual(paths.notes, self.owner_notes.parent / owner.id)

    def test_source_registrations_guard_edits_and_compare_the_snapshot(self) -> None:
        _ = shutil.copyfile(ROOT / "settings.json", self.main / "settings.json")
        _ = write_config_fixture(self.main / "config/copies.conf")
        config = self.main / "config/showrunner_write_guard.conf"
        _ = config.write_text(config.read_text().replace("report_budget_seconds=0.1", "report_budget_seconds=2"))
        registry = self.codex_home / "hooks.json"
        _ = registry.write_text(json.dumps({"hooks": {event: [OTHER_CODEX] for event in CODEX_COMMANDS}}))
        codex_account = self.home / ".codex1"
        codex_account.mkdir()
        numbered_registry = codex_account / registry.name
        _ = shutil.copyfile(registry, numbered_registry)
        for name in CODEX_ALWAYS_LINKED:
            (self.codex_home / name).mkdir(exist_ok=True)
        for name in CODEX_ALWAYS_LINKED | CODEX_WRITE_THROUGH:
            (codex_account / name).symlink_to(self.codex_home / name)
        self.trust_registrations((self.codex_home, codex_account))
        installer = self.main / "scripts/hooks/codex_hooks.py"
        for account in (self.codex_home, codex_account):
            with patch.dict(self.environment, CODEX_HOME=str(account)):
                for action in ("install", "check"):
                    result = self.run_fixture([str(installer), action])
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(registry.read_bytes(), numbered_registry.read_bytes())
        with patch.dict(self.environment, CODEX_HOME=str(codex_account)):
            self.check_registered_edits_and_snapshots(numbered_registry)

    def check_registered_edits_and_snapshots(self, codex_registry: Path) -> None:
        tracked = self.main / "scripts/hooks/showrunner_guard.py"
        outside = self.outside / "note.txt"
        report = self.state / self.owner_notes.name / "guard-writes.log"
        for client, tool, registry, commands in (
            ("Claude", "Edit", self.account / "settings.json", CLAUDE_COMMANDS),
            ("Codex", "apply_patch", codex_registry, CODEX_COMMANDS),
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
            permitted = self.edit_input(tool, self.owner_doc)
            self.assert_allow(self.hook(client, tool, permitted, call=f"{client}-permitted"))
            with self.owner_doc.open("a") as stream:
                _ = stream.write("\nA permitted document edit.\n")
            self.assert_allow(self.hook(client, tool, permitted, call=f"{client}-permitted", post=True))
            self.assertFalse(report.exists())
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

    def test_registered_fronts_report_unresolved_scope_and_discovery_deadlines(self) -> None:
        config = self.main / "config/showrunner_write_guard.conf"
        _ = config.write_text(config.read_text().replace("report_budget_seconds=0.1", "report_budget_seconds=2"))
        report = self.state / self.owner_notes.name / "guard-writes.log"
        protected = {"command": f"git -C {shlex.quote(str(self.main))} add -- commands/new.md"}
        outside = {"command": f"git -C {shlex.quote(str(self.outside))} add -- note.md"}
        for client in ("Claude", "Codex"):
            for fault, session, detail in (
                ("", "?", "the payload has no valid session ID"),
                ("staff import", self.session_id, "fixture staff import failed"),
            ):
                with self.subTest(client=client, fault=detail):
                    before = self.hook(client, "Bash", protected, session=session, fault=fault)
                    self.assert_unknown(before, "identity")
                    self.assertIn(detail, before.stderr)
                    after = self.hook(client, "Bash", protected, session=session, post=True, fault=fault)
                    self.assertEqual((after.returncode, after.stdout, after.stderr),
                                     (0, "", f"showrunner guard report: {detail}\n"))
                    self.assertFalse(report.exists())
            with self.subTest(client=client, fault="unknown target"):
                self.assert_unknown(self.hook(client, "Bash", {}), "target")
                self.assert_allow(self.hook(client, "Bash", {}, call="unknown", post=True))
                self.assert_partial_report(report, "unknown", "no matching snapshot")
            with self.subTest(client=client, fault="discovery deadline"):
                before = self.hook(client, "Bash", outside, fault="discovery deadline")
                self.assert_unknown(before, "target")
                self.assertIn("Protected checkout discovery exceeded its deadline.", before.stderr)
                before = self.hook(client, "Bash", protected, fault="discovery deadline")
                self.assertIn("Git add changes a protected checkout", self.assert_deny(before))
                self.assert_allow(self.hook(client, "Bash", outside, call="deadline"))
                self.assert_allow(self.hook(client, "Bash", outside, call="deadline", post=True,
                                            fault="discovery deadline"))
                self.assert_partial_report(report, "deadline", "report budget expired")

    def assert_partial_report(self, report: Path, call: str, reason: str) -> None:
        line, = report.read_text().splitlines()
        entry = json_object(cast(object, json.loads(line)))
        self.assertEqual((entry["session_id"], entry["tool_use_id"], entry["event"], entry["reason"]),
                         (self.session_id, call, "partial coverage", reason))
        report.unlink()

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

    def test_registered_fronts_preserve_the_unit_workflow(self) -> None:
        unit = self.outside / "unit"
        _ = self.git("worktree", "add", "-qb", "unit", str(unit))
        with patch.dict(os.environ, self.environment, clear=True):
            row = fixture_member("unit", name="fixture-unit-work",
                                 parent=staff.ReportsTo(staff.StaffId(self.owner_notes.name)),
                                 worktree=staff.PresentWorktree(remote.local_machine(), unit))
        report = self.state / self.owner_notes.name / "guard-writes.log"
        for client, tool in (("Claude", "Edit"), ("Codex", "apply_patch")):
            with self.subTest(client=client):
                note = unit / f"{client}.md"
                inputs = self.edit_input(tool, note)
                call = f"{client}-edit"
                self.assert_allow(self.hook(client, tool, inputs, cwd=unit, session=row.current_session, call=call))
                _ = note.write_text(f"{client} unit work.\n")
                self.assert_allow(self.hook(client, tool, inputs, cwd=unit, session=row.current_session,
                                            call=call, post=True))
                commands = ("add", "--", note.name), ("commit", "-m", f"Save {client} unit work")
                for command in commands:
                    fields = {"command": shlex.join(["git", "-C", str(unit), *command])}
                    self.assert_allow(self.hook(client, "Bash", fields, cwd=unit, session=row.current_session,
                                                call=command[0]))
                    _ = self.git("-C", str(unit), *command)
                    self.assert_allow(self.hook(client, "Bash", fields, cwd=unit, session=row.current_session,
                                                call=command[0], post=True))
                self.assertEqual(self.git("-C", str(unit), "show", f"HEAD:{note.name}"), f"{client} unit work.")
                self.assertFalse(report.exists())
        self.assertEqual(self.git("rev-parse", "HEAD"), self.revision)

    def test_registered_fronts_allow_the_read_only_review_worker_route(self) -> None:
        config = self.main / "config/showrunner_write_guard.conf"
        _ = config.write_text(config.read_text().replace("report_budget_seconds=0.1", "report_budget_seconds=2"))
        report = self.state / self.owner_notes.name / "guard-writes.log"
        self.assertNotIn("Agent", SHOWRUNNER_GUARD.matcher.split("|"))
        self.assertNotIn("Agent", SHOWRUNNER_GUARD_POST.matcher.split("|"))
        fixture = staff_test_support.StaffTestCase()
        fixture.root = self.root
        roles: tuple[tuple[staff.WorkerRole, Literal["claude", "codex"]], ...] = (
            ("review", "claude"), ("astra-reviewer", "codex"),
        )
        with patch.dict(os.environ, self.environment, clear=True), ExitStack() as cleanup:
            _ = cleanup.callback(fixture.doCleanups)
            run = self.outside / "review-run"
            run.mkdir()
            owner = staff.set_run(staff.StaffId(self.owner_notes.name), staff.OpenRun(run))
            world = test_worker_panes.PaneWorld()
            staff_test_support.write_staff_launch_accounts(self.home)
            world.setup(fixture)
            world.add(owner, "w1:p0")
            environment = {**os.environ, "CODEX_THREAD_ID": self.session_id}
            with (patch.object(herdr, "launch_prepared_agent", side_effect=world.launch),
                  patch.object(staff, "local_snapshot", side_effect=staff.snapshot),
                  patch.object(unit_runs, "RUN_ROOT", self.root / "unit-runs")):
                for role, family in roles:
                    with self.subTest(role=role):
                        arguments = ["add", role, "--name", role]
                        command = ["scripts/lib/py", "scripts/production/worker.py", *arguments]
                        fields = {"command": shlex.join(command)}
                        for client in ("Claude", "Codex"):
                            self.assert_allow(self.hook(client, "Bash", fields, cwd=self.main, call=role))
                        selected = worker_panes.LaunchPolicy(models_registry.LaunchSettings(family, "fixture", "high", ""),
                                                             "read-only", "plan")
                        with patch.object(worker_panes, "checked_worker_policy",
                                          return_value=worker_panes.CheckedRolePolicy(role, selected)):
                            result = invoke_cli(worker, worker.main, arguments, environment, self.main)
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        for client in ("Claude", "Codex"):
                            self.assert_allow(self.hook(client, "Bash", fields, cwd=self.main, call=role, post=True))
                        self.assertFalse(report.exists())
                        backend, argv, _ = world.requests[-1]
                        self.assertEqual((backend, world.launch_directories[-1]), (family, self.main))
                        expected = ({"--tools": "Read,Grep,Glob", "--permission-mode": "plan"} if family == "claude"
                                    else {"--sandbox": "read-only", "--ask-for-approval": "never"})
                        for flag, value in expected.items():
                            self.assertEqual(argv[argv.index(flag) + 1], value)
                self.assertEqual(len(world.requests), len(roles))

    def test_registered_guard_allows_named_writers(self) -> None:
        notes = self.owner_notes
        notes.mkdir(parents=True)
        self.prepare_writer_routes()
        environment = {**self.environment, "CLAUDE_CODE_SESSION_ID": self.session_id}
        for route, argv, saved, text in self.writer_routes():
            with self.subTest(route=route):
                command = ["scripts/lib/py", *argv]
                self.check_writer_guard(command, environment, self.main)
                run = subprocess.run(command, cwd=self.main, env=environment, capture_output=True,
                                     text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertIn(text, saved.read_text())
        with self.subTest(route="launch LOG"):
            self.check_standby_writer()
        with self.subTest(route="question record"):
            self.check_question_writer(environment)
        with self.subTest(route="checkpoint batch and review publication"):
            self.check_checkpoint_writers()

    def check_writer_guard(self, command: list[str], environment: dict[str, str], cwd: Path) -> None:
        inputs = {"command": shlex.join(command)}
        session = environment["CLAUDE_CODE_SESSION_ID"]
        with patch.dict(self.environment, environment, clear=True):
            for client in ("Claude", "Codex"):
                with self.subTest(client=client):
                    self.assert_allow(self.hook(client, "Bash", inputs, session=session, cwd=cwd))

    def prepare_writer_routes(self) -> None:
        notes = self.owner_notes
        state = notes / "state"
        admission = state / "admission"
        admission.mkdir(parents=True)
        _ = (admission / f"{notes.name}.json").write_text(json.dumps({
            "document": str(self.owner_doc), "machine": remote.local_machine(), "basis": "guard and document",
        }))
        self.environment.update(SHOWRUNNER_STATE_DIR=str(state), USER_ZONE="UTC")
        ci = notes / "ci"
        ci.mkdir()
        tip = self.git("-C", str(self.integration), "rev-parse", "HEAD")
        _ = (ci / "ci_run.json").write_text(json.dumps({"repo": "fixture/local", "run_id": "1", "tip": tip}))
        gh = self.outside / "gh"
        response = json.dumps({"headSha": tip, "status": "completed", "conclusion": "success",
                               "jobs": [{"name": REQUIRED_CI_JOB, "conclusion": "success"}]})
        _ = gh.write_text(f"#!/bin/sh\nif [ \"$2\" = view ]; then printf '%s\\n' {shlex.quote(response)}; fi\n")
        gh.chmod(0o755)
        self.environment["PATH"] = f'{self.outside}{os.pathsep}{self.environment["PATH"]}'
        scratch = self.outside / "scratch"
        scratch.mkdir()
        _ = (scratch / "showrunner_state.json").write_text('{"next":[]}')
        origin = self.outside / "writer-origin.git"
        _ = self.git("init", "--bare", str(origin))
        _ = self.git("remote", "add", "origin", str(origin))
        _ = self.git("push", "origin", "integration")

    def writer_routes(self) -> tuple[tuple[str, list[str], Path, str], ...]:
        scripts = self.main / "scripts/production"
        registration, lifecycle, ci = (str(scripts / script) for script in (
            "update_registration.py", "production_lifecycle.py", "ci_points.py",
        ))
        notes = self.owner_notes
        log = self.main / "owner-LOG.md"
        return (
            ("load", [lifecycle, "load", "--production", "owner", "--scratch", str(self.outside / "scratch")],
             notes / "state" / notes.name / "session/showrunner_state.json", '{"next":[]}'),
            ("open", [lifecycle, "open", "--production", "owner"], self.owner_doc, "PRODUCTION — running."),
            ("registration LOG", [registration, "log", "--production", "owner", "Keep the production LOG."],
             log, "Keep the production LOG."),
            ("CI point", [ci, "ci", "collect", "--production", "owner", "--state-dir", str(notes / "ci")],
             notes / "ci/ci_points.json", self.git("-C", str(self.integration), "rev-parse", "HEAD")),
        )

    def check_standby_writer(self) -> None:
        class StandbyWriterFixture(add_unit_test_support.AddUnitTestCase):
            pass

        fixture = StandbyWriterFixture()
        try:
            StandbyWriterFixture.setUpClass()
            fixture.setUp()
            allow_slow_guard_fixture(fixture.env)
            _ = fixture.git("switch", "-c", "main")
            integration = fixture.root / "integration"
            _ = fixture.git("worktree", "add", str(integration), "build-followups")
            doc = fixture.checkout / "owner-production-live.md"
            enrolled_document(doc, integration)
            fixture.production_name = "owner"
            with patch.dict(os.environ, fixture.env, clear=True):
                owner = showrunners.owner_for("build-followups")
                owner = staff.rename(owner.id, fixture.production_name)
                _ = staff.set_doc(owner.id, staff.LiveDoc(remote.local_machine(), doc))
                staging = fixture.root / "natemerge"
                _ = fixture.git("worktree", "add", "-qb", "natemerge", str(staging))
                _ = staff.ensure("unit", name="natemerge", parent=staff.ReportsTo(owner.id),
                                 worktree=staff.PresentWorktree(remote.local_machine(), staging), unit_type="merge",
                                 runtime_id=fixture_runtime_id("standby-writer-natemerge"))
            self.use_fixture_python(fixture.env)
            fixture.env.update(CLAUDE_CODE_SESSION_ID=owner.current_session,
                               GUARD_PROOF_MACHINE=remote.local_machine())
            unit = "fixture-standby"
            fixture.prepare_herdr_launch(unit, "--standby")
            arguments = ["--production", "owner", unit, "--standby"]
            launcher = str(ROOT / "scripts/lib/py")
            script = str(add_unit_test_support.SCRIPT)
            self.check_writer_guard([launcher, script, *arguments], fixture.env, fixture.checkout)
            run = subprocess.run([launcher, "-c", add_unit_test_support.LINUX_LAUNCHER_CLI, script, *arguments],
                                 cwd=fixture.checkout, env=fixture.env, capture_output=True, text=True, check=False,
                                 timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            worktree = fixture.unit_tree(unit)
            self.assertTrue(worktree.is_dir())
            event = f"added {unit} (standby), worktree {worktree}"
            self.assertIn(event, [line.partition(": ")[2] for line in fixture.log.read_text().splitlines()])
        finally:
            _ = fixture.doCleanups()
            StandbyWriterFixture.doClassCleanups()

    def check_question_writer(self, environment: dict[str, str]) -> None:
        folder = self.root / "proposals"
        folder.mkdir()
        question = "Check the fixture?"
        arguments = ["ask", "--production", "owner", "--ask", question]
        self.check_writer_guard(["scripts/lib/py", "scripts/production/update_registration.py", *arguments],
                                environment, self.main)
        with patch.object(review, "review_question", return_value=review.QuestionAccepted(question)):
            run = invoke_cli(update_registration, update_registration.main, arguments, environment, self.main,
                             production_state=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        records = list(folder.glob("question-*.md"))
        self.assertEqual(len(records), 1, run.stdout)
        saved = frontmatter(records[0])
        self.assertEqual((saved["status"], saved["production_id"], saved["asked_by"]),
                         (["open"], [self.owner_notes.name], [self.owner_notes.name]))
        self.assertIn(question, records[0].read_text().split("---", 2)[2].splitlines())

    def check_checkpoint_writers(self) -> None:
        fixture = MergeCheckpointFixture()
        fixture.bind_fixture(self.root / "checkpoint-publication")
        with isolated_staff_file(Path(fixture.env["STAFF_FILE"]), fixture.env):
            fixture.build_fixture()
            allow_slow_guard_fixture(fixture.env)
            fixture.known_flakes = "fixture"
            fixture.production_doc()
            test_output = "Guarded checkpoint test output."
            fixture.executable(fixture.bin / "checkpoint-test",
                               (fixture.bin / "checkpoint-test").read_text() + f"\nprint({test_output!r})\n")
            _ = fixture.git("switch", "--detach", "main", cwd=fixture.promote)
            _ = fixture.git("switch", "main")
            integration = fixture.root / "integration"
            _ = fixture.git("worktree", "add", str(integration), "production")
            owner = showrunners.owner_for("example")
            live_doc = fixture.checkout / "example-production-live.md"
            reviews = Path(fixture.env["HOME"]) / "rust/hanadocs/change-review"
            notes = fixture.checkout / ".showrunner-notes" / owner.id
            notes.mkdir(parents=True)
            reviews.rmdir()
            reviews.symlink_to(notes)
            review_list = notes / "change-review - example.md"
            _ = live_doc.write_text(fixture.doc.read_text() + f"\n- **Merge checkout:** `{integration}`\n"
                                    + f"- **Change review:** `{review_list}`\n"
                                    + f"- **Promote:** {fixture.checkout}\n")
            with (fixture.checkout / ".git/info/exclude").open("a") as output:
                _ = output.write(f"\n/{live_doc.name}\n/.showrunner-notes/{owner.id}/\n")
            _ = staff.set_doc(owner.id, staff.LiveDoc(remote.local_machine(), live_doc))
            staging = fixture.root / "natemerge"
            _ = fixture.git("worktree", "add", "-qb", "natemerge", str(staging))
            merge_unit = staff.ensure("unit", name="natemerge", parent=staff.ReportsTo(owner.id),
                                      worktree=staff.PresentWorktree(remote.local_machine(), staging),
                                      unit_type="merge", runtime_id=fixture_runtime_id("writer-natemerge"))
            checkpoint = fixture.checkpoint(subject="Keep the guarded checkpoint\n\n"
                                           + "Change-Review: Guarded review result | Read | Proof | image 012345abcdef")
            batch = fixture.root / "checkpoints.txt"
            _ = batch.write_text(shlex.join([
                "alpha", "2", checkpoint, "--started", STARTED, "--review-trial", TRIAL, "--delivers", DELIVERS,
            ]) + "\n")
            arguments = ["--production", owner.name, "--batch", str(batch)]
            self.use_fixture_python(fixture.env)
            fixture.env["CLAUDE_CODE_SESSION_ID"] = merge_unit.current_session
            command = [str(ROOT / "scripts/lib/py"), str(ROOT / "scripts/production/merge_checkpoint.py")]
            self.check_writer_guard([*command, *arguments], fixture.env, fixture.checkout)
            result = fixture.invoke(arguments)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            published = fixture.git("rev-parse", "production", cwd=fixture.origin)
            self.assertEqual(fixture.git("rev-parse", f"{published}^2", cwd=fixture.origin), checkpoint)
            self.assertIn("alpha phase 2", fixture.log.read_text())
            self.assertTrue(fixture.events("checkpoint-test"), result.stdout)
            scratch = Path(fixture.env["MERGE_CHECKPOINT_SCRATCH"])
            batch_log = (scratch / f"merge_{checkpoint[:7]}_test.log").read_text()
            self.assertIn(test_output, batch_log.splitlines())
            self.assertIn("merge_test_1_EXIT=0", batch_log.splitlines())
            self.assertIn("Guarded review result", review_list.read_text() if review_list.is_file() else "",
                          result.stdout + result.stderr)
            with self.subTest(route="ordinary checkpoint recovers a known flake"):
                _ = live_doc.write_text(live_doc.read_text().removesuffix(f"- **Promote:** {fixture.checkout}\n"))
                manifest = '[package]\nname = "fixture"\nversion = "0.1.0"\nedition = "2024"\n'
                checkpoint = fixture.checkpoint("crates/fixture/Cargo.toml", manifest)
                _ = (fixture.state / "fail-once-test-fixture").touch()
                arguments = ["--production", owner.name, "alpha", "3", checkpoint, "--started", STARTED,
                             "--review-trial", TRIAL, "--delivers", DELIVERS]
                self.check_writer_guard([*command, *arguments], fixture.env, fixture.checkout)
                result = fixture.invoke(arguments)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("known flake fixture: red in batch, green alone", fixture.log.read_text())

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
        if owner.name == "sdlc":
            owner = self.save_resume_backup(owner, owner.doc.path.parent)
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

    def save_resume_backup(self, owner: staff.StaffRow, legacy: Path) -> staff.StaffRow:
        records = self.root / "pane-records"
        backup = self.state / owner.id / "item154/launch.json"
        backup.parent.mkdir(parents=True)
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(pane_record, "RECORD_DIR", records)):
            owner = staff.set_home(owner.id, staff.SessionHome(self.account))
            entry = pane_launch.launch("w1:p1", owner.current_session, str(legacy), self.environment,
                                       ["claude", "-n", owner.name, "--model", "opus"])
            pane_record.write("agents", entry)
            raw_entry = pane_launch.read_entries(pane_record.record_path("agents"))[entry["pane_id"]]
            _ = backup.write_text(json.dumps({"herdr_session": "agents", "pane": raw_entry, "staff": owner.to_json()}))
        return owner

    def rehearse_resume_rollback(self, owner: staff.StaffRow, legacy: Path, live_doc: Path) -> None:
        assert isinstance(owner.doc, staff.LiveDoc)
        main_tip = self.git("rev-parse", "main")
        old_document = owner.doc.path.read_bytes()
        new_binding = staff.LiveDoc(remote.local_machine(), live_doc)
        backup = self.state / owner.id / "item154/launch.json"
        saved = json_object(cast(object, json.loads(backup.read_text())))
        old_entry = json_object(saved["pane"])
        launches: list[tuple[str, str]] = []

        def launch(_tab: herdr.TabSession, entry: pane_launch.NativePaneLaunch, *_args: object,
                   **_options: object) -> sessions.LiveSessionProcess:
            launches.append((entry["session_id"], entry["cwd"]))
            if entry["cwd"] == str(self.main):
                raise OSError("Fixture launch failed in main.")
            pane_record.write(client.session, entry)
            return sessions.LiveSessionProcess(os.getpid())

        records = self.root / "pane-records"
        environment = {**self.environment, "HERDR_PANE_RECORD_DIR": str(records)}
        _ = write_config_fixture(self.main / "config/shutdown.conf")
        transcript = self.project / f"{owner.current_session}.jsonl"
        _ = transcript.write_text(json.dumps({"sessionId": owner.current_session, "cwd": str(legacy)}) + "\n")
        pane = "w1:p1"
        tab = herdr.TabSession(pane, owner.name, "", owner.current_session)
        with (patch.dict(os.environ, environment, clear=True),
              patch.object(pane_record, "RECORD_DIR", records),
              patch.object(herdr, "herdr_binary", return_value=str(self.outside / "herdr")),
              patch.object(herdr.Herdr, "panes", return_value=[]),
              patch.object(herdr.Herdr, "retitle"),
              patch.object(herdr.Herdr, "close_tab_confirmed"),
              patch.object(member_launch, "configured_launch", return_value=member_launch.LaunchWithoutStaff()),
              patch.object(member_account, "resume_account", return_value=NamedAccount("claude2", self.account)),
              patch.object(stop_resume, "_tab_of", return_value=tab),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_resume_liveness", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_start_session", side_effect=launch),
              patch.object(stop_resume, "_watch_resume")):
            client = herdr.Herdr("agents")
            record_path = pane_record.record_path(client.session)
            changed_entry = {**old_entry, "model": "sonnet"}
            other_pane = "w1:p2"
            other_launch = pane_launch.launch(other_pane, self.other_session, str(self.other_main),
                                             self.environment, ["claude"])
            other_entry = pane_launch.retained_launch(other_launch, staff.snapshot())
            _ = record_path.write_text(json.dumps({pane: changed_entry, other_pane: other_entry}))
            _ = staff.set_doc(owner.id, new_binding, expected=owner.doc)
            failed = stop_resume.resume(owner.name, client=client, keep_workers=True)
            assert isinstance(failed, stop_resume.ResumeFailed), failed
            self.assertEqual((failed.session_id, failed.reason),
                             (owner.current_session, "Fixture launch failed in main."), failed.reason)
            self.assertEqual(pane_launch.read_entries(record_path)[pane], changed_entry)
            wrong_session = pane_record.record_path("unrelated")
            _ = wrong_session.write_text(json.dumps({pane: {**other_entry, "pane_id": pane}}))
            before = wrong_session.read_bytes(), record_path.read_bytes()
            refused = subprocess.run(
                ["scripts/lib/py", "scripts/hooks/showrunner_guard.py", "restore-sdlc",
                 str(backup), str(live_doc), "unrelated"],
                cwd=self.main, env=environment, capture_output=True, text=True, check=False,
                timeout=TEST_HANG_GUARD_SECS,
            )
            self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
            self.assertIn("does not name this Herdr session and sdlc pane", refused.stderr)
            self.assertEqual((wrong_session.read_bytes(), record_path.read_bytes()), before)
            current_owner = staff.by_id(owner.id)
            assert current_owner is not None
            self.assertEqual(current_owner.doc, new_binding)
            restored = subprocess.run(
                ["scripts/lib/py", "scripts/hooks/showrunner_guard.py", "restore-sdlc",
                 str(backup), str(live_doc), client.session],
                cwd=self.main, env=environment, capture_output=True, text=True, check=False,
                timeout=TEST_HANG_GUARD_SECS,
            )
            self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)
            self.assertEqual(staff.by_id(owner.id), owner)
            self.assertEqual(pane_launch.read_entries(record_path), {pane: old_entry, other_pane: other_entry})
            resumed = stop_resume.resume(owner.name, client=client, keep_workers=True)
            self.assertIsInstance(resumed, stop_resume.ClaudeUp, resumed)
            self.assertEqual(cast(stop_resume.ClaudeUp, resumed).session_id, owner.current_session)
            retained = pane_record.read_strict(client.session)[pane]
            self.assertEqual(pane_record.resume_launch(retained)["cwd"], str(legacy))
        self.assertEqual(launches, [(owner.current_session, str(folder)) for folder in (self.main, legacy)])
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

    def enroll_other_executor(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            other = staff.by_current_session(self.other_session)
            assert other is not None
            other_doc = self.main / "other-executor-production-live.md"
            _ = self.make_document(other_doc, "other-executor", "other-LOG.md")
            _ = staff.set_doc(other.id, staff.LiveDoc(remote.local_machine(), other_doc))

    def test_closed_cargo_liner_approval_allows_only_the_approved_reverse(self) -> None:
        production, original_record, receipt = self.prepare_cargo_liner_reverse()
        lifecycle = str(self.main / "scripts/production/production_lifecycle.py")
        forward = [lifecycle, "move-files", "--production", production.name]
        reverse = [*forward, "--reverse"]
        inputs = {"command": shlex.join(["scripts/lib/py", *reverse])}
        approval = self.state / production.owner.id / MOVE_RECORD
        with patch.dict(self.environment, {"CLAUDE_CODE_SESSION_ID": self.session_id}):
            moved = self.run_fixture(forward)
            self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
            self.assertEqual(worktrees.read_record(receipt).merge_branch, "cargo-liner-merges-integration")
            closed = approval.read_bytes()
            saved = json_object(cast(object, json.loads(closed)))
            self.assertEqual(json_object(saved["status"])["kind"], "closed")
            destinations = json_object(saved["destinations"])
            wrong_paths = {**saved, "destinations": {**destinations, "log": str(self.main / "unapproved.log")}}
            for session, record, reason in (
                (self.session_id, closed, ""),
                (self.other_session, closed, "approval must name this production and executor"),
                (self.session_id, json.dumps(wrong_paths).encode(), "approval must name both move destinations"),
            ):
                try:
                    _ = approval.write_bytes(record)
                    for client in ("Claude", "Codex"):
                        with self.subTest(client=client, reason=reason):
                            result = self.hook(client, "Bash", inputs, session=session)
                            if reason:
                                self.assertIn(reason, self.assert_deny(result))
                            else:
                                self.assert_allow(result)
                finally:
                    _ = approval.write_bytes(closed)
            reversed_move = self.run_fixture(reverse)
            self.assertEqual(reversed_move.returncode, 0, reversed_move.stdout + reversed_move.stderr)
        self.assertEqual(worktrees.read_record(receipt), original_record)
        self.assertEqual(approval.read_bytes(), closed)

    def prepare_cargo_liner_reverse(self) -> tuple[production_doc.Production, worktrees.WorktreeRecord, Path]:
        name = CARGO_LINER_PRODUCTION
        merge_unit = f"{name}-merges"
        branch = f"{merge_unit}-integration"
        folders = self.root / merge_unit
        folders.mkdir()
        staging = folders / "staging"
        _ = self.git("worktree", "add", "-qb", branch, str(folders / "integration"), "main")
        _ = self.git("worktree", "add", "-qb", f"{merge_unit}-staging", str(staging), "main")
        document = self.main / f"{name}-production.md"
        log = self.main / f"{name}-log.md"
        _ = document.write_text(f"# {name}\n\n- **Merge branch:** `main`\n- **Repository:** `{self.main}`\n")
        _ = log.write_text("Keep the cargo-liner log.\n")
        with (self.main / ".git/info/exclude").open("a") as output:
            _ = output.write(f"\n/{log.name}\n/{document.stem}-live.md\n")
        self.environment["WORKTREES_STATE_DIR"] = str(self.state / "worktrees")
        original = worktrees.WorktreeRecord(1, str(staging), "merge-staging", str(self.main),
                                            "main", "main", merge_unit, "2026-11-20T00:00:00Z")
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(showrunners, "SHOWRUNNER_STATE_DIR", self.state),
              redirect_stdout(io.StringIO())):
            owner = fixture_member("showrunner", name=name, doc=staff.LiveDoc(remote.local_machine(), document),
                                   showrunner_log=staff.ShowrunnerLog(Path(log.name)))
            _ = staff.ensure("unit", name=merge_unit, parent=staff.ReportsTo(owner.id),
                             worktree=staff.PresentWorktree(remote.local_machine(), staging), unit_type="merge",
                             runtime_id=fixture_runtime_id(merge_unit))
            worktrees.write_record(original)
            record_path = worktrees.record_file(staging)
            _ = production_admission.capture_rollout_inventory((owner.id,))
            record = staff.snapshot()
            executor = record.by_current_session(self.session_id)
            assert executor is not None
            production = production_doc.read_production(owner, record)
            now = datetime.now(UTC)
            production_lifecycle.approve_move(production, executor, now - timedelta(minutes=1),
                                              now + timedelta(minutes=10), document.read_text().splitlines())
        return production, original, record_path

    def check_move_guard(self, inputs: dict[str, str], approval: Path, original: bytes, executor: str) -> None:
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
        if payload["hook_event_name"] == "PostToolUse" and result.stdout.removesuffix("\n") == '{"continue": true}':
            self.assertEqual((result.returncode, result.stderr), (0, ""), result.stderr)
            return
        self.assert_allow(result)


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
        files = ("settings.json", "scripts/hooks/hook_dispatch.py", "scripts/hooks/showrunner_guard.py")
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
        healthy = (ROOT / policy).read_text()
        self.write(self.promote, policy, healthy)
        _ = self.git("add", "--", settings, dispatcher, policy, cwd=self.promote)
        _ = self.git("commit", "-m", "Record the dispatcher before the guard", cwd=self.promote)
        self.write(self.promote, settings, json.dumps({"hooks": {
            event: [guard_group(CLAUDE_MATCHER, command)] for event, command in CLAUDE_COMMANDS.items()
        }}) + "\n")
        self.write(self.promote, dispatcher, installed + """

from scripts.hooks import showrunner_guard_deadline as fixture_enrollment

def fixture_check_local_enrollment(session):
    return fixture_enrollment.GuardEnrollmentCheck.NEEDS_GUARD

fixture_enrollment.check_local_enrollment = fixture_check_local_enrollment
""")
        self.write(self.promote, policy, healthy + "\n\ndef claude_front(payload):\n"
                   + '    return Deny("Defective guard blocked the serving merge unit.")\n')
        _ = self.git("add", "--", settings, dispatcher, policy, cwd=self.promote)
        _ = self.git("commit", "-m", "Install the guard", cwd=self.promote)
        _ = self.git("push", "origin", "main", cwd=self.promote)
        return self.git("rev-parse", "HEAD", cwd=self.promote)

    def prepare_recovery_production(self) -> staff.StaffRow:
        _ = self.git("merge", "--ff-only", "main")
        _ = self.git("push", "origin", "production")
        _ = self.doc.write_text(self.doc.read_text() + f"\n- **Promote:** {self.promote}\n")
        example = showrunners.owner_for("example")
        sdlc = staff.rename(example.id, "sdlc")
        staging = self.root / "natemerge"
        _ = self.git("worktree", "add", "-qb", "natemerge", str(staging))
        merge_unit = staff.ensure(
            "unit", name="natemerge", parent=staff.ReportsTo(sdlc.id),
            worktree=staff.PresentWorktree(remote.local_machine(), staging), unit_type="merge",
            runtime_id=fixture_runtime_id("natemerge"),
        )
        self.assertEqual(staff.serving_merge_unit(sdlc.id), merge_unit)
        return merge_unit

    def assert_natemerge_refused(self, runner: staff.StaffRow, command: str) -> None:
        event = "PreToolUse"
        settings = json_object(cast(object, json.loads((self.promote / "settings.json").read_text())))
        groups = cast(list[dict[str, object]], json_object(settings["hooks"])[event])
        group, = groups
        self.assertIsNotNone(re.fullmatch(cast(str, group["matcher"]), "Bash"))
        _ = shutil.copyfile(ROOT / "config/showrunner_write_guard.conf", self.root / "showrunner_write_guard.conf")
        allow_slow_guard_fixture(self.env)
        policy = self.checkout / "scripts/hooks/showrunner_guard.py"
        fixture_dispatcher = self.checkout / "scripts/hooks/hook_dispatch.py"
        defective = {file: file.read_bytes() for file in (policy, fixture_dispatcher)}
        _ = shutil.copyfile(ROOT / "scripts/hooks/showrunner_guard.py", policy)
        _ = shutil.copyfile(ROOT / "scripts/hooks/hook_dispatch.py", fixture_dispatcher)
        try:
            allowed = self.recovery_front(fixture_dispatcher, runner, command)
            self.assertEqual((allowed.returncode, allowed.stdout, allowed.stderr), (0, "", ""))
        finally:
            for file, source in defective.items():
                _ = file.write_bytes(source)
        result = self.recovery_front(fixture_dispatcher, runner, command)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.strip(), result.stderr)
        response = json_object(cast(object, json.loads(result.stdout)))
        self.assertIn("hookSpecificOutput", response, result.stdout + result.stderr)
        decision = json_object(response["hookSpecificOutput"])
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn("serving merge unit", cast(str, decision["permissionDecisionReason"]))

    def recovery_front(self, dispatcher: Path, runner: staff.StaffRow, command: str) -> CompletedProcess[str]:
        event = "PreToolUse"
        return subprocess.run(
            [sys.executable, "-c", LOAD_RECOVERY_FRONT + RUN_FRONT, str(dispatcher), event, "", "pre_tool_use"],
            input=json.dumps({"hook_event_name": event, "session_id": runner.current_session, "tool_name": "Bash",
                              "tool_input": {"command": command}, "cwd": str(self.checkout)}),
            text=True, capture_output=True, check=False, env={**self.env, "PYTHONPATH": str(ROOT)},
            cwd=self.checkout, timeout=TEST_HANG_GUARD_SECS,
        )


if __name__ == "__main__":
    timing = unittest.TextTestRunner(verbosity=2).run(LinkedGuardProofTests("measure_hook_time"))
    raise SystemExit(0 if timing.wasSuccessful() else 1)
