"""Check status lines and optional probes without contacting another host."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import subprocess
import tempfile
import threading
import time
from collections.abc import Generator, Iterable
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast, override

from unittest import mock
import unittest


from scripts.mac_test import command_capture, offload_folder_record
from scripts.build_queue import admission_client, admission_protocol, admission_records, admission_state
from scripts.build_queue.queue_fixture import queue_read_fixture
from scripts.build_queue.scope_activity import LiveBuildRun, NoLiveBuildRun
from scripts.build_hold.owning_session import NoOwningSession, OwningSession
from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.build_targets import build_targets
from scripts.lib import conf, machines, process_start as process_identity

from scripts.build_hold import build_hold, override_guard
from scripts.build_hold import owning_session as session_owner
from scripts.mac_test import eligibility, claim_state, mac_test, offload
from scripts.mac_test.mirror_root import MacMirrorRoot
from scripts.build_queue import placement
from scripts.direct.step_selection import Pinned, ROUTED, TargetSelection
from scripts.build_targets import targets, target_config
from scripts.buildlog.mac_idle_test_support import NotificationGuardedTestCase, write_idle_alert, write_live_mac_state
from scripts.message import roster
from scripts.message import session_send
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, isolated_staff_file
from scripts.buildlog import record, store
from scripts.build_targets.test_targets import END, NOW, SINCE, IsolatedTargetTest, fixture_mac_mirror
from scripts.lint.memory_test_support import (UNREACHABLE_WAIT_FIXTURE, UNREACHABLE_WAIT_FIXTURE_SECONDS,
                                              admission_policy_fixture, config_environment, write_config_fixture)
from scripts.lib import test_hang_guard
from scripts.copies import copies

FIXTURE_STATUS = "\n".join((
    "mac: free",
    "natedev: free",
    "",
))

REAL_SUBPROCESS_RUN = subprocess.run
REAL_SUBPROCESS_POPEN = subprocess.Popen
REAL_PROCESS_START_TIME = build_hold.process_start_time
REAL_RECORD_HOLD_EVENT = build_hold.record_hold_event
REAL_MAC_REPOSITORY_IDENTITY = claim_state.mac_repository_identity
REAL_BUILDLOG_ROOT = Path.home() / ".local/state/buildlog"
WAITING_SESSION = OwningSession("waiting-session")


@contextmanager
def pacific_zone() -> Generator[None, None, None]:
    try:
        with mock.patch.dict(os.environ, {"TZ": "America/Los_Angeles", "USER_ZONE": "America/Los_Angeles"}):
            time.tzset()
            yield
    finally:
        time.tzset()


def setUpModule() -> None:
    cache_home = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory(prefix="targets-cache-")))
    _ = cast(object, unittest.enterModuleContext(mock.patch.dict(os.environ, interpreter_cache_environment(cache_home))))


class HanaGpuCommandTests(unittest.TestCase):
    def test_legacy_machine_flags_do_not_pin_the_assignment(self) -> None:
        from scripts.aws_target.daily_limit import OutsideDailyLimit
        from scripts.aws_target.gate_pin import NO_PIN
        from scripts.build_queue import admission_wire as wire, execution_identity

        assignment = placement.PlacementAssignment("episode", "attempt",
            placement.PlacementDestination("ssh", "hana-gpu", "hana-gpu", claim_state.WHOLE_MAC),
            execution_identity.SourceKeyKnown("fixture-source"),
            placement.SubmittingOwner("fixture-local", 123, "fixture-start"), NoOwningSession(), 0)
        argv = ["build_targets.py", "run-hana-gpu", "--assignment-file", "assignment", "--repo-root", "/fixture/hana",
                "--package", "hana", "--result-file", "result", "--box-type", "g6.2xlarge", "--region=eu-south-1",
                "--outside-daily-limit", "fixture approval", "--", "cargo", "nextest"]

        with (mock.patch.object(sys, "argv", argv),
              mock.patch.object(wire, "read_assignment", return_value=wire.Assignment(assignment)),
              mock.patch("scripts.aws_target.hana_placement_adapter.run_gpu_assignment", return_value=0) as run):
            self.assertEqual(build_targets.main(), 0)

        run.assert_called_once_with(assignment, Path("/fixture/hana"), "hana", ("cargo", "nextest"), Path("result"),
                                    kind="test", pin=NO_PIN, daily_limit=OutsideDailyLimit("fixture approval"))


class FolderInvocationTests(NotificationGuardedTestCase):
    def test_probe_recovery_copies_under_the_fixed_mac_holder(self) -> None:
        args = build_targets.CliArguments()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args.target, args.repo_root, args.kind = "mac", str(root), "check"
            args.recovery_fd = os.open(os.devnull, os.O_RDONLY)
            target = target_config.SshTarget("mac", "macos", root / "mac_test.conf")
            connection = eligibility.SshConnectionSettings("fixture-mac", 1, 1, UNREACHABLE_WAIT_FIXTURE_SECONDS)
            config = eligibility.OffloadConfig(True, connection, 1, 1, 1, "1", {})
            resolved = claim_state.ResolvedMacMirror("key", "hana", "hana.json", "hana", str(root))
            saved = resolved.claim_repository(history_key=claim_state.KnownMacHistoryKey("https://fixture.invalid/hana"))
            events: list[str] = []

            def claim(controller: offload.ProcessController, *_args: object, **_kwargs: object) -> offload.FreshMacClaim:
                controller.mac_repository = saved
                events.append("claim")
                return offload.FreshMacClaim()

            @contextmanager
            def hold(controller: offload.ProcessController, *_args: object) -> Generator[None]:
                events.append("hold")
                yield
                self.assertEqual(controller.fixed_clearance, offload.FixedOffloadClearance.PERMITTED)
                events.append("clear")

            def scripts(*_args: object) -> bool:
                events.append("scripts")
                return True

            def source(*_args: object) -> offload.CopiedTree:
                events.append("source")
                return offload.CopiedTree(offload.KnownTreeKey("fixture"))

            def probe(*_args: object) -> offload.ProbeSnapshot:
                events.append("probe")
                return offload.ProbeSnapshot(10, "fixture-mac")

            def release(*_args: object, **_kwargs: object) -> offload.ClaimReleaseConfirmed:
                events.append("release")
                return offload.ClaimReleaseConfirmed()

            with (mock.patch.object(target_config, "configured_ssh_target", return_value=target),
                  mock.patch.object(build_targets, "ssh_target_config", return_value=config),
                  mock.patch.object(claim_state, "mac_repository_identity", return_value=resolved),
                  mock.patch.object(claim_state.ResolvedMacMirror, "claim_repository", return_value=saved),
                  mock.patch.object(mac_test, "free_now", return_value="bad"),
                  mock.patch.object(copies, "remote_lease", return_value=nullcontext()),
                  mock.patch.object(offload, "mac_mirror_root", return_value=MacMirrorRoot("mirrors")),
                  mock.patch.object(offload, "claim_for_run", side_effect=claim),
                  mock.patch.object(offload, "remote_fixed_folder", side_effect=hold),
                  mock.patch.object(offload, "copy_tracked_scripts", side_effect=scripts),
                  mock.patch.object(offload, "copy_tree_with_key", side_effect=source),
                  mock.patch.object(offload, "probe_mac", side_effect=probe),
                  mock.patch.object(offload, "finish_offload_claim", side_effect=release)):
                self.assertEqual(build_targets.command_recover_probe(args), 0)
            self.assertEqual(events, ["claim", "hold", "scripts", "source", "probe", "clear", "release"])

    def test_recovery_probe_children_are_reaped_after_exit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = target_config.SshTarget("linux", "linux", root / "linux.conf")
            completed = threading.Event()
            children: list[int] = []
            real_spawn = os.posix_spawn
            real_waitpid = os.waitpid

            def spawn(_program: str, _arguments: list[str], environment: dict[str, str], *,
                      setsid: bool, file_actions: tuple[tuple[int, int, int], ...]) -> int:
                pid = real_spawn(sys.executable, [sys.executable, "-c", "pass"], environment,
                                 setsid=setsid, file_actions=file_actions)
                children.append(pid)
                return pid

            def reap(pid: int, options: int) -> tuple[int, int]:
                result = real_waitpid(pid, options)
                completed.set()
                return result

            with mock.patch.object(eligibility, "state_directory", return_value=root), \
                 mock.patch.object(os, "posix_spawn", side_effect=spawn), \
                 mock.patch.object(os, "waitpid", side_effect=reap):
                build_targets.start_probe_recovery(target, root, "sample", "test")
                self.assertTrue(completed.wait(5), "the service did not reap its recovery child")
            self.assertEqual(len(children), 1)
            with self.assertRaises(ChildProcessError):
                _ = real_waitpid(children[0], os.WNOHANG)

    def test_linux_ssh_recovery_refuses_before_reading_probe_settings(self) -> None:
        args = build_targets.CliArguments()
        args.target = "linux"
        args.recovery_fd = os.open(os.devnull, os.O_RDONLY)
        target = target_config.SshTarget("linux", "linux", Path("unused.conf"))
        with (mock.patch.object(target_config, "configured_ssh_target", return_value=target),
              mock.patch.object(build_targets, "ssh_target_config") as read_config,
              mock.patch.object(offload, "probe_mac") as probe,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(build_targets.command_recover_probe(args), 1)
        self.assertEqual(errors.getvalue(), "target does not permit this command\n")
        read_config.assert_not_called()
        probe.assert_not_called()

    def test_linux_ssh_retry_probe_refuses_and_keeps_backoff(self) -> None:
        target = target_config.SshTarget("linux", "linux", Path("unused.conf"))
        with (mock.patch.object(target_config, "configured_ssh_target", return_value=target),
              mock.patch.object(eligibility, "read_backoff", return_value=eligibility.ActiveBackoff()),
              mock.patch.object(offload, "probe_reachability") as probe,
              mock.patch.object(offload, "record_reachable") as record,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(build_targets.command_probe_backoff(target.name, probe=True), 1)
        self.assertEqual(errors.getvalue(), "target does not permit this command\n")
        probe.assert_not_called()
        record.assert_not_called()

    def test_saved_linux_ssh_reservation_refuses_a_live_claim(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = target_config.SshTarget("linux", "linux", root / "linux.conf")
            destination = root / "reservation"
            _ = destination.write_text(f"{target.name}\t{target.settings}\n")
            args = build_targets.CliArguments()
            args.target, args.kind, args.repo_root = target.name, "test", str(root)
            args.reservation_file, args.pid = str(destination), os.getpid()
            identity = claim_state.ClaimIdentity("saved", "episode", "attempt")
            with (mock.patch.object(target_config, "configured_ssh_target", return_value=target),
                  mock.patch.object(build_targets, "wait_claim_identity", return_value=identity) as read,
                  mock.patch.object(build_targets, "publish_wait_reservation") as publish,
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(build_targets.command_reserve(args), 1)
            self.assertEqual(errors.getvalue(), "target does not permit this command\n")
            self.assertFalse(destination.exists())
            read.assert_not_called()
            publish.assert_not_called()

    def test_verify_commands_open_each_config_once(self) -> None:
        code = """import io, json, os, runpy, sys
from contextlib import redirect_stdout

configuration = os.path.abspath(os.environ['CONF_DIR']) + os.sep
opens = {}
def record_open(event, arguments):
    if event == 'open' and isinstance(arguments[0], (str, bytes)):
        path = os.path.abspath(os.fsdecode(arguments[0]))
        if path.startswith(configuration):
            name = path[len(configuration):]
            opens[name] = opens.get(name, 0) + 1

sys.addaudithook(record_open)
sys.argv = sys.argv[1:]
with redirect_stdout(io.StringIO()):
    try:
        runpy.run_path(sys.argv[0], run_name='__main__')
    except SystemExit as error:
        if error.code not in (None, 0):
            raise
