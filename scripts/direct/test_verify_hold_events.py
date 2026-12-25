"""Real verification hold waits: events."""

from __future__ import annotations

import ctypes
import errno
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Final, cast
from unittest import mock

from scripts.lib.helper_tree_test_support import verify_test_environment
from scripts.direct.verify_hold_wait_test_support import (
    VerifyHoldWaitFixture,
    grant_call,
    local_hold_environment,
    read_cycle_file,
    release_registered_call,
)
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib import process_supervisor
from scripts.lib.shell_test_support import shell_function
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


class VerifyHoldWaitTests(VerifyHoldWaitFixture):
    def test_hold_release_records_before_the_fixture_restores_its_environment(self) -> None:
        startup = self.fixture.root / "caller-startup.sh"
        _ = startup.write_text(': > "${BASH_SOURCE[0]}.ran"\nexit 97\n')
        caller_environment = {"BASH_ENV": str(startup)}
        environments: tuple[tuple[str, dict[str, str], dict[str, str]], ...] = (
            ("ambient", {}, {}),
            ("marked", self.fixture.environment, {}),
            ("caller-startup", {}, caller_environment),
        )
        for count, (name, environment, caller) in enumerate(environments, 1):
            with self.subTest(environment=name):
                self.hold()
                with mock.patch.dict(os.environ, caller), local_hold_environment(environment):
                    grant_call(self.cycle_file)
                recorded: list[tuple[object, object]] = []
                for path in (self.fixture.root / "buildlog").rglob("*.jsonl"):
                    for line in path.read_text().splitlines():
                        row = cast(dict[str, object], json.loads(line))
                        if row.get("kind") == "hold_event":
                            recorded.append((row.get("event"), row.get("holder")))
                self.assertEqual(recorded, [("ended", "hana")] * count)
                self.assertFalse(startup.with_suffix(".sh.ran").exists())

    def test_local_admission_waits_for_release_notifications_instead_of_sleeping(self) -> None:
        from scripts.build_targets import build_targets
        from scripts.lib.release_waiter import LocalReleaseEvents

        self.hold()
        def grant_on_notification(_seconds: float) -> None:
            grant_call(self.cycle_file)

        with local_hold_environment(self.fixture.environment), \
             mock.patch.object(time, "sleep", side_effect=AssertionError("local admission must wake on release")), \
             mock.patch.object(LocalReleaseEvents, "wait", side_effect=grant_on_notification) as waiting:
            self.assertEqual(build_targets.command_wait_local("notification-call"), 0)
        waiting.assert_called_once_with(0.01)

    def test_local_admission_without_inotify_polls_until_release(self) -> None:
        from scripts.build_targets import build_targets

        self.hold()
        library = ctypes.CDLL
        caller = threading.get_ident()

        def unavailable_for_caller(name: str | None, *, use_errno: bool = False) -> object:
            if threading.get_ident() == caller:
                return object()
            return library(name, use_errno=use_errno)

        def release_on_poll(_seconds: float) -> None:
            grant_call(self.cycle_file)

        with local_hold_environment(self.fixture.environment):
            with mock.patch.object(ctypes, "CDLL", side_effect=unavailable_for_caller), \
                 mock.patch.object(time, "sleep", side_effect=release_on_poll) as polling:
                self.assertEqual(build_targets.command_wait_local("polling-call"), 0)
            polling.assert_called_once_with(0.01)
        self.assertEqual(read_cycle_file(self.cycle_file)["entries"], [])

    def test_local_release_waiter_keeps_linux_notifications(self) -> None:
        from scripts.lib import release_waiter

        holders = self.fixture.root / "event-holders"
        release = self.fixture.root / "event-release"
        holders.mkdir()
        release.mkdir()
        with mock.patch.object(time, "sleep", side_effect=AssertionError("Linux must use notifications")), \
             release_waiter.local_release_waiter(holders, release) as waiter:
            self.assertIsInstance(waiter, release_waiter.LocalReleaseEvents)
            waiter.arm()
            _ = (holders / "owner").write_text("released")
            waiter.wait(TEST_HANG_GUARD_SECS)

    def test_local_release_waiter_polls_when_kernel_lacks_inotify(self) -> None:
        from scripts.lib import release_waiter

        for unavailable in (errno.ENOSYS, errno.ENOTSUP):
            with self.subTest(errno=unavailable), \
                 mock.patch.object(release_waiter, "LocalReleaseEvents", side_effect=OSError(unavailable, "unavailable")), \
                 mock.patch.object(time, "sleep") as polling:
                with release_waiter.local_release_waiter(self.fixture.root, self.fixture.root) as waiter:
                    self.assertIsInstance(waiter, release_waiter.IntervalReleasePolling)
                    waiter.arm()
                    waiter.wait(15)
                polling.assert_called_once_with(15)

    def test_local_release_waiter_does_not_hide_resource_errors(self) -> None:
        from scripts.lib import release_waiter

        with mock.patch.object(release_waiter, "LocalReleaseEvents", side_effect=OSError(errno.EMFILE, "exhausted")), \
             self.assertRaises(OSError) as failed:
            _ = release_waiter.local_release_waiter(self.fixture.root, self.fixture.root)
        self.assertEqual(failed.exception.errno, errno.EMFILE)

    def test_fixture_releases_a_call_when_a_scanned_directory_disappears(self) -> None:
        from scripts.lib import inotify

        self.hold()
        vanished = self.fixture.root / "watch-race" / "nested" / "vanished"
        vanished.mkdir(parents=True)
        removed = threading.Event()
        add_watch = inotify.add_watch

        def remove_before_watch(descriptor: int, path: Path, mask: int = inotify.DIRECTORY_CHANGES) -> int:
            if path == vanished:
                vanished.rmdir()
                removed.set()
            return add_watch(descriptor, path, mask)

        with mock.patch.object(inotify, "add_watch", side_effect=remove_before_watch), \
             release_registered_call(self.cycle_file):
            result = self.fixture.verify("test", "sample", "--local", "directory removal", "--filter", "smoke")
        self.assertTrue(removed.is_set(), "The directory must disappear before the watch.")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self.fixture.local_runs()), 1)


