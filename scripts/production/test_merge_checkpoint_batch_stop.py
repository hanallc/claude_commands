"""Land ordered checkpoint batches against private Git repositories."""
from __future__ import annotations

from pathlib import Path
from typing import final
from unittest.mock import patch
import subprocess
import unittest

from scripts.lib import code_pin
from scripts.lib.checkout_test_support import write_stdlib_tool
from scripts.production import checkpoint_gate, land_runs, merge_checkpoint
from scripts.production.checkpoint_run_test_support import (
    MergeCheckpointBatchFixture, VALIDATION_STUB, setUpModule as setUpModule,
)
from scripts.production.merge_checkpoint_test_support import STUB, ShowrunnerCheckoutState


@final
class MergeCheckpointBatchTests(MergeCheckpointBatchFixture):
    def test_batch_publication_keeps_showrunner_work_added_during_tests(self) -> None:
        cases = (("dirty files", False), ("diverged tip", False), ("dirty files", True))
        for edit, send_fails in self.batch_cases(cases):
            with self.subTest(edit=edit, send_fails=send_fails):
                self.stub_checkout_messages()
                timeout = "27"
                _ = (self.root / "send.conf").write_text(
                    f"# range: 0.001..\ndelivery_timeout={timeout}\n# range: 0.001..\ncaller_margin_seconds=6\n")
                if send_fails:
                    sender = self.bin / "send.py"
                    self.executable(sender, sender.read_text() + 'print("fixture send failed", file=sys.stderr)\n'
                                    + 'raise SystemExit(1)\n')
                self.push = "validate_and_push"
                self.production_doc()
                start = self.git("rev-parse", "HEAD")
                alpha = self.checkpoint("src/formatter-trigger.txt", "format this\n")
                beta = self.beta_checkpoint("src/beta.txt", "clean beta change\n")
                tested: list[str] = []
                kept: list[ShowrunnerCheckoutState] = []
                run_command = checkpoint_gate.run_test_command

                def run(command: list[str], folder: Path, *, merge_head: str = "",
                        raise_start_errors: bool = False) -> subprocess.CompletedProcess[str]:
                    if command == ["checkpoint-test"]:
                        self.assertEqual(folder, self.gate_checkout)
                        self.assertEqual(self.git("rev-parse", "HEAD"), start)
                        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                        tested.append(self.git("rev-parse", "HEAD", cwd=folder))
                        self.write(self.checkout, "README.md", "Operator draft\n")
                        _ = self.git("add", "README.md")
                        if edit == "diverged tip":
                            _ = self.git("commit", "-m", "Operator commit during tests")
                        else:
                            self.write(self.checkout, "README.md", "Operator unstaged edit\n")
                            self.write(self.checkout, "operator-notes.txt", "Keep these notes\n")
                        kept.append(self.showrunner_state())
                    return run_command(command, folder, merge_head=merge_head, raise_start_errors=raise_start_errors)

                write_stdlib_tool(self.bin / "validate_and_push.sh", VALIDATION_STUB + r'''
import subprocess
Path("src/formatter-trigger.txt").write_text("formatted\n")
subprocess.run(["git", "commit", "-am", "Format alpha"], check=True, timeout=TEST_HANG_GUARD_SECS)
''')
                with patch.object(checkpoint_gate, "run_test_command", side_effect=run):
                    result = self.land_batch([self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)])

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                tested_tip, = tested
                expected_checkout, = kept
                self.assertEqual(self.showrunner_state(), expected_checkout)
                notes = [line for line in result.stdout.splitlines() if line.startswith("showrunner checkout: kept")]
                self.assertEqual(len(notes), 1, result.stdout)
                if edit == "dirty files":
                    self.assertRegex(notes[0], r"(?i)dirty|uncommitted|local changes")
                else:
                    self.assertRegex(notes[0], r"(?i)diverg|ancestor|does not contain|fast.forward")
                    self.assertNotIn(expected_checkout.head,
                                     self.git("rev-list", f"{start}..production", cwd=self.origin).splitlines())
                published = self.git("rev-parse", "production", cwd=self.origin)
                self.assertEqual(self.git("rev-parse", "production^", cwd=self.origin), tested_tip)
                self.assertEqual(self.git("show", "production:src/formatter-trigger.txt", cwd=self.origin), "formatted")
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.gate_checkout), published)
                reason = ("the checkout has local changes" if edit == "dirty files"
                          else f"the checkout cannot fast-forward to {published}")
                message = (f"showrunner checkout {self.checkout} kept at {expected_checkout.head[:7]} "
                           f"(the merged tip is {published[:7]}): {reason}. Clear the cause; the next merge moves it.")
                self.assertEqual(self.events("send.py"), [
                    ["--to", "session:fake-showrunner", "--from", "example", "--text", message, "--timeout", timeout],
                ])
                errors = [line for line in result.stdout.splitlines() if line.startswith("showrunner checkout message:")]
                self.assertEqual(errors, ["showrunner checkout message: send.py: stderr: fixture send failed"]
                                 if send_fails else [])

    def test_a_branch_switch_during_validation_preserves_the_showrunner_checkout(self) -> None:
        for switch in self.batch_cases(("-c operator", "--detach")):
            with self.subTest(switch=switch):
                self.push = "validate_and_push"
                self.production_doc()
                start = self.git("rev-parse", "HEAD")
                alpha = self.checkpoint("src/formatter-trigger.txt", "format this\n")
                beta = self.beta_checkpoint("src/beta.txt", "clean beta change\n")
                # An operator switches the showrunner checkout while validation runs in its copy.
                write_stdlib_tool(self.bin / "validate_and_push.sh", VALIDATION_STUB + r'''
import subprocess
Path("src/formatter-trigger.txt").write_text("formatted\n")
subprocess.run(["git", "commit", "-am", "Format alpha"], check=True, timeout=TEST_HANG_GUARD_SECS)
''' + f'''
subprocess.run(["git", "-C", {str(self.checkout)!r}, "switch", *{switch.split()!r}], check=True, timeout=TEST_HANG_GUARD_SECS)
''')

                result = self.land_batch([self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)])

                self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "production"))
                self.assertNotIn("Format alpha", self.git("log", "--format=%s"))
                self.assertEqual(self.git("branch", "--show-current"), "operator" if switch == "-c operator" else "")
                self.assertNotEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                self.assertEqual(self.git("rev-parse", "HEAD"), start)
                self.assertIn("showrunner checkout: kept", result.stdout)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_branch_switch_after_the_fast_forward_check_keeps_both_branches(self) -> None:
        start = self.git("rev-parse", "HEAD")
        _ = self.git("branch", "operator", start)
        alpha = self.checkpoint()
        beta = self.beta_checkpoint("src/beta.txt", "beta change\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
        pin_before_move = code_pin.pin_before_move

        def switch_branch(checkout: Path) -> code_pin.PinnedCode | None:
            pin = pin_before_move(checkout)
            if checkout == self.checkout:
                _ = self.git("switch", "operator")
            return pin

        with patch.object(code_pin, "pin_before_move", side_effect=switch_branch):
            result = self.land_batch(rows)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("showrunner checkout: kept", result.stdout)
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD"), "operator")
        self.assertEqual(self.git("rev-parse", "HEAD", "production").splitlines(), [start, start])
        self.assertEqual(self.git("status", "--porcelain"), "")
        published = self.git("rev-parse", "production", cwd=self.origin)
        self.assertEqual(self.git("rev-parse", f"{published}^1^2", f"{published}^2").splitlines(), [alpha, beta])

    def test_batch_stop_keeps_the_gate_failure_and_notifies_pending_rows(self) -> None:
        cases = ("invalid result log", "completed later row", "dirty showrunner", "later merge parent")
        for case in self.batch_cases(cases):
            with self.subTest(case=case):
                self.promotions = str(self.promote)
                self.production_doc()
                self.env["GATE_STATE_DIR"] = str(self.root / "merge-gate")
                with patch.dict("os.environ", self.env):
                    results = land_runs.results_path()
                start = self.git("rev-parse", "HEAD")
                alpha = self.checkpoint("crates/alpha-proof/Cargo.toml",
                                        '[package]\nname = "alpha-proof"\nversion = "0.1.0"\n')
                beta = self.beta_checkpoint("src/beta.txt", "clean beta change\n")
                alpha_row = self.batch_line("alpha", "2", alpha)
                beta_row = self.batch_line("beta", "2", beta)
                rows = [alpha_row, beta_row]
                expected = ["send alpha", "send beta"]
                rollback_tip = start
                beta_result: land_runs.LandResult | None = None
                if case == "invalid result log":
                    results.parent.mkdir(parents=True)
                    _ = results.write_bytes(b"\xff\n")
                elif case == "completed later row":
                    with (patch.object(merge_checkpoint, "finish_checkpoint", side_effect=KeyboardInterrupt),
                          self.assertRaises(KeyboardInterrupt)):
                        _ = self.land_batch(rows)
                    completed = self.land_batch([beta_row])
                    self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
                    rollback_tip = self.git("rev-parse", "HEAD")
                    with patch.dict("os.environ", self.env):
                        beta_result = land_runs.last_results()[beta]
                    self.assertTrue(beta_result["landed"])
                    _ = self.push_main_change("crates/alpha-proof/src/lib.rs", "pub fn main_fix() {}\n")
                    (self.state / "events.jsonl").unlink()
                    expected = ["send alpha"]
                elif case == "later merge parent":
                    later = self.checkpoint("src/later.txt", "change outside the package\n")
                    rows.insert(1, self.batch_line("alpha", "3", later))
                    expected.insert(1, "send alpha")
                    with (patch.object(merge_checkpoint, "prepare_checkpoint", side_effect=KeyboardInterrupt),
                          self.assertRaises(KeyboardInterrupt)):
                        _ = self.land_batch(rows)
                    self.assertEqual(self.git("rev-parse", "HEAD^1^2", cwd=self.gate_checkout), later)

                (self.state / "fail-always-test-alpha-proof").touch()
                if case == "dirty showrunner":
                    self.write(self.checkout, "README.md", "Operator draft\n")
                showrunner = self.showrunner_state()
                result = self.land_batch(rows)
                self.assertEqual(self.showrunner_state(), showrunner)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                self.assertEqual([line.split(":", 1)[0] for line in notices], expected, result.stdout)
                self.assertTrue(all("package alpha-proof" in line for line in notices), result.stdout)
                self.assertEqual(self.events("verify.sh"), [["test", "alpha-proof"]])
                self.assertEqual(self.events("checkpoint-test"), [])
                if case == "invalid result log":
                    self.assertEqual(results.read_bytes(), b"\xff\n")
                    self.assertEqual(result.stdout.count("land result: not recorded"), 2)
                    self.assertLess(result.stdout.index(notices[-1]), result.stdout.index("land result: not recorded"))
                elif case == "completed later row":
                    with patch.dict("os.environ", self.env):
                        self.assertEqual(land_runs.last_results()[beta], beta_result)
                elif case == "dirty showrunner":
                    self.assertIn("red: failed — package alpha-proof failed", result.stdout)
                    self.assertEqual((self.checkout / "README.md").read_text(), "Operator draft\n")
                    self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), rollback_tip)
                    self.assertEqual(self.receipts(), [])
                    continue
                elif case == "later merge parent":
                    self.assertIn("this row's tests include no reported red step", notices[1])

                if case == "completed later row":
                    self.assertEqual(self.git("rev-parse", "HEAD"), rollback_tip)
                    self.assertFalse(self.batch_record().exists())
                    (self.state / "fail-always-test-alpha-proof").unlink()
                    next_checkpoint = self.beta_checkpoint("src/independent.txt", "independent beta change\n")
                    next_item = self.land_batch([self.batch_line("beta", "3", next_checkpoint)])
                    self.assertEqual(next_item.returncode, 0, next_item.stdout + next_item.stderr)
                    self.assertEqual(self.git("show", "origin/production:src/independent.txt"), "independent beta change")
                else:
                    self.assert_rolled_back(rollback_tip)
                    next_item = self.land_batch([beta_row])
                    self.assertEqual(next_item.returncode, 0, next_item.stdout + next_item.stderr)
                    _ = self.assert_landed(start, [beta])

    def test_resumed_batch_red_retest_preserves_the_showrunner_checkout(self) -> None:
        for change in self.batch_cases(("dirty file", "operator commit", "clean checkout")):
            with self.subTest(change=change):
                start = self.git("rev-parse", "HEAD")
                alpha = self.checkpoint()
                beta = self.beta_checkpoint("src/beta.txt", "clean beta change\n")
                rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
                with (patch.object(merge_checkpoint, "prepare_checkpoint", side_effect=KeyboardInterrupt),
                      self.assertRaises(KeyboardInterrupt)):
                    _ = self.land_batch(rows)
                initial_tip = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
                showrunner = self.showrunner_state()
                main = self.push_main_change("main-retest.txt", "changes that require a retest\n")
                _ = self.git("update-ref", "refs/heads/main", start, cwd=self.origin)
                self.executable(self.bin / "checkpoint-test", STUB + f'''
import subprocess
if not Path("main-retest.txt").exists():
    subprocess.run(["git", "-C", {str(self.root / "main-fix-writer")!r}, "push", "origin", "main"],
                   check=True, timeout=TEST_HANG_GUARD_SECS)
    raise SystemExit(0)
tested_tip = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, timeout=TEST_HANG_GUARD_SECS)
(state / "retest-tip").write_text(tested_tip.strip())
if {change!r} == "dirty file":
    Path({str(self.checkout / "README.md")!r}).write_text("operator edit\\n")
elif {change!r} == "operator commit":
    subprocess.run(["git", "-C", {str(self.checkout)!r}, "commit", "--allow-empty", "-m", "Operator commit"],
                   check=True, timeout=TEST_HANG_GUARD_SECS)
raise SystemExit(1)
''')

                result = self.land_batch(rows)

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self.events("checkpoint-test"), [[], []])
                tested_tip = (self.state / "retest-tip").read_text()
                self.assertNotEqual(tested_tip, initial_tip)
                self.assertEqual(self.git("rev-parse", f"{tested_tip}^2"), main)
                notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
                self.assertIn("red: failed — merge test 1 failed", result.stdout)
                for notice in notices:
                    self.assertIn("this row's tests include a red step; repair merge test 1", notice)
                    self.assertIn(str(self.state / f"merge_{alpha[:7]}_test.log"), notice)
                if change == "dirty file":
                    self.assertEqual(self.git("rev-parse", "HEAD"), start)
                    self.assertEqual((self.checkout / "README.md").read_text(), "operator edit\n")
                elif change == "operator commit":
                    self.assertEqual(self.git("show", "-s", "--format=%s", "HEAD"), "Operator commit")
                    self.assertEqual(self.git("rev-parse", "HEAD^"), start)
                else:
                    self.assertEqual(self.showrunner_state(), showrunner)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                self.assertEqual(self.receipts(), [])

    def test_a_restart_keeps_an_operator_merge_of_a_pending_row_open(self) -> None:
        start = self.git("rev-parse", "HEAD")
        _ = self.checkpoint("src/alpha.txt", "alpha first change\n", push=False)
        alpha = self.checkpoint("src/beta.txt", "alpha second change\n")
        _ = self.beta_checkpoint("src/alpha.txt", "beta first change\n")
        beta = self.beta_checkpoint("src/beta.txt", "beta second change\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
        untested = self.interrupt_batch_before_row(rows, beta)
        self.assertEqual(self.git("rev-parse", "HEAD^2", cwd=self.gate_checkout), alpha)
        _ = self.git("merge", "--no-ff", "--no-commit", beta)
        self.write(self.checkout, "src/alpha.txt", "operator resolution\n")
        _ = self.git("add", "src/alpha.txt")
        saved_index = (self.checkout / ".git/index").read_bytes()

        result = self.land_batch(rows)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"batch: restart — no test run ended green on {untested}; merge and test again from {start}",
                      result.stdout.splitlines())
        self.assertIn("conflicts: held", result.stdout)
        notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
        self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
        self.assertEqual(self.git("rev-parse", "HEAD"), start)
        self.assertEqual(self.git("rev-parse", "MERGE_HEAD"), beta)
        self.assertEqual((self.checkout / ".git/index").read_bytes(), saved_index)
        self.assertEqual(self.git("show", ":src/alpha.txt"), "operator resolution")
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)

    def test_restarted_batch_captures_row_attribution_before_the_gate(self) -> None:
        start = self.git("rev-parse", "HEAD")
        manifest = "crates/alpha-proof/Cargo.toml"
        alpha = self.checkpoint(manifest, '[package]\nname = "alpha-proof"\n')
        later = self.checkpoint("src/later.txt", "change outside the package\n")
        beta = self.beta_checkpoint("crates/damaged/src/lib.rs", "pub fn beta() {}\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta),
                self.batch_line("alpha", "3", later)]
        untested = self.interrupt_batch_before_row(rows, beta)
        self.assertEqual(self.git("rev-parse", "HEAD^2", cwd=self.gate_checkout), alpha)
        self.executable(self.bin / "verify.sh", STUB + f'''
Path({str(self.gate_checkout / manifest)!r}).write_text("[package]\\n")
raise SystemExit(1)
''')

        result = self.land_batch(rows)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.events("verify.sh"), [["test", "alpha-proof"]])
        notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
        self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta", "send alpha"])
        self.assertIn(f"phase 2 ({alpha[:12]}): this row's tests include a red step", notices[0])
        self.assertIn(f"batch: restart — no test run ended green on {untested}; merge and test again from {start}",
                      result.stdout.splitlines())
        self.assertIn(f"phase 2 ({beta[:12]}): this row's tests include no reported red step", notices[1])
        self.assertIn(f"phase 3 ({later[:12]}): this row's tests include no reported red step", notices[2])
        self.assertEqual(self.git("rev-parse", "HEAD"), start)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)

    def test_fetch_failure_returns_each_current_row_without_writing_results(self) -> None:
        for saved_results in self.batch_cases(("landed row", "invalid log")):
            with self.subTest(saved_results=saved_results):
                alpha = self.checkpoint()
                beta = self.beta_checkpoint("src/beta.txt", "clean beta change\n")
                self.env["GATE_STATE_DIR"] = str(self.root / "merge-gate")
                with patch.dict("os.environ", self.env):
                    results = land_runs.results_path()
                alpha_row = self.batch_line("alpha", "2", alpha)
                if saved_results == "landed row":
                    landed = self.land_batch([alpha_row])
                    self.assertEqual(landed.returncode, 0, landed.stdout + landed.stderr)
                    with patch.dict("os.environ", self.env):
                        self.assertTrue(land_runs.last_results()[alpha]["landed"])
                        self.assertNotIn(beta, land_runs.last_results())
                else:
                    results.parent.mkdir(parents=True)
                    _ = results.write_bytes(b"\xff\n")
                before = results.read_bytes()
                start = self.git("rev-parse", "HEAD")
                _ = self.git("remote", "set-url", "origin", str(self.root / "missing-origin"))

                result = self.land_batch([alpha_row, self.batch_line("beta", "2", beta)])

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                self.assertEqual([line.split(":", 1)[0] for line in notices], ["send alpha", "send beta"])
                for notice in notices:
                    self.assertIn("fetch failed", notice)
                    self.assertIn("send this checkpoint again when origin is available", notice)
                self.assertEqual(results.read_bytes(), before)
                self.assertNotIn("land result: not recorded", result.stdout)
                self.assertEqual(self.git("rev-parse", "HEAD"), start)
                self.assertFalse(self.batch_record().exists())

    def test_single_checkpoint_succeeds_when_the_completion_marker_fails(self) -> None:
        alpha = self.checkpoint(content="alpha change\n")
        touch = Path.touch

        def fail_marker(path: Path, mode: int = 0o666, exist_ok: bool = True) -> None:
            if path.name == "promotion":
                raise PermissionError("fixture cannot write the completion marker")
            touch(path, mode=mode, exist_ok=exist_ok)

        with patch.object(Path, "touch", fail_marker):
            result = self.run_checkpoint(alpha).process
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        tip = self.git("rev-parse", "production", cwd=self.origin)
        success = (f"send alpha: phase 2 published to production as {tip}, not on main; "
                   + "wait for the on-main notice before the next step")
        self.assertEqual([line for line in result.stdout.splitlines() if line.startswith("send ")], [success])
        self.assertIn("fixture cannot write the completion marker", result.stdout)
        with patch.dict("os.environ", self.env):
            landed = land_runs.last_results()[alpha]
        self.assertTrue(landed["landed"])
        self.assertEqual(self.log.read_text().count(f"({alpha}) merged as {tip}"), 1)

        resumed = self.run_checkpoint(alpha).process
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual([line for line in resumed.stdout.splitlines() if line.startswith("send ")], [success])
        self.assertEqual(self.log.read_text().count(f"({alpha}) merged as {tip}"), 1)


if __name__ == "__main__":
    _ = unittest.main()
