"""Check pilot launch, continuation, and Accounts contracts with private state."""
from __future__ import annotations

from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
import io
import json
import os
import re
import shlex
from pathlib import Path
import tempfile
from typing import cast, override
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from scripts.accounts import accounts, moves, role_map, session_state
from scripts.agents import catch_up, member_launch, remote, restart, shutdown, stop_resume
from scripts.astra import astra_work, design_roles
from scripts.astra.design_role_test_support import write_empty_binding_record
from scripts.direct import assign
from scripts.hooks import codex_hooks
from scripts.agents.test_catch_up import claude_record, codex_item, codex_message
from scripts.herdr import herdr, pane_launch, worker_panes
from scripts.lib import conf, conf_fixture, models_registry, session_folder
from scripts.lib.test_models_registry import write_registry
from scripts.production import document_job, staff, worker_admission
from scripts.production.cli_fixture import invoke_cli
from scripts.production.staff_test_support import fixture_runtime_id
from scripts.review_links import accounts_page, console
from scripts.review_links.setting_controls_test_support import MODEL_CONFIG_FIXTURE
from scripts.whoami import agent_accounts, note_file, quota_state, run_out


class RoleFamilyPilotTests(unittest.TestCase):
    root: Path = Path()
    staff_file: Path = Path()
    registry: Path = Path()

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.parent: staff.StaffRow = staff.StaffRow(staff.StaffId(str(uuid4())), "showrunner", "i1716-pilot-parent",
            staff.StaffRoot(), current_session=staff.StaffId(str(uuid4())))
        self.unit: staff.StaffRow = staff.StaffRow(staff.StaffId(str(uuid4())), "unit", "i1716-pilot-unit",
            staff.ReportsTo(self.parent.id), current_session=staff.StaffId(str(uuid4())), unit_type=staff.UnitDetails("direct"))

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config = self.root / "config"
        config.mkdir()
        conf_fixture.write_session_retries_fixture(config)
        _ = (config / "catch_up.conf").write_text(
            "".join(f"# whole: 1..\n{key}={value}\n" for key, value in
                    (("blocks", 2), ("message_chars", 4000), ("tool_chars", 500), ("window_bytes", 4096))),
            encoding="utf-8")
        _ = (config / "direct.conf").write_text(
            "# range: 0..1\nworker_split_ratio=0.5\n# range: 1..60\npane_agent_start_seconds=1\n", encoding="utf-8")
        self.staff_file = self.root / "staff.json"
        self.registry = config / "models.conf"
        routes = role_map.RoleMap(role_map.StoredGroupSelections(units="claude1", showrunners="claude1"), "codex2")
        _ = write_registry(self.registry, {"roles": {
            "design_reviewer": "claude:sonnet:medium", "worker.review": "codex:sol:high",
        }}, base_text=MODEL_CONFIG_FIXTURE)
        _ = (config / "cli.conf").write_text("family=codex\n", encoding="utf-8")
        _ = (config / "review_links.conf").write_text("""# range: 1..60
page_refresh_seconds=15
# range: 0..60
page_typing_quiet_seconds=2
# range: 1..10
accounts_move_refresh_seconds=2
# whole: 1..120
page_request_timeout_seconds=30
# whole: 0..120
accounts_moves_shown_after_end_minutes=10
# whole: 0..100
accounts_fable_dim_left_percent=1
# whole: 0..100
accounts_quota_warning_percent=5
# whole: 0..100
accounts_quota_urgent_percent=2
# whole: 1..
accounts_quota_same_window_seconds=3600
""", encoding="utf-8")
        _ = (config / "accounts.conf").write_text("""# whole: 1..60
group_stop_drain_seconds=10
# whole: 1..
rate.lookback_minutes=60
# whole: 1..
rate.last_rise_reach_minutes=120
# whole: 1..
usage_stale_minutes=10
# whole: 1..
github_unlock_notice_days=3
# range: 0..100
next_move_percent=0
""", encoding="utf-8")
        _ = (config / "shutdown.conf").write_text("# range: 1..60\nstart_seconds=3\n", encoding="utf-8")
        _ = (config / "console.conf").write_text("""# range: 0..120
status.round_trip_limit_seconds=1
# range: 0..120
status.render_limit_seconds=1
# range: 0..120
status.reading_delay_seconds=1
# range: 1..120
status.accounts.age_limit_seconds=45
""", encoding="utf-8")
        _ = (config / "user_zone.conf").write_text("zone=UTC\n", encoding="utf-8")
        _ = (config / "machines.conf").write_text("aliases=natedev mac\n", encoding="utf-8")
        _ = (config / "staff.conf").write_text("producer_workspace=pilot-producers\n", encoding="utf-8")
        _ = (config / "statusline.conf").write_text("", encoding="utf-8")
        for folder in (".claude1", ".codex", ".codex2", "unit", "run"):
            (self.root / folder).mkdir()
        _ = (self.root / ".codex/models_cache.json").write_text(json.dumps({"models": [
            {"slug": "gpt-6.2-astra", "visibility": "list", "supported_reasoning_levels": [{"effort": "xhigh"}]},
            {"slug": "gpt-6.2-sol", "visibility": "list", "supported_reasoning_levels": [{"effort": "high"}]},
        ]}), encoding="utf-8")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root), "PATH": os.environ.get("PATH", os.defpath),
            "DESIGN_ROLES_STATE": str(self.root / "held-designs"),
            "CONF_DIR": str(config), "STAFF_FILE": str(self.staff_file),
            "MODELS_CONFIG_FILE": str(self.registry), "MODELS_CONFIG_PUBLISH": "0", "MODELS_CONFIG_TIER_ONLY": "1",
            "XDG_STATE_HOME": str(self.root / "state"), "SHUTDOWN_STATE_DIR": str(self.root / "shutdown"),
            "REVIEW_LINKS_ROOT": str(self.root / "review"), "SESSION_TEMP_ROOT": str(self.root / "sessions"),
            "CODEX_HOME": str(self.root / ".codex2"), "CLAUDE_CONFIG_DIR": str(self.root / ".claude1"),
        }, clear=True)))
        _ = self.enterContext(patch.object(design_roles, "designer_instructions", return_value="Read the pilot brief."))
        _ = self.enterContext(patch.object(conf, "_read_repository", side_effect=AssertionError("Repository config read.")))
        _ = self.enterContext(patch.object(remote, "local_machine", return_value="natedev"))
        _ = self.enterContext(patch.object(role_map, "is_role_map_host", return_value=True))
        _ = self.enterContext(patch.object(role_map, "read_role_map", return_value=routes))
        _ = self.enterContext(patch.object(accounts, "read_authoritative_role_map", return_value=routes))
        _ = self.enterContext(patch.object(moves, "store_file", return_value=self.root / "moves.jsonl"))
        _ = self.enterContext(patch.object(run_out, "READINGS_LOG", self.root / "readings.jsonl"))
        self.unit = replace(self.unit, worktree=staff.PresentWorktree("natedev", self.root / "unit"),
                            home=staff.SessionHome(self.root / ".claude1"), run=staff.OpenRun(self.root / "run"),
                            ownership=staff.RecordedOwnership(1, "claude", "natedev"))
        self.write_staff(self.unit)

    def write_staff(self, unit: staff.StaffRow, *workers: staff.StaffRow) -> None:
        _ = self.staff_file.write_text(staff.StaffSnapshot((self.parent, unit, *workers)).encode(), encoding="utf-8")

    def accounts_page(self, *members: tuple[staff.StaffRow, str, accounts.ObservedSessionModel],
                      move_form: bool = False) -> str:
        counts: dict[tuple[Path, str], dict[str, session_state.SessionState]] = {}
        models: dict[tuple[Path, str], accounts.ObservedSessionModel] = {}
        names: dict[tuple[Path, str], str] = {}
        for member, role, model in members:
            assert isinstance(member.home, staff.SessionHome)
            folder, identity = member.home.path, member.current_session
            counts.setdefault((folder, role), {})[identity] = "busy"
            models[folder, identity] = model
            names[folder, identity] = member.name
        rows = tuple(accounts_row(label, self.root / f".{label}") for label in ("claude1", "codex2"))
        observed = accounts.LocalRoleSessions(counts, {}, (), (), (), False, frozenset(), models, names)
        counted, _ = accounts._count_role_sessions(rows, observed)  # pyright: ignore[reportPrivateUsage]
        reading = accounts.StatusReading(counted, (), (), timezone.utc, datetime.now(timezone.utc),
                                         local_sessions=observed)
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(quota_state, "no_worker_mode", return_value=False),
              patch.object(accounts_page, "tokens_board", return_value=""),
              patch.object(accounts_page, "github_unlock_board", return_value=""),
              patch.object(accounts_page, "logins_board", return_value=""),
              patch.object(accounts_page, "active_faults", return_value="")):
            if move_form:
                return accounts_page.page(document_jobs=staff.local_snapshot(), serve_move_form=True).decode()
            return accounts_page.page().decode()

    def assert_model(self, page: str, member: staff.StaffRow, model: str, effort: str, role: str) -> None:
        self.assertIn(f'id="model-count-{model}-{effort}-{role}" tabindex="0" aria-label="1: {member.name}"', page)

    def test_codex_unit_uses_workers_pool_and_appears_under_units(self) -> None:
        _ = write_registry(self.registry, {"roles": {"unit": "codex:astra:xhigh"}}, update=True)
        launch = member_launch.configured_launch(self.unit.id)
        self.assertEqual((launch.account.label, launch.model, launch.effort), ("codex2", "gpt-6.2-astra", "xhigh"))
        self.assertEqual(launch.arguments(), ["--model", "gpt-6.2-astra", "-c", 'model_reasoning_effort="xhigh"'])
        published = replace(self.unit, home=staff.SessionHome(self.root / ".codex2"),
                            ownership=staff.RecordedOwnership(1, "codex", "natedev"))
        self.write_staff(published)
        page = self.accounts_page((published, "units", accounts.ObservedSessionModel(launch.model, launch.effort)))
        self.assert_model(page, published, launch.model, launch.effort, "units")
        self.assertNotIn(f'id="model-count-{launch.model}-{launch.effort}-workers"', page)

    def test_document_roles_have_fresh_launch_arguments_and_separate_counts(self) -> None:
        designer = self.document_worker("designer", "astra-designer", "codex", self.root / ".codex2")
        reviewer = self.document_worker("reviewer", "astra-reviewer", "claude", self.root / ".claude1")
        ordinary = self.document_worker("ordinary", "review", "codex", self.root / ".codex2")
        self.write_staff(self.unit, designer, reviewer, ordinary)

        design_dir = self.root / "design"
        review_dir = self.root / "review-input"
        design_dir.mkdir()
        review_dir.mkdir()
        design = worker_panes.launch_policy("astra-designer")
        review = worker_panes.launch_policy("astra-reviewer")
        design_arguments = worker_panes.launch_arguments(design, "", design_dir)
        review_arguments = worker_panes.launch_arguments(review, "", review_dir)
        self.assertEqual((design.settings.kind, design.settings.model, design.settings.effort),
                         ("codex", "gpt-6.2-astra", "xhigh"))
        self.assertEqual((review.settings.kind, review.settings.model, review.settings.effort),
                         ("claude", "sonnet", "medium"))
        self.assertEqual(design_arguments[design_arguments.index("-C") + 1], str(design_dir))
        self.assertNotIn("resume", design_arguments)
        self.assertNotIn("--resume", review_arguments)
        self.assertEqual(review_arguments[review_arguments.index("--permission-mode") + 1], "plan")
        self.assertNotEqual(designer.current_session, reviewer.current_session)
        page = self.accounts_page(
            (designer, "workers", accounts.ObservedSessionModel(design.settings.model, design.settings.effort)),
            (reviewer, "workers", accounts.ObservedSessionModel("claude-sonnet-fixture", review.settings.effort)),
            (ordinary, "workers", accounts.ObservedSessionModel("gpt-6.2-sol", "high")),
            move_form=True,
        )
        self.assert_model(page, designer, design.settings.model, design.settings.effort, "designer")
        self.assert_model(page, reviewer, "claude-sonnet-fixture", review.settings.effort, "reviewer")
        self.assert_model(page, ordinary, "gpt-6.2-sol", "high", "workers")
        self.assertNotIn('id="model-count-gpt-6.2-astra-xhigh-workers"', page)
        self.assertNotIn('id="model-count-claude-sonnet-fixture-medium-workers"', page)
        after = self.accounts_page(
            (reviewer, "workers", accounts.ObservedSessionModel("claude-sonnet-fixture", review.settings.effort)),
            (ordinary, "workers", accounts.ObservedSessionModel("gpt-6.2-sol", "high")),
            move_form=True,
        )
        self.assertNotIn('data-model-sort="designer"', after)
        self.assert_model(after, reviewer, "claude-sonnet-fixture", review.settings.effort, "reviewer")
        self.assert_model(after, ordinary, "gpt-6.2-sol", "high", "workers")

    def document_worker(self, name: str, role: staff.WorkerRole, family: staff.NativeFamily, home: Path) -> staff.StaffRow:
        return staff.StaffRow(staff.StaffId(str(uuid4())), "worker", f"i1716-pilot-{name}", staff.ReportsTo(self.unit.id),
                              current_session=staff.StaffId(str(uuid4())), role=staff.KnownWorkerRole(role),
                              home=staff.SessionHome(home), ownership=staff.RecordedOwnership(1, family, "natedev"))

    def test_document_roles_use_next_job_profiles_without_inheriting_history(self) -> None:
        checkout = self.root / "unit"
        previous: list[str] = []
        sessions: set[str] = set()
        binding = write_empty_binding_record(checkout)
        original_binding = binding.read_bytes()
        for role in ("designer", "reviewer"):
            name = f"i1716-pilot-{role}"
            settings = ["set-model", role, "opus", "high", "--member", name, "--request-id", uuid4().hex]
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(shutdown.main([*settings, "--dry-run"]), 0)
            keys = cast(dict[str, object], json.loads(output.getvalue()))
            preview_id = keys["preview_id"]
            assert isinstance(preview_id, str)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(shutdown.main([*settings, "--preview-id", preview_id]), 0)
            with self.subTest(role=role, family="claude"):
                self.assert_document_job(role, name, "claude", previous, sessions)

            fields = dict(action="preview", scope={"profile_key": f"{role}.{name}"},
                          target={"profile": "codex:astra:xhigh"}, request_id=uuid4().hex)
            preview = console.accounts_move(console.accounts_move_request(fields))
            saved = console.accounts_move(console.accounts_move_request(
                {**fields, "action": "submit", "preview_id": preview["preview_id"]}))
            self.assertEqual(saved["state"], "saved", saved)
            with self.subTest(role=role, family="codex"):
                self.assert_document_job(role, name, "codex", previous, sessions)
        self.assertEqual(len(sessions), 4)
        self.assertEqual(binding.read_bytes(), original_binding)

    def assert_document_job(self, role: staff.DocumentJobRole, profile: str, family: staff.NativeFamily,
                            previous: list[str], sessions: set[str]) -> None:
        request = uuid4().hex
        checkout = self.root / "unit"
        job_id = astra_work.document_job_id(self.unit.id, request)
        folder = astra_work.job_folder(job_id)
        native = staff.native_id(fixture_runtime_id(job_id))
        account: accounts.AccountSelection = (accounts.NamedAccount("claude1", self.root / ".claude1") if family == "claude"
                                             else accounts.CodexWorkersAccount("codex2", self.root / ".codex2"))
        home = account.dir if isinstance(account, accounts.NamedAccount) else account.home
        brief = checkout / f"{request}-brief.md"
        document = checkout / f"{request}-input.md"
        plan = checkout / f"{request}-plan.md"
        paths = checkout / f"{request}-paths"
        sentinel = f"Private input for {request}."
        _ = brief.write_text(sentinel, encoding="utf-8")
        _ = document.write_text(sentinel, encoding="utf-8")
        _ = paths.write_text(plan.name + "\n", encoding="utf-8")
        expected_input = astra_work.job_revision(checkout, document.name)
        reply = f"The private job finished.\nDONE {job_id}"
        transcript = home / f"{native}.jsonl"
        foreground: list[herdr.ForegroundLaunch] = []
        prompts: list[str] = []
        pane: herdr.PaneIdentity = {"pane_id": "w1:p1", "workspace_id": "w1", "terminal_id": "fixture-terminal",
                                    "session_id": native}

        def account_for_job(settings: models_registry.LaunchSettings) -> member_launch.ConfiguredLaunch:
            self.assertEqual(settings.kind, family)
            label = note_file.parse_account_label(account.label)
            assert isinstance(label, note_file.NumberedAccountLabel)
            return member_launch.ConfiguredLaunch(label, member_launch.ModelId(settings.model), member_launch.Effort(settings.effort))

        def start(_session: str, _pane: herdr.SplitPane, prepared: herdr.PreparedAgentEnvironment,
                  kind: staff.NativeFamily, options: list[str], *_args: object, **_kwargs: object) -> herdr.AgentLaunched:
            self.assertEqual(kind, family)
            self.assertNotIn("--resume", options)
            self.assertNotIn("resume", options)
            self.assertFalse(transcript.exists())
            process = herdr.NativeAgentProcess(herdr.PaneSessionReport(native), "fixture-start", prepared.env)
            foreground.append(herdr.ForegroundLaunch(process, 123, str(prepared.directory), options))
            return herdr.AgentLaunched(pane["pane_id"], herdr.PromptSubmissionNotRequired())

        def submit(_pane: str, text: str, *, target: str, on_submission: herdr.TrackedPromptSubmission) -> None:
            self.assertEqual(target, native)
            on_submission()
            self.assertIn(sentinel, text)
            for other in previous:
                self.assertNotIn(other, text)
            prompts.append(text)
            job = astra_work.read_document_job(folder)
            self.assertIn(expected_input, job.brief.documents)
            self.assertEqual(job.brief.plan_paths, (str(plan),) if role == "designer" else ())
            read_fields: dict[str, object] = {"cwd": str(checkout)}
            if family == "claude":
                read_fields.update(tool_name="Read", tool_input={"file_path": str(document)})
            else:
                read_fields.update(tool_name="read_file", tool_input={"path": str(document)})
            self.assertFalse(astra_work.document_job_tool_denial(folder, read_fields, family))
            for edit in (plan, document):
                fields: dict[str, object] = {"cwd": str(checkout)}
                if family == "claude":
                    fields.update(tool_name="Write", tool_input={"file_path": str(edit)})
                else:
                    fields.update(tool_name="apply_patch", tool_input={
                        "command": f"*** Begin Patch\n*** Add File: {edit}\n+Private output\n*** End Patch"})
                allowed = not astra_work.document_job_tool_denial(folder, fields, family)
                self.assertEqual(allowed, role == "designer" and edit == plan)
                if allowed:
                    _ = edit.write_text("Private output\n", encoding="utf-8")
            events = ([
                {"type": "event_msg", "payload": {"type": "task_started"}},
                {"type": "event_msg", "payload": {"type": "user_message", "message": text}},
                {"type": "event_msg", "payload": {"type": "agent_message", "message": reply}},
                {"type": "event_msg", "payload": {"type": "task_complete"}},
            ] if family == "codex" else [claude_record(0, "user", text), claude_record(1, "assistant", reply)])
            _ = transcript.write_text("".join(json.dumps(row) + "\n" for row in events), encoding="utf-8")

        def prepare(cwd: str, env: dict[str, str]) -> herdr.PreparedAgentEnvironment:
            return herdr.PreparedAgentEnvironment(Path(cwd), env)

        def observe(_pane: str, _family: staff.NativeFamily) -> herdr.ForegroundLaunch:
            return foreground[-1]

        args = ["--role", role, "--request-id", request, "--profile-name", profile,
                "--prompt", str(brief), "--cwd", str(checkout), "--document", document.name]
        if role == "designer":
            args += ["--paths", str(paths)]
        env = {**os.environ, "HERDR_PANE_ID": "w1:p0", "CODEX_THREAD_ID": self.unit.current_session}
        with (patch.object(assign, "require_live_director"),
              patch.object(quota_state, "no_worker_mode", return_value=False),
              patch.object(worker_panes, "start_hold", return_value=None),
              patch.object(member_launch, "document_job_account", side_effect=account_for_job),
              patch.object(accounts, "configured_launch_account", return_value=account),
              patch.object(codex_hooks, "document_job_hooks", return_value=folder / "job-settings.json"),
              patch.object(herdr, "prepare_agent_environment", side_effect=prepare),
              patch.object(herdr, "shared_session", return_value="pilot"),
              patch.object(herdr, "herdr_binary", return_value="fixture-herdr"),
              patch.object(herdr, "launch_prepared_agent", side_effect=start),
              patch.object(herdr.Herdr, "pane_row", return_value=pane),
              patch.object(herdr.Herdr, "foreground_launch", side_effect=observe),
              patch.object(herdr.Herdr, "prompt", side_effect=submit)):
            result = invoke_cli(assign, assign.main, args, env, checkout)
            self.assertEqual(result.returncode, 0, result.stderr)
            job = astra_work.read_document_job(folder)
            assert isinstance(job.launch, astra_work.JobLaunchProved), job
            self.assertEqual((job.profile.family, job.profile.model, job.profile.effort, job.brief.profile_name),
                             (family, "opus" if family == "claude" else "gpt-6.2-astra",
                              "high" if family == "claude" else "xhigh", profile))
            self.assertEqual(job.launch.native_id, native)
            self.assertNotIn(native, sessions)
            sessions.add(native)
            returned = document_job.document_job_reply(folder, job, native, str(transcript))
            self.assertEqual(returned.strip(), reply)
            self.assertTrue(document_job.save_document_job_outcome(folder, native, returned))
            final = invoke_cli(assign, assign.main, args, env, checkout)
            self.assertEqual((final.returncode, final.stdout.strip()), (0, reply), final.stderr)
        self.assertEqual(len(foreground), 1)
        self.assertEqual(len(prompts), 1)
        self.assertEqual(plan.is_file(), role == "designer")
        self.assertEqual(astra_work.job_revision(checkout, document.name), expected_input)
        previous.append(sentinel)

    def test_continuing_roles_switch_both_ways_with_one_receipt_per_request(self) -> None:
        producer = replace(self.parent, id=staff.StaffId(str(uuid4())), kind="producer",
                           name="i1716-pilot-producer", current_session=staff.StaffId(str(uuid4())))
        showrunner = replace(self.parent, doc=staff.LiveDoc("natedev", self.root / "production.md"))
        worker = self.document_worker("worker", "review", "claude", self.root / ".claude1")
        _ = write_registry(self.registry, {"roles": {"worker.review": "claude:opus:high"}}, update=True)
        entries = (("producers", producer), ("showrunners", showrunner), ("units", self.unit), ("workers", worker))
        rows = [replace(row, home=staff.SessionHome(self.root / ".claude1"),
                        run=self.unit.run, ownership=staff.RecordedOwnership(1, "claude", "natedev"),
                        delivery_receipts={"accepted-work": datetime.now(timezone.utc)})
                for _, row in entries]
        _ = self.staff_file.write_text(staff.StaffSnapshot(tuple(rows)).encode(), encoding="utf-8")
        for (role, _row), member in zip(entries, rows, strict=True):
            with self.subTest(role=role):
                codex = self.switch_member(role, member, "codex")
                claude = self.switch_member(role, codex, "claude")
                self.assertNotEqual(member.current_session, claude.current_session)
        self.assertEqual(len(tuple(moves.profile_submissions())), 8)

    def switch_member(self, role: str, source: staff.StaffRow, family: staff.NativeFamily) -> staff.StaffRow:
        scope = moves.ProfileMoveScope(role, source.id)
        target = (moves.ProfileMoveTarget("astra", "xhigh") if family == "codex" else
                  moves.ProfileMoveTarget("opus", "high"))
        request = uuid4().hex
        destination = staff.native_id(fixture_runtime_id(request))
        source_family = "claude" if family == "codex" else "codex"
        account = (accounts.CodexWorkersAccount("codex2", self.root / ".codex2") if family == "codex" else
                   accounts.NamedAccount("claude1", self.root / ".claude1"))
        home = self.root / (".codex2" if family == "codex" else ".claude1")
        transcript = self.root / f"{source.current_session}.jsonl"
        turns = [f"Private source turn {number} for {source.current_session}." for number in range(4)]
        if source_family == "claude":
            summary = "Private summary of the Claude conversation."
            records = [claude_record(0, "user", summary, isCompactSummary=True),
                       *(claude_record(index, "assistant", [{"type": "text", "text": turn}])
                         for index, turn in enumerate(turns, 1))]
        else:
            summary = "The Codex summary is encrypted."
            records = [codex_item(0, {}, "compacted"),
                       *(codex_message(index, "assistant", turn) for index, turn in enumerate(turns, 1))]
        _ = transcript.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
        receipt = self.root / f"{request}-prompt.txt"
        prompts: list[str] = []
        foreground: list[herdr.ForegroundLaunch] = []

        def receive(text: str) -> None:
            if source.kind != "worker":
                self.assertIn(f"Use the saved run at {self.root / 'run'}.", text)
            command = re.search(r"Run `([^`]+)` and save its output to ([^\n]+)", text)
            assert command is not None
            args = shlex.split(command[1])
            prefix = "session" if source_family == "claude" else "codex"
            self.assertEqual(args[2:], [f"{prefix}:{source.current_session}", "--since-compaction"])
            output = Path(command[2].removesuffix("."))
            self.assertEqual(output.parent, self.root / "sessions")
            with redirect_stdout(io.StringIO()) as history:
                self.assertEqual(catch_up.main(args[2:]), 0)
            _ = output.write_text(history.getvalue(), encoding="utf-8")
            received = output.read_text(encoding="utf-8")
            self.assertIn(summary, received)
            for turn in turns:
                self.assertIn(turn, received)
            prompts.append(text)

        def prompt(pane: str, text: str, *, target: str) -> None:
            self.assertEqual((pane, target), ("pilot-pane", destination))
            receive(text)
            _ = receipt.write_text("user:\n" + text, encoding="utf-8")

        def submit_claude(pane: str, opening: herdr.OpeningPrompt,
                          since: datetime, _timeout: int) -> herdr.PromptSubmitted:
            self.assertEqual(pane, "pilot-pane")
            receive(opening.text)
            return herdr.PromptSubmitted(since)

        def start(_session: str, _pane: herdr.ProfileSwitchPaneLaunch, env: herdr.PreparedAgentEnvironment,
                  kind: staff.NativeFamily, options: list[str], *_args: object, **_kwargs: object) -> herdr.AgentLaunched:
            nonlocal destination
            self.assertEqual(kind, family)
            self.assertNotIn("--resume", options)
            self.assertNotIn("resume", options)
            if kind == "claude":
                destination = staff.native_id(options[options.index("--session-id") + 1])
            if source.kind == "worker":
                flag = "--sandbox" if kind == "codex" else "--permission-mode"
                self.assertEqual(options[options.index(flag) + 1], "read-only" if kind == "codex" else "plan")
                if kind == "codex":
                    self.assertEqual(options[options.index("--ask-for-approval") + 1], "never")
            self.assertNotIn("--dangerously-skip-permissions", options)
            self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", options)
            native = herdr.NativeAgentProcess(herdr.PaneSessionReport(destination), "fixture-start", env.env)
            foreground.append(herdr.ForegroundLaunch(native, 123, str(env.directory), [kind, *options]))
            return herdr.AgentLaunched("pilot-pane", herdr.PromptSubmissionNotRequired())

        def prepare(_name: str, directory: str, env: dict[str, str], _removed: frozenset[str]
                    ) -> herdr.PreparedAgentEnvironment:
            return herdr.PreparedAgentEnvironment(Path(directory), env)

        def transcript_entries(path: Path, _seen: set[str]) -> list[str]:
            return [path.read_text(encoding="utf-8")] if path.exists() else []

        def observe(_client: herdr.Herdr, _family: staff.NativeFamily, *, native: str = "") -> herdr.ForegroundLaunch:
            del native
            return foreground[-1]

        client = Mock(spec=herdr.Herdr, session="pilot", command_terminal=Mock(return_value="pilot-terminal"),
                      pane_activity=Mock(return_value=herdr.PaneAtShell()), prompt=prompt,
                      submit_opening_prompt=submit_claude)
        (self.root / "sessions").mkdir(exist_ok=True)
        with (patch.object(accounts, "check_profile_switch_account", return_value=account),
              patch.object(stop_resume, "preflight_profile_switch"),
              patch.object(stop_resume, "export_profile_switch"),
              patch("scripts.backup.state_backup_peer.restore_for_switch"),
              patch.object(stop_resume, "stop", return_value=stop_resume.Stopped(source.current_session, 1)) as stop,
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(herdr, "shared_session", return_value="pilot"),
              patch.object(herdr, "Herdr", return_value=client),
              patch.object(pane_launch, "staff_admitted"),
              patch.object(restart, "profile_switch_pane", return_value="pilot-pane"),
              patch.object(restart.ProfileSwitchPane, "observe", side_effect=observe),
              patch.object(restart, "verify_live_pane_profile") as verify_screen,
              patch.object(herdr, "prepare_session_environment", side_effect=prepare),
              patch.object(herdr, "launch_prepared_agent", side_effect=start),
              patch.object(worker_panes, "worker_run", return_value=self.root / "run"),
              patch.object(session_folder, "launch_folder", return_value=self.root / "sessions"),
              patch.object(catch_up, "find_transcript", return_value=transcript),
              patch.object(worker_admission, "codex_transcript_source", return_value=receipt),
              patch.object(worker_admission, "transcript_entries", side_effect=transcript_entries)):
            preview = accounts.preview_move(scope, target, request)
            self.assertEqual((preview["eligible"], preview["account"]), (True, account.label), preview)
            result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
            self.assertEqual(result.exit_code, 0, result.report)
            self.assertEqual(accounts.apply_move(preview["preview_id"], request, scope=scope, target=target), result)
        stop.assert_called_once_with(source.current_session, source_family)
        verify_screen.assert_called_once()
        self.assertEqual(len(prompts), 1)
        self.assertEqual(len(foreground), 1)
        owner = staff.resolve_owner(staff.local_snapshot(), source.id)
        assert isinstance(owner, staff.StaffOwner), owner
        assert isinstance(source.ownership, staff.RecordedOwnership)
        self.assertEqual((owner.row.id, owner.native_session, owner.family, owner.generation),
                         (source.id, destination, family, source.ownership.generation + 1))
        self.assertEqual((owner.row.home, owner.row.parent, owner.row.run, owner.row.delivery_receipts),
                         (staff.SessionHome(home), source.parent, source.run, source.delivery_receipts))
        self.assertIs(moves.read_member_move_claims(source.id).admitted, moves.NoAdmittedMemberMove.NONE)
        saved = moves.profile_submission_for_request(request)
        assert saved is not None
        self.assertTrue(saved.result)
        return owner.row


def accounts_row(label: str, folder: Path) -> accounts.StatusRow:
    now = datetime.now(timezone.utc)
    return accounts.StatusRow(label, "claude" if label.startswith("claude") else "codex", str(folder),
                              "pilot@example.invalid", (), 60, accounts.StatusUnavailable(), 0, "no", False,
                              now, agent_accounts.UsageReadOutcome.OK, now)


if __name__ == "__main__":
    _ = unittest.main()