print(json.dumps({'opens': opens, 'modules': sorted(sys.modules)}))
"""
        entry = Path(__file__).with_name("build_targets.py").resolve()
        cases = (
            ("eligible", "Mac state absent", "mac", False,
             ("scripts.build_targets.targets",)),
            ("eligible", "Mac state present", "mac", True,
             ("scripts.build_targets.targets", "scripts.lint.sweep", "scripts.copies.copies")),
            ("release-wait", "Mac state absent", "mac", False,
             ("scripts.build_targets.targets", "scripts.mac_test.mac_test", "scripts.mac_test.offload",
              "scripts.copies.copies")),
            ("release-wait", "Mac state present", "mac", True,
             ("scripts.build_targets.targets", "scripts.copies.copies", "scripts.mac_test.mac_test")),
        )
        for command, branch, target, present, omitted_modules in cases:
            with self.subTest(command=command, branch=branch):
                directory = self.enterContext(tempfile.TemporaryDirectory())
                root = Path(directory)
                configuration = root / "config"
                environment = {key: value for key, value in os.environ.items()
                               if key not in ("PYTHONPATH", "MAC_TEST_CONFIG")}
                environment.update({**config_environment(configuration), "HOME": directory,
                                    "BUILDLOG_DIR": str(root / "buildlog"),
                                    "BUILD_HOLD_DIR": str(root / "holds"),
                                    "BUILD_HOLD_RELEASE_DIR": str(root / "releases"),
                                    "MAC_TEST_STATE_DIR": str(root / "mac-state"),
                                    "MAC_IDLE_STATE_DIR": str(root / "mac-idle"),
                                    "UNIT_RUN_DIR": str(root / "board"), "UNIT_ACTIVE_DIR": str(root / "active"),
                                    "CLAUDE_CODE_SESSION_ID": "",
                                    "NOTIFIER_SESSIONS_DIR": str(root / "sessions")})
                _ = (configuration / "build_targets.conf").write_text(
                    f"targets=natedev,{target}\nkind.natedev=local\nplatform.natedev=linux\n"
                    + f"kind.{target}=ssh\nplatform.{target}={'linux' if target == 'aws' else 'macos'}\n"
                    + f"settings.{target}={'aws_target' if target == 'aws' else 'mac_test'}.conf\n"
                    + "# whole: 1..2147483647\nstall_timeout_seconds=120\n")
                claims = root / "mac-state" / "claims"
                if present:
                    claims.mkdir(parents=True)
                if present and command == "release-wait":
                    started = process_identity.process_start(os.getpid())
                    self.assertIsInstance(started, process_identity.Started)
                    assert isinstance(started, process_identity.Started)
                    owner = {"claim_id": "fixture-claim", "episode": "fixture-episode",
                             "attempt": "fixture-attempt", "submitting_session": "",
                             "pid": os.getpid(), "proc_start": started.start,
                             "worktree": directory, "since": NOW.isoformat()}
                    _ = (claims / "local.json").write_text(json.dumps({**owner, "what": "local reservation"}))
                    _ = (claims / "remote.json").write_text(json.dumps(
                        {**owner, "what": "remote claim", "remote_host": "test-mac"}))
                arguments = (["eligible", "--new-step", "--probe-marks-file", str(root / "probe-marks"),
                              "--kind", "test", "--repo-root", directory, "--package", ""]
                             if command == "eligible" else ["release-wait", "--pid", str(os.getpid()),
                                 "--claim-id", "fixture-claim", "--episode", "fixture-episode",
                                 "--attempt", "fixture-attempt"])
                result = REAL_SUBPROCESS_RUN(
                    [str(entry.parents[1] / "lib/py"), "-c", code, str(entry), *arguments],
                    cwd=entry.parent, env=environment, capture_output=True, text=True, timeout=30, check=False)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                report = cast(dict[str, object], json.loads(result.stdout))
                opens = cast(dict[str, int], report["opens"])
                self.assertEqual(opens.get("build_targets.conf", 0), 1)
                modules = cast(list[str], report["modules"])
                self.assertEqual(set(omitted_modules).intersection(modules), set())
                if present and command == "release-wait":
                    with mock.patch.dict(os.environ, environment):
                        remaining = mac_test.read_claims(mac_test.state_paths("mac"))
                    self.assertEqual([claim.record["what"] for claim in remaining], ["remote claim"])

    def test_clean_target_import_omits_admission_service_and_loads_mac_test_once(self) -> None:
        environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
        directory = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(directory)
        environment.update({**config_environment(root), "HOME": directory, "BUILDLOG_DIR": directory,
                            "MAC_TEST_STATE_DIR": str(root / "mac-state")})
        result = REAL_SUBPROCESS_RUN([str(Path(__file__).resolve().parents[1] / "lib/py"), "-c",
            "import os,sys; from pathlib import Path; from scripts.build_targets import build_targets; "
            + "assert 'scripts.build_queue.admission_service' not in sys.modules; "
            + "build_targets.target_state(build_targets.SshTarget('mac', 'macos', Path(os.environ['CONF_DIR']) / 'mac_test.conf')); "
            + "names=[n for n,m in list(sys.modules.items()) if getattr(m,'__file__','') "
            + "and m.__file__.endswith('/mac_test/mac_test.py')]; "
            + "assert len(names)==1, names"], cwd=Path(__file__).parent, env=environment,
            capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_local_commands_omit_ssh_modules(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(directory)
        environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
        environment.update({**config_environment(root), "HOME": directory,
                            "BUILDLOG_DIR": str(root / "buildlog"),
                            "BUILD_HOLD_DIR": str(root / "holds"),
                            "BUILD_HOLD_RELEASE_DIR": str(root / "releases"),
                            "MAC_TEST_STATE_DIR": str(root / "mac-state"),
                            "MAC_IDLE_STATE_DIR": str(root / "mac-idle"),
                            "UNIT_RUN_DIR": str(root / "board"), "UNIT_ACTIVE_DIR": str(root / "active"),
                                    "CLAUDE_CODE_SESSION_ID": "",
                            "NOTIFIER_SESSIONS_DIR": str(root / "sessions")})
        common = ["--repo-root", directory, "--kind", "test"]
        reservation = ["reserve", *common, "--pid", str(os.getpid()),
                       "--reservation-file", str(root / "reservation")]
        cases = (
            ("bare-eligible", False, ["eligible", "--repo-root", directory], 0),
            ("kind-eligible", False, ["eligible", *common], 0),
            ("release-wait", False, ["release-wait", "--pid", str(os.getpid())], 0),
            ("filtered-reserve", True, [*reservation, "--target", "natedev"], 1),
        )
        for name, ssh_target, arguments, status in cases:
            with self.subTest(command=name):
                _ = (root / "build_targets.conf").write_text(
                    f"targets={'natedev,mac' if ssh_target else 'natedev'}\n"
                    + "kind.natedev=local\nplatform.natedev=linux\n"
                    + "kind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
                    + "# whole: 1..2147483647\nstall_timeout_seconds=120\n")
                code = (
                    "import sys; from scripts.build_targets import build_targets; "
                    + "sys.argv=['build_targets.py', *sys.argv[1:]]; "
                    + f"assert build_targets.main()=={status}; "
                    + "loaded=[name for name in sys.modules if name in "
                    + "('scripts.mac_test.mac_test', 'scripts.mac_test.offload')]; "
                    + "assert not loaded, loaded")
                result = REAL_SUBPROCESS_RUN(
                    [str(Path(__file__).resolve().parents[1] / "lib/py"), "-c", code, *arguments],
                    cwd=Path(__file__).parent, env=environment,
                    capture_output=True, text=True, timeout=30, check=False)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_folder_invocation_records_hold_events(self) -> None:
        result = subprocess.run(
            [str(Path(__file__).resolve().parents[1] / "lib/py"), "-m", "unittest",
             "scripts.build_targets.test_build_targets.WaitLocalTests.test_hold_and_release_write_temp_log_without_writing_real_log"],
            cwd=Path(__file__).resolve().parent,
            capture_output=True, text=True, check=False, timeout=test_hang_guard.TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class IsolatedBuildTargetTest(NotificationGuardedTestCase, IsolatedTargetTest):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "BUILDLOG_DIR": str(self.root / "buildlog"),
            "MAC_IDLE_STATE_DIR": str(self.root / "mac-idle"),
        })))

    @override
    def write_claim(self, file_name: str = "run.json", what: str = "nextest hana", since: datetime = SINCE) -> None:
        super().write_claim(file_name, what, since)
        path = self.mac_state / file_name
        record = cast(dict[str, object], json.loads(path.read_text()))
        record.update(claim_id=f"claim-{file_name}", episode=f"episode-{file_name}",
                      attempt="attempt-1", submitting_session="")
        _ = path.write_text(json.dumps(record))


def queue_running(pid: int, step: str, since: datetime) -> admission_records.RunningStep:
    return admission_records.RunningStep(f"session-{pid}", "praxis", step, "/fixture/hana", 0, admission_records.MeasuredMemory(0),
                                         pid=pid, run=LiveBuildRun(pid, "start", since.timestamp()),
                                         started_at=since.timestamp(), unit="praxis", project="hana")


def queue_waiting(pid: int) -> admission_records.WaitingStep:
    return admission_records.WaitingStep(pid, f"session-{pid}", "praxis", "nextest", "/fixture/hana", SINCE.timestamp(), 0,
                                         admission_records.NeedsMemory(), "praxis", "hana",
                                         run=LiveBuildRun(pid, "start", SINCE.timestamp()))


KEPT_HANA = "kept for cleanup: hana nextest hana since 13:05 PDT"


class StatusTests(IsolatedBuildTargetTest):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(pacific_zone())
        _ = self.enterContext(mock.patch.object(targets, "utc_now", return_value=NOW))
        _ = self.enterContext(mock.patch.object(roster, "unit_labels_for", return_value={}))
        # These tests can run on the Mac. Status runs as on natedev, which has the queue.
        _ = self.enterContext(mock.patch.object(machines, "_platform", return_value="linux"))
        self.show_queue()

    def show_queue(self, *, running: tuple[admission_records.RunningStep, ...] = (),
                   waiting: tuple[admission_records.WaitingStep, ...] = ()) -> None:
        """Give status this queue reading. Status never asks the live service in these tests."""
        empty = admission_records.QueueView((), (), 0, 0, 0, NOW.timestamp())
        reading = replace(queue_read_fixture(empty, admission_policy_fixture()),
                          view=replace(empty, running=running, waiting=waiting))
        _ = self.enterContext(mock.patch.object(admission_client, "view", return_value=reading))

    def natedev_status(self, enabled: str = "on") -> str:
        config = self.write_config(f"targets=natedev\nkind.natedev=local\nplatform.natedev=linux\nenabled.natedev={enabled}\n")
        with mock.patch.dict(os.environ, {"CONF_DIR": str(config.parent)}):
            code, output, errors = self.capture_status()
        self.assertEqual((code, errors), (0, ""))
        return output

    def test_natedev_line_shows_the_runs_of_the_queue(self) -> None:
        clippy = queue_running(1, "clippy", SINCE)
        later = queue_running(2, "nextest", SINCE + timedelta(minutes=5))
        second_step = replace(queue_running(3, "doc", SINCE + timedelta(minutes=1)), run=clippy.run)
        yesterday = queue_running(6, "clippy", SINCE - timedelta(days=1))
        between_steps = replace(queue_running(4, "between steps", SINCE - timedelta(hours=1)),
                                measured=admission_records.UnownedSliceMemory(0, pid=4))
        on_mac = replace(queue_running(5, "nextest", SINCE - timedelta(hours=1)), assignment_host="mac",
                         measured=admission_records.RemoteMemoryUnavailable("remote memory is unavailable"))
        waits = (queue_waiting(11), queue_waiting(12))
        work = "clippy (hana, unit praxis) since 13:05 PDT"
        for case, running, waiting, expected in (
            ("one run at work", (clippy,), waits, f"running {work}; 2 runs wait"),
            ("one run waits", (clippy,), waits[:1], f"running {work}; 1 run waits"),
            ("no run waits", (clippy,), (), f"running {work}"),
            ("two runs at work", (later, clippy), waits, f"2 runs at work, the oldest is {work}; 2 runs wait"),
            ("one run with two steps", (second_step, clippy), waits, f"running {work}; 2 runs wait"),
            ("a run at work with a step in the line", (clippy,), (replace(waits[0], run=clippy.run),), f"running {work}"),
            ("two waiting steps of one run", (), (waits[0], replace(waits[1], run=waits[0].run)), "no run at work; 1 run waits"),
            ("no run at work", (between_steps, on_mac), waits, "no run at work; 2 runs wait"),
            ("only a run between two steps", (between_steps,), (), "no run at work"),
            ("work outside the queue", (replace(between_steps, run=NoLiveBuildRun()),), (), "free"),
            ("only a run on the Mac", (on_mac,), (), "free"),
            ("no run", (), (), "free"),
            ("start on an earlier day", (yesterday,), (),
             "running clippy (hana, unit praxis) since Oct 10, 2026, 13:05 PDT"),
            ("unknown unit", (replace(clippy, unit=""),), (), "running clippy (hana) since 13:05 PDT"),
            ("unknown repository", (replace(clippy, project=""),), (), "running clippy (unit praxis) since 13:05 PDT"),
            ("no known name", (replace(clippy, project="", unit="—"),), (), "running clippy since 13:05 PDT"),
            ("CI runner", (replace(clippy, unit="hana-linux-1", ci_runner="hana-linux-1"),), (),
             "running clippy (hana) since 13:05 PDT"),
        ):
            with self.subTest(case=case):
                self.show_queue(running=running, waiting=waiting)
                self.assertEqual(self.natedev_status(), f"natedev: {expected}\n")

    def test_natedev_line_counts_only_waiting_runs_that_natedev_can_take(self) -> None:
        def candidate(target: str, eligibility: placement.HostEligibility) -> placement.CandidateEligibility:
            return placement.CandidateEligibility(
                placement.PlacementDestination("local", target, target, claim_state.RepositoryScope("hana")), eligibility)

        mac = candidate("mac", placement.AllowedHost())
        step = queue_waiting(11)
        for case, waiting, expected in (
            ("Mac only", replace(step, route=target_config.MacOnly()), "free"),
            ("pinned to the Mac", replace(step, route=target_config.PinnedTarget("mac")), "free"),
            ("only the Mac is a candidate", replace(step, placement_candidates=(mac,)), "free"),
            ("natedev excluded", replace(step, placement_candidates=(
                mac, candidate("natedev", placement.FixedExclusion("the step needs a Mac")))), "free"),
            ("AWS comes first", replace(step, placement_candidates=(
                candidate("natedev", placement.TemporaryExclusion(placement.AWS_FIRST_REASON)),)), "free"),
            ("closed lane", replace(step, placement_candidates=(
                candidate("natedev", placement.TemporaryExclusion(placement.LANE_CLOSED)),)), "free"),
            ("closed lane with an error text", replace(step, placement_candidates=(
                candidate("natedev", placement.TemporaryExclusion(f"{placement.LANE_CLOSED}. bad lane")),)), "free"),
            ("natedev full now", replace(step, placement_candidates=(
                mac, candidate("natedev", placement.TemporaryExclusion("no memory")))), "no run at work; 1 run waits"),
            ("pinned to natedev", replace(step, route=target_config.PinnedTarget("natedev")), "no run at work; 1 run waits"),
        ):
            with self.subTest(case=case):
                self.show_queue(waiting=(waiting,))
                self.assertEqual(self.natedev_status(), f"natedev: {expected}\n")

    def test_natedev_line_is_not_free_when_the_queue_does_not_answer(self) -> None:
        for error in (admission_protocol.AdmissionUnavailable("no socket"), conf.Unusable("no usable committed value")):
            with self.subTest(error=error), mock.patch.object(admission_client, "view", side_effect=error):
                self.assertEqual(self.natedev_status(), "natedev: the queue did not answer\n")

    def test_natedev_line_on_the_mac_names_the_place_of_the_queue(self) -> None:
        with mock.patch.object(machines, "_platform", return_value="darwin"), \
             mock.patch.object(admission_client, "view", side_effect=AssertionError("The queue is not read")):
            for enabled in ("on", "off"):
                with self.subTest(enabled=enabled):
                    self.assertEqual(self.natedev_status(enabled), "natedev: the queue is on natedev; read it there\n")

    def test_switched_off_natedev_shows_the_runs_of_the_queue(self) -> None:
        self.show_queue(running=(queue_running(1, "clippy", SINCE),))
        self.assertEqual(self.natedev_status(enabled="off"), "natedev: running clippy (hana, unit praxis) since 13:05 PDT\n")

    def test_held_natedev_keeps_its_line(self) -> None:
        self.write_holder()
        with mock.patch.object(admission_client, "view", side_effect=AssertionError("The queue is not read")):
            for enabled in ("on", "off"):
                self.assertEqual(self.natedev_status(enabled), "natedev: held by hana since 13:05 PDT — render checks\n")

    def capture_status(self, probe: bool = False) -> tuple[int, str, str]:
        output = io.StringIO()
        errors = io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = build_targets.command_status(probe)
        return code, output.getvalue(), errors.getvalue()

    def test_status_names_a_guest_slot_held_without_a_claim_file(self) -> None:
        from scripts.build_queue import admission_protocol as wire, admission_records as records
        from scripts.build_queue.execution_identity import SourceKeyKnown, attempt_key

        _ = (self.root / "guest.conf").write_text("ssh.hops=test-mac linux-guest\nguest.user=fixture-user\n")
        config = self.write_config(
            "targets=mac,fixture-guest\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
            + "kind.fixture-guest=ssh\nplatform.fixture-guest=linux\nsettings.fixture-guest=guest.conf\n")
        destination = placement.PlacementDestination(
            "ssh", "fixture-guest", "fixture-guest", claim_state.RepositoryScope("claude"), slot=1)
        source = SourceKeyKnown("fixture-source")
        owner = placement.SubmittingOwner("fixture-local", 123, "fixture-start")
        session = NoOwningSession()
        timestamp = SINCE.timestamp()
        assignment = placement.PlacementAssignment("07983b58-episode", "attempt", destination, source, owner, session, timestamp)
        constraints = placement.PlacementConstraints(source, ("test",), "devtools", "", session,
                                                      (placement.PlacementCandidate(destination),))
        profile = records.StepProfile("devtools", "test", "tree", records.ExpectedPeak(1, "measured", 5))
        request = wire.PlacementRequest(assignment.episode, owner, timestamp, profile, constraints,
                                        wire.Identity("", "", "test", "tree", what="devtools: test named"))
        key = attempt_key(assignment.episode, assignment.attempt)
        row_id = hashlib.sha256(key.encode()).hexdigest()[:8]
        saved = records.SavedPlacementAssignment(assignment, permission=placement.PermissionConsumed(timestamp))
        state = admission_state.ServiceState({}, {}, {}, records.ReadyToStart(),
            placement_requests={assignment.episode: request}, assignments={key: saved})
        path = store.root() / "admission" / "state.json"
        path.parent.mkdir(parents=True)
        _ = path.write_text(wire.encode_record(state))
        with mock.patch.dict(os.environ, {"CONF_DIR": str(config.parent)}):
            self.assertEqual(self.capture_status(), (
                0, f"mac: free\nfixture-guest: busy · devtools: test named [{row_id}] since 13:05 PDT\n", ""))
            state.assignments[key] = replace(saved, state=placement.ClosedAssignment("lost"))
            _ = path.write_text(wire.encode_record(state))
            self.assertEqual(self.capture_status(), (0, "mac: free\nfixture-guest: free\n", ""))

    def test_mac_idle_alert_prints_first_with_red_only_on_a_terminal(self) -> None:
        _ = write_idle_alert(self.root / "mac-idle", NOW.timestamp())
        _ = write_live_mac_state(self.mac_state, block=True)
        config = self.write_config("targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n")
        expected = ("MAC BLOCKED by research since 13:50 (P15 F11 L0 run): 7 steps wait for the Mac, "
                    "idle 10 min; /build:mac unblock clears it.")
        with mock.patch.dict(os.environ, {"CONF_DIR": str(config.parent)}), \
             mock.patch.object(time, "time", return_value=NOW.timestamp()):
            for terminal in (False, True):
                with self.subTest(terminal=terminal):
                    output, errors = io.StringIO(), io.StringIO()
                    with redirect_stdout(output), redirect_stderr(errors), \
                         mock.patch.object(output, "isatty", return_value=terminal):
                        code = build_targets.command_status()
                    first = f"\033[1;31m{expected}\033[0m" if terminal else expected
                    self.assertEqual((code, errors.getvalue()), (0, ""))
                    self.assertEqual(output.getvalue(), first + "\nnatedev: free\n")

    def test_stale_mac_reading_prints_before_target_status(self) -> None:
        _ = write_idle_alert(self.root / "mac-idle", NOW.timestamp(), written_age=301)
        config = self.write_config("targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n")
        _ = write_config_fixture(config.parent / "mac_test.conf", "stale_seconds=300\n")
        with mock.patch.dict(os.environ, {"CONF_DIR": str(config.parent)}), \
             mock.patch.object(time, "time", return_value=NOW.timestamp()):
            code, output, errors = self.capture_status()
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(output.splitlines(), [
            "MAC IDLE WATCH: no reading since 13:54; check buildlog-sample.timer.", "natedev: free",
        ])

    def test_status_fields_remove_control_characters(self) -> None:
        self.assertEqual(build_targets.format_state("ma\x1bc\n", targets.Free()), "mac: free")

    def test_free_line(self) -> None:
        self.assertEqual(build_targets.format_state("natedev", targets.Free()), "natedev: free")

    def test_running_line_uses_local_zone(self) -> None:
        since = datetime(2026, 10, 11, 20, 20, tzinfo=timezone.utc)
        self.assertEqual(
            build_targets.format_state(
                "mac", targets.Running((targets.RunningJob("nextest hana", since, targets.NOT_SEEN_IDLE),)),
            ),
            "mac: running nextest hana since 13:20 PDT",
        )

    def capture_claim_status(self, holder_session: str = "") -> tuple[int, str, str]:
        self.write_claim("claims/hana.json")
        if holder_session:
            path = self.mac_state / "claims" / "hana.json"
            claim = cast(dict[str, object], json.loads(path.read_text()))
            claim["holder_session"] = holder_session
            _ = path.write_text(json.dumps(claim))
        config = self.write_config(
            "targets=mac,natedev\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
            + "kind.natedev=local\nplatform.natedev=linux\n",
        )
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(config).parent)}), \
             mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("test-run-start")):
            return self.capture_status()

    def test_claim_holder_names_showrunner_and_unit_after_since(self) -> None:
        labels = {"inspector-session": roster.UnitLabels("inspectors", "hana", "inspectors")}
        with mock.patch.object(roster, "unit_labels_for", return_value=labels) as lookup, \
             mock.patch.object(roster, "roster", side_effect=AssertionError("no full roster")) as full:
            code, output, errors = self.capture_claim_status("inspector-session")
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(output,
            "mac: running nextest hana since 13:05 PDT (showrunner hana, unit inspectors)\nnatedev: free\n")
        lookup.assert_called_once()
        self.assertEqual(set(cast(Iterable[str], lookup.call_args.args[0])), {"inspector-session"})
        full.assert_not_called()

    def test_unknown_claim_holder_preserves_running_text(self) -> None:
        with mock.patch.object(roster, "unit_labels_for", return_value={}):
            result = self.capture_claim_status("unknown-session")
        self.assertEqual(result, (0, "mac: running nextest hana since 13:05 PDT\nnatedev: free\n", ""))

    def test_stale_claim_with_same_description_and_time_cannot_replace_live_holder(self) -> None:
        for name, holder, started in (
            ("a-live", "live-session", "test-run-start"),
            ("z-stale", "stale-session", "ended-run-start"),
        ):
            self.write_claim(f"claims/{name}.json")
            path = self.mac_state / "claims" / f"{name}.json"
            claim = cast(dict[str, object], json.loads(path.read_text()))
            claim.update(holder_session=holder, proc_start=started)
            _ = path.write_text(json.dumps(claim))
        config = self.write_config("targets=mac\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n")
        labels = {
            "live-session": roster.UnitLabels("report", "builds", "report"),
            "stale-session": roster.UnitLabels("inspectors", "hana", "inspectors"),
        }
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(config).parent)}), \
             mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("test-run-start")), \
             mock.patch.object(mac_test, "read_claims", wraps=mac_test.read_claims) as claims_read, \
             mock.patch.object(roster, "unit_labels_for", return_value=labels) as lookup:
            result = self.capture_status()
        self.assertEqual(result, (
            0, "mac: running nextest hana since 13:05 PDT (showrunner builds, unit report)\n", "",
        ))
        lookup.assert_called_once()
        self.assertEqual(set(cast(Iterable[str], lookup.call_args.args[0])), {"live-session"})
        claims_read.assert_called_once()

    def test_claim_without_holder_session_does_not_read_labels(self) -> None:
        with mock.patch.object(roster, "unit_labels_for") as lookup:
            result = self.capture_claim_status()
        self.assertEqual(result, (0, "mac: running nextest hana since 13:05 PDT\nnatedev: free\n", ""))
        lookup.assert_not_called()

    def test_failed_claim_label_lookup_preserves_successful_status(self) -> None:
        with mock.patch.object(roster, "unit_labels_for", side_effect=RuntimeError("broken registry")):
            result = self.capture_claim_status("inspector-session")
        self.assertEqual(result, (0, "mac: running nextest hana since 13:05 PDT\nnatedev: free\n", ""))

    def test_named_hold_uses_the_same_labels_after_since(self) -> None:
        self.write_holder()
        _ = (self.holders / "hana").rename(self.holders / "report-session")
        config = self.write_config("targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n")
        labels = {"report-session": roster.UnitLabels("report", "builds", "report")}
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(config).parent)}), \
             mock.patch.object(roster, "unit_labels_for", return_value=labels):
            result = self.capture_status()
        self.assertEqual(result, (
            0, "natedev: held by hana since 13:05 PDT (showrunner builds, unit report) — render checks\n", "",
        ))

    def test_named_mac_hold_uses_current_labels_and_keeps_expiry(self) -> None:
        self.write_block()
        config = self.write_config(
            "targets=mac\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n",
        )
        labels = {"hana-session": roster.UnitLabels("inspectors", "hana", "inspectors")}
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(config).parent)}), \
             mock.patch.object(roster, "unit_labels_for", return_value=labels):
            result = self.capture_status()
        self.assertEqual(result, (
            0, "mac: held by hana since 13:05 PDT (showrunner hana, unit inspectors) until 15:05 PDT — render checks\n", "",
        ))

    def test_blocked_mac_status_lists_each_kept_claim_with_its_owner(self) -> None:
        self.write_block()
        self.write_claim("claims/liner.json", "doc workspace", SINCE - timedelta(hours=1))
        path = self.mac_state / "claims" / "liner.json"
        record = cast(dict[str, object], json.loads(path.read_text()))
        record.update(remote_host="test-mac", cleanup_pending=True, proc_start="ended-run-start",
                      repo_key="https://fixture.invalid/cargo-liner", repo_name="cargo-liner",
                      holder_session="liner-session")
        _ = path.write_text(json.dumps(record))
        config = self.write_config("targets=mac\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n")
        labels = {"hana-session": roster.UnitLabels("inspectors", "hana", "inspectors"),
                  "liner-session": roster.UnitLabels("liner-director", "builds", "liner")}
        with mock.patch.dict(os.environ, {"CONF_DIR": str(config.parent)}), \
             mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("test-run-start")), \
             mock.patch.object(roster, "unit_labels_for", return_value=labels):
            result = self.capture_status()
        self.assertEqual(result, (0, "mac: held by hana since 13:05 PDT (showrunner hana, unit inspectors) until 15:05 PDT"
                                  + " — render checks · kept for cleanup: liner-director doc workspace since 12:05 PDT\n", ""))

    def test_dead_remote_holder_is_free_without_deleting_its_cleanup_claim(self) -> None:
        self.write_claim()
        path = self.mac_state / "run.json"
        record = cast(dict[str, object], json.loads(path.read_text()))
        record["remote_host"] = "test-mac"
        _ = path.write_text(json.dumps(record))
        before = path.read_bytes()
        config = self.write_config(
            "targets=mac,natedev\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
            + "kind.natedev=local\nplatform.natedev=linux\n")
        for start in (process_identity.Gone(), process_identity.Started("reused-pid-start")):
            with self.subTest(start=start), mock.patch.dict(os.environ, {"CONF_DIR": str(config.parent)}), \
                 mock.patch.object(process_identity, "process_start", return_value=start):
                self.assertEqual(self.capture_status(), (0, f"mac: free · {KEPT_HANA}\nnatedev: free\n", ""))
            self.assertEqual(path.read_bytes(), before)

    def test_status_names_the_mirror_busy_backoff_and_end_time(self) -> None:
        config = self.write_config("targets=mac\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n")
        with mock.patch.dict(os.environ, {"CONF_DIR": str(config.parent)}):
            path = eligibility.mirror_busy_path("fixture/hana")
            _ = path.write_text(str((NOW + timedelta(minutes=10)).timestamp()))
            _ = eligibility.mirror_busy_path("expired").write_text(str(NOW.timestamp()))
            self.assertEqual(self.capture_status(),
                             (0, "mac: busy for fixture/hana until 14:10\n", ""))

    def test_free_status_lists_each_kept_claim_without_changing_them(self) -> None:
        config = self.write_config("targets=mac\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n")
        before: dict[Path, bytes] = {}
        (self.mac_state / "claims").mkdir(parents=True, exist_ok=True)
        for count in (1, 2):
            name = f"claims/repo-{count}.json"
            self.write_claim(name)
            path = self.mac_state / name
            record = cast(dict[str, object], json.loads(path.read_text()))
            record["remote_host"] = "test-mac"
            _ = path.write_text(json.dumps(record))
            before[path] = path.read_bytes()
            with self.subTest(count=count), mock.patch.dict(os.environ, {"CONF_DIR": str(config.parent)}), \
                 mock.patch.object(process_identity, "process_start", return_value=process_identity.Gone()):
                self.assertEqual(self.capture_status(), (0, "mac: free" + f" · {KEPT_HANA}" * count + "\n", ""))
            self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_status_names_guest_claims_under_mac_linux_and_each_kept_claim_with_its_owner(self) -> None:
        def update(name: str, **fields: object) -> None:
            path = self.mac_state / name
            record = cast(dict[str, object], json.loads(path.read_text()))
            record.update(fields)
            _ = path.write_text(json.dumps(record))

        self.write_claim("claims/guest.json", "mac-linux test-affected")
        # The claim id prefix marks a guest claim, also in a record written before this rule.
        update("claims/guest.json", claim_id=mac_test.MAC_LINUX_CLAIM_ID_PREFIX + "fixture")
        self.write_claim("claims/hana.json")
        self.write_claim("claims/liner.json", "doc workspace", SINCE - timedelta(hours=1))
        update("claims/liner.json", remote_host="test-mac", cleanup_pending=True, proc_start="ended-run-start",
               repo_key="https://fixture.invalid/cargo-liner", repo_name="cargo-liner", holder_session="liner-session")
        _ = (self.root / "mac_linux.conf").write_text("ssh.hops=test-mac linux-guest\n")
        config = self.write_config(
            "targets=mac,mac-linux\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
            + "kind.mac-linux=ssh\nplatform.mac-linux=linux\nsettings.mac-linux=mac_linux.conf\n")
        guest = "mac-linux: running mac-linux test-affected since 13:05 PDT\n"
        for labels, owner in (({}, "cargo-liner"),
                              ({"liner-session": roster.UnitLabels("liner-director", "builds", "liner")}, "liner-director")):
            with self.subTest(owner=owner), mock.patch.dict(os.environ, {"CONF_DIR": str(config.parent)}), \
                 mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("test-run-start")), \
                 mock.patch.object(roster, "unit_labels_for", return_value=labels):
                self.assertEqual(self.capture_status(), (0, "mac: running nextest hana since 13:05 PDT"
                    + f" · kept for cleanup: {owner} doc workspace since 12:05 PDT\n" + guest, ""))
        for name in ("claims/guest.json", "claims/hana.json"):
            (self.mac_state / name).unlink()
        with mock.patch.dict(os.environ, {"CONF_DIR": str(config.parent)}), \
             mock.patch.object(process_identity, "process_start", return_value=process_identity.Gone()):
            self.assertEqual(self.capture_status(), (
                0, "mac: free · kept for cleanup: cargo-liner doc workspace since 12:05 PDT\nmac-linux: free\n", ""))

    def test_mac_running_status_adds_idle_since_from_claim(self) -> None:
        self.write_claim()
        path = self.mac_state / "run.json"
        record = cast(dict[str, object], json.loads(path.read_text()))
        record["idle_since"] = "2026-10-11T20:20:00+00:00"
        _ = path.write_text(json.dumps(record))
        config = self.write_config(
            "targets=mac,natedev\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
            + "kind.natedev=local\nplatform.natedev=linux\n",
        )
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(config).parent)}), \
             mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("test-run-start")):
            code, output, errors = self.capture_status()
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(output, "mac: running nextest hana since 13:05 PDT, idle since 13:20\nnatedev: free\n")

    def test_mac_running_status_lists_every_repository_claim(self) -> None:
        later = SINCE + timedelta(minutes=10)
        self.write_claim("claims/cargo-liner.json", "nextest cargo-liner", later)
        liner = self.mac_state / "claims" / "cargo-liner.json"
        record = cast(dict[str, object], json.loads(liner.read_text()))
        record["idle_since"] = "2026-10-11T20:20:00+00:00"
        _ = liner.write_text(json.dumps(record))
        self.write_claim("claims/hana.json")
        config = self.write_config(
            "targets=mac,natedev\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
            + "kind.natedev=local\nplatform.natedev=linux\n",
        )
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(config).parent)}), \
             mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("test-run-start")):
            code, output, errors = self.capture_status()
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(
            output,
            "mac: running nextest hana since 13:05 PDT; "
            + "running nextest cargo-liner since 13:15 PDT, idle since 13:20\nnatedev: free\n",
        )

    def test_mac_running_status_without_idle_time_keeps_existing_line(self) -> None:
        self.write_claim()
        with mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("test-run-start")):
            state = targets.target_state(targets.SshTarget("mac", "macos", self.settings))
            self.assertEqual(build_targets.format_state("mac", state), "mac: running nextest hana since 13:05 PDT")

    def test_expiring_hold_line(self) -> None:
        self.assertEqual(
            build_targets.format_state("mac", targets.Held(
                "hana", "render checks", SINCE, targets.ExpiresAt(END),
            )),
            "mac: held by hana since 13:05 PDT until 15:05 PDT — render checks",
        )

    def test_expected_release_line(self) -> None:
        self.assertEqual(
            build_targets.format_state("natedev", targets.Held(
                "hana", "render checks", SINCE, targets.ReleaseEstimated(END),
            )),
            "natedev: held by hana since 13:05 PDT release expected 15:05 PDT — render checks",
        )

    def test_hold_without_end_line(self) -> None:
        self.assertEqual(
            build_targets.format_state("natedev", targets.Held(
                "hana", "render checks", SINCE, targets.UntilReleased(),
            )),
            "natedev: held by hana since 13:05 PDT — render checks",
        )

    def test_unreachable_line(self) -> None:
        self.assertEqual(
            build_targets.format_state("mac", targets.Unreachable("ssh timed out")),
            "mac: unreachable — ssh timed out",
        )

    def test_hold_reason_whitespace_collapses_to_one_line(self) -> None:
        self.assertEqual(
            build_targets.format_state("mac", targets.Held(
                "hana", "  render\n\tchecks\r\n now  ", SINCE, targets.UntilReleased(),
            )),
            "mac: held by hana since 13:05 PDT — render checks now",
        )

    def test_holder_whitespace_collapses_to_one_line(self) -> None:
        self.assertEqual(
            build_targets.format_state("mac", targets.Held(
                "  hana\n\t team  ", "render checks", SINCE, targets.UntilReleased(),
            )),
            "mac: held by hana team since 13:05 PDT — render checks",
        )

    def test_run_description_whitespace_collapses_to_one_line(self) -> None:
        self.assertEqual(
            build_targets.format_state(
                "mac", targets.Running((targets.RunningJob("  nextest\n\t hana\r\nrun  ", SINCE, targets.NOT_SEEN_IDLE),)),
            ),
            "mac: running nextest hana run since 13:05 PDT",
        )

    def test_unreachable_reason_whitespace_collapses_to_one_line(self) -> None:
        self.assertEqual(
            build_targets.format_state("mac", targets.Unreachable("  ssh\n\t timed\r\nout  ")),
            "mac: unreachable — ssh timed out",
        )

    def test_unreadable_reason_whitespace_collapses_to_one_line(self) -> None:
        self.assertEqual(
            build_targets.format_state("mac", targets.StateUnreadable("  invalid\n\t claim\r\nrecord  ")),
            "mac: state unreadable — invalid claim record",
        )

    def test_retained_expired_hold_has_no_past_deadline(self) -> None:
        self.write_block(NOW - timedelta(seconds=1))
        state = targets.target_state(targets.SshTarget("mac", "macos", self.settings))
        self.assertEqual(
            build_targets.format_state("mac", state),
            "mac: held by hana since 13:05 PDT — render checks",
        )

    def test_holder_read_failure_has_exact_status_line(self) -> None:
        self.write_holder()
        holder = self.holders / "hana"
        original_stat = Path.stat

        def stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if path == holder:
                raise PermissionError("holder access denied")
            return original_stat(path, follow_symlinks=follow_symlinks)

        with mock.patch.object(Path, "stat", stat):
            state = targets.target_state(targets.LocalTarget("natedev", "linux"))
        self.assertEqual(build_targets.format_state("natedev", state), "natedev: state unreadable — holder access denied")

    def test_block_read_failure_has_exact_status_line(self) -> None:
        block = self.mac_state / "block.json"
        _ = block.write_text("{}", encoding="utf-8")
        state = targets.target_state(targets.SshTarget("mac", "macos", self.settings))
        self.assertEqual(build_targets.format_state("mac", state), f"mac: state unreadable — {block} has an invalid block record")

    def test_claim_read_failure_has_exact_status_line(self) -> None:
        claim = self.mac_state / "run.json"
        _ = claim.write_text("{}", encoding="utf-8")
        state = targets.target_state(targets.SshTarget("mac", "macos", self.settings))
        self.assertEqual(build_targets.format_state("mac", state), f"mac: state unreadable — {claim} has an invalid run record")

    def test_local_time_observes_winter_offset(self) -> None:
        instant = datetime(2026, 12, 11, 21, 5, tzinfo=timezone.utc)
        self.assertEqual(build_targets.local_time(instant), "13:05 PST")

    def test_fixture_config_prints_one_line_per_target_without_probe(self) -> None:
        with mock.patch.dict(os.environ, {"CONF_DIR": str(self.root)}):
            with mock.patch.object(build_targets, "probe_target", side_effect=AssertionError("Probe not requested")):
                self.assertEqual(self.capture_status(), (0, FIXTURE_STATUS, ""))

    def test_command_uses_config_order_and_recorded_hold(self) -> None:
        config = self.write_config(
            "targets=natedev,mac\nkind.natedev=local\nplatform.natedev=linux\n"
            + "enabled.natedev=on\nlanes.natedev.hana=99\n"
            + "kind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\nenabled.mac=on\n"
        )
        self.write_block()
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(config).parent)}):
            self.assertEqual(self.capture_status(), (
                0,
                "natedev: free\nmac: held by hana since 13:05 PDT until 15:05 PDT — render checks\n",
                "",
            ))

    def test_probe_flag_reports_unreachable_mac_and_keeps_local_state(self) -> None:
        probed: list[targets.SshTarget] = []

        def unavailable(target: targets.SshTarget) -> targets.TargetState:
            probed.append(target)
            return targets.Unreachable("ssh timed out")

        self.write_holder()
        output = io.StringIO()
        errors = io.StringIO()
        with mock.patch.dict(os.environ, {"CONF_DIR": str(self.root)}):
            with mock.patch.object(build_targets, "probe_target", side_effect=unavailable):
                with mock.patch.object(sys, "argv", ["build_targets.py", "status", "--probe"]):
                    with redirect_stdout(output), redirect_stderr(errors):
                        code = build_targets.main()
        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue(), (
            "mac: unreachable — ssh timed out\n"
            "natedev: held by hana since 13:05 PDT — render checks\n"
        ))
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(probed, [targets.SshTarget("mac", "macos", self.settings)])

    def test_status_argument_defaults_to_recorded_state(self) -> None:
        output = io.StringIO()
        errors = io.StringIO()
        with mock.patch.dict(os.environ, {"CONF_DIR": str(self.root)}):
            with mock.patch.object(build_targets, "probe_target", side_effect=AssertionError("Probe not requested")):
                with mock.patch.object(sys, "argv", ["build_targets.py", "status"]):
                    with redirect_stdout(output), redirect_stderr(errors):
                        code = build_targets.main()
        self.assertEqual((code, output.getvalue(), errors.getvalue()), (0, FIXTURE_STATUS, ""))

    def test_legacy_failed_probe_expires_and_the_mac_switch_takes_precedence(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(self.root)})))
        mark = self.mac_state / "failed_probe"
        _ = mark.write_text("failed\n")
        now = NOW.timestamp()
        for enabled, until, status in (
                ("on", now + 1, "unreachable — failed probe"),
                ("off", now + 1, "off"),
                ("off", now, "off"),
                ("on", now, "free")):
            with self.subTest(enabled=enabled, until=until), mock.patch.object(time, "time", return_value=now):
                _ = self.write_config(
                    "targets=mac,natedev\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
                    + f"enabled.mac={enabled}\nkind.natedev=local\nplatform.natedev=linux\n")
                _ = (self.mac_state / "unreachable_until").write_text(str(until))
                expected = (0, f"mac: {status}\nnatedev: free\n", "")
                self.assertEqual(self.capture_status(), expected)
                if enabled == "off":
                    with mock.patch.object(offload, "probe_reachability", side_effect=AssertionError("Mac is off")):
                        self.assertEqual(self.capture_status(probe=True), expected)
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(mac_test.command_target_status(mac_test.state_paths("mac")), 0)
                self.assertEqual(output.getvalue(), status.replace(" — ", ": ") + "\n")
        self.assertEqual(mark.read_text(), "failed\n")

    def test_failed_mac_probe_becomes_unreachable_status(self) -> None:
        calls: list[str] = []

        def unavailable(
            _controller: offload.ProcessController,
            config: eligibility.OffloadConfig,
        ) -> offload.HostReachability:
            calls.append(config.host)
            return offload.UnreachableHost(f"SSH probe failed for {config.host}")

        config = self.write_config(
            "targets=mac,natedev\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
            + "kind.natedev=local\nplatform.natedev=linux\n" + UNREACHABLE_WAIT_FIXTURE
        )
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(config).parent)}):
            with mock.patch.object(
                eligibility, "repository_identity",
                side_effect=AssertionError("Reachability needs no repository"),
            ):
                with mock.patch.object(offload, "probe_reachability", side_effect=unavailable):
                    self.assertEqual(self.capture_status(probe=True), (
                        0, "mac: unreachable — SSH probe failed for test-mac\nnatedev: free\n", "",
                    ))
        self.assertEqual(calls, ["test-mac"])

    def test_probe_uses_shared_settings_reader_without_building_config(self) -> None:
        target = targets.SshTarget("mac", "macos", self.settings)
        config = eligibility.OffloadConfig(False, eligibility.SshConnectionSettings("reader-mac", 2.0, 10.0, UNREACHABLE_WAIT_FIXTURE_SECONDS), 3.0, 4.0, 5.0, "6", {})
        calls: list[eligibility.OffloadConfig] = []

        def reachable(
            _controller: offload.ProcessController,
            received: eligibility.OffloadConfig,
        ) -> offload.HostReachability:
            calls.append(received)
            return offload.ReachableHost()

        self.write_block()
        block = self.mac_state / "block.json"
        before = block.read_bytes()
        with mock.patch.object(eligibility, "read_config", return_value=config) as reader:
            with mock.patch.object(eligibility, "OffloadConfig", side_effect=AssertionError("Use the shared config reader")):
                with mock.patch.object(eligibility, "repository_identity", side_effect=AssertionError("No repository required")):
                    with mock.patch.object(offload, "probe_mac", side_effect=AssertionError("Use reachability only")):
                        with mock.patch.object(offload, "probe_reachability", side_effect=reachable):
                            self.assertEqual(
                                build_targets.probe_target(target),
                                targets.Held("hana", "render checks", SINCE, targets.ExpiresAt(END),
                                             targets.HolderSession("hana-session")),
                            )
        reader.assert_called_once_with(self.settings, target="mac")
        self.assertEqual(calls, [config])
        self.assertEqual(block.read_bytes(), before)


class EligibleCommandTests(IsolatedBuildTargetTest):
    def test_refused_cleanup_returns_the_exact_claim_when_cleanup_cannot_finish(self) -> None:
        target = target_config.SshTarget("mac", "macos", self.settings)
        args = build_targets.CliArguments()
        args.repo_root, args.pid = str(self.root), 42
        path = self.mac_state / "run.json"
        paths = mac_test.StatePaths(self.mac_state, "mac", platform="macos")
        record: claim_state.RemoteJobClaim = {
            "claim_id": "claim", "episode": "episode", "attempt": "attempt", "submitting_session": "",
            "remote_host": "test-mac", "pid": 41, "proc_start": "ended-owner",
            "what": "check", "worktree": args.repo_root, "since": "2026-11-17T11:00:00+00:00",
        }
        connection = eligibility.SshConnectionSettings("test-mac", 1, 1, UNREACHABLE_WAIT_FIXTURE_SECONDS)

        def start(pid: int) -> process_identity.ProcessStart:
            return process_identity.Started("cleanup-owner") if pid == args.pid else process_identity.Gone()

        for checked in (offload_folder_record.LeftoversRemain(1), offload_folder_record.LeftoversEnded(),
                        copies.BusyRemoteMirror("fixture busy mirror"), OSError("fixture SSH error")):
            with self.subTest(checked=checked):
                mac_test.write_json(path, record)

                def check(*_args: object, **_kwargs: object) -> offload_folder_record.LeftoverCheckResult:
                    taken, = mac_test.read_claims(paths)
                    self.assertEqual(taken.record["pid"], args.pid)
                    if isinstance(checked, (OSError, copies.BusyRemoteMirror)):
                        raise checked
                    return checked

                with (mock.patch.object(mac_test, "state_paths", return_value=paths),
                      mock.patch.object(mac_test, "target_claim_scope", return_value=mac_test.WHOLE_MAC),
                      mock.patch.object(process_identity, "process_start", side_effect=start),
                      mock.patch.object(eligibility, "read_connection_settings", return_value=connection),
                      mock.patch.object(offload, "mac_cleanup_lease", return_value=nullcontext()),
                      mock.patch.object(offload, "check_leftovers", side_effect=check),
                      mock.patch.object(mac_test, "command_release", return_value=12),
                      redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
                    build_targets.cleanup_refused_claims(target, args, session=WAITING_SESSION)

                given, = mac_test.read_claims(paths)
                self.assertEqual((given.record["pid"], given.record["proc_start"]), (41, "ended-owner"))
                self.assertEqual(claim_state.claim_identity(given.record), claim_state.claim_identity(record))

    def test_reserve_continues_when_another_call_returns_the_claim(self) -> None:
        target = target_config.SshTarget("mac", "macos", self.settings)
        args = build_targets.CliArguments()
        args.repo_root, args.pid, args.kind = str(self.root), 42, "check"
        args.reservation_file = str(self.root / "reservation")
        paths = mac_test.StatePaths(self.mac_state, "mac", platform="macos")
        record: claim_state.RemoteJobClaim = {
            "claim_id": "claim", "episode": "episode", "attempt": "attempt", "submitting_session": "",
            "remote_host": "test-mac", "pid": args.pid, "proc_start": "cleanup-owner", "cleanup_pending": True,
            "cleanup_previous_pid": 41, "cleanup_previous_proc_start": "ended-owner",
            "what": "check", "worktree": args.repo_root, "since": SINCE.isoformat(),
        }
        mac_test.write_json(paths.run, record)
        give_back = mac_test.CliArguments()
        give_back.pid = args.pid
        give_back.claim_id, give_back.episode, give_back.attempt = "claim", "episode", "attempt"
        return_claim = mac_test.command_give_back
        connection = eligibility.SshConnectionSettings("test-mac", 1, 1, UNREACHABLE_WAIT_FIXTURE_SECONDS)

        def take_lease(*_args: object) -> nullcontext[None]:
            self.assertEqual(return_claim(give_back, paths), 0)
            return nullcontext()

        with (mock.patch.object(build_targets, "read_targets", return_value=(target,)),
              mock.patch.object(build_targets, "ssh_target_config", return_value=target_config.ExcludedTarget(target, "repo")),
              mock.patch.object(mac_test, "state_paths", return_value=paths),
              mock.patch.object(mac_test, "target_claim_scope", return_value=mac_test.WHOLE_MAC),
              mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("cleanup-owner")),
              mock.patch.object(eligibility, "read_connection_settings", return_value=connection),
              mock.patch.object(offload, "mac_cleanup_lease", side_effect=take_lease),
              mock.patch.object(mac_test, "command_give_back", wraps=return_claim) as give_back_again,
              mock.patch.object(offload, "check_leftovers") as check,
              redirect_stdout(io.StringIO())):
            self.assertEqual(build_targets.command_reserve(args), 1)

        give_back_again.assert_not_called()
        check.assert_not_called()
        returned, = mac_test.read_claims(paths)
        self.assertEqual((returned.record["pid"], returned.record["proc_start"]), (41, "ended-owner"))

    def test_refused_mac_cleanup_uses_the_exact_saved_checkout(self) -> None:
        target = target_config.SshTarget("mac", "macos", self.settings)
        args = build_targets.CliArguments()
        args.repo_root, args.pid = str(self.root), os.getpid()
        path = self.mac_state / "claims" / "hana.json"
        record: claim_state.RemoteJobClaim = {
            "claim_id": "claim", "episode": "episode", "attempt": "attempt", "submitting_session": "",
            "remote_host": "test-mac", "pid": args.pid, "proc_start": "cleanup-owner", "cleanup_pending": True,
            "what": "check", "worktree": args.repo_root, "since": "2026-11-17T11:00:00+00:00",
        }
        scope = claim_state.RepositoryScope("hana")
        claim = claim_state.HeldClaim(scope, path, record)
        connection = eligibility.SshConnectionSettings("test-mac", 1, 1, UNREACHABLE_WAIT_FIXTURE_SECONDS)
        with (mock.patch.object(mac_test, "target_claim_scope", return_value=scope),
              mock.patch.object(mac_test, "cleanup_claim_matches", return_value=True),
              mock.patch.object(mac_test, "read_claims", return_value=(claim,)),
              mock.patch.object(mac_test, "read_run", return_value=record),
              mock.patch.object(mac_test, "take_over_kept_claim", return_value=mac_test.ClaimFinished(13, ())),
              mock.patch.object(mac_test, "command_give_back", return_value=0),
              mock.patch.object(mac_test, "command_release") as release,
              mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("cleanup-owner")),
              mock.patch.object(eligibility, "read_connection_settings", return_value=connection),
              mock.patch.object(offload, "mac_cleanup_lease", return_value=nullcontext()),
              mock.patch.object(offload, "check_leftovers", return_value=offload_folder_record.LeftoversRemain(1)) as cleanup):
            build_targets.cleanup_refused_claims(target, args, session=WAITING_SESSION)

        saved = offload.fixed_folder_record(claim_state.claim_identity(record), "mac", "hana")
        cleanup.assert_called_once_with(connection, "test-mac", offload_folder_record.ALL_MIRRORS, "mac", saved_folder=saved,
                                        identity=claim_state.claim_identity(record))
        release.assert_not_called()

    def test_refused_target_cleanup_keeps_relative_legacy_claim(self) -> None:
        self.write_claim()
        path = self.mac_state / "run.json"
        record = cast(dict[str, object], json.loads(path.read_text()))
        record.update(worktree=".", remote_host="test-mac")
        _ = path.write_text(json.dumps(record))
        before = path.read_bytes()
        target = target_config.SshTarget("mac", "macos", self.settings)
        args = build_targets.CliArguments()
        args.repo_root, args.pid = str(self.root), os.getpid()

        def owner_start(pid: int) -> process_identity.ProcessStart:
            return process_identity.Started("cleanup-owner") if pid == args.pid else process_identity.Gone()

        with (mock.patch.object(mac_test, "target_claim_scope", return_value=mac_test.RepositoryScope("hana")),
              mock.patch.object(process_identity, "process_start", side_effect=owner_start),
              mock.patch.object(offload, "check_leftovers", return_value=offload_folder_record.LeftoversEnded()) as cleanup):
            build_targets.cleanup_refused_claims(target, args, session=WAITING_SESSION)

        cleanup.assert_not_called()
        self.assertEqual(path.read_bytes(), before)

    def test_cli_prints_every_target_in_config_order_with_resolved_settings(self) -> None:
        config = self.write_config(
            "targets=natedev,mac\nkind.natedev=local\nplatform.natedev=linux\n"
            + "kind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
        )
        for settings, local, reason in (("linux_only.hana=\n", [], "-"),
                                        ("", [], "repo"),
                                        ("linux_only.hana=hana\n", [], "linux_only"),
                                        ("", ["--local", "Linux filesystem required"], "Linux filesystem required")):
            with self.subTest(reason=reason):
                _ = write_config_fixture(self.settings, settings, template="mac_test")
                _ = write_config_fixture(config, f"lanes.mac.hana={0 if reason == 'repo' else 1}\n")
                if "linux_only.hana=" not in settings:
                    _ = self.settings.write_text("\n".join(line for line in self.settings.read_text().splitlines()
                        if not line.startswith("linux_only.hana=")) + "\n")
                output = io.StringIO()
                with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(config).parent)}), \
                     mock.patch.object(eligibility, "repository_identity", return_value=eligibility.KnownRepository("hana")), \
                     mock.patch.object(sys, "argv", ["build_targets.py", "eligible", "--repo-root", str(self.root),
                                                    "--package", "hana", *local]), redirect_stdout(output):
                    self.assertEqual(build_targets.main(), 0)
                disposition = "eligible" if reason == "-" else "excluded"
                self.assertEqual(output.getvalue(), f"natedev\teligible\t-\t-\t-\nmac\t{disposition}\t{reason}\t{self.settings}\tmacos\n")


class StepKindEligibilityTests(IsolatedBuildTargetTest):
    @override
    def write_config(self, content: str, name: str = "build_targets.conf") -> Path:
        path = self.root / name
        _ = write_config_fixture(path, content)
        return path

    @override
    def setUp(self) -> None:
        super().setUp()
        config = self.write_config(
            "targets=mac,natedev\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
            + "kind.natedev=local\nplatform.natedev=linux\n" + UNREACHABLE_WAIT_FIXTURE)
        _ = write_config_fixture(self.settings, "linux_only.hana=linux-part\nfree_floor_gib=60\n", template="mac_test")
        _ = (self.root / "Cargo.toml").write_text('[workspace]\nmembers=["crates/*"]\nexclude=["crates/excluded"]\n')
        for directory, name in (("portable", "portable"), ("excluded", "linux-part")):
            member = self.root / "crates" / directory
            member.mkdir(parents=True)
            _ = (member / "Cargo.toml").write_text(f'[package]\nname="{name}"\nversion="0.1.0"\n')
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(Path(config).parent)})))
        _ = self.enterContext(mock.patch.object(eligibility, "repository_identity", return_value=eligibility.KnownRepository("hana")))
        mirror = fixture_mac_mirror(self.root, "hana", "https://fixture.invalid/hana")

        def mac_repository(worktree: str) -> claim_state.ResolvedMacMirror | claim_state.WholeMacScope:
            return mirror if Path(worktree) == self.root else claim_state.WHOLE_MAC

        _ = self.enterContext(mock.patch.object(claim_state, "mac_repository_identity", side_effect=mac_repository))

    def kind_output(self, kind: str, package: str = "", free_gib: float = 60) -> str:
        output = io.StringIO()
        with (mock.patch.object(sys, "argv", ["build_targets.py", "eligible", "--repo-root", str(self.root),
                                               "--kind", kind, "--package", package]),
              mock.patch.object(offload, "probe_mac", return_value=offload.ProbeSnapshot(free_gib, "fake-mac")),
              mock.patch.object(offload.ProcessController, "capture", return_value=offload.CommandOutput(0, "", "")),
              redirect_stdout(output)):
            self.assertEqual(build_targets.main(), 0)
        return output.getvalue()

    def kind_answer(self, kind: str, package: str = "", free_gib: float = 60) -> str:
        return self.kind_output(kind, package, free_gib).splitlines()[0] + "\n"

    def floor_answer(self, after: float, result: command_capture.CapturedCommandResult) -> tuple[str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with (mock.patch.object(offload, "probe_mac", side_effect=[
                  offload.ProbeSnapshot(59, "fake-mac"), offload.ProbeSnapshot(after, "fake-mac")]),
              mock.patch.object(offload.ProcessController, "capture", return_value=result) as sweep,
              redirect_stdout(output), redirect_stderr(errors)):
            self.assertEqual(build_targets.command_kind_eligible(
                self.root, "portable", "test", targets.ANY_ELIGIBLE_TARGET), 0)
        self.assertEqual(sweep.call_count, 1)
        return output.getvalue(), errors.getvalue()

    def test_floor_sweep_admits_the_mac_after_a_disk_exclusion(self) -> None:
        for background in (False, True):
            with self.subTest(background=background):
                if background:
                    with ThreadPoolExecutor(max_workers=1) as worker:
                        output, errors = worker.submit(
                            self.floor_answer, 60, offload.CommandOutput(0, "rc=0\n", "")).result(timeout=30)
                else:
                    output, errors = self.floor_answer(60, offload.CommandOutput(0, "rc=0\n", ""))
                self.assertEqual(output.splitlines()[0], "any_target")
                self.assertIn("mac\teligible\t-", output)
                self.assertEqual(errors, "")

    def test_floor_sweep_shortfall_keeps_the_disk_route(self) -> None:
        output, _ = self.floor_answer(59, offload.CommandOutput(0, "rc=0\n", ""))
        self.assertEqual(output.splitlines()[0], "any_target")
        self.assertIn("mac\texcluded\tdisk", output)

    def test_floor_sweep_failure_keeps_the_disk_route_and_names_the_cause(self) -> None:
        for result, cause in ((offload.CommandOutput(0, "rc=7\n", "disk busy"), "status 7: disk busy"),
                              (command_capture.COMMAND_TIMED_OUT, "timed out")):
            for free_gib, route in ((59, "mac\texcluded\tdisk"), (200, "mac\teligible\t-")):
                with self.subTest(cause=cause, free_gib=free_gib):
                    output, errors = self.floor_answer(free_gib, result)
                    self.assertEqual(output.splitlines()[0], "any_target")
                    self.assertIn(route, output)
                    self.assertIn(cause, errors)

    def test_kind_table_keeps_target_order_settings_and_each_mac_decision(self) -> None:
        other_settings = self.settings.with_name("other.conf")
        _ = write_config_fixture(other_settings, "linux_only.hana=\n", template="mac_test")
        _ = self.write_config(
            "targets=natedev,other,mac\nkind.natedev=local\nplatform.natedev=linux\n"
            + "kind.other=ssh\nplatform.other=macos\nsettings.other=other.conf\nenabled.other=off\n"
            + "kind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n" + UNREACHABLE_WAIT_FIXTURE)
        self.assertEqual(self.kind_output("check"),
                         "any_target\nnatedev\teligible\t-\t-\t-\n"
                         + f"other\texcluded\toff\t{other_settings}\tmacos\nmac\teligible\t-\t{self.settings}\tmacos\n")
        self.assertEqual(self.kind_output("build", "portable"),
                         "any_target\nnatedev\teligible\t-\t-\t-\n"
                         + f"other\texcluded\toff\t{other_settings}\tmacos\n"
                         + f"mac\teligible\t-\t{self.settings}\tmacos\n")

    def test_local_only_configuration_keeps_build_and_gate_routes(self) -> None:
        _ = self.write_config("targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n")
        for kind, reason in (("build", "any_target"),
                             ("final", "natedev_only full gate runs on natedev")):
            with self.subTest(kind=kind):
                self.assertEqual(self.kind_output(kind), f"{reason}\nnatedev\teligible\t-\t-\t-\n")

    def test_kind_answers_allow_portable_steps_and_keep_the_gate_local(self) -> None:
        for kind in ("check", "doc", "lint", "test", "example", "build"):
            with self.subTest(kind=kind):
                self.assertEqual(self.kind_answer(kind, "portable"), "any_target\n")
        self.assertEqual(self.kind_answer("final"), "natedev_only full gate runs on natedev\n")

    def test_workspace_linux_only_member_refuses_workspace_verbs_but_not_other_package_tests(self) -> None:
        _ = (self.root / "Cargo.toml").write_text('[workspace]\nmembers=["crates/*"]\n')
        for kind in ("check", "doc", "lint"):
            with self.subTest(kind=kind):
                self.assertEqual(self.kind_answer(kind, "portable"), "any_target\n")
        self.assertEqual(self.kind_answer("test", "portable"), "any_target\n")
        self.assertEqual(self.kind_answer("test", "linux-part"), "any_target\n")

    def test_compile_steps_of_a_linux_only_package_reach_the_mac_and_tests_do_not(self) -> None:
        # Only the Mac compiles macOS code, so check, lint and doc ignore linux_only for every selection.
        _ = (self.root / "Cargo.toml").write_text('[workspace]\nmembers=["crates/*"]\n')
        cases: tuple[tuple[build_targets.StepKind, bool], ...] = (
            ("check", True), ("lint", True), ("doc", True), ("test", False), ("build", False))
        selections: tuple[TargetSelection, ...] = (ROUTED, Pinned("mac"))
        for kind, compiles in cases:
            for package in ("linux-part", "portable", ""):
                with self.subTest(kind=kind, package=package):
                    allowed = compiles or package == "portable"
                    self.assertIn("mac\teligible" if allowed else "mac\texcluded\tlinux_only",
                                  self.kind_output(kind, package))
                    for selection in selections:
                        constraints = build_targets.fixed_placement_constraints(
                            self.root, package, kind, ("cargo", kind), NoOwningSession(), "fixed-source",
                            selection=selection)
                        mac, = (candidate for candidate in constraints.candidates
                                if candidate.destination.target == "mac")
                        self.assertEqual(mac.eligibility,
                                         placement.AllowedHost() if allowed else placement.FixedExclusion("linux_only"))

    def test_constraints_list_the_mac_targets_that_need_a_natedev_followup(self) -> None:
        _ = write_config_fixture(self.settings, "linux_only.cargo-liner=cargo-tonnage\n", template="mac_test")
        _ = (self.root / "Cargo.toml").write_text('[workspace]\nmembers=["crates/*"]\n')
        _ = (self.root / "crates/excluded/Cargo.toml").write_text('[package]\nname="cargo-tonnage"\nversion="0.1.0"\n')
        mirror = fixture_mac_mirror(self.root, "cargo-liner", "https://fixture.invalid/cargo-liner")
        destination = self.root / "natedev-followup"
        for kind, package, wants_followup, flags in (
            ("check", "cargo-tonnage", True, ()), ("lint", "cargo-tonnage", True, ()),
            ("doc", "cargo-tonnage", False, ()), ("test", "cargo-tonnage", False, ()),
            ("check", "portable", False, ()), ("lint", "", True, ()),
            ("check", "cargo-tonnage", False, ("--target", "mac")),
            ("check", "cargo-tonnage", False, ("--local", "fixture")),
        ):
            with self.subTest(kind=kind, package=package, flags=flags):
                output = io.StringIO()
                with (mock.patch.object(claim_state, "mac_repository_identity", return_value=mirror),
                      mock.patch.object(sys, "argv", ["build_targets.py", "constraints", "--repo-root", str(self.root),
                                                     "--kind", kind, "--package", package,
                                                     "--natedev-followup-file", str(destination), *flags]),
                      redirect_stdout(output)):
                    self.assertEqual(build_targets.main(), 0)
                self.assertEqual(destination.read_text(), "mac\n" if wants_followup else "")
                if wants_followup:
                    self.assertEqual(output.getvalue().splitlines()[0], "any_target")
                    self.assertIn("mac\teligible\t", output.getvalue())

    def test_linux_only_final_has_no_natedev_followup_target(self) -> None:
        destination = self.root / "natedev-followup"
        output = io.StringIO()
        with (mock.patch.object(sys, "argv", ["build_targets.py", "constraints", "--repo-root", str(self.root),
                                              "--kind", "final", "--package", "linux-part",
                                              "--natedev-followup-file", str(destination)]),
              redirect_stdout(output)):
            self.assertEqual(build_targets.main(), 0)
        self.assertEqual(destination.read_text(), "")
        self.assertEqual(output.getvalue().splitlines()[0], "natedev_only full gate runs on natedev")

    def test_mac_run_bypasses_repository_policy_without_cargo_manifest(self) -> None:
        repo = self.root / "repositories" / ".claude"
        repo.mkdir(parents=True)
        _ = self.enterContext(mock.patch.object(eligibility, "repository_identity",
                                                return_value=eligibility.KnownRepository(repo.name)))
        key = f"linux_only.{repo.name}="
        cases: tuple[tuple[placement.CommandKind, bool, placement.AllowedHost | placement.FixedExclusion], ...] = (
            ("run", True, placement.AllowedHost()),
            ("run", False, placement.AllowedHost()),
            ("check", False, placement.FixedExclusion("repo")),
        )
        for kind, configured, expected in cases:
            with self.subTest(kind=kind, configured=configured):
                _ = write_config_fixture(self.settings, f"{key}\n", template="mac_test")
                if not configured:
                    _ = self.settings.write_text("\n".join(
                        line for line in self.settings.read_text().splitlines() if not line.startswith(key)
                    ) + "\n")
                command = ("python3", "-m", "unittest") if kind == "run" else ("cargo", "check")
                constraints = build_targets.fixed_placement_constraints(
                    repo, "", kind, command, NoOwningSession(), "fixed-source", selection=Pinned("mac"))
                mac, = (candidate for candidate in constraints.candidates if candidate.destination.target == "mac")
                self.assertEqual(mac.eligibility, expected)

    def test_a_waiting_step_reads_the_repository_policy_again(self) -> None:
        # List 2602: the request keeps the places; the queue reads their fixed eligibility again at each pass.
        _ = self.enterContext(mock.patch.object(
            claim_state, "mac_repository_identity",
            return_value=fixture_mac_mirror(self.root, ".claude", "https://fixture.invalid/.claude")))
        constraints = build_targets.fixed_placement_constraints(
            self.root, "portable", "doc", ("cargo", "doc"), NoOwningSession(), "fixed-source", selection=ROUTED)
        mac, = (candidate for candidate in constraints.candidates if candidate.destination.target == "mac")
        self.assertEqual(mac.eligibility, placement.FixedExclusion("offload_exclude"))
        _ = self.settings.write_text("".join(line for line in self.settings.read_text().splitlines(keepends=True)
                                             if not line.startswith("offload_exclude..claude=")))
        self.assertEqual(build_targets.current_fixed_eligibility(constraints, target_config.ANY_ELIGIBLE_TARGET)["mac"],
                         placement.AllowedHost())
        self.assertEqual(build_targets.current_fixed_eligibility(replace(constraints, repository="hana"),
                                                                 target_config.ANY_ELIGIBLE_TARGET), {})
        # The queue builds the route from the fields (List 2760): a local route is a step fact or a tree write,
        # so the Mac stays excluded, even when the reason reads the same as a configuration reason.
        configured_local = target_config.LocalRequired("offload_exclude")
        self.assertEqual(build_targets.current_fixed_eligibility(constraints, configured_local)["mac"],
                         placement.FixedExclusion(configured_local.reason))

    def test_copy_folder_names_keep_the_repository_linux_only_policy(self) -> None:
        # A prepared or merged copy is a shared clone in a folder that is not named for the repository.
        # setUp sets linux_only.hana=linux-part; the copy must read that policy, not one for its folder name.
        origin = "https://fixture.invalid/hana"
        source = self.root / "repositories" / "hana"
        _ = self.enterContext(mock.patch("subprocess.run", REAL_SUBPROCESS_RUN))
        _ = self.enterContext(mock.patch("subprocess.Popen", REAL_SUBPROCESS_POPEN))
        _ = self.enterContext(mock.patch.object(claim_state, "mac_repository_identity", REAL_MAC_REPOSITORY_IDENTITY))
        _ = subprocess.run(["git", "init", "-q", str(source)], check=True)
        _ = subprocess.run(["git", "-C", str(source), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                            "-c", "core.hooksPath=/dev/null", "commit", "-qm", "Fixture", "--no-gpg-sign", "--allow-empty"],
                           check=True)
        _ = subprocess.run(["git", "-C", str(source), "remote", "add", "origin", origin], check=True)
        for step, folder in (("prepared", "copies-source/source"), ("merged", "copies-merge/merged")):
            copy = self.root / "tmp" / folder
            _ = subprocess.run(["git", "clone", "-q", "--shared", "--no-checkout", str(source), str(copy)], check=True)
            _ = subprocess.run(["git", "-C", str(copy), "remote", "set-url", "origin", origin], check=True)
            for package, expected in (("portable", placement.AllowedHost()),
                                      ("linux-part", placement.FixedExclusion("linux_only"))):
                with self.subTest(step=step, package=package):
                    constraints = build_targets.fixed_placement_constraints(
                        copy, package, "test", ("cargo", "test"), NoOwningSession(), "fixed-source",
                        selection=Pinned("mac"))
                    mac, = (candidate for candidate in constraints.candidates if candidate.destination.target == "mac")
                    self.assertEqual(mac.eligibility, expected)

    def test_claude_doc_exclusion_applies_only_to_the_default_route(self) -> None:
        cases: tuple[tuple[str, build_targets.StepKind, TargetSelection, placement.HostEligibility], ...] = (
            (".claude", "doc", ROUTED, placement.FixedExclusion("offload_exclude")),
            (".claude", "doc", Pinned("mac"), placement.AllowedHost()),
            (".claude", "lint", ROUTED, placement.AllowedHost()),
            ("hana", "doc", ROUTED, placement.AllowedHost()),
            ("hana", "lint", ROUTED, placement.AllowedHost()),
        )
        for repo, kind, selection, expected in cases:
            with self.subTest(repo=repo, kind=kind, selection=selection), mock.patch.object(
                claim_state, "mac_repository_identity",
                return_value=fixture_mac_mirror(self.root, repo, f"https://fixture.invalid/{repo}"),
            ):
                constraints = build_targets.fixed_placement_constraints(
                    self.root, "portable", kind, ("cargo", kind), NoOwningSession(), "fixed-source",
                    selection=selection)
                mac, = (candidate for candidate in constraints.candidates
                        if candidate.destination.target == "mac")
                self.assertEqual(mac.eligibility, expected)

    def test_temporary_refusals_keep_mac_retries_and_off_refuses_mac_steps(self) -> None:
        self.assertEqual(self.kind_answer("check", free_gib=59), "any_target\n")
        offload.write_backoff(time.time() + 60)
        self.assertEqual(self.kind_answer("doc"), "any_target\n")
        _ = write_config_fixture(self.settings, "linux_only.hana=\n", template="mac_test")
        _ = write_config_fixture(self.settings.with_name("build_targets.conf"), "enabled.mac=off\n")
        self.assertEqual(self.kind_answer("lint"), "any_target\n")

    def test_temporary_mac_exclusions_keep_the_leave_route_available(self) -> None:
        target = targets.SshTarget("mac", "macos", self.settings)
        for reason in ("busy", "blocked", "disk", "backoff", "unreachable", "state", "copy", "mac_busy",
                       "spending_limit", "spending_unavailable",
                       "state unreadable: temporary read failure"):
            with self.subTest(reason=reason), mock.patch.object(
                build_targets, "ssh_target_eligibility", return_value=targets.ExcludedTarget(target, reason),
            ):
                decision = "any_target"
                self.assertEqual(self.kind_output("test", "portable"),
                                 decision + "\nmac\texcluded\t" + reason + f"\t{self.settings}\tmacos\n"
                                 + "natedev\teligible\t-\t-\t-\n")

    def test_disk_decision_preserves_evidence_in_every_target_order(self) -> None:
        mac = targets.SshTarget("mac", "macos", self.settings)
        linux = targets.SshTarget("linux", "linux", self.settings.with_name("linux.conf"))
        cases = (
            ((mac, "disk"),),
            ((linux, "disk"),),
            ((mac, "disk"), (linux, "off")),
            ((mac, "off"), (linux, "disk")),
            ((mac, "disk"), (linux, "-")),
        )
        for exclusions in cases:
            for ordered in (exclusions, tuple(reversed(exclusions))):
                results = {target.name: targets.EligibleTarget(target) if reason == "-"
                           else targets.ExcludedTarget(target, reason) for target, reason in ordered}
                with (self.subTest(targets=[(target.name, reason) for target, reason in ordered]),
                      mock.patch.object(build_targets, "read_targets", return_value=tuple(target for target, _ in ordered)),
                      mock.patch.object(build_targets, "ssh_target_eligibility", side_effect=list(results.values()))):
                    self.assertEqual(self.kind_answer("test", "portable"), "any_target\n")

    def test_unreadable_workspace_cannot_be_sent_to_the_mac(self) -> None:
        _ = (self.root / "Cargo.toml").write_text("[")
        self.assertEqual(self.kind_answer("doc"), "any_target\n")

    def test_explicit_session_keeps_the_block_exemption_out_of_the_environment(self) -> None:
        self.write_block()
        target = targets.SshTarget("mac", "macos", self.settings)
        for session in (OwningSession("hana-session"), OwningSession("other-session"),
                        NoOwningSession(), OwningSession("hana-session")):
            with self.subTest(session=session), \
                 mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "service-session"}), \
                 mock.patch.object(offload, "probe_mac", return_value=offload.ProbeSnapshot(100, "fixture-mac")):
                result = build_targets.ssh_target_eligibility(
                    target, self.root, "portable", "test", targets.AnyEligibleTarget(), session=session)
            if session == OwningSession("hana-session"):
                self.assertEqual(result, targets.EligibleTarget(target))
            else:
                self.assertEqual(result, targets.ExcludedTarget(target, "blocked"))


class WaitLocalTests(IsolatedBuildTargetTest):
    sleeps: int = 0

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = write_config_fixture(self.root / "build_targets.conf", "hold_sender_timeout_seconds=30\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, config_environment(self.root))))
        self.sleeps = 0
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "BUILD_HOLD_RELEASE_DIR": str(self.root / "release"),
            "STAFF_FILE": str(self.root / "staff.json"),
            "UNIT_RUN_DIR": "", "UNIT_SESSION_DIR": "",
            "PLAN_DELEGATE_BOARD_DIR": "", "PLAN_DELEGATE_SESSION_DIR": "",
            "BUILD_TARGETS_POLL_S": "0.01",
            "BUILDLOG_HOLD_WAIT_FILE": str(self.root / "wait-seconds"),
            "BUILDLOG_HOLD_WAITER_FILE": str(self.root / "waiter"),
            "BUILDLOG_CALL_ID": "", "BUILDLOG_CALLER": "",
        })))
        _ = self.enterContext(mock.patch.object(build_hold, "process_start_time", return_value="test-start"))
        _ = self.enterContext(mock.patch.object(build_hold, "socket_for", return_value=build_hold.RecipientLive("/test/socket")))
        _ = self.enterContext(mock.patch.object(build_hold, "send_release", return_value=build_hold.ReleaseDelivered()))
        _ = self.enterContext(mock.patch.object(build_targets, "wait_clock", return_value=NOW))

    def begin_hold(self) -> None:
        _ = build_hold.start_hold(self.holders, build_hold.HolderIdentity("hana", "hana"), "render checks", build_hold.NoReleaseEta(), NOW)

    def release_hold(self, _seconds: float) -> None:
        self.sleeps += 1
        _ = build_hold.release_cycle(self.holders, "hana")

    def wait(self, *, session: OwningSession | NoOwningSession | claim_state.CallingSession
             = WAITING_SESSION) -> tuple[int, str, str]:
        output = io.StringIO()
        errors = io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = build_targets.command_wait_local("call-a", pid=12345, session=session)
        return code, output.getvalue(), errors.getvalue()

    def test_damaged_cycle_pointer_waits_for_unlink_without_reading_user_zone(self) -> None:
        release = self.root / "release"
        release.mkdir()
        _ = (release / "current").write_text("damaged")
        for zone in ("America/New_York", "NoSuchZone"):
            with self.subTest(zone=zone), mock.patch.dict(os.environ, {"TZ": "UTC", "USER_ZONE": zone}):
                self.write_holder()
                events: list[str] = []

                def remove_holder(_seconds: float) -> None:
                    self.assertTrue((self.holders / "hana").exists())
                    events.append("wait")
                    (self.holders / "hana").unlink()
                    events.append("unlink")

                with mock.patch.object(build_targets, "wait_sleep", side_effect=remove_holder):
                    code, output, errors = self.wait()
                events.append("return")
                self.assertEqual(code, 0, output + errors)
                self.assertEqual(events, ["wait", "unlink", "return"])
                with mock.patch.object(build_targets, "wait_sleep", side_effect=AssertionError("No holder may delay")):
                    self.assertEqual(self.wait(), (0, "", ""))
                self.assertEqual((release / "current").read_text(), "damaged")


    def test_hold_and_release_write_temp_log_without_writing_real_log(self) -> None:
        def record_now(command: list[str]) -> None:
            self.assertEqual(command[2], "hold-event")
            record.hold_event(command[3:])

        with mock.patch.object(build_hold, "record_hold_event", wraps=REAL_RECORD_HOLD_EVENT), \
             mock.patch.object(build_hold, "start_recorder", side_effect=record_now), \
             mock.patch.object(store, "append_line", wraps=store.append_line) as append:
            self.begin_hold()
            self.release_hold(0)
        destinations = [cast(Path, call.args[0]) for call in append.call_args_list]
        self.assertEqual(len(destinations), 2)
        self.assertTrue(all(path.is_relative_to(self.root / "buildlog") for path in destinations))
        self.assertFalse(any(path.is_relative_to(REAL_BUILDLOG_ROOT) for path in destinations))
        rows = [cast(dict[str, object], json.loads(line))
                for path in set(destinations) for line in path.read_text().splitlines()]
        self.assertEqual([row["event"] for row in rows], ["began", "ended"])

    def test_unheld_call_returns_without_polling_or_creating_cycle(self) -> None:
        with mock.patch.object(build_targets, "wait_sleep", side_effect=AssertionError("No hold needs no poll")):
            code, output, errors = self.wait()
        self.assertEqual((code, output, errors), (0, "", ""))
        self.assertFalse((self.root / "release").exists())

    def test_one_release_frees_every_wait_local_process(self) -> None:
        self.begin_hold()
        processes: list[subprocess.Popen[str]] = []
        with mock.patch.object(subprocess, "run", wraps=REAL_SUBPROCESS_RUN), \
             mock.patch.object(subprocess, "Popen", wraps=REAL_SUBPROCESS_POPEN):
            try:
                for index in range(3):
                    process = subprocess.Popen(
                        [str(Path(__file__).resolve().parents[1] / "lib/py"), build_targets.__file__, "wait-local", "--call-id", f"call-{index}"],
                        env={**os.environ, "BUILDLOG_HOLD_WAITER_FILE": str(self.root / f"waiter-{index}"),
                             "CLAUDE_CODE_SESSION_ID": "waiting-session",
                             "BUILDLOG_HOLD_WAIT_FILE": "", "BUILD_TARGETS_POLL_S": "3600"},
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    )
                    processes.append(process)
                for process in processes:
                    assert process.stderr is not None
                    self.assertIn("; waiting", cast(str, process.stderr.readline()))
                    self.assertIsNone(process.poll())
                _ = build_hold.release_cycle(self.holders, "hana")
                for process in processes:
                    output, errors = process.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                    self.assertEqual(process.returncode, 0, output + errors)
                cycle = build_hold.read_cycle()
                assert not isinstance(cycle, build_hold.NoCycle)
                self.assertEqual(cycle["entries"], [])
            finally:
                for process in processes:
                    if process.poll() is None:
                        process.terminate()
                    _ = process.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)


    def test_unheld_call_skips_owner_and_admission_lookup(self) -> None:
        with mock.patch.object(session_owner, "owning_session", side_effect=AssertionError("Owner lookup not needed")):
            self.assertEqual(self.wait(), (0, "", ""))


    def test_held_call_names_holder_and_runs_after_its_recorded_release(self) -> None:
        self.begin_hold()
        with mock.patch.object(build_targets, "wait_sleep", side_effect=self.release_hold):
            code, output, errors = self.wait()
        self.assertEqual(code, 0, output + errors)
        self.assertIn("verify.sh: natedev is held by hana for render checks; waiting (tests that can run on the Mac keep running there).", output + errors)
        self.assertEqual(self.sleeps, 1)
        self.assertFalse((self.holders / "hana").exists())

        from scripts.message import send as message_send, sessions
        from scripts.lib.socket_test_support import short_socket_directory
        import socket

        for registered in (False, True):
            with self.subTest(staff_holder=registered), isolated_staff_file(self.root / "notice-staff.json", {}), \
                 short_socket_directory() as socket_directory, socket.socket(socket.AF_UNIX) as live_socket:
                _ = (self.root / "notice-staff.json").write_text(json.dumps({"schema": 2, "rows": []}))
                native = fixture_runtime_id("nonstaff-hold-notice")
                key = native
                if registered:
                    member = fixture_member("producer", name="notice-holder")
                    member = staff.update_current_session(member.current_session, staff.StaffId(native))
                    key = member.id
                socket_path = Path(socket_directory) / "notice.sock"
                live_socket.bind(str(socket_path))
                records = Path(os.environ["NOTIFIER_SESSIONS_DIR"])
                records.mkdir(exist_ok=True)
                path = records / "holder.json"
                started = sessions.process_start(os.getpid())
                assert started is not None
                _ = path.write_text(json.dumps({"pid": os.getpid(), "sessionId": native, "name": "holder",
                    "messagingSocketPath": str(socket_path), "updatedAt": 1, "procStart": started}))
                notice_records = sessions.live_sessions()
                self.assertEqual([record["sessionId"] for record in notice_records], [native])
                entry = roster.RosterEntry(machine="fixture", kind="claude", role="freestanding", name="holder",
                    status="working", reach=roster.Messageable("session:" + native), cwd=str(self.root),
                    showrunner=roster.NoShowrunner(), director=roster.NoDirector(), assignment=roster.NotAWorker(),
                    session=roster.ClaudeSession(native))
                resolved: list[message_send.DeliveryRoute] = []

                def lookup_notice(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
                    address = argv[argv.index("--to") + 1]
                    try:
                        route = message_send.resolve_recipient(address, message_send.LocalOnly(),
                            roster.Roster([entry], []), membership=staff.snapshot(), records=notice_records)
                    except message_send.RecipientNameMissing as error:
                        self.fail(str(error))
                    resolved.append(route)
                    self.assertEqual(address, key if registered else "session:" + native)
                    addressed = sessions.addressed("session:" + native, notice_records)
                    assert addressed is not None
                    self.assertEqual(addressed["sessionId"], native)
                    return subprocess.CompletedProcess(argv, 0, "", "")

                holder = build_hold.Holder(name="holder", since=NOW, purpose="notice checks",
                                           release=build_hold.UnknownReleaseEta(), key=key)
                with mock.patch.object(subprocess, "run", side_effect=lookup_notice):
                    build_targets.tell_wait_holder(holder, "The build waits for this hold.", "verify")
                self.assertEqual(resolved, [message_send.ClaudeRecipient("session:" + native)])

    def leave_wait(self, leave_hook: str) -> tuple[int, str]:
        errors = io.StringIO()
        with mock.patch.object(subprocess, "run", wraps=REAL_SUBPROCESS_RUN), \
             mock.patch.object(subprocess, "Popen", wraps=REAL_SUBPROCESS_POPEN), \
             redirect_stdout(io.StringIO()), redirect_stderr(errors):
            code = build_targets.command_wait_local("call-a", pid=os.getpid(), leave_hook=leave_hook,
                                                    session=OwningSession("waiting-session"))
        return code, errors.getvalue()

    def count_sleep(self, _seconds: float) -> None:
        self.sleeps += 1

    def test_held_call_leaves_for_a_free_mac_after_one_poll_and_keeps_the_hold(self) -> None:
        self.begin_hold()
        with mock.patch.object(build_targets, "wait_sleep", side_effect=self.count_sleep):
            code, errors = self.leave_wait("exit 0")
        self.assertEqual(code, build_targets.LEFT_QUEUE_STATUS, errors)
        self.assertEqual(self.sleeps, 1)
        self.assertIn("verify.sh: the Mac is free: leaving natedev's hold wait to run there.", errors)
        cycle = build_hold.read_cycle()
        assert not isinstance(cycle, build_hold.NoCycle)
        self.assertEqual(cycle["entries"], [])
        self.assertTrue((self.root / "wait-seconds").read_text().strip())

    def test_held_call_with_a_busy_or_blocked_mac_waits_for_natedev_release(self) -> None:
        self.begin_hold()
        with mock.patch.object(build_targets, "wait_sleep", side_effect=self.release_hold):
            code, errors = self.leave_wait("exit 1")
        self.assertEqual(code, 0, errors)
        self.assertNotIn("the Mac is free", errors)
        self.assertFalse((self.holders / "hana").exists())

    def test_held_call_uses_its_marker_hook_when_no_hook_argument_was_given(self) -> None:
        self.begin_hold()
        with mock.patch.dict(os.environ, {"BUILDLOG_MAC_IDLE_HOOK": "exit 0"}), \
             mock.patch.object(build_targets, "wait_sleep", side_effect=self.count_sleep):
            code, errors = self.leave_wait("")
        self.assertEqual(code, build_targets.LEFT_QUEUE_STATUS, errors)
        self.assertEqual(self.sleeps, 1)
        self.assertTrue((self.holders / "hana").exists())

    def test_unheld_call_never_runs_the_leave_hook(self) -> None:
        marker = self.root / "hook-ran"
        self.assertEqual(self.leave_wait(f"touch {marker}"), (0, ""))
        self.assertFalse(marker.exists())

    def test_waiting_line_collapses_holder_and_reason_whitespace(self) -> None:
        self.begin_hold()
        _ = (self.holders / "hana").write_text(json.dumps({
            "holder": " hana\nteam ", "for": " render\nchecks ",
            "since": SINCE.isoformat(), "release_eta": "unknown",
        }))
        with mock.patch.object(build_targets, "wait_sleep", side_effect=self.release_hold):
            code, output, errors = self.wait()
        self.assertEqual(code, 0)
        self.assertIn("held by hana team for render checks; waiting", output + errors)


    def test_missing_cycle_waits_until_the_hold_itself_clears(self) -> None:
        self.write_holder()

        def clear(_seconds: float) -> None:
            self.sleeps += 1
            (self.holders / "hana").unlink()

        with mock.patch.object(build_targets, "wait_sleep", side_effect=clear):
            self.assertEqual(self.wait()[0], 0)
        self.assertEqual(self.sleeps, 1)

    def test_changed_cycle_waits_until_the_holder_releases(self) -> None:
        self.begin_hold()

        def change_then_release(seconds: float) -> None:
            if self.sleeps == 0:
                self.sleeps += 1
                _ = build_hold.open_cycle(NOW)
            else:
                self.release_hold(seconds)

        with mock.patch.object(build_targets, "wait_sleep", side_effect=change_then_release):
            self.assertEqual(self.wait()[0], 0)
        self.assertEqual(self.sleeps, 2)
        self.assertFalse((self.holders / "hana").exists())

    def test_damaged_cycle_waits_for_unlink_then_passes_without_a_holder(self) -> None:
        self.begin_hold()
        cycle = build_hold.read_cycle()
        assert not isinstance(cycle, build_hold.NoCycle)
        path = self.root / "release" / cycle["id"] / "cycle.json"
        _ = path.write_text("{broken")

        events: list[str] = []

        def release_holder(_seconds: float) -> None:
            self.assertTrue((self.holders / "hana").exists())
            events.append("wait")
            (self.holders / "hana").unlink()
            events.append("unlink")

        with mock.patch.object(build_targets, "wait_sleep", side_effect=release_holder):
            code, output, errors = self.wait()
        events.append("return")
        self.assertEqual(code, 0, output + errors)
        self.assertEqual(events, ["wait", "unlink", "return"])
        with mock.patch.object(build_targets, "wait_sleep", side_effect=AssertionError("No holder may delay")):
            self.assertEqual(self.wait(), (0, "", ""))
        self.assertEqual(path.read_text(), "{broken")

    def test_unreadable_holder_state_exits_twelve_without_waiting(self) -> None:
        with mock.patch.object(build_targets, "target_state", return_value=targets.StateUnreadable("permission denied")):
            with mock.patch.object(build_targets, "wait_sleep", side_effect=AssertionError("Unreadable state cannot admit")):
                code, output, errors = self.wait()
        self.assertEqual(code, 12)
        self.assertIn("verify.sh: natedev's hold state cannot be read (permission denied); not starting.", output + errors)

    def test_two_hour_notice_uses_injected_clock_and_keeps_waiting(self) -> None:
        self.begin_hold()

        def clock() -> datetime:
            return NOW + timedelta(hours=2 if self.sleeps else 0)

        def later_release(seconds: float) -> None:
            if self.sleeps == 0:
                self.sleeps += 1
            else:
                self.release_hold(seconds)

        with mock.patch.object(build_targets, "wait_clock", side_effect=clock):
            with mock.patch.object(build_targets, "wait_sleep", side_effect=later_release):
                code, output, errors = self.wait()
        self.assertEqual(code, 0)
        self.assertEqual(self.sleeps, 2)
        self.assertIn("verify.sh: natedev has been held for 2 h by hana; ask them.", output + errors)

    def test_local_check_denies_unreleased_session_without_memory_mark(self) -> None:
        self.begin_hold()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(build_targets.command_check_local(), 10)
        cycle = build_hold.read_cycle()
        assert not isinstance(cycle, build_hold.NoCycle)
        self.assertEqual(cycle["entries"], [])

        home = self.root / "guard-home"
        shared = home / ".local/state/build-hold"
        shared.parent.mkdir(parents=True)
        shared.symlink_to(self.holders, target_is_directory=True)
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(override_guard, "user_home", return_value=home), \
             mock.patch.object(sys, "argv", [build_targets.__file__, "check-local", "--session", "waiting-session"]), \
             redirect_stdout(output), redirect_stderr(errors):
            code = build_targets.main()
        self.assertEqual(code, 2)
        self.assertIn(str(home / ".claude/scripts/build_hold/build_hold.py"), output.getvalue() + errors.getvalue())
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, before)

    def check_launch(self, session_id: str) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": str(self.root), "CLAUDE_CODE_SESSION_ID": session_id}), \
             redirect_stdout(output), redirect_stderr(errors):
            code = build_targets.command_check_local()
        return code, output.getvalue(), errors.getvalue()

    def test_holder_session_launch_is_admitted_without_changing_hold_or_release(self) -> None:
        _ = build_hold.start_hold(self.holders, build_hold.HolderIdentity("holder-session", "hana"),
                                  "render checks", build_hold.NoReleaseEta(), NOW)
        cycle = build_hold.read_cycle()
        assert not isinstance(cycle, build_hold.NoCycle)
        cycle_file = self.root / "release" / cycle["id"] / "cycle.json"
        current = self.root / "release" / "current"
        holder_file = build_hold.holder_path(self.holders, "holder-session")
        before = (cycle_file.read_bytes(), current.read_bytes(), holder_file.read_bytes())
        with mock.patch.object(build_hold, "register_wait", wraps=build_hold.register_wait) as register:
            self.assertEqual(self.check_launch("holder-session"), (0, "", ""))
        register.assert_not_called()
        self.assertEqual((cycle_file.read_bytes(), current.read_bytes(), holder_file.read_bytes()), before)
        self.assertEqual([path.name for path in self.holders.iterdir()], ["holder-session"])
        member = staff.StaffRow(staff.StaffId("fixed-holder"), "producer", "renamed-holder", staff.StaffRoot(),
                                current_session=staff.StaffId("holder-session"))
        _ = holder_file.rename(self.holders / member.id)
        with mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((member,))):
            self.assertEqual(self.check_launch("holder-session"), (0, "", ""))
            state = targets.local_hold_state()
            assert isinstance(state, targets.Held)
            self.assertEqual(state.holder, member.name)
            self.assertEqual(state.holder_session, targets.HolderSession(member.current_session))

    def test_another_session_launch_is_refused_by_the_session_hold(self) -> None:
        _ = build_hold.start_hold(self.holders, build_hold.HolderIdentity("holder-session", "hana"),
                                  "render checks", build_hold.NoReleaseEta(), NOW)
        self.assertEqual(self.check_launch("other-session"), (
            10, "natedev is held by hana for render checks; launch after the release.\n", "",
        ))
        proc = self.root / "proc"
        for pid, parent in ((10, 1), (20, 10), (30, 1), (40, 1), (50, 1)):
            directory = proc / str(pid)
            directory.mkdir(parents=True)
            fields = ["S", str(parent), *(["0"] * 17), str(pid * 100)]
            _ = (directory / "stat").write_text(f"{pid} (gate) " + " ".join(fields))
        _ = build_hold.start_hold(self.holders, build_hold.HolderIdentity("holder-session", "hana"),
                                  "render checks", build_hold.NoReleaseEta(), NOW,
                                  keep=(build_hold.ProcessIdentity(10, "1000"),
                                        build_hold.ProcessIdentity(50, "4999")))
        _ = build_hold.start_hold(self.holders, build_hold.HolderIdentity("kept-session", "peer"),
                                  "peer checks", build_hold.NoReleaseEta(), NOW + timedelta(seconds=1),
                                  keep=(build_hold.ProcessIdentity(10, "1000"),
                                        build_hold.ProcessIdentity(40, "4000"),
                                        build_hold.ProcessIdentity(50, "4999")))
        for pid, session, owns_hold, admitted in (
            (10, "other-session", False, True),
            (20, "other-session", False, True),
            (30, "other-session", False, False),
            (40, "other-session", False, False),
            (50, "other-session", False, False),
            (10, "", False, True),
            (30, "owned-session", True, False),
        ):
            if owns_hold:
                _ = build_hold.start_hold(self.holders, build_hold.HolderIdentity(session, "caller"),
                                          "caller checks", build_hold.NoReleaseEta(), NOW + timedelta(seconds=1))
            with self.subTest(caller_pid=pid, session=session, owns_hold=owns_hold), \
                 mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": session}), \
                 mock.patch.object(build_hold, "PROC_ROOT", proc), \
                 mock.patch.object(build_hold, "process_start_time", REAL_PROCESS_START_TIME), \
                 mock.patch.object(os, "getpid", return_value=pid):
                with mock.patch.object(build_hold, "caller_processes", wraps=build_hold.caller_processes) as lineage:
                    holds = build_hold.home_holds(self.holders)
                    self.assertEqual(build_targets.caller_waits_on_hold(holds, self.holders), not admitted)
                    lineage.assert_called_once_with(proc, pid)
                if admitted:
                    with mock.patch.object(build_targets, "wait_sleep", side_effect=AssertionError("Kept runs must not wait")):
                        self.assertEqual(self.verify_calls(session), (0, 0, 0))
                    self.assertEqual(self.check_launch(session), (0, "", ""))
                else:
                    self.assertEqual(self.check_launch(session), (
                        10, "natedev is held by hana for render checks; launch after the release.\n", "",
                    ))

    def test_holder_session_launch_is_refused_when_another_hold_is_in_force(self) -> None:
        _ = build_hold.start_hold(self.holders, build_hold.HolderIdentity("holder-session", "hana"),
                                  "render checks", build_hold.NoReleaseEta(), NOW)
        _ = build_hold.start_hold(self.holders, build_hold.HolderIdentity("other-session", "research"),
                                  "timing", build_hold.NoReleaseEta(), NOW + timedelta(seconds=1))
        self.assertEqual(self.check_launch("holder-session"), (
            10, "natedev is held by research for timing; launch after the release.\n", "",
        ))

    def test_wait_and_launch_lines_name_the_oldest_hold_the_caller_does_not_own(self) -> None:
        cases = ((("caller", "peer", "later"), "caller"), (("peer",), "caller"),
                 (("caller",), "caller"), (("peer", "later"), ""))
        for sessions, owner in cases:
            with self.subTest(sessions=sessions, owner=owner):
                for offset, session in enumerate(sessions):
                    _ = build_hold.start_hold(
                        self.holders, build_hold.HolderIdentity(session, session),
                        f"{session} checks", build_hold.NoReleaseEta(), NOW + timedelta(seconds=offset))
                others = tuple(session for session in sessions if session != owner)
                try:
                    with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": owner}):
                        for caller in ("", "verify", "lint"):
                            with self.subTest(command="check-local", caller=caller):
                                output, errors = io.StringIO(), io.StringIO()
                                with redirect_stdout(output), redirect_stderr(errors):
                                    status = build_targets.command_check_local(caller)
                                if others:
                                    line = "natedev is held by peer for peer checks"
                                    expected = (f"{line}; launch after the release.\n" if not caller else
                                                f"{'verify.sh' if caller == 'verify' else 'lint'}: {line}.\n")
                                    self.assertEqual((status, output.getvalue(), errors.getvalue()),
                                                     (10, expected, "") if not caller else (10, "", expected))
                                else:
                                    self.assertEqual((status, output.getvalue(), errors.getvalue()), (0, "", ""))

                        def other_releases(_seconds: float) -> None:
                            self.sleeps += 1
                            for session in others:
                                build_hold.holder_path(self.holders, session).unlink()

                        with self.subTest(command="wait-local"), \
                             mock.patch.object(build_targets, "wait_sleep", side_effect=other_releases), \
                             mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as send:
                            result = self.wait(session=claim_state.CALLING_SESSION)
                            self.assertEqual(result, (
                                0, "", "verify.sh: natedev is held by peer for peer checks; waiting "
                                + "(tests that can run on the Mac keep running there).\n"
                                + ("verify.sh: build has no session; waits on peer hold for peer checks.\n" if not owner else ""),
                            ) if others else (0, "", ""))
                            self.assertEqual(self.sleeps, int(bool(others)))
                            if others and not owner:
                                send.assert_called_once_with(session_send.send_argv(
                                    "--to", "session:peer", "--text",
                                    "verify.sh: build has no session; waits on peer hold for peer checks.",
                                    urgent=False),
                                    capture_output=True, text=True, errors="replace", timeout=30)
                            else:
                                send.assert_not_called()
                finally:
                    for session in sessions:
                        build_hold.holder_path(self.holders, session).unlink(missing_ok=True)
                    self.sleeps = 0

    def test_hold_under_a_name_refuses_every_launching_session(self) -> None:
        self.begin_hold()
        for session_id in ("holder-session", "other-session", ""):
            with self.subTest(session_id=session_id):
                self.assertEqual(self.check_launch(session_id), (
                    10, "natedev is held by hana for render checks; launch after the release.\n", "",
                ))

    def verify_calls(self, session_id: str) -> tuple[int, int, int]:
        """register-local, check-local and wait-local, in verify.sh's order, as `session_id`."""
        with mock.patch.dict(os.environ, {"HOME": str(self.root), "CLAUDE_CODE_SESSION_ID": session_id}), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return (build_targets.command_register_local("call-a", pid=12345),
                    build_targets.command_check_local("verify"),
                    build_targets.command_wait_local("call-a", pid=12345))

    def test_holder_session_verify_passes_its_own_hold_without_queueing(self) -> None:
        _ = build_hold.start_hold(self.holders, build_hold.HolderIdentity("holder-session", "hana"),
                                  "render checks", build_hold.NoReleaseEta(), NOW)
        with mock.patch.object(build_targets, "wait_sleep", side_effect=AssertionError("The holder must not wait")), \
             mock.patch.object(build_hold, "register_wait", wraps=build_hold.register_wait) as register:
            self.assertEqual(self.verify_calls("holder-session"), (0, 0, 0))
        register.assert_not_called()
        self.assertFalse((self.root / "registration").exists())
        self.assertEqual([path.name for path in self.holders.iterdir()], ["holder-session"])

    def test_holder_session_verify_waits_while_another_hold_is_in_force(self) -> None:
        _ = build_hold.start_hold(self.holders, build_hold.HolderIdentity("holder-session", "hana"),
                                  "render checks", build_hold.NoReleaseEta(), NOW)
        _ = build_hold.start_hold(self.holders, build_hold.HolderIdentity("other-session", "research"),
                                  "timing", build_hold.NoReleaseEta(), NOW + timedelta(seconds=1))

        def other_releases(_seconds: float) -> None:
            self.sleeps += 1
            build_hold.holder_path(self.holders, "other-session").unlink()

        with mock.patch.object(build_targets, "wait_sleep", side_effect=other_releases):
            self.assertEqual(self.verify_calls("holder-session"), (10, 10, 0))
        self.assertEqual(self.sleeps, 1)
        self.assertFalse((self.root / "registration").exists())
        build_hold.holder_path(self.holders, "holder-session").unlink()

        cases = (
            ("missing-run", True, False, "stale-session", 0, "", "", 30),
            ("resolved-run", True, True, "stale-session", 0, "", "", 30),
            ("no-session", False, False, "", 0, "", "", 30),
            ("refused-send", True, False, "stale-session", 2, "REFUSED: session cannot take messages", "", 30),
            ("send-timeout", True, False, "stale-session", 2, "", "import time; time.sleep(1)", 0.05),
            ("invalid-bytes", True, False, "stale-session", 2, "\ufffd", "import os; os.write(2, bytes([255]))", 30),
            ("unreadable-timeout", True, False, "stale-session", 2, "", "", 30),
        )
        for label, named, resolved, shell_session, send_status, send_error, program, timeout in cases:
            with self.subTest(case=label), isolated_staff_file(self.root / "staff.json", {}):
                self.sleeps = 0
                run = self.root / label
                configuration = self.root / ".claude/config"
                _ = write_config_fixture(configuration / "build_targets.conf",
                                         f"# range: 0.01..300\nhold_sender_timeout_seconds={timeout}\n")
                if label == "unreadable-timeout":
                    _ = (configuration / "build_targets.conf").write_text(
                        "targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n"
                        + "# whole: 1..2147483647\nstall_timeout_seconds=120\n")
                sender = [sys.executable, "-c", (program or f"import sys; sys.stderr.write({send_error!r})")
                          + f"; raise SystemExit({send_status})"]
                sender_arguments = mock.Mock(return_value=sender)
                if resolved:
                    row = fixture_member("showrunner", name="run-owner", runtime_id=fixture_runtime_id("run-owner"))
                    _ = staff.set_run(row.id, staff.OpenRun(run))
                self.begin_hold()

                def release_after_two_polls(_seconds: float) -> None:
                    self.sleeps += 1
                    if self.sleeps == 2:
                        build_hold.holder_path(self.holders, "hana").unlink()

                with mock.patch.dict(os.environ, {
                    "UNIT_RUN_DIR": str(run) if named else "",
                    "CLAUDE_CODE_SESSION_ID": shell_session,
                    "CONF_DIR": str(configuration),
                }), mock.patch.object(build_targets, "wait_sleep", side_effect=release_after_two_polls), \
                     (mock.patch.object(session_send, "send_argv", sender_arguments)
                      if program or label == "unreadable-timeout" else nullcontext()), \
                     mock.patch.object(subprocess, "Popen", REAL_SUBPROCESS_POPEN), \
                     mock.patch.object(subprocess, "run", side_effect=REAL_SUBPROCESS_RUN if program else None,
                                       return_value=subprocess.CompletedProcess([], send_status, "", send_error)) as send:
                    code, output, errors = self.wait(session=claim_state.CALLING_SESSION)
                self.assertEqual((code, output, self.sleeps), (0, "", 2))
                announcement = ("verify.sh: natedev is held by hana for render checks; waiting "
                                + "(tests that can run on the Mac keep running there).\n")
                if resolved:
                    self.assertEqual(errors, announcement)
                    send.assert_not_called()
                else:
                    missing = f"no run pointer ({run})" if named else "no session"
                    line = f"verify.sh: build has {missing}; waits on hana hold for render checks."
                    failure = (f"verify.sh: could not tell hana: stderr: {send_error}\n" if send_status else "")
                    if label == "send-timeout":
                        failure = f"verify.sh: could not tell hana: send timed out after {timeout:g} seconds\n"
                    if label == "unreadable-timeout":
                        self.assertIn(announcement + line + "\nverify.sh: could not tell hana: ", errors)
                        self.assertIn("hold_sender_timeout_seconds", errors)
                        sender_arguments.assert_not_called()
                    else:
                        self.assertEqual(errors, announcement + line + "\n" + failure)
                    self.assertEqual(errors.count(line), 1)
                    if label != "unreadable-timeout":
                        send.assert_called_once_with(sender if program else session_send.send_argv(
                            "--to", "session:hana", "--text", line, urgent=False),
                                                     capture_output=True, text=True, errors="replace", timeout=timeout)


    def test_register_local_is_nonblocking_repeatable_and_uses_given_pid(self) -> None:
        self.begin_hold()
        with mock.patch.object(build_targets, "wait_sleep", side_effect=AssertionError("Registration must return")):
            for _ in range(2):
                self.assertEqual(build_targets.command_register_local("call-a", pid=12345), 10)
        cycle = build_hold.read_cycle()
        assert not isinstance(cycle, build_hold.NoCycle)
        self.assertEqual(cycle["entries"], [])
        self.assertFalse((self.root / "registration").exists())

    def test_register_local_free_and_unreadable_states_do_not_create_registration(self) -> None:
        self.assertEqual(build_targets.command_register_local("call-a", pid=12345), 0)
        self.assertFalse((self.root / "registration").exists())
        with mock.patch.object(build_targets, "target_state", return_value=targets.StateUnreadable("permission denied")), \
             redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(build_targets.command_register_local("call-a", pid=12345), 12)
        self.assertIn("permission denied", errors.getvalue())
        self.assertFalse((self.root / "registration").exists())

    def test_nonblocking_registration_keeps_holder_and_two_hour_diagnostic(self) -> None:
        self.begin_hold()
        with mock.patch.object(build_targets, "wait_clock", return_value=NOW + timedelta(hours=2)), \
             redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(build_targets.command_register_local("call-a", pid=12345), 10)
        self.assertEqual(errors.getvalue(), "verify.sh: natedev is held by hana for render checks.\n"
                         + "verify.sh: natedev has been held for 2 h by hana; ask them.\n")

    def test_register_local_rejects_nonpositive_pid_before_reading_state(self) -> None:
        for pid in ("0", "-1"):
            with self.subTest(pid=pid), \
                 mock.patch.object(sys, "argv", ["build_targets.py", "register-local", "--call-id", "call-a", "--pid", pid]), \
                 mock.patch.object(build_targets, "target_state", side_effect=AssertionError("Invalid arguments must not read state")), \
                 redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit) as refused:
                _ = build_targets.main()
            self.assertEqual(refused.exception.code, 2)
            self.assertIn("argument --pid:", errors.getvalue())
            self.assertIn("positive", errors.getvalue())
        self.assertFalse((self.root / "registration").exists())



