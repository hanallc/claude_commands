"""Named environment forwarding and per-call folders returned from Mac tests."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
import json
import os
import shlex
import signal
import time
from pathlib import Path
from typing import cast
from unittest import mock

from scripts.build_queue import execution_identity
from scripts.build_hold.owning_session import OwningSession
from scripts.build_queue import placement
from scripts.mac_test import eligibility, nextest_log, offload
from scripts.mac_test.abandoned_sessions import removal_script
from scripts.mac_test.claim_state import RepositoryScope
from scripts.mac_test.offload_test_commands import write_shell
from scripts.buildlog import sync as buildlog_sync
from scripts.mac_test.offload_test_support import HANA, CommandEvent, OffloadCommandFixture, hold_fixture_offload_folder
from scripts.lib import build_folders, conf, free_space, test_hang_guard


class OffloadForwardTests(OffloadCommandFixture):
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

    def remote_nextest_command(self) -> str:
        command, = (
            event["args"][-1] for event in self.events_for("ssh")
            if "run_nextest_logged ~/.claude/scripts/lint/lint nextest" in event["args"][-1]
        )
        return command

    def test_named_environment_reaches_the_remote_test_command(self) -> None:
        self.environment["SHOT_OUTPUT"] = "target/shots"
        answer = self.command(
            "--workspace", runner_options=("--env", "SHOT_OUTPUT"), call_id="call-forward",
            subprocess_cli=True, separate_stderr=True,
        )
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        remote = self.remote_nextest_command()
        self.assertIn("SHOT_OUTPUT=target/shots", shlex.split(remote))

    def test_named_environment_reaches_the_remote_copy_command(self) -> None:
        self.environment["SHOT_OUTPUT"] = "target/shots"
        answer = self.command(
            "--workspace", runner_options=("--env", "SHOT_OUTPUT", "--copy"), call_id="call-forward",
            subprocess_cli=True, separate_stderr=True,
        )
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        remote = self.remote_nextest_command()
        self.assertIn("SHOT_OUTPUT=target/shots", shlex.split(remote))

    def test_values_keep_their_bytes_and_only_named_variables_are_forwarded(self) -> None:
        value = "spaces 'quotes' \"double\"\nand a newline; $(do-not-run)"
        self.environment.update({"SHOT_OUTPUT": value, "UNNAMED_PRIVATE_VALUE": "never sent"})
        answer = self.command(
            "--workspace", runner_options=("--env", "SHOT_OUTPUT", "--env", "PATH", "--env", "SHOT_OUTPUT"), call_id="call-forward",
            subprocess_cli=True, separate_stderr=True,
        )
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        remote = self.remote_nextest_command()
        words = shlex.split(remote)
        forwarded_start = words.index(f"SHOT_OUTPUT={value}")
        self.assertEqual(words[forwarded_start:forwarded_start + 3], [f"SHOT_OUTPUT={value}", f"PATH={self.environment['PATH']}", f"SHOT_OUTPUT={value}"])
        self.assertEqual(words[forwarded_start + 3], "PATH=$HOME/.claude/scripts/mac_test/cargo_gate/bin:$HOME/.cargo/bin:$PATH")
        self.assertIn("MACOSX_DEPLOYMENT_TARGET=14.0", words)
        self.assertNotIn("UNNAMED_PRIVATE_VALUE", remote)
        self.assertNotIn("never sent", remote)
        self.assert_wire("passed", "")

    def test_default_remote_command_is_byte_equal_and_fetch_alone_keeps_artifacts(self) -> None:
        hold_fixture_offload_folder(self, Path("/fixture/build/hana/mac"))
        request = offload.OffloadRequest(self.repository, "hana", "call-forward", offload.NO_RESULT_FILE, ("--workspace",), owner="verify", holder_session="fixture-session")
        config = eligibility.read_config(self.config_path)
        expected_trim_program = """\
import sys
from scripts.lib import conf
from scripts.lib.display_text import display_field
from scripts.lint import sweep

config = conf.read("lint")
try:
    recent_minutes = config.number(sweep.RECENT_KEY)
except conf.Unusable as error:
    reason = str(error).removeprefix(f"{config.source}: ")
    sys.exit(display_field(f"cannot read Mac trim settings: {reason} ({config.source})"))
sys.exit(sweep.sweep_workspace(sys.argv[1], config, False, recent_minutes,
                               mac_trim=sweep.MacRunTrim.LEASED_MIRROR))
