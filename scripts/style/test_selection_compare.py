"""Test selection comparison against private copies of a unit."""

from __future__ import annotations

import io
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from typing import Literal, cast, override
from unittest import mock

from scripts.copies import copies
from scripts.lib import conf_reads
from scripts.lib.git_blob import git_blob_id
from scripts.production import staff
from scripts.production.staff_test_support import isolated_staff_file
from scripts.style import selection_compare, style_config, style_ledger, style_next_adapter, style_plan, style_proposals, style_reader, style_stage_times
from scripts.style.ledger_test_support import DEFAULT_STYLE_ASSIGNMENTS, ticket_owner_id
from scripts.style.style_plan_test_support import CLASS_RULES, StylePlanFixture, install_unconfigured_board
from scripts.style.style_selection_compare_support import (
    ComparisonPath, ComparisonReport, ComparisonResult, ComparisonStatus, ComparisonTrial, ScopeReadings,
    Scenario, SelectionEffects, Trial, TrialReply, restore_python_memo, save_python_memo, summarize_trials,
)


def files_in(root: Path) -> dict[Path, bytes | str]:
    return {path: str(path.readlink()) if path.is_symlink() else path.read_bytes()
            for path in root.rglob("*") if path.is_symlink() or path.is_file()}


class SelectionProcessTests(unittest.TestCase):
    def test_a_stop_during_spawn_reaps_the_child(self) -> None:
        popen = subprocess.Popen[str]
        children: list[subprocess.Popen[str]] = []

        def reap(child: subprocess.Popen[str]) -> None:
            with child:
                child.kill()

        def spawn(command: list[str], *, env: dict[str, str], stdout: int, stderr: int,
                  text: bool, start_new_session: bool) -> subprocess.Popen[str]:
            child = popen(command, env=env, stdout=stdout, stderr=stderr,
                          text=text, start_new_session=start_new_session)
            children.append(child)
            self.addCleanup(reap, child)
            signal.raise_signal(signal.SIGTERM)
            return child

        with (selection_compare.stop_on_signal(), mock.patch.object(subprocess, "Popen", side_effect=spawn),
              self.assertRaises(selection_compare.SelectionInterrupted) as stopped):
            _ = selection_compare.selection_process([sys.executable, "-c", "import signal; signal.pause()"],
                                                    dict(os.environ))
        self.assertEqual(stopped.exception.signum, signal.SIGTERM)
        self.assertEqual([child.returncode for child in children], [-signal.SIGKILL])


class LiveStaffRecordTests(unittest.TestCase):
    def test_a_replaced_record_with_the_original_bytes_counts_as_changed(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            record = Path(folder) / "staff.json"
            with isolated_staff_file(record, {}):
                original = b'{"schema": 2, "rows": []}\n'
                _ = record.write_bytes(original)
                with selection_compare.live_staff_record() as live:
                    self.assertFalse(live.changed())
                    for contents in (b"{}", original):
                        replacement = record.with_suffix(".new")
                        _ = replacement.write_bytes(contents)
                        _ = replacement.replace(record)
                    self.assertEqual(record.read_bytes(), original)
                    self.assertTrue(live.changed())
                    record.unlink()
                    with self.assertRaisesRegex(ValueError, "inconclusive: cannot read the live staff record"):
                        _ = live.changed()

    def test_compare_refuses_remote_staff_before_reading_a_record(self) -> None:
        with (mock.patch.object(staff, "is_owner", return_value=False),
              mock.patch.object(staff, "record_path") as record_path,
              mock.patch.object(selection_compare, "_bubblewrap", return_value="fixture-bwrap"),
              redirect_stderr(io.StringIO()) as errors):
            code = selection_compare.main(["run", "--repo", ".", "--unit", "names"])
        self.assertEqual(code, 2)
        self.assertIn("selection requires a local staff authority", errors.getvalue())
        record_path.assert_not_called()


class SelectionBatchTests(unittest.TestCase):
    def run_batch(self, attempts: Iterable[tuple[ComparisonStatus, ComparisonPath | None]],
                  *options: str) -> tuple[int, ComparisonReport, list[selection_compare.CaptureStart]]:
        replies = iter(attempts)
        starts: list[selection_compare.CaptureStart] = []

        def compare(_repo: Path, _unit: str, start: selection_compare.CaptureStart,
                    _run: selection_compare.SelectionRunner) -> tuple[str, ComparisonResult]:
            starts.append(start)
            status, path = next(replies)
            paths: list[ComparisonPath] = [] if path is None else [path]
            python: ComparisonTrial = {"seconds": 1.25, "memory_peak_bytes": 100,
                                       "reply_kind": "unknown", "refill_paths": paths}
            rust: ComparisonTrial = {**python, "seconds": 0.5, "memory_peak_bytes": 80}
            return "", {"stamp": "2026-12-05T20:00:00-05:00", "tip": "head", "status": status,
                        "python": python, "rust": rust}

        with (tempfile.TemporaryDirectory() as folder,
              mock.patch.object(selection_compare, "compare_trials", new=compare)):
            path = Path(folder) / "batch.json"
            code = selection_compare.main(["batch", "--repo", ".", "--unit", "names", "--report", str(path), *options])
            return code, cast(ComparisonReport, json.loads(path.read_text())), starts

    def test_batch_stops_at_first_difference(self) -> None:
        code, report, starts = self.run_batch([("staff changed", None), ("differ", None)])
        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "differ")
        self.assertEqual(starts, [selection_compare.CaptureStart.NEW_WORK] * 2)
        self.assertEqual([entry["status"] for entry in report["runs"]], ["staff changed", "differ"])
        self.assertEqual(report["staff_changed"], 1)
        self.assertEqual(report["totals"]["new-work"], {"same": 0, "differ": 1, "unresolved": 0})
        self.assertEqual(report["totals"]["resume"], {"same": 0, "differ": 0, "unresolved": 0})

    def test_batch_retries_staff_changes_without_counting_them(self) -> None:
        attempts: list[tuple[ComparisonStatus, ComparisonPath | None]] = [
            ("staff changed", None), ("same", "new-work"), ("same", "new-work"),
            ("same", "resume"), ("staff changed", None), ("same", "resume"),
        ]
        code, report, starts = self.run_batch(attempts, "--trials", "2", "--staff-retries", "1")
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "same")
        self.assertEqual(report["staff_changed"], 2)
        self.assertEqual(starts, [selection_compare.CaptureStart.NEW_WORK] * 3
                         + [selection_compare.CaptureStart.CURRENT] * 3)
        self.assertEqual([(entry["path"], entry["number"]) for entry in report["runs"]],
                         [("new-work", 1), ("new-work", 1), ("new-work", 2),
                          ("resume", 1), ("resume", 2), ("resume", 2)])
        self.assertEqual(report["totals"], {
            "new-work": {"same": 2, "differ": 0, "unresolved": 0},
            "resume": {"same": 2, "differ": 0, "unresolved": 0},
        })
        self.assertEqual(report["unresolved"], [])

    def test_batch_reports_retry_exhaustion_and_a_path_that_did_not_run(self) -> None:
        code, report, _ = self.run_batch([("staff changed", None), ("staff changed", None), ("same", "new-work")],
                                         "--trials", "1", "--staff-retries", "1")
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "unresolved")
        self.assertEqual(report["staff_changed"], 2)
        self.assertEqual(report["unresolved"], [
            {"path": "new-work", "number": 1, "reason": "staff retry limit"},
            {"path": "resume", "number": 1, "reason": "path not reached"},
        ])
        self.assertEqual(report["totals"], {
            "new-work": {"same": 0, "differ": 0, "unresolved": 1},
            "resume": {"same": 0, "differ": 0, "unresolved": 1},
        })

    def test_batch_defaults_to_ten_per_path(self) -> None:
        new_work: tuple[ComparisonStatus, ComparisonPath] = ("same", "new-work")
        resume: tuple[ComparisonStatus, ComparisonPath] = ("same", "resume")
        code, report, _ = self.run_batch([new_work] * 10 + [resume] * 10)
        self.assertEqual(code, 0)
        self.assertEqual(report["requested_per_path"], 10)
        self.assertEqual(report["staff_retry_limit"], 2)
        self.assertEqual(len(report["runs"]), 20)
        self.assertEqual(report["totals"]["new-work"]["same"], 10)
        self.assertEqual(report["totals"]["resume"]["same"], 10)

    def test_assignment_with_existing_tickets_does_not_prove_resume(self) -> None:
        trial = selection_compare.SelectionRun(
            SelectionEffects(0, "resume 13\nphase written: 14\n", "", {}, {}), 0.5, 100)
        self.assertEqual(trial.summary(), {"seconds": 0.5, "memory_peak_bytes": 100, "reply_kind": "assigned",
                                           "refill_paths": ["new-work"]})

    def test_trial_counts_an_explicit_resume_reply(self) -> None:
        trial = selection_compare.SelectionRun(SelectionEffects(0, "resume 13\n", "", {}, {}), 0.5, 100)
        self.assertEqual(trial.summary(), {"seconds": 0.5, "memory_peak_bytes": 100, "reply_kind": "resume",
                                           "refill_paths": ["resume"]})


