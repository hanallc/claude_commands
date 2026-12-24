"""Test offload commands."""
from __future__ import annotations
from typing import TYPE_CHECKING
from collections.abc import Sequence
import json
import os
import shlex
import subprocess
import sys
import time
import unittest
from contextlib import chdir, redirect_stdout
from dataclasses import replace
import io
from pathlib import Path
from typing import cast
from unittest import mock
from scripts.mac_test import command_capture
from scripts.lib.git_test_support import NO_DETACHED_MAINTENANCE
from scripts.lint.memory_test_support import write_config_fixture
from scripts.mac_test import claim_state, eligibility, offload
from scripts.build_queue import admission_client, admission_protocol as wire, admission_records
from scripts.build_queue.admission_test_support import caller_admission
if TYPE_CHECKING:
    from scripts.buildlog import sync as buildlog_sync
else:
    from scripts.buildlog import sync as buildlog_sync
from scripts.lib import free_space
from scripts.production.cli_fixture import invoke_cli
from scripts.copies import copies
from scripts.mac_test.offload_test_commands import install_nextest_log_writer
from scripts.mac_test.offload_test_support import (
    CommandEvent, FILTER, HANA, hold_fixture_offload_folder, split_mac_run_command,
)
from scripts.mac_test.offload_command_test_support import MacCommandFixture, fixture_ssh_process


