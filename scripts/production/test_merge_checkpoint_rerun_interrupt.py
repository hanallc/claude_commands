"""A killed checkpoint resumes unfinished work using its own merge evidence."""
from __future__ import annotations

from pathlib import Path
from typing import final
from unittest.mock import patch
import shlex
import shutil
import signal
import unittest

from scripts.production import land_queue, land_runs, merge_group_record
from scripts.production.checkpoint_run_test_support import CheckpointRerunFixture, setUpModule as setUpModule
from scripts.production.cli_fixture import process_boundary
from scripts.production.merge_checkpoint_test_support import BatchInputs, DELIVERS, STARTED, STUB, TRIAL, invoke_checkpoint


@final
class CheckpointRerunTests(CheckpointRerunFixture):
    @process_boundary
    def test_interrupted_batch_push_recovers_validation_evidence(self) -> None:
        path = "src/shared.toml"
        middle = "".join(f"key{index} = {index}\n" for index in range(12))
        self.write(self.checkout, path, f"alpha = 0\n{middle}beta = 0\n")
        _ = self.git("add", path)
        _ = self.git("commit", "-m", "Add shared settings")
        initial = self.git("rev-parse", "HEAD")
        _ = self.git("push", "origin", "production", "production:main")
        for tree in (self.unit, self.other):
            _ = self.git("merge", "--ff-only", initial, cwd=tree)
        alpha = self.checkpoint(path, f"alpha = 1\n{middle}beta = 0\n")
        self.assertEqual(self.git("rev-parse", "production", "main", cwd=self.origin).splitlines(), [initial, initial])
        self.assertEqual(self.git("rev-parse", "alpha-branch", cwd=self.origin), alpha)
        alpha_input = self.save_fixture("alpha-input")
        inputs: dict[bool, BatchInputs] = {}
        for partial in (False, True):
            if partial:
                self.restore_fixture(alpha_input)
            beta_path = "src/beta.txt" if partial else path
            self.write(self.other, beta_path, "beta change\n" if partial else f"alpha = 0\n{middle}beta = 1\n")
            _ = self.git("add", beta_path, cwd=self.other)
            _ = self.git("commit", "-m", "Change beta settings", cwd=self.other)
            beta = self.git("rev-parse", "HEAD", cwd=self.other)
            _ = self.git("push", "origin", "beta-branch", cwd=self.other)
            inputs[partial] = self.save_batch_inputs(alpha, beta)

        for interruption in ("beta already published", "unpublished shared file", "published before validator exit",
                             "before beta merge", "showrunner has a local edit"):
            with self.subTest(interruption=interruption):
                beta_already_published = interruption == "beta already published"
                partial = interruption == "before beta merge" or beta_already_published
                published = interruption == "published before validator exit"
                showrunner_is_edited = interruption == "showrunner has a local edit"
                snapshot, alpha, beta = inputs[partial]
                self.restore_fixture(snapshot)
                start = initial
                self.env["GATE_STATE_DIR"] = str(self.root / "merge-gate")
                batch_items = {unit: [
                    unit, "2", commit, "--started", STARTED, "--review-trial", TRIAL,
                    "--delivers", DELIVERS, "--scratch", str(self.state),
                ] for unit, commit in (("alpha", alpha), ("beta", beta))}
                if beta_already_published:
                    self.push = "git"
                    self.production_doc()
                    landed = invoke_checkpoint(["--production", "example", *batch_items["beta"]],
                                               self.env, self.checkout, self.root)
                    self.assertEqual(landed.returncode, 0, landed.stdout + landed.stderr)
                    start = self.git("rev-parse", "HEAD")
                    self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
                self.push = "validate_and_push"
                self.production_doc()
                batch = self.root / "batch.txt"
                lines = [shlex.join(item) for item in batch_items.values()]
                _ = batch.write_text("\n".join(lines) + "\n")
                with patch.dict("os.environ", self.env):
                    for unit, invocation in zip(batch_items, lines, strict=True):
                        land_queue.add(f"{unit} 2", invocation=invocation, destination="example",
                                       branch="production", policy="all", approved_by="fixture-producer")

                merged_marker = self.state / "rerun-merged-alpha"
                merge_wrapper = ""
                if partial:
                    real_git = shutil.which("git")
                    assert real_git is not None
                    # Kill the first run after the alpha merge. Record the merge on recovery.
                    git, checkout, merged = (shlex.quote(word) for word in (real_git, str(self.gate_checkout), alpha))
                    merge_wrapper = f"""#!/bin/sh
eval "last=\\${{$#}}"
if [ "$#" -ge 5 ] && [ "$1" = -C ] && [ "$2" = {checkout} ] && [ "$3" = merge ] && [ "$last" = {merged} ]; then
    index=0
    for word in "$@"; do
        index=$((index + 1))
        if [ "$index" -ge 4 ] && [ "$index" -lt "$#" ] && [ "$word" = --no-ff ]; then
            {git} "$@"
            status=$?
            if [ "$status" -eq 0 ]; then __ON_MERGE__; fi
            exit "$status"
        fi
    done
fi
exec {git} "$@"
"""
                    self.executable(self.bin / "git", merge_wrapper.replace("__ON_MERGE__", 'kill -KILL "$PPID"'))
                cause = "fatal: CI discovery failed after publication"
                formatter_edit = "operator edit\n"
                # The failure names a file of no row, so the whole group fails. A row's own file returns that row.
                self.executable(self.bin / "validate_and_push.sh", STUB + f"""
import signal
first_attempt = state / "first-push-attempt"
if {published!r}:
    raise SystemExit(0)
if not {partial!r} and not first_attempt.is_file():
    first_attempt.touch()
    os.kill(os.getppid(), signal.SIGKILL)
else:
    if {showrunner_is_edited!r}:
        Path({str(self.checkout / path)!r}).write_text({formatter_edit!r})
    print("=== STEP: taplo ===", flush=True)
    print("error: invalid TOML", file=sys.stderr, flush=True)
    print("  ┌─ src/unowned.toml:2:5", file=sys.stderr, flush=True)
    print("!!! VALIDATION FAILED at step: taplo !!!", flush=True)
raise SystemExit(1)
""")
                if published:
                    event_stub = STUB.split('if name == "ssh":', 1)[0]
                    self.executable(self.root / "home-stubs/push_direct.sh", event_stub + f"""
import signal
import subprocess
assert args[0] == "--publish-only"
subprocess.run(["git", "push", "origin", args[1] + ":refs/heads/production"],
               check=True, timeout=TEST_HANG_GUARD_SECS)
print("publication finished", flush=True)
print({cause!r}, file=sys.stderr, flush=True)
os.kill(os.getppid(), signal.SIGKILL)
""")
                args = ["--production", "example", "--batch", str(batch)]
                interrupted = self.invoke(args)
                self.assertEqual(interrupted.returncode, -signal.SIGKILL, interrupted.stdout + interrupted.stderr)
                combined = self.git("rev-parse", "HEAD", cwd=self.gate_checkout)
                self.assertEqual(self.git("rev-parse", "HEAD^2", cwd=self.gate_checkout), alpha if partial else beta)
                self.assertEqual(self.git("rev-parse", "HEAD"), start)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), combined if published else start)
                with patch.dict("os.environ", self.env):
                    claim = land_queue.recover_group()
                    assert claim is not None
                    saved = merge_group_record.load(claim.group_id)
                    results_before = land_runs.last_results()
                self.assertEqual([member.row.commit for member in saved.members], [alpha, beta])
                if partial:
                    self.assertIs(saved.step, merge_group_record.Step.GATING)
                    self.assertEqual(saved.evidence, ())
                else:
                    self.assertIs(saved.step, merge_group_record.Step.PUSHING if published
                                  else merge_group_record.Step.ADDING_ENTRIES)
                    (evidence,) = saved.evidence
                    self.assertTrue(evidence.result.green)
                    self.assertEqual(evidence.commit, combined)
                gate_attempts = len(self.events("checkpoint-test"))
                if partial:
                    self.executable(self.bin / "git", merge_wrapper.replace("__ON_MERGE__", ": > " + shlex.quote(str(merged_marker))))
                resumed_args = ["--production", claim.destination, "--batch", str(claim.batch)]
                # The resumed batch can replace its process image.
                result = self.invoke(resumed_args)
                with patch.dict("os.environ", self.env):
                    recovered = merge_group_record.load(claim.group_id)
                    results_after = land_runs.last_results()
                if partial:
                    self.assertTrue(merged_marker.exists())
                    self.assertEqual(len(self.events("checkpoint-test")), gate_attempts + 1)
                    self.assertTrue(recovered.evidence[0].result.green)
                else:
                    self.assertEqual(len(self.events("checkpoint-test")), gate_attempts)
                    self.assertEqual(recovered.ledger, saved.ledger)
                log_folder = Path(self.env["GATE_STATE_DIR"]) / "groups" / "logs" / claim.group_id
                push_logs = tuple(log_folder.glob(f"merge_{alpha[:7]}_push.log"))
                self.assertEqual(len(push_logs), 1, result.stdout + result.stderr)
                push_log, = push_logs
                if published:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(len(self.events("validate_and_push.sh")), 1)
                    self.assertEqual(len(self.events("push_direct.sh")), 1)
                    self.assertIn(f"publication finished\n{cause}\n", push_log.read_text())
                    self.assertIs(recovered.step, merge_group_record.Step.DONE)
                    self.assertEqual([member.published_tip for member in recovered.members], [combined, combined])
                    self.assertTrue(all(results_after[commit]["landed"] for commit in (alpha, beta)))
                else:
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertEqual(len(self.events("validate_and_push.sh")), 1 if partial else 2)
                    self.assertIn(f"error: invalid TOML — log {push_log}", result.stdout)
                    notices = [line for line in result.stdout.splitlines() if line.startswith("send ")]
                    self.assertEqual([line.split(":", 1)[0] for line in notices],
                                     ["send alpha"] if beta_already_published else ["send alpha", "send beta"])
                    self.assertTrue(all(f"error: invalid TOML — log {push_log}" in line for line in notices))
                    if beta_already_published:
                        self.assertTrue(results_before[beta]["landed"])
                        self.assertEqual(results_after[beta], results_before[beta])
                    else:
                        beta_land = results_after[beta]
                        self.assertEqual((beta_land["unit"], beta_land["landed"], beta_land["step"], beta_land["state"]),
                                         ("beta", False, "push", "failed"))
                        self.assertEqual(beta_land.get("group_id"), claim.group_id)
                    alpha_land = results_after[alpha]
                    self.assertEqual((alpha_land["unit"], alpha_land["landed"], alpha_land["step"], alpha_land["state"]),
                                     ("alpha", False, "push", "failed"))
                    self.assertEqual(alpha_land.get("group_id"), claim.group_id)
                    self.assertIs(recovered.step, merge_group_record.Step.ADDING_ENTRIES)
                    self.assertEqual(self.git("rev-parse", "HEAD"), start)
                    if showrunner_is_edited:
                        self.assertEqual((self.checkout / path).read_text(), formatter_edit)
                        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.gate_checkout), combined)
                    self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)


if __name__ == "__main__":
    _ = unittest.main()