class SelectionCompareFixture(StylePlanFixture):
    @property
    def fixture_configuration(self) -> Path:
        return self.root / "config"

    def configure_selection(self, binary: str) -> str:
        if shutil.which("bwrap") is None:
            self.skipTest("requires bubblewrap")
        rule = self.rule("read")
        for name in CLASS_RULES:
            _ = (self.rule_dir / f"{name}.md").write_text(f"---\ntier: E\n---\n# {name}\n")
        proposals = self.style / "ignored-proposals"
        (proposals / "archive").mkdir(parents=True)
        _ = (self.style / ".gitignore").write_text("/ignored-proposals/\n")
        self.proposals_field(proposals)
        self.sync()
        self.finish_judging()
        version = subprocess.run([binary, "--version"], check=True, capture_output=True, text=True).stdout
        _, crate_version, _, protocol = version.split()
        _ = (self.fixture_configuration / "style_reader.conf").write_text(
            f"reader=python\nselection=python\nmembership=python\n# whole: 1..\nprotocol={protocol}\n"
            + f"# text:\nminimum_version={crate_version}\n")
        style_reader.reset_reader_cache()
        self.addCleanup(style_reader.reset_reader_cache)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"STYLE_READER_BINARY": binary})))
        return rule


class SelectionCaptureTests(StylePlanFixture):
    def test_capture_survives_a_vanished_unrelated_worktree(self) -> None:
        self.proposals_field(self.style / "proposals")
        self.sync()
        temporary = self.root / "temporary-gate"
        _ = self.git("worktree", "add", "-q", "--detach", str(temporary))
        common = self.repo / ".git"
        registrations = common / "worktrees"
        scan = os.scandir
        listed: list[os.DirEntry[str]] | None = None

        @contextmanager
        def scan_during_capture(path: str | os.PathLike[str] | int | None = None) -> Generator[Iterator[os.DirEntry[str]]]:
            nonlocal listed
            directory = Path(path) if isinstance(path, (str, os.PathLike)) else None
            if directory == common and listed is None:
                # Leave the copier with the listing from before Git removed the worktree.
                with scan(registrations) as entries:
                    listed = list(entries)
                _ = self.git("worktree", "remove", str(temporary))
            if directory == registrations and listed is not None:
                yield iter(listed)
            else:
                with scan(path) as entries:
                    yield entries

        with (mock.patch.object(os, "scandir", new=scan_during_capture),
              mock.patch.object(style_reader, "reader_binary", return_value=Path(sys.executable)),
              selection_compare.private_snapshot(self.repo, "names") as (_, saved, _)):
            self.assertFalse(temporary.exists())
            metadata = saved.private_path(saved.capture.root / "before", common)
            self.assertFalse((metadata / "worktrees" / temporary.name).exists())
            for tree in (self.style, self.unit):
                self.assertTrue((metadata / "worktrees" / tree.name / "HEAD").is_file())

    def test_capture_keeps_a_worktree_registration_outside_staff(self) -> None:
        self.proposals_field(self.style / "proposals")
        self.sync()
        unlisted = self.root / "unlisted"
        _ = self.git("worktree", "add", "-q", "--detach", str(unlisted))
        common = self.repo / ".git"
        with (mock.patch.object(style_reader, "reader_binary", return_value=Path(sys.executable)),
              selection_compare.private_snapshot(self.repo, "names") as (_, saved, _)):
            self.assertNotIn(unlisted, {mount.live for mount in saved.checkouts.mounts})
            metadata = saved.private_path(saved.capture.root / "before", common)
            relative = Path("worktrees") / unlisted.name
            self.assertEqual(files_in(metadata / relative),
                             {metadata / path.relative_to(common): data for path, data in files_in(common / relative).items()})


