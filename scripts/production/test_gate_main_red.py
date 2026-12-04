"""Test nightly notices and retries of the first notice for a red test on main."""

from __future__ import annotations

from contextlib import nullcontext, redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock
from urllib.error import URLError

from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import gate, showrunners


class GateNoticeTests(unittest.TestCase):
    def test_nightly_reports_herdr_rule_changes_and_download_failures(self) -> None:
        saved = b'id = "claude"\nversion = "1"\n'
        job = gate.GateJobResult("fixture", "test_pass.py", 0, 0, "")
        run = gate.GateRun((job,), 0, 0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clone = root / "clone"
            manifest = clone / "scripts/herdr/saved_detection_rules"
            manifest.parent.mkdir(parents=True)
            _ = manifest.write_bytes(saved)
            args = gate.GateArguments(merge_branch="main", nightly_copy_commit="commit")
            cases = (
                ("same", saved, ""),
                ("different", saved.replace(b'"1"', b'"2"'), "Herdr detection rules differ"),
                ("download failed", URLError("fixture offline"), "could not download the Herdr detection rules"),
            )
            for case, downloaded, notice in cases:
                with (self.subTest(case=case),
                      mock.patch.object(gate, "checked_git", side_effect=["commit", "tree"]),
                      mock.patch.object(gate, "nightly_owner", return_value="fixture"),
                      mock.patch.object(gate, "checked_gate_target", return_value="natedev"),
                      mock.patch.object(gate, "gate_suite_target", return_value=nullcontext("natedev")),
                      mock.patch.object(gate, "run_gate_suites", return_value=run),
                      mock.patch.object(gate, "gate_state_dir", return_value=root / "state"),
                      mock.patch.object(gate, "push_nightly_result") as push,
                      mock.patch.object(gate, "record_main_red"),
                      mock.patch.object(gate, "_sweep_nightly_build_folders"),
                      mock.patch("urllib.request.urlopen") as download,
                      redirect_stdout(io.StringIO()) as output):
                    if isinstance(downloaded, URLError):
                        download.side_effect = downloaded
                    else:
                        download.return_value = io.BytesIO(downloaded)
                    self.assertEqual(gate.nightly(args, clone), 0)
                    push.assert_called_once_with(args, run)
                    if notice:
                        self.assertIn(f"Nightly notice: {notice}", output.getvalue())
                    else:
                        self.assertNotIn("Nightly notice:", output.getvalue())
                    download.assert_called_once()

    def test_an_unsent_first_notice_retries_before_the_assignment_window(self) -> None:
        item = gate.MainRunRed("fixture/test_red.py", "builds", "Fixture change.", ("AssertionError: red",))
        main = gate.MainRun("commit", "", "tree", (), (item,))
        job = gate.GateJobResult("fixture", "test_red.py", 1, 0, "")
        run = gate.GateRun((job,), 0, 0)
        failed = "could not tell builds: fixture offline"
        for trigger in ("another main run", "upkeep"):
            with (self.subTest(trigger=trigger), tempfile.TemporaryDirectory() as directory,
                  mock.patch.dict(os.environ, {"CONF_DIR": directory}),
                  mock.patch.object(gate, "gate_state_dir", return_value=Path(directory)),
                  mock.patch.object(gate, "git", return_value=subprocess.CompletedProcess([], 0, stdout="commit\n")),
                  mock.patch.object(gate, "checked_git", return_value=main.commit),
                  mock.patch.object(gate, "_main_run", return_value=main),
                  mock.patch.object(showrunners, "tell", side_effect=[failed, "told builds"]) as tell,
                  redirect_stdout(io.StringIO()) as output):
                repo = Path(directory)
                _ = write_config_fixture(repo / "gate.conf", "nightly_assign_minutes=30\n")
                gate.record_main_red(repo, run)
                path, = (repo / "main-red").glob("*.json")
                first_record = gate.read_main_red(path)
                tell.assert_called_once()

                if trigger == "another main run":
                    gate.record_main_red(repo, run)
                else:
                    self.assertEqual(gate.check_nightly_assignments(), 0)
                self.assertEqual(tell.call_count, 2)
                self.assertEqual(tell.call_args_list[0], tell.call_args_list[1])
                self.assertEqual(first_record.notice, gate.MainRedNotice(item.change, failed))
                saved = gate.read_main_red(path)
                self.assertEqual(saved.notice, gate.MainRedNotice(item.change, failed, accepted=True))
                self.assertIn("Main red notice: told builds", output.getvalue())
                self.assertEqual(gate.check_nightly_assignments(), 0)
                gate.record_main_red(repo, run)
                self.assertEqual(tell.call_count, 2)