class RecordedStepKindTests(unittest.TestCase):
    def test_queue_step_names_map_to_offload_kinds(self) -> None:
        cases = (("nextest", "test"), ("clippy", "lint"), ("mend", "lint"), ("check", "check"), ("doc", "doc"),
                 ("build", "build"))
        for step, kind in cases:
            with self.subTest(step=step):
                self.assertEqual(build_targets.recorded_step_kind(step), kind)
        for step in ("fmt", "taplo", "sweep", "test", "mend-check"):
            with self.subTest(step=step):
                self.assertEqual(build_targets.recorded_step_kind(step), build_targets.KindNotOffloaded())

    def test_step_policy_passes_the_snapshot_backoff_to_each_remote_kind(self) -> None:
        target = targets.SshTarget("mac", "macos", Path("/fixture/mac.conf"))
        unreadable = eligibility.UnreadableBackoff("bad")
        with mock.patch.object(eligibility, "read_target_settings"), \
             mock.patch.object(eligibility, "mac_step_eligibility", return_value=eligibility.KnownRepository("hana")) as checks:
            result = build_targets.step_policy(target, Path("/fixture/hana"), "hana", "final", backoff=unreadable)
        self.assertEqual(result, eligibility.KnownRepository("hana"))
        self.assertEqual([call.kwargs["kind"] for call in checks.call_args_list], ["check", "test"])
        self.assertTrue(all(call.kwargs["backoff"] is unreadable for call in checks.call_args_list))
        with mock.patch.object(eligibility, "read_target_settings"), \
             mock.patch.object(eligibility, "mac_step_eligibility", return_value=eligibility.IneligibleMacStep("state")):
            self.assertEqual(build_targets.step_policy(target, Path("/fixture/hana"), "hana", "check", backoff=unreadable),
                             targets.ExcludedTarget(target, "state"))

if __name__ == "__main__":
    _ = unittest.main()