class SelectionCompareTests(SelectionCompareFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        binary = shutil.which("cargo-style")
        if binary is None:
            self.skipTest("requires the installed cargo-style")
        _ = self.configure_selection(binary)

    def command(self) -> str:
        output = io.StringIO()
        with redirect_stdout(output):
            code = selection_compare.main(["run", "--repo", str(self.repo), "--unit", "names"])
        self.assertEqual(code, 0)
        return output.getvalue()

    def test_equal_selection_preserves_the_live_inputs(self) -> None:
        pending = style_ledger.publication_path(self.unit, "pending-sync")
        _ = pending.write_text(self.tip + "\n")
        live = style_ledger.ledger_location(self.repo).database
        connection = self.enterContext(closing(sqlite3.connect(live)))
        self.assertEqual(cast(tuple[str], connection.execute("PRAGMA journal_mode=WAL").fetchone()), ("wal",))
        _ = connection.execute("UPDATE ledger_revision SET revision=3 WHERE id=1")
        connection.commit()
        ledger_files = files_in(live.parent)
        self.assertIn(live.with_suffix(".sqlite-wal"), ledger_files.keys())
        self.assertIn(live.with_suffix(".sqlite-shm"), ledger_files.keys())
        worktrees = (self.repo, self.unit, self.style)
        inputs = {path: files_in(path) for path in worktrees}
        output = self.command()
        self.assertRegex(output, rf" tip {self.tip} python \d+\.\d+ s rust \d+\.\d+ s same\n$")
        self.assertEqual((live.parent / selection_compare.COMPARE_LOG).read_text(), output)
        ledger_after = files_in(live.parent)
        del ledger_after[live.parent / selection_compare.COMPARE_LOG]
        self.assertEqual(ledger_after, ledger_files)
        self.assertEqual({path: files_in(path) for path in worktrees}, inputs)
        with self.subTest(capture="new-work"):
            connection.close()
            self.style_units(tuple(replace(item, open_tickets=2) if item.unit == "names" else item
                                   for item in DEFAULT_STYLE_ASSIGNMENTS))
            target = self.git("commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "Pending sync")
            _ = pending.write_text(target + "\n")
            rule = "global:rust/read.md"
            _ = self.approved_decision(rule, (self.sources[0],), "type")
            with style_ledger.open_ledger(self.repo) as ledger:
                ticket = ledger.next_ticket_id()
                ledger.ticket_add(ticket, ticket_owner_id("names"), "read", "names", "crates/alpha",
                                  [self.sources[1]], [rule])
                ledger.ticket_assign(ticket, self.git("symbolic-ref", "HEAD", cwd=self.unit))
            log = live.parent / selection_compare.COMPARE_LOG
            before = files_in(self.root)
            run_selection = selection_compare.run_selection
            replies: list[str] = []

            def observe(saved: selection_compare.SelectionSnapshot, folder: Path,
                        source: style_config.ReaderSource, bwrap: str) -> selection_compare.SelectionRun:
                result = run_selection(saved, folder, source, bwrap)
                replies.append(result.effects.output)
                return result

            printed = io.StringIO()
            with (mock.patch.object(selection_compare, "run_selection", new=observe), redirect_stdout(printed)):
                code = selection_compare.main(["run", "--repo", str(self.repo), "--unit", "names", "--new-work"])
            self.assertEqual(code, 0)
            self.assertTrue(printed.getvalue().endswith(" same\n"), printed.getvalue())
            self.assertEqual(replies[0], replies[1])
            self.assertIn("phase written:", replies[0])
            self.assertNotIn(f"resume {ticket}", replies[0])
            after = files_in(self.root)
            self.assertEqual(after.pop(log), cast(bytes, before.pop(log)) + printed.getvalue().encode())
            self.assertEqual(after, before)

    def test_different_selection_logs_the_two_replies(self) -> None:
        run_selection = selection_compare.run_selection
        selection_process = selection_compare.selection_process
        proposals = self.style / "ignored-proposals"
        ignored = proposals / "reviewed.md"
        archive = proposals / "archive/closed.md"
        rule = self.rule_dir / "read.md"
        config_repo = self.root / "config-history"
        config_folder = config_repo / "config"
        config_link = self.root / "active-config"
        next_config = self.root / "next-config"
        _ = shutil.copytree(self.fixture_configuration, config_folder)
        _ = shutil.copytree(config_folder, next_config)
        config_link.symlink_to(config_folder, target_is_directory=True)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(config_link)})))
        configuration = config_folder / "style_reader.conf"
        config_text = configuration.read_text()

        def with_protocol(value: int) -> str:
            return "\n".join(f"protocol={value}" if line.startswith("protocol=") else line
                             for line in config_text.splitlines()) + "\n"

        def commit_configuration(message: str) -> None:
            _ = selection_compare.git(config_repo, "add", "--", str(configuration))
            _ = selection_compare.git(config_repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                                      "commit", "--no-gpg-sign", "-m", message)

        _ = selection_compare.git(config_repo, "init", "-q")
        commit_configuration("Set the installed protocol")
        _ = configuration.write_text(with_protocol(0))
        _ = (next_config / configuration.name).write_text(with_protocol(98))
        finding = self.ledger().hold("global:rust/read.md", self.sources[0], 1, "held defect", "restructure",
                                     "before", "after", git_blob_id(rule.read_bytes()), "outside")
        _ = ignored.write_text("# Reviewed\n")
        _ = archive.write_text("# Closed\n")
        original = {path: path.read_bytes() for path in (ignored, archive, rule)}

        def run(saved: selection_compare.SelectionSnapshot, folder: Path,
                source: style_config.ReaderSource, bwrap: str) -> selection_compare.SelectionRun:
            if source == style_config.ReaderSource.RUST:
                for path in original:
                    _ = path.write_text("# Changed after the snapshot\n")
                _ = configuration.write_text(with_protocol(99))
                commit_configuration("Change the configured protocol")
                _ = configuration.write_text(with_protocol(0))
                self.assertEqual(style_config.reader_protocol(), 99)
                config_link.unlink()
                config_link.symlink_to(next_config, target_is_directory=True)
                self.assertEqual(style_config.reader_protocol(), 98)
            private = folder / source.value

            def run_process(command: list[str], environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
                self.assertEqual({path: saved.private_path(private, path).read_bytes() for path in original}, original)
                if source == style_config.ReaderSource.RUST:
                    saved.private_path(private, archive).unlink()
                result = selection_process(command, environment)
                if source == style_config.ReaderSource.RUST:
                    with closing(sqlite3.connect(private / saved.ledger_relative)) as ledger, ledger:
                        evidence = ledger.execute("UPDATE held_findings SET followed_at=?,declaration_gone_at=? WHERE finding_id=?",
                                                  (self.tip, self.tip, finding.finding_id))
                        self.assertEqual(evidence.rowcount, 1)
                return result

            with mock.patch.object(selection_compare, "selection_process", side_effect=run_process):
                result = run_selection(saved, folder, source, bwrap)
            if source == style_config.ReaderSource.RUST:
                effects = result.effects
                return replace(result, effects=replace(effects, output=effects.output + "additional Rust reply\n",
                                                       tables={**effects.tables, "rust_only": [("unexpected",)]}))
            return result

        with mock.patch.object(selection_compare, "run_selection", side_effect=run):
            output = self.command()
        live = style_ledger.ledger_location(self.repo).database.parent
        self.assertTrue(output.endswith(" differ\n"), output)
        self.assertEqual((live / selection_compare.COMPARE_LOG).read_text(), output)
        changes = (live / selection_compare.DIFFERENCES_LOG).read_text()
        self.assertIn(f"tip {self.tip}\nreply output\n", changes)
        self.assertIn("python exit 0: 'phase written: ", changes)
        self.assertIn("additional Rust reply\\n'", changes)
        held_changes = changes.split("table held_findings\n", 1)[1].splitlines()
        self.assertIn(f"{self.tip!r}, {self.tip!r}", held_changes[1])
        self.assertIn("table rust_only\n  python: None\n", changes)
        self.assertIn(f"file {archive}\n  python: b'# Closed\\n'\n  rust: None\n", changes)

    def test_both_trials_see_the_captured_staff_copy_read_only(self) -> None:
        run_selection = selection_compare.run_selection
        selection_process = selection_compare.selection_process
        with tempfile.TemporaryDirectory(prefix="selection-staff-", dir="/tmp") as temporary:
            record = Path(temporary) / "staff.json"
            contents = (self.root / "staff.json").read_bytes()
            _ = record.write_bytes(contents)
            seen: list[style_config.ReaderSource] = []

            def observe(saved: selection_compare.SelectionSnapshot, folder: Path,
                        source: style_config.ReaderSource, bwrap: str) -> selection_compare.SelectionRun:
                if source is style_config.ReaderSource.RUST:
                    replacement = record.with_suffix(".new")
                    _ = replacement.write_bytes(contents + b"\n")
                    _ = replacement.replace(record)
                # The Rust trial reads the captured copy, not the replaced live record.
                expected = contents
                private = folder / source.value

                def probe(command: list[str], environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
                    self.assertEqual(environment["STAFF_FILE"], str(record))
                    view = selection_compare.selection_view(saved, folder, private, source, bwrap)
                    program = (
                        "import errno, os, sys\n"
                        + "from pathlib import Path\n"
                        + "path = Path(os.environ['STAFF_FILE'])\n"
                        + "assert path.read_bytes() == bytes.fromhex(sys.argv[1])\n"
                        + "try:\n    os.close(os.open(path, os.O_WRONLY))\n"
                        + "except OSError as error:\n    assert error.errno == errno.EROFS, error\n"
                        + "else:\n    raise AssertionError('STAFF_FILE is writable')\n"
                    )
                    result = selection_process([*view.mounts, sys.executable, "-c", program, expected.hex()],
                                               environment)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    seen.append(source)
                    return selection_process(command, environment)

                with mock.patch.object(selection_compare, "selection_process", new=probe):
                    return run_selection(saved, folder, source, bwrap)

            with (mock.patch.dict(os.environ, {"STAFF_FILE": str(record)}),
                  mock.patch.object(selection_compare, "run_selection", new=observe)):
                self.assertTrue(self.command().endswith(" same\n"))
            self.assertEqual(seen, [style_config.ReaderSource.PYTHON, style_config.ReaderSource.RUST])

    def test_a_staff_replacement_during_the_trials_leaves_a_difference(self) -> None:
        run_selection = selection_compare.run_selection
        record = self.root / "staff.json"

        def changed_reply(saved: selection_compare.SelectionSnapshot, folder: Path,
                          source: style_config.ReaderSource, bwrap: str) -> selection_compare.SelectionRun:
            result = run_selection(saved, folder, source, bwrap)
            if source is style_config.ReaderSource.RUST:
                replacement = record.with_suffix(".new")
                _ = replacement.write_bytes(record.read_bytes())
                _ = replacement.replace(record)
                result = replace(result, effects=replace(result.effects, output="different Rust reply\n"))
            return result

        with mock.patch.object(selection_compare, "run_selection", new=changed_reply):
            output = self.command()
        live = style_ledger.ledger_location(self.repo).database.parent
        self.assertTrue(output.endswith(" differ\n"), output)
        self.assertEqual((live / selection_compare.COMPARE_LOG).read_text(), output)
        self.assertIn("different Rust reply", (live / selection_compare.DIFFERENCES_LOG).read_text())

    def test_a_staff_replacement_during_the_capture_counts_as_staff_changed(self) -> None:
        run_selection = selection_compare.run_selection
        record = self.root / "staff.json"

        snapshot = selection_compare.snapshot

        def replaced_during_capture(capture: copies.LiveWorktreeCapture, repo: Path, unit: str,
                                    live: style_ledger.LedgerLocation, staff_file: Path) -> selection_compare.SelectionSnapshot:
            saved = snapshot(capture, repo, unit, live, staff_file)
            replacement = record.with_suffix(".new")
            _ = replacement.write_bytes(record.read_bytes())
            _ = replacement.replace(record)
            return saved

        def changed_reply(saved: selection_compare.SelectionSnapshot, folder: Path,
                          source: style_config.ReaderSource, bwrap: str) -> selection_compare.SelectionRun:
            result = run_selection(saved, folder, source, bwrap)
            if source is style_config.ReaderSource.RUST:
                result = replace(result, effects=replace(result.effects, output="different Rust reply\n"))
            return result

        with (mock.patch.object(selection_compare, "snapshot", new=replaced_during_capture),
              mock.patch.object(selection_compare, "run_selection", new=changed_reply)):
            output = self.command()
        live = style_ledger.ledger_location(self.repo).database.parent
        self.assertTrue(output.endswith(" staff changed\n"), output)
        self.assertEqual((live / selection_compare.COMPARE_LOG).read_text(), output)
        self.assertIn("different Rust reply", (live / selection_compare.DIFFERENCES_LOG).read_text())

    def test_batch_records_each_readers_scope_measurement(self) -> None:
        _ = self.approved_decision("global:rust/read.md", (self.sources[0],), "type")
        report = self.root / "batch.json"
        measured: list[str] = []

        def scope(command: list[str], environment: dict[str, str], metrics: Path) -> subprocess.CompletedProcess[str]:
            measured.append(environment["STYLE_TEST_SELECTION_SOURCE"])
            result = selection_compare.selection_process(command, environment)
            readings: ScopeReadings = {"seconds": len(measured) / 4, "memory_peak": str(len(measured) * 100),
                                       "pids_peak": "10"}
            _ = metrics.write_text(json.dumps(readings))
            return result

        code = selection_compare.main(["batch", "--repo", str(self.repo), "--unit", "names", "--trials", "1",
                                       "--report", str(report)], comparison_scope=scope)
        self.assertEqual(code, 2, report.read_text())
        batch = cast(ComparisonReport, json.loads(report.read_text()))
        new_work, current = batch["runs"]
        self.assertEqual(measured, ["python", "rust", "python", "rust"])
        self.assertEqual(new_work["python"], {"seconds": 0.25, "memory_peak_bytes": 100, "reply_kind": "assigned",
                                              "refill_paths": ["new-work"]})
        self.assertEqual(new_work["rust"], {"seconds": 0.5, "memory_peak_bytes": 200, "reply_kind": "assigned",
                                            "refill_paths": ["new-work"]})
        self.assertEqual(current["path"], "resume")
        self.assertEqual(batch["unresolved"], [{"path": "resume", "number": 1, "reason": "path not reached"}])

    def test_batch_keeps_both_scope_measurements_when_a_reader_fails(self) -> None:
        _ = self.approved_decision("global:rust/read.md", (self.sources[0],), "type")
        report = self.root / "batch.json"
        measured: list[str] = []

        def scope(command: list[str], environment: dict[str, str], metrics: Path) -> subprocess.CompletedProcess[str]:
            measured.append(environment["STYLE_TEST_SELECTION_SOURCE"])
            number = len(measured)
            readings: ScopeReadings = {"seconds": number / 4, "memory_peak": str(number * 100), "pids_peak": "10"}
            _ = metrics.write_text(json.dumps(readings))
            if number in (1, 4):
                return subprocess.CompletedProcess(command, 137, "", "trial scope killed a process\n")
            return selection_compare.selection_process(command, environment)

        code = selection_compare.main(["batch", "--repo", str(self.repo), "--unit", "names", "--trials", "1",
                                       "--report", str(report)], comparison_scope=scope)
        self.assertEqual(code, 2, report.read_text())
        batch = cast(ComparisonReport, json.loads(report.read_text()))
        new_work, current = batch["runs"]
        self.assertEqual(measured, ["python", "rust", "python", "rust"])
        self.assertEqual(batch["status"], "unresolved")
        self.assertEqual([new_work["status"], current["status"]], ["reader failed", "reader failed"])
        self.assertEqual(batch["unresolved"], [
            {"path": "new-work", "number": 1, "reason": "reader failed"},
            {"path": "resume", "number": 1, "reason": "reader failed"},
        ])
        self.assertEqual(batch["totals"], {
            "new-work": {"same": 0, "differ": 0, "unresolved": 1},
            "resume": {"same": 0, "differ": 0, "unresolved": 1},
        })
        for number, reader in enumerate((new_work["python"], new_work["rust"], current["python"], current["rust"]), 1):
            self.assertEqual(reader["seconds"], number / 4)
            self.assertEqual(reader["memory_peak_bytes"], number * 100)
        for reader in (new_work["python"], current["rust"]):
            self.assertEqual(reader["refill_paths"], [])
            self.assertEqual(reader.get("failure"), {"exit_code": 137, "diagnostic": "stderr: trial scope killed a process"})

    def test_batch_keeps_attempts_with_empty_or_broken_scope_measurements(self) -> None:
        _ = self.approved_decision("global:rust/read.md", (self.sources[0],), "type")
        report = self.root / "batch.json"
        measured: list[str] = []

        def scope(command: list[str], environment: dict[str, str], metrics: Path) -> subprocess.CompletedProcess[str]:
            measured.append(environment["STYLE_TEST_SELECTION_SOURCE"])
            number = len(measured)
            if number in (1, 4):
                _ = metrics.write_text("" if number == 1 else '{"seconds": "invalid"}')
                return subprocess.CompletedProcess(command, 137, "", "trial scope killed a process\n")
            readings: ScopeReadings = {"seconds": 0.5, "memory_peak": "200", "pids_peak": "10"}
            _ = metrics.write_text(json.dumps(readings))
            return selection_compare.selection_process(command, environment)

        code = selection_compare.main(["batch", "--repo", str(self.repo), "--unit", "names", "--trials", "1",
                                       "--report", str(report)], comparison_scope=scope)
        self.assertEqual(code, 2, report.read_text())
        batch = cast(ComparisonReport, json.loads(report.read_text()))
        new_work, current = batch["runs"]
        self.assertEqual(measured, ["python", "rust", "python", "rust"])
        self.assertEqual(batch["status"], "unresolved")
        self.assertEqual([new_work["status"], current["status"]], ["reader failed", "reader failed"])
        self.assertEqual(batch["unresolved"], [
            {"path": "new-work", "number": 1, "reason": "reader failed"},
            {"path": "resume", "number": 1, "reason": "reader failed"},
        ])
        for reader in (new_work["python"], current["rust"]):
            self.assertGreater(reader["seconds"], 0)
            self.assertIsNone(reader["memory_peak_bytes"])
            failure = reader.get("failure")
            assert failure is not None
            self.assertEqual(failure["exit_code"], 137)
            self.assertIn("cannot read comparison scope measurements", failure["diagnostic"])
        for reader in (new_work["rust"], current["python"]):
            self.assertEqual(reader["seconds"], 0.5)
            self.assertEqual(reader["memory_peak_bytes"], 200)



def fake_next(repo: Path, database: Path, state_path: Path, ticket_id: str, initial_tip: str) -> None:
    """Reply from the private inputs and remember their tip in the private store."""
    start = time.monotonic()
    decode = style_reader.json_object
    state = decode(cast(object, json.loads(state_path.read_text())))
    branch = style_reader.json_text(decode(state["unit"])["branch"])
    with style_ledger.Ledger(repo, database, access=style_ledger.LedgerAccess.READ_ONLY) as ledger:
        observed = style_next_adapter.live_observation(repo, ledger, str(state["branch_point"]), branch)
        ticket = ledger.ticket_get(ticket_id)
        assigned = [item["id"] for item in ledger.ticket_open(ticket["unit"]) if item["state"] == "assigned"]
        texts = [{"rule": pin.rule_id, "blob": pin.blob} for pin in ledger.pinned_rule_texts(ticket_id)]
    revision = observed.ledger_revision
    assert isinstance(revision, style_next_adapter.PresentLedgerRevision)
    reply: dict[str, object] = {"schema": 1, "observed": {
        "main_tip": observed.main_tip, "synced_tip": observed.synced_tip, "unit_tip": observed.unit_tip,
        "rule_pins": observed.rule_pins, "ledger_revision": {"revision": revision.value},
    }, "notes": [], "families": [], "decisions_read": []}
    if assigned:
        resumed, = assigned
        reply.update({"status": "resume", "ticket": resumed, "effects": []})
        print(json.dumps(reply))
        return
    assert ticket["state"] == "queued", ticket
    elapsed = time.monotonic() - start
    cache = database.with_name("selection.sqlite")
    warm = cache.is_file()
    with closing(sqlite3.connect(cache)) as connection, connection:
        _ = connection.execute("CREATE TABLE IF NOT EXISTS seen (tip TEXT)")
        if observed.unit_tip != initial_tip:
            prior = cast(list[tuple[str]], connection.execute("SELECT tip FROM seen").fetchall())
            assert prior == [(initial_tip,)], prior
        _ = connection.execute("INSERT INTO seen VALUES (?)", (observed.unit_tip,))
    if observed.unit_tip != initial_tip:
        changed = selection_compare.git(repo, "diff", "--name-only", initial_tip, str(observed.unit_tip)).decode().splitlines()
        assert len(changed) == 1 and changed[0].endswith(".rs"), changed
        assert selection_compare.git(repo, "rev-parse", f"{observed.unit_tip}^").decode().strip() == initial_tip
        reply.update({"status": "sync_wait", "count": 0, "reason": "new commit", "effects": []})
    else:
        windows = {path: [{"start": 1, "end": len((repo / path).read_text().splitlines())}] for path in ticket["files"]}
        phase: dict[str, object] = {"rule_texts": texts, "read_windows": windows, "proposal_cells": [], "finding_needs": {},
                                   "held_findings": [], "waived_findings": [], "crate_targets": "library", "review_scope": "production"}
        reply.update({"status": "selected", "ticket": {"id": ticket_id, "phase": phase},
                      "effects": [{"kind": "ticket_assign", "ticket": ticket_id, "branch": branch}]})
        stages: style_stage_times.StageReport = {"schema": 1, "total_seconds": time.monotonic() - start, "stages": [
            {"name": stage, "seconds": elapsed if stage == ("cache" if warm else "facts") else 0.0}
            for stage in style_stage_times.RUST_STAGES]}
        path = Path(os.environ[style_stage_times.STAGE_DIRECTORY]) / f"cargo-style-{os.getpid()}.json"
        _ = path.write_text(json.dumps(stages))
    print(json.dumps(reply))


class SelectionMeasureTests(SelectionCompareFixture):
    def test_measure_runs_each_scenario_and_preserves_the_live_inputs(self) -> None:
        if sys.platform != "linux":
            self.skipTest("requires Linux bubblewrap")
        binary = self.root / "bin" / "cargo-style"
        _ = binary.write_text(f"#!{sys.executable}\n" + "print('cargo-style 0.1.0 protocol 1')\n")
        binary.chmod(0o700)
        _ = install_unconfigured_board(binary.parent, self.repo)
        rule = self.configure_selection(str(binary))
        with style_ledger.open_ledger(self.repo) as ledger:
            ticket = ledger.next_ticket_id()
            ledger.ticket_add(ticket, ticket_owner_id("names"), "read", "names", "crates/alpha", [self.sources[0]], [rule])
        _ = binary.write_text(f"#!{sys.executable}\n"
                              + "import sys\nfrom pathlib import Path\n"
                              + "if sys.argv[1] == '--version':\n    print('cargo-style 0.1.0 protocol 1')\n    sys.exit(0)\n"
                              + f"sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})\n"
                              + "from scripts.style.test_selection_compare import fake_next\n"
                              + "def argument(name):\n    return Path(sys.argv[sys.argv.index(name) + 1])\n"
                              + f"fake_next(argument('--repo'), argument('--ledger'), argument('--state'), {ticket!r}, {self.tip!r})\n")
        read_log = self.root / "caller-config-reads"
        _ = read_log.write_bytes(b"caller\n")
        before = files_in(self.root)
        report = self.root / "measure.json"
        output = io.StringIO()
        memory_peak = 2**20
        peak_tasks = 3
        diagnostics: list[str] = []
        readers: list[str] = []

        def fixture_scope(command: list[str], environment: dict[str, str],
                          metrics: Path) -> subprocess.CompletedProcess[str]:
            readers.append(environment["STYLE_TEST_SELECTION_SOURCE"])
            started = time.monotonic()
            result = selection_compare.selection_process(command, environment)
            if result.returncode not in selection_compare.SELECTION_EXIT_CODES:
                diagnostics.append(result.stderr)
            readings: ScopeReadings = {"seconds": time.monotonic() - started,
                                       "memory_peak": f"{memory_peak}\n", "pids_peak": f"{peak_tasks}\n"}
            _ = metrics.write_text(json.dumps(readings), encoding="utf-8")
            return result

        with redirect_stdout(output), conf_reads.record_reads(read_log):
            code = selection_compare.main(["measure", "--repo", str(self.repo), "--unit", "names",
                                           "--trials", "2", "--report", str(report)], trial_scope=fixture_scope)
        self.assertEqual(code, 0, output.getvalue() + "\n".join(diagnostics))
        after = files_in(self.root)
        del after[report]
        self.assertEqual(after, before)
        result = style_reader.json_object(cast(object, json.loads(report.read_text())))
        scenarios = style_reader.json_object(result["scenarios"])
        self.assertEqual(list(scenarios), ["cold", "no_change", "one_commit", "assign"])
        for scenario, saved in scenarios.items():
            with self.subTest(scenario=scenario):
                group = style_reader.json_object(saved)
                trials = cast(list[Trial], group["trials"])
                self.assertEqual(len(trials), 2)
                self.assertEqual(group["blocked"], {})
                if scenario != "cold":
                    self.assertEqual(style_reader.json_object(group["warmup"])["status"], "ready")
                self.assertRegex(output.getvalue(), rf"(?m)^{scenario} 2 trials median .* (met|missed)$")
            for trial in trials:
                self.assertEqual(trial["memory_peak_bytes"], memory_peak)
                self.assertEqual(trial["peak_tasks"], peak_tasks)
                adapter = trial["adapter_stages"]
                assert isinstance(adapter, list)
                report, = adapter
                adapter_times = {row["name"]: row["seconds"] for row in report["stages"]}
                for stage in ("start", "withdrawal", "proposals", "board", "dirty_paths", "cargo_style", "publication"):
                    self.assertGreater(adapter_times[stage], 0.0, stage)
                self.assertAlmostEqual(sum(adapter_times.values()), report["total_seconds"], places=8)
                self.assertEqual(trial["reply_kind"], "sync_wait" if scenario == "one_commit" else "assigned")
                if scenario == "one_commit":
                    self.assertEqual(trial["rust_stages"], "not measured")
                    continue
                stage_report = trial["rust_stages"]
                assert isinstance(stage_report, list)
                stages = {row["name"]: row["seconds"] for row in stage_report[0]["stages"]}
                self.assertGreater(stages["facts" if scenario == "cold" else "cache"], 0)
        with self.subTest(capture="new-work"):
            with style_ledger.open_ledger(self.repo) as ledger:
                previous = ledger.next_ticket_id()
                ledger.ticket_add(previous, ticket_owner_id("names"), "read", "names", "crates/alpha",
                                  [self.sources[1]], [rule])
                ledger.ticket_assign(previous, self.git("symbolic-ref", "HEAD", cwd=self.unit))
            try:
                before = files_in(self.root)
                new_report = self.root / "new-work.json"
                python_report = self.root / "new-work-python.json"
                readers.clear()
                with (redirect_stdout(output), conf_reads.record_reads(read_log),
                      mock.patch.object(os, "getloadavg", return_value=(3.25, 12.0, 18.0)),
                      mock.patch.object(selection_compare, "private_snapshot",
                                        wraps=selection_compare.private_snapshot) as capture):
                    code = selection_compare.main(["measure", "--repo", str(self.repo), "--unit", "names",
                                                   "--trials", "1", "--warm-trials", "2",
                                                   "--report", str(new_report), "--new-work",
                                                   "--python-report", str(python_report)],
                                                  trial_scope=fixture_scope)
                self.assertEqual(code, 0, output.getvalue() + "\n".join(diagnostics))
                capture.assert_called_once()
                self.assertEqual(readers, ["python", "rust"] * 10)
                measured = style_reader.json_object(cast(object, json.loads(new_report.read_text())))
                cold = style_reader.json_object(style_reader.json_object(measured["scenarios"])["cold"])
                trial, = cast(list[Trial], cold["trials"])
                self.assertEqual(trial["reply_kind"], "assigned")
                self.assertEqual(trial["load_average_1m"], 3.25)
                python_measured = style_reader.json_object(cast(object, json.loads(python_report.read_text())))
                self.assertEqual(python_measured["tip"], measured["tip"])
                self.assertEqual(python_measured["source"], "python")
                for scenario, data in style_reader.json_object(python_measured["scenarios"]).items():
                    with self.subTest(python_scenario=scenario):
                        group = style_reader.json_object(data)
                        if scenario != "cold":
                            warmup = style_reader.json_object(group["warmup"])
                            self.assertEqual(warmup["status"], "ready")
                            self.assertEqual(style_reader.json_object(warmup["trial"])["load_average_1m"], 3.25)
                        trials = cast(list[Trial], group["trials"])
                        self.assertEqual(len(trials), 1 if scenario == "cold" else 2)
                        for trial in trials:
                            self.assertEqual(trial["load_average_1m"], 3.25)
                            self.assertEqual(trial["rust_stages"], "not measured")
                            adapter = trial["adapter_stages"]
                            assert isinstance(adapter, list)
                            stages = {row["name"]: row["seconds"] for row in adapter[0]["stages"]}
                            self.assertGreater(stages["selection"], 0)
                            self.assertGreater(stages["board"], 0)
                            if scenario == "assign":
                                self.assertEqual(trial["reply_kind"], "assigned")
                after = files_in(self.root)
                del after[new_report]
                del after[python_report]
                self.assertEqual(after, before)
            finally:
                with style_ledger.open_ledger(self.repo) as ledger:
                    ledger.ticket_drop(previous)
        with self.subTest(reply="resume"):
            self.check_resumed_publication(ticket, rule)

    def test_python_memo_restores_only_cache_rows(self) -> None:
        captured, warm, memo = (self.root / name for name in ("capture.sqlite", "warm.sqlite", "memo.sqlite"))
        for database, state in ((captured, "capture"), (warm, "warm")):
            with closing(sqlite3.connect(database)) as connection, connection:
                _ = connection.executescript("CREATE TABLE tickets (state TEXT); CREATE TABLE refill_cells (cell TEXT);")
                _ = connection.execute("INSERT INTO tickets VALUES (?)", (state,))
                _ = connection.execute("INSERT INTO refill_cells VALUES (?)", (state,))
        restore_python_memo(captured, memo)
        with closing(sqlite3.connect(captured)) as connection:
            self.assertEqual(connection.execute("SELECT cell FROM refill_cells").fetchall(), [])
        save_python_memo(warm, memo)
        restore_python_memo(captured, memo)
        with closing(sqlite3.connect(captured)) as connection:
            self.assertEqual(connection.execute("SELECT cell FROM refill_cells").fetchall(), [("warm",)])
            self.assertEqual(connection.execute("SELECT state FROM tickets").fetchall(), [("capture",)])

    def check_resumed_publication(self, read_ticket: str, rule: str) -> None:
        source = self.sources[0]
        issue = self.approved_decision(rule, (source,), "type")
        with style_ledger.open_ledger(self.repo) as ledger:
            ledger.ticket_drop(read_ticket)
            ticket = ledger.next_ticket_id()
            finding, = ledger.proposal_findings(issue)
            ledger.ticket_add(ticket, ticket_owner_id("names"), "proposal", "names", "crates/alpha", [source], [rule],
                              proposal=str(issue), finding_ids=(finding.finding_id,))
            ledger.ticket_assign(ticket, self.git("symbolic-ref", "HEAD", cwd=self.unit))
        before = self.plan.read_text()
        run = self.root / "resume-run"
        state = self.root / "resume-state"
        state.mkdir()
        _ = (state / "quota_alert.json").write_text('{"no_worker_mode": true}')
        directory = self.root / "resume-timings"
        progress = [str(style_plan.SCRIPTS / "lib/py"), str(style_plan.SCRIPTS / "direct/progress_history.py")]
        environment = {style_stage_times.STAGE_DIRECTORY: str(directory), "XDG_STATE_HOME": str(state),
                       "STYLE_TEST_SELECTION_SOURCE": "rust"}
        call = style_stage_times.AdapterStageTimes.call
        publication: list[object] = []
        activations: list[tuple[str, tuple[str, ...]]] = []
        active_stage: style_stage_times.AdapterStage | Literal["untimed"] = "untimed"

        def activate_proposal(*arguments: str) -> None:
            activations.append((active_stage, arguments))

        def observe[R, **P](times: style_stage_times.AdapterStageTimes, name: style_stage_times.AdapterStage,
                           action: Callable[P, R], /, *args: P.args, **kwargs: P.kwargs) -> R:
            nonlocal active_stage
            previous_stage = active_stage
            active_stage = name
            try:
                result = call(times, name, action, *args, **kwargs)
            finally:
                active_stage = previous_stage
            if name == "publication":
                publication.append(action)
            return result

        output = io.StringIO()
        with mock.patch.dict(os.environ, environment):
            _ = subprocess.run([*progress, "start-run", "--session-dir", str(run), "--working-dir", str(self.unit),
                                "--main-family", "codex", "--main-model", "fixture", "--main-effort", "low"],
                               cwd=self.unit, capture_output=True, text=True, check=True)
            with (mock.patch.object(style_stage_times.AdapterStageTimes, "call", new=observe),
                  mock.patch.object(style_proposals, "proposal_command", new=activate_proposal),
                  redirect_stdout(output), style_next_adapter.record_next_phase(time.monotonic())):
                code = style_plan.main(["next-phase", "--repo", str(self.repo), "--plan", str(self.plan),
                                        "--unit", "names", "--session-dir", str(run)])
        self.assertEqual(code, 0, output.getvalue())
        self.assertEqual(output.getvalue().splitlines()[-1], f"resume {ticket}")
        plan = self.plan.read_text()
        self.assertNotEqual(plan, before)
        _, separator, phase = plan.partition("\n### Phase ")
        self.assertEqual(separator, "\n### Phase ")
        prompt, = run.glob("phases/*/ticket-work-order.md")
        self.assertIn((separator + phase).strip(), prompt.read_text())
        self.assertIn(style_plan.write_phase, publication)
        self.assertIn(style_plan.restore_ticket_worker, publication)
        self.assertIn(style_ledger.record_refill, publication)
        self.assertEqual(activations, [("publication", ("start", str(issue)))])

    def test_warmup_must_reach_selection_and_leave_cached_rows(self) -> None:
        binary = self.root / "bin" / "cargo-style"
        _ = binary.write_text("#!/bin/sh\nprintf '%s\\n' 'cargo-style 0.1.0 protocol 1'\n")
        binary.chmod(0o700)
        _ = self.configure_selection(str(binary))
        bwrap = shutil.which("bwrap")
        assert bwrap is not None
        for reply, exit_code, status, blocked in (
            ("repair first\n", 0, "blocked", {"repair_first": 1}),
            ("board unavailable: fixture\n", 4, "blocked", {"unavailable": 1}),
            ("resume 1\n", 0, "store unusable", {}),
        ):
            with self.subTest(reply=reply), selection_compare.private_snapshot(self.repo, "names") as (_, saved, _record):
                folder = saved.capture.root
                calls = 0

                def fixture_scope(command: list[str], _environment: dict[str, str],
                                  metrics: Path) -> subprocess.CompletedProcess[str]:
                    nonlocal calls
                    calls += 1
                    readings: ScopeReadings = {"seconds": 0.2, "memory_peak": "1024\n", "pids_peak": "1\n"}
                    _ = metrics.write_text(json.dumps(readings), encoding="utf-8")
                    return subprocess.CompletedProcess(command, exit_code, stdout=reply, stderr="")

                rust = style_config.ReaderSource.RUST
                group = selection_compare.measure_scenario(saved, folder, bwrap, "no_change", 2, 1.0, fixture_scope,
                                                           (rust,))[rust]
                self.assertEqual(calls, 1)
                self.assertIn("warmup", group)
                assert "warmup" in group
                self.assertEqual(group["warmup"]["status"], status)
                self.assertEqual(group["trials"], [])
                self.assertEqual(group["blocked"], blocked)
                self.assertEqual(group["summary"], {"trials": 0, "target_seconds": 1.0, "status": "not reached"})


class SelectionSummaryTests(unittest.TestCase):
    def test_cold_uses_maximum_and_warm_uses_p95_without_blocked_replies(self) -> None:
        def trial(seconds: float, kind: TrialReply, exit_code: int = 0) -> Trial:
            return {"seconds": seconds, "reply_kind": kind, "exit_code": exit_code, "memory_peak_bytes": 1024,
                    "peak_tasks": 1, "load_average_1m": 0.0,
                    "adapter_stages": "not measured", "rust_stages": "not measured", "diagnostic": ""}

        trials = [trial(0.5, "assigned") for _ in range(19)]
        trials += [trial(2.0, "assigned"), trial(4.0, "repair_first"), trial(4.0, "unavailable", 4)]
        expected: dict[Scenario, str] = {"cold": "missed", "no_change": "met", "one_commit": "met", "assign": "met"}
        for scenario, status in expected.items():
            with self.subTest(scenario=scenario):
                self.assertEqual(summarize_trials(trials, 1.0, scenario, 20), {
                    "trials": 20, "median_seconds": 0.5, "p95_seconds": 0.5, "max_seconds": 2.0,
                    "target_seconds": 1.0, "status": status,
                })
        for eligible in (0, 1):
            with self.subTest(eligible=eligible):
                partial = [trial(0.5, "assigned")] * eligible + [trial(0.1, "unavailable", 4)] * (20 - eligible)
                self.assertEqual(summarize_trials(partial, 1.0, "no_change", 20), {
                    "trials": eligible, "requested_trials": 20, "target_seconds": 1.0,
                    "status": "insufficient samples",
                })


if __name__ == "__main__":
    _ = unittest.main()
