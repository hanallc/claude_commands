"""Check replay output and its read-only inputs."""
from __future__ import annotations

from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from typing import cast
import unittest
from unittest import mock

from scripts.buildlog import index
from scripts.lib.git_test_support import commit_repository
from scripts.production import affected_modules as affected
from scripts.production import affected_report
from scripts.test_times import gate_record
from scripts.test_times.gate_record import module_read_record


class AffectedReportTests(unittest.TestCase):
    def new_repository(self) -> Path:
        folder = Path(self.enterContext(TemporaryDirectory()))
        repo = folder / "repo"
        repo.mkdir()
        _ = affected.git_output(repo, "init", "-q", "-b", "main")
        config = folder / "config"
        config.mkdir()
        _ = (config / "gate.conf").write_text("# text:\nlanding_branches=main\n"
                                             + "# whole: 1..\naffected_tests.extract.processes=1\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(config)})))
        return repo

    def test_replay_uses_the_head_tree_and_reads_the_index_without_updates(self) -> None:
        repo = self.new_repository()
        tests = repo / "scripts" / "checks"
        tests.mkdir(parents=True)
        module = tests / "test_read.py"
        _ = module.write_text("VALUE = 1\n")
        _ = (tests / "test_other.py").write_text("VALUE = 1\n")
        data = repo / "data.txt"
        _ = data.write_text("first\n")
        base = commit_repository(repo, "Create fixture")
        _ = data.write_text("second\n")
        head = commit_repository(repo, "Change fixture input")
        _ = module.write_text("raise RuntimeError('Use only the committed source')\n")
        _ = affected.git_output(repo, "update-ref", "refs/remotes/origin/main", head)
        db = repo.parent / "reads.sqlite"
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.executescript(
                "CREATE TABLE gate_runs(id, started_at, ended_at, selection, aborted, host);"
                + "CREATE TABLE gate_modules(run_id, suite, module, attempt, config_reads, folder_scans_set, "
                + "content_reads_set);"
                + "CREATE TABLE gate_read_sets(id INTEGER PRIMARY KEY, digest, value);"
                + "INSERT INTO gate_read_sets VALUES (1, x'01', '[]'), (2, x'02', '[\"data.txt\"]');"
                + "INSERT INTO gate_runs VALUES ('prior', '2026-11-28T00:00:00Z', '2026-11-28T01:00:00Z',"
                + "'full', 0, 'natedev'), ('boundary', '2026-11-28T02:00:00Z', '2026-11-28T03:00:00.000Z',"
                + "'full', 0, 'natedev'), ('later', '2026-11-28T03:30:00Z', '2026-11-28T04:00:00Z',"
                + "'full', 0, 'natedev');"
                + "INSERT INTO gate_modules VALUES ('prior', 'checks', 'test_read.py', 1, '[]', 1, 2),"
                + "('prior', 'checks', 'test_other.py', 1, '[]', 1, 1),"
                + "('boundary', 'checks', 'test_read.py', 1, '[]', 1, 1),"
                + "('boundary', 'checks', 'test_other.py', 1, '[]', 1, 2),"
                + "('later', 'checks', 'test_read.py', 1, '[]', 1, 1),"
                + "('later', 'checks', 'test_other.py', 1, '[]', 1, 1);"
            ).close()
        original = db.read_bytes()
        for cutoff, selected in (
            ("2026-11-28T03:00:00Z", "test_read.py"),
            ("20261128T030000+0000", "test_read.py"),
            ("2026-11-28T03:00:01+00:00:01", "test_read.py"),
            ("2026-11-28T03:00:01.000001+00:00:01", "test_other.py"),
        ):
            module_path = f"scripts/checks/{selected}"
            with (self.subTest(cutoff=cutoff),
                  mock.patch.object(index, "update", side_effect=AssertionError("Index update")),
                  redirect_stdout(StringIO()) as output):
                self.assertEqual(affected_report.main([
                    base, head, "--repo", str(repo), "--reads-index", str(db), "--reads-before", cutoff,
                    "--module", f"checks/{selected}", "--json",
                ]), 0)
                result = cast(dict[str, object], json.loads(output.getvalue()))
                self.assertEqual(result["base"], base)
                self.assertEqual(result["head"], head)
                self.assertEqual(result["selected_count"], 1)
                self.assertEqual(result["selected_modules"], [module_path])
                self.assertEqual(result["evidence_counts"], {"recorded file read": 1})
                self.assertEqual(result["path_counts"], {"data.txt": 1})
                self.assertEqual(result["matches"], [{"kind": "recorded file read", "changed_path": "data.txt",
                                                      "source": module_path, "detail": ""}])
        self.assertEqual(db.read_bytes(), original)
        self.assertEqual(affected.git_output(repo, "rev-parse", "HEAD").strip(), head)
        self.assertIn("RuntimeError", module.read_text())

    def test_replay_ignores_the_callers_git_directory_for_all_reads(self) -> None:
        repo = self.new_repository()
        checks = repo / "scripts/checks"
        checks.mkdir(parents=True)
        name = "scripts/checks/test_reader.py"
        _ = (repo / name).write_text("from scripts.checks import subject\n")
        subject = checks / "subject.py"
        _ = subject.write_text("VALUE = 1\n")
        base = commit_repository(repo, "Add a source and a reader")
        subject.unlink()
        head = commit_repository(repo, "Remove the source")
        caller = repo.parent / "caller"
        caller.mkdir()
        _ = affected.git_output(caller, "init", "-q", "-b", "main")
        _ = commit_repository(caller, "Create a different Git history", allow_empty=True)
        reads = {name: module_read_record([], [], [])}
        with mock.patch.dict(os.environ, {"GIT_DIR": str(caller / ".git"), "GIT_WORK_TREE": str(caller)}):
            replay = affected_report.replay(repo, base, head, reads)
        self.assertEqual(replay.selection.modules, (Path(name),))
        self.assertIn(affected.SelectionMatch(affected.EvidenceKind.IMPORT, "scripts/checks/subject.py",
                                              name, "import in the base"), replay.selection.evidence[0].matches)

    def test_report_names_a_changed_test_runner_file(self) -> None:
        repo = self.new_repository()
        name = "scripts/checks/test_reader.py"
        runner = "scripts/test_times/module_run.py"
        for path in (name, runner):
            (repo / path).parent.mkdir(parents=True)
            _ = (repo / path).write_text("VALUE = 1\n")
        base = commit_repository(repo, "Add a test and the runner")
        _ = (repo / runner).write_text("VALUE = 2\n")
        head = commit_repository(repo, "Change the runner")
        replay = affected_report.replay(repo, base, head, {name: module_read_record([], [], [])})
        lines = affected_report.report(replay, name, as_json=False).splitlines()
        self.assertIn("     1  test runner file", lines)
        self.assertIn(f"  test runner file  {runner}  via {name}", lines)

    def test_replay_matches_used_read_directory_markers(self) -> None:
        repo = self.new_repository()
        name = "scripts/checks/test_reader.py"
        (repo / name).parent.mkdir(parents=True)
        _ = (repo / name).write_text("VALUE = 1\n")
        for folder in ("listed/nested", "recursive/nested"):
            (repo / folder).mkdir(parents=True)
            _ = (repo / folder / "existing.txt").write_text("first\n")
        _ = (repo / "file.txt").write_text("first\n")
        base = commit_repository(repo, "Add directories and a reader")
        for filename in ("root.txt", "listed/add.txt", "listed/nested/add.txt",
                         "recursive/nested/existing.txt", "file.txt"):
            _ = (repo / filename).write_text("second\n")
        head = commit_repository(repo, "Change read inputs")
        reads = gate_record.used_read_record([], ["/", "listed/", "recursive/**", "file.txt"])
        replay = affected_report.replay(repo, base, head, {name: reads})
        self.assertEqual(replay.selection.modules, (Path(name),))
        self.assertEqual({(match.kind, match.changed_path, match.detail) for match in replay.selection.evidence[0].matches},
                         {(affected.EvidenceKind.RECORDED_FOLDER, "root.txt", "."),
                          (affected.EvidenceKind.RECORDED_FOLDER, "listed/add.txt", "listed"),
                          (affected.EvidenceKind.RECORDED_FOLDER, "recursive/nested/existing.txt", "recursive/**/*"),
                          (affected.EvidenceKind.RECORDED_FILE, "file.txt", "")})
        whole = gate_record.used_read_record([], ["/**"])
        self.assertEqual(whole.folder_scans, gate_record.RecordedFolderScans(frozenset({gate_record.WholeRepository()})))
        self.assertEqual(whole.content_reads, gate_record.RecordedContentReads(frozenset()))

    def test_replay_resolves_absolute_scans_in_the_original_checkout(self) -> None:
        repo = self.new_repository()
        assets = repo / "assets"
        assets.mkdir()
        source = assets / "input.txt"
        _ = source.write_text("first\n")
        checks = repo / "scripts/checks"
        checks.mkdir(parents=True)
        name = "scripts/checks/test_absolute.py"
        outside = repo.parent / "outside"
        _ = (repo / name).write_text("from pathlib import Path\n"
                                     + f"FILES = Path({str(assets)!r}).glob('*.txt')\n")
        _ = (checks / "test_outside.py").write_text("from pathlib import Path\n"
                                                   + f"FILES = Path({str(outside)!r}).rglob('*.txt')\n")
        base = commit_repository(repo, "Add absolute scans")
        _ = source.write_text("second\n")
        head = commit_repository(repo, "Change a scanned file")
        replay = affected_report.replay(repo, base, head, {})
        self.assertEqual(replay.selection.modules, (Path(name),))
        self.assertEqual(replay.selection.evidence[0].matches, (
            affected.SelectionMatch(affected.EvidenceKind.SCAN_ROOT, "assets/input.txt", name, "assets/*.txt"),
        ))
