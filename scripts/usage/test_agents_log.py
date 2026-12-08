"""Usage assignments survive concurrency, bad input, and historical backfill."""

from __future__ import annotations

import dataclasses
import io
import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.usage import agents_log
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.fork_test_support import ForkChild, ForkChildren
from scripts.production import staff
from scripts.production.staff_test_support import fixture_runtime_id


SCRIPT = Path(__file__).with_name("agents_log.py")
REPOSITORY = Path(__file__).resolve().parents[2]
AT = datetime(2026, 10, 11, 17, 30, tzinfo=timezone.utc)
ARCHIVED_THREAD = fixture_runtime_id("archived-thread")
LIVE_THREAD = fixture_runtime_id("live-thread")
FORMER_THREAD = fixture_runtime_id("former-thread")
CONTRACT_THREAD = fixture_runtime_id("contract-thread")
ADVERSARY_THREAD = fixture_runtime_id("adversary-thread")


class AgentsLogTests(unittest.TestCase):
    temporary: tempfile.TemporaryDirectory[str]  # pyright: ignore[reportUninitializedInstanceVariable]
    root: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    state: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    log_path: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state = self.root / "state"
        self.log_path = self.state / "agents.jsonl"
        self.enterContext(patch.dict(os.environ, {
            "USAGE_STATE_DIR": str(self.state), "STAFF_FILE": str(self.root / "staff.json"),
        }))

    def cli(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        # The CLI runs in the test process with the same environment, so a call starts no Python.
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            try:
                code = agents_log.main(list(arguments))
            except SystemExit as exit_status:
                code = exit_status.code if isinstance(exit_status.code, int) else 1
        return subprocess.CompletedProcess([str(SCRIPT), *arguments], code, output.getvalue(), errors.getvalue())

    def test_document_and_producer_roles_keep_the_ordinary_review_lens_states(self) -> None:
        self.state.mkdir()
        roles = {"ordinary": ("review", "contract"), "missing": ("review", ""),
                 "historical": ("review", "simplify"), "designer": ("designer", ""),
                 "reviewer": ("reviewer", ""), "producer": ("producer", "")}
        _ = self.log_path.write_text("".join(json.dumps({"id": identity, "role": role, "at": AT.isoformat(),
                                                        **({"lens": lens} if lens else {})}) + "\n"
                                            for identity, (role, lens) in roles.items()))
        log = agents_log.assignments(self.log_path)
        self.assertEqual(log.problems, ())
        self.assertEqual(log.assignments["ordinary"][0].review_lens, agents_log.KnownReviewLens("contract"))
        self.assertEqual(log.assignments["missing"][0].review_lens, agents_log.ReviewLensUnrecorded())
        self.assertEqual(log.assignments["historical"][0].review_lens, agents_log.HistoricalSimplifyLens())
        self.assertNotEqual(log.assignments["missing"][0], log.assignments["historical"][0])
        for identity in ("designer", "reviewer", "producer"):
            entry = log.assignments[identity][0]
            self.assertEqual(entry.role, identity)
            self.assertEqual(entry.review_lens, agents_log.LensNotApplicable())

    def cli_line(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        # One test keeps the real start, so the script entry and the lib/py start stay tested.
        return subprocess.run(
            [str(Path(__file__).resolve().parents[1] / "lib/py"), str(SCRIPT), *arguments],
            cwd=REPOSITORY,
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            timeout=TEST_HANG_GUARD_SECS,
            check=False,
        )

    def records(self) -> list[dict[str, object]]:
        return [cast("dict[str, object]", json.loads(line))
                for line in self.log_path.read_text(encoding="utf-8").splitlines()]

    def director_run(self, label: str, run: Path) -> None:
        identity = staff.native_id(fixture_runtime_id(label))
        row = staff.StaffRow(identity, "showrunner", label, staff.StaffRoot(),
                             current_session=identity, run=staff.OpenRun(run))
        path = self.root / "staff.json"
        fields = cast(dict[str, object], json.loads(path.read_text()))
        rows = cast(list[object], fields["rows"])
        rows.append(row.to_json())
        _ = path.write_text(json.dumps(fields))

    def run_workers(self, run: Path, workers: dict[str, str]) -> None:
        path = self.root / "staff.json"
        fields = cast(dict[str, object], json.loads(path.read_text()))
        rows = cast(list[dict[str, object]], fields["rows"])
        parent = staff.native_id(fixture_runtime_id("run-owner:" + str(run)))
        if not any(row["id"] == parent for row in rows):
            rows.append(staff.StaffRow(staff.native_id(parent), "showrunner", run.name,
                                      staff.StaffRoot(), current_session=parent).to_json())
        for row in rows:
            for name, identity in workers.items():
                if row["id"] == identity:
                    row.update(name=name, parent=parent)
                    _ = (run / f"impl_worker_{name}.json").write_text(json.dumps({"staff_id": identity, "slot": name}))
        _ = path.write_text(json.dumps(fields))
        _ = (run / "progress_history_state.json").write_text(json.dumps({"owner_staff_id": parent}))

    def backfill_fixture(self) -> tuple[Path, Path]:
        rows: list[staff.StaffRow] = []
        for identity, role in ((ARCHIVED_THREAD, "review"), (LIVE_THREAD, "test"),
                               (FORMER_THREAD, "fix"), (CONTRACT_THREAD, "review"),
                               (ADVERSARY_THREAD, "review")):
            parent = staff.native_id(fixture_runtime_id("owner:" + identity))
            rows.append(staff.StaffRow(parent, "showrunner", "owner-" + identity,
                                       staff.StaffRoot(), current_session=parent))
            member = staff.native_id(identity)
            rows.append(staff.StaffRow(member, "worker", role, staff.ReportsTo(parent),
                                       current_session=member, role=staff.KnownWorkerRole(cast(staff.WorkerRole, role))))
        _ = (self.root / "staff.json").write_text(json.dumps({
            "schema": 2, "rows": [row.to_json() for row in rows],
        }), encoding="utf-8")
        archive = self.root / "archive"
        archived_run = archive / "archived-run"
        archived_run.mkdir(parents=True)
        self.run_workers(archived_run, {"project-test": ARCHIVED_THREAD})
        state_path = archived_run / "progress_history_state.json"
        recorded_at = 1_700_000_000
        os.utime(state_path, (recorded_at, recorded_at))
        _ = (archived_run / "review_agent_adversary.log").write_text(
            "Review worker project-test starts\n", encoding="utf-8")
        live = self.root / "live"
        live_run = live / "live-run"
        live_run.mkdir(parents=True)
        self.run_workers(live_run, {"project-impl": LIVE_THREAD})
        self.director_run("director-session", live_run)
        return archive, live

    def test_rerun_assignment_survives_cli_append_and_show(self) -> None:
        result = self.cli("append", "--id", "rerun-worker", "--role", "review", "--lens", "rerun")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.records()[0]["lens"], "rerun")
        shown = self.cli_line("show", "--id", "rerun-worker")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn("| rerun-worker | review | rerun |", shown.stdout)

    def test_state_directory_uses_the_environment_override(self) -> None:
        self.assertEqual(agents_log.state_dir(), self.state)
        with patch.dict(os.environ):
            _ = os.environ.pop("USAGE_STATE_DIR")
            with patch.object(Path, "home", return_value=self.root):
                self.assertEqual(agents_log.state_dir(), self.root / ".local/state/usage-model")

    def test_append_and_read_back_an_assignment(self) -> None:
        agents_log.append("thread-1", "impl", None, AT)

        record = self.records()[0]
        self.assertEqual(set(record), {"id", "role", "at"})
        self.assertEqual((record["id"], record["role"]), ("thread-1", "impl"))
        self.assertEqual(datetime.fromisoformat(cast("str", record["at"])), AT)
        log = agents_log.assignments(self.log_path)
        self.assertEqual(log.problems, ())
        self.assertEqual(log.assignments, {
            "thread-1": (agents_log.Assignment(AT, "impl", None, False),),
        })

    def test_append_normalizes_to_utc_seconds_and_includes_given_metadata(self) -> None:
        local_at = datetime(2026, 10, 11, 13, 30, 5, 987654,
                            tzinfo=timezone(timedelta(hours=-4)))
        agents_log.append("review-thread", "review", "contract", local_at, approximate=True)

        record = self.records()[0]
        self.assertEqual(set(record), {"id", "role", "lens", "at", "approximate"})
        recorded_at = datetime.fromisoformat(cast("str", record["at"]))
        self.assertEqual(recorded_at, AT + timedelta(seconds=5))
        self.assertEqual(recorded_at.microsecond, 0)
        self.assertEqual(recorded_at.utcoffset(), timedelta(0))
        self.assertEqual(record["lens"], "contract")
        self.assertIs(record["approximate"], True)
        self.assertEqual(agents_log.assignments(self.log_path).assignments["review-thread"], (
            agents_log.Assignment(AT + timedelta(seconds=5), "review", "contract", True),
        ))

    def test_cli_append_accepts_every_role_and_lens(self) -> None:
        roles = ("showrunner", "director", "impl", "test", "fix", "review", "worker",
                 "interactive", "subagent", "producer", "designer", "reviewer")
        lenses = ("adversary", "contract", "craft", "ux", "rerun")
        for role in roles:
            with self.subTest(role=role):
                result = self.cli("append", "--id", role, "--role", role)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
        for lens in lenses:
            with self.subTest(lens=lens):
                result = self.cli("append", "--id", lens, "--role", "review", "--lens", lens)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
        records = self.records()
        self.assertEqual(len(records), len(roles) + len(lenses))
        self.assertEqual({record["role"] for record in records[:len(roles)]}, set(roles))
        self.assertEqual({record["lens"] for record in records[len(roles):]}, set(lenses))
        for record in records:
            recorded_at = datetime.fromisoformat(cast("str", record["at"]))
            self.assertEqual(recorded_at.microsecond, 0)
            self.assertEqual(recorded_at.utcoffset(), timedelta(0))
            self.assertNotIn("approximate", record)

    def test_interactive_and_subagent_roles_survive_append_reader_and_show(self) -> None:
        roles: tuple[agents_log.Role, ...] = ("interactive", "subagent")
        for role in roles:
            agents_log.append(f"{role}-id", role, None, AT)

        log = agents_log.assignments(self.log_path)
        self.assertEqual(log.problems, ())
        for role in roles:
            self.assertEqual(log.assignments[f"{role}-id"], (
                agents_log.Assignment(AT, role, None, False),
            ))
        shown = self.cli("show")
        self.assertEqual((shown.returncode, shown.stderr), (0, ""))
        for role in roles:
            self.assertIn(f"| {role}-id | {role} |", shown.stdout)

    def test_register_default_returns_whether_it_wrote_and_keeps_the_original_assignment(self) -> None:
        self.assertIs(agents_log.register_default("session-one", "interactive", AT), True)
        before = self.log_path.read_bytes()

        self.assertIs(agents_log.register_default("session-one", "subagent", AT + timedelta(hours=1)), False)

        self.assertEqual(self.log_path.read_bytes(), before)
        record = self.records()[0]
        self.assertEqual(set(record), {"id", "role", "at"})
        self.assertEqual((record["id"], record["role"]), ("session-one", "interactive"))
        self.assertEqual(datetime.fromisoformat(cast(str, record["at"])), AT)

    def test_register_default_preserves_an_existing_assignment_in_every_role(self) -> None:
        roles: tuple[agents_log.Role, ...] = (
            "showrunner", "director", "impl", "test", "fix", "review", "worker",
            "interactive", "subagent",
        )
        for role in roles:
            agents_log.append(f"already-{role}", role, None, AT)
        before = self.log_path.read_bytes()

        for role in roles:
            with self.subTest(role=role):
                self.assertIs(agents_log.register_default(f"already-{role}", "interactive", AT), False)

        self.assertEqual(self.log_path.read_bytes(), before)

    def test_register_default_recognizes_eight_hex_character_worker_prefixes(self) -> None:
        for prefix in ("a1b2c3d4", "A1B2C3D4"):
            with self.subTest(prefix=prefix):
                agents_log.append(prefix, "worker", None, AT)
                before = self.log_path.read_bytes()

                wrote = agents_log.register_default(prefix + "-1234-4567-89ab-123456789abc", "interactive", AT)

                self.assertIs(wrote, False)
                self.assertEqual(self.log_path.read_bytes(), before)

    def test_register_default_preserves_future_and_approximate_assignments(self) -> None:
        agents_log.append("future-agent", "director", None, AT + timedelta(days=1))
        agents_log.append("backfilled-agent", "worker", None, AT - timedelta(days=1), approximate=True)
        before = self.log_path.read_bytes()

        for agent_id in ("future-agent", "backfilled-agent"):
            with self.subTest(agent_id=agent_id):
                self.assertIs(agents_log.register_default(agent_id, "interactive", AT), False)

        self.assertEqual(self.log_path.read_bytes(), before)

    def test_register_default_rejects_unrelated_nonhex_and_wrong_length_prefix_matches(self) -> None:
        for recorded_id, full_id in (
            ("deadbeef", "a1b2c3d4-1234-4567-89ab-123456789abc"),
            ("1122334", "11223344-1234-4567-89ab-123456789abc"),
            ("556677889", "556677889-1234-4567-89ab-123456789abc"),
            ("zzzzzzzz", "zzzzzzzz-1234-4567-89ab-123456789abc"),
        ):
            with self.subTest(recorded_id=recorded_id):
                agents_log.append(recorded_id, "worker", None, AT)

                self.assertIs(agents_log.register_default(full_id, "interactive", AT), True)

                self.assertEqual(agents_log.assignments(self.log_path).assignments[full_id], (
                    agents_log.Assignment(AT, "interactive", None, False),
                ))

    def test_register_default_skips_malformed_matches_and_separates_a_truncated_tail(self) -> None:
        self.state.mkdir()
        malformed = [
            "not JSON",
            json.dumps({"id": "session-one", "role": "interactive", "at": "invalid"}),
            json.dumps({"id": "session-one", "role": "unknown", "at": AT.isoformat()}),
        ]
        _ = self.log_path.write_text("\n".join(malformed) + '\n{"id":"session-one"', encoding="utf-8")

        self.assertIs(agents_log.register_default("session-one", "interactive", AT), True)

        log = agents_log.assignments(self.log_path)
        self.assertEqual(len(log.problems), 4)
        self.assertEqual(log.assignments, {"session-one": (
            agents_log.Assignment(AT, "interactive", None, False),
        )})
        before = self.log_path.read_bytes()
        self.assertIs(agents_log.register_default("session-one", "interactive", AT), False)
        self.assertEqual(self.log_path.read_bytes(), before)

    def test_register_cli_accepts_new_roles_and_does_not_reassign_existing_ids(self) -> None:
        for role in ("interactive", "subagent"):
            with self.subTest(role=role):
                result = self.cli("register", "--id", role + "-id", "--role", role)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
        before = self.log_path.read_bytes()

        repeated = self.cli("register", "--id", "interactive-id", "--role", "subagent")

        self.assertEqual((repeated.returncode, repeated.stderr), (0, ""))
        self.assertEqual(self.log_path.read_bytes(), before)
        records = self.records()
        self.assertEqual([(row["id"], row["role"]) for row in records],
                         [("interactive-id", "interactive"), ("subagent-id", "subagent")])
        for row in records:
            self.assertEqual(set(row), {"id", "role", "at"})
            at = datetime.fromisoformat(cast(str, row["at"]))
            self.assertEqual(at.microsecond, 0)
            self.assertEqual(at.utcoffset(), timedelta(0))

    def test_register_cli_rejects_unknown_roles_and_missing_arguments_without_writing(self) -> None:
        for arguments in (("--id", "session-one", "--role", "unknown"),
                          ("--role", "interactive"), ("--id", "session-one")):
            with self.subTest(arguments=arguments):
                result = self.cli("register", *arguments)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("usage:", result.stderr)
                self.assertFalse(self.log_path.exists())

    def test_register_cli_write_failure_reports_one_line_and_keeps_exit_zero(self) -> None:
        self.log_path.mkdir(parents=True)

        result = self.cli("register", "--id", "session-one", "--role", "interactive")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertTrue(result.stderr.startswith("agents_log: "), result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def assignment_processes(self, count: int, action: Callable[[int], None]) -> list[subprocess.CompletedProcess[str]]:
        context = multiprocessing.get_context("fork")
        ready = context.Barrier(count + 1)

        def write(index: int, announcement: int) -> int:
            _ = os.write(announcement, b"ready\n")
            os.close(announcement)
            _ = ready.wait(timeout=TEST_HANG_GUARD_SECS)
            action(index)
            return 0

        with ForkChildren() as children:
            processes: list[ForkChild] = []
            announcements: list[int] = []
            for index in range(count):
                reader, writer = children.pipe()
                processes.append(children.start(
                    lambda index=index, writer=writer: write(index, writer), pass_fds=(writer,)))
                announcements.append(reader)
            for announcement in announcements:
                self.assertEqual(os.read(announcement, 6).decode(), "ready\n")
            _ = ready.wait(timeout=TEST_HANG_GUARD_SECS)
            return [process.result() for process in processes]

    def test_concurrent_default_registration_writes_one_assignment_and_returns_one_true(self) -> None:
        def register(index: int) -> None:
            del index
            print(json.dumps(agents_log.register_default(
                "shared-session", "interactive", datetime.now(timezone.utc))))

        processes = self.assignment_processes(6, register)
        outcomes: list[bool] = []
        for process in processes:
            self.assertEqual((process.returncode, process.stderr), (0, ""))
            wrote = cast(object, json.loads(process.stdout))
            self.assertIsInstance(wrote, bool)
            assert isinstance(wrote, bool)
            outcomes.append(wrote)

        self.assertEqual(outcomes.count(True), 1)
        self.assertEqual(outcomes.count(False), 5)
        records = self.records()
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0]["id"], records[0]["role"]), ("shared-session", "interactive"))
        self.assertEqual(agents_log.assignments(self.log_path).problems, ())

    def test_cli_rejects_an_unknown_role_or_lens_without_writing(self) -> None:
        for arguments in (("--role", "unknown"),
                          ("--role", "review", "--lens", "unknown")):
            with self.subTest(arguments=arguments):
                result = self.cli("append", "--id", "thread-1", *arguments)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("usage:", result.stderr)
                self.assertFalse(self.log_path.exists())

    def test_assignments_are_grouped_and_sorted_by_time(self) -> None:
        agents_log.append("thread-1", "review", "craft", AT + timedelta(hours=2))
        agents_log.append("thread-2", "worker", None, AT + timedelta(hours=1))
        agents_log.append("thread-1", "impl", None, AT)

        log = agents_log.assignments(self.log_path)

        self.assertEqual(log.problems, ())
        self.assertEqual(log.assignments["thread-1"], (
            agents_log.Assignment(AT, "impl", None, False),
            agents_log.Assignment(AT + timedelta(hours=2), "review", "craft", False),
        ))
        self.assertIsInstance(log.assignments["thread-2"], tuple)

    def test_malformed_lines_are_counted_and_valid_assignments_survive(self) -> None:
        agents_log.append("thread-1", "impl", None, AT)
        malformed = [
            "not json", "[]", "{}",
            json.dumps({"id": "bad-time", "role": "impl", "at": "not-a-date"}),
            json.dumps({"id": "bad-role", "role": "unknown", "at": AT.isoformat()}),
            json.dumps({"id": "bad-lens", "role": "review", "lens": "unknown", "at": AT.isoformat()}),
        ]
        with self.log_path.open("a", encoding="utf-8") as handle:
            _ = handle.write("\n".join(malformed) + "\n")
        agents_log.append("thread-1", "test", None, AT + timedelta(minutes=1))

        log = agents_log.assignments(self.log_path)

        self.assertIsInstance(log.problems, tuple)
        self.assertEqual(len(log.problems), len(malformed))
        self.assertEqual(set(log.assignments), {"thread-1"})
        self.assertEqual(len(log.assignments["thread-1"]), 2)

    def test_deeply_nested_json_is_one_problem_and_later_assignments_load(self) -> None:
        agents_log.append("thread-1", "impl", None, AT)
        with self.log_path.open("a", encoding="utf-8") as handle:
            _ = handle.write("[" * 2000 + "0" + "]" * 2000 + "\n")
        agents_log.append("thread-1", "review", "contract", AT + timedelta(minutes=1))

        log = agents_log.assignments(self.log_path)

        self.assertEqual(len(log.problems), 1)
        self.assertIn(f"{self.log_path}:2:", log.problems[0])
        self.assertEqual([assignment.role for assignment in log.assignments["thread-1"]],
                         ["impl", "review"])

    def test_invalid_utf8_lines_are_counted_and_surrounding_assignments_load(self) -> None:
        agents_log.append("earlier-thread", "impl", None, AT)
        with self.log_path.open("ab") as handle:
            _ = handle.write(b'\xff\n{"id":"bad-\xff","role":"worker","at":"2026-10-11T17:30:00+00:00"}\n')
        agents_log.append("later-thread", "review", "contract", AT + timedelta(seconds=1))

        log = agents_log.assignments(self.log_path)

        self.assertEqual(set(log.assignments), {"earlier-thread", "later-thread"})
        self.assertEqual(len(log.problems), 2)
        for number, problem in enumerate(log.problems, 2):
            self.assertIn(f"{self.log_path}:{number}:", problem)
            self.assertIn("utf-8", problem)

    def test_append_separates_a_truncated_tail_from_new_assignments(self) -> None:
        agents_log.append("earlier-thread", "impl", None, AT)
        with self.log_path.open("a", encoding="utf-8") as handle:
            _ = handle.write('{"id":"broken')

        agents_log.append("later-thread-é", "review", "contract", AT + timedelta(minutes=1))
        agents_log.append("last-thread", "test", None, AT + timedelta(minutes=2))

        log = agents_log.assignments(self.log_path)
        self.assertEqual(len(log.problems), 1)
        self.assertEqual(set(log.assignments), {"earlier-thread", "later-thread-é", "last-thread"})
        self.assertEqual(len(self.log_path.read_text(encoding="utf-8").splitlines()), 4)

    def test_role_at_selects_before_between_exactly_and_after_assignments(self) -> None:
        agents_log.append("thread-1", "review", "adversary", AT + timedelta(hours=1), approximate=True)
        agents_log.append("thread-1", "impl", None, AT)
        retired_at = AT + timedelta(minutes=45)
        with self.log_path.open("a", encoding="utf-8") as handle:
            _ = handle.write(json.dumps({"id": "thread-1", "role": "review", "lens": "simplify",
                                         "at": retired_at.isoformat()}) + "\n")
        log = agents_log.assignments(self.log_path)

        self.assertEqual(log.problems, ())
        self.assertEqual(agents_log.role_at(log, "thread-1", AT - timedelta(seconds=1)),
                         agents_log.Unassigned())
        self.assertEqual(agents_log.role_at(log, "absent", AT + timedelta(days=1)),
                         agents_log.Unassigned())
        implement = agents_log.Assignment(AT, "impl", None, False)
        review = agents_log.Assignment(AT + timedelta(hours=1), "review", "adversary", True)
        for query, expected in (
            (AT, implement),
            (AT + timedelta(minutes=30), implement),
            (retired_at, agents_log.Assignment(retired_at, "review", agents_log.HistoricalSimplifyLens())),
            (review.at, review),
            (AT + timedelta(days=1), review),
        ):
            with self.subTest(query=query):
                self.assertEqual(agents_log.role_at(log, "thread-1", query), expected)

    def test_role_at_merges_full_and_prefix_histories_by_time_and_keeps_prefix_lookup(self) -> None:
        prefix = "a1b2c3d4"
        session_id = prefix + "-1234-4567-89ab-123456789abc"
        initial = agents_log.Assignment(AT, "interactive", None)
        worker = agents_log.Assignment(AT + timedelta(seconds=1), "worker", None)
        director = agents_log.Assignment(AT + timedelta(seconds=2), "director", None)
        agents_log.append(session_id, director.role, director.lens, director.at)
        agents_log.append(prefix, worker.role, worker.lens, worker.at)
        agents_log.append(session_id, initial.role, initial.lens, initial.at)

        log = agents_log.assignments(self.log_path)

        self.assertEqual(agents_log.role_at(log, session_id, AT - timedelta(seconds=1)),
                         agents_log.Unassigned())
        for expected in (initial, worker, director):
            with self.subTest(role=expected.role):
                self.assertEqual(agents_log.role_at(log, session_id, expected.at), expected)
        self.assertEqual(agents_log.role_at(log, prefix, AT), agents_log.Unassigned())
        self.assertEqual(agents_log.role_at(log, prefix, director.at), worker)

    def test_role_at_ignores_unrelated_nonhex_and_wrong_length_prefixes(self) -> None:
        for recorded_id, session_id in (
            ("deadbeef", "a1b2c3d4-1234-4567-89ab-123456789abc"),
            ("1122334", "11223344-1234-4567-89ab-123456789abc"),
            ("556677889", "556677889-1234-4567-89ab-123456789abc"),
            ("zzzzzzzz", "zzzzzzzz-1234-4567-89ab-123456789abc"),
        ):
            with self.subTest(recorded_id=recorded_id):
                agents_log.append(session_id, "interactive", None, AT)
                agents_log.append(recorded_id, "worker", None, AT + timedelta(seconds=1))
                log = agents_log.assignments(self.log_path)

                self.assertEqual(agents_log.role_at(log, session_id, AT + timedelta(seconds=2)),
                                 agents_log.Assignment(AT, "interactive", None))

    def test_assignment_and_unassigned_are_frozen(self) -> None:
        assignment = agents_log.Assignment(AT, "impl", None, False)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            setattr(assignment, "role", "fix")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            setattr(agents_log.Unassigned(), "role", "impl")

    def test_concurrent_processes_append_complete_json_lines(self) -> None:
        def append(worker: int) -> None:
            for index in range(20):
                agents_log.append(f"{worker}-{index}-" + "x" * 32768, "worker", None,
                                  datetime.now(timezone.utc))

        processes = self.assignment_processes(4, append)
        for process in processes:
            self.assertEqual((process.returncode, process.stdout, process.stderr), (0, "", ""))

        records = self.records()
        self.assertEqual(len(records), 80)
        expected_ids = {f"{worker}-{index}-" + "x" * 32768
                        for worker in range(4) for index in range(20)}
        self.assertEqual({record["id"] for record in records}, expected_ids)
        self.assertTrue(all(record["role"] == "worker" for record in records))
        self.assertEqual(agents_log.assignments(self.log_path).problems, ())

    def test_backfill_reads_runs_and_directors_under_both_run_folder_names(self) -> None:
        archive, live = self.backfill_fixture()
        former = self.root / "former"
        former_run = former / "former-run"
        former_run.mkdir(parents=True)
        self.run_workers(former_run, {"project-fix": FORMER_THREAD})
        self.director_run("former-director", former_run)
        path = self.root / "staff.json"
        fields = cast(dict[str, object], json.loads(path.read_text()))
        rows = cast(list[dict[str, object]], fields["rows"])
        owner = cast(str, json.loads((former_run / "progress_history_state.json").read_text())["owner_staff_id"])
        for role in ("astra-designer", "astra-reviewer"):
            identity = staff.native_id(fixture_runtime_id(role))
            rows.insert(0, staff.StaffRow(identity, "worker", role, staff.ReportsTo(staff.StaffId(owner)),
                        current_session=identity, role=staff.KnownWorkerRole(cast(staff.WorkerRole, role))).to_json())
            _ = (former_run / f"impl_worker_{role}.json").write_text(json.dumps({"staff_id": identity, "slot": role}))
        _ = path.write_text(json.dumps(fields))

        result = self.cli("backfill", "--archive", str(archive), "--live", str(live), "--live", str(former))

        self.assertEqual((result.returncode, result.stderr), (0, ""))
        log = agents_log.assignments(self.log_path)
        self.assertEqual(log.assignments[FORMER_THREAD][0].role, "fix")
        self.assertEqual(log.assignments[fixture_runtime_id("former-director")][0].role, "director")
        self.assertEqual(log.assignments[fixture_runtime_id("director-session")][0].role, "director")

    def test_remote_role_reader_loads_without_a_worker_checkout(self) -> None:
        program = """import sys, types
for name in ('scripts', 'scripts.usage'):
    package = types.ModuleType(name)
    package.__path__ = []
    sys.modules[name] = package
module = types.ModuleType('scripts.usage.agents_log')
module.__file__ = '/scripts/usage/agents_log.py'
module.__package__ = 'scripts.usage'
sys.modules[module.__name__] = module
exec(compile(sys.stdin.read(), module.__file__, 'exec'), module.__dict__)
"""
        result = subprocess.run([sys.executable, "-I", "-c", program],
                                input=Path(agents_log.__file__).read_text(),
                                capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_backfill_rerun_adds_nothing_even_if_mtime_changes(self) -> None:
        archive, live = self.backfill_fixture()
        state = cast(dict[str, object], json.loads((archive / "archived-run/progress_history_state.json").read_text()))
        later = staff.native_id(fixture_runtime_id("later-worker"))
        path = self.root / "staff.json"
        fields = cast(dict[str, object], json.loads(path.read_text()))
        rows = cast(list[object], fields["rows"])
        rows.append(staff.StaffRow(later, "worker", "later", staff.ReportsTo(staff.StaffId(cast(str, state["owner_staff_id"]))),
                    current_session=later, role=staff.KnownWorkerRole("impl")).to_json())
        _ = path.write_text(json.dumps(fields))
        arguments = ("backfill", "--archive", str(archive), "--live", str(live))
        first = self.cli(*arguments)
        self.assertEqual((first.returncode, first.stderr), (0, ""))
        self.assertEqual(set(agents_log.assignments(self.log_path).assignments),
                         {ARCHIVED_THREAD, LIVE_THREAD, fixture_runtime_id("director-session")})
        before = self.log_path.read_bytes()
        state_path = archive / "archived-run/progress_history_state.json"
        os.utime(state_path, (1_700_001_000, 1_700_001_000))

        second = self.cli(*arguments)

        self.assertEqual((second.returncode, second.stderr), (0, ""))
        self.assertEqual(self.log_path.read_bytes(), before)

    def test_backfill_preserves_exact_history_despite_a_newer_roster(self) -> None:
        archive, live = self.backfill_fixture()
        agents_log.append(ARCHIVED_THREAD, "review", "adversary", AT)
        state_path = archive / "archived-run/progress_history_state.json"
        rewritten_at = (AT + timedelta(minutes=1)).timestamp()
        os.utime(state_path, (rewritten_at, rewritten_at))

        result = self.cli("backfill", "--archive", str(archive), "--live", str(live))

        self.assertEqual((result.returncode, result.stderr), (0, ""))
        log = agents_log.assignments(self.log_path)
        exact = agents_log.Assignment(AT, "review", "adversary", False)
        self.assertEqual(log.assignments[ARCHIVED_THREAD], (exact,))
        self.assertEqual(agents_log.role_at(log, ARCHIVED_THREAD, AT + timedelta(minutes=2)), exact)
        before = self.log_path.read_bytes()
        rerun = self.cli("backfill", "--archive", str(archive), "--live", str(live))
        self.assertEqual((rerun.returncode, rerun.stderr), (0, ""))
        self.assertEqual(self.log_path.read_bytes(), before)

    def test_backfill_skips_worker_and_director_ids_with_exact_history(self) -> None:
        archive, live = self.backfill_fixture()
        for agent_id in (LIVE_THREAD, fixture_runtime_id("director-session")):
            agents_log.append(agent_id, "showrunner", None, AT)

        result = self.cli("backfill", "--archive", str(archive), "--live", str(live))

        self.assertEqual((result.returncode, result.stderr), (0, ""))
        log = agents_log.assignments(self.log_path)
        for agent_id in (LIVE_THREAD, fixture_runtime_id("director-session")):
            self.assertEqual(log.assignments[agent_id], (
                agents_log.Assignment(AT, "showrunner", None, False),
            ))

    def test_backfill_recovers_swapped_review_lenses_from_logs_naming_each_worker(self) -> None:
        archive, live = self.backfill_fixture()
        run = archive / "archived-run"
        fields = cast(dict[str, object], json.loads((self.root / "staff.json").read_text()))
        rows = cast(list[dict[str, object]], fields["rows"])
        archived = next(row for row in rows if row["id"] == ARCHIVED_THREAD)
        archived["parent"] = fixture_runtime_id("owner:" + ARCHIVED_THREAD)
        _ = (self.root / "staff.json").write_text(json.dumps(fields))
        self.run_workers(run, {"project-test": CONTRACT_THREAD, "project-impl": ADVERSARY_THREAD})
        _ = (run / "review_agent_adversary.log").write_text(
            "Review worker project-impl starts\n", encoding="utf-8")
        _ = (run / "review_agent_1_contract.log").write_text(
            "Review worker project-test starts\n", encoding="utf-8")

        result = self.cli("backfill", "--archive", str(archive), "--live", str(live))

        self.assertEqual((result.returncode, result.stderr), (0, ""))
        log = agents_log.assignments(self.log_path)
        self.assertEqual(log.assignments[CONTRACT_THREAD][0].lens, "contract")
        self.assertEqual(log.assignments[ADVERSARY_THREAD][0].lens, "adversary")

    def test_backfill_uses_the_newest_review_log_that_names_the_full_worker(self) -> None:
        archive, live = self.backfill_fixture()
        run = archive / "archived-run"
        old_log = run / "review_agent_adversary.log"
        newest_matching = run / "review_agent_2_contract.log"
        _ = newest_matching.write_text("worker=project-test; role=review\n", encoding="utf-8")
        unrelated = run / "review_agent_3_ux.log"
        _ = unrelated.write_text("workers: project-test2 other-project-test\n", encoding="utf-8")
        for index, path in enumerate((old_log, newest_matching, unrelated)):
            stamp = 1_700_000_000 + index * 100
            os.utime(path, (stamp, stamp))

        result = self.cli("backfill", "--archive", str(archive), "--live", str(live))

        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(agents_log.assignments(self.log_path).assignments[ARCHIVED_THREAD][-1].lens,
                         "contract")

    def test_backfill_reads_review_logs_in_phase_directories(self) -> None:
        archive, live = self.backfill_fixture()
        run = archive / "archived-run"
        old_log = run / "review_agent_adversary.log"
        # A worker seat's log carries its slot after the lens.
        phase_log = run / "phases" / "4" / "review_agent_2_contract-review2.log"
        phase_log.parent.mkdir(parents=True)
        _ = phase_log.write_text("worker=project-test; role=review\n", encoding="utf-8")
        for index, path in enumerate((old_log, phase_log)):
            stamp = 1_700_000_000 + index * 100
            os.utime(path, (stamp, stamp))

        result = self.cli("backfill", "--archive", str(archive), "--live", str(live))

        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(agents_log.assignments(self.log_path).assignments[ARCHIVED_THREAD][-1].lens,
                         "contract")

    def test_backfill_leaves_review_lens_absent_without_a_log_naming_the_worker(self) -> None:
        archive, live = self.backfill_fixture()
        run = archive / "archived-run"
        _ = (run / "review_agent_adversary.log").write_text(
            "Review worker another-test starts\n", encoding="utf-8")

        result = self.cli("backfill", "--archive", str(archive), "--live", str(live))

        self.assertEqual((result.returncode, result.stderr), (0, ""))
        log = agents_log.assignments(self.log_path)
        self.assertIsNone(log.assignments[ARCHIVED_THREAD][-1].lens)
        review_rows = [row for row in self.records() if row["role"] == "review"]
        self.assertTrue(all("lens" not in row for row in review_rows))

    def test_live_backfill_treats_historical_simplify_as_an_absent_lens(self) -> None:
        archive, live = self.backfill_fixture()
        _ = (archive / "archived-run/review_agent_adversary.log").unlink()
        existing = {"id": ARCHIVED_THREAD, "role": "review", "at": AT.isoformat(),
                    "lens": "simplify", "approximate": True}
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        _ = self.log_path.write_text(json.dumps(existing) + "\n")

        result = self.cli("backfill", "--archive", str(archive), "--live", str(live))

        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual([row for row in self.records() if row["id"] == ARCHIVED_THREAD], [existing])

    def test_backfill_omits_simplify_when_it_writes_an_assignment(self) -> None:
        archive, _ = self.backfill_fixture()
        retired = agents_log.Assignment(AT, "review", agents_log.HistoricalSimplifyLens(), approximate=True)
        with patch.object(agents_log, "_run_assignments", return_value=[(ARCHIVED_THREAD, retired)]):
            result = self.cli("backfill", "--archive", str(archive))
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.records(), [{"id": ARCHIVED_THREAD, "role": "review", "at": AT.isoformat(),
                                          "approximate": True}])

    def test_backfill_separates_a_truncated_tail_and_remains_idempotent(self) -> None:
        archive, live = self.backfill_fixture()
        agents_log.append("exact-thread", "impl", None, AT)
        with self.log_path.open("a", encoding="utf-8") as handle:
            _ = handle.write('{"id":"broken')

        result = self.cli("backfill", "--archive", str(archive), "--live", str(live))

        self.assertEqual((result.returncode, result.stderr), (0, ""))
        log = agents_log.assignments(self.log_path)
        self.assertEqual(len(log.problems), 1)
        self.assertEqual(set(log.assignments), {
            "exact-thread", ARCHIVED_THREAD, LIVE_THREAD, fixture_runtime_id("director-session"),
        })
        self.assertEqual(len(log.assignments[ARCHIVED_THREAD]), 1)
        before = self.log_path.read_bytes()
        rerun = self.cli("backfill", "--archive", str(archive), "--live", str(live))
        self.assertEqual((rerun.returncode, rerun.stderr), (0, ""))
        self.assertEqual(self.log_path.read_bytes(), before)

    def test_show_prints_a_markdown_table_and_filters_by_id(self) -> None:
        agents_log.append("visible-thread", "review", "ux", AT, approximate=True)
        agents_log.append("other-thread", "impl", None, AT + timedelta(hours=1))

        shown = self.cli("show")
        filtered = self.cli("show", "--id", "visible-thread")

        for result in (shown, filtered):
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            lines = [line for line in result.stdout.splitlines() if line.strip()]
            self.assertGreaterEqual(len(lines), 3)
            self.assertTrue(lines[0].startswith("|"), result.stdout)
            self.assertIn("---", lines[1])
            self.assertIn("visible-thread", result.stdout)
            self.assertIn("review", result.stdout)
            self.assertIn("ux", result.stdout)
        self.assertIn("other-thread", shown.stdout)
        self.assertNotIn("other-thread", filtered.stdout)

    def test_cli_write_failure_reports_one_line_and_exits_successfully(self) -> None:
        self.state.mkdir()
        self.log_path.mkdir()

        result = self.cli("append", "--id", "thread-1", "--role", "impl")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertTrue(result.stderr.startswith("agents_log: "), result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_cli_directory_creation_failure_also_exits_successfully(self) -> None:
        _ = self.state.write_text("a file cannot contain agents.jsonl", encoding="utf-8")

        result = self.cli("append", "--id", "thread-1", "--role", "worker")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertTrue(result.stderr.startswith("agents_log: "), result.stderr)


if __name__ == "__main__":
    _ = unittest.main()
