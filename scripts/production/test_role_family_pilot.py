"""Check pilot launch, continuation, and Accounts contracts with private state."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import cast, override
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from scripts.accounts import accounts, moves, role_map, session_state
from scripts.agents import member_launch, remote, restart, stop_resume
from scripts.herdr import herdr, pane_launch, worker_panes
from scripts.lib import session_folder
from scripts.production import staff, worker_admission
from scripts.review_links import accounts_page
from scripts.review_links.setting_controls_test_support import MODEL_CONFIG_FIXTURE
from scripts.whoami import agent_accounts, quota_state, run_out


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
        self.staff_file = self.root / "staff.json"
        self.registry = config / "models.conf"
        routes = role_map.RoleMap(role_map.StoredGroupSelections(units="claude1", showrunners="claude1"), "codex2")
        _ = self.registry.write_text(
            MODEL_CONFIG_FIXTURE.replace("reviewer.model=codex:astra:xhigh", "reviewer.model=claude:sonnet:medium")
            + "\n[roles]\nworker.review.model=codex:sol:high\n", encoding="utf-8")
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
        _ = (config / "statusline.conf").write_text("", encoding="utf-8")
        for folder in (".claude1", ".codex", ".codex2", "unit", "run"):
            (self.root / folder).mkdir()
        _ = (self.root / ".codex/models_cache.json").write_text(json.dumps({"models": [
            {"slug": "gpt-6.2-astra", "visibility": "list", "supported_reasoning_levels": [{"effort": "xhigh"}]},
            {"slug": "gpt-6.2-sol", "visibility": "list", "supported_reasoning_levels": [{"effort": "high"}]},
        ]}), encoding="utf-8")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root), "PATH": os.environ.get("PATH", os.defpath),
            "CONF_DIR": str(config), "STAFF_FILE": str(self.staff_file),
            "MODELS_CONFIG_FILE": str(self.registry), "MODELS_CONFIG_PUBLISH": "0", "MODELS_CONFIG_TIER_ONLY": "1",
            "XDG_STATE_HOME": str(self.root / "state"), "SHUTDOWN_STATE_DIR": str(self.root / "shutdown"),
            "REVIEW_LINKS_ROOT": str(self.root / "review"), "SESSION_TEMP_ROOT": str(self.root / "sessions"),
            "CODEX_HOME": str(self.root / ".codex2"), "CLAUDE_CONFIG_DIR": str(self.root / ".claude1"),
        }, clear=True)))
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

    def accounts_page(self, *members: tuple[staff.StaffRow, str, accounts.ObservedSessionModel]) -> str:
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
        document_workers: dict[str, accounts.DocumentJobSession] = {}
        for member, measured_role, _ in members:
            if measured_role != "workers" or not isinstance(member.role, staff.KnownWorkerRole):
                continue
            match member.role.value:
                case "astra-designer":
                    document_workers[member.current_session] = accounts.DocumentJobSession("designer", member.name)
                case "astra-reviewer":
                    document_workers[member.current_session] = accounts.DocumentJobSession("reviewer", member.name)
                case _:
                    pass
        observed = accounts.LocalRoleSessions(counts, {}, (), (), (), False, frozenset(), models, names,
                                             document_workers=document_workers)
        counted, _ = accounts._count_role_sessions(rows, observed)  # pyright: ignore[reportPrivateUsage]
        reading = accounts.StatusReading(counted, (), (), timezone.utc, datetime.now(timezone.utc),
                                         local_sessions=observed)
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(quota_state, "no_worker_mode", return_value=False),
              patch.object(accounts_page, "tokens_board", return_value=""),
              patch.object(accounts_page, "github_unlock_board", return_value=""),
              patch.object(accounts_page, "logins_board", return_value=""),
              patch.object(accounts_page, "active_faults", return_value="")):
            return accounts_page.page().decode()

    def assert_model(self, page: str, member: staff.StaffRow, model: str, effort: str, role: str) -> None:
        self.assertIn(f'id="model-count-{model}-{effort}-{role}" tabindex="0" aria-label="1: {member.name}"', page)

    def test_codex_unit_uses_workers_pool_and_appears_under_units(self) -> None:
        _ = self.registry.write_text(
            self.registry.read_text().replace("unit.model=claude:opus:medium", "unit.model=codex:astra:xhigh"))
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
        )
        self.assert_model(page, designer, design.settings.model, design.settings.effort, "designer")
        self.assert_model(page, reviewer, "claude-sonnet-fixture", review.settings.effort, "reviewer")
        self.assert_model(page, ordinary, "gpt-6.2-sol", "high", "workers")
        self.assertNotIn('id="model-count-gpt-6.2-astra-xhigh-workers"', page)
        self.assertNotIn('id="model-count-claude-sonnet-fixture-medium-workers"', page)
        after = self.accounts_page(
            (reviewer, "workers", accounts.ObservedSessionModel("claude-sonnet-fixture", review.settings.effort)),
            (ordinary, "workers", accounts.ObservedSessionModel("gpt-6.2-sol", "high")),
        )
        self.assertNotIn('data-model-sort="designer"', after)
        self.assert_model(after, reviewer, "claude-sonnet-fixture", review.settings.effort, "reviewer")
        self.assert_model(after, ordinary, "gpt-6.2-sol", "high", "workers")

    def document_worker(self, name: str, role: staff.WorkerRole, family: staff.NativeFamily, home: Path) -> staff.StaffRow:
        return staff.StaffRow(staff.StaffId(str(uuid4())), "worker", f"i1716-pilot-{name}", staff.ReportsTo(self.unit.id),
                              current_session=staff.StaffId(str(uuid4())), role=staff.KnownWorkerRole(role),
                              home=staff.SessionHome(home), ownership=staff.RecordedOwnership(1, family, "natedev"))

    def test_unit_family_switch_preserves_its_run_and_proves_continuation_once(self) -> None:
        scope = moves.ProfileMoveScope("units", self.unit.id)
        target = moves.ProfileMoveTarget("astra", "xhigh")
        request = uuid4().hex
        destination = staff.StaffId(str(uuid4()))
        account = accounts.CodexWorkersAccount("codex2", self.root / ".codex2")
        prompts: list[str] = []
        receipt = self.root / "continuation.txt"

        def prompt(pane: str, text: str, *, target: str) -> None:
            self.assertEqual((pane, target), ("pilot-pane", destination))
            self.assertIn(f"session:{self.unit.current_session} --since-compaction", text)
            self.assertIn(f"Use the saved run at {self.root / 'run'}.", text)
            self.assertIn("Resume the unit with /unit:direct.", text)
            prompts.append(text)
            _ = receipt.write_text("user:\n" + text)

        def transcript_entries(path: Path, _seen: set[str]) -> list[str]:
            return [path.read_text()] if path.exists() else []

        def start(launch: restart.ProfileSwitchLaunch, pane: str, _client: herdr.Herdr, *,
                  started_at: datetime) -> restart.ProvedSwitchDestination:
            self.assertEqual(launch.home.path, account.home)
            self.assertIn("gpt-6.2-astra", launch.arguments)
            self.assertIn('model_reasoning_effort="xhigh"', launch.arguments)
            self.assertNotIn("resume", launch.arguments)
            proof = staff.NativeOwnerStart("codex", "natedev", started_at)
            return restart.ProvedSwitchDestination(destination, pane, proof)

        with (patch.object(accounts, "check_profile_switch_account", return_value=account),
              patch.object(stop_resume, "preflight_profile_switch"),
              patch.object(stop_resume, "export_profile_switch"),
              patch("scripts.backup.state_backup_peer.restore_for_switch"),
              patch.object(stop_resume, "stop", return_value=stop_resume.Stopped(self.unit.current_session, 1)) as stop,
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(herdr, "shared_session", return_value="pilot"),
              patch.object(herdr, "Herdr", return_value=Mock(spec=herdr.Herdr, prompt=prompt)),
              patch.object(pane_launch, "staff_admitted"),
              patch.object(restart, "profile_switch_pane", return_value="pilot-pane"),
              patch.object(restart, "start_profile_destination", side_effect=start) as native_start,
              patch.object(session_folder, "launch_folder", return_value=self.root / "sessions"),
              patch.object(worker_admission, "codex_transcript_source", return_value=receipt),
              patch.object(worker_admission, "transcript_entries", side_effect=transcript_entries)):
            preview = accounts.preview_move(scope, target, request)
            self.assertEqual((preview["eligible"], preview["account"]), (True, "codex2"), preview)
            result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
            self.assertEqual((result.exit_code, result.report.get("status")), (0, "confirmed"), result.report)
            self.assertEqual(accounts.apply_move(preview["preview_id"], request, scope=scope, target=target), result)
        stop.assert_called_once_with(self.unit.current_session, "claude")
        native_start.assert_called_once()
        self.assertEqual(len(prompts), 1)
        owner = staff.resolve_owner(staff.local_snapshot(), self.unit.id)
        assert isinstance(owner, staff.StaffOwner), owner
        self.assertEqual((owner.native_session, owner.family, owner.generation), (destination, "codex", 2))
        self.assertEqual(owner.row.run, self.unit.run)
        self.assertIs(moves.read_member_move_claims(self.unit.id).admitted, moves.NoAdmittedMemberMove.NONE)
        page = self.accounts_page((owner.row, "units", accounts.ObservedSessionModel("gpt-6.2-astra", "xhigh")))
        self.assert_model(page, owner.row, "gpt-6.2-astra", "xhigh", "units")


def accounts_row(label: str, folder: Path) -> accounts.StatusRow:
    now = datetime.now(timezone.utc)
    return accounts.StatusRow(label, "claude" if label.startswith("claude") else "codex", str(folder),
                              "pilot@example.invalid", (), 60, accounts.StatusUnavailable(), 0, "no", False,
                              now, agent_accounts.UsageReadOutcome.OK, now)


if __name__ == "__main__":
    _ = unittest.main()