"""
        setup = (
            "cd /fixture/build/hana/mac && "
            + removal_script("/fixture/build/hana/mac/target", config.abandoned_session_minutes)
            + " && "
        )
        expected = (
            setup
            + nextest_log.capture_function(nextest_log.output_limits(config.settings)) + " && "
            + 'PATH="$HOME/.claude/scripts/mac_test/cargo_gate/bin:$HOME/.cargo/bin:$PATH" '
            + "CARGO_TARGET_DIR=/fixture/build/hana/mac/target CARGO_BUILD_BUILD_DIR=/fixture/build/hana/mac/target "
            + "BUILDLOG_CALLER=verify-mac BUILDLOG_PINNED_TARGET='' BUILDLOG_CALL_ID=call-forward BUILDLOG_SYNC=1 "
            + 'LINT_SKIP_SWEEP=1 LINT_SWEEP_BUDGET_GIB=64 MACOSX_DEPLOYMENT_TARGET=14.0 '
            + 'run_nextest_logged ~/.claude/scripts/lint/lint nextest --workspace || echo mac_nextest_setup=failed; '
            + """{ if cd ''/'fixture'/'build'/'hana'/'mac'; then trim_started=$(date +%s); """
            + 'trim_report=$( { if PYTHONUNBUFFERED=1 LINT_SWEEP_BUDGET_GIB=64 "$HOME/.claude/scripts/lib/py" -B -c '
            + shlex.quote(f"exec({expected_trim_program!r})")
            + """ ''/'fixture'/'build'/'hana'/'mac'/'target'; then """
            + 'trim_status=0; else trim_status=$?; fi; '
            + """printf '\\n%s\\n' "$trim_status"; } 2>&1 | LC_ALL=C awk '"""
            + r'{ sub(/\r$/, "") } /[^[:space:]]/ { detail = last; last = $0 } '
            + 'END { gsub(/[^ -~]+/, " ", detail); '
            + 'if (length(detail) > 240) detail = substr(detail, 1, 119) "..." substr(detail, length(detail) - 117); '
            + """printf "%s %s", last, detail }') """
            + "|| trim_report='1 cannot read trim output'; "
            + 'trim_status=${trim_report%% *}; trim_detail=${trim_report#* }; '
            + 'trim_elapsed=$(( $(date +%s) - trim_started )); '
            + """if trim_size=$(du -sk ''/'fixture'/'build'/'hana'/'mac'/'target' 2>/dev/null); then """
            + 'trim_size=${trim_size%%[[:space:]]*}; '
            + 'over_budget=$(awk -v size="$trim_size" -v budget=64 '
            + "'BEGIN { print (size > budget * 1048576) ? \"yes\" : \"no\" }'); "
            + 'else trim_size=unknown; over_budget=unknown; fi; '
            + 'if [ "$over_budget" = yes ] && [ "$trim_status" -eq 0 ]; then trim_status=1; '
            + 'trim_detail="${trim_detail:-output above budget after trim}"; fi; '
            + "printf 'mac_trim=status=%s elapsed_seconds=%s over_budget=%s size_kib=%s budget_gib=%s detail=%s\\n' "
            + '"$trim_status" "$trim_elapsed" "$over_budget" "$trim_size" 64 "$trim_detail"; '
            + 'if [ "$trim_status" -eq 0 ]; then echo mac_cleanup=kept; '
            + 'else echo mac_cleanup="$trim_status"; fi; '
            + 'else echo mac_cleanup=$?; fi; } 2>/dev/null'
        )
        command = offload.remote_test_command(config, request, HANA)
        self.assertEqual(command, expected)
        fetch = offload.remote_test_command(config, replace(request, fetch=offload.FetchFolder("target/shots")), HANA)
        guarded_fetch = (
            '"$HOME/.claude/scripts/lib/py" -c '
            + shlex.quote(
                "import sys\n"
                + "from scripts.copies.copies import CopyError, clear_mirror_fetch_folder\n"
                + "try:\n"
                + "    clear_mirror_fetch_folder(sys.argv[1])\n"
                + "except (CopyError, OSError, ValueError) as error:\n"
                + '    sys.exit(f"mac_test: {error}")'
            )
            + " target/shots && "
        )
        self.assertTrue(fetch.startswith(setup + guarded_fetch + "run_nextest_logged() "))
        self.assertTrue(fetch.endswith("; echo mac_cleanup=kept"))
        self.assertNotIn(free_space.IMPORTANT_USAGE_KEY, fetch)
        self.assertNotIn("rm -rf -- target/shots", command)
        self.assertNotIn("clear_mirror_fetch_folder", expected)

    def test_nextest_setup_failure_declines_without_fetching(self) -> None:
        self.configure_fetch(run_status_line="mac_nextest_setup=failed")
        result = self.command(runner_options=("--fetch", "target/shots"))
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assert_fetch_wire("not_run", mac="declined", reason="state")
        self.assertNotIn("Treat the failure as real", result.stdout)
        self.assertFalse(any("fetch_kib=" in event["args"][-1] for event in self.events_for("ssh")))
        self.assertFalse(self.claim_file.exists())

    def test_placed_mac_command_sends_the_assignment_placement_to_the_cargo_gate(self) -> None:
        hold_fixture_offload_folder(self, Path("/fixture/build/hana/mac"))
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
        self.assertIn("SHOT_OUTPUT=", shlex.split(self.remote_nextest_command()))

    def test_fetch_publishes_files_before_releasing_claim(self) -> None:
        self.configure_fetch(fetch_contents="PNG bytes\n", fetch_answer="fetch_kib=12\nrc=0",
                             run_cleanup_line="mac_cleanup=kept")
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
        *events, release = self.events()
        self.assertEqual([event["command"] for event in events], ["ssh", "rsync", "ssh", "ssh", "rsync", "ssh"])
        self.assertTrue(all(event["claimed"] for event in events))
        self.assertEqual(release["command"], "ssh")
        self.assertTrue(release["claimed"])
        self.assertIn("dispatch_start_settled=", release["args"][-1])
        self.assertFalse(self.claim_file.exists())
        self.assertIn("du -sk target/shots", events[-3]["args"][-1])
        self.assertIn("run_after_mac_floor_group", events[-3]["args"][-1])
        raw_events = (self.stub_directory / "events.jsonl").read_text().splitlines()
        cleanup = cast(CommandEvent, json.loads(raw_events[-2]))["args"][-1]
        self.assertIn("sweep.sweep_workspace", cleanup)
        self.assertIn("run_after_mac_floor_group", cleanup)
        self.assertTrue(cleanup.endswith("\n) 2>&1"))
        self.assertRegex(cleanup, r"dispatch_mac_verdict=[0-9a-f]{64} mac_exit=0")
        pull = events[-2]["args"]
        self.assertEqual(pull[:6], ["-rlp", "--stats", "--compress", "--safe-links", "-e", shlex.join(["ssh", *offload.ssh_options(eligibility.read_config(self.config_path).connection)])])
        checkout = Path((self.stub_directory / "fixed-checkout").read_text().strip())
        self.assertTrue(checkout.is_relative_to(self.root))
        self.assertEqual(pull[-2], f"mac:{shlex.quote(str(checkout / 'target/shots'))}/")
        self.assertTrue(any(arg.startswith("--rsync-path=") and "run_after_mac_floor_group" in arg for arg in pull))
        self.assertTrue(pull[-1].endswith("/fetched/call-forward.partial/target/shots/"))
        rows = [cast(dict[str, object], json.loads(line))
                for path in (self.root / "buildlog").glob("*/*.jsonl")
                for line in path.read_text().splitlines()]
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
        self.config["floor_sweep_timeout_s"] = "0.2"
        self.sync_config()
        fetch_folder = offload.fetch_folder

        def fetch_with_short_probe_deadline(
            controller: offload.ProcessController, config: eligibility.OffloadConfig,
            request: offload.OffloadRequest, repository: eligibility.KnownRepository,
            *, fence_setup: str = "",
        ) -> offload.FetchResult:
            return fetch_folder(controller, replace(config, probe_timeout_s=0.5), request, repository,
                                fence_setup=fence_setup)

        self.configure_fetch(hold_fetch_probe=True)
        with mock.patch.object(offload, "fetch_folder", fetch_with_short_probe_deadline):
            answer = self.command(
                "--workspace", runner_options=("--fetch", "target/shots"), call_id="call-forward",
                separate_stderr=True, assigned_adapter=True,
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
        self.fixture["cleanup_lines"] = ["leftovers=1", "rc=0"]
        self.sync_fixture()
        answer = self.command(
            "--workspace", runner_options=("--fetch", "target/shots"), call_id="call-forward",
            subprocess_cli=True, separate_stderr=True,
        )
        self.assertEqual(answer.returncode, 75, answer.stdout + answer.stderr)
        # The launch was authorized and its start never settled, so its cleanup is unconfirmed.
        self.assert_fetch_wire("not_run", "lost", "cleanup_unconfirmed")
        self.assertFalse((self.stub_directory / "pull-started").exists())
        self.assert_claim_is_kept()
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
        for boot_identity, status in ((False, 0), (True, 42)):
            with self.subTest(boot_identity=boot_identity):
                self.clear_events()
                if boot_identity:
                    machine = "11111111-2222-3333-4444-555555555555"
                    boot = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
                    self.configure_fetch(probe_lines=["free_gib=120", "host=Mac", "rc=0",
                                                     f"dispatch_mac_id={machine}", f"dispatch_mac_boot={boot}"],
                                         run_status_line=f"mac_exit={status}")
                    write_shell(self.bin_directory / "ioreg", f"""printf '%s\n' '"IOPlatformUUID" = "{machine}"'""")
                    write_shell(self.bin_directory / "sysctl", f"printf '%s\n' {boot}")
                    ssh = self.bin_directory / "ssh"
                    source = ssh.read_text()
                    ssh.unlink()
                    _ = ssh.write_text(source.replace('remote=${!#}\n', '''remote=${!#}
if [[ $remote == *dispatch_reconnect_end=* ]]; then
    exec /bin/sh -c "$remote"
fi
''', 1))
                    ssh.chmod(0o755)
                answer = self.command(
                    "--workspace", runner_options=("--fetch", "target/shots"), call_id="call-forward",
                    subprocess_cli=True, separate_stderr=True, assigned_adapter=True,
                )
                self.assertEqual(answer.returncode, status, answer.stdout + answer.stderr)
                self.assert_fetch_wire("failed", mac="failed" if status else "passed")
                self.assertEqual((landing / "keep").read_text(), "original")
                self.assertEqual(len(self.events_for("rsync")), 1)
                if boot_identity:
                    self.assertFalse(self.claim_file.exists())
                    checkout = Path((self.stub_directory / "fixed-checkout").read_text().strip())
                    self.assertFalse(build_folders.copy_keep_file(checkout).exists())

    def test_prune_removes_only_entries_older_than_fourteen_days(self) -> None:
        fetched = self.state_directory / "fetched"
        days = conf.read(self.config_path).number("fetch_retention_days")
        now = 1_800_000_000.0
        cutoff = now - days * 24 * 60 * 60
        old = cutoff - 1
        cutoff_folder = fetched / "cutoff-call"
        cutoff_folder.mkdir(parents=True)
        _ = (cutoff_folder / "keep").write_text("cutoff-call")
        os.utime(cutoff_folder, (cutoff, cutoff))
        self.configure_fetch(fetch_answer="fetch=missing\nrc=0")
        expired = fetched / "old-call"
        rmdir = os.rmdir

        def rmdir_with_sigterm(
            path: str | bytes | os.PathLike[str] | os.PathLike[bytes], *, dir_fd: int | None = None,
        ) -> None:
            if os.fsdecode(path) == str(expired):
                signal.raise_signal(signal.SIGTERM)
            rmdir(path, dir_fd=dir_fd)

        cases = (
            (False, ("old-call", "old-call.partial")),
            (True, ("old-call",)),
        )
        for stop_during_prune, expired_names in cases:
            with self.subTest(stop_during_prune=stop_during_prune):
                for name in expired_names:
                    folder = fetched / name
                    folder.mkdir()
                    _ = (folder / "keep").write_text(name)
                    os.utime(folder, (old, old))
                signal_at_rmdir = (
                    mock.patch.object(os, "rmdir", rmdir_with_sigterm) if stop_during_prune else nullcontext()
                )
                expected_stop = self.assertRaises(offload.OffloadInterrupted)
                stop_check = expected_stop if stop_during_prune else nullcontext()
                with (
                    signal_at_rmdir,
                    mock.patch.object(offload, "time", mock.Mock(wraps=time, time=lambda: now)),
                    stop_check,
                ):
                    answer = self.command(
                        "--workspace", runner_options=("--fetch", "target/shots"), call_id="call-forward",
                        separate_stderr=True, assigned_adapter=True,
                    )
                    self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
                    self.assert_fetch_wire("missing")
                if stop_during_prune:
                    self.assertEqual(expected_stop.exception.signal_number, signal.SIGTERM)
                for name in expired_names:
                    self.assertFalse((fetched / name).exists(), f"The expired entry {name} remains.")
                self.assertEqual((cutoff_folder / "keep").read_text(), "cutoff-call")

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
