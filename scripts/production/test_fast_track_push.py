"""Run fast-track commands against private Git origins and checked tool replies."""
from __future__ import annotations

from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import cast, final
from unittest.mock import patch
import hashlib
import io
import json
import sys
import unittest

from scripts.lib.checkout_test_support import copy_runtime, moving_checkout
from scripts.lib.process_supervisor import run as managed_run
from scripts.lib import conf, main_push_lock
from scripts.lib.git_test_support import commit_repository
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import checkpoint_gate, fast_track, merge_checkpoint, merge_records, production_doc, promotion, staff
from scripts.production.checkpoint_run_test_support import FastTrackFixture
from scripts.production.cli_fixture import process_boundary


@final
class FastTrackTests(FastTrackFixture):
    @process_boundary
    def test_gate_tripwire_markers_prevent_the_push(self) -> None:
        path = "scripts/sample/test_added.py"
        for marker, detail in (("build-tool-calls.jsonl", "a test started real cargo"),
                               ("live-memory-reads.jsonl", "a test read live memory")):
            with self.subTest(marker=marker):
                record = '["/fixture/cargo", "build"]\n' if marker.startswith("build") else '{}\n'
                self.write(self.unit, path, "import os\nfrom pathlib import Path\nimport unittest\n"
                    + "\nclass Fixture(unittest.TestCase):\n    def test_marker(self) -> None:\n"
                    + f"        Path(os.environ['TMPDIR'], {marker!r}).write_text({record!r})\n")
                result = self.fast_track(path)
                self.assert_refused(result, detail)

    def test_origin_main_move_reapplies_and_rechecks_outside_the_push_lock(self) -> None:
        self.change_module()
        concurrent = self.move_main_during_check()
        result = self.fast_track()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        tip = self.git("rev-parse", "refs/heads/main", cwd=self.origin)
        self.assertEqual(self.git("merge-base", "--is-ancestor", concurrent, tip, cwd=self.origin), "")
        self.assertEqual(self.git("show", f"{tip}:concurrent.txt", cwd=self.origin), "another fix")
        checks = self.observations("check")
        self.assertEqual(len(checks), 2, checks)
        self.assertFalse(any(row["lock_held"] for row in checks))
        self.assertEqual(len(self.records()), 1)

    def test_a_checked_fix_reaches_main_when_main_and_the_installed_code_change_during_the_wait(self) -> None:
        installed = self.root / "installed-code"
        installed.mkdir()
        copy_runtime(installed)
        _ = self.git("init", "-q", "-b", "main", cwd=installed)
        _ = self.git("add", "--all", "--force", cwd=installed)
        _ = self.git("commit", "-q", "-m", "installed code", cwd=installed, fixture_trailer=False)
        old = self.git("rev-parse", "HEAD", cwd=installed)
        # The push loads both modules only after the check. Their new versions need a name that the running code has not.
        late = ("the_list", "merge_checkpoint")
        for name in late:
            self.write(installed, f"scripts/production/{name}.py", "from scripts.production.change_review import NewName\n")
        _ = self.git("commit", "-q", "-a", "-m", "new code", cwd=installed, fixture_trailer=False)
        new = self.git("rev-parse", "HEAD", cwd=installed)
        _ = self.git("reset", "-q", "--hard", old, cwd=installed)
        concurrent = self.move_main_during_check()
        self.change_module()
        command = installed / "scripts/production/fast_track.py"
        launcher = f"""import runpy
import subprocess
import sys
from pathlib import Path
sys.path.insert(0, {str(installed)!r})
from scripts.copies import copies

def wait(start):
    move = Path({str(self.control / "move-origin")!r})
    if move.exists():
        assert not [name for name in {late!r} if "scripts.production." + name in sys.modules]
        move.unlink()
        subprocess.run(["git", "-C", {str(self.control / "writer")!r}, "push", "-q", "origin", "HEAD:main"], check=True)
        subprocess.run(["git", "-C", {str(installed)!r}, "reset", "-q", "--hard", {new!r}], check=True)
    print("fixture check passed", flush=True)
    return 0

copies.wait_command_child = wait
sys.argv[0] = {str(command)!r}
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        result = managed_run([sys.executable, "-IB", "-c", launcher, "--unit", "alpha", "--production", self.production_name,
                              "--why", "List 1: repair the sample", "scripts/sample/item.py"],
                             cwd=self.unit, env=self.env, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("fixture check passed"), 2, result.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=installed), new)
        tip = self.git("rev-parse", "refs/heads/main", cwd=self.origin)
        self.assertEqual(self.git("rev-parse", f"{tip}^", cwd=self.origin), concurrent)
        self.assertEqual(len(self.records()), 1)

    def test_a_checkout_that_moves_during_the_start_starts_the_command_again(self) -> None:
        installed = moving_checkout(self.root, "scripts/production/fast_track.py",
                                    "--production, a one-line --why", "new code: --production, a one-line --why")
        old, new = installed.old, installed.new
        file_lock = installed.program.parents[1] / "lib/file_lock.py"
        _ = file_lock.write_text(file_lock.read_text().replace("def recorded(", "def recorded_lock("))
        renamed = commit_repository(installed.program.parents[2], "new name in the lock module")
        for steps, starts, text in (
            ((), 1, "fast-track: --production, a one-line"),
            # The move is between two first imports, so staff.py needs a name that the old atomic_file.py has not.
            ((f"scripts.production.staff {new}",), 2, "fast-track: new code: --production, a one-line"),
            (tuple(f"lock {commit}" for commit in (new, old, new, old)), 4, "moved during each of 4 starts"),
            (("lock fail",), 1, "fast-track: fixture lock failure"),
            (("scripts.production.gate fail",), 1, "fast-track: fixture import failure"),
            ((f"scripts.lib.file_lock {renamed}",), 1, "fast-track: module 'scripts.lib.file_lock' has no attribute 'recorded'"),
        ):
            with self.subTest(steps=steps):
                installed.arrange(*steps)
                result = managed_run([sys.executable, "-I", *installed.arguments("--unit", "alpha", "two words")],
                                     cwd=self.unit, env=self.env, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(text, result.stderr)
                self.assertEqual("Traceback" in result.stderr, text.endswith(("import failure", "'recorded'")), result.stderr)
                rows = installed.starts.read_text().splitlines()
                self.assertEqual(len(rows), starts, rows)
                self.assertEqual(len(set(rows)), 1, "a new start keeps the process id and the arguments")
        self.assertEqual(self.records(), [])

    def test_push_attempt_limit_stops_after_the_configured_number_of_checks(self) -> None:
        self.change_module()
        self.settings["max_push_attempts"] = 1
        self.save_config()
        concurrent = self.move_main_during_check()
        result = self.fast_track()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=self.origin), concurrent)
        self.assertEqual(len(self.observations("check")), 1)
        self.assertEqual(self.records(), [])

    @process_boundary
    def test_aws_module_time_limit_stops_the_import_process_group(self) -> None:
        _ = write_config_fixture(self.config.parent / "cloud_gate.conf", "module_time_limit_s=5\n")
        pid_file = self.root / "check-descendant.pid"
        self.env["FAST_TRACK_DESCENDANT_PID"] = str(pid_file)
        # The alarm is longer than the test deadline.
        self.env["FAST_TRACK_FIXTURE_ALARM_SECS"] = str(2 * TEST_HANG_GUARD_SECS)
        path = "scripts/sample/hang.py"
        self.write(self.unit, path, '''import os
from pathlib import Path
import signal
import subprocess
import sys
child = subprocess.Popen(
    [sys.executable, "-c", "import os, signal; signal.alarm(int(os.environ[\\\"FAST_TRACK_FIXTURE_ALARM_SECS\\\"])); signal.pause()"])
Path(os.environ["FAST_TRACK_DESCENDANT_PID"]).write_text(str(child.pid))
signal.alarm(int(os.environ["FAST_TRACK_FIXTURE_ALARM_SECS"]))
signal.pause()
''')
        result = self.fast_track(path)
        self.assert_refused(result, "still running after 5 s, the module time limit")
        self.assert_check_process_exited(pid_file)

    def test_reruns_after_restore_or_promotion_failure_do_not_push_twice(self) -> None:
        self.enable_promotion()
        self.change_module()
        # The Mac pull cannot fail a promotion now (nate, Dec 11), so the fixture stops the promotion itself.
        stop = checkpoint_gate.Stop("promote", "failed", "fixture promotion failure", "rerun")
        with patch.object(merge_checkpoint, "promote_targets", side_effect=stop):
            first = self.fast_track()
        self.assertEqual(first.returncode, 1, first.stdout + first.stderr)
        tip = self.git("rev-parse", "refs/heads/main", cwd=self.origin)
        self.assertNotEqual(tip, self.initial)
        self.assertEqual(len(self.records()), 1)
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                retry = self.fast_track()
                self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
                self.assertIn(f"already on main at {tip[:7]}", retry.stdout)
                self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=self.origin), tip)
                self.assertEqual(len(self.records()), 1)
        self.assertEqual(len(self.observations("check")), 1)

    def test_pending_outputs_the_pushed_diff_and_review_marks_only_named_snapshot_rows(self) -> None:
        self.change_module()
        pushed = self.fast_track()
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        row, = self.records()
        pending = self.command("--pending", "--unit", "alpha")
        self.assertEqual(pending.returncode, 0, pending.stderr)
        self.assertIn(str(row["commit"]), pending.stdout)
        self.assertIn('VALUE = "after"', pending.stdout)
        self.assertIn("diff --git", pending.stdout)
        self.assertRegex(pending.stdout, r"(?m)^#+ .+")
        foreign = {**row, "unit": "beta", "commit": self.initial,
                   "patch_sha256": hashlib.sha256(b"foreign").hexdigest()}
        later = {**row, "commit": self.initial, "patch_sha256": hashlib.sha256(b"later").hexdigest()}
        with (self.records_dir / "records.jsonl").open("a") as output:
            _ = output.write(json.dumps(foreign) + "\n" + json.dumps(later) + "\n")
        marked = self.command("--mark-reviewed", "--unit", "alpha", "--pass", "7d/1/contract",
                              "--commit", str(row["commit"]))
        self.assertEqual(marked.returncode, 0, marked.stdout + marked.stderr)
        rows = self.records()
        self.assertEqual((rows[0]["review"], rows[0]["review_pass"]), ("reviewed", "7d/1/contract"))
        self.assertEqual([entry["review"] for entry in rows[1:]], ["pending", "pending"])
        pending = self.command("--pending", "--unit", "no-such")
        self.assertEqual((pending.returncode, pending.stdout), (0, ""))


class FastTrackTakeBackTests(unittest.TestCase):
    """List 2607 (Opus read point 4): the record goes only after its entries are off their items."""

    def test_a_failed_take_back_keeps_the_record_and_a_good_one_discards_it(self) -> None:
        from scripts.production import change_review, delivery_store, production_doc

        commit = "a" * 40
        doc = Path("/fixture/production.md")
        for failure in (True, False):
            output, errors = io.StringIO(), io.StringIO()
            with (self.subTest(failure=failure),
                  patch.object(production_doc, "read_production", return_value=SimpleNamespace(doc=doc)),
                  patch.object(change_review, "remove_changes", return_value=["keeper/C1"],
                               side_effect=change_review.ChangeReviewError("list locked") if failure else None) as remove,
                  patch.object(delivery_store, "discard") as discard,
                  redirect_stdout(output), redirect_stderr(errors)):
                fast_track.take_back(commit, "fixture")
                remove.assert_called_once_with(commit, doc)
                if failure:
                    discard.assert_not_called()
                    self.assertIn("its record stays: list locked", errors.getvalue())
                else:
                    discard.assert_called_once_with(commit, commit)
                    self.assertIn("taken off: keeper/C1", output.getvalue())

    def test_mac_records_go_to_natedev_and_a_failure_stops_the_push(self) -> None:
        runner, commit, base = fast_track.GitRunner(), "a" * 40, "b" * 40
        repo, copy = Path.home() / "sample/unit", Path("/build/copy")
        steps = [lambda: fast_track.save_delivery(runner, repo, copy, commit, base, "message"),
                 lambda: fast_track.add_changes(repo, copy, "fixture", commit)]
        words = [["_records", "delivery", commit, base, "~/sample/main", f"mac:{copy}"],
                 ["_records", "changes", commit, "fixture", "~/sample/main"]]
        with (patch.object(staff, "is_owner", return_value=False),
              patch.object(main_push_lock, "common_directory", return_value=Path.home() / "sample/main/.git"),
              patch.object(staff, "record_command", side_effect=[0, 2, 0, 2, 2]) as command):
            for step in steps:
                step()
                with self.assertRaisesRegex(fast_track.Refused, "natedev did not complete"):
                    step()
            errors = io.StringIO()
            with redirect_stderr(errors):
                fast_track.take_back(commit, "fixture")
        self.assertIn("its record stays", errors.getvalue())
        self.assertEqual([found.args[1] for found in command.call_args_list],
                         [words[0], words[0], words[1], words[1], ["_records", "take-back", commit, "fixture"]])

    def test_natedev_reads_the_commit_from_the_mac_copy(self) -> None:
        with TemporaryDirectory() as folder:
            source, checkout = Path(folder) / "source", Path(folder) / "checkout"
            runner = fast_track.GitRunner()
            source.mkdir()
            _ = runner.git(source, "init", "-qb", "main")
            identity = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid")
            _ = runner.git(source, *identity, "commit", "-q", "--allow-empty", "-m", "Base")
            base = runner.git(source, "rev-parse", "HEAD").strip()
            _ = runner.git(source, "clone", "-q", str(source), str(checkout))
            _ = runner.git(source, *identity, "commit", "-q", "--allow-empty", "-m", "Repair the page")
            commit = runner.git(source, "rev-parse", "HEAD").strip()
            with (patch.object(fast_track, "fetch_main"),
                  patch.object(merge_records, "record_delivery", return_value=()) as record):
                self.assertEqual(fast_track.main(["_records", "delivery", commit, base, str(checkout), str(source)]), 0)
            record.assert_called_once_with(checkout, merge_records.DeliveryKind.FAST_TRACK, commit, base, commit, "main",
                                           subject="Repair the page")
            document = Path(folder) / "production.md"
            with (patch.object(production_doc, "read_production", return_value=SimpleNamespace(doc=document)),
                  patch.object(promotion, "add_changes") as changes):
                self.assertEqual(fast_track.main(["_records", "changes", commit, "fixture", str(checkout)]), 0)
            changes.assert_called_once_with(checkout, document, "main", commit)
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(fast_track.main(["_records", "other"]), 2)
        self.assertIn("invalid record step", errors.getvalue())

    def test_a_push_that_never_reached_main_is_taken_back_once_main_moves(self) -> None:
        """List 2607 tip 4: after a failed main read kept the entries, the next reconcile takes them back once."""
        commit, repo, path = "c" * 40, Path("/unit"), Path("/attempts/one.json")
        row = {"unit": "alpha", "repo": str(repo), "commit": commit, "time": "2026-12-10T00:00:00+00:00"}
        attempt = cast(fast_track.PushAttempt, cast(object, {"restore": {"record": row}, "base": "b" * 40,
                                                              "publication": "prepared", "production": "fixture"}))
        runner = fast_track.GitRunner()
        with (patch.object(fast_track, "attempts", return_value=[(path, attempt)]),
              patch.object(fast_track, "read_attempt", return_value=attempt),
              patch.object(fast_track, "record_lock", return_value=nullcontext()),
              patch.object(fast_track, "fetch_main"), patch.object(fast_track, "save_attempt"),
              patch.object(fast_track, "is_on_main", return_value=False),
              patch.object(runner, "git", return_value="d" * 40 + "\n"),
              patch.object(fast_track, "take_back") as take_back):
            for _ in range(2):
                _ = fast_track.reconcile(runner, repo, "alpha", settings_read=cast(conf.ConfigRead, cast(object, None)))
        take_back.assert_called_once_with(commit, "fixture")
        self.assertEqual(attempt["publication"], "not_published")

    def test_a_main_that_cannot_be_read_keeps_the_entries(self) -> None:
        """Opus read tip 2c, point 2: the push can be on main when its reply was lost, so a failed read takes nothing back."""
        def failed(*_arguments: object) -> str:
            raise OSError("network down")

        runner = SimpleNamespace(git=failed)
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertTrue(fast_track.landed_after_all(cast(fast_track.GitRunner, cast(object, runner)), Path("/copy"), "b" * 40))
        self.assertIn("its entries and record stay: network down", errors.getvalue())


if __name__ == "__main__":
    _ = unittest.main()