class OffloadCommandTests(MacCommandFixture):
    def test_busy_run_output_keeps_claim_when_leftovers_remain(self) -> None:
        self.fixture["run_status_reported"] = False
        self.fixture["run_lines"] = [{"stream": "stdout", "text": "copies: /mirror/hana: busy; held by a live claim"}]
        self.fixture["cleanup_lines"] = ["leftovers=3", "rc=0"]
        self.sync_fixture()
        result = self.process_command()
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assert_wire("lost", "cleanup_unconfirmed")
        self.assertTrue(self.claim_file.exists())
        checks = [event["args"][-1] for event in self.events_for("ssh") if "select_leftovers()" in event["args"][-1]]
        self.assertTrue(checks)
        for command in checks:
            self.assertNotIn('kill "$leftover_pid"', command)
            self.assertNotIn('kill -9 "$leftover_pid"', command)
        retained = self.remote_claim()
        self.clear_events()
        result = self.command("--no-fail-fast", subprocess_cli=True)
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assert_wire("declined", "busy")
        self.assertTrue(self.claim_file.exists())
        current = self.remote_claim()
        self.assertEqual((current["claim_id"], current["episode"], current["attempt"]),
                         (retained["claim_id"], retained["episode"], retained["attempt"]))
        takeover, = self.leftover_events()
        self.assertNotIn('kill "$leftover_pid"', takeover["args"][-1])
        self.assertNotIn('kill -9 "$leftover_pid"', takeover["args"][-1])

    def test_copy_refusal_records_cleanup_without_receiver_proof_as_unconfirmed(self) -> None:
        self.fixture["rsync_status"] = 23
        self.sync_fixture()
        result = self.command(call_id="copy-without-cleanup-proof",
                              assigned_adapter=True)
        self.assertEqual(result.returncode, 75, result.stdout)
        self.assert_wire("declined", "copy")
        self.assertFalse(self.claim_file.exists())
        self.assertFalse(any("select_leftovers()" in event["args"][-1] for event in self.events_for("ssh")))
        rows = [cast(dict[str, object], json.loads(line))
                for path in (self.root / "buildlog").glob("*/*.jsonl")
                for line in path.read_text().splitlines()]
        attempt, = (row for row in rows if row.get("kind") == "ssh_attempt"
                    and row.get("call_id") == "copy-without-cleanup-proof")
        self.assertEqual(attempt["cleanup"], "unconfirmed")
        self.assertIsNone(attempt["unresolved_count"])

    def test_copy_refusal_with_lost_clearance_keeps_takeover_read_only(self) -> None:
        _, holder = self.install_fixed_folder_ssh(drop_clearance=True)
        self.copy_refusal_stub(12, "copies: /mirror/hana: busy; held by a live claim", "rsync error: code 12")
        self.fixture["cleanup_lines"] = ["leftovers=1", "rc=0"]
        self.sync_fixture()
        stub = self.bin_directory / "command-stub"
        observed = self.stub_directory / "copy-observation"
        pending_starts = shlex.quote(str(self.state_directory / "pending-starts"))
        _ = stub.write_text(stub.read_text().replace('    exit "$rsync_status"',
            f"    cat {pending_starts}/* > {shlex.quote(str(observed))}\n" + '    exit "$rsync_status"'))

        result = self.process_command()

        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assert_wire("lost", "cleanup_unconfirmed")
        self.assertEqual(holder.read_text(), "clearance lost")
        self.assertEqual(len(self.events_for("rsync")), 1)
        self.assertEqual(self.leftover_events(), [])
        claim = claim_state.read_run(self.claim_file)
        assert not isinstance(claim, claim_state.NoRun)
        paths = claim_state.StatePaths(self.state_directory, "mac")
        pending = claim_state.claim_pending_start(paths, self.claim_file, claim)
        self.clear_events()

        retry = self.command(subprocess_cli=True)

        self.assertEqual(retry.returncode, 75, retry.stdout + retry.stderr)
        self.assert_wire("declined", "busy")
        self.assertTrue(self.claim_file.exists())
        self.assertEqual(self.events_for("rsync"), [])
        given = self.remote_claim()
        self.assertEqual((given["pid"], given["proc_start"]), (claim["pid"], claim["proc_start"]))
        takeover, = self.leftover_events()
        self.assertNotIn('kill "$leftover_pid"', takeover["args"][-1])
        self.assertNotIn('kill -9 "$leftover_pid"', takeover["args"][-1])
        self.assertEqual(observed.read_text(), offload.MIRROR_OBSERVATION_ONLY)
        self.assertEqual(pending.read_text(), offload.MIRROR_OBSERVATION_ONLY)

    def test_copy_refusal_keeps_rsync_stderr_in_output_and_the_result(self) -> None:
        self.copy_refusal_stub(23, "rsync: destination denied", "rsync error: code 23")

        result = self.command()

        self.assert_declined(result, "copy: rsync: rsync: destination denied; rsync error: code 23")
        self.assert_claimed_commands()
        self.assertEqual(len(self.events_for("rsync")), 1)
        self.assert_probe_and_settlement_use_the_same_fence()

        self.assertNotIn("holder", self.wire_result())
        self.assertFalse((self.state_directory / "mirror-busy-hana.until").exists())

    def test_a_busy_mirror_lease_copy_names_the_holder(self) -> None:
        self.assert_busy_mirror_copy_names_the_holder("mirror lease")

    def test_a_busy_mirror_process_check_copy_names_the_holder(self) -> None:
        self.assert_busy_mirror_copy_names_the_holder("mirror process check")

    def test_tracked_script_transfer_keeps_the_failed_command_error(self) -> None:
        controller = offload.ProcessController()
        config = eligibility.read_config(self.config_path)
        commands: list[list[str]] = []

        def capture(arguments: Sequence[str],
                    deadline: command_capture.CommandDeadline = command_capture.NO_COMMAND_TIME_LIMIT) -> command_capture.CapturedCommandResult:
            del deadline
            argv = list(arguments)
            commands.append(argv)
            if argv[0] == "rsync":
                return offload.CommandOutput(23, "", "rsync: config denied\n")
            if "ls-files" in argv:
                return offload.CommandOutput(0, "scripts/mac_test/linux_runner.py\0", "")
            if "rev-parse" in argv:
                return offload.CommandOutput(0, "fixture-commit\n", "")
            return offload.CommandOutput(0, "", "")

        parity: offload.PublicToolParity = {"rustc": "fixture", "nextest": "fixture",
                                           "mend": "fixture", "scripts_commit": "fixture-commit"}
        with mock.patch.object(controller, "capture", side_effect=capture), \
                mock.patch.object(offload, "expected_linux_parity", return_value=parity):
            copied = offload.copy_tracked_scripts(controller, config)

        self.assertFalse(copied)
        self.assertEqual(controller.copy_failure_detail, "copy: rsync: rsync: config denied")
        self.assertEqual(commands[-1][0], "rsync")
        self.assertIn("--compress", commands[-1])
        self.assertIn("-rlpc", commands[-1])

    def test_tracked_script_stamp_fails_when_the_ssh_stub_exits_zero(self) -> None:
        controller = offload.ProcessController()
        config = eligibility.read_config(self.config_path)
        ssh = self.root / "stamp-ssh"
        home = self.root / "stamp-home"
        home.mkdir()
        _ = ssh.write_text("#!/bin/bash\n/bin/sh -c \"${!#}\"\nexit 0\n")
        ssh.chmod(0o755)

        def capture(arguments: Sequence[str], _deadline: command_capture.CommandDeadline) -> offload.CommandOutput:
            if arguments[0] == "ssh":
                result = subprocess.run([str(ssh), *arguments[1:]], env={**os.environ, "HOME": str(home)},
                                        capture_output=True, text=True, check=False, timeout=5)
                self.assertEqual(result.returncode, 0)
                return offload.CommandOutput(result.returncode, result.stdout, result.stderr)
            if "ls-files" in arguments:
                return offload.CommandOutput(0, "scripts/mac_test/linux_runner.py\0", "")
            if "rev-parse" in arguments:
                return offload.CommandOutput(0, "fixture-commit\n", "")
            return offload.CommandOutput(0, "", "")

        parity: offload.PublicToolParity = {"rustc": "fixture", "nextest": "fixture",
                                           "mend": "fixture", "scripts_commit": "fixture-commit"}
        with (mock.patch.object(controller, "capture", side_effect=capture),
              mock.patch.object(offload, "expected_linux_parity", return_value=parity)):
            self.assertFalse(offload.copy_tracked_scripts(controller, config))
            self.assertIn(".build-target-script-commit", controller.copy_failure_detail)
            (home / ".claude").mkdir()
            self.assertTrue(offload.copy_tracked_scripts(controller, config))
        self.assertEqual((home / ".claude/.build-target-script-commit").read_text(), "fixture-commit\n")

    def test_each_mac_verb_keeps_arguments_and_names_its_claim(self) -> None:
        hold_fixture_offload_folder(self, self.root / "build/hana/mac")
        self.write_portable_workspace()
        self.config["mac_skip.hana"] = "test(skip-this)"
        self.sync_config()
        for verb in ("nextest", "check", "clippy", "mend-check", "doc"):
            with self.subTest(verb=verb):
                words = ("--workspace", "--all-features")
                if verb == "nextest":
                    result = self.command(*words, verb=verb)
                    self.assertEqual(result.returncode, 0, result.stdout)
                    remote = self.remote_lint_event()["args"][-1]
                    # The local claim is read by rsync before remote execution.
                    held = self.events_for("rsync")[-1]
                    self.assertTrue(held["claimed"])
                    self.assertEqual(held.get("what"), f"{verb} hana")
                else:
                    with mock.patch.dict(os.environ, self.environment, clear=True):
                        config = eligibility.read_config(self.config_path)
                        request = offload.OffloadRequest(self.repository, "hana", "call-17",
                            offload.NO_RESULT_FILE, words, owner="verify", holder_session="fixture", verb=verb)
                        remote = offload.remote_test_command(config, request, HANA)
                        claim = offload.claim_arguments(request, config)
                    self.assertEqual(claim[claim.index("--what") + 1], f"{verb} hana")
                sent, _ = split_mac_run_command(remote)
                position = sent.index("~/.claude/scripts/lint/lint")
                self.assertEqual(sent[position + 1:], [verb, *words])
                if verb == "doc":
                    self.assertIn("LINT_CONFIG_FORCE=1", sent[:position])

    def test_no_package_names_the_mac_claim_for_the_workspace(self) -> None:
        self.use_fixture_probe()
        self.write_portable_workspace()
        result = self.command("--workspace", verb="check", package="")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.events_for("rsync")[-1].get("what"), "check workspace")

    def test_exit_four_is_no_tests_only_for_nextest(self) -> None:
        hold_fixture_offload_folder(self, self.root / "build/hana/mac")
        self.write_portable_workspace()
        self.fixture["run_status_line"] = "mac_exit=4"
        self.sync_fixture()
        for verb in ("check", "clippy", "mend-check", "doc", "nextest"):
            with self.subTest(verb=verb):
                if verb == "check":
                    result = self.command("--workspace", verb=verb)
                    status, output = result.returncode, result.stdout
                else:
                    controller = offload.ProcessController()
                    request = offload.OffloadRequest(self.repository, "hana", "call-17",
                        offload.ResultFile(self.result_path), ("--workspace",),
                        owner="verify", holder_session="fixture", verb=verb)
                    with (
                        mock.patch.dict(os.environ, self.environment, clear=True),
                        mock.patch.object(offload, "probe_mac", return_value=offload.ProbeSnapshot(120, "Mac")),
                        mock.patch.object(offload, "copy_tree_with_key", return_value=offload.CopiedTree(offload.UNAVAILABLE_TREE_KEY)),
                        mock.patch.object(copies, "register_remote"),
                        mock.patch.object(offload, "release_claim"),
                        mock.patch.object(controller, "stream_mac_run", return_value=offload.ReportedMacStatus(4, offload.CleanupKept())),
                        redirect_stdout(io.StringIO()) as captured,
                    ):
                        config = eligibility.read_config(self.config_path)
                        outcome = offload.claimed_run(controller, config, request, HANA, time.monotonic())
                        status = offload.write_result(outcome, request.result, verb=verb)
                    output = captured.getvalue()
                if verb == "nextest":
                    self.assertEqual(status, 75, output)
                    self.assertIn("mac_test: no test matched on the Mac; running on natedev instead", output)
                    self.assert_wire("declined", "no_tests")
                else:
                    self.assertEqual(status, 4, output)
                    self.assertIn("fix the finding in the local worktree", output)
                    self.assertNotIn("only a test", output)
                    self.assert_wire("failed", "")

    def test_non_test_verbs_never_apply_nextest_skip_words_or_start_a_copy(self) -> None:
        hold_fixture_offload_folder(self, self.root / "build/hana/mac")
        self.write_portable_workspace()
        self.config["mac_skip.hana"] = "test(skip-this)"
        self.sync_config()
        for verb in ("check", "clippy", "mend-check", "doc"):
            with self.subTest(verb=verb):
                if verb == "check":
                    result = self.command("-E", "leave-this-argument", verb=verb)
                    self.assertEqual(result.returncode, 0, result.stdout)
                    remote = self.remote_lint_event()["args"][-1]
                    self.assertFalse(self.events_for("rsync")[-1].get("copy_claim"))
                else:
                    with mock.patch.dict(os.environ, self.environment, clear=True):
                        config = eligibility.read_config(self.config_path)
                        request = offload.OffloadRequest(self.repository, "hana", "call-17",
                            offload.NO_RESULT_FILE, ("-E", "leave-this-argument"),
                            owner="verify", holder_session="fixture", verb=verb)
                        remote = offload.remote_test_command(config, request, HANA)
                        claim = offload.claim_arguments(request, config)
                    self.assertNotIn("--copy", claim)
                self.assertIn("-E leave-this-argument", remote)
                self.assertNotIn("skip-this", remote)
                for option in ("copy", "filter"):
                    with self.subTest(option=option):
                        result = invoke_cli(offload, offload.main, ["run", "--repo-root", str(self.repository),
                            "--call-id", "call-17", "--verb", verb,
                            "--copy" if option == "copy" else "--filter-run"], self.environment, self.root,
                            environment_lock=caller_admission(self, self.root, self.environment).loop_access)
                        self.assertEqual(result.returncode, 2, result.stdout)

    def test_linux_only_workspace_member_declines_a_workspace_build_before_claim(self) -> None:
        self.write_portable_workspace()
        self.config["linux_only.hana"] = "portable"
        self.sync_config()
        for verb in ("build",):
            with self.subTest(verb=verb):
                self.assert_declined(self.command("--workspace", verb=verb, package=""), "linux_only")
        self.assertEqual(self.events_for("ssh"), [])
        self.assertEqual(self.events_for("rsync"), [])

    def test_named_package_is_checked_alone_and_compile_verbs_ignore_linux_only(self) -> None:
        # linux_only keeps the named package's tests and builds off the Mac; a package that depends on it still builds.
        # check, lint and doc only compile, and only the Mac compiles macOS code, so linux_only never applies to them.
        self.write_portable_workspace()
        _ = (self.repository / "Cargo.toml").write_text('[workspace]\nmembers=["portable", "linux-part"]\n')
        member = self.repository / "linux-part"
        member.mkdir(exist_ok=True)
        _ = (member / "Cargo.toml").write_text('[package]\nname="linux-part"\nversion="0.1.0"\n')
        with (self.repository / "portable/Cargo.toml").open("a") as output:
            _ = output.write('[dependencies]\nlinux-part={path="../linux-part"}\n')
        self.config["linux_only.hana"] = "linux-part"
        self.sync_config()
        config = eligibility.read_config(self.config_path)
        compile_verbs: tuple[eligibility.MacVerb, ...] = ("check", "clippy", "mend-check", "doc")
        for verb in (*compile_verbs, "nextest", "build"):
            with self.subTest(verb=verb):
                self.assertIsInstance(eligibility.mac_step_eligibility(config, self.repository, "portable", verb),
                                      eligibility.KnownRepository)
                for package in ("linux-part", ""):
                    policy = eligibility.mac_step_eligibility(config, self.repository, package, verb)
                    if verb in compile_verbs:
                        self.assertIsInstance(policy, eligibility.KnownRepository)
                    else:
                        self.assertEqual(policy, eligibility.IneligibleMacStep("linux_only"))
                if verb not in compile_verbs:
                    self.assert_declined(self.command(verb=verb, package="linux-part"), "linux_only")
                    self.assert_declined(self.command("--workspace", verb=verb, package=""), "linux_only")
        self.assertEqual(self.events_for("ssh"), [])
        self.assertEqual(self.events_for("rsync"), [])
        self.assertEqual(eligibility.mac_step_eligibility(config, self.repository, "linux-part", "clippy", kind="example"),
                         eligibility.IneligibleMacStep("linux_only"))
        result = self.command(verb="clippy", package="linux-part")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self.events_for("rsync")), 1)
        _ = self.config.pop("linux_only.hana")
        self.sync_config()
        config = eligibility.read_config(self.config_path)
        self.assertIsInstance(eligibility.mac_step_eligibility(config, self.repository, "linux-part", "clippy"),
                              eligibility.KnownRepository)
        _ = write_config_fixture(self.config_path.with_name("build_targets.conf"), "lanes.mac.hana=0\n")
        self.assertEqual(eligibility.mac_step_eligibility(config, self.repository, "linux-part", "clippy"),
                         eligibility.IneligibleMacStep("repo"))

    def test_workspace_test_with_a_linux_only_member_declines_before_claim(self) -> None:
        self.write_portable_workspace()
        self.config["linux_only.hana"] = "portable"
        self.sync_config()
        self.assert_declined(self.command("--workspace", package=""), "linux_only")

        nested = self.repository / "nested"
        nested.mkdir()
        _ = (nested / "Cargo.toml").write_text('[workspace]\n[package]\nname="inner"\nversion="0.1.0"\n')
        self.config["linux_only.hana"] = "inner"
        self.sync_config()
        assignment = self.assignment_options(self.repository, "nextest", self.config_path, ())
        result = invoke_cli(offload, offload.main, [
            "run", "--repo-root", str(self.repository), "--call-id", "nested", "--result", str(self.result_path),
            *assignment, "--", "--workspace",
        ], self.environment, nested, combined_output=True,
            environment_lock=caller_admission(self, self.root, self.environment).loop_access)
        self.end_fixture_placements()
        self.assert_declined(result, "linux_only")
        self.assertEqual(self.events_for("ssh"), [])
        self.assertEqual(self.events_for("rsync"), [])

    def test_implicit_linux_member_blocks_workspace_verbs_through_target_and_shared_dependencies(self) -> None:
        for section in ("dependencies", "dev-dependencies", "build-dependencies", 'target.\'cfg(unix)\'.dependencies'):
            with self.subTest(section=section):
                self.write_portable_workspace()
                _ = (self.repository / "Cargo.toml").write_text(
                    '[workspace]\nmembers=["portable"]\n[workspace.dependencies]\nimplicit={path="implicit"}\n')
                member = self.repository / "implicit"
                member.mkdir(exist_ok=True)
                _ = (member / "Cargo.toml").write_text('[package]\nname="linux-part"\nversion="0.1.0"\n')
                with (self.repository / "portable/Cargo.toml").open("a") as output:
                    _ = output.write(f'[{section}]\nimplicit={{workspace=true}}\n')
                self.config["linux_only.hana"] = "linux-part"
                self.sync_config()
                for verb in ("nextest", "build"):
                    self.assert_declined(self.command("--workspace", verb=verb, package=""), "linux_only")
        self.assertEqual(self.events_for("ssh"), [])
        self.assertEqual(self.events_for("rsync"), [])

    def test_unreadable_implicit_membership_refuses_workspace_before_claim(self) -> None:
        self.write_portable_workspace()
        with (self.repository / "portable/Cargo.toml").open("a") as output:
            _ = output.write('[dependencies]\nmissing={path="../missing"}\n')
        for verb in ("nextest", "build"):
            self.assert_declined(self.command("--workspace", verb=verb, package=""), "repo")
        self.assertEqual(self.events_for("ssh"), [])
        self.assertEqual(self.events_for("rsync"), [])

    def test_doc_copies_the_supplied_snapshot_without_working_tree_ignores(self) -> None:
        self.use_fixture_probe()
        self.write_portable_workspace()
        snapshot = self.root / "staged-doc"
        snapshot.mkdir()
        _ = (snapshot / "Cargo.toml").write_text('[package]\nname="staged"\nversion="0.1.0"\n')
        _ = (self.repository / ".gitignore").write_text("staged-file.rs\n")
        _ = (snapshot / "staged-file.rs").write_text("staged source")
        git_environment = {name: value for name, value in self.environment.items() if not name.startswith("GIT_")}
        git_environment.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", **NO_DETACHED_MAINTENANCE})
        git = ["git", "-C", str(snapshot), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
               "-c", "core.hooksPath=/dev/null"]
        _ = subprocess.run([*git, "init", "-q"], check=True, env=git_environment)
        _ = subprocess.run([*git, "add", "--", "Cargo.toml", "staged-file.rs"], check=True, env=git_environment)
        _ = subprocess.run([*git, "commit", "-qm", "Staged doc source", "--no-gpg-sign"],
                           check=True, env=git_environment)
        snapshot_source = offload.StagedDocSnapshot(snapshot)
        result = self.command("--workspace", verb="doc", source=snapshot_source)
        self.assertEqual(result.returncode, 0, result.stdout)
        copied, = self.events_for("rsync")
        self.assertIn(str(snapshot) + "/", copied["args"])
        self.assertNotIn(str(self.repository) + "/", copied["args"])
        self.assertNotIn("/staged-file.rs", copied.get("exclude", ""))
        self.config["linux_only.hana"] = "staged"
        self.sync_config()
        result = self.command("--workspace", verb="doc", package="", source=snapshot_source)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self.events_for("rsync")), 2)

    def test_remote_test_command_sets_development_deployment_target_before_nextest(self) -> None:
        words = ("--no-fail-fast", "unit_case")
        result = self.command(*words, runner_options=("--run-id", "123:456"))
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")
        remote = self.remote_lint_event()["args"][-1]
        remote_words, _ = split_mac_run_command(remote)
        lint_index = remote_words.index("~/.claude/scripts/lint/lint")
        self.assertIn("MACOSX_DEPLOYMENT_TARGET=14.0", remote_words)
        self.assertIn("BUILDLOG_RUN=123:456", remote_words)
        self.assertLess(remote_words.index("MACOSX_DEPLOYMENT_TARGET=14.0"), lint_index)
        self.assertEqual(remote_words[lint_index + 1 :], ["nextest", *words])

    def test_native_mac_nextest_keeps_the_item_from_the_verify_assignment(self) -> None:
        self.use_fixture_probe()
        options = self.assignment_options(self.repository, "nextest", eligibility.DEFAULT_MAC_SETTINGS, ())
        assignment_file = Path(options[1])
        reply = admission_client.read_assignment(assignment_file)
        assert isinstance(reply, wire.Assignment)
        item = admission_records.ItemRecord("L2467", "PHASE")
        admission_client.write_assignment(assignment_file, replace(reply, item=item))

        result = self.command("unit_case", runner_options=tuple(options))

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")
        remote_words, _ = split_mac_run_command(self.remote_lint_event()["args"][-1])
        lint_index = remote_words.index("~/.claude/scripts/lint/lint")
        self.assertIn("BUILDLOG_ITEM=L2467", remote_words[:lint_index])
        self.assertIn("BUILDLOG_ITEM_SOURCE=PHASE", remote_words[:lint_index])
        self.assertEqual(remote_words[lint_index + 1 :], ["nextest", "unit_case"])

    def test_offload_refuses_the_mirror_descriptor_environment_variable(self) -> None:
        name = "COPIES_MIRROR_LEASE_FDS"
        self.environment[name] = ""
        result = self.command(runner_options=("--env", name), separate_stderr=True)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stderr, f"offload: --env {name}: the runner sets it; it is not forwarded.\n")
        self.assertEqual(self.events_for("ssh"), [])

    def test_nextest_and_copy_runs_deliver_forwarded_environment_to_the_remote_command(self) -> None:
        self.environment.update({"NO_COLOR": "1", "TERM": "xterm-256color", "TERM_PROGRAM": "verify"})
        for copy in (False, True):
            with self.subTest(copy=copy):
                self.clear_events()
                result = self.command(copy=copy, runner_options=("--env", "NO_COLOR", "--env", "TERM", "--env", "TERM_PROGRAM"))
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assert_wire("passed", "")
                remote, _ = split_mac_run_command(self.remote_lint_event()["args"][-1])
                for name in ("NO_COLOR", "TERM", "TERM_PROGRAM"):
                    self.assertIn(name + "=" + self.environment[name], remote)

    def test_remote_nextest_starts_in_the_nested_workspace(self) -> None:
        self.check_nextest_folder(Path("crates/cargo-style/src/ticket/extension"), "cargo-style-ticket")

    def test_remote_nextest_keeps_the_root_command(self) -> None:
        self.check_nextest_folder(Path("."), "hana")

    def check_nextest_folder(self, relative: Path, package: str) -> None:
        mirror = self.root / "build/hana/mac"
        folder = offload.HeldOffloadFolder(mirror)
        self.addCleanup(offload.offload_fixed_folder.reset, offload.offload_fixed_folder.set(folder))
        for tree in (self.repository, mirror):
            (tree / relative).mkdir(parents=True, exist_ok=True)
            _ = (tree / "Cargo.toml").write_text("[workspace]\n")
            _ = (tree / relative / "Cargo.toml").write_text(
                f'[workspace]\n[package]\nname = "{package}"\nversion = "0.1.0"\n')
        words = ["--workspace", "--lib", "-E", f"package({package})"]
        arguments = offload.parser().parse_args([
            "run", "--repo-root", str(self.repository), "--call-id", "call", "--package", package,
            "--fetch", "output", "--", *words,
        ], namespace=offload.CliArguments())
        with mock.patch.dict(os.environ, self.environment, clear=True):
            with chdir(self.repository / relative):
                request = offload.request_from_arguments(arguments)
            self.assertEqual(request.source_root, self.repository.resolve())
            config = eligibility.read_config(self.config_path)
            repository = eligibility.KnownRepository("hana")
            remote = offload.remote_test_command(config, request, repository, fetch_prepared_by_mirror=True)
            if relative == Path("."):
                self.assertTrue(remote.startswith(f"cd {shlex.quote(str(mirror))} && "))
                self.assertNotIn("cd ./", remote)
        _ = install_nextest_log_writer(self.root)
        lint = self.root / ".claude/scripts/lint/lint"
        lint.parent.mkdir(parents=True, exist_ok=True)
        capture = self.root / "received.json"
        self.write_executable(lint, "import json, os, sys\nfrom pathlib import Path\n"
                              + f"Path({str(capture)!r}).write_text(json.dumps([os.getcwd(), *sys.argv[1:]]))\n")
        result = subprocess.run(["bash", "-c", remote], cwd=self.root, env={
            **self.environment, "HOME": str(self.root), "PATH": os.environ["PATH"],
        }, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(capture.read_text()), [str((mirror / relative).resolve()), "nextest", *words])

    def test_remote_compile_reports_setup_and_uses_the_member_target(self) -> None:
        mirror = self.root / "build/hana/mac"
        mirror.mkdir(parents=True)
        hold_fixture_offload_folder(self, mirror)
        scripts = self.root / ".claude/scripts"
        (scripts / "lib").mkdir(parents=True)
        (scripts / "lib/py").symlink_to(sys.executable)
        (scripts / "lint").mkdir()
        self.write_executable(scripts / "lint/lint", 'import os, sys\n'
                              + 'print(os.environ["CARGO_TARGET_DIR"], os.environ["CARGO_BUILD_BUILD_DIR"])\n'
                              + 'sys.exit(42)\n')
        with mock.patch.dict(os.environ, self.environment, clear=True):
            config = eligibility.read_config(self.config_path)
            for verb in ("check", "doc"):
                with self.subTest(verb=verb):
                    member = mirror / verb
                    request = offload.OffloadRequest(self.repository, "", "call", offload.NO_RESULT_FILE,
                        ("--target-dir", "out"), owner="verify", holder_session="fixture", verb=verb,
                        start_folder=Path(verb))
                    remote = offload.remote_test_command(config, request, HANA)
                    environment = {**self.environment, "HOME": str(self.root), "PATH": os.defpath,
                                   "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
                    missing = subprocess.run(["sh", "-c", remote], cwd=self.root, env=environment,
                                             capture_output=True, text=True, check=True)
                    self.assertEqual(missing.stdout.splitlines(),
                                     [offload.MAC_NEXTTEST_SETUP_FAILURE, "mac_cleanup=skipped"])
                    member.mkdir()
                    result = subprocess.run(["sh", "-c", remote], cwd=self.root, env=environment,
                                            capture_output=True, text=True, check=True)
                    target = member.resolve() / "out"
                    self.assertEqual(result.stdout.splitlines(),
                                     [f"{target} {target}", "mac_exit=42", "mac_cleanup=skipped"], result.stderr)

    def test_mac_nextest_clears_target_values_before_applying_call_values(self) -> None:
        request = offload.OffloadRequest(
            self.repository, "hana", "call", offload.NO_RESULT_FILE, (), owner="verify",
            holder_session="fixture-session", fetch=offload.FetchFolder("output"),
            environment=(("CLICOLOR", "call-value"),))
        folder = offload.HeldOffloadFolder(self.root / "build/hana/mac")
        self.addCleanup(offload.offload_fixed_folder.reset, offload.offload_fixed_folder.set(folder))
        with mock.patch.dict(os.environ, self.environment, clear=True):
            config = eligibility.read_config(self.config_path)
            remote = offload.remote_test_command(config, request, eligibility.KnownRepository("hana"))
            mirror = folder.path
        mirror.mkdir(parents=True, exist_ok=True)
        _ = install_nextest_log_writer(self.root)
        lint = self.root / ".claude/scripts/lint/lint"
        lint.parent.mkdir(parents=True, exist_ok=True)
        capture = self.root / "received-environment.json"
        self.write_executable(lint, "import json, os\nfrom pathlib import Path\n"
                              + f"Path({str(capture)!r}).write_text(json.dumps(dict(os.environ)))\n")
        for shell in ("bash", "zsh"):
            with self.subTest(shell=shell):
                result = subprocess.run([shell, "-c", remote], cwd=self.root, env={
                    **self.environment, "HOME": str(self.root), "PATH": os.environ["PATH"],
                    "NO_COLOR": "target-value", "HANA_TARGET_ONLY": "target-value",
                    "CLICOLOR": "target-value", "LC_TERMINAL": "target-terminal",
                }, capture_output=True, text=True, check=False, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                observed = cast(dict[str, str], json.loads(capture.read_text()))
                self.assertNotIn("NO_COLOR", observed)
                self.assertNotIn("HANA_TARGET_ONLY", observed)
                self.assertEqual(observed["CLICOLOR"], "call-value")
                self.assertEqual(observed["LC_TERMINAL"], "target-terminal")

    def test_mac_cleanup_writes_only_markers_after_the_verdict(self) -> None:
        request = offload.OffloadRequest(
            self.repository, "hana", "call", offload.NO_RESULT_FILE, (), owner="verify", holder_session="fixture-session")
        repository = eligibility.KnownRepository("hana")
        folder = offload.HeldOffloadFolder(self.root / "build/hana/mac")
        self.addCleanup(offload.offload_fixed_folder.reset, offload.offload_fixed_folder.set(folder))
        with mock.patch.dict(os.environ, self.environment, clear=True):
            config = eligibility.read_config(self.config_path)
            cleanup = offload.remote_cleanup_command(config, request, repository)
            mirror = folder.path
        self.assertNotIn(free_space.IMPORTANT_USAGE_KEY, cleanup)
        self.assertNotIn("rm -rf", cleanup)
        self.assertIn("MacRunTrim.LEASED_MIRROR", cleanup)
        # The cleanup hides the error if the mirror is missing.
        for present in (False, True):
            with self.subTest(mirror_present=present):
                if present:
                    mirror.mkdir(parents=True)
                result = subprocess.run(["bash", "-c", "echo mac_exit=42; " + cleanup], cwd=self.root,
                                        env={**self.environment, "HOME": str(self.root), "PATH": os.environ["PATH"]},
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False,
                                        timeout=30)
                verdict, *after = result.stdout.splitlines()
                self.assertEqual(verdict, "mac_exit=42")
                if present:
                    self.assertTrue(after and after[0].startswith("mac_trim="), result.stdout)
                    self.assertTrue(all(line.startswith(("mac_trim=", "mac_cleanup=")) for line in after), result.stdout)
                else:
                    self.assertEqual(after, ["mac_cleanup=1"])

    def test_probe_copy_and_run_arguments_preserve_nextest_words(self) -> None:
        _ = (self.repository / ".gitignore").write_text(
            "generated/\n", encoding="utf-8"
        )
        generated = self.repository / "generated"
        generated.mkdir()
        _ = (generated / "artifact").write_text("ignored\n", encoding="utf-8")
        words = ("-E", FILTER, "--no-fail-fast", "unit_case")
        result = self.command(*words, filter_run=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")
        self.assertFalse(self.claim_file.exists())
        self.assert_claimed_commands()

        events = self.events()
        self.assertEqual([event["command"] for event in events], ["ssh", "rsync", "ssh", "ssh"])
        checkout = Path((self.stub_directory / "fixed-checkout").read_text().strip())
        self.assertEqual(checkout, self.build_root / "hana/mac")
        ssh_arguments = [
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=6",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
            "mac",
        ]
        probe = events[0]["args"]
        self.assertEqual(probe[: len(ssh_arguments)], ssh_arguments)
        probe_script = probe[len(ssh_arguments)]
        for fragment in (
            free_space.IMPORTANT_USAGE_KEY,
            "hostname -s",
        ):
            self.assertIn(fragment, probe_script)
        self.assertNotIn(".local/state/mac-test/test-mirror/hana", probe_script)
        self.assertNotIn("loadavg", probe_script)
        self.assertNotIn("pgrep", probe_script)
        self.assertNotIn("procs", probe_script)
        self.assertNotIn("pmset", probe_script)

        copy = events[1]
        session = (self.environment.get("CLAUDE_CODE_SESSION_ID")
                   or self.environment.get("CODEX_THREAD_ID") or f"pid-{os.getpid()}")
        receiver_argument = next(word for word in copy["args"] if word.startswith("--rsync-path="))
        for fragment in ("run_after_mac_floor_group", "mirror-receive", "dispatch_start_settled=",
                         checkout.as_posix().encode().hex(), copies.quote_shell_path_parts(str(checkout)),
                         shlex.join(["--owner", "verify", "--repository", "hana", "--session", session])):
            self.assertIn(fragment, receiver_argument)
        self.assertIn("--exclude=/mac.keep", copy["args"])
        self.assertEqual(copy["args"][-2:], [f"{self.repository}/", f"mac:{shlex.quote(str(checkout))}/"])
        self.assertEqual(copy.get("exclude"), "/.git\n/target\n/generated/\n/.linux-run.json\n")

        run = events[2]["args"]
        self.assertEqual(run[: len(ssh_arguments)], ssh_arguments)
        raw_events = (self.stub_directory / "events.jsonl").read_text(encoding="utf-8").splitlines()
        raw_run = cast(CommandEvent, json.loads(raw_events[2]))
        launch = next(line for line in raw_run["args"][-1].splitlines() if "copies.py mirror-use " in line)
        wrapper, payload_start, _ = launch.partition(" -- sh -c ")
        self.assertEqual(payload_start, " -- sh -c ")
        launcher, bytecode_mode, script_mode, program, encoded_mirror, *_ = shlex.split(wrapper)
        self.assertEqual([launcher, bytecode_mode, script_mode], ["~/.claude/scripts/lib/py", "-B", "-c"],
                         "the Mac launch must carry the floor lease wrapper")
        self.assertIn("run_after_mac_floor_group(", program)
        self.assertEqual(bytes.fromhex(encoded_mirror).decode(), str(checkout))
        remote = run[-1]
        remote_words, cleanup = split_mac_run_command(remote)
        self.assertIn("mac_cleanup=", cleanup)
        lint_index = remote_words.index("~/.claude/scripts/lint/lint")
        self.assertEqual(
            remote_words[lint_index :],
            ["~/.claude/scripts/lint/lint", "nextest", *words],
        )
        self.assertIn("MACOSX_DEPLOYMENT_TARGET=14.0", remote_words)
        self.assertLess(remote_words.index("MACOSX_DEPLOYMENT_TARGET=14.0"), lint_index)
        self.assertIn("PATH=$HOME/.claude/scripts/mac_test/cargo_gate/bin:$HOME/.claude/scripts/mac_test/run_token_bin:"
                      + "$HOME/.cargo/bin:$PATH", remote_words)
        self.assertIn("BUILDLOG_CALLER=verify-mac", remote_words)
        self.assertIn("BUILDLOG_CALL_ID=call-17", remote_words)
        self.assertIn("BUILDLOG_SYNC=1", remote_words)
        self.assertIn("LINT_SWEEP_BUDGET_GIB=64", remote_words)
        self.assertIn(shlex.quote(FILTER), remote)

        for stats, sent, received, complete in (
            ("Total bytes sent: 1,234\nTotal bytes received: 56\n", 1234, 56, True),
            ("sent 1,234 bytes  received 56 bytes  1.0 bytes/sec\n", 1234, 56, True),
            ("", 0, 0, False),
        ):
            with self.subTest(stats=stats):
                ssh = events[2]
                self.assertIn("claim", ssh)
                assert "claim" in ssh
                claim = ssh["claim"]
                identity = claim_state.ClaimIdentity(claim["claim_id"], claim["episode"], claim["attempt"])
                marker = "dispatch_start_settled=" + offload.pending_start_key(identity) + "\n"
                controller = offload.ProcessController()
                controller.claim_identity = identity
                wire_output = "résultat\nanomaly\nmac_exit=0\nmac_cleanup=0 32715571 59\n" + marker
                copy_process = mock.Mock(communicate=mock.Mock(return_value=(stats.encode(), b"")), returncode=0)
                request = offload.OffloadRequest(self.repository, "hana", "byte-record",
                    offload.NO_RESULT_FILE, words, owner="verify", holder_session="fixture", target="mac")
                with (
                    mock.patch.dict(os.environ, self.environment, clear=True),
                    fixture_ssh_process(wire_output.encode("utf-8"), b"", 0) as run_process,
                    mock.patch.object(subprocess, "Popen", side_effect=[copy_process, run_process]),
                    redirect_stdout(io.StringIO()) as captured,
                ):
                    controller.observe_command(["ssh", *probe], b"free_gib=120\nhost=Mac\nrc=0\n", b"")
                    _ = controller.capture_copy(["rsync", *copy["args"]])
                    outcome = controller.stream_mac_run(["ssh", *ssh["args"]])
                    self.assertIsInstance(outcome, offload.ReportedMacStatus)
                    if not isinstance(outcome, offload.ReportedMacStatus):
                        self.fail("The runner did not send a completion status")
                    self.assertEqual(outcome.status, 0, captured.getvalue())
                with mock.patch.dict(os.environ, self.environment, clear=True):
                    offload.persist_attempt(request, offload.PassedOnMac(0), controller.attempt_evidence, time.monotonic())
                rows = [cast(dict[str, object], json.loads(line))
                        for path in (self.root / "buildlog").glob("*/*.jsonl")
                        for line in path.read_text().splitlines()]
                attempt = [row for row in rows if row.get("kind") == "ssh_attempt"
                           and row.get("call_id") == "byte-record"][-1]
                transfers = cast(list[buildlog_sync.TransferBytes], attempt["transfers"])
                self.assertEqual([entry["operation"] for entry in transfers],
                                 ["ssh_control", "rsync_source", "ssh_run"])
                self.assertEqual(transfers[1], {"operation": "rsync_source", "sent_bytes": sent,
                                               "received_bytes": received, "complete": complete})
                self.assertEqual(transfers[2]["received_bytes"],
                    len(("résultat\nanomaly\nmac_exit=0\nmac_cleanup=0 32715571 59\n" + marker).encode("utf-8")))
                self.assertEqual(attempt["sent_bytes"], sum(entry["sent_bytes"] for entry in transfers))
                self.assertEqual(attempt["received_bytes"], sum(entry["received_bytes"] for entry in transfers))
                self.assertIn("résultat\nanomaly\n", captured.getvalue())
                self.assertNotIn("Total bytes sent", captured.getvalue())

    def test_non_ascii_ignored_directory_is_in_the_exclude_file(self) -> None:
        self.use_fixture_probe()
        _ = (self.repository / ".gitignore").write_text(
            "café/\n", encoding="utf-8"
        )
        ignored_directory = self.repository / "café"
        ignored_directory.mkdir()
        _ = (ignored_directory / "artifact").write_text(
            "ignored\n", encoding="utf-8"
        )
        result = self.command()
        self.assertEqual(result.returncode, 0, result.stdout)
        copy = self.events_for("rsync")[0]
        self.assertIn("/café/\n", copy.get("exclude", ""))

    def test_repository_skip_is_added_to_filter(self) -> None:
        self.config["mac_skip.hana"] = "test(slow) | test(gpu)"
        self.sync_config()
        result = self.command("-E", FILTER, filter_run=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        remote = self.remote_lint_event()["args"][-1]
        remote_words, cleanup = split_mac_run_command(remote)
        self.assertIn("mac_cleanup=", cleanup)
        self.assertIn(f"({FILTER}) & not (test(slow) | test(gpu))", remote_words)
        self.assertNotIn(FILTER, remote_words)

    def test_unwritable_result_destination_returns_internal_error(self) -> None:
        self.result_path: Path = self.root / "missing" / "result"
        with mock.patch.object(offload, "run_offload", return_value=offload.declined("off", time.monotonic())):
            result = self.command()
        self.assertEqual(result.returncode, 75, result.stdout)
        self.assertIn("mac_test: not running on the Mac (off)\n", result.stdout)
        self.assertIn("FileNotFoundError", result.stdout)
        self.assertFalse(self.result_path.exists())


if __name__ == "__main__":
    _ = unittest.main()
