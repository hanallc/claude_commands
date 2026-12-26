#!/usr/bin/env python3
"""Check each installed cargo-berth hook wrapper after an install."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from typing import cast

from scripts.berth.tests.installed_front_end import (
    INSTALL_SCRIPT,
    POST_BASH_HOOK,
    PRE_EDIT_HOOK,
    SCRIPTS_ROOT,
    SESSION_START_HOOK,
    InstalledFrontEndFixture,
)
from scripts.lib import berth_release


class HookWrapperTests(InstalledFrontEndFixture):
    """Assert the wrapper contract and the installer that publishes it."""

    def test_installed_engine_hook_renders_the_exact_session_id_contract(self) -> None:
        fixture = self.new_scratch_post_tool_use_repository(2)
        self.addCleanup(fixture.temporary_directory.cleanup)
        exact_detail = (
            "STOP: `cargo-berth hook post-tool-use` requires valid JSON, tool_name "
            "Bash, a session_id of 1 to 256 characters with no control characters, "
            "and a cwd that is a string when it is present. Run `cargo-berth drift "
            "--reservation <id> --json` by hand."
        )
        engine_call = ["hook", "post-tool-use"]

        accepted = self.run_installed_engine_hook(
            fixture,
            session_id="é" * 256,
        )
        self.assertEqual(accepted.process.returncode, 0)
        self.assertEqual(accepted.cargo_berth_calls, [engine_call])
        accepted_rendering = accepted.process.stdout + accepted.process.stderr
        self.assertNotIn(
            "cargo-berth rejected an invalid PostToolUse payload",
            accepted_rendering,
        )
        self.assertNotIn(exact_detail, accepted_rendering)

        rejected_session_ids = (
            ("257 multibyte characters", "é" * 257),
            ("control character", "fixture\x1fsession"),
        )
        for fixture_name, session_id in rejected_session_ids:
            with self.subTest(fixture=fixture_name):
                rejected = self.run_installed_engine_hook(
                    fixture,
                    session_id=session_id,
                )
                self.assertEqual(rejected.process.returncode, 0)
                self.assertEqual(rejected.cargo_berth_calls, [engine_call])
                self.assertEqual(
                    self.rendered_post_tool_use_detail(rejected.process.stdout),
                    exact_detail,
                )
                decoded = cast(
                    dict[str, object], json.loads(rejected.process.stdout)
                )
                self.assertEqual(
                    decoded["systemMessage"],
                    "cargo-berth rejected an invalid PostToolUse payload.",
                )

    def test_codex_shell_hook_claims_a_write_and_reports_a_held_file(self) -> None:
        """With the real engine, a write is claimed and a read is not. A held file is a notice, another cause is a stop."""
        fixture = self.new_scratch_post_tool_use_repository(2)
        self.addCleanup(fixture.temporary_directory.cleanup)
        repository = fixture.repository_root
        run_directory = self.fixture_root / "run"
        run_directory.mkdir()
        environment = {**self.base_environment, "CARGO_BERTH_SESSION_ID": "fixture-worker",
                       "UNIT_RUN_DIR": str(run_directory)}
        _ = environment.pop("CLAUDE_CODE_SESSION_ID", None)

        def after_command(thread: str = "fixture-thread") -> dict[str, object]:
            completed = subprocess.run(
                [str(SCRIPTS_ROOT / "hooks/post-tool-use-berth.py")],
                input=json.dumps(self.post_bash_payload_for(repository, thread)),
                capture_output=True, text=True, env=environment, cwd=repository, check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            return cast(dict[str, object], json.loads(completed.stdout)) if completed.stdout else {}

        def reservations() -> object:
            return self.engine_command(repository, ["board", "--json"])["reservations"]

        self.assertEqual((after_command(), reservations()), ({}, []))
        _ = (repository / "src/lib.rs").write_text("pub fn changed() {}\n", encoding="utf-8")
        self.assertIn("cargo-berth reserved src/lib.rs", str(after_command()["systemMessage"]))
        claimed = reservations()
        self.assertEqual(len(cast(list[object], claimed)), 1)
        # The released file is still changed. A read must not claim it again.
        for reservation in cast(list[str], claimed):
            reply = self.engine_command(repository, ["release", reservation, "--json"],
                                        expected_exit_codes=(0, berth_release.RELEASE_OPEN), session_id="fixture-worker")
            if reply["exit_code"] == berth_release.RELEASE_OPEN:
                self.assertGreaterEqual(cast(int, reply["output_contract_version"]), berth_release.RELEASE_STATE_CONTRACT)
        released = reservations()
        self.assertEqual((after_command(), reservations()), ({}, released))
        # A write after the release is claimed again, also when a read came first.
        _ = (repository / "src/lib.rs").write_text("pub fn changed_again() {}\n", encoding="utf-8")
        self.assertEqual(after_command(), {})
        claimed_again = reservations()
        self.assertEqual(len(cast(list[object], claimed_again)), 2)
        self.assertEqual((after_command(), reservations()), ({}, claimed_again))

        # A kept and an abandoned release count too. The next session writes the file again, and the hook claims it.
        for number, option in enumerate(("--keep-work", "--abandon")):
            with self.subTest(option=option):
                live = cast(list[str], reservations())[-1]
                _ = self.engine_command(repository, ["release", live, option, "--why", "The fixture ends.", "--json"],
                                        session_id="fixture-worker")
                count = len(cast(list[object], reservations()))
                _ = (repository / "src/lib.rs").write_text(f"pub fn next_session_{number}() {{}}\n", encoding="utf-8")
                self.assertEqual(after_command(f"fixture-thread-{number}"), {})
                self.assertEqual(len(cast(list[object], reservations())), count + 1)

        holder = self.fixture_root / "holder"
        _ = self.git_command(repository, ["worktree", "add", "--quiet", "-b", "holder", str(holder)])
        _ = (holder / "src/held.rs").write_text("pub fn held() {}\n", encoding="utf-8")
        _ = self.engine_command(holder, ["claim", "src/held.rs", "--json"], session_id="fixture-holder")
        held = reservations()
        _ = (repository / "src/held.rs").write_text("pub fn other() {}\n", encoding="utf-8")
        for command in ("write", "first read", "second read"):
            with self.subTest(command=command):
                answer = after_command()
                self.assertNotIn("decision", answer)
                self.assertNotIn("continue", answer)
                if command == "write":
                    report = str(answer["hookSpecificOutput"])
                    self.assertIn("src/held.rs", report)
                    self.assertIn("Continue your work.", report)
                else:
                    # The session got the notice for this holder. A read gives no second notice.
                    self.assertEqual(answer, {})
                self.assertEqual(reservations(), held)

        # Two reservations of the worktree can own the next file, so cargo-berth cannot attribute it. This stop stays.
        (repository / "src/held.rs").unlink()
        for path in ("src/first.rs", "src/second.rs"):
            _ = self.engine_command(repository, ["claim", path, "--json"], session_id="fixture-worker")
        _ = (repository / "src/unheld.rs").write_text("pub fn unheld() {}\n", encoding="utf-8")
        answer = after_command()
        self.assertEqual(answer.get("decision"), "block", answer)
        self.assertIn("DRIFT ATTRIBUTION REQUIRED", str(answer["reason"]))

    def test_every_wrapper_states_its_own_binary_absent_failure(self) -> None:
        """Each wrapper's answer when there is no engine to ask.

        This is the one text the front end produces on its own, so it is the one
        behavior that cannot move into the engine and the only reason this file
        still runs a hook. `tests/front_end_corpus.rs` names this test as what
        replaced the three frozen `-missing-validator` entries, so the three
        shapes asserted here are the ones those entries froze: the pre-edit
        wrapper fails closed on exit 2 with its refusal on standard error, and
        the other two exit 0 with a static repair notice as a protocol object on
        standard output.
        """

        engineless_path = os.pathsep.join(
            directory
            for directory in self.base_environment["PATH"].split(os.pathsep)
            if not (Path(directory) / "cargo-berth").exists()
        )
        self.assertIsNone(shutil.which("cargo-berth", path=engineless_path))

        cases = (
            (PRE_EDIT_HOOK, self.pre_edit_payload(), 2, True),
            (POST_BASH_HOOK, self.post_bash_payload(), 0, False),
            (SESSION_START_HOOK, self.session_start_payload(), 0, False),
        )
        for hook, payload, expected_exit_code, states_on_stderr in cases:
            with self.subTest(hook=hook.name):
                environment = {**self.base_environment, "PATH": engineless_path}
                completed = subprocess.run(
                    [str(hook)],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    env=environment,
                    check=False,
                )
                self.assertEqual(completed.returncode, expected_exit_code)
                stated = completed.stderr if states_on_stderr else completed.stdout
                unused = completed.stdout if states_on_stderr else completed.stderr
                self.assertEqual(unused, "")
                self.assertIn("cargo-berth", stated)
                self.assertIn("not on PATH", stated)

                if states_on_stderr:
                    self.assertTrue(
                        stated.startswith("cargo-berth refused this edit hook request: ")
                    )
                    continue

                published = cast(dict[str, object], json.loads(stated))
                self.assertEqual(
                    published["systemMessage"],
                    "cargo-berth hook installation needs repair.",
                )
                specific = cast(dict[str, object], published["hookSpecificOutput"])
                self.assertEqual(
                    specific["hookEventName"],
                    "PostToolUse" if hook is POST_BASH_HOOK else "SessionStart",
                )
                self.assertIn(
                    "not on PATH", cast(str, specific["additionalContext"])
                )

    def test_pre_edit_wrapper_honors_the_bypass_before_reaching_the_engine(self) -> None:
        """CARGO_BERTH_BYPASS=1 allows the edit even when the engine would hang.

        The wrapper ends in `exec`, so once the engine is reached nothing can time
        it out; the bypass has to be decided before that. The allow must still be
        audited: a pending-bypass marker naming the editing action lands in the
        common git directory for the next journal write to import. The same holds
        with no engine on PATH at all.
        """

        repository_root = self.fixture_root / "bypass-repository"
        repository_root.mkdir()
        _ = self.git_command(repository_root, ["init", "--quiet"])
        hanging_engine_directory = self.fixture_root / "hanging-engine"
        hanging_engine_directory.mkdir()
        hanging_engine = hanging_engine_directory / "cargo-berth"
        _ = hanging_engine.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
        hanging_engine.chmod(0o755)
        hanging_path = os.pathsep.join(
            [str(hanging_engine_directory), self.base_environment["PATH"]]
        )
        engineless_path = os.pathsep.join(
            directory
            for directory in self.base_environment["PATH"].split(os.pathsep)
            if not (Path(directory) / "cargo-berth").exists()
        )
        payload = {**self.pre_edit_payload(), "cwd": str(repository_root)}

        for case_name, path in (
            ("hanging engine", hanging_path),
            ("no engine", engineless_path),
        ):
            with self.subTest(case=case_name):
                environment = {
                    **self.base_environment,
                    "PATH": path,
                    "CARGO_BERTH_BYPASS": "1",
                }
                completed = subprocess.run(
                    [str(PRE_EDIT_HOOK)],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    env=environment,
                    cwd=repository_root,
                    check=False,
                    timeout=5,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(completed.stderr, "")
                published = cast(dict[str, object], json.loads(completed.stdout))
                self.assertEqual(
                    published["systemMessage"],
                    "cargo-berth was bypassed for this edit by CARGO_BERTH_BYPASS=1.",
                )
                specific = cast(dict[str, object], published["hookSpecificOutput"])
                self.assertEqual(specific["hookEventName"], "PreToolUse")
                self.assertEqual(specific["permissionDecision"], "allow")
                self.assertIn(
                    "CARGO_BERTH_BYPASS=1",
                    cast(str, specific["permissionDecisionReason"]),
                )

        markers = sorted((repository_root / ".git").glob("cargo-berth-pending-bypass-*.json"))
        self.assertEqual(len(markers), 2)
        for marker in markers:
            with self.subTest(marker=marker.name):
                self.assertTrue(marker.name.startswith("cargo-berth-pending-bypass-edit-"))
                decoded = cast(dict[str, object], json.loads(marker.read_text(encoding="utf-8")))
                self.assertEqual(decoded["action"], "editing")
                cause = cast(dict[str, object], decoded["cause"])
                self.assertEqual(cause["kind"], "environment_override")
                self.assertTrue(cast(str, cause["bypassed_merge"]).startswith("edit-hook-"))
                occurrence_time = cast(dict[str, object], decoded["occurrence_time"])
                self.assertIn(occurrence_time["status"], ("known", "unavailable"))

    def test_installer_arms_rollback_after_complete_prior_backups(self) -> None:
        source = INSTALL_SCRIPT.read_text(encoding="utf-8")
        cleanup_trap = source.index("trap cleanup_staging EXIT HUP INT TERM")
        binary_backup = source.index(
            'cp -p -- "$binary_path" "$staging_directory/previous-cargo-berth"'
        )
        rollback_trap = source.index("trap rollback_installation EXIT HUP INT TERM")
        engine_build = source.index("step='engine build'")
        binary_publication = source.index("binary_publication_state=ReplacementStarted")

        self.assertLess(cleanup_trap, binary_backup)
        self.assertLess(binary_backup, rollback_trap)
        self.assertLess(rollback_trap, engine_build)
        self.assertLess(engine_build, binary_publication)
        self.assertIn(
            "if [[ $installed -eq 0 && $binary_publication_state == ReplacementStarted ]]",
            source,
        )
        self.assertIn(
            'cp -p -- "$staging_directory/previous-cargo-berth" "$binary_path"',
            source,
        )

        for retired_generated_artifact in (
            "staged_generated",
            "previous-generated",
            "generated_publication_state",
            "generated_existed",
            "consumer_artifacts",
            "py_compile",
        ):
            with self.subTest(retired=retired_generated_artifact):
                self.assertNotIn(retired_generated_artifact, source)


if __name__ == "__main__":
    _ = unittest.main()
