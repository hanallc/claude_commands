"""Check the approved queue move command with private admission state (List 408)."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import os
import unittest
from unittest import mock
from typing import cast, override

from scripts.build_queue import admission_protocol as wire, admission_records as records
from scripts.build_queue import admission_service, build_queue, person_actions, queue_snapshot
from scripts.production import staff
from scripts.build_queue.admission_test_support import AdmissionFixture, InjectedCrash
from scripts.lint import memory_admit
from scripts.message import unit_labels

WORDS = person_actions.WordsApproval()
NO_WORDS = "build queue: --words is required: pass nate's words; the queue did not change\n"


class QueueTests(unittest.TestCase):
    fixture: AdmissionFixture = cast(AdmissionFixture, cast(object, None))
    member: staff.StaffRow = cast(staff.StaffRow, cast(object, None))

    @override
    def setUp(self) -> None:
        self.fixture = self.enterContext(AdmissionFixture())
        self.enterContext(mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": ""}))
        self.member = staff.StaffRow(staff.StaffId("natemerge-id"), "unit", "natemerge", staff.StaffRoot(),
                                     current_session=staff.StaffId("merge-session"))
        _ = self.enterContext(mock.patch.object(staff, "local_snapshot",
                                                return_value=staff.StaffSnapshot((self.member,))))
        self.fixture.free(0)
        self.fixture.hold_starts()

    def waiter(self, pid: int, unit: str, *, session_id: str | None = None) -> wire.AdmitRequest:
        owner = self.fixture.fixture_owner(pid, str(pid))
        request = self.fixture.request(owner=owner)
        request = replace(request, identity=replace(request.identity, name="recorded-" + unit,
            unit=unit, folder=f"/fixture/tree-{pid}",
            session_id=request.identity.session_id if session_id is None else session_id))
        _ = self.fixture.server.handle_request(request)
        return request

    def key(self, request: wire.AdmitRequest) -> str:
        key = self.fixture.server.waiters[request.episode].row.get("move_id", "")
        assert key
        return key

    def save_for(self, request: wire.AdmitRequest, name: str) -> person_actions.PersonAction:
        action = person_actions.PersonAction(name, person_actions.MoveRun(self.key(request), 3, WORDS, 1),
            request.identity.unit, "actor", "", self.fixture.clock.now(), "urgent")
        person_actions.save_action(self.fixture.state_dir, action)
        return action

    def actions(self) -> list[person_actions.PersonAction]:
        return [action for _, action in person_actions.pending_actions(self.fixture.state_dir, 0)]

    def applied(self) -> dict[str, person_actions.AppliedMove]:
        return self.fixture.server.moves.moves

    def refusals(self) -> list[tuple[str, str]]:
        return [(refusal.id, refusal.reason) for refusal in self.fixture.server.moves.refusals]

    def move_output(self, *words: str) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with (mock.patch("sys.argv", ["build_queue.py", *words]),
              redirect_stdout(output), redirect_stderr(errors)):
            status = build_queue.main()
        return status, output.getvalue(), errors.getvalue()

    def test_bare_move_prints_usage_and_the_builds_page_link(self) -> None:
        from scripts.build_queue import memory_feed

        for arguments in ((), ("--help",)):
            with (self.subTest(arguments=arguments),
                  mock.patch.object(memory_feed, "page_url", return_value="https://fixture/builds"),
                  mock.patch.object(queue_snapshot, "read_queue_snapshot") as read):
                self.assertEqual(self.move_output(*arguments),
                                 (0, f"{build_queue.USAGE}\nhttps://fixture/builds\n", ""))
                read.assert_not_called()

    def test_move_with_words_saves_when_the_service_is_stopped_and_applies_on_restart(self) -> None:
        head = self.waiter(100, "head")
        request = self.waiter(200, "berth")
        selected = self.key(request)
        self.fixture.server.close()
        self.assertFalse(self.fixture.socket_path.exists())
        with (mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "actor-id"}),
              mock.patch("time.time", return_value=123.0)):
            status, output, errors = self.move_output("2", "--words", "urgent, move berth")
        self.assertEqual((status, errors), (0, ""))
        action, = self.actions()
        self.assertEqual(output, f"build queue: recorded {action.id}\n")
        self.assertEqual(action, person_actions.PersonAction(action.id, person_actions.MoveRun(selected, 2, WORDS, 1),
            "berth", "actor-id", "", 123.0, "urgent, move berth"))
        self.assertEqual(admission_service.read_state(self.fixture.state_dir).moves, person_actions.MoveProgress())
        self.fixture.restart()
        # The saved places keep the move key while the live waiters reconnect.
        for each in (head, request):
            _ = self.fixture.server.handle_request(each)
        _ = self.fixture.server.run_pass()
        self.assertEqual(self.fixture.queue_pids(), [200, 100])
        self.assertEqual(self.applied(), {selected: person_actions.AppliedMove(action.id, "berth", "actor-id", "",
            "urgent, move berth", WORDS, 2, 123.0, 1)})
        self.assertEqual(person_actions.action_status(self.fixture.state_dir), ())

    def test_move_records_the_askers_staff_id_and_needs_words_except_in_a_plain_shell(self) -> None:
        _ = self.waiter(100, "head")
        _ = self.waiter(200, "hana")
        for claude, codex, result in (("merge-session", "", ("merge-session", "natemerge-id", "urgent")),
                                      ("", "lone-session", NO_WORDS),
                                      ("", "", ("user", "", records.PLAIN_SHELL_WORDS))):
            with (self.subTest(claude=claude, codex=codex),
                  mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": claude, "CODEX_THREAD_ID": codex})):
                before = self.actions()
                arguments = ("2", "--words", "urgent") if claude else ("2",)
                status, output, errors = self.move_output(*arguments)
                if isinstance(result, str):
                    self.assertEqual((status, output, errors), (3, result, ""))
                    self.assertEqual(self.actions(), before)
                    continue
                action = self.actions()[-1]
                self.assertEqual((status, output, errors), (0, f"build queue: recorded {action.id}\n", ""))
                self.assertEqual((action.actor, action.agent, action.words), result)

    def test_pass_applies_records_in_file_order_and_restart_applies_none_twice(self) -> None:
        head = self.waiter(100, "head")
        tail = self.waiter(200, "tail")
        other = self.waiter(300, "other")
        for name, request in (("first", other), ("second", tail), ("repeat", other)):
            _ = self.save_for(request, name)
        self.assertEqual(self.applied(), {})
        _ = self.fixture.server.run_pass()
        # A new move of the same run replaces its earlier move.
        self.assertEqual({key: move.id for key, move in self.applied().items()},
                         {self.key(other): "repeat", self.key(tail): "second"})
        self.assertEqual(self.refusals(), [])
        self.assertEqual(self.fixture.queue_pids()[-1], 100)
        state = admission_service.read_state(self.fixture.state_dir)
        journal = self.fixture.state_dir / person_actions.JOURNAL_NAME
        self.assertEqual(state.moves.offset, journal.stat().st_size)
        order = self.fixture.queue_pids()
        self.fixture.restart()
        self.assertEqual(admission_service.read_state(self.fixture.state_dir).moves, state.moves)
        for each in (head, tail, other):
            _ = self.fixture.server.handle_request(each)
        _ = self.fixture.server.run_pass()
        self.assertEqual(self.fixture.queue_pids(), order)
        self.assertEqual(self.fixture.server.moves, state.moves)

    def test_restart_applies_the_tail_after_the_state_write(self) -> None:
        first = self.waiter(200, "first")
        second = self.waiter(300, "second")
        _ = self.save_for(first, "first")
        _ = self.save_for(second, "second")
        self.fixture.fault.stage = "after_state_write"
        with self.assertRaises(InjectedCrash):
            _ = self.fixture.server.run_pass()
        self.assertEqual([move.id for move in admission_service.read_state(self.fixture.state_dir).moves.moves.values()],
                         ["first"])
        self.fixture.restart()
        self.assertEqual([move.id for move in self.applied().values()], ["first", "second"])
        self.assertEqual(person_actions.action_status(self.fixture.state_dir), ())

    def test_move_for_a_departed_run_keeps_the_refusal_after_restart(self) -> None:
        request = self.waiter(200, "demo")
        _ = self.save_for(request, "gone")
        self.fixture.end_fixture_owner(200)
        _ = self.fixture.server.run_pass()
        self.assertEqual(self.applied(), {})
        expected = (person_actions.ActionNotApplied("gone", "demo", "the run left the queue"),)
        self.assertEqual(person_actions.action_status(self.fixture.state_dir), expected)
        self.fixture.restart()
        self.assertEqual(person_actions.action_status(self.fixture.state_dir), expected)

    def test_a_move_ends_when_its_run_leaves_the_queue(self) -> None:
        _ = self.waiter(100, "head")
        request = self.waiter(200, "demo")
        _ = self.save_for(request, "moved")
        _ = self.fixture.server.run_pass()
        self.assertEqual(list(self.applied()), [self.key(request)])
        self.fixture.end_fixture_owner(200)
        _ = self.fixture.server.run_pass()
        self.assertEqual(self.applied(), {})
        self.fixture.restart()
        self.assertEqual(self.applied(), {})

    def test_move_passes_a_dash_selector_as_one_value(self) -> None:
        with (mock.patch.object(records, "queue_command_actor", return_value="showrunner"),
              mock.patch.object(build_queue, "move", return_value=0) as run):
            self.assertEqual(self.move_output("-x", "--words", "urgent"), (0, "", ""))
        run.assert_called_once_with("-x", WORDS, "showrunner", "urgent", 1)

    def test_unmatched_selector_refuses_without_a_record(self) -> None:
        with mock.patch.object(unit_labels, "unit_labels_for", return_value={}):
            self.assertEqual(self.move_output("missing"), (3, "build queue: no waiting run matches missing\n", ""))
        self.assertEqual(self.actions(), [])

    def test_move_finds_a_kept_place_by_number_session_and_folder(self) -> None:
        """List 835: the caller finds its kept place with the same lookups that find its waiting run."""
        _ = self.waiter(100, "head")
        worker = self.waiter(200, "worker")
        published = queue_snapshot.read_view_snapshot(self.fixture.state_dir)
        now = self.fixture.clock.now()
        kept = records.HeldPlace("queue", "fixture", "lint", now, now, now + 60, "4242-99", ("natedev",), 1,
                                 "failed", position=2, move_id="kept-id", session_id="kept-session",
                                 folder="/fixture/kept-tree")
        reading = replace(published.reading, held_places=(kept,))
        queue_snapshot.write_view_snapshot(self.fixture.state_dir, published.written_at, published.fresh_until,
                                          wire.encode_reply(wire.ViewReply(reading)).encode())
        self.fixture.server.held_places = (kept,)
        outputs: list[str] = []
        with mock.patch.object(unit_labels, "unit_labels_for", return_value={}):
            for selector in ("2", "kept-session", "/fixture/kept-tree", "kept-tree", "3"):
                with self.subTest(selector=selector):
                    status, output, errors = self.move_output(selector)
                    self.assertEqual((status, errors), (0, ""))
                    outputs.append(output)
        self.assertEqual(outputs, [f"build queue: recorded {each.id}\n" for each in self.actions()])
        *kept_moves, last = self.actions()
        self.assertEqual([(each.action, each.unit) for each in kept_moves],
                         [(person_actions.MoveRun("kept-id", 2, WORDS, 1), "queue")] * 4)
        self.assertEqual((last.action, last.unit), (person_actions.MoveRun(self.key(worker), 3, WORDS, 1), "worker"))
        _ = self.fixture.server.run_pass()
        self.assertEqual(set(self.applied()), {"kept-id", self.key(worker)})
        self.assertEqual(self.refusals(), [])

    def test_move_requires_exactly_one_selector(self) -> None:
        for selectors in (("berth", "other"), ("two words",), ("--run", "1"), ("1", "--words", "a", "--grant", "g")):
            with self.subTest(selectors=selectors):
                self.assertEqual(self.move_output(*selectors)[0], 3)
        self.assertEqual(self.actions(), [])

    def test_selectors_record_the_selected_run_and_unit(self) -> None:
        _ = self.waiter(100, "head")
        tail = self.waiter(200, "tail")
        labels = {tail.identity.session_id: unit_labels.UnitLabels("worker", unit="roster-tail")}
        with mock.patch.object(unit_labels, "unit_labels_for", return_value=labels) as read_roster:
            self.assertEqual(self.move_output("2")[0], 0)
            read_roster.assert_not_called()
            for selector in (tail.identity.session_id, "worker", "/fixture/tree-200", "tree-200"):
                with self.subTest(selector=selector):
                    self.assertEqual(self.move_output(selector)[0], 0)
        self.assertEqual([(action.action, action.unit) for action in self.actions()],
                         [(person_actions.MoveRun(self.key(tail), 2, WORDS, 1), "tail")] * 5)

    def test_move_records_the_named_place_and_refuses_a_bad_place_or_a_place_on_a_grant(self) -> None:
        _ = self.waiter(100, "head")
        _ = self.waiter(200, "middle")
        tail = self.waiter(300, "tail")
        with mock.patch.object(unit_labels, "unit_labels_for", return_value={}):
            bad_place = "build move: --place {} is not a place; give the place number that the Builds page shows\n"
            for arguments, output in ((("3", "--place", "0"), bad_place.format(0)),
                                      (("3", "--place", "x"), bad_place.format("x")),
                                      (("grant", "producer", "--units", "tail", "--count", "1", "--place", "2",
                                        "--words", "nate: grant"), build_queue.USAGE + "\n")):
                with self.subTest(arguments=arguments):
                    self.assertEqual(self.move_output(*arguments), (3, output, ""))
            self.assertEqual(self.actions(), [])
            self.assertEqual(self.move_output("3", "--place", "2")[0], 0)
        action, = self.actions()
        self.assertEqual((action.action, action.unit), (person_actions.MoveRun(self.key(tail), 3, WORDS, 2), "tail"))
        _ = self.fixture.server.run_pass()
        self.assertEqual(self.fixture.queue_pids(), [100, 300, 200])
        self.assertEqual(self.applied()[self.key(tail)].to_place, 2)

    def test_move_uses_the_session_label_when_the_waiter_has_no_unit(self) -> None:
        waiter = self.waiter(100, "")
        session = waiter.identity.session_id
        with mock.patch.object(memory_admit, "session_units",
                               return_value={session: unit_labels.UnitLabels("worker", unit="roster-unit")}) as read:
            self.assertEqual(self.move_output("1")[0], 0)
        read.assert_called_once_with([session])
        action, = self.actions()
        self.assertEqual((action.action, action.unit), (person_actions.MoveRun(self.key(waiter), 1, WORDS, 1), "roster-unit"))

    def test_waiter_with_no_session_or_unit_moves_to_the_head(self) -> None:
        _ = self.waiter(100, "head")
        _ = self.waiter(200, "", session_id="")
        with mock.patch.object(memory_admit, "session_units") as read:
            self.assertEqual(self.move_output("2")[0], 0)
            read.assert_not_called()
            _ = self.fixture.server.run_pass()
        self.assertEqual(self.fixture.queue_pids(), [200, 100])

    def test_a_grant_approves_its_agents_moves_until_its_count_ends_or_it_is_revoked(self) -> None:
        _ = self.waiter(100, "head")
        _ = self.waiter(200, "hana")
        _ = self.waiter(300, "hana")
        _ = self.waiter(400, "cables")
        status, output, _ = self.move_output("grant", "natemerge-id", "--units", "hana", "--count", "1",
                                             "--words", "natemerge may move hana once")
        self.assertEqual(status, 0)
        grant = output.removeprefix("build queue: recorded ").strip()
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "merge-session"}):
            for selector in ("2", "3", "4"):
                self.assertEqual(self.move_output(selector, "--grant", grant)[0], 0)
            # A move with no words and no grant is refused in a session.
            self.assertEqual(self.move_output("2"), (3, NO_WORDS, ""))
        _ = self.fixture.server.run_pass()
        moved, = self.applied().values()
        self.assertEqual((moved.unit, moved.agent, moved.words, moved.approval),
                         ("hana", "natemerge-id", "natemerge may move hana once", person_actions.GrantApproval(grant)))
        self.assertEqual([reason for _, reason in self.refusals()],
                         ["the grant has no moves left", "the grant does not name unit cables"])
        self.assertEqual(self.fixture.server.moves.grants[grant].used, 1)
        self.assertEqual(self.move_output("revoke", grant, "--words", "stop")[0], 0)
        self.assertEqual(self.move_output("grant", "natemerge-id", "--units", "cables", "--count", "5",
                                          "--words", "cables too")[0], 0)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "merge-session"}):
            self.assertEqual(self.move_output("4", "--grant", grant)[0], 0)
        _ = self.fixture.server.run_pass()
        self.assertEqual(self.refusals()[-1][1], "the grant was revoked")
        self.fixture.restart()
        self.assertEqual(self.fixture.server.moves.grants[grant].used, 1)
        self.assertNotIsInstance(self.fixture.server.moves.grants[grant].revoked_at, person_actions.NotRevoked)

    def test_a_grant_needs_units_an_end_or_count_and_a_staff_agent(self) -> None:
        for arguments, text in (
            (("grant", "natemerge-id", "--count", "1"), "build move: a grant needs --units\n"),
            (("grant", "natemerge-id", "--units", "hana"), "build move: a grant needs --end or --count\n"),
            (("grant", "nobody", "--units", "hana", "--count", "1"), "build move: no staff member nobody\n"),
            (("grant", "natemerge-id", "--units", "hana", "--count", "0"), "build move: --count must be 1 or more\n"),
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.move_output(*arguments), (3, text, ""))
        self.assertEqual(self.actions(), [])

    def test_move_without_a_published_order_reports_unavailable(self) -> None:
        (self.fixture.state_dir / "queue.json").unlink()
        (self.fixture.state_dir / queue_snapshot.VIEW_NAME).unlink()
        self.assertEqual(self.move_output("1"),
                         (2, "", "build queue: a numeric selector requires the published queue view\n"))
        self.assertEqual(self.actions(), [])

    def test_numeric_move_requires_the_published_view(self) -> None:
        _ = self.waiter(100, "head")
        worker = self.waiter(200, "worker")
        (self.fixture.state_dir / queue_snapshot.VIEW_NAME).unlink()
        self.assertEqual(self.move_output("2"),
                         (2, "", "build queue: a numeric selector requires the published queue view\n"))
        self.assertEqual(self.actions(), [])
        with mock.patch.object(unit_labels, "unit_labels_for", return_value={}):
            self.assertEqual(self.move_output(worker.identity.folder)[0], 0)
        action, = self.actions()
        self.assertEqual((action.action, action.unit), (person_actions.MoveRun(self.key(worker), 2, WORDS, 1), "worker"))


class ServiceQueryTests(unittest.TestCase):
    def test_queue_read_returns_the_private_services_exact_reading(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.free(0)
            fixture.hold_starts()
            _ = fixture.server.handle_request(fixture.request())
            reply = fixture.server.handle_request(wire.ViewRequest())[0]
            assert isinstance(reply, wire.ViewReply)
            with fixture.serving():
                self.assertEqual(memory_admit.queue_read(), reply.reading)


if __name__ == "__main__":
    _ = unittest.main()
