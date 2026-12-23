"""Check hold dispatch and hold events for configured SSH targets."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import timedelta
import io
import subprocess
from typing import cast, override
from unittest import mock
import unittest

from scripts.build_hold import hold_enforcer
from scripts.build_queue import named_machines
from scripts.production import hold_words, producer_map, staff
from scripts.lint.memory_test_support import write_config_fixture
from scripts.build_hold.shared_state_defaults import ssh_hold_target, target_directory
from scripts.build_targets import targets
from scripts.mac_test.test_target_state import NOW, IsolatedTargetState, build_hold
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, isolated_staff_file

FUTURE_RELEASE_ETA = ("--release-eta", "13:00", "--zone", "UTC")

class TargetHoldTests(IsolatedTargetState):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = write_config_fixture(self.root / "mac_test.conf", "block_max_hours=2\nci_repo=")
        _ = (self.root / "linux.conf").rename(self.root / "mac-linux.conf")
        config = self.config.read_text().replace("targets=mac,linux,", "targets=mac,mac-linux,")
        config = config.replace(".linux=", ".mac-linux=").replace("=linux.conf", "=mac-linux.conf")
        _ = self.config.write_text(config + "default_target=natedev\n")
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        for name in ("alice", "bob"):
            _ = fixture_member("producer", name=name)
        (self.root / "proc").mkdir()
        _ = self.enterContext(mock.patch.object(hold_enforcer, "start"))
        _ = self.enterContext(mock.patch.object(hold_enforcer, "wait_for_kept_runs", return_value=0))
        _ = self.enterContext(mock.patch.object(build_hold, "print_hold_audit"))

    def invoke_hold(self, arguments: list[str]) -> subprocess.CompletedProcess[str]:
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            try:
                status = build_hold.main(arguments)
            except SystemExit as error:
                status = error.code if isinstance(error.code, int) else 1
        return subprocess.CompletedProcess(arguments, status, output.getvalue(), errors.getvalue())

    def test_clear_checks_the_order_before_writing_and_notifies_the_duty_producer(self) -> None:
        agent = fixture_member("showrunner", name="director")
        producer = fixture_member("producer", name="alice")
        duty = replace(agent, duties=(staff.Duty.BUILD_QUEUE_ALERTS,))
        members = staff.StaffSnapshot((producer, duty))
        base = ["clear", "--holder", agent.id, "--for", "maintenance", "--proc-root", str(self.root / "proc")]
        args = [*base, *FUTURE_RELEASE_ETA]
        order = ["--words", "stop the builds", "--tab", "queue", "--time", "13:15"]
        with (mock.patch.object(staff, "initial_snapshot", return_value=members),
              mock.patch.object(producer_map, "read_rows", return_value=producer_map.ProducerMapSnapshot({agent.id: producer.id})),
              mock.patch.object(named_machines, "hold_caller", return_value=agent) as caller,
              mock.patch.object(hold_enforcer, "start") as start,
              mock.patch.object(build_hold, "send_holder_message", return_value=build_hold.HolderMessageSent()) as send):
            for parts, missing in (([], "--words, --tab, --time"), (order[:2], "--tab, --time"),
                                   (order[2:], "--words"), (order[:4], "--time"),
                                   ([*order[:2], "--tab", " ", *order[4:]], "--tab"),
                                   ([*order[:5], "2026-11-01T12:01"], "future")):
                with self.subTest(parts=parts):
                    before = self.snapshot()
                    result = self.invoke_hold([*args, *parts])
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn(missing, result.stdout)
                    self.assertEqual(self.snapshot(), before)
                    start.assert_not_called()
                    send.assert_not_called()
            caller.return_value = named_machines.NotProducer("no proof")
            self.assertEqual(self.invoke_hold(args).returncode, 2)
            caller.return_value = agent
            with mock.patch.object(build_hold, "send_holder_message", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    _ = self.invoke_hold([*args, *order])
            start.assert_called_once()
            result = self.invoke_hold([*args, *order])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            path = self.root / "holders" / agent.id
            saved = build_hold.read_holder(path).words
            assert isinstance(saved, hold_words.HoldWords)
            self.assertEqual(saved.said_at, NOW.replace(hour=13, minute=15) - timedelta(days=1))
            self.assertEqual(saved.quote, "stop the builds")
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0], producer.id)
            for value in ("natedev", "director", "stop the builds", "queue", "13:15"):
                self.assertIn(value, cast(str, send.call_args.args[1]))
            self.assertEqual(self.invoke_hold([*args, *order]).returncode, 0)
            self.assertEqual(send.call_count, 2)
            with mock.patch.object(build_hold, "send_release_broadcast"):
                self.assertEqual(self.invoke_hold(["release", "--holder", agent.id]).returncode, 0)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(self.invoke_hold([*args, *order]).returncode, 0)
            self.assertEqual(send.call_count, 3)
            caller.return_value = named_machines.UserTerminal()
            send.reset_mock()
            self.assertEqual(self.invoke_hold(args).returncode, 0)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0], producer.id)
            self.assertIn("terminal with no agent", cast(str, send.call_args.args[1]))
            self.assertIsInstance(build_hold.read_holder(path).words, hold_words.WordsNotRecorded)
            send.return_value = build_hold.HolderMessageFailed("sender unavailable")
            for record, failure in ((members, "sender unavailable"), (staff.StaffSnapshot((agent,)), "BUILD_QUEUE_ALERTS")):
                with mock.patch.object(staff, "initial_snapshot", return_value=record):
                    purpose = f"maintenance during {failure}"
                    failed_send = args.copy()
                    failed_send[failed_send.index("--for") + 1] = purpose
                    result = self.invoke_hold(failed_send)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(failure, result.stdout)
                    self.assertEqual(result.stdout.count("The producer got no message."), 1)
                    self.assertEqual(build_hold.read_holder(path).purpose, purpose)

    def test_release_and_unblock_check_the_staff_id_and_the_producers_answer(self) -> None:
        holder = fixture_member("showrunner", name="director")
        restarted = replace(holder, current_session=staff.StaffId(fixture_runtime_id("new session")))
        own = fixture_member("producer", name="alice")
        other = fixture_member("producer", name="bob")
        worker = fixture_member("worker", name="assistant", parent=holder.id)
        outsider = fixture_member("showrunner", name="outsider")
        cases: tuple[tuple[named_machines.HoldCaller, str, int, tuple[str, ...]], ...] = (
            (worker, "yes", 1, ()), (outsider, "yes", 1, ()), (named_machines.NotProducer("no proof"), "yes", 1, ()),
            (other, "", 2, ()), (restarted, "", 0, ()), (own, "", 0, (holder.id,)),
            (other, "alice agrees", 0, (holder.id, own.id)), (named_machines.UserTerminal(), "", 0, (holder.id, own.id)),
        )
        with (mock.patch.object(producer_map, "read_rows", return_value=producer_map.ProducerMapSnapshot({holder.id: own.id})),
              mock.patch.object(build_hold, "send_release_broadcast")):
            for command in ("release", "unblock"):
                for caller, answer, status, recipients in cases:
                    with (self.subTest(command=command, caller=caller, answer=answer),
                          mock.patch.object(named_machines, "hold_caller", return_value=caller),
                          mock.patch.object(build_hold, "send_holder_message", return_value=build_hold.HolderMessageSent()) as send):
                        if command == "release":
                            start = self.invoke_hold(["drain", "--holder", holder.id, "--for", "test",
                                                      *FUTURE_RELEASE_ETA, "--proc-root", str(self.root / "proc")])
                            invoke = self.invoke_hold
                            target = "natedev"
                        else:
                            start = self.block("mac", holder.id)
                            invoke = self.invoke_mac
                            target = "mac"
                        self.assertEqual(start.returncode, 0, start.stdout + start.stderr)
                        before = self.snapshot()
                        if command == "unblock" and caller == own:
                            wrong = invoke([command, "--holder", other.id])
                            self.assertEqual(wrong.returncode, 1)
                            self.assertIn("Only director, a producer or nate at a user terminal can end this hold.", wrong.stdout)
                            self.assertEqual(self.snapshot(), before)
                        result = invoke([command, "--holder", holder.id, *(["--words", answer] if answer else [])])
                        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                        if status:
                            self.assertEqual(self.snapshot(), before)
                            self.assertIn(own.name if status == 2 else holder.name, result.stdout)
                        self.assertCountEqual([call.args[0] for call in send.call_args_list], recipients)
                        for call in send.call_args_list:
                            self.assertIn(target, cast(str, call.args[1]))
                            self.assertIn(caller.name if isinstance(caller, staff.StaffRow) else "terminal", cast(str, call.args[1]))
                            if answer:
                                self.assertIn(answer, cast(str, call.args[1]))
                                self.assertTrue(cast(str, call.args[1]).endswith(f'The answer was "{answer}".'))

    def test_unsupported_targets_do_not_change_any_target(self) -> None:
        before = self.snapshot()
        for action in ("clear", "drain", "release"):
            for name in ("unknown", "aws", "all"):
                with self.subTest(action=action, target=name):
                    arguments = [action, name]
                    if action != "release":
                        arguments.extend(["--for", "private test"])
                    result = self.invoke_hold(arguments)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertEqual(result.stdout, f"build_hold: unknown hold target {name}; valid targets: mac, mac-linux, linux-two, natedev\n")
                    self.assertEqual(result.stderr, "")
                    self.assertEqual(self.snapshot(), before)

    def test_default_and_explicit_natedev_clear_drain_and_release_use_local_records(self) -> None:
        for action in ("clear", "drain"):
            for selection in ([], ["natedev"]):
                with self.subTest(action=action, selection=selection), \
                     mock.patch.object(build_hold.hold_enforcer(), "start"), \
                     mock.patch.object(build_hold.hold_enforcer(), "wait_for_kept_runs", return_value=0), \
                     mock.patch.object(build_hold, "print_hold_audit"), \
                     mock.patch.object(build_hold, "record_hold_event"):
                    result = self.invoke_hold([action, *selection, "--holder", "alice", "--for", "inspect local",
                                               *FUTURE_RELEASE_ETA,
                                               "--proc-root", str(self.root / "proc")])
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    path = self.root / "holders" / build_hold.holder_of("alice").key
                    self.assertTrue(path.is_file())
                    result = self.invoke_hold(["release", *selection, "--holder", "alice"])
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertFalse(path.exists())

    def test_clear_drain_and_release_use_independent_records(self) -> None:
        key = build_hold.holder_of("alice").key
        for action in ("clear", "drain"):
            with self.subTest(action=action):
                for name in ("mac", "mac-linux", "linux-two", "natedev"):
                    args = [action, name, "--holder", "alice", "--for", name,
                            "--proc-root", str(self.root / "proc"), "--zone", "UTC", "--release-eta"]
                    before = self.snapshot()
                    refused = self.invoke_hold([*args, "14:01"])
                    self.assertEqual(refused.returncode, 2, refused.stderr)
                    self.assertEqual(refused.stdout, f"build_hold: a {name} hold lasts at most 2 hours. "
                                     + "To hold longer, run the same command again before the hold ends.\n")
                    self.assertEqual(self.snapshot(), before)
                    for end in ("13:00", "14:00"):
                        result = self.invoke_hold([*args, end])
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        self.assertIn(name, result.stdout)
                    with ssh_hold_target("" if name == "natedev" else name):
                        directory = build_hold.holder_directory()
                        self.assertEqual(build_hold.release_cycle(directory, key, ended_by=NOW.replace(hour=13)),
                                         build_hold.HOLD_CONTINUES)
                        self.assertEqual(build_hold.read_holder(directory / key).release,
                                         build_hold.KnownReleaseEta(NOW.replace(hour=14)))
                        self.assertEqual(list(directory.iterdir()), [directory / key])
                for name in ("mac-linux", "mac", "linux-two", "natedev"):
                    with ssh_hold_target("" if name == "natedev" else name):
                        path = build_hold.holder_directory() / key
                    self.assertEqual(build_hold.read_holder(path).purpose, name)
                    state = targets.target_state(self.selected_target(name))
                    self.assertIsInstance(state, targets.Held)
                    assert isinstance(state, targets.Held)
                    self.assertEqual(state.reason, name)
                    result = self.invoke_hold(["release", name, "--holder", "alice"])
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertFalse(path.exists())
                    self.assertIsInstance(targets.target_state(self.selected_target(name)), targets.Free)
                self.assertFalse((target_directory("mac") / "holders" / key).exists())


if __name__ == "__main__":
    _ = unittest.main()
