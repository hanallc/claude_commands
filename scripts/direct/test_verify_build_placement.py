"""Check Verify's Cargo placement with private Git worktrees and a Cargo stub."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock
from typing import cast, override

from scripts.build_queue import admission_protocol as wire, admission_service as service
from scripts.build_queue.admission_jobs import VerifyCall
from scripts.build_queue.admission_test_support import caller_admission
from scripts.build_queue.queue_view_test_support import publish_queue_view
from scripts.build_queue.test_place_take import UNIT, REPLACED, run_number, run_since, unit_request
from scripts.copies import copies
from scripts.direct.verify_doc_test_support import VERIFY, PrivateVerifyDocFixture
from scripts.lib import build_folders, build_folders_test_support, copy_record
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.testing_marker import TEST_RUN_FOLDER_ENV
from scripts.lint.memory_test_support import write_config_fixture, write_pressure_reading, write_private_build_roots


CARGO = """
import json
import os
from pathlib import Path
import sys

target = os.environ.get("CARGO_TARGET_DIR", str(Path.cwd() / "target"))
build = os.environ.get("CARGO_BUILD_BUILD_DIR", target)
with open(os.environ["TEST_CARGO_EVENTS"], "a", encoding="utf-8") as events:
    events.write(json.dumps([sys.argv[1], target, build]) + "\\n")
if sys.argv[1] == "metadata":
    metadata = json.loads(os.environ["TEST_METADATA"])
    metadata["target_directory"] = target
    metadata["packages"][0]["targets"].append({"name": "alpha", "kind": ["bin"]})
    print(json.dumps(metadata))
elif sys.argv[1] == "build":
    directory = Path(target).resolve()
    assert directory.is_relative_to(Path(os.environ["TEST_CARGO_EVENTS"]).parent / "build"), target
    binary = directory / "debug/alpha"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.touch()
    binary.chmod(0o755)
elif sys.argv[1] != "check":
    raise SystemExit("unexpected Cargo command: " + repr(sys.argv[1:]))
"""
# The removal guard accepts only /build, so this sweep gives it the private build root.
SWEEP = """
from functools import partial
from pathlib import Path
import sys

from scripts.lib import removal_guard
from scripts.lint import sweep

build = Path(sys.argv[1])
removal_guard.read = partial(removal_guard.read, build_top=build, mount_reader=lambda: (Path("/"), build),
                             names=removal_guard.KnownNames(frozenset({"workspace"}), frozenset()))
