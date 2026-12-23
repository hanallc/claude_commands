"""Live account moves keep one claim from the stop through the launch."""
from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import cast
from unittest.mock import patch

from scripts.accounts import accounts, moves, role_map, test_accounts, test_moves, test_stop_move
from scripts.agents import member_launch, stop_results, stop_resume, test_stop_resume
from scripts.herdr import herdr
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.production import staff
from scripts.production.staff_test_support import fixture_runtime_id


class SingleMovePathTests(unittest.TestCase):
    def check_claim(self, row: staff.StaffRow, account: str) -> None:
        claim = moves.read_member_move_claims(row.id).admitted
        assert isinstance(claim, moves.MemberMoveClaim), (row.kind, claim)
        self.assertEqual(claim.request.account, account)

    def check_finished(self, row: staff.StaffRow) -> None:
        self.assertIs(moves.read_member_move_claims(row.id).admitted, moves.NoAdmittedMemberMove.NONE)

    def test_native_hand_move_holds_the_claim_during_the_stop(self) -> None:
        for kind in ("unit", "showrunner", "producer"):
            with self.subTest(kind=kind), ExitStack() as scope:
                native = set_up_fixture(scope.callback, test_moves.NativeGroupAdmissionTests())
                fixture = set_up_fixture(scope.callback, test_stop_move.StopMoveTests())
                row = native.unit(fixture, "orchard")
                if kind == "showrunner" or kind == "producer":
                    row = replace(row, kind=kind, parent=staff.STAFF_ROOT, unit_type=staff.NotUnit(),
                                  worktree=staff.WORKTREE_UNFILLED)
                    write_text_atomic(fixture.staff_file, json.dumps({"schema": 2, "rows": [row.to_json()]}))
                _ = accounts.set_group_account(moves.member_group(row), "claude5", why="Initial selection.")
                with native.native_attempts(fixture.home, row, source="claude6",
                                            after_signal=lambda: self.check_claim(row, "claude4")) as starts:
                    result = accounts.move(row.current_session, "claude4")
                self.assertIsInstance(result, accounts.MoveStarted, result)
                self.assertEqual(starts, ["claude4"])
                self.check_finished(row)

    def test_pane_worker_holds_the_claim_during_the_stop(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests())
        worker = fixture.worker("editor")
        fixture.dispatch(worker)
        _ = accounts.set_group_account("showrunners", "claude1", why="Initial selection.")

        def stop(row: staff.StaffRow, client: herdr.Herdr, *, deadline: float) -> bool:
            self.check_claim(worker, "claude2")
            return fixture.stop_worker(row, client, deadline=deadline)

        fixture.stop.side_effect = stop
        result = fixture.move("claude2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([launch[2]["CLAUDE_CONFIG_DIR"] for launch in fixture.world.requests],
                         [str(fixture.root / ".claude2")])
        self.check_finished(worker)

    def test_paused_director_starts_under_the_claim(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_stop_resume.StopResumeTests())

        def start(*_args: object, **_kwargs: object) -> str:
            row = staff.local_snapshot().by_current_session(fixture.entry["session_id"])
            assert row is not None
            self.check_claim(row, "claude4")
            return ""

        fixture.start.side_effect = start
        fixture.check_paused_move_prompt("claude", "claude3", "claude4", "move")

    def test_hand_move_supersedes_the_group_and_the_next_group_replaces_the_pin(self) -> None:
        native = set_up_fixture(self.addCleanup, test_moves.NativeGroupAdmissionTests())
        fixture = set_up_fixture(self.addCleanup, test_stop_move.StopMoveTests())
        row = native.unit(fixture, "orchard")
        identity = row.current_session
        batch, later = "a" * 32, "b" * 32
        _ = accounts.set_group_account("units", "claude5", why="First group.", move_id=batch)
        moves.write_latest_request(identity, moves.LatestMoveRequest(batch, "group:units"), name=row.name)
        fence = moves.read_group_admission_fence(batch, row.id, identity, "")
        self.assertIsInstance(moves.admit_group_member(fence, "claude5"), moves.MemberMoveClaim)
        with native.native_attempts(fixture.home, row, source="claude6") as starts:
            hand = accounts.move(identity, "claude4")
            self.assertIsInstance(hand, accounts.MoveStarted, hand)
            self.check_finished(row)
            self.assertEqual(fixture.host_command(("member-pin-read", row.id, "units")).strip(), "claude4")
            _ = accounts.set_group_account("units", "claude6", why="Later group.", move_id=later)
            result, = stop_resume.move_sessions([identity], "claude6", why="Later group.",
                                                 intent=moves.SelectedGroupMove("units", later, later))
            self.assertIsInstance(result, stop_results.ClaudeUp, result)
        self.assertEqual(starts, ["claude4", "claude6"])
        self.assertEqual(fixture.host_command(("member-pin-read", row.id, "units")).strip(), "")
        self.check_finished(row)

    def test_retry_does_not_reverse_a_later_hand_move(self) -> None:
        for admitted in (True, False):
            with self.subTest(admitted=admitted), ExitStack() as scope:
                native = set_up_fixture(scope.callback, test_moves.NativeGroupAdmissionTests())
                fixture = set_up_fixture(scope.callback, test_stop_move.StopMoveTests())
                row = native.unit(fixture, "orchard")
                identity = row.current_session
                _ = accounts.set_group_account("units", "claude5", why="Initial selection.")
                if admitted:
                    with native.native_attempts(fixture.home, row, source="claude6", unavailable="claude3") as failed:
                        _ = accounts.move(identity, "claude3")
                    self.assertEqual(failed, ["claude3"])
                    self.check_claim(row, "claude3")
                else:
                    moves.write_latest_request(identity, moves.LatestMoveRequest("a" * 32, "claude3"), name=row.name)
                with (native.native_attempts(fixture.home, row, source="claude6" if admitted else "claude4", initially_stopped=admitted) as starts,
                      redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
                    result = accounts.move(identity, "claude4")
                    self.assertIsInstance(result, accounts.MoveStarted, result)
                    self.assertEqual(stop_resume.main(["retry"]), 0, errors.getvalue())
                    self.assertEqual(starts, ["claude4"] if admitted else [])
                self.assertIsInstance(moves.read_latest_request(identity), moves.NoLatestMoveRequest)
                self.check_finished(row)

    def test_peer_hand_retry_uses_the_current_selection_after_a_failed_launch(self) -> None:
        native = set_up_fixture(self.addCleanup, test_moves.NativeGroupAdmissionTests())
        fixture = set_up_fixture(self.addCleanup, test_stop_move.StopMoveTests())
        row = native.unit(fixture, "orchard")
        _ = accounts.set_group_account("units", "claude5", why="Initial selection.")
        peer = fixture.home / "peer"
        peer.mkdir()
        with (patch.dict(os.environ, {"HOME": str(peer), "XDG_STATE_HOME": str(peer / "state")}),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=fixture.host_command)):
            with native.native_attempts(fixture.home, row, source="claude6", unavailable="claude3") as failed:
                _ = accounts.move(row.current_session, "claude3")
            self.assertEqual(failed, ["claude3"])
            self.check_claim(row, "claude3")
            with (patch.dict(os.environ, {"HOME": str(fixture.home), "XDG_STATE_HOME": str(fixture.home / "state")}),
                  patch.object(role_map, "is_role_map_host", return_value=True)):
                _ = accounts.set_group_account("units", "claude4", why="New selection.")
            with (native.native_attempts(fixture.home, row, source="claude6", initially_stopped=True) as starts,
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(stop_resume.main(["retry"]), 0, errors.getvalue())
            self.assertEqual(starts, ["claude3"])
            self.assertIn("The retry resumes the original move request.", output.getvalue())
            self.check_finished(row)

    def test_flat_pin_launch_after_the_workers_pin_is_cleared(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests())
        row = fixture.worker()
        fixture.dispatch(row)
        _ = accounts.set_group_account("showrunners", "claude5", why="Initial selection.")
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex1", "Initial pool.",
                                                      datetime.now(timezone.utc).isoformat()))
        for arguments in (("showrunners", "claude4"), ("workers", "codex2", "rollback"), ("workers", "codex1")):
            self.assertEqual(accounts.main(["member-pin-write", row.id, *arguments]), 0)
        path = role_map.groups_file()
        document = cast(dict[str, object], json.loads(path.read_text()))
        pins = cast(dict[str, dict[str, object]], document["member_pins"])
        for pin in pins.values():
            _ = pin.pop("families", None)
        write_text_atomic(path, json.dumps(document))
        self.assertEqual(member_launch.configured_launch(row.id).account.label, "claude4")

    def test_authority_uses_the_staff_kind_for_claim_commands(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_stop_move.StopMoveTests())
        native = test_moves.NativeGroupAdmissionTests
        row = native.unit(fixture, "orchard")
        trial_id = staff.native_id(fixture_runtime_id("garden"))
        trial = native.write_unit(fixture, native.private_staff(fixture).rows,
                                  replace(row, kind="test_unit", name="garden", id=trial_id, current_session=trial_id,
                                          worktree=staff.WorktreeUnfilled()))
        _ = accounts.set_group_account("units", "claude5", why="Initial selection.")
        test_moves.set_test_account("claude4")
        self.assertEqual(fixture.host_command(("member-pin-read", trial.id, "units", "test-role")).strip(), "claude4")
        with redirect_stderr(io.StringIO()) as error:
            self.assertEqual(accounts.main(["member-pin-write", trial.id, "units", "claude5", "test-role", "move", ""]), 2)
        self.assertIn("the claude test account is claude4", error.getvalue())
        command = ["member-pin-write", row.id, "units", "claude4", "test-role", "move", ""]
        self.assertEqual(accounts.main(command), 0)
        self.assertEqual(fixture.host_command(("member-pin-read", row.id, "units", "test-role")).strip(), "claude4")

    def test_retained_codex_pool_retry_claims_the_explicit_destination_before_the_stop(self) -> None:
        native = set_up_fixture(self.addCleanup, test_moves.NativeGroupAdmissionTests())
        fixture = set_up_fixture(self.addCleanup, test_stop_move.StopMoveTests())
        identity = staff.native_id(fixture_runtime_id("retained-producer"))
        row = staff.StaffRow(identity, "producer", "producer", staff.STAFF_ROOT,
                             current_session=identity, home=staff.SessionHome(fixture.home / ".codex1"))
        write_text_atomic(fixture.staff_file, json.dumps({"schema": 2, "rows": [row.to_json()]}))
        batch = "a" * 32
        moves.write_latest_request(identity, moves.LatestMoveRequest(batch, "codex2", explicit_group_scope=True), name=row.name)
        fence = moves.read_group_admission_fence(batch, row.id, identity, "")
        claim = moves.admit_group_member(fence, "codex2", workers_pool=True)
        assert isinstance(claim, moves.MemberMoveClaim)
        self.assertEqual(moves.supersede_group_member_move(row.id, identity), claim.request)
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex3", "New pool.",
                                                      datetime.now(timezone.utc).isoformat()))
        with (native.native_attempts(fixture.home, row, source="codex1", family="codex",
                                     after_signal=lambda: self.check_claim(row, "codex2")) as starts,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(stop_resume.main(["retry", batch, identity]), 0, errors.getvalue())
        self.assertEqual(starts, ["codex2"])
        self.check_finished(row)

    def test_group_retry_after_source_stop_sends_one_continuation(self) -> None:
        native = set_up_fixture(self.addCleanup, test_moves.NativeGroupAdmissionTests())
        fixture = set_up_fixture(self.addCleanup, test_stop_move.StopMoveTests())
        row = native.unit(fixture, "orchard")
        identity = row.current_session
        batch = "a" * 32
        _ = accounts.set_group_account("units", "claude5", why="Move directors.", move_id=batch)
        with native.native_attempts(fixture.home, row, source="claude6", unavailable="claude5") as failed:
            result, = stop_resume.move_sessions([identity], "claude5", why="Move directors.",
                                                 intent=moves.SelectedGroupMove("units", batch, batch))
            self.assertIsInstance(result, stop_results.ResumePending, result)
        self.assertEqual(failed, ["claude5"])
        self.check_claim(row, "claude5")
        prompts: list[str] = []
        with (native.native_attempts(fixture.home, row, source="claude6", initially_stopped=True,
                                     continuations=prompts) as starts,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(stop_resume.main(["retry", batch, identity]), 0, errors.getvalue())
        self.assertEqual(starts, ["claude5"])
        prompt, = prompts
        self.assertIn("moved from claude6 to claude5", prompt)
        self.assertIn("Continue where you stopped.", prompt)
        self.check_finished(row)

    def test_new_peer_uses_the_base_commands_after_the_old_authority_refuses(self) -> None:
        for clear in (False, True):
            with self.subTest(clear=clear), ExitStack() as scope:
                self.check_old_authority(scope, clear=clear)

    def check_old_authority(self, scope: ExitStack, *, clear: bool) -> None:
        native = set_up_fixture(scope.callback, test_moves.NativeGroupAdmissionTests())
        fixture = set_up_fixture(scope.callback, test_stop_move.StopMoveTests())
        row = native.unit(fixture, "orchard")
        identity = row.current_session
        batch = "a" * 32
        _ = accounts.set_group_account("units", "claude5", why="Move directors.", move_id=batch)
        peer = fixture.home / "peer"
        peer.mkdir()
        commands: list[tuple[str, ...]] = []

        def old_authority(arguments: tuple[str, ...], *, record_timeout: bool = True) -> str:
            del record_timeout
            commands.append(arguments)
            with test_moves.old_pin_authority(arguments):
                return fixture.host_command(arguments)

        with (patch.dict(os.environ, {"HOME": str(peer), "XDG_STATE_HOME": str(peer / "state")}),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=old_authority)):
            with native.native_attempts(fixture.home, row, source="claude6", unavailable="claude5"):
                result, = stop_resume.move_sessions([identity], "claude5", why="Move directors.",
                                                     intent=moves.SelectedGroupMove("units", batch, batch))
                self.assertIsInstance(result, stop_results.ResumePending, result)
            if clear:
                self.assertEqual(moves.clear_moves(batch), 1)
            prompts: list[str] = []
            with (native.native_attempts(fixture.home, row, source="claude6", initially_stopped=True,
                                         continuations=prompts) as starts,
                  redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(stop_resume.main(["retry"]), 0, errors.getvalue())
                hand = accounts.move(identity, "claude4")
                self.assertIsInstance(hand, accounts.MoveStarted, hand)
                self.assertEqual(starts, ["claude5", "claude4"])
                self.check_finished(row)
        self.assertIn(("group-move-check", "units", batch, batch), commands)
        self.assertIn(("member-pin-write", row.id, "units", "claude4"), commands)
        self.assertIn(("member-pin-read", row.id, "units", "test-role", "revision", "claude4"), commands)
        self.assertEqual(len(prompts), 2)
        self.assertIn("moved from claude5 to claude4", prompts[-1])

    def test_new_authority_keeps_the_old_peers_pin_through_clear_and_retry(self) -> None:
        native = set_up_fixture(self.addCleanup, test_moves.NativeGroupAdmissionTests())
        fixture = set_up_fixture(self.addCleanup, test_stop_move.StopMoveTests())
        row = native.unit(fixture, "orchard")
        identity = row.current_session
        batch = "a" * 32
        _ = accounts.set_group_account("units", "claude5", why="Move directors.", move_id=batch)
        self.assertEqual(fixture.host_command(("group-move-check", "units", batch, batch)), "")
        _ = fixture.host_command(("member-pin-write", row.id, "units", "claude4"))
        self.assertEqual(fixture.host_command(("member-pin-read", row.id, "units")).strip(), "claude4")
        moves.latest_request_path(identity).parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(moves.latest_request_path(identity), json.dumps({
            "request_id": batch, "name": row.name, "native_session": identity, "target": "claude4",
            "source_account": "claude6",
        }))
        at = datetime.now(timezone.utc)
        failure = moves.MemberMoveFailed(at, timedelta(), "Launch failed.", "claude4", stopped=True)
        member = moves.MoveMemberProgress(moves.MoveMember(row.id, row.name), failure, moves.MoveMemberKind.STAFF)
        progress = moves.MoveProgress(batch, "units", "claude4", "", moves.MoveInitiator.HAND, at, (member,))
        moves.finish_move_progress(moves.TrackedMove(progress, moves.own_claim_owner(), at))
        self.assertEqual(moves.clear_moves(batch), 1)
        prompts: list[str] = []
        with (native.native_attempts(fixture.home, row, source="claude6", initially_stopped=True,
                                     continuations=prompts) as starts,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(stop_resume.main(["retry"]), 0, errors.getvalue())
        self.assertEqual(starts, ["claude4"])
        prompt, = prompts
        self.assertIn("moved from claude6 to claude4", prompt)
        self.assertEqual(fixture.host_command(("member-pin-read", row.id, "units", "test-role")).strip(), "claude4")
        self.check_finished(row)
