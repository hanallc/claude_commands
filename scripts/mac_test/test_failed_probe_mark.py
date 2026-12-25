"""Check failed probes, repository declines and recovery with private targets."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import time
import threading
from typing import cast, override
import unittest
from unittest import mock

from scripts.mac_test import command_capture
from scripts.lib.helper_tree_test_support import COPY_HELPERS, copy_helpers, verify_test_environment

from scripts.build_hold.owning_session import NoOwningSession
from scripts.build_queue import admission_protocol as wire, admission_service as service
from scripts.build_queue.admission_test_support import caller_admission
from scripts.build_targets import build_targets, target_config, targets
from scripts.direct.verify_lint_scope_test_support import VerifyLintScopeFixture
from scripts.direct.verify_mac_offload_test_support import FIXED_FOLDER_HOLDER
from scripts.lib import build_folders
from scripts.lib.process_group import open_descendant_pidfd
from scripts.lib.socket_test_support import shared_socket_directory
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, write_config_fixture, write_private_build_roots
from scripts.mac_test import eligibility, mac_test, offload, claim_state
from scripts.mac_test.offload_test_support import OffloadCommandFixture

VERIFY = Path(__file__).resolve().parents[1] / "direct/verify.sh"


class FailedProbeTests(OffloadCommandFixture):
    box_settings: Path = Path()

    @override
    def setUp(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, verify_test_environment(), clear=True)))
        super().setUp()
        self.box_settings = self.root / "box.conf"
        _ = write_config_fixture(self.box_settings,
            "host=fake-box\nlinux_only.hana=\n"
            + "shell_timeout_s=2\nparity.rustc=fixture\nparity.nextest=fixture\n"
            + "parity.mend=fixture\nparity.scripts_commit=fixture\n", template="mac_test")
        _ = write_config_fixture(self.root / "build_targets.conf",
            "targets=mac,natedev,box\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
            + "kind.natedev=local\nplatform.natedev=linux\nkind.box=ssh\nplatform.box=macos\nsettings.box=box.conf\n"
            + "enabled.box=on\nlanes.box.hana=1\nlanes.box.other=1\n"
            + UNREACHABLE_WAIT_FIXTURE)
        self.environment.update({name: "" for name in (
            "UNIT_RUN_DIR", "UNIT_SESSION_DIR", "UNIT_TEAM_ROLE", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID")})
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, self.environment)))

    @property
    def identity(self) -> eligibility.KnownRepository:
        identity = eligibility.repository_identity(self.repository)
        if not isinstance(identity, eligibility.KnownRepository):
            self.fail(f"The fixture repository has no identity: {self.repository}")
        return identity

    def probe(self, target: str = "box") -> offload.ProbeResult:
        self.sync_fixture()
        config = eligibility.read_config(self.config_path if target == "mac" else self.box_settings)
        return offload.probe_mac(offload.ProcessController(), config, self.identity, target)

    def healthy(self) -> None:
        # Recovery starts after the configured failure backoff expires.
        for target in ("mac", "box"):
            offload.write_backoff(time.time() - 1, target)
        self.fixture["probe_status"] = 0
        self.fixture["probe_lines"] = ["free_gib=120", "host=fixture", "rc=0",
                                       "nextest=fixture", "mend=fixture", "scripts_commit=fixture"]
        self.sync_fixture()

    def free(self, target: str = "box", repository: Path | None = None) -> str:
        args = mac_test.CliArguments()
        args.target = target
        args.repo_root = str(self.repository if repository is None else repository)
        args.settings = str(self.config_path if target == "mac" else self.box_settings)
        output = io.StringIO()
        with redirect_stdout(output):
            status = mac_test.command_free_now(args, mac_test.state_paths(target))
        answer = output.getvalue().strip()
        self.assertEqual(status, 0 if answer == "free" else 1)
        return answer

    def reserve(self, *, new_step: bool = False) -> int:
        args = build_targets.CliArguments()
        args.kind, args.repo_root, args.package = "test", str(self.repository), "hana"
        args.target, args.pid = "box", os.getpid()
        args.new_step = new_step
        args.reservation_file = str(self.root / "reservation")
        return build_targets.command_reserve(args)

    def release_reservation(self) -> int:
        claim, = mac_test.read_claims(mac_test.state_paths("box"))
        return build_targets.command_release_wait(os.getpid(),
            identity=claim_state.claim_identity(claim.record), session=NoOwningSession())

    def test_two_mac_eligibility_reads_share_the_failure_backoff(self) -> None:
        target = target_config.configured_ssh_target("mac")
        for failure in (command_capture.COMMAND_COULD_NOT_START, command_capture.COMMAND_TIMED_OUT,
                        offload.CommandOutput(255, "", "private connection refused")):
            with self.subTest(failure=type(failure).__name__):
                eligibility.backoff_path("mac").unlink(missing_ok=True)
                (eligibility.state_directory("mac") / "failed_probe").unlink(missing_ok=True)
                with mock.patch.object(offload.ProcessController, "capture", return_value=failure) as capture, \
                     redirect_stderr(io.StringIO()):
                    first = build_targets.mac_target_eligibility(target, self.repository, "hana", "test",
                        targets.ANY_ELIGIBLE_TARGET, session=NoOwningSession())
                    second = build_targets.mac_target_eligibility(target, self.repository, "hana", "test",
                        targets.ANY_ELIGIBLE_TARGET, session=NoOwningSession())
                self.assertIsInstance(first, targets.ExcludedTarget)
                self.assertIsInstance(second, targets.ExcludedTarget)
                self.assertEqual(capture.call_count, 1)
                self.assertIsInstance(eligibility.read_backoff(time.time(), "mac"), eligibility.ActiveBackoff)
                self.assertIsInstance(eligibility.read_failed_probe(eligibility.state_directory(), time.time()),
                                      eligibility.FailedProbe)

    def test_probe_logs_only_failure_and_recovery_transitions(self) -> None:
        config = eligibility.read_config(self.config_path)
        errors = io.StringIO()
        with mock.patch.object(offload.ProcessController, "capture", return_value=command_capture.COMMAND_COULD_NOT_START) as capture, \
             redirect_stderr(errors):
            for _ in range(3):
                self.assertIsInstance(offload.probe_mac(offload.ProcessController(), config, self.identity),
                                      offload.UnavailableProbe)
            self.assertEqual(capture.call_count, 3)
            self.assertEqual(len(errors.getvalue().splitlines()), 1)
            capture.return_value = offload.CommandOutput(0, "free_gib=120\nhost=fixture\nrc=0\n", "")
            self.assertIsInstance(offload.probe_mac(offload.ProcessController(), config, self.identity),
                                  offload.ProbeSnapshot)
        lines = errors.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("could not start", lines[0])
        self.assertIn("reachable again", lines[1])
        self.assertIsInstance(eligibility.read_failed_probe(eligibility.state_directory(), time.time()),
                              eligibility.NoFailedProbe)
        self.assertIsInstance(eligibility.read_backoff(time.time(), "mac"), eligibility.NoBackoff)

    def test_version_decline_stays_repository_specific_after_backoff_expires(self) -> None:
        self.healthy()
        offload.write_version_decline("box", self.identity.name)
        self.assertIsInstance(eligibility.read_backoff(time.time(), "box"), eligibility.NoBackoff)
        self.assertEqual(self.free(), "bad")
        offload.write_backoff(time.time() - 1, "box")
        self.assertEqual(self.free(), "bad")
        other = self.root / "other"
        _ = subprocess.run(["git", "init", "-q", str(other)], check=True, capture_output=True)
        self.assertEqual(self.free(repository=other), "free")
        self.healthy()
        self.assertIsInstance(self.probe(), offload.ProbeSnapshot)
        self.assertEqual(self.free(), "bad", "A target probe must keep a repository decline")

    def test_failed_probe_blocks_all_repositories_only_until_its_deadline(self) -> None:
        self.fixture["probe_status"] = 255
        with redirect_stderr(io.StringIO()):
            self.assertIsInstance(self.probe(), offload.UnavailableProbe)
        offload.write_backoff(time.time() - 1, "box")
        other = self.root / "other"
        _ = subprocess.run(["git", "init", "-q", str(other)], check=True, capture_output=True)
        self.assertEqual(self.free(), "bad")
        self.assertEqual(self.free(repository=other), "bad")
        failure = eligibility.read_failed_probe(eligibility.state_directory("box"), time.time())
        assert isinstance(failure, eligibility.FailedProbe), failure
        with mock.patch.object(time, "time", return_value=failure.until):
            self.assertEqual(self.free(), "free")
            self.assertEqual(self.free(repository=other), "free")
        self.healthy()
        self.assertIsInstance(self.probe(), offload.ProbeSnapshot)
        self.assertEqual(self.free(), "free")
        self.assertEqual(self.free(repository=other), "free")

    def test_waiting_reservation_refuses_bad_but_new_step_reaches_the_claim(self) -> None:
        self.fixture["probe_status"] = 255
        with redirect_stderr(io.StringIO()):
            self.assertIsInstance(self.probe(), offload.UnavailableProbe)
        self.healthy()
        before = len(self.events())
        self.assertEqual(self.reserve(), 1)
        self.assertEqual(len(self.events()), before)
        self.assertEqual(self.reserve(new_step=True), 0)
        claim = next(claim for claim in mac_test.read_claims(mac_test.state_paths("box"))
                     if claim.record["pid"] == os.getpid())
        self.assertEqual(claim.record["what"], "nextest hana")
        self.assertEqual((self.root / "reservation").read_text(), f"box\t{self.box_settings}\n")
        self.assertGreater(len(self.events()), before)
        self.assertEqual(self.release_reservation(), 0)

    def run_reserve_cli(self, *, new_step: bool) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, str(Path(build_targets.__file__)), "reserve", "--target", "box",
                   "--repo-root", str(self.repository), "--package", "hana", "--kind", "test",
                   "--pid", str(os.getpid()), "--reservation-file", str(self.root / "ssh-reservation")]
        if new_step:
            command.append("--new-step")
        return subprocess.run(command, capture_output=True, text=True, check=False, env=self.environment)

    def test_retry_refuses_a_failed_target_without_a_new_probe(self) -> None:
        self.fixture["probe_status"] = 255
        with redirect_stderr(io.StringIO()):
            self.assertIsInstance(self.probe(), offload.UnavailableProbe)
        self.healthy()
        before = self.events_for("ssh")
        result = self.run_reserve_cli(new_step=False)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.events_for("ssh"), before)
        self.assertEqual(self.free(), "bad")
        self.assertEqual(mac_test.read_claims(mac_test.state_paths("box")), ())

    def test_new_step_reserve_command_reaches_a_bad_target(self) -> None:
        self.fixture["probe_status"] = 255
        with redirect_stderr(io.StringIO()):
            self.assertIsInstance(self.probe(), offload.UnavailableProbe)
        self.healthy()
        before = self.events_for("ssh")
        result = self.run_reserve_cli(new_step=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        probes = self.events_for("ssh")[len(before):]
        self.assertEqual(len(probes), 1, probes)
        self.assertEqual(probes[0]["args"][-1], "true")
        self.assertFalse(probes[0]["claimed"], "the probe must precede the claim")
        self.assertEqual((self.root / "ssh-reservation").read_text(), f"box\t{self.box_settings}\n")
        self.assertEqual(self.release_reservation(), 0)

    def test_bad_mark_preserves_busy_blocked_and_off_precedence(self) -> None:
        self.fixture["probe_status"] = 255
        with redirect_stderr(io.StringIO()):
            self.assertIsInstance(self.probe(), offload.UnavailableProbe)
        self.healthy()
        self.assertEqual(self.reserve(new_step=True), 0)
        self.assertEqual(self.free(), "busy")
        self.assertEqual(self.release_reservation(), 0)
        paths = mac_test.state_paths("box")
        _ = paths.block.write_text(json.dumps({"version": 2, "holder": "fixture", "for": "test",
            "since": "2026-01-01T00:00:00+00:00", "expires": "2099-01-01T00:00:00+00:00",
            "session": None, "showrunner": None,
            "state": "active", "ci": "not_configured", "free_message": {"kind": "not_needed"}}))
        self.assertEqual(self.free(), "blocked")
        _ = write_config_fixture(self.root / "build_targets.conf", "enabled.box=off\n")
        self.assertEqual(self.free(), "off")

    def test_reach_error_prints_only_the_last_nonempty_stderr_line(self) -> None:
        self.fixture["probe_status"] = 1
        self.fixture["probe_error"] = "Traceback (most recent call last):\n  broken call\nValueError: fixture failed\n\n"
        output = io.StringIO()
        with redirect_stderr(output):
            self.assertIsInstance(self.probe("mac"), offload.UnavailableProbe)
        self.assertEqual(output.getvalue().splitlines(),
                         ["mac_test: could not reach the Mac: ValueError: fixture failed"])
        offload.write_backoff(time.time() - 1, "mac")
        self.assertEqual(self.free("mac"), "bad")


    def test_failed_mark_precedes_status_on_both_macs_then_clears(self) -> None:
        self.fixture["probe_status"] = 255
        for name in ("mac", "box"):
            with redirect_stderr(io.StringIO()):
                self.assertIsInstance(self.probe(name), offload.UnavailableProbe)
        box = target_config.configured_ssh_target("box")
        self.assertIsInstance(targets.target_state(box), targets.Unreachable)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(mac_test.command_target_status(mac_test.state_paths("mac")), 0)
        self.assertEqual(output.getvalue(), "unreachable: failed probe\n")
        self.healthy()
        for name in ("mac", "box"):
            self.assertIsInstance(self.probe(name), offload.ProbeSnapshot)
        self.assertIsInstance(targets.target_state(target_config.configured_ssh_target("box")), targets.Free)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(mac_test.command_target_status(mac_test.state_paths("mac")), 0)
        self.assertEqual(output.getvalue(), "free\n")

    def install_script_copy_tools(self) -> None:
        holder = self.stub_directory / "fixed-folder-holder"
        source = holder.read_text()
        self.assertIn("lambda: machine", source)
        _ = holder.write_text(source.replace("lambda: machine", 'lambda: "mac"'))
        stub = self.bin_directory / "command-stub"
        source = stub.read_text().replace('command=${0##*/}',
            'command=${0##*/}\n'
            + 'if [[ $command == rsync ]]; then printf "start %s\\n" "$EPOCHREALTIME" >> "$root/probe-timing"; fi')
        source = source.replace("printf 'started\\n' > \"$root/probe-started\"",
            'if [[ ${!#} == *".build-target-script-commit"* && ${!#} == printf* ]]; then\n'
            + '    printf fixture > "$root/remote-stamp"\nfi\n'
            + "printf 'started\\n' > \"$root/probe-started\"")
        source = source.replace("for line in \"${probe_lines[@]}\"; do printf '%s\\n' \"$line\"; done",
            'for line in "${probe_lines[@]}"; do\n'
            + '    if [[ $line == scripts_commit=fixture ]]; then line="scripts_commit=$(cat "$root/remote-stamp")"; fi\n'
            + "    printf '%s\\n' \"$line\"\ndone")
        receiver = self.stub_directory / "receive-tree.py"
        self.write_executable(receiver,
            'import shlex, subprocess, sys\nfrom pathlib import Path\n'
            + 'source = Path(sys.argv[1])\n'
            + 'destination = Path.home() / shlex.split(sys.argv[2].split(":", 1)[1])[0]\n'
            + 'destination.mkdir(parents=True, exist_ok=True)\n'
            # The real copy excludes /.git, and the fixture's Git objects are read-only.
            + 'for entry in source.iterdir():\n'
            + '    if entry.name != ".git":\n'
            + '        subprocess.run(["cp", "-a", str(entry), str(destination)], check=True)\n')
        source = source.replace('    exit "$rsync_status"',
            '    if [[ " $* " != *" --files-from="* ]]; then\n'
            + f'        {shlex.quote(sys.executable)} {shlex.quote(str(receiver))} "${{@: -2:1}}" "${{!#}}" || exit $?\n'
            + '    fi\n    exit "$rsync_status"')
        os.environ["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "lib/python_startup")
        self.environment["PYTHONPATH"] = os.environ["PYTHONPATH"]
        source = source.replace('exit "$probe_status"',
            'printf "end %s\\n" "$EPOCHREALTIME" >> "$root/probe-timing"\nexit "$probe_status"')
        _ = stub.write_text(source)
        real_git = subprocess.run(["bash", "-c", "command -v git"], capture_output=True,
                                  text=True, check=True).stdout.strip()
        self.write_executable(self.bin_directory / "git",
            'import os, sys\nfrom pathlib import Path\nargs=sys.argv[1:]\n'
            + 'if "ls-files" in args and "scripts" in args and "config" in args:\n print("scripts/mac_test/linux_runner.py", end="\\0")\n'
            + 'elif "rev-parse" in args and args[-1] == "HEAD":\n print("fixture")\n'
            + 'elif "diff" in args:\n pass\n'
            + f'else:\n os.execv({real_git!r}, [{real_git!r}, *args])\n')

    def test_new_step_copies_the_tree_and_deduplicates_the_probe(self) -> None:
        self.fixture["probe_status"] = 255
        with redirect_stderr(io.StringIO()):
            self.assertIsInstance(self.probe(), offload.UnavailableProbe)
        offload.write_version_decline("box", "hana")
        decline = eligibility.linux_version_decline_path("box", "hana").read_text()
        self.healthy()
        self.fixture["hold_probe"] = True
        self.sync_fixture()
        self.install_script_copy_tools()
        _ = (self.stub_directory / "remote-stamp").write_text("old")
        checkout = build_folders.check_fixed_repository_placement(self.identity.policy_name, machine="mac")
        checkout.mkdir(parents=True)
        stale_source = checkout / "stale-source"
        _ = stale_source.write_text("old repository tree")
        _ = (self.repository / "stale-source").write_text("current repository tree")
        target = target_config.configured_ssh_target("box")
        started = time.monotonic()
        result = build_targets.ssh_target_eligibility(target, self.repository, "hana", "test",
                                                     targets.LocalRequired("local step"), new_step=True)
        self.assertIsInstance(result, targets.ExcludedTarget)
        # The worker holds the probe gate. The eligibility answer must return first.
        with (eligibility.state_directory("box") / "recovery-probe.lock").open("a") as lock:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = build_targets.ssh_target_eligibility(target, self.repository, "hana", "test",
                                                     targets.ANY_ELIGIBLE_TARGET, new_step=True)
        self.assertIsInstance(result, targets.EligibleTarget)
        descriptor = os.open(self.stub_directory / "continue-probe", os.O_WRONLY)
        try:
            _ = os.write(descriptor, b"continue\ncontinue\ncontinue\n")
        finally:
            os.close(descriptor)
        with (eligibility.state_directory("box") / "recovery-probe.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        elapsed = time.monotonic() - started
        self.assertIsInstance(eligibility.read_failed_probe(eligibility.state_directory("box"), time.time()),
                              eligibility.NoFailedProbe)
        self.assertEqual(eligibility.linux_version_decline_path("box", "hana").read_text(), decline)
        self.assertEqual(stale_source.read_text(), "current repository tree")
        copies = [event for event in self.events() if event["command"] == "rsync"]
        self.assertEqual(len(copies), 2)
        self.assertTrue(any(word.startswith("--files-from=") for word in copies[0]["args"]))
        self.assertIn("--delete", copies[1]["args"])
        self.assertEqual(mac_test.read_claims(mac_test.state_paths("box")), ())
        timing = [line.split() for line in (self.stub_directory / "probe-timing").read_text().splitlines()]
        copy_started = next(float(words[1]) for words in timing if words[0] == "start")
        probe_ended = float(timing[-1][1])
        print(f"RECOVERY script copy plus probe: {probe_ended - copy_started:.6f} s; worker total: {elapsed:.6f} s")

    def test_new_pinned_step_reserves_before_recovery_can_take_its_claim(self) -> None:
        self.healthy()
        self.fixture["probe_status"] = 255
        with redirect_stderr(io.StringIO()):
            self.assertIsInstance(self.probe(), offload.UnavailableProbe)
        self.assertEqual(self.free(), "bad")
        self.healthy()
        self.fixture["hold_probe"] = True
        self.sync_fixture()
        self.install_script_copy_tools()
        ready = self.stub_directory / "claim-ready"
        os.mkfifo(ready)
        stub = self.bin_directory / "command-stub"
        source = stub.read_text().replace('printf \'started\\n\' > "$root/probe-started"',
            'if [[ ${!#} == true ]]; then exit 0; fi\n'
            + 'printf \'started\\n\' > "$root/probe-started"')
        source = source.replace('if (( hold_probe )); then await_release continue-probe; fi',
            'if (( hold_probe )); then\n'
            + '    if [[ ! -f "$root/claim-ready-sent" ]]; then\n'
            + '        printf sent > "$root/claim-ready-sent"\n'
            + '        printf "ready\\n" > "$root/claim-ready"\n    fi\n'
            + '    await_release continue-probe\nfi')
        _ = stub.write_text(source)
        start_recovery = build_targets.start_probe_recovery
        recovery_started = False

        def observe_recovery(target: target_config.SshTarget, repo_root: Path,
                             package: str, kind: build_targets.StepKind) -> None:
            nonlocal recovery_started
            recovery_started = True
            start_recovery(target, repo_root, package, kind)
            # Force the old ordering: the probe owns the claim before eligibility returns.
            with ready.open() as signal:
                self.assertEqual(signal.readline(), "ready\n")

        args = build_targets.CliArguments()
        args.target, args.kind, args.repo_root, args.package = "box", "test", str(self.repository), "hana"
        args.pid, args.new_step = os.getpid(), True
        args.reservation_file = str(self.root / "pinned-reservation")
        output = io.StringIO()
        try:
            with mock.patch.object(build_targets, "start_probe_recovery", new=observe_recovery), redirect_stdout(output):
                self.assertEqual(build_targets.command_pinned_eligible(args, targets.ANY_ELIGIBLE_TARGET), 0)
            self.assertEqual(mac_test.read_claims(mac_test.state_paths("box")), ())
            self.assertEqual(build_targets.command_reserve(args), 0)
            self.assertIn(f"box\teligible\t-\t{self.box_settings}\tmacos\n", output.getvalue())
            claim, = mac_test.read_claims(mac_test.state_paths("box"))
            self.assertEqual(claim.record["pid"], os.getpid())
            self.assertEqual(Path(args.reservation_file).read_text(), f"box\t{self.box_settings}\n")
        finally:
            if recovery_started:
                with (self.stub_directory / "continue-probe").open("w") as release:
                    _ = release.write("continue\ncontinue\ncontinue\n")
                with (eligibility.state_directory("box") / "recovery-probe.lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.release_reservation(), 0)

    def test_pinned_eligibility_repeated_in_a_wait_starts_no_recovery(self) -> None:
        self.fixture["probe_status"] = 255
        with redirect_stderr(io.StringIO()):
            self.assertIsInstance(self.probe(), offload.UnavailableProbe)
        self.healthy()
        self.install_script_copy_tools()
        args = build_targets.CliArguments()
        args.target, args.kind, args.repo_root, args.package = "box", "test", str(self.repository), "hana"
        self.clear_events()
        for attempt in range(2):
            with self.subTest(attempt=attempt), redirect_stdout(io.StringIO()):
                self.assertEqual(build_targets.command_pinned_eligible(args, targets.ANY_ELIGIBLE_TARGET), 0)
        with (eligibility.state_directory("box") / "recovery-probe.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        self.assertEqual(self.events(), [])
        self.assertEqual(self.free(), "bad")

    def test_mac_version_decline_clears_when_the_next_run_matches(self) -> None:
        offload.write_version_decline("mac", self.identity.name)
        self.assertEqual(self.free("mac"), "bad")
        self.fixture["run_lines"] = [{"stream": "stdout", "text": "mac version mismatch: nextest differs"}]
        self.fixture["run_status_reported"] = False
        self.fixture["run_ssh_status"] = 1
        self.sync_fixture()
        result = self.command()
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertEqual(self.free("mac"), "bad")
        self.assertIsInstance(eligibility.read_backoff(time.time()), eligibility.NoBackoff)

        self.fixture["run_lines"] = []
        self.fixture["run_status_reported"] = True
        self.fixture["run_ssh_status"] = 0
        self.sync_fixture()
        passed = self.command()
        self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
        self.assertEqual(self.free("mac"), "free")

    def test_busy_target_skips_recovery_and_keeps_the_mark(self) -> None:
        self.fixture["probe_status"] = 255
        with redirect_stderr(io.StringIO()):
            self.assertIsInstance(self.probe(), offload.UnavailableProbe)
        self.healthy()
        self.assertEqual(self.reserve(new_step=True), 0)
        count = len(self.events())
        self.assertEqual(self.free(), "busy")
        target = target_config.configured_ssh_target("box")
        build_targets.start_probe_recovery(target, self.repository, "hana", "test")
        with (eligibility.state_directory("box") / "recovery-probe.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        self.assertEqual(len(self.events()), count)
        self.assertIsInstance(eligibility.read_failed_probe(eligibility.state_directory("box"), time.time()),
                              eligibility.FailedProbe)
        self.assertEqual(self.release_reservation(), 0)

    def install_probe_gate(self) -> Path:
        ready = self.stub_directory / "recovery-ready"
        os.mkfifo(ready)
        stub = self.bin_directory / "command-stub"
        source = stub.read_text().replace('if (( hold_probe )); then await_release continue-probe; fi', r'''
if (( hold_probe )) && [[ ${!#} != true && ${!#} != printf* ]]; then
    if mkdir "$root/probe-gated" 2>/dev/null; then
        printf 'ready\n' > "$root/recovery-ready"
        await_release continue-probe
    fi
fi
''')
        _ = stub.write_text(source)
        self.fixture["hold_probe"] = True
        self.sync_fixture()
        return ready

    def finish_recovery(self, target: str = "box") -> None:
        with (self.stub_directory / "continue-probe").open("w") as release:
            _ = release.write("continue\n")
        with (eligibility.state_directory(target) / "recovery-probe.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)

    def test_mac_eligibility_uses_its_first_capacity_answer_during_recovery(self) -> None:
        self.fixture["probe_status"] = 255
        with redirect_stderr(io.StringIO()):
            self.assertIsInstance(self.probe("mac"), offload.UnavailableProbe)
        self.healthy()
        self.config.update({f"parity.{name}": "fixture" for name in ("rustc", "nextest", "mend", "scripts_commit")})
        self.sync_config()
        self.install_script_copy_tools()
        ready = self.install_probe_gate()
        start_recovery = build_targets.start_probe_recovery

        def claim_before_return(target: target_config.SshTarget, repo_root: Path,
                                package: str, kind: build_targets.StepKind) -> None:
            start_recovery(target, repo_root, package, kind)
            with ready.open() as signal:
                self.assertEqual(signal.readline(), "ready\n")

        self.clear_events()
        try:
            with mock.patch.object(build_targets, "start_probe_recovery", new=claim_before_return):
                result = build_targets.ssh_target_eligibility(target_config.configured_ssh_target("mac"),
                    self.repository, "hana", "test", targets.ANY_ELIGIBLE_TARGET, new_step=True)
            self.assertIsInstance(result, targets.EligibleTarget)
            probes = [event for event in self.events_for("ssh")
                      if not event["args"][-1].startswith("printf") and event["args"][-1] != "true"]
            self.assertEqual(len(probes), 1)
            self.assertEqual(self.free("mac"), "busy")
            self.assertIsInstance(eligibility.read_failed_probe(eligibility.state_directory(), time.time()),
                                  eligibility.FailedProbe)
        finally:
            self.finish_recovery("mac")
        self.assertEqual(self.free("mac"), "free")

    def test_stopped_recovery_releases_its_claim_and_the_next_step_can_recover(self) -> None:
        self.fixture["probe_status"] = 255
        with redirect_stderr(io.StringIO()):
            self.assertIsInstance(self.probe("mac"), offload.UnavailableProbe)
        self.healthy()
        self.config.update({f"parity.{name}": "fixture" for name in ("rustc", "nextest", "mend", "scripts_commit")})
        self.sync_config()
        self.install_script_copy_tools()
        ready = self.install_probe_gate()
        reaped = threading.Event()
        statuses: list[tuple[int, int]] = []
        real_waitpid = os.waitpid

        def observe_reap(pid: int, options: int) -> tuple[int, int]:
            result = real_waitpid(pid, options)
            if threading.current_thread().name == "probe-recovery-reaper":
                statuses.append(result)
                reaped.set()
            return result

        _ = self.enterContext(mock.patch.object(os, "waitpid", side_effect=observe_reap))
        build_targets.start_probe_recovery(target_config.configured_ssh_target("mac"), self.repository, "hana", "test")
        with ready.open() as notification:
            self.assertEqual(notification.readline(), "ready\n")
        claim, = mac_test.read_claims(mac_test.state_paths("mac"))

        if sys.platform == "linux":
            descriptor = open_descendant_pidfd(claim.record["pid"])
            try:
                signal.pidfd_send_signal(descriptor, signal.SIGTERM)
            finally:
                os.close(descriptor)
        else:
            os.kill(claim.record["pid"], signal.SIGTERM)
        with (eligibility.state_directory("mac") / "recovery-probe.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        self.assertEqual(mac_test.read_claims(mac_test.state_paths("mac")), ())
        self.assertEqual(self.free("mac"), "bad")
        self.assertTrue(reaped.wait(5), "the recovery child was not reaped")
        pid, status = statuses[0]
        self.assertEqual(pid, claim.record["pid"])
        self.assertEqual(os.waitstatus_to_exitcode(status), 143)
        result = build_targets.ssh_target_eligibility(target_config.configured_ssh_target("mac"),
            self.repository, "hana", "test", targets.ANY_ELIGIBLE_TARGET, new_step=True)
        self.assertIsInstance(result, targets.EligibleTarget)
        with (eligibility.state_directory("mac") / "recovery-probe.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        self.assertEqual(self.free("mac"), "free")

    def test_recovery_copies_an_absent_checkout_before_the_real_mac_probe(self) -> None:
        self.fixture["probe_status"] = 255
        with redirect_stderr(io.StringIO()):
            self.assertIsInstance(self.probe(), offload.UnavailableProbe)
        self.healthy()
        self.install_script_copy_tools()
        _ = (self.repository / "flake.nix").write_text("{ outputs = _: {}; }\n")
        _ = (self.repository / "flake.lock").write_text("{}\n")
        home = Path(self.environment["HOME"])
        _ = copy_helpers(home, *COPY_HELPERS)
        free_space = self.bin_directory / "osascript"
        _ = free_space.write_text('#!/bin/sh\nprintf "128849018880\n"\n')
        free_space.chmod(0o755)
        ssh = self.bin_directory / "ssh"
        ssh.unlink()
        self.write_executable(ssh, r'''
import os
from pathlib import Path
import subprocess
import sys
command = sys.argv[-1]
if "mac_queue_run.py hold-offload-folder " in command:
    holder = os.environ["MAC_TEST_STUB_DIR"] + "/fixed-folder-holder"
    os.execv(holder, [holder, command])
if command == "true":
    raise SystemExit(0)
if command.startswith("printf"):
    raise SystemExit(subprocess.run(["bash", "-c", command], check=False).returncode)
if "dispatch_start_settled=" in command and "leftovers=0" in command:
    raise SystemExit(subprocess.run(["bash", "-c", command], cwd=Path.home(), check=False).returncode)
if 'NSURLVolumeAvailableCapacityForImportantUsageKey' in command:
    raise SystemExit(subprocess.run(["bash", "-c", command], cwd=Path.home(), check=False).returncode)
raise SystemExit("Unexpected remote command: " + command)
''')
        result = build_targets.ssh_target_eligibility(target_config.configured_ssh_target("box"),
            self.repository, "hana", "test", targets.LocalRequired("local fixture tools"), new_step=True)
        self.assertIsInstance(result, targets.ExcludedTarget)
        with (eligibility.state_directory("box") / "recovery-probe.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        self.assertEqual(self.free(), "free")
        checkout = Path((self.stub_directory / "fixed-checkout").read_text().strip())
        self.assertEqual((checkout / "flake.nix").read_text(), (self.repository / "flake.nix").read_text())
        self.assertEqual((checkout / "flake.lock").read_text(), (self.repository / "flake.lock").read_text())
        self.assertEqual(mac_test.read_claims(mac_test.state_paths("box")), ())


class StepRecoveryTests(VerifyLintScopeFixture):
    def test_each_compiling_lint_command_has_one_placement_episode(self) -> None:
        settings = self.root / "mac_test.conf"
        _ = write_config_fixture(settings, f"linux_only.{self.root.name}=\n")
        _ = write_config_fixture(self.root / "build_targets.conf",
            "targets=natedev,mac\nkind.natedev=local\nplatform.natedev=linux\n"
            + "kind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n" + UNREACHABLE_WAIT_FIXTURE)
        state = self.root / "mac-state"
        state.mkdir()
        _ = (state / "failed_probe").write_text("failed\n")
        admission = caller_admission(self, self.root, self.environment)
        requests: list[wire.PlacementRequest] = []
        previous = admission.server.handle_request

        def observe(request: wire.Request,
                    connection: service.Connection | service.NoConnection = service.NO_CONNECTION) -> list[wire.Reply]:
            if isinstance(request, wire.PlacementRequest):
                requests.append(request)
            return previous(request, connection)

        _ = self.enterContext(mock.patch.object(admission.server, "handle_request", side_effect=observe))
        self.environment.update({"BUILD_TARGETS_SCRIPT": str(Path(build_targets.__file__)),
                                 "MAC_TEST_STATE_DIR": str(state)})
        self.write_config(clippy="on")
        # A held recovery lock keeps the mark while the real local steps run.
        with (state / "recovery-probe.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self.verify("lint", "sample", "--local", "local fixture tools")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        episodes = {request.episode: request.constraints.command for request in requests}
        local_steps = [row for row in self.cargo_calls()
                       if row[:1] in (["mend"], ["+nightly"], ["clippy"]) and "--version" not in row]
        taplo_steps = [json.loads(line) for line in self.taplo_events.read_text().splitlines()]
        self.assertGreaterEqual(len(local_steps), 2)
        self.assertTrue(taplo_steps)
        for name in ("mend", "clippy"):
            expected = [row for row in local_steps if row[0] == name]
            placed = [command for command in episodes.values() if name in command]
            self.assertEqual(len(placed), len(expected), (name, episodes, local_steps))
            self.assertEqual(len(placed), 1, (name, episodes))
        self.assertEqual(len(episodes), 2, episodes)
        self.assertEqual([request for request in requests if "fmt" in request.constraints.command], [])
        self.assertEqual([request for request in requests if "taplo" in request.constraints.command], [])
        self.assertEqual(list((self.root / "mac-state/claims").glob("*.json")), [])

    def test_local_work_finishes_while_a_new_step_recovers_mac(self) -> None:
        _ = write_config_fixture(self.root / "mac_test.conf",
            "host=fake-mac\nci_repo=\n"
            + f"linux_only.{self.root.name}=\n"
            + "parity.rustc=fixture\nparity.nextest=fixture\nparity.mend=fixture\n"
            + "parity.scripts_commit=fixture\n", template="mac_test")
        _ = write_config_fixture(self.root / "build_targets.conf",
            "targets=natedev,mac\nkind.natedev=local\nplatform.natedev=linux\n"
            + "kind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n" + UNREACHABLE_WAIT_FIXTURE)
        state = self.root / "mac-state"
        state.mkdir(parents=True)
        self.environment["MAC_TEST_STATE_DIR"] = str(state)
        until = time.time() + eligibility.read_target_settings(self.root / "mac_test.conf").number("unreachable_backoff_s")
        _ = (state / "failed_probe").write_text(f"{until}\n")
        _ = (self.root / "remote-stamp").write_text("old")
        gate = self.root / "probe-release"
        os.mkfifo(gate)
        descriptor = os.open(gate, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, descriptor)
        _ = (self.root / ".git/config").write_text("[remote \"origin\"]\nurl=https://example.com/team/hana\n")
        git = self.root / "bin/git"
        source = git.read_text()
        prefix = ('case " $* " in\n'
            + '    *" remote get-url origin "*) printf "https://example.com/team/hana\\n"; exit 0 ;;\n'
            + '    *" config "*--get-regexp*) printf "local\\0remote.origin.url\\nhttps://example.com/team/hana\\0"; exit 0 ;;\n'
            + '    *" ls-files -z scripts config "*) printf "scripts/mac_test/linux_runner.py\\0"; exit 0 ;;\n'
            + '    *" rev-parse HEAD "*) printf "fixture\\n"; exit 0 ;;\n'
            + '    *" diff HEAD --quiet -- scripts/mac_test/linux_runner.py "*) exit 0 ;;\nesac\n')
        _ = git.write_text(source.replace('#!/bin/sh\n', '#!/bin/sh\n' + prefix, 1)
            if source.startswith('#!/bin/sh\n') else '#!/bin/bash\n' + prefix + source.removeprefix('#!/bin/bash\n'))
        self.write_executable(self.root / "bin/rsync",
            'import json, os, sys\nfrom pathlib import Path\n'
            + 'with Path(os.environ["PACKAGE_ROOT"], "script-copies").open("a") as output:\n'
            + '    output.write(json.dumps(sys.argv[1:]) + "\\n")\n')
        # TMPDIR can be inside a scratch root that rejects fixed build folders. The socket folder is outside each one.
        private = Path(self.enterContext(shared_socket_directory())).resolve()
        build_root = private / "build"
        build_root.mkdir()
        # The fake Mac keeps its publication locks in the private folder, as a test run.
        self.environment[build_folders.GATE_MODULE_TEMP_DIR] = str(private)
        build_config = self.root / "build_folders.conf"
        _ = write_config_fixture(build_config, "forms.build.mac=per-repository\n")
        write_private_build_roots(build_config, build_root)
        self.write_executable(self.root / "bin/fixed-folder-holder", FIXED_FOLDER_HOLDER)
        self.write_executable(self.root / "bin/ssh", r'''
import json
import os
from pathlib import Path
import subprocess
import sys
root = Path(os.environ["PACKAGE_ROOT"])
command = sys.argv[-1]
if "mac_queue_run.py hold-offload-folder " in command:
    holder = str(root / "bin/fixed-folder-holder")
    os.execv(holder, [holder, command])
if command == "true":
    raise SystemExit(0)
if command.startswith("printf") and ".build-target-script-commit" in command:
    (root / "remote-stamp").write_text("fixture")
    print("rc=0")
    raise SystemExit(0)
if "dispatch_start_settled=" in command and "leftovers=0" in command:
    raise SystemExit(subprocess.run(["bash", "-c", command], cwd=Path.home(), check=False).returncode)
if 'NSURLVolumeAvailableCapacityForImportantUsageKey' in command and "probe_status=" in command:
    with (root / "recovery-probes").open("a") as output:
        output.write(json.dumps(sys.argv[1:]) + "\n")
    with (root / "probe-release").open() as release:
        assert release.readline() == "continue\n"
    print("free_gib=1000\nhost=fake-mac\nnextest=fixture\nmend=fixture\nrc=0")
    print("scripts_commit=" + (root / "remote-stamp").read_text())
    (root / "recovery-finished").touch()
    raise SystemExit(0)
if 'NSURLVolumeAvailableCapacityForImportantUsageKey' in command and (root / "recovery-finished").exists():
    print("free_gib=1000\nhost=fake-mac\nrc=0")
    raise SystemExit(0)
print("Unexpected Mac command", file=sys.stderr)
raise SystemExit(255)
''')
        self.write_config(clippy="on")
        self.environment["BUILD_TARGETS_SCRIPT"] = str(Path(build_targets.__file__))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, self.environment, clear=True)))
        build_targets.start_probe_recovery(target_config.configured_ssh_target("mac"), self.root, "sample", "lint")
        result = self.verify("lint", "sample")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(any(args[:1] == ["clippy"] for args in self.cargo_calls()))
        # The remote probe remains blocked after local work finishes.
        with mock.patch.dict(os.environ, self.environment):
            self.assertIsInstance(eligibility.read_failed_probe(state, time.time()), eligibility.FailedProbe)
        _ = os.write(descriptor, b"continue\n")
        with (state / "recovery-probe.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        with mock.patch.dict(os.environ, self.environment):
            self.assertEqual(mac_test.free_now(mac_test.state_paths("mac"),
                self.root / "mac_test.conf", self.root), "free")
            answer = build_targets.ssh_target_eligibility(target_config.configured_ssh_target("mac"),
                self.root, "sample", "lint", targets.ANY_ELIGIBLE_TARGET)
        self.assertIsInstance(answer, targets.EligibleTarget)
        probes = (self.root / "recovery-probes").read_text().splitlines()
        self.assertEqual(len(probes), 1)
        copies = [cast(list[str], json.loads(line)) for line in (self.root / "script-copies").read_text().splitlines()]
        self.assertEqual(len(copies), 2)
        self.assertTrue(any(word.startswith("--files-from=") for word in copies[0]))
        self.assertIn("--delete", copies[1])


if __name__ == "__main__":
    _ = unittest.main()