class PlacementWaitModeTests(unittest.TestCase):
    def test_only_the_first_empty_reply_of_an_episode_wakes_at_the_next_pass(self) -> None:
        source = (Path(__file__).resolve().parent / "verify.sh").read_text()
        with tempfile.TemporaryDirectory() as directory:
            calls = Path(directory) / "calls"
            script = "\n".join((
                "set -euo pipefail",
                'record() { printf \'%s\\n\' "$3 $4" >> "$CALLS"; }',
                "PY=record LOCAL_RELEASE_WAIT_SCRIPT=wait BUILDLOG_CALL_ID=call PHASE_RESOURCE_WAIT=''",
                "PLACEMENT_WAIT_MEMORY=0 PLACEMENT_EVIDENCE_EPISODE='' HOLD_WAITER_PID=''",
                "start_routing_wait() { :; }",
                "build_hold_nothing_held() { return 0; }",
                shell_function(source, "wait_for_placement"),
                shell_function(source, "placement_wait_clock"),
                "PLACEMENT_EPISODE=one; wait_for_placement; wait_for_placement; wait_for_placement",
                "PLACEMENT_EPISODE=two; wait_for_placement",
                "PLACEMENT_WAIT_MEMORY=1; PLACEMENT_EPISODE=three; wait_for_placement",
            ))
            result = subprocess.run(["bash", "-c", script], env={**verify_test_environment(), "CALLS": str(calls)},
                                    capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls.read_text().splitlines(), [
                "one evidence", "one resource", "one resource", "two evidence", "three resource"])

    def run_wait_loop(self, kind: str, poll_seconds: int, change: bool) -> tuple[list[str], float]:
        source = (Path(__file__).resolve().parent / "verify.sh").read_text()
        with tempfile.TemporaryDirectory() as directory:
            calls = Path(directory) / "calls"
            watched = Path(directory) / "watched"
            watched.touch()
            script = "\n".join((
                "set -euo pipefail",
                "check_fixture() {",
                '    printf \'%s\\n\' "$5" >> "$CALLS"',
                '    [[ $(wc -l < "$CALLS") == 1 ]] || return 0',
                '    printf \'watch %s\\n\' "$WATCHED"; stat -L -c \'stamp %n %.9Y %i\' -- "$WATCHED"',
                '    if [[ "$CHANGE" == 1 ]]; then (sleep 0.2; touch -d @1000000000 "$WATCHED") > /dev/null & fi',
                "    return 3",
                "}",
                "PY=check_fixture LOCAL_RELEASE_WAIT_SCRIPT=wait BUILDLOG_CALL_ID=call PHASE_RESOURCE_WAIT=''",
                "PLACEMENT_EVIDENCE_EPISODE='' HOLD_WAITER_PID='' PLACEMENT_EPISODE=one",
                f"PLACEMENT_WAIT_MEMORY={int(kind != 'evidence')} BUILD_TARGETS_POLL_S={poll_seconds}",
                "start_routing_wait() { :; }",
                "build_hold_nothing_held() { return 0; }",
                *(shell_function(source, name) for name in
                  ("wait_for_placement", "placement_wait_stamp", "placement_wait_clock", "wait_placement_step",
                   "placement_wait_sleep")),
                "wait_for_placement",
            ))
            started = time.monotonic()
            result = subprocess.run(["bash", "-c", script], env={**verify_test_environment(), "CALLS": str(calls),
                                    "WATCHED": str(watched), "CHANGE": str(int(change))},
                                    capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stderr)
            return calls.read_text().splitlines(), time.monotonic() - started

    def test_a_resource_wait_checks_again_after_a_watched_change(self) -> None:
        calls, seconds = self.run_wait_loop("resource", 60, change=True)
        self.assertEqual(calls, ["assignment", "assignment"])
        self.assertLess(seconds, 30)

    def test_an_evidence_wait_ends_at_the_first_change(self) -> None:
        calls, seconds = self.run_wait_loop("evidence", 60, change=True)
        self.assertEqual(calls, ["assignment"])
        self.assertLess(seconds, 30)

    def test_a_wait_with_no_change_ends_at_its_deadline(self) -> None:
        calls, seconds = self.run_wait_loop("resource", 2, change=False)
        self.assertEqual(calls, ["assignment"])
        self.assertGreaterEqual(seconds, 1)

    def run_line_wait(self, seen: str, line: str, on_tick: str = ":", *, short: int = 0,
                      refresh_seconds: int = 300) -> tuple[int, int]:
        """Run one wait on a clock that each sleep moves by one second; return the checks and the seconds.

        `on_tick` is shell text that runs after each second. `publish LINE` writes the episode line as the service does.
        """
        source = (Path(__file__).resolve().parent / "verify.sh").read_text()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            episodes = root / "episodes"
            episodes.mkdir()
            calls = root / "calls"
            for name in ("calls", "holds", "queue.json", "state.json"):
                (root / name).touch()
            if line:
                _ = (episodes / "one").write_text(line + "\n")
            script = "\n".join((
                "set -euo pipefail",
                "TICK=0",
                "check_fixture() {",
                '    printf "check\\n" >> calls',
                '    printf "watch holds\\n"; placement_wait_stamp holds',
                f'    printf "refresh {refresh_seconds}\\n"',
                "    return 3",
                "}",
                'publish() { printf "%s\\n" "$1" > "episodes/${2:-one}.new"; mv -f "episodes/${2:-one}.new" "episodes/${2:-one}"; }',
                f"on_tick() {{ {on_tick}; }}",
                "placement_wait_clock() { PLACEMENT_WAIT_NOW=$((TICK * 1000000)); }",
                "placement_wait_sleep() { TICK=$((TICK + 1)); on_tick; }",
                "PY=check_fixture LOCAL_RELEASE_WAIT_SCRIPT=wait BUILDLOG_CALL_ID=call PLACEMENT_EPISODE=one",
                "HOLD_WAITER_PID='' BUILD_TARGETS_POLL_S=15 TREE_WATCH_DIR=. VERIFY_HELPER_LOCK=helper",
                f'PLACEMENT_EPISODE_FILE=episodes/one PLACEMENT_SEEN_LINE="$SEEN" PLACEMENT_WAIT_SHORT={short}',
                *(shell_function(source, name) for name in
                  ("wait_for_placement", "placement_wait_stamp", "wait_placement_step")),
                "wait_for_placement resource assignment",
                'printf "%s\\n" "$TICK"',
            ))
            result = subprocess.run(["bash", "-c", script], cwd=root, env={**verify_test_environment(), "SEEN": seen},
                                    capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stderr)
            return len(calls.read_text().splitlines()), int(result.stdout)

    # Each second changes the queue files and the lines of other runs.
    QUEUE_CHANGES: Final = """
            printf '%s\n' "$TICK" > queue.json.new; mv -f queue.json.new queue.json
            printf '%s\n' "$TICK" > state.json.new; mv -f state.json.new state.json
            publish "waiting memory" "other-$TICK"; rm -f "admission/episodes/other-$((TICK - 2))"
            if (( TICK == 40 )); then publish 'available local natedev' head-one; fi
            if (( TICK == 45 )); then rm admission/episodes/head-one; publish 'waiting memory' head-two; fi
            publish 'waiting memory'"""

    # Each second one stopped program registers its wait, as build_hold.save_cycle writes it.
    RELEASE_RECORD_CHANGES: Final = """
            printf '%s\n' "$TICK" > release/cycle/cycle.tmp; mv -f release/cycle/cycle.tmp release/cycle/cycle.json"""

    def run_route(self, on_tick: str = ":", on_ask: str = ":", *, refresh_seconds: int = 300,
                  hold: bool = False, token: bool = False) -> tuple[list[str], int]:
        """Run the placement loop of one run whose line is "waiting memory" for 90 seconds of a private clock.

        Return each program start of the loop (ask, helper or check) and the seconds. `on_tick` runs after each second.
        `on_ask` runs in each ask, with its number in ASKS. A status other than 0 ends the run.
        `hold` starts with a build hold and runs the real check program. Each pass in a hold also asks the helper.
        """
        scripts = Path(__file__).resolve().parent
        source = (scripts / "verify.sh").read_text()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            episodes = root / "admission/episodes"
            episodes.mkdir(parents=True)
            for name in ("starts", "holds", "queue.json", "state.json"):
                (root / name).touch()
            _ = (episodes / "call-step-1").write_text("waiting memory\n")
            (root / "holders").mkdir()
            (root / "release/cycle").mkdir(parents=True)
            _ = (root / "release/current").write_text("cycle")
            if hold:
                _ = (root / "holders/owner").write_text("2026-01-01T00:00:00Z hold fixture\n")
            check = ('"$TEST_PYTHON" "$@"' if hold else "printf 'watch holds\\n'; placement_wait_stamp holds; return 3")
            script = "\n".join((
                "set -euo pipefail",
                "TICK=0",
                "trap 'printf \"%s\\n\" \"$TICK\"' EXIT",
                "check_fixture() {",
                '    printf "check\\n" >> starts',
                "    local status=0",
                f"    ( {check} ) || status=$?",
                f'    printf "refresh {refresh_seconds}\\n"',
                '    return "$status"',
                "}",
                "publish() {",
                "    local file=admission/episodes/${2:-call-step-1}",
                '    printf "%s\\n" "$1" > "$file.new"; mv -f "$file.new" "$file"',
                "}",
                f"on_tick() {{ {on_tick}; }}",
                f"on_ask() {{ {on_ask}; }}",
                "placement_wait_clock() { PLACEMENT_WAIT_NOW=$((TICK * 1000000)); }",
                "placement_wait_sleep() { TICK=$((TICK + 1)); on_tick; (( TICK < 90 )) || exit 0; }",
                "verify_helper() {",
                '    if [[ "$1" == --start ]]; then printf "helper\\n" >> starts; return 0; fi',
                '    printf "ask\\n" >> starts',
                '    local ASKS; ASKS=$(grep -c "^ask$" starts)',
                "    on_ask || return $?",
                "    return 78",
                "}",
                "stop_verify_helper() { :; }",
                "release_token() { :; }",
                'check_routing_hold() { [[ -e holders/owner ]] || return 0; printf "ask\\n" >> starts; return 10; }',
                "announce_routing_hold_wait() { :; }",
                "start_routing_wait() { :; }",
                "build_hold_nothing_held() { [[ ! -e holders/owner ]]; }",
                f"TOKEN_USED={int(token)}",
                "PY=check_fixture BUILDLOG_CALL_ID=call BUILD_TARGETS_POLL_S=15",
                "HOLD_WAIT_DIR=. DOC_REPO_TOP=. DOC_SOURCE_KEY=key DOC_TREE=tree PKG=sample CMD=test",
                "PLACEMENT_EPISODE='' PLACEMENT_STEP_NUMBER=0 PLACEMENT_COMMAND=(cargo test) PLACEMENT_SESSION=''",
                "PLACEMENT_WAIT_MEMORY=1 PLACEMENT_EVIDENCE_EPISODE='' PHASE_RESOURCE_WAIT='' HOLD_WAITER_PID=''",
                "BUILDLOG_MEM_ADMIT_SCRIPT=admit BUILD_TARGETS_SCRIPT=targets LINT_LEFT_QUEUE_STATUS=75",
                "STEP_TARGET_TABLE='' PINNED_TARGET='' LOCAL_ONLY=0 MAC_ONLY=0 VERIFY_HELPER_PID=1 VERIFY_HELPER_LOCK=helper",
                *(shell_function(source, name) for name in
                  ("route_test", "placement_once", "placement_failed", "wait_for_placement", "placement_wait_stamp",
                   "wait_placement_step")),
                "route_test",
            ))
            environment = verify_test_environment() | {
                "TEST_PYTHON": sys.executable, "BUILDLOG_DIR": directory, "STAFF_FILE": str(root / "staff.json"),
                "LOCAL_RELEASE_WAIT_SCRIPT": str(scripts / "local_release_wait.py"),
                "BUILD_HOLD_DIR": str(root / "holders"), "BUILD_HOLD_RELEASE_DIR": str(root / "release")}
            for name in ("BUILDLOG_RUN", "BUILDLOG_PEAK", "BUILDLOG_ITEM_SOURCE"):
                _ = environment.pop(name, None)
            result = subprocess.run(["bash", "-c", script], cwd=root, env=environment,
                                    capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertIn(result.returncode, (0, 74), result.stderr)
            return (root / "starts").read_text().splitlines(), int(result.stdout)

    def test_changes_of_the_queue_for_other_runs_start_no_program(self) -> None:
        # 90 seconds are six short poll times.
        self.assertEqual(self.run_route(self.QUEUE_CHANGES), (["ask", "check"], 90))

    def test_17_waiting_runs_start_fewer_than_100_python_programs_in_a_minute(self) -> None:
        # The count starts at second 30 and ends at second 90. The run renews its estimate at second 60.
        # In a hold, each second also changes the release record.
        count_from_30 = self.QUEUE_CHANGES + self.RELEASE_RECORD_CHANGES + "\n            if (( TICK == 30 )); then : > starts; fi"
        for hold in (False, True):
            with self.subTest(hold=hold):
                starts, seconds = self.run_route(count_from_30, refresh_seconds=60, hold=hold)
                self.assertEqual(seconds, 90)
                checks, helpers, asks = (starts.count(name) for name in ("check", "helper", "ask"))
                self.assertGreater(asks, 0, "the minute must include a renewal")
                self.assertLess(17 * (checks + helpers + asks), 100,
                                f"one run in one minute: {checks} checks, {helpers} helper starts, {asks} asks")

    def test_a_removed_holder_file_ends_the_wait_at_once(self) -> None:
        starts, seconds = self.run_route("if (( TICK == 5 )); then rm holders/owner; fi",
                                         "[[ -e holders/owner ]] || return 74", hold=True)
        self.assertEqual((starts, seconds), (["ask", "ask", "check", "check", "helper", "ask"], 5))

    def test_a_token_that_the_queue_does_not_know_keeps_the_wait_short(self) -> None:
        # The first ask does not report the token, so a second ask comes before the first wait.
        short = ["ask", "ask", "check"] + ["helper", "ask", "check"] * 5
        self.assertEqual(self.run_route(token=True), (short, 90))
        with self.subTest("the queue knows the token"):
            self.assertEqual(self.run_route(on_ask=': > "$PLACEMENT_ASSIGNMENT_FILE.queued"', token=True),
                             (["ask", "ask", "check"], 90))

    def test_a_passing_reason_in_the_reply_keeps_the_wait_short(self) -> None:
        # The line stays "waiting memory" when start spacing ends, so only the next ask shows the memory reason.
        starts, seconds = self.run_route(on_ask="if (( ASKS == 1 )); then echo passing; fi")
        self.assertEqual((starts, seconds), (["ask", "check", "helper", "ask", "check"], 90))

    def test_the_handoff_child_gets_each_value_of_the_wait(self) -> None:
        # The child takes each function of the wait from its parent, so it also takes this private clock.
        source = (Path(__file__).resolve().parent / "verify.sh").read_text()
        for name, change, short, seconds in (
                ("a changed line", "echo 'available local natedev' > episodes/one", 0, 3),
                ("a changed tree", "echo 1 > state.tree_changed", 0, 3),
                ("a new signal", "echo 2 > helper.signal", 0, 3),
                ("a short wait", ":", 1, 15)):
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / "it's a run"
                (root / "episodes").mkdir(parents=True)
                _ = (root / "episodes/one").write_text("waiting memory\n")
                _ = (root / "helper.signal").write_text("1\n")
                _ = (root / "check.sh").write_text("echo check >> starts\necho 'refresh 300'\nexit 3\n")
                script = "\n".join((
                    "set -euo pipefail",
                    'verify_helper() { [[ "${2:-}" != create-fifo ]] || mkfifo "$3"; }',
                    "exec_verify_wait() { return 1; }",
                    "placement_wait_clock() { PLACEMENT_WAIT_NOW=$((${TICK:-0} * 1000000)); }",
                    "placement_wait_sleep() {",
                    "    TICK=$((${TICK:-0} + 1)); echo second >> starts",
                    f"    if (( TICK == 3 )); then {change}; fi",
                    "}",
                    'HOLD_WAIT_DIR=$PWD PLACEMENT_CALL_NUMBER=1 PLACEMENT_EPISODE=one VERIFY_EXIT_STDERR_FD=""',
                    'PY=/bin/sh LOCAL_RELEASE_WAIT_SCRIPT="$PWD/check.sh" BUILDLOG_CALL_ID=call BUILD_TARGETS_POLL_S=15',
                    'PLACEMENT_EPISODE_FILE="$PWD/episodes/one" PLACEMENT_SEEN_LINE="waiting memory"',
                    f'PLACEMENT_WAIT_SHORT={short} TREE_WATCH_DIR=$PWD VERIFY_HELPER_LOCK="$PWD/helper"',
                    "PLACEMENT_SIGNAL_SENT=1",
                    *(shell_function(source, function) for function in
                      ("first_free_fd", "open_verify_wait_gate", "release_verify_wait_gate",
                       "collect_placement_release_status", "wait_for_placement", "placement_wait_stamp",
                       "wait_placement_step", "wait_for_verify_placement_release")),
                    "wait_for_verify_placement_release resource assignment",
                ))
                environment = {**verify_test_environment(), "VERIFY_START_DIR": str(Path(__file__).resolve().parent)}
                result = subprocess.run(["bash", "-c", script], cwd=root, env=environment, stdin=subprocess.DEVNULL,
                                        capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((root / "starts").read_text().splitlines(), ["check"] + ["second"] * seconds)

    def test_a_line_that_changes_in_the_ask_ends_the_wait_at_once(self) -> None:
        starts, seconds = self.run_route(on_ask="""
            if (( ASKS == 2 )); then return 74; fi
            publish 'available local natedev'""")
        self.assertEqual((starts, seconds), (["ask", "helper", "ask"], 0))

    def test_a_signal_that_the_run_ignores_wakes_it_one_time(self) -> None:
        starts, seconds = self.run_route("""
            if (( TICK == 5 )); then trap '' HUP; echo 1 > helper.signal; fi""")
        self.assertEqual((starts, seconds), (["ask", "check", "helper", "ask", "check"], 90))

    def test_each_change_of_the_line_wakes_the_wait_at_once(self) -> None:
        for name, change in (("grant", "publish 'available local natedev'"), ("remote start", "publish 'assigned mac mac'"),
                             ("only an ask helps", "publish waiting"), ("other kind", "publish 'waiting mac'"),
                             ("withdrawn", "rm episodes/one")):
            with self.subTest(name):
                self.assertEqual(self.run_line_wait("waiting memory", "waiting memory",
                                                    f"if (( TICK == 3 )); then {change}; fi"), (1, 3))
        with self.subTest("the first store"):
            self.assertEqual(self.run_line_wait("", "", "if (( TICK == 3 )); then publish waiting; fi"), (1, 3))

    def test_a_change_before_the_first_look_wakes_the_wait(self) -> None:
        for seen, line in (("waiting memory", "available local natedev"), ("waiting memory", ""), ("", "waiting")):
            with self.subTest(seen=seen, line=line):
                self.assertEqual(self.run_line_wait(seen, line), (0, 0))

    def test_the_same_line_again_wakes_nobody_before_the_refresh_time(self) -> None:
        for line in ("waiting memory", "waiting mac"):
            with self.subTest(line=line):
                self.assertEqual(self.run_line_wait(line, line, f"publish '{line}'", refresh_seconds=40), (1, 40))

    def test_a_wait_that_only_an_ask_moves_keeps_the_short_time(self) -> None:
        for line, short in (("", 0), ("waiting", 0), ("assigned mac mac", 0), ("available mac mac", 0),
                            ("waiting memory", 1)):
            with self.subTest(line=line, short=short):
                self.assertEqual(self.run_line_wait(line, line, short=short), (1, 15))

    def test_a_changed_tree_and_a_recorded_signal_wake_the_wait(self) -> None:
        for name in ("state.tree_changed", "helper.signal"):
            with self.subTest(name):
                self.assertEqual(self.run_line_wait("waiting memory", "waiting memory",
                                                    f"if (( TICK == 2 )); then echo 1 > {name}; fi"), (1, 2))

    def test_only_a_hold_change_starts_another_check(self) -> None:
        self.assertEqual(self.run_line_wait("waiting memory", "waiting memory", """
            if (( TICK == 5 )); then touch -d @1000000000 holds; fi
            if (( TICK == 9 )); then publish waiting; fi"""), (2, 9))

    def assert_missing_fixture_ends_wait(self, script: str) -> str:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / "fixture"
            fixture.touch()
            ready = root / "ready"
            calls = root / "calls"
            environment = {**os.environ, "FIXTURE": str(fixture),
                           "READY": str(ready), "CALLS": str(calls)}
            command = r"""
set -euo pipefail
exec 3<&0
wait_fixture() {
    if [[ -s "$CALLS" ]]; then
        printf 'repeat\n' >> "$CALLS"
        exit 74
    fi
    printf 'attempt\n' >> "$CALLS"
    : > "$READY"
    read -r -u 3
    [[ -e "$FIXTURE" ]] || return 73
}
"""
            with process_supervisor.launch(["bash", "-c", command + script], env=environment,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
                wait_until(ready.exists, root, processes=(process,))
                fixture.unlink()
                assert process.stdin is not None
                _ = process.stdin.write("\n")
                process.stdin.flush()
                output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(process.returncode, 73, output + errors)
                self.assertEqual(calls.read_text().splitlines(), ["attempt"])
                return output

    def test_placement_wait_propagates_a_deleted_fixture_failure(self) -> None:
        source = Path(__file__).with_name("verify.sh").read_text()
        script = "\n".join((
            "PY=wait_fixture LOCAL_RELEASE_WAIT_SCRIPT=wait BUILDLOG_CALL_ID=call",
            "PHASE_RESOURCE_WAIT='' PLACEMENT_WAIT_MEMORY=0 PLACEMENT_EVIDENCE_EPISODE=''",
            "HOLD_WAITER_PID='' PLACEMENT_EPISODE=one STEP_TARGET_TABLE='' PINNED_TARGET=''",
            "release_token() { :; }",
            "check_routing_hold() { :; }",
            "placement_attempts=0",
            "placement_once() { (( ++placement_attempts == 1 )) && return 78; return 74; }",
            "start_routing_wait() { :; }",
            "build_hold_nothing_held() { return 0; }",
            shell_function(source, "wait_for_placement"),
            shell_function(source, "placement_wait_clock"),
            shell_function(source, "route_test"),
            "status=0; route_test || status=$?",
            'printf "waiter=%s\n" "$HOLD_WAITER_PID"; exit "$status"',
        ))
        self.assertEqual(self.assert_missing_fixture_ends_wait(script), "waiter=\n")

    def test_token_wait_propagates_a_deleted_pause_fixture_failure(self) -> None:
        source = Path(__file__).with_name("verify.sh").read_text()
        script = "\n".join((
            "TOKEN_USED=1 TOKEN_HELD=0 TOKEN_WAIT_NOTE_MIN=5",
            "TOKEN_FIRST_WAIT_DONE=0 TOKEN_WAIT_HOLD_CHECK='' TOKEN_WAITER_FILE=$FIXTURE.waiter",
            "buildlog_check_nested_step() { :; }",
            "sync_token_state() { :; }",
            "token_wait_clock() { TOKEN_CLOCK_NOW=0; }",
            "count_token_waiters_ahead() { TOKEN_WAITERS_AHEAD=1; }",
            "phase_wait_start() { :; }",
            "phase_wait_finish() { :; }",
            "token_wait_note() { :; }",
            "sleep() { wait_fixture; }",
            shell_function(source, "token_wait_left"),
            shell_function(source, "check_token_supersession"),
            shell_function(source, "token_wait_superseded"),
            shell_function(source, "token_wait_owner_alive"),
            shell_function(source, "token_wait_check"),
            shell_function(source, "token_wait_announce"),
            shell_function(source, "token_wait_loop"),
            shell_function(source, "acquire_token"),
            "status=0; acquire_token || status=$?",
            '[[ ! -e "$TOKEN_WAITER_FILE" ]] || exit 75',
            'exit "$status"',
        ))
        self.assertEqual(self.assert_missing_fixture_ends_wait(script), "")


class ReleaseDeadlineTests(unittest.TestCase):
    def test_wait_returns_by_its_deadline_when_irrelevant_events_never_stop(self) -> None:
        from scripts.lib.release_waiter import LocalReleaseEvents

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "watched"
            directory.mkdir()
            with LocalReleaseEvents(directory, directory) as waiter:
                waiter.arm()
                noise = directory / ".noise"
                noise.touch()
                batch = os.read(waiter.descriptor, 65536)
                _ = noise.write_text("noise")
                duration = 0.05
                deadline = time.monotonic() + duration
                limit = deadline + 5

                def continuous_events(descriptor: int, size: int) -> bytes:
                    del descriptor, size
                    if time.monotonic() >= limit:
                        raise AssertionError("The wait must return while events continue.")
                    return batch

                with mock.patch.object(os, "read", side_effect=continuous_events):
                    waiter.wait(duration)
                finished = time.monotonic()
                self.assertGreaterEqual(finished, deadline)
                self.assertLess(finished, limit)


class OpenLogWaitTests(unittest.TestCase):
    def test_shared_wait_reads_a_line_before_the_writer_closes(self) -> None:
        cases = (("open log", self.assert_wait_reads_open_log),
                 ("guardian status", self.assert_wait_reads_guardian_status))
        for source, check in cases:
            with self.subTest(source=source):
                check()

    def assert_wait_reads_open_log(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            log = directory / "output.log"
            log.touch()
            write = threading.Event()
            close = threading.Event()

            def writer() -> None:
                with log.open("a") as stream:
                    if write.wait(TEST_HANG_GUARD_SECS):
                        _ = stream.write("ready\n")
                        stream.flush()
                        _ = close.wait(TEST_HANG_GUARD_SECS)

            def ready() -> bool:
                found = "ready\n" in log.read_text()
                write.set()
                return found

            worker = threading.Thread(target=writer)
            worker.start()
            try:
                wait_until(ready, directory, watch_writes=True)
                self.assertIn("ready\n", log.read_text())
                self.assertTrue(worker.is_alive(), "The writer must keep the log open.")
            finally:
                close.set()
                worker.join(TEST_HANG_GUARD_SECS)

    def assert_wait_reads_guardian_status(self) -> None:
        command = ["sh", "-c", "exit 7"]
        report_after_check = """
"$@" &
child=$!
wait "$child"
status=$?
printf '%s\\n' "$child"
read -r release
printf '%s\\n' "$status"
"""
        with tempfile.TemporaryDirectory() as temporary, subprocess.Popen(
                ["sh", "-c", report_after_check, "guardian", *command],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=False) as guardian:
            directory = Path(temporary) / "state"
            directory.mkdir()
            release, reports = guardian.stdin, guardian.stdout
            assert release is not None and reports is not None
            self.assertTrue(select.select([reports], [], [], TEST_HANG_GUARD_SECS)[0],
                            "The guardian must report the reaped child.")
            pid = int(cast(bytes, reports.readline()))
            status = process_supervisor.StatusPipe(os.dup(reports.fileno()))
            with process_supervisor.ManagedProcess(command, guardian, process_supervisor.OwnershipWriter(-1),
                                                   status, pid, text=False) as process:
                def exited() -> bool:
                    exit_status = process.poll()
                    release.close()
                    return exit_status is not None

                try:
                    wait_until(exited, directory, timeout=5, processes=(process,))
                    self.assertEqual(process.returncode, 7)
                finally:
                    release.close()


if __name__ == "__main__":
    _ = unittest.main()
