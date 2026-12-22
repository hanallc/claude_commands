"""Check hold dispatch and hold events for configured SSH targets."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import subprocess
from typing import override
from unittest import mock
import unittest

from scripts.build_hold import hold_enforcer
from scripts.lint.memory_test_support import write_config_fixture
from scripts.build_hold.shared_state_defaults import ssh_hold_target, target_directory
from scripts.build_targets import targets
from scripts.mac_test.test_target_state import NOW, IsolatedTargetState, build_hold
from scripts.production.staff_test_support import fixture_member, isolated_staff_file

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
