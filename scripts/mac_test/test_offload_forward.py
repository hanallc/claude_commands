"""Named environment forwarding and per-call folders returned from Mac tests."""

from __future__ import annotations

from dataclasses import replace
import json
import os
import shlex
import signal
import time
from typing import cast, override
from unittest import mock

from scripts.build_queue import execution_identity
from scripts.build_hold.owning_session import OwningSession
from scripts.build_queue import placement
from scripts.mac_test import eligibility, offload
from scripts.mac_test.claim_state import RepositoryScope
from scripts.buildlog import sync as buildlog_sync
from scripts.mac_test.offload_test_support import HANA, CommandEvent, OffloadCommandFixture
from scripts.lib import conf, test_hang_guard


class OffloadForwardTests(OffloadCommandFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        stub = self.bin_directory / "command-stub"
        old_match = "$remote == *sweep.sweep_workspace*"
        source = stub.read_text()
        self.assertIn(old_match, source)
        _ = stub.write_text(source.replace(old_match, "$remote == *'echo mac_cleanup='*"))

    def configure_fetch(self, **values: object) -> None:
        # Extend the existing shell fixture; no second command harness/config writer.
        cast(dict[str, object], cast(object, self.fixture)).update(values)
        self.sync_fixture()

    def assert_fetch_wire(self, word: str, mac: str = "passed", reason: str = "") -> None:
        lines = self.result_path.read_text().splitlines()
        values = dict(line.split("=", 1) for line in lines)
        self.assertEqual(set(values), {"mac", "reason", "seconds", "fetch"})
        self.assertEqual(len(lines), 4)
        self.assertEqual((values["mac"], values["reason"], values["fetch"]), (mac, reason, word))
        self.assertGreaterEqual(float(values["seconds"]), 0)

    def test_named_environment_reaches_the_remote_test_command(self) -> None:
        self.environment["SHOT_OUTPUT"] = "target/shots"
        answer = self.command(
            "--workspace", runner_options=("--env", "SHOT_OUTPUT"), call_id="call-forward",
            subprocess_cli=True, separate_stderr=True,
        )
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        remote = self.events_for("ssh")[-1]["args"][-1]
        self.assertIn("SHOT_OUTPUT=target/shots", shlex.split(remote))

    def test_named_environment_reaches_the_remote_copy_command(self) -> None:
        self.environment["SHOT_OUTPUT"] = "target/shots"
        answer = self.command(
            "--workspace", runner_options=("--env", "SHOT_OUTPUT", "--copy"), call_id="call-forward",
            subprocess_cli=True, separate_stderr=True,
        )
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        remote = self.events_for("ssh")[-1]["args"][-1]
        self.assertIn("SHOT_OUTPUT=target/shots", shlex.split(remote))

    def test_values_keep_their_bytes_and_only_named_variables_are_forwarded(self) -> None:
        value = "spaces 'quotes' \"double\"\nand a newline; $(do-not-run)"
        self.environment.update({"SHOT_OUTPUT": value, "UNNAMED_PRIVATE_VALUE": "never sent"})
        answer = self.command(
            "--workspace", runner_options=("--env", "SHOT_OUTPUT", "--env", "PATH", "--env", "SHOT_OUTPUT"), call_id="call-forward",
            subprocess_cli=True, separate_stderr=True,
        )
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        remote = self.events_for("ssh")[-1]["args"][-1]
        words = shlex.split(remote)
        forwarded_start = words.index(f"SHOT_OUTPUT={value}")
        self.assertEqual(words[forwarded_start:forwarded_start + 3], [f"SHOT_OUTPUT={value}", f"PATH={self.environment['PATH']}", f"SHOT_OUTPUT={value}"])
        self.assertEqual(words[forwarded_start + 3], "PATH=$HOME/.claude/scripts/mac_test/cargo_gate/bin:$HOME/.cargo/bin:$PATH")
        self.assertIn("MACOSX_DEPLOYMENT_TARGET=14.0", words)
        self.assertNotIn("UNNAMED_PRIVATE_VALUE", remote)
        self.assertNotIn("never sent", remote)
        self.assert_wire("passed", "")

    def test_remote_command_trims_once_before_lint_with_or_without_fetch(self) -> None:
        request = offload.OffloadRequest(
            self.repository, "hana", "call-forward", offload.NO_RESULT_FILE, ("--workspace",),
            owner="verify", holder_session="fixture-session")
        config = eligibility.read_config(self.config_path)
        for fetch in (request.fetch, offload.FetchFolder("target/shots")):
            with self.subTest(fetch=fetch):
                command = offload.remote_test_command(config, replace(request, fetch=fetch), HANA)
                before, lint, after = command.partition("~/.claude/scripts/lint/lint nextest --workspace")
                self.assertTrue(lint)
                self.assertEqual(before.count("sweep.mac_start_trim_marker("), 1)
                self.assertIn("run-trim ", before)
                self.assertIn("&& run_nextest_logged /usr/bin/env PATH=", before)
                self.assertEqual(after, " || echo mac_nextest_setup=failed; echo mac_cleanup=kept")
                self.assertEqual("rm -rf -- target/shots" in before, isinstance(fetch, offload.FetchFolder))

    def test_nextest_setup_failure_declines_without_fetching(self) -> None:
        self.configure_fetch(run_status_line="mac_nextest_setup=failed")
        result = self.command(runner_options=("--fetch", "target/shots"))
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assert_fetch_wire("not_run", mac="declined", reason="state")
        self.assertNotIn("Treat the failure as real", result.stdout)
        self.assertFalse(any("fetch_kib=" in event["args"][-1] for event in self.events_for("ssh")))
        self.assertFalse(self.claim_file.exists())

    def test_placed_mac_command_sends_the_assignment_placement_to_the_cargo_gate(self) -> None:
        request = offload.OffloadRequest(self.repository, "hana", "call-forward", offload.NO_RESULT_FILE, ("--workspace",), owner="verify", holder_session="fixture-session")
        destination = placement.PlacementDestination("mac", "mac", "fixture-mac", RepositoryScope("hana"))
        assignment = placement.PlacementAssignment("episode-a", "attempt-b", destination, execution_identity.SourceKeyKnown("source-a"),
            placement.SubmittingOwner("natedev", 42, "start"), OwningSession("submitting-session"), 1.0)
        config = eligibility.read_config(self.config_path)
        with self.subTest(placement="assigned"), mock.patch.dict(os.environ, {"MAC_PLACEMENT": "environment/value"}):
            placed = shlex.split(offload.remote_test_command(
                config, replace(request, placement=offload.AssignedOffloadRequest(assignment)), HANA))
            gate = placed.index("PATH=$HOME/.claude/scripts/mac_test/cargo_gate/bin:$HOME/.cargo/bin:$PATH")
            self.assertEqual(placed[gate + 1], "MAC_PLACEMENT=episode-a/attempt-b")
        with self.subTest(placement="direct"):
            self.assertNotIn("MAC_PLACEMENT=", offload.remote_test_command(config, request, HANA))

    def test_argument_refusals_start_no_work(self) -> None:
        self.environment["SHOT_OUTPUT"] = ""
        _ = self.environment.pop("NOT_SET_HERE", None)
        cases = [
            ("--env",), ("--fetch",), ("--env", "bad-name"), ("--env", "1BAD"),
            ("--env", "NOT_SET_HERE"), ("--env", "SHOT_OUTPUT", "--verb", "check"),
            ("--fetch", "target/shots", "--verb", "doc"),
            ("--fetch", "target/shots", "--copy"),
        ]
        cases.extend(("--fetch", folder) for folder in (
            "", "/tmp/shots", "-shots", ".", "..", "target/../shots", "target/./shots", "target//shots",
            "target/shots//", "target/shot space", "target/shot;bad", "target/shots\n", "target/$(bad)",
        ))
        for options in cases:
            with self.subTest(options=options):
                answer = self.command(
                    "--workspace", runner_options=options, call_id="call-forward",
                    subprocess_cli=True, separate_stderr=True, direct_placement=True,
                )
                self.assertEqual(answer.returncode, 2, answer.stdout + answer.stderr)
                self.assertIn("error:", answer.stderr)
                self.assertEqual(self.events(), [])
                self.assertFalse(self.result_path.exists())
                self.assertFalse(self.claim_file.exists())

    def test_argument_refusal_removes_the_previous_result(self) -> None:
        answer = self.command(
            "--workspace", runner_options=("--fetch", "target/shots"),
            subprocess_cli=True, separate_stderr=True,
        )
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        self.assertTrue(self.result_path.exists())
        self.clear_events()
        answer = self.command(
            "--workspace", runner_options=("--env", "bad-name"),
            subprocess_cli=True, separate_stderr=True, direct_placement=True,
        )
        self.assertEqual(answer.returncode, 2, answer.stdout + answer.stderr)
        self.assertFalse(self.result_path.exists())
        self.assertEqual(self.events(), [])

    def test_empty_value_is_forwarded(self) -> None:
        self.environment["SHOT_OUTPUT"] = ""
        answer = self.command(
            "--workspace", runner_options=("--env", "SHOT_OUTPUT"), call_id="call-forward",
            subprocess_cli=True, separate_stderr=True,
        )
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        self.assertIn("SHOT_OUTPUT=", shlex.split(self.events_for("ssh")[-1]["args"][-1]))

    def test_fetch_publishes_files_before_releasing_claim(self) -> None:
        trim_target = "/Users/fixture/.local/state/mac-test/test-mirror/hana/target"
        trim_marker = ("mac_trim=status=0 elapsed_seconds=2 over_budget=no size_kib=96 "
                       f"budget_gib=64 removed_kib=8 target_hex={os.fsencode(trim_target).hex()} detail=")
        self.configure_fetch(fetch_contents="PNG bytes\n", fetch_answer="fetch_kib=12\nrc=0",
                             run_status_line=trim_marker + "\nmac_exit=0", run_cleanup_line="mac_cleanup=kept")
        stub = self.bin_directory / "command-stub"
        _ = stub.write_text(stub.read_text().replace('exit "${pull_status:-0}"',
            'printf "Total bytes sent: 72\\nTotal bytes received: 128\\n"; exit "${pull_status:-0}"'))
        answer = self.command(
            "--workspace", runner_options=("--fetch", "target/shots/", "--target", "mac"), call_id="call-forward",
            subprocess_cli=True, separate_stderr=True, assigned_adapter=True,
        )
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        landing = self.state_directory / "fetched/call-forward/target/shots"
        self.assertEqual((landing / "shot.png").read_text(), "PNG bytes\n")
        self.assertFalse((self.state_directory / "fetched/call-forward.partial").exists())
        self.assert_fetch_wire("fetched")
        self.assertIn(f"mac_test: fetched target/shots from the Mac to {landing} (12 KiB)", answer.stdout)
        events = self.events()
        self.assertEqual([event["command"] for event in events], ["ssh", "rsync", "ssh", "ssh", "rsync", "ssh"])
        self.assertTrue(all(event["claimed"] for event in events))
        self.assertFalse(self.claim_file.exists())
        self.assertIn("du -sk target/shots", events[-3]["args"][-1])
        self.assertIn("run_after_mac_floor_group", events[-3]["args"][-1])
        raw = cast(CommandEvent, json.loads((self.stub_directory / "events.jsonl").read_text().splitlines()[-1]))
        cleanup = raw["args"][-1]
        self.assertIn("run_after_mac_floor_group", cleanup)
        self.assertTrue(cleanup.endswith("\n) 2>&1"))
        program = events[-1]["args"][-1]
        self.assertNotIn("mac_trim=", program)
        self.assertNotIn("sweep.", program)
        self.assertRegex(program, r"^printf '%s\\n' 'dispatch_mac_verdict=[0-9a-f]{64} mac_exit=0' mac_exit=0; ")
        self.assertTrue(program.endswith("; echo mac_cleanup=kept"))
        self.assertIn("sweep.mac_start_trim_marker(", events[2]["args"][-1])
        pull = events[-2]["args"]
        self.assertEqual(pull[:6], ["-rlp", "--stats", "--compress", "--safe-links", "-e", shlex.join(["ssh", *offload.ssh_options(eligibility.read_config(self.config_path).connection)])])
        self.assertEqual(pull[-2], "mac:.local/state/mac-test/test-mirror/hana/target/shots/")
        self.assertTrue(any(arg.startswith("--rsync-path=") and "run_after_mac_floor_group" in arg for arg in pull))
        self.assertTrue(pull[-1].endswith("/fetched/call-forward.partial/target/shots/"))
        rows = [cast(dict[str, object], json.loads(line))
                for path in (self.root / "buildlog").glob("*/*.jsonl")
                for line in path.read_text().splitlines()]
        trim, = [row for row in rows if row.get("kind") == "sweep_trim"]
        self.assertEqual((trim["folder"], trim["bytes_freed"], trim["cause"]),
                         (trim_target, 8192, "budget take"))
        attempt = [row for row in rows if row.get("kind") == "ssh_attempt"][-1]
        transfers = cast(list[buildlog_sync.TransferBytes], attempt["transfers"])
        self.assertEqual(transfers[-2], {"operation": "rsync_fetch", "sent_bytes": 72,
                                        "received_bytes": 128, "complete": True})
        self.assertEqual(transfers[-1]["operation"], "ssh_run")

    def test_fetch_missing_does_not_pull(self) -> None:
        self.configure_fetch(fetch_answer="fetch=missing\nrc=0")
        answer = self.command(
            "--workspace", runner_options=("--fetch", "target/shots"), call_id="call-forward",
            subprocess_cli=True, separate_stderr=True, assigned_adapter=True,
        )
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        self.assert_fetch_wire("missing")
        self.assertIn("mac_test: nothing fetched: target/shots is missing on the Mac", answer.stdout)
        self.assertEqual(len(self.events_for("rsync")), 1)

    def test_fetch_limit_stops_an_oversized_pull(self) -> None:
        self.config["fetch_limit_mib"] = "1"
        self.sync_config()
        self.configure_fetch(fetch_answer="fetch_kib=1025\nrc=0")
        answer = self.command(
            "--workspace", runner_options=("--fetch", "target/shots"), call_id="call-forward",
            subprocess_cli=True, separate_stderr=True, assigned_adapter=True,
        )
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        self.assert_fetch_wire("too_large")
        self.assertIn("over the 1 MiB limit", answer.stdout)
        self.assertEqual(len(self.events_for("rsync")), 1)

    def test_failed_pull_removes_partial_files(self) -> None:
        self.configure_fetch(pull_status=23)
        answer = self.command(
            "--workspace", runner_options=("--fetch", "target/shots"), call_id="call-forward",
            subprocess_cli=True, separate_stderr=True, assigned_adapter=True,
        )
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        self.assert_fetch_wire("failed")
        self.assertEqual(list((self.state_directory / "fetched").iterdir()), [])
        self.assertFalse(self.claim_file.exists())

    def test_bad_size_answer_or_probe_failure_gives_failed_without_pull(self) -> None:
        for response, status in (("fetch_kib=broken\nrc=0", 0), ("fetch_kib=4\nrc=0", 255), ("fetch_kib=4", 0)):
            with self.subTest(response=response, status=status):
                self.clear_events()
                self.configure_fetch(fetch_answer=response, fetch_probe_status=status)
                answer = self.command(
                    "--workspace", runner_options=("--fetch", "target/shots"), call_id="call-forward",
                    subprocess_cli=True, separate_stderr=True, assigned_adapter=True,
                )
                self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
                self.assert_fetch_wire("failed")
                self.assertEqual(len(self.events_for("rsync")), 1)

    def test_size_probe_uses_its_deadline_and_releases_the_claim(self) -> None:
        self.config["probe_timeout_s"] = "0.5"
        self.config["floor_sweep_timeout_s"] = "0.2"
        self.sync_config()
        self.configure_fetch(hold_fetch_probe=True)
        answer = self.command(
            "--workspace", runner_options=("--fetch", "target/shots"), call_id="call-forward",
            subprocess_cli=True, separate_stderr=True, assigned_adapter=True,
        )
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        self.assertTrue((self.stub_directory / "fetch-probe-started").exists())
        self.assert_fetch_wire("failed")
        self.assertEqual(len(self.events_for("rsync")), 1)
        self.assertFalse(self.claim_file.exists())

    def test_fetch_after_failure_and_no_tests_preserves_the_mac_status(self) -> None:
        cases = ((37, "failed", "", 37), (75, "failed", "", 75), (4, "declined", "no_tests", 75))
        for status, wire_status, reason, exit_code in cases:
            with self.subTest(status=status):
                self.fixture["run_status_line"] = f"mac_exit={status}"
                self.sync_fixture()
                answer = self.command(
                    "--workspace", runner_options=("--fetch", f"target/shots-{status}", "--call-id", f"call-{status}"), call_id="call-forward",
                    subprocess_cli=True, separate_stderr=True, assigned_adapter=True,
                )
                self.assertEqual(answer.returncode, exit_code, answer.stdout + answer.stderr)
                self.assert_fetch_wire("fetched", wire_status, reason)
                self.assertTrue((self.state_directory / f"fetched/call-{status}/target/shots-{status}/shot.png").exists())

    def test_lost_and_declined_runs_do_not_fetch(self) -> None:
        self.fixture["run_status_reported"] = False
        self.sync_fixture()
        answer = self.command(
            "--workspace", runner_options=("--fetch", "target/shots"), call_id="call-forward",
            subprocess_cli=True, separate_stderr=True,
        )
        self.assertEqual(answer.returncode, 75, answer.stdout + answer.stderr)
        # The launch was authorized and its start never settled, so its cleanup is unconfirmed.
        self.assert_fetch_wire("not_run", "lost", "cleanup_unconfirmed")
        self.assertFalse((self.stub_directory / "pull-started").exists())
        self.config["offload"] = "off"
        self.sync_config()
        self.clear_events()
        answer = self.command(
            "--workspace", runner_options=("--fetch", "target/shots"), call_id="call-forward",
            subprocess_cli=True, separate_stderr=True, assigned_adapter=True,
        )
        self.assertEqual(answer.returncode, 75, answer.stdout + answer.stderr)
        self.assert_fetch_wire("not_run", "declined", "off")
        self.assertEqual(self.events(), [])

    def test_existing_destination_is_not_overwritten(self) -> None:
        landing = self.state_directory / "fetched/call-forward"
        landing.mkdir(parents=True)
        _ = (landing / "keep").write_text("original")
        answer = self.command(
            "--workspace", runner_options=("--fetch", "target/shots"), call_id="call-forward",
            subprocess_cli=True, separate_stderr=True, assigned_adapter=True,
        )
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        self.assert_fetch_wire("failed")
        self.assertEqual((landing / "keep").read_text(), "original")
        self.assertEqual(len(self.events_for("rsync")), 1)

    def test_prune_removes_only_entries_older_than_fourteen_days(self) -> None:
        fetched = self.state_directory / "fetched"
        days = conf.read(self.config_path).number("fetch_retention_days")
        now = 1_800_000_000.0
        cutoff = now - days * 24 * 60 * 60
        old = cutoff - 1
        for name, modified in (("old-call", old), ("old-call.partial", old), ("cutoff-call", cutoff)):
            folder = fetched / name
            folder.mkdir(parents=True)
            _ = (folder / "keep").write_text(name)
            os.utime(folder, (modified, modified))
        self.configure_fetch(fetch_answer="fetch=missing\nrc=0")
        with mock.patch.object(offload, "time", mock.Mock(wraps=time, time=lambda: now)):
            answer = self.command(
                "--workspace", runner_options=("--fetch", "target/shots"), call_id="call-forward",
                separate_stderr=True, assigned_adapter=True,
            )
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        self.assert_fetch_wire("missing")
        self.assertFalse((fetched / "old-call").exists())
        self.assertFalse((fetched / "old-call.partial").exists())
        self.assertEqual((fetched / "cutoff-call/keep").read_text(), "cutoff-call")

    def test_signal_during_pull_removes_partial_and_checks_leftovers_before_release(self) -> None:
        self.configure_fetch(hold_pull=True)
        process = self.start_command(
            "--workspace", runner_options=("--fetch", "target/shots"), call_id="call-forward",
        )
        try:
            self.wait_for_path(self.stub_directory / "pull-started")
            self.assertTrue((self.state_directory / "fetched/call-forward.partial").is_dir())
            process.send_signal(signal.SIGTERM)
            output, _ = process.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        finally:
            if process.poll() is None:
                process.kill()
                _ = process.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 143, output)
        self.assertFalse((self.state_directory / "fetched/call-forward.partial").exists())
        self.assertFalse((self.state_directory / "fetched/call-forward").exists())
        self.assertFalse(self.claim_file.exists())
        self.assertEqual(len(self.leftover_events()), 1)
        self.assertTrue(self.leftover_events()[0]["claimed"])
        self.assertFalse(self.result_path.exists())