raise SystemExit(sweep.main(["--unused-folders", "--dry-run"]))
"""


@unittest.skipUnless(sys.platform == "linux", "requires the Linux admission fixture")
class VerifyBuildPlacementTests(PrivateVerifyDocFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        (self.root / "build").mkdir(exist_ok=True)

    def detached_checkout(self, path: Path) -> Path:
        _ = self.git("worktree", "add", "--quiet", "--detach", str(path), "HEAD")
        return path

    def verify_cargo(self, checkout: Path, verb: str = "build", *options: str) -> subprocess.CompletedProcess[str]:
        env = self.environment.copy()
        _ = env.setdefault(TEST_RUN_FOLDER_ENV, str(self.root))
        _ = env.pop("CARGO_TARGET_DIR", None)
        _ = env.pop("CARGO_BUILD_BUILD_DIR", None)
        self.executable(self.root / "bin/cargo", CARGO)
        metadata = cast(dict[str, object], json.loads(env["TEST_METADATA"].replace(str(self.repo), str(checkout))))
        env["TEST_METADATA"] = json.dumps(metadata)
        flags = ["--attached"] if verb == "build" else []
        return subprocess.run(["bash", str(self.verify_script), verb, "alpha", *flags, *options], cwd=checkout,
                              env=env, capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)

    def cargo_events(self) -> list[tuple[str, Path, Path]]:
        events: list[tuple[str, Path, Path]] = []
        for line in self.events.read_text().splitlines():
            command, target, build = cast(list[str], json.loads(line))
            events.append((command, Path(target), Path(build)))
        return events

    def test_replace_refusal_starts_no_build(self) -> None:
        self.environment["BUILDLOG_UNIT"] = UNIT
        number = "20261225T082204-11-96dd"
        result = self.verify_cargo(self.repo, "build", "--replace", number)
        self.assertEqual(result.stderr.count(f"--replace {number} names no waiting run"), 1, result.stderr)
        self.assertNotIn("admission service unavailable", result.stderr)
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.events.exists() and any(event[0] == "build" for event in self.cargo_events()))

    def test_a_replace_that_is_not_a_run_number_starts_no_build(self) -> None:
        for value in ("111:222", ""):
            with self.subTest(value=value):
                result = self.verify_cargo(self.repo, "build", "--replace", value)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (2, "",
                    f"verify.sh: --replace {value or '(nothing)'} is not a run number. Use the number in the start message "
                    + "of the run, for example 20261225T082204-1464073-96dd. A run with no start message has no number\n"))
        self.assertFalse(self.events.exists())

    def test_replace_takes_the_first_of_two_places_without_changing_the_call(self) -> None:
        self.environment["BUILDLOG_UNIT"] = UNIT
        fixture = caller_admission(self, self.root, self.environment)
        with fixture.loop_turn():
            fixture.hold_starts()
            runs = (fixture.run_owner(), fixture.run_owner())
            requests = [unit_request(fixture, run, repository="workspace", since=fixture.clock.now() - age)
                        for run, age in zip(runs, (10, 20))]
            for old in requests:
                self.assertIsInstance(fixture.server.handle_request(old)[0], wire.Wait)
        handle = fixture.server.handle_request
        seen: list[tuple[wire.Identity, float]] = []

        def observe(request: wire.Request,
                    connection: service.Connection | service.NoConnection = service.NO_CONNECTION) -> list[wire.Reply]:
            replies = handle(request, connection)
            if isinstance(request, wire.PlacementRequest) and isinstance(request.run, wire.RunIdentity):
                write_pressure_reading(fixture.readings.pressure_path)
                if not seen and not isinstance(replies[0], wire.Refused):
                    seen.append((request.identity, run_since(fixture, request.run)))
            return replies

        options = [word for run in runs for word in ("--replace", run_number(run).text)]
        with mock.patch.object(fixture.server, "handle_request", side_effect=observe):
            result = self.verify_cargo(self.repo, "build", *options)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        identity, since = seen[0]
        self.assertEqual(since, requests[1].since)
        self.assertEqual(identity.replaces, tuple(run_number(run) for run in runs))
        assert isinstance(identity.verify, VerifyCall)
        self.assertNotIn("--replace", identity.verify.call)
        with fixture.loop_turn():
            for old in requests:
                self.assertEqual(handle(old), [REPLACED])

    def test_detached_checkout_gets_a_reusable_target_that_the_sweep_sees(self) -> None:
        checkout = self.detached_checkout(self.root / "session/warm/hana")
        for command in ("build", "check"):
            result = self.verify_cargo(checkout, command)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        events = self.cargo_events()
        self.assertEqual([command for command, _, _ in events], ["metadata", "build", "metadata", "check"])
        target = events[0][1]
        self.assertTrue(target.is_relative_to(self.root / "build"), target)
        self.assertTrue(target.is_dir())
        self.assertTrue(all(output == target == build for _, output, build in events), events)
        self.assertFalse((checkout / "target").exists())
        lease = cast(dict[str, object], json.loads(build_folders.lease_path(target).read_text()))
        self.assertIsInstance(lease["pid"], int)
        self.assertGreater(cast(int, lease["pid"]), 0)
        (self.root / "workspaces/workspace").mkdir(parents=True)
        os.utime(target / build_folders.COPY_USE_STAMP, (0, 0))
        build = self.root / "build"
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 build_folders_test_support.worktree_build_root_settings(build))
        # The private queue service writes the same view file, so it stops before the test publishes its view.
        caller_admission(self, self.root, self.environment).close()
        publish_queue_view(Path(self.environment["BUILDLOG_DIR"]))
        sweep = subprocess.run([VERIFY.parents[1] / "lib/py", "-c", SWEEP, build], cwd=checkout,
                               env={**self.environment, "PYTHONPATH": str(VERIFY.parents[2])},
                               capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(sweep.returncode, 0, sweep.stdout + sweep.stderr)
        self.assertIn(f"would remove {target}: ", sweep.stdout, sweep.stdout + sweep.stderr)

    def task_clone(self, owner: str = "") -> Path:
        with mock.patch.dict(os.environ, self.environment, clear=True):
            clone = copies.clone(self.repo, "gate:placement", "clone", owner=owner)
            self.assertTrue(copy_record.is_build_clone(clone))
        return clone

    def assert_output_in_clone(self, clone: Path, parent: str) -> None:
        self.assertEqual(clone.parent, self.root / "build" / parent)
        result = self.verify_cargo(clone)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        target = clone / "target"
        self.assertEqual(self.cargo_events(), [("metadata", target, target), ("build", target, target)])
        self.assertTrue((target / "debug/alpha").is_file())
        self.assertFalse(target.is_symlink())
        self.assertEqual(list((self.root / "build").rglob(".verify")), [])

    def test_clone_in_a_unit_folder_holds_its_output(self) -> None:
        self.assert_output_in_clone(self.task_clone("unit"), "workspace/unit")

    def test_clone_without_an_owner_holds_its_output(self) -> None:
        self.assert_output_in_clone(self.task_clone(), "workspace/.clone")

    def test_clone_of_a_source_without_an_origin_holds_its_output(self) -> None:
        _ = self.git("remote", "remove", "origin")
        self.assert_output_in_clone(self.task_clone(), "clones/.clone")

    def test_old_clone_in_the_build_root_holds_its_output(self) -> None:
        with mock.patch.object(copies, "clone_unit_folder", return_value=self.root / "build"):
            clone = self.task_clone()
        self.assertRegex(clone.name, r"^clone-")
        self.assert_output_in_clone(clone, "")

    def test_unsafe_target_parent_refuses_before_any_cargo_call(self) -> None:
        checkout = self.detached_checkout(self.root / "session/warm/hana")
        root = self.root / "build"
        unsafe = self.root / "system-output"
        unsafe.mkdir()
        (root / "workspace").mkdir()
        (root / "workspace/.verify").symlink_to(unsafe, target_is_directory=True)
        result = self.verify_cargo(checkout)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        errors = [line for line in result.stderr.splitlines() if "cannot place Cargo output" in line]
        self.assertEqual(len(errors), 1, result.stderr)
        self.assertIn(str(checkout), errors[0])
        self.assertIn(".verify", errors[0])
        self.assertFalse(self.events.exists())
        self.assertEqual(list(unsafe.iterdir()), [])

    def test_managed_worktree_keeps_its_target_link(self) -> None:
        checkout = self.detached_checkout(self.root / "workspaces/workspace/unit/phase")
        assigned = self.root / "build/workspace/unit/phase"
        assigned.mkdir(parents=True)
        link = checkout / "target"
        link.symlink_to(assigned, target_is_directory=True)
        result = self.verify_cargo(checkout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.cargo_events(), [("metadata", assigned, assigned), ("build", assigned, assigned)])
        self.assertEqual(link.readlink(), assigned)

    def test_another_host_uses_the_home_build_root(self) -> None:
        home = Path(self.environment["HOME"])
        build_root = home / "build"
        config = Path(self.environment["CONF_DIR"]) / "build_folders.conf"
        write_private_build_roots(config, Path("~/build"))
        managed = self.detached_checkout(home / "worktrees/workspace/unit/phase")
        assigned = build_root / "workspace/unit/phase"
        assigned.mkdir(parents=True)
        (managed / "target").symlink_to(assigned, target_is_directory=True)
        detached = self.detached_checkout(home / "session/hana")
        environment = self.environment.copy()
        _ = environment.pop("CARGO_TARGET_DIR", None)
        _ = environment.pop("CARGO_BUILD_BUILD_DIR", None)
        environment["PYTHONPATH"] = str(VERIFY.parents[2])
        program = """\
import os
import sys
from unittest.mock import patch
from scripts.direct import verify_target

with patch("socket.gethostname", return_value="fixture-host"), patch.object(
    verify_target.folder_publication, "publication_test_run", return_value=None,
):
    raise SystemExit(verify_target.main([sys.argv[1], str(os.getpid())]))
"""
        for checkout in (managed, detached):
            with self.subTest(checkout=checkout):
                result = subprocess.run([sys.executable, "-c", program, checkout], cwd=checkout,
                                        env=environment, capture_output=True, text=True, check=False,
                                        timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                target, build = map(Path, result.stdout.splitlines())
                self.assertEqual(target, build)
                if checkout == managed:
                    self.assertEqual(target, assigned)
                else:
                    self.assertEqual(target.parent, build_root / "workspace/.verify")
                    self.assertRegex(target.name, r"^w-[0-9a-f]{64}$")
                self.assertTrue(target.is_dir())


if __name__ == "__main__":
    _ = unittest.main()
