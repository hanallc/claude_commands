"""Selection contracts against small committed source trees."""
from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
import io
import json
import os
from pathlib import Path
import subprocess
import sqlite3
import tempfile
import unittest
from typing import cast, override
from unittest import mock

from scripts.aws_target import cloud_gate
from scripts.buildlog import index, store
from scripts.lib import scratch_tree_test_support as scratch_tree
from scripts.production import affected_modules as affected
from scripts.production import gate, mac_gate_process
from scripts.production.gate_modules import is_test_module
from scripts.test_times import gate_record
from scripts.test_times.gate_record_test_support import gate_run


ROOT = Path(__file__).resolve().parents[2]
# A helper that copies a data folder, as a test fixture does.
COPY_SCAN = ("from pathlib import Path\nROOT = Path(__file__).resolve().parents[2]\n"
             + "def copy_data():\n    return list((ROOT / 'scripts/data').rglob('*'))\n")


class AffectedModulesTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.repo: Path = Path()
        self.base: affected.CertifiedBase = affected.CertifiedBase("", "")
        self.modules: list[Path] = []

    @override
    def setUp(self) -> None:
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="affected-test-")))
        _ = self.git("init", "-b", "main")
        _ = self.git("config", "maintenance.auto", "false")
        _ = self.git("config", "user.name", "Selection Fixture")
        _ = self.git("config", "user.email", "fixture@example.invalid")
        self.write(".git/test-config/gate.conf", "# text:\nlanding_branches=main builds natedev sdlc\n"
                   + "# text:\nscan_roots=\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(self.repo / ".git/test-config")})))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"BUILDLOG_DIR": str(self.repo / ".git/buildlog")})))
        _ = self.enterContext(mock.patch.object(store, "host_name", return_value="natedev"))
        self.write(".gitignore", "__pycache__/\n")
        # Ten unrelated modules distinguish direct selection from a full selection.
        for index in range(10):
            self.add_test(f"other/test_unrelated_{index}.py", "VALUE = 1\n")
        self.certify()

    def git(self, *arguments: str) -> str:
        result = subprocess.run(["git", "-C", str(self.repo), *arguments],
                                capture_output=True, text=True, check=True)
        return result.stdout.strip()

    def write(self, path: str, text: str) -> None:
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        _ = target.write_text(text, encoding="utf-8")

    def add_test(self, path: str, text: str) -> None:
        self.write(f"scripts/{path}", text)
        self.modules.append(self.repo / "scripts" / path)

    def commit(self) -> str:
        _ = self.git("add", ".")
        _ = self.git("commit", "--allow-empty", "-m", "fixture")
        return self.git("rev-parse", "HEAD")

    def certify(self) -> None:
        self.base = affected.CertifiedBase(self.commit(), datetime.now(UTC).isoformat())
        self.record_configs({})

    def config_gate(self, reads: dict[str, list[str]]) -> dict[str, object]:
        modules = [{"suite": path.parent.name, "module": path.name, "attempt": 1,
                    "config_reads": reads.get(path.name, [])} for path in self.modules]
        return {**gate_run(), "kind": "gate_run", "v": 1, "id": "fixture-full", "host": "mac",
                "selection": "full", "aborted": False, "modules": modules}

    def record_history(self, *runs: dict[str, object], host: str = "natedev") -> None:
        gate_record.latest_module_reads_path(host).unlink(missing_ok=True)
        for run in runs:
            gate_record.update_latest_module_reads(run, cast(list[object], run["modules"]), host=host)

    def record_configs(self, reads: dict[str, list[str]]) -> None:
        self.record_history(self.config_gate(reads))

    def selection(self) -> affected.AffectedSelection:
        result = affected.select_affected(self.repo, self.base, self.modules, affected.dirty_paths(self.repo))
        self.assertIsInstance(result, affected.AffectedSelection, result)
        assert isinstance(result, affected.AffectedSelection)
        return result

    def cache_dir(self) -> Path:
        return self.repo / ".git" / "gate-state"

    def test_config_selection_uses_the_newest_full_record_and_direct_names(self) -> None:
        self.write("config/limits.conf", "value=one\n")
        self.write("scripts/reader.py", 'from scripts.lib import conf\nconf.read("limits")\n')
        self.add_test("checks/test_runtime.py", "import scripts.reader\n")
        self.add_test("checks/test_indirect.py", "import scripts.reader\n")
        self.add_test("checks/test_named.py", '# config/limits.conf\n')
        self.add_test("checks/test_missing.py", "VALUE = 1\n")
        self.certify()
        run = self.config_gate({"test_runtime.py": ["limits"]})
        module_rows = cast(list[dict[str, object]], run["modules"])
        for row in module_rows:
            if row["module"] == "test_missing.py":
                del row["config_reads"]
        earlier = {**run, "id": "earlier", "started_at": "2020-01-01T00:00:00Z",
                   "modules": [{**row, "config_reads": ["limits"]} for row in module_rows]}
        aborted = {**earlier, "id": "aborted", "started_at": "2030-01-01T00:00:00Z", "aborted": True}
        affected_run = {**aborted, "id": "affected", "aborted": False, "selection": "affected"}
        self.record_history(earlier, run, aborted, affected_run)
        self.add_test("checks/test_new.py", "VALUE = 1\n")
        self.write("config/limits.conf", "value=two\n")
        with (mock.patch.object(index, "update", side_effect=AssertionError("updated the index")),
              mock.patch.object(index, "read_only", side_effect=AssertionError("opened the index")),
              mock.patch.object(index, "update_lock", side_effect=AssertionError("locked the index")),
              mock.patch.object(sqlite3, "connect", side_effect=AssertionError("opened SQLite"))):
            selected = self.selection()
        self.assertEqual({path.name for path in selected.modules}, {"test_runtime.py", "test_named.py", "test_new.py", "test_missing.py"})
        with mock.patch.object(affected, "latest_module_reads", side_effect=PermissionError("unreadable read history")):
            result = affected.select_affected(self.repo, self.base, self.modules, affected.dirty_paths(self.repo))
        self.assertIsInstance(result, affected.FullSuite)
        assert isinstance(result, affected.FullSuite)
        self.assertIn("unreadable read history", result.reason)
        self.write("config/limits.conf", "value=one\n")
        (self.repo / "scripts/checks/test_new.py").unlink()
        clean = affected.select_affected(self.repo, self.base, self.modules[:-1], set())
        self.assertEqual(clean, affected.AffectedSelection(self.base, (), ()))

    def test_config_selection_skips_a_newer_full_gate_without_config_records(self) -> None:
        self.write("config/limits.conf", "value=one\n")
        self.add_test("checks/test_reader.py", "VALUE = 1\n")
        self.add_test("checks/test_other.py", "VALUE = 1\n")
        self.certify()
        recorded = self.config_gate({"test_reader.py": ["limits"]})
        module_rows = cast(list[dict[str, object]], recorded["modules"])
        unrecorded = {**recorded, "id": "newer-unrecorded", "started_at": "2030-01-01T00:00:00Z",
                      "modules": [{key: value for key, value in row.items() if key != "config_reads"}
                                  for row in module_rows]}
        self.record_history(recorded, unrecorded)
        self.write("config/limits.conf", "value=two\n")
        self.assertEqual(self.selection().modules, (self.repo / "scripts/checks/test_reader.py",))

    def test_folder_records_select_added_changed_and_removed_paths(self) -> None:
        self.add_test("production/test_staff_accessors.py", "VALUE = 1\n")
        self.add_test("checks/test_folder.py", "VALUE = 1\n")
        self.write("scripts/component/seed.txt", "base\n")
        self.write("assets/kept.txt", "base\n")
        self.write("docs/kept.txt", "base\n")
        cases: tuple[tuple[str, str, object, bool, tuple[str, ...]], ...] = (
            ("added accessor", "scripts/component/new_accessor.py", [], False, ("test_staff_accessors.py",)),
            ("removed file", "assets/removed.txt", ["assets"], True, ("test_folder.py",)),
            ("removed directory", "assets/old/only.txt", ["assets"], True, ("test_folder.py",)),
            ("changed file", "assets/changed.txt", ["assets"], False, ()),
            ("changed recursive file", "scripts/component/seed.txt", ["scripts/"], False, ("test_folder.py",)),
            ("changed config", "config/limits.conf", ["config"], False, ()),
            ("new directory", "docs/new/deep/page.md", ["docs"], False, ("test_folder.py",)),
            ("unlisted directory", "other/place.txt", [], False, ()),
            ("recursive boundary", "scripts-extra/file.txt", ["scripts/"], False, ()),
            ("null record", "other/unknown.txt", None, False, ("test_folder.py",)),
            ("repository prefix", "other/all.txt", ["/"], False, ("test_folder.py",)),
        )
        for label, path, folders, removed, expected in cases:
            with self.subTest(case=label):
                if removed or label in {"changed file", "changed recursive file", "changed config"}:
                    self.write(path, "base\n")
                self.certify()
                run = self.config_gate({})
                module_rows = cast(list[dict[str, object]], run["modules"])
                for row in module_rows:
                    row["folder_scans"] = (["scripts/", "commands/", "docs/"]
                                           if row["module"] == "test_staff_accessors.py" and label == "added accessor"
                                           else folders if row["module"] == "test_folder.py" else [])
                self.record_history(run)
                if removed:
                    (self.repo / path).unlink()
                    if label == "removed directory":
                        (self.repo / path).parent.rmdir()
                else:
                    self.write(path, "from scripts.production import staff\n" if label == "added accessor" else "changed\n")
                _ = self.commit()
                self.assertEqual(tuple(module.name for module in self.selection().modules), expected)

    def test_source_audits_select_changed_file_kinds_without_scan_records(self) -> None:
        scans = (
            ('ROOT.rglob("*.py")', "scripts/component/subject.py", True),
            ('ROOT.rglob("*.py")', "config/limits.conf", False),
            ('ROOT.glob("**/*.py")', "scripts/component/subject.py", True),
            ('os.walk(ROOT)', "scripts/component/subject.py", True),
            ('subprocess.check_output(["git", "ls-files"], cwd=ROOT)', "commands/subject.md", True),
            ('scan(ROOT)', "scripts/component/subject.py", True),
            ('Audit.scan(ROOT)', "scripts/component/subject.py", True),
            ('imported_scan(ROOT)', "scripts/component/subject.py", True),
            ('audit.scan(ROOT)', "scripts/component/subject.py", True),
            ('audit', "scripts/component/subject.py", True),
            ('bare_audit.scan(ROOT)', "scripts/component/subject.py", True),
            ('scan_imported_root()', "scripts/component/subject.py", True),
            ('IMPORTED_ROOT.rglob("*.py")', "scripts/component/subject.py", True),
            ('IMPORTED_ROOT.rglob("*.py")', "assets/unrelated.txt", False),
            ('imported_scan(IMPORTED_ROOT)', "scripts/component/subject.py", True),
            ('imported_scan(scratch)', "scripts/component/subject.py", False),
            ('scratch.rglob("*.py")', "scripts/component/subject.py", False),
            ('source_scan(ROOT)', "assets/unrelated.txt", False),
            ('audit.scan(ROOT)', "assets/unrelated.txt", False),
            ('audit.noop(ROOT)', "scripts/unrelated/subject.py", False),
            ('(ROOT / "scripts/accounts").glob("*.py")', "scripts/unrelated/subject.py", False),
            ('(ROOT / "scripts/accounts").glob("*.py")', "scripts/accounts/nested/subject.py", False),
            ('(ROOT / "scripts/accounts").glob("*.py")', "scripts/accounts/subject.py", True),
            ('(ROOT / "scripts/accounts").rglob("*.py")', "scripts/accounts/nested/subject.py", True),
            ('(ROOT / "scripts/accounts").rglob("*.py")', "scripts/unrelated/subject.py", False),
            ("config_test_support", "assets/unrelated.conf", False),
            ("config_test_support", "config/limits.conf", True),
            ('declared_scan(ROOT)', "scripts/component/nested/subject.txt", True),
            ('declared_scan(ROOT)', "commands/component/nested/subject.txt", True),
            ('declared_scan(ROOT)', "outside/subject.md", False),
            ('(ROOT / os.environ.get("SCAN_FOLDER", "scripts")).rglob("*.py")', "scripts/component/subject.py", True),
            ('ROOT.glob(os.environ.get("SCAN_PATTERN", "**/*.py"))', "scripts/component/subject.py", True),
            ('(ROOT / os.environ.get("SCAN_FOLDER", "scripts/component")).glob("*.py")', "scripts/component/subject.py", True),
            (f"Path({str(self.repo)!r}).rglob('*.py')", "scripts/component/subject.py", True),
        )
        declaration_errors = {
            "checks/test_absent.py:scripts/component": "test module is not a live gate module",
            "checks/test_audit.py:scripts/stlye": "repository path does not exist",
            "checks/test_audit.py:scripts/component:extra": "expected exactly one ':'",
        }
        cases = [(expression, changed, selected,
                  "checks/test_audit.py:scripts/component checks/test_audit.py:commands/component"
                  if expression == "declared_scan(ROOT)" else "") for expression, changed, selected in scans]
        cases.extend(("declared_scan(ROOT)", "outside/subject.md", False, declaration)
                     for declaration in declaration_errors)
        self.write("commands/component/seed.txt", "fixture\n")
        for expression, changed, selected, declaration in cases:
            with self.subTest(scan=expression, changed=changed, declaration=declaration):
                self.write(".git/test-config/gate.conf", "# text:\nlanding_branches=main builds natedev sdlc\n"
                           + f"# text:\nscan_roots={declaration}\n")
                self.write(changed, "# before\n")
                self.write("scripts/component/audit.py", "import os\nfrom scripts.component import directory_walk\n"
                    + "def scan(folder):\n    return list(folder.rglob('*.py'))\n"
                    + "def noop(folder):\n    return None\n"
                    + "def unused_walk(folder):\n    return list(os.walk(folder))\n")
                self.write("scripts/component/directory_walk.py", "import os\n"
                    + "def scan(folder):\n    return list(os.walk(folder))\n")
                self.write("scripts/component/root_audit.py", "from pathlib import Path\n"
                    + "ROOT = Path(__file__).resolve().parents[2]\n"
                    + "def scan(folder):\n    return list(folder.rglob('*.py'))\n")
                self.write("scripts/component/source_root.py", "from pathlib import Path\nROOT = Path(__file__).resolve().parents[2]\n")
                self.write("scripts/component/config_test_support.py", "from pathlib import Path\n"
                    + "SOURCE = Path(__file__).resolve().parents[2] / 'config'\n"
                    + "def config_files():\n    return list(SOURCE.glob('*.conf'))\n")
                self.add_test("checks/test_audit.py", "from pathlib import Path\nimport os, subprocess\n"
                    + "from scripts.component.audit import scan as imported_scan\nfrom scripts.component import audit\n"
                    + "import audit as bare_audit\n"
                    + ("from scripts.component import config_test_support\n" if expression == "config_test_support" else "")
                    + ("from scripts.component.root_audit import scan as root_scan, ROOT as IMPORTED_ROOT\n"
                       + "def scan_imported_root():\n    return root_scan(IMPORTED_ROOT)\n" if expression == "scan_imported_root()" else "")
                    + ("from scripts.component.source_root import ROOT as IMPORTED_ROOT\n"
                       if expression in {'IMPORTED_ROOT.rglob("*.py")', "imported_scan(IMPORTED_ROOT)"} else "")
                    + "ROOT = Path(__file__).resolve().parents[2]\nscratch = Path('/fixture')\n"
                    + "def scan(folder):\n    return list(folder.rglob('*.py'))\n"
                    + "def declared_scan(folder):\n    return list((folder / 'outside').glob('*.md'))\n"
                    + "def source_scan(folder):\n    return list(folder.rglob('*.py'))\n"
                    + "def scratch_scan(folder):\n    return list(os.walk(folder))\n"
                    + "class Audit:\n    @staticmethod\n    def scan(folder):\n        return list(folder.rglob('*.py'))\n"
                    + f"FILES = {expression}\n")
                self.certify()
                self.record_configs({})
                self.write(changed, "# after\n")
                _ = self.commit()
                for cached in (False, True):
                    with self.subTest(cached=cached):
                        result = affected.select_affected(self.repo, self.base, self.modules,
                            affected.dirty_paths(self.repo), state_dir=self.cache_dir())
                        if declaration in declaration_errors:
                            self.assertIsInstance(result, affected.FullSuite)
                            assert isinstance(result, affected.FullSuite)
                            self.assertIn("graph error:", result.reason)
                            self.assertIn(declaration, result.reason)
                            self.assertIn(declaration_errors[declaration], result.reason)
                        else:
                            self.assertIsInstance(result, affected.AffectedSelection)
                            assert isinstance(result, affected.AffectedSelection)
                            self.assertEqual(result.modules, (self.repo / "scripts/checks/test_audit.py",) if selected else ())
                self.modules.remove(self.repo / "scripts/checks/test_audit.py")

        words = [
            "issue_score/test_experiment.py:config/issue_score.conf",
            "issue_score/test_score_issues.py:config/issue_score.conf",
            "maintenance/test_vault_commit.py:config/agent_notes.toml",
            "review_links/test_review_link.py:scripts/lib/py",
            "usage/test_collect_mac.py:scripts/lib/py",
        ]
        data_inputs = (
            ("config/issue_score.conf", ("issue_score/test_experiment.py", "issue_score/test_score_issues.py")),
            ("config/agent_notes.toml", ("maintenance/test_vault_commit.py",)),
            ("scripts/lib/py", ("review_links/test_review_link.py", "usage/test_collect_mac.py")),
            ("outside/subject.md", ("agents/test_models_conf_publish.py", "lint/test_style_review.py")),
        )
        for changed, names in data_inputs:
            with self.subTest(changed=changed):
                self.write(changed, "before\n")
                declaration = " ".join(word for word in words if word.partition(":")[0] in names)
                for word in declaration.split():
                    path = self.repo / word.partition(":")[2]
                    if not path.exists():
                        path.mkdir(parents=True)
                self.write(".git/test-config/gate.conf", "# text:\nlanding_branches=main builds natedev sdlc\n"
                           + f"# text:\nscan_roots={declaration}\n")
                for name in names:
                    self.add_test(name, "from pathlib import Path\n"
                                  + "ROOT = Path(__file__).resolve().parents[2]\nFILES = list(ROOT.rglob('*'))\n")
                self.certify()
                self.write(changed, "after\n")
                _ = self.commit()
                for cached in (False, True):
                    with self.subTest(cached=cached):
                        result = affected.select_affected(self.repo, self.base, self.modules,
                            affected.dirty_paths(self.repo), state_dir=self.cache_dir())
                        self.assertIsInstance(result, affected.AffectedSelection)
                        assert isinstance(result, affected.AffectedSelection)
                        self.assertEqual({path.relative_to(self.repo).as_posix() for path in result.modules},
                                         {f"scripts/{name}" for name in names})
                for name in names:
                    self.modules.remove(self.repo / "scripts" / name)

    def test_content_reads_select_read_files_and_keep_config_selection(self) -> None:
        self.add_test("checks/test_reader.py", "VALUE = 1\n")
        cases: tuple[tuple[str, str, object, bool, bool, tuple[str, ...]], ...] = (
            ("changed script", "scripts/component/subject.py", ["scripts/component/subject.py"], False, True, ("test_reader.py",)),
            ("removed script", "scripts/component/subject.py", ["scripts/component/subject.py"], True, True, ("test_reader.py",)),
            ("copied config", "config/limits.conf", ["config/limits.conf"], False, True, ("test_reader.py",)),
            ("null content", "scripts/component/subject.py", None, False, True, ("test_reader.py",)),
            ("empty content", "scripts/component/subject.py", [], False, True, ()),
            ("no content gate", "scripts/component/subject.py", [], False, False, ()),
        )
        for label, path, contents, removed, recorded, expected in cases:
            with self.subTest(case=label):
                self.write(path, "VALUE = 1\n")
                self.certify()
                run = self.config_gate({})
                module_rows = cast(list[dict[str, object]], run["modules"])
                for row in module_rows:
                    row["folder_scans"] = []
                    if recorded:
                        row["content_reads"] = contents if row["module"] == "test_reader.py" else []
                run.update(id="content-full", started_at="2028-01-01T00:00:00Z")
                newer = {**run, "id": "newer-no-content", "started_at": "2029-01-01T00:00:00Z",
                         "modules": [{key: value for key, value in row.items() if key != "content_reads"}
                                     for row in module_rows]}
                ignored: list[dict[str, object]] = [{**run, "id": selection, "selection": selection, "aborted": aborted,
                            "started_at": "2030-01-01T00:00:00Z",
                            "modules": [{**row, "content_reads": []} for row in module_rows]}
                           for selection, aborted in (("full", True), ("affected", False))]
                self.record_history(run, newer, *ignored)
                if removed:
                    (self.repo / path).unlink()
                else:
                    self.write(path, "# .astimezone()\nVALUE = 2\n")
                _ = self.commit()
                self.assertEqual(tuple(module.name for module in self.selection().modules), expected)

    def test_folder_and_config_records_use_independent_latest_full_gates(self) -> None:
        self.write("config/limits.conf", "value=one\n")
        self.write("assets/kept.txt", "base\n")
        self.add_test("checks/test_config.py", "VALUE = 1\n")
        self.add_test("checks/test_folder.py", "VALUE = 1\n")
        self.add_test("checks/test_unrecorded.py", "VALUE = 1\n")
        self.certify()
        config_gate = self.config_gate({"test_config.py": ["limits"]})
        config_rows = cast(list[dict[str, object]], config_gate["modules"])
        folder_rows = [{key: value for key, value in row.items() if key != "config_reads"} for row in config_rows]
        for row in folder_rows:
            row["folder_scans"] = ["assets"] if row["module"] == "test_folder.py" else []
            if row["module"] == "test_unrecorded.py":
                row["folder_scans"] = None
        folder_gate = {**config_gate, "id": "folder-full", "started_at": "2030-01-01T00:00:00Z", "modules": folder_rows}
        empty_gate = {**folder_gate, "id": "newer-no-records", "started_at": "2031-01-01T00:00:00Z",
                      "modules": [{key: value for key, value in row.items() if key != "folder_scans"} for row in folder_rows]}
        for selection, aborted in (("full", True), ("affected", False)):
            ignored = {**folder_gate, "id": "ignored", "started_at": "2032-01-01T00:00:00Z",
                       "selection": selection, "aborted": aborted,
                       "modules": [{**row, "folder_scans": ["/"]} for row in folder_rows]}
            self.record_history(config_gate, folder_gate, empty_gate, ignored)
            self.write("config/limits.conf", "value=two\n")
            self.write("assets/new.txt", "added\n")
            self.assertEqual({module.name for module in self.selection().modules},
                             {"test_config.py", "test_folder.py", "test_unrecorded.py"})

    def test_latest_read_file_matches_the_index(self) -> None:
        template = {"suite": "checks", "module": "test_read.py", "attempt": 1}
        full = self.config_gate({})
        config = {**full, "id": "config", "started_at": "1", "modules": [
            {**template, "config_reads": ["old"]},
            {**template, "module": "test_old_only.py", "config_reads": ["old"]},
        ]}
        folders = {**full, "id": "folders", "started_at": "2", "modules": [
            {**template, "folder_scans": ["/", "docs/"]},
            {**template, "module": "test_missing.py"},
        ]}
        contents = {**full, "id": "contents", "started_at": "3", "modules": [
            {**template, "config_reads": ["old"], "content_reads": [], "status": 0},
        ]}
        newest_modules: list[dict[str, object]] = [
            {**template, "config_reads": ["limits"], "status": 143, "restart": "hold"},
            {**template, "attempt": 2, "config_reads": ["tools", "limits"], "status": 1},
            {**template, "module": "test_empty.py", "config_reads": []},
        ]
        newest = {**full, "id": "newest", "started_at": "3", "status": 1, "modules": newest_modules}
        aborted = {**config, "id": "aborted", "started_at": "4", "aborted": True}
        subset = {**config, "id": "subset", "started_at": "5", "selection": "subset"}
        unrecorded = {**full, "id": "no-reads", "started_at": "6", "modules": [template]}
        runs = (newest, contents, subset, config, unrecorded, folders, aborted)
        self.record_history(*runs)
        published = affected.latest_module_reads()
        gate_record.latest_module_reads_path("natedev").unlink()

        expected: dict[str, dict[gate_record.ReadField, list[str]]] = {}
        with closing(sqlite3.connect(":memory:")) as connection:
            index.create_schema(connection)
            for run in runs:
                index.add_gate_run(connection, {**run, "host": "natedev"}, "natedev/2026-11.jsonl")
            for field in gate_record.READ_FIELDS:
                newest_id = cast(tuple[str], connection.execute(f"""
                    SELECT module.run_id FROM gate_modules AS module
                    JOIN gate_runs AS run ON run.id = module.run_id
                    WHERE run.selection = 'full' AND run.aborted = 0 AND module.{field} IS NOT NULL
                    ORDER BY run.started_at DESC, run.id DESC LIMIT 1
                """).fetchone())[0]
                rows = cast(list[tuple[str, str, str | None]], connection.execute(
                    f"SELECT suite, module, {field} FROM gate_modules WHERE run_id = ?", (newest_id,),
                ).fetchall())
                for suite, module, values in rows:
                    fields = expected.setdefault(f"scripts/{suite}/{module}", {})
                    if values is not None:
                        fields.setdefault(field, []).extend(cast(list[str], json.loads(values)))
            gate_record.seed_latest_module_reads(connection)
        oracle = {name: gate_record.module_read_record(fields.get("config_reads"),
                  fields.get("folder_scans"), fields.get("content_reads")) for name, fields in expected.items()}
        history = gate_record.ModuleReadHistory(
            oracle, {field: frozenset(name for name, fields in expected.items() if field in fields)
                     for field in gate_record.READ_FIELDS},
        )
        self.assertEqual(published, history)
        self.assertEqual(affected.latest_module_reads(), history)

    def test_missing_empty_or_corrupt_local_snapshot_requests_every_module(self) -> None:
        self.add_test("checks/test_dynamic.py", "VALUE = 1\n")
        self.certify()
        self.record_history(self.config_gate({}), host="Mac")
        self.write("docs/guide.md", "changed\n")
        local_path = gate_record.latest_module_reads_path("natedev")
        found = [(path.parent.name, path) for path in self.modules]
        expected = {path.relative_to(self.repo).as_posix() for path in self.modules}
        cloud_result = gate.GateRun((), 0.0, 0.0)
        for label, contents in (("missing", None), ("blank", ""), ("empty", "{}"),
                                ("invalid JSON", "{"), ("invalid field", '{"config_reads":4}')):
            with self.subTest(case=label):
                if contents is None:
                    local_path.unlink()
                else:
                    _ = local_path.write_text(contents)
                self.assertEqual(affected.select_affected(self.repo, self.base, self.modules, {"docs/guide.md"}),
                                 affected.FullSuite("local module read snapshot unavailable"))
                with (mock.patch.object(gate, "discover_test_modules", return_value=found),
                      mock.patch.object(gate.PassedTreeLedger, "certified_base", return_value=self.base),
                      mock.patch.object(gate.PassedTreeLedger, "reuse", return_value=False),
                      mock.patch.object(mac_gate_process, "load_mac_gate_route",
                                        side_effect=ModuleNotFoundError(name=mac_gate_process.MAC_GATE_MODULE)),
                      mock.patch.object(cloud_gate, "working_tree", return_value=("tree", {"docs/guide.md"})),
                      mock.patch.object(cloud_gate, "route", return_value=cloud_result) as route,
                      redirect_stdout(io.StringIO())):
                    self.assertEqual(gate.run_gate_suites(self.repo, mode=gate.SuiteMode.TARGETED,
                                                          target=gate.NO_GATE_ASSIGNMENT), cloud_result)
                selection = cast(gate.TreeSelection, route.call_args.kwargs["selected"])
                self.assertEqual(set(selection.paths), expected)

    def test_mac_snapshot_adds_a_module_to_natedev_selection(self) -> None:
        self.add_test("checks/test_local.py", "VALUE = 1\n")
        self.add_test("checks/test_mac.py", "VALUE = 1\n")
        self.certify()
        self.record_configs({"test_local.py": ["limits"], "test_mac.py": ["tools"]})
        self.write("config/limits.conf", "value=one\n")
        self.assertEqual({path.name for path in self.selection().modules}, {"test_local.py"})

        self.record_history(self.config_gate({"test_mac.py": ["limits"]}), host="Mac")
        self.assertEqual({path.name for path in self.selection().modules}, {"test_local.py", "test_mac.py"})
        reads = affected.latest_module_reads()
        assert isinstance(reads, gate_record.ModuleReadHistory)
        self.assertEqual(reads.positive_reads["scripts/checks/test_mac.py"],
                         gate_record.module_read_record(["limits", "tools"], None, None))

    def test_newest_host_snapshot_decides_unknown_content_reads(self) -> None:
        for name in ("dynamic", "null", "older_match", "empty"):
            self.add_test(f"checks/test_{name}.py", "VALUE = 1\n")
        self.certify()
        old = self.config_gate({})
        rows = cast(list[dict[str, object]], old["modules"])
        change = "docs/guide.md"
        self.record_history({**old, "started_at": "2026-11-01", "modules": [
            {**row, "content_reads": [change] if row["module"] == "test_older_match.py" else []} for row in rows
        ]})
        self.record_history({**old, "started_at": "2026-11-02", "modules": [
            {**row, "content_reads": None if row["module"] == "test_null.py" else []}
            for row in rows if row["module"] != "test_dynamic.py"
        ]}, host="Mac")

        self.write(change, "changed\n")
        self.assertEqual({path.name for path in self.selection().modules},
                         {"test_dynamic.py", "test_null.py", "test_older_match.py"})

    def test_unknown_folder_scans_require_a_changed_path(self) -> None:
        self.add_test("checks/test_dynamic.py", "VALUE = 1\n")
        self.certify()
        old = self.config_gate({})
        rows: list[dict[str, object]] = [
            {**row, "folder_scans": []} for row in cast(list[dict[str, object]], old["modules"])
        ]
        self.record_history({**old, "started_at": "2026-11-01", "modules": rows})
        self.record_history({**old, "started_at": "2026-11-02", "modules": [
            row for row in rows if row["module"] != "test_dynamic.py"
        ]}, host="Mac")

        self.assertEqual(self.selection(), affected.AffectedSelection(self.base, (), ()))
        self.write("docs/guide.md", "changed\n")
        self.assertEqual(self.selection().modules, (self.repo / "scripts/checks/test_dynamic.py",))

    def test_corrupt_or_missing_mac_snapshot_is_skipped(self) -> None:
        self.add_test("checks/test_local.py", "VALUE = 1\n")
        self.certify()
        self.record_configs({"test_local.py": ["limits"]})
        self.write("config/limits.conf", "value=one\n")
        self.write(".git/buildlog/Mac/2026-11.jsonl", "")
        peer = gate_record.latest_module_reads_path("Mac")
        for label, contents in (("missing", None), ("corrupt", "{")):
            with self.subTest(case=label):
                if contents is not None:
                    _ = peer.write_text(contents)
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    self.assertEqual({path.name for path in self.selection().modules}, {"test_local.py"})
                line, = stderr.getvalue().splitlines()
                self.assertIn(str(peer), line)

    def test_landing_bases_exclude_changes_that_already_passed_the_gate(self) -> None:
        self.write("scripts/landed/subject.py", "VALUE = 1\n")
        self.write("scripts/own/subject.py", "VALUE = 1\n")
        self.add_test("checks/test_landed.py", "import scripts.landed.subject\n")
        self.add_test("checks/test_own.py", "import scripts.own.subject\n")
        self.certify()
        self.write("scripts/landed/subject.py", "VALUE = 2\n")
        landing = self.commit()
        _ = self.git("update-ref", "refs/remotes/origin/builds", landing)
        self.write("scripts/own/subject.py", "VALUE = 2\n")
        _ = self.commit()
        result = self.selection()
        self.assertEqual(result.changed_files, ("scripts/own/subject.py",))
        self.assertEqual(result.modules, (self.repo / "scripts/checks/test_own.py",))
        self.assertEqual(result.base, affected.CertifiedBase(landing, self.git("show", "-s", "--format=%cI", landing)))
        without_certificate = affected.select_affected(self.repo, affected.NoCertifiedBase(), self.modules, set())
        self.assertEqual(without_certificate, result)

    def test_a_merge_with_a_landing_branch_keeps_the_units_earlier_changes(self) -> None:
        self.write("scripts/landed/subject.py", "VALUE = 1\n")
        self.write("scripts/own/subject.py", "VALUE = 1\n")
        self.add_test("checks/test_landed.py", "import scripts.landed.subject\n")
        self.add_test("checks/test_own.py", "import scripts.own.subject\n")
        self.certify()
        _ = self.git("switch", "-c", "unit")
        self.write("scripts/own/subject.py", "VALUE = 2\n")
        _ = self.commit()
        _ = self.git("switch", "main")
        self.write("scripts/landed/subject.py", "VALUE = 2\n")
        landing = self.commit()
        _ = self.git("update-ref", "refs/remotes/origin/builds", landing)
        _ = self.git("switch", "unit")
        _ = self.git("merge", "--no-ff", "main", "-m", "Merge the landing branch")
        result = self.selection()
        self.assertEqual(result.changed_files, ("scripts/own/subject.py",))
        self.assertEqual(result.modules, (self.repo / "scripts/checks/test_own.py",))
        self.assertEqual(result.base.commit, landing)

    def test_a_join_selects_a_test_that_main_added_for_a_module_the_row_changed(self) -> None:
        # Red 2 of item 191: the row changed a settings type, and main had added a test that builds it.
        self.write("scripts/lib/eligibility.py", "VALUE = 1\n")
        self.certify()
        _ = self.git("switch", "-c", "row")
        self.write("scripts/lib/eligibility.py", "VALUE = 2\n")
        _ = self.commit()
        self.assertEqual(self.selection().modules, ())
        _ = self.git("switch", "main")
        self.write("scripts/buildlog/machine_facts.py", "from scripts.lib import eligibility\n")
        self.add_test("buildlog/test_machine_facts.py", "from scripts.lib import eligibility\n")
        _ = self.git("update-ref", "refs/remotes/origin/main", self.commit())
        _ = self.git("switch", "row")
        _ = self.git("merge", "--no-ff", "main", "-m", "Join main")
        result = self.selection()
        self.assertEqual(result.changed_files, ("scripts/lib/eligibility.py",))
        self.assertEqual(result.modules, (self.repo / "scripts/buildlog/test_machine_facts.py",))

    def test_recorded_content_reads_select_a_test_whose_module_embeds_a_changed_source(self) -> None:
        # Red 3 of item 191: gate_box.GUEST embeds the startup hook source through inspect.getsource.
        self.write("scripts/lib/sitecustomize.py", "NAME = 'gate'\n")
        # A computed module name keeps the import graph from selecting the test.
        self.write("scripts/aws_target/gate_box.py", "import importlib\nimport inspect\nHOOK = 'site' + 'customize'\n"
                   + "GUEST = inspect.getsource(importlib.import_module(f'scripts.lib.{HOOK}'))\n")
        self.add_test("aws_target/test_gate_box.py", "from scripts.aws_target import gate_box\n")
        self.certify()
        log = self.repo / ".git/buildlog/mac/fixture.jsonl"
        run = cast(dict[str, object], json.loads(log.read_text()))
        for row in cast(list[dict[str, object]], run["modules"]):
            row["folder_scans"] = []
            row["content_reads"] = (["scripts/lib/sitecustomize.py", "scripts/aws_target/gate_box.py"]
                                    if row["module"] == "test_gate_box.py" else [])
        _ = log.write_text(json.dumps(run) + "\n")
        self.write("scripts/lib/sitecustomize.py", "NAME = 'merge_gate'\n")
        _ = self.commit()
        self.assertEqual(self.selection().modules, (self.repo / "scripts/aws_target/test_gate_box.py",))

    def test_a_dirty_file_at_the_landing_tip_is_the_only_changed_path(self) -> None:
        self.add_test("checks/test_own.py", "VALUE = 1\n")
        landing = self.commit()
        _ = self.git("update-ref", "refs/remotes/origin/builds", landing)
        self.write("scripts/checks/test_own.py", "VALUE = 2\n")
        result = self.selection()
        self.assertEqual(result.changed_files, ("scripts/checks/test_own.py",))
        self.assertEqual(result.modules, (self.repo / "scripts/checks/test_own.py",))
        self.assertEqual(result.base.commit, landing)

    def test_base_choice_counts_paths_and_preserves_candidate_priority(self) -> None:
        for name in ("first", "second", "own"):
            self.add_test(f"checks/test_{name}.py", "VALUE = 0\n")
        self.certify()
        self.write("scripts/checks/test_first.py", "VALUE = 1\n")
        first = self.commit()
        self.write("scripts/checks/test_second.py", "VALUE = 1\n")
        second = self.commit()
        self.write("scripts/checks/test_first.py", "VALUE = 0\n")
        landing = self.commit()
        self.write("scripts/checks/test_own.py", "VALUE = 1\n")
        _ = self.commit()
        unrelated = self.git("commit-tree", "HEAD^{tree}", "-m", "Unrelated history")
        for branch, commit in (("main", first), ("builds", second), ("natedev", landing),
                               ("sdlc", landing), ("stable", self.base.commit), ("unrelated", unrelated)):
            _ = self.git("update-ref", f"refs/remotes/origin/{branch}", commit)
        cases = (
            (self.base, "main", self.base.commit, ("own", "second")),
            (self.base, "builds", self.base.commit, ("own", "second")),
            (self.base, "main builds natedev sdlc", landing, ("own",)),
            (affected.NoCertifiedBase(), "builds stable", second, ("first", "own")),
            (affected.NoCertifiedBase(), "stable builds", self.base.commit, ("own", "second")),
            (self.base, "missing unrelated", self.base.commit, ("own", "second")),
        )
        for certificate, branches, expected_base, changed in cases:
            with self.subTest(branches=branches, certificate=certificate):
                self.write(".git/test-config/gate.conf", f"# text:\nlanding_branches={branches}\n"
                           + "# text:\nscan_roots=\n")
                with mock.patch.object(affected, "git_output", wraps=affected.git_output) as git:
                    result = affected.select_affected(self.repo, certificate, self.modules, set())
                self.assertIsInstance(result, affected.AffectedSelection)
                assert isinstance(result, affected.AffectedSelection)
                self.assertEqual(result.base.commit, expected_base)
                expected_paths = tuple(f"scripts/checks/test_{name}.py" for name in changed)
                self.assertEqual(result.changed_files, expected_paths)
                self.assertCountEqual(result.modules, tuple(self.repo / path for path in expected_paths))
                compared = [call.args[-2] for call in git.call_args_list if call.args[1] == "diff"]
                self.assertEqual(len(compared), len(set(compared)))

    def test_cached_and_uncached_graphs_are_equal(self) -> None:
        sources = {
            "scripts/component/__init__.py": "VALUE = 1\n",
            "scripts/component/subject.py": "VALUE = 2\n",
            "scripts/duplicate/subject.py": "VALUE = 3\n",
            "scripts/component/test_adapter.py": "from . import subject\nfrom ..component import subject\n",
            "scripts/checks/test_imports.py": "import scripts.component.test_adapter, subject\nfrom subject import VALUE\nimport json\n",
        }
        for path, text in sources.items():
            self.write(path, text)
        _ = self.commit()
        expected = affected.dependency_graph(self.repo)
        cold = affected.dependency_graph(self.repo, state_dir=self.cache_dir())
        with mock.patch.object(ast, "parse", side_effect=AssertionError("warm cache parsed source")):
            warm = affected.dependency_graph(self.repo, state_dir=self.cache_dir())
        self.assertEqual(cold, expected)
        self.assertEqual(warm, expected)

    def test_new_blob_reparses_only_the_changed_file(self) -> None:
        self.write("scripts/component/test_subject.py", "VALUE = 20\n")
        _ = self.commit()
        _ = affected.dependency_graph(self.repo, state_dir=self.cache_dir())
        self.write("scripts/component/test_subject.py", "VALUE = 21\n")
        _ = self.commit()
        with mock.patch.object(ast, "parse", wraps=ast.parse) as parse:
            actual = affected.dependency_graph(self.repo, state_dir=self.cache_dir())
        self.assertEqual([call.kwargs["filename"] for call in parse.call_args_list],
                         ["scripts/component/test_subject.py"])
        self.assertEqual(actual, affected.dependency_graph(self.repo))

    def test_invalid_cache_rebuilds_without_changing_the_graph(self) -> None:
        expected = affected.dependency_graph(self.repo, state_dir=self.cache_dir())
        cache = self.cache_dir() / "affected-module-facts.json"
        for contents in ("broken json", "[]",
                         json.dumps({"format": -1, "extractor": affected.EXTRACTOR_VERSION, "blobs": {}}),
                         json.dumps({"format": affected.CACHE_FORMAT_VERSION, "extractor": -1, "blobs": {}}),
                         json.dumps({"format": affected.CACHE_FORMAT_VERSION, "extractor": affected.EXTRACTOR_VERSION,
                                     "blobs": {"bad": {"imports": None, "tokens": []}}})):
            with self.subTest(contents=contents):
                _ = cache.write_text(contents)
                with mock.patch.object(ast, "parse", wraps=ast.parse) as parse:
                    actual = affected.dependency_graph(self.repo, state_dir=self.cache_dir())
                self.assertGreater(parse.call_count, 0)
                self.assertEqual(actual, expected)

    def test_deleted_blob_is_pruned_and_new_targets_resolve_cached_facts(self) -> None:
        self.write("scripts/component/test_caller.py", "import test_future_subject\n")
        _ = self.commit()
        _ = affected.dependency_graph(self.repo, state_dir=self.cache_dir())
        self.write("scripts/component/test_future_subject.py", "VALUE = 42\n")
        _ = self.commit()
        blob = self.git("rev-parse", "HEAD:scripts/component/test_future_subject.py")
        with mock.patch.object(ast, "parse", wraps=ast.parse) as parse:
            graph, _ = affected.dependency_graph(self.repo, state_dir=self.cache_dir())
        self.assertEqual([call.kwargs["filename"] for call in parse.call_args_list],
                         ["scripts/component/test_future_subject.py"])
        self.assertEqual(graph["scripts/component/test_caller.py"],
                         {"scripts/component/test_future_subject.py"})
        (self.repo / "scripts/component/test_future_subject.py").unlink()
        _ = self.commit()
        with mock.patch.object(ast, "parse", side_effect=AssertionError("unchanged source parsed")):
            graph, _ = affected.dependency_graph(self.repo, state_dir=self.cache_dir())
        self.assertEqual(graph["scripts/component/test_caller.py"], set())
        self.assertNotIn(blob, affected.read_fact_cache(self.cache_dir() / "affected-module-facts.json"))

    def test_shared_blob_resolves_relative_imports_from_each_current_path(self) -> None:
        for component in ("first", "second"):
            self.write(f"scripts/{component}/test_adapter.py", "from . import subject\n")
            self.write(f"scripts/{component}/subject.py", "VALUE = 42\n")
        _ = self.commit()
        expected = affected.dependency_graph(self.repo)
        self.assertEqual(affected.dependency_graph(self.repo, state_dir=self.cache_dir()), expected)
        self.assertEqual(affected.dependency_graph(self.repo, state_dir=self.cache_dir()), expected)
        self.assertEqual(expected[0]["scripts/first/test_adapter.py"], {"scripts/first/subject.py"})
        self.assertEqual(expected[0]["scripts/second/test_adapter.py"], {"scripts/second/subject.py"})

    def test_unstaged_sources_and_symlinks_do_not_reuse_index_blob_facts(self) -> None:
        self.write("scripts/component/subject.py", "VALUE = 42\n")
        self.write("scripts/component/test_adapter.py", "VALUE = 43\n")
        self.write("scripts/component/target.txt", "VALUE = 44\n")
        (self.repo / "scripts/component/test_link.py").symlink_to("target.txt")
        _ = self.commit()
        _ = affected.dependency_graph(self.repo, state_dir=self.cache_dir())
        self.write("scripts/component/test_adapter.py", "import scripts.component.subject\n")
        self.write("scripts/component/target.txt", "import scripts.component.subject\n")
        actual = affected.dependency_graph(self.repo, state_dir=self.cache_dir())
        self.assertEqual(actual, affected.dependency_graph(self.repo))
        self.assertEqual(actual[0]["scripts/component/test_adapter.py"], {"scripts/component/subject.py"})
        self.assertEqual(actual[0]["scripts/component/test_link.py"], {"scripts/component/subject.py"})

    def test_bare_imports_select_each_matching_source_and_imports_select_through_each_step(self) -> None:
        self.write("scripts/component/subject.py", "VALUE = 1\n")
        self.write("scripts/duplicate/subject.py", "VALUE = 1\n")
        self.write("scripts/component/adapter.py", "from scripts.component import subject\n")
        self.write("scripts/component/adapter_cli.py", "import scripts.component.adapter\n")
        self.add_test("checks/test_qualified.py", "import scripts.component.adapter\n")
        self.add_test("checks/test_bare.py", "from subject import VALUE\n")
        self.add_test("checks/test_mention.py", 'SOURCE = "../component/subject.py"\n')
        self.certify()
        self.write("scripts/component/subject.py", "VALUE = 2\n")
        _ = self.commit()
        result = self.selection()
        self.assertCountEqual([path.name for path in result.modules],
                              ["test_bare.py", "test_qualified.py"])
        self.assertEqual(result.changed_files, ("scripts/component/subject.py",))
        # Bare imports conservatively cover every same-named source.
        self.certify()
        self.write("scripts/duplicate/subject.py", "VALUE = 3\n")
        _ = self.commit()
        self.assertCountEqual([path.name for path in self.selection().modules],
                              ["test_bare.py"])

    def test_imported_test_module_selects_its_importer_without_requesting_full_suite(self) -> None:
        self.add_test("agents/test_native_worker.py", "VALUE = 1\n")
        self.add_test("direct/test_workers.py", "from scripts.agents.test_native_worker import VALUE\n")
        self.certify()
        self.write("scripts/agents/test_native_worker.py", "VALUE = 2\n")
        _ = self.commit()
        self.assertCountEqual([path.name for path in self.selection().modules],
                              ["test_native_worker.py", "test_workers.py"])

    def test_package_initializers_and_relative_imports_are_dependencies(self) -> None:
        self.write("scripts/component/__init__.py", "VALUE = 1\n")
        self.write("scripts/component/subject.py", "VALUE = 1\n")
        self.write("scripts/component/adapter.py", "from . import subject\n")
        self.add_test("checks/test_package.py", "from scripts.component.adapter import subject\n")
        self.certify()
        self.write("scripts/component/__init__.py", "VALUE = 2\n")
        _ = self.commit()
        self.assertEqual([path.name for path in self.selection().modules], ["test_package.py"])

    def test_configuration_names_without_complete_paths_select_their_readers(self) -> None:
        self.write("config/limits.conf", "amount=1\n")
        self.write("scripts/component/reader.py", 'import conf\nVALUE = conf.read("limits").whole("amount")\n')
        self.add_test("checks/test_limits.py", "import reader\n")
        self.certify()
        self.record_configs({"test_limits.py": ["limits"]})
        self.write("config/limits.conf", "amount=2\n")
        _ = self.commit()
        result = self.selection()
        self.assertEqual(result.modules, (self.repo / "scripts/checks/test_limits.py",))

    def test_configuration_changes_select_recorded_readers(self) -> None:
        readers = (
            ("module", 'from scripts.lib import conf\nVALUE = conf.read("limits")\n'),
            ("module alias", 'from scripts.lib import conf as settings\nVALUE = settings.read("limits")\n'),
            ("qualified alias", 'import scripts.lib.conf as settings\nVALUE = settings.read("limits")\n'),
            ("qualified module", 'import scripts.lib.conf\nVALUE = scripts.lib.conf.read("limits")\n'),
            ("function", 'from scripts.lib.conf import read\nVALUE = read("limits")\n'),
            ("function alias", 'from scripts.lib.conf import read as load\nVALUE = load("settings/limits.conf")\n'),
            ("path token", 'SETTINGS = "settings/limits.conf"\n'),
            ("relative cycle", 'from . import adapter\nfrom scripts.lib import conf\nVALUE = conf.read("limits")\n'),
        )
        self.write("scripts/component/adapter.py", "from . import reader\n")
        self.add_test("checks/test_limits.py", "from scripts.component import adapter\n")
        for name, reader in readers:
            with self.subTest(reader=name):
                self.write("config/limits.conf", "amount=1\n")
                self.write("config/unrelated.conf", "amount=1\n")
                self.write("scripts/component/reader.py", reader)
                self.certify()
                self.record_configs({"test_limits.py": ["limits"]})
                self.write("config/limits.conf", "amount=2\n")
                _ = self.commit()
                self.assertEqual(self.selection().modules, (self.repo / "scripts/checks/test_limits.py",))
                self.certify()
                self.record_configs({"test_limits.py": ["limits"]})
                self.write("config/unrelated.conf", "amount=2\n")
                _ = self.commit()
                self.assertEqual(self.selection().modules, ())

        fixtures = (
            'from pathlib import Path\nVALUE = (Path(__file__).parents[2] / "config/limits.conf").read_text()\n',
            'from scripts.lib import conf\nVALUE = conf.read("limits")\n',
            'from pathlib import Path\nimport shutil\nshutil.copytree(Path(__file__).parents[2] / "config", "fixture")\n',
            'from pathlib import Path\nNAME = "limits"\nVALUE = (Path(__file__).parents[2] / "config" / f"{NAME}.conf").read_text()\n',
        )
        for fixture in fixtures:
            with self.subTest(fixture=fixture):
                self.write("config/limits.conf", "amount=1\n")
                self.write("scripts/component/reader_test_support.py", fixture)
                self.write("scripts/component/test_fixture.py", "from scripts.component import reader_test_support\n")
                self.write("scripts/checks/test_limits.py", "from scripts.component import test_fixture\n")
                self.certify()
                self.record_configs({})
                self.write("config/limits.conf", "amount=2\n")
                _ = self.commit()
                self.assertEqual(self.selection().modules, (self.repo / "scripts/checks/test_limits.py",))

        self.write("config/.conf", "amount=1\n")
        self.write("scripts/checks/test_limits.py", 'NAME = ".conf"\n')
        self.certify()
        self.write("config/.conf", "amount=2\n")
        _ = self.commit()
        self.assertEqual(self.selection().modules, (self.repo / "scripts/checks/test_limits.py",))

    def test_configuration_selection_reuses_all_source_facts(self) -> None:
        self.write("config/limits.conf", "amount=1\n")
        self.write("scripts/component/reader.py", 'from scripts.lib import conf\nVALUE = conf.read("limits")\n')
        self.write("scripts/component/adapter.py", "import reader\n")
        self.add_test("checks/test_limits.py", "from scripts.component import adapter\n")
        self.certify()
        self.record_configs({"test_limits.py": ["limits"]})
        _ = affected.select_affected(self.repo, self.base, self.modules, set(), state_dir=self.cache_dir())
        self.write("config/limits.conf", "amount=2\n")
        _ = self.commit()
        with mock.patch.object(ast, "parse", wraps=ast.parse) as parse:
            result = affected.select_affected(self.repo, self.base, self.modules, set(), state_dir=self.cache_dir())
        self.assertIsInstance(result, affected.AffectedSelection)
        assert isinstance(result, affected.AffectedSelection)
        self.assertEqual(result.modules, (self.repo / "scripts/checks/test_limits.py",))
        self.assertEqual(parse.call_count, 0)
        self.write("scripts/component/reader.py", 'from scripts.lib import conf\nVALUE = conf.read("limits").whole("amount")\n')
        _ = self.commit()
        with mock.patch.object(ast, "parse", wraps=ast.parse) as parse:
            changed = affected.select_affected(self.repo, self.base, self.modules, set(), state_dir=self.cache_dir())
        self.assertEqual(changed, affected.AffectedSelection(self.base,
            ("config/limits.conf", "scripts/component/reader.py"), result.modules))
        self.assertEqual([call.kwargs["filename"] for call in parse.call_args_list],
                         ["scripts/component/reader.py"])

    def test_unreferenced_inputs_select_only_tests_in_a_changed_python_folder(self) -> None:
        paths = ["scripts/lib/new.py", "scripts/other/conftest.py", "settings.json",
                 "scripts/production/gate.py", "scripts/production/affected_modules.py",
                 "scripts/agents/models_config.sh"]
        for path in paths:
            with self.subTest(path=path):
                self.write(path, "# changed\n")
                _ = self.commit()
                self.assertEqual(self.selection().modules, ())
                self.certify()

    def test_deleted_and_renamed_python_sources_select_direct_importers(self) -> None:
        self.write("scripts/component/deleted.py", "VALUE = 1\n")
        self.write("scripts/component/renamed.py", "VALUE = 1\n")
        self.add_test("checks/test_deleted.py", "import scripts.component.deleted\n")
        self.add_test("checks/test_old_name.py", "import scripts.component.renamed\n")
        self.add_test("checks/test_new_name.py", "import scripts.component.new\n")
        self.certify()
        (self.repo / "scripts/component/deleted.py").unlink()
        _ = self.commit()
        self.assertEqual([path.name for path in self.selection().modules], ["test_deleted.py"])
        self.certify()
        _ = self.git("mv", "scripts/component/renamed.py", "scripts/component/new.py")
        _ = self.commit()
        self.assertCountEqual([path.name for path in self.selection().modules],
                              ["test_old_name.py", "test_new_name.py"])

    def test_unreferenced_shell_files_and_outside_files_select_no_modules(self) -> None:
        self.add_test("component/test_orphan.py", "VALUE = 1\n")
        self.certify()
        self.write("scripts/component/new.sh", "true\n")
        _ = self.commit()
        self.assertEqual(self.selection().modules, ())
        self.certify()
        self.write("notes/unrelated.md", "new notes\n")
        _ = self.commit()
        self.assertEqual(self.selection().modules, ())

    def test_a_changed_test_selects_itself(self) -> None:
        self.add_test("checks/test_changed.py", "VALUE = 1\n")
        self.certify()
        self.write("scripts/checks/test_changed.py", "VALUE = 2\n")
        _ = self.commit()
        result = self.selection()
        self.assertEqual([path.name for path in result.modules], ["test_changed.py"])

    def test_selections_at_and_above_forty_percent_stay_affected(self) -> None:
        self.write("scripts/component/subject.py", "VALUE = 1\n")
        # Four of the ten original modules depend on this module.
        for index in range(4):
            self.write(f"scripts/other/test_unrelated_{index}.py", "import scripts.component.subject\n")
        self.certify()
        self.write("scripts/component/subject.py", "VALUE = 2\n")
        _ = self.commit()
        self.assertEqual(len(self.selection().modules), 4)
        self.write("scripts/other/test_unrelated_4.py", "import scripts.component.subject\n")
        _ = self.commit()
        self.assertEqual(len(self.selection().modules), 5)

    def test_dirty_paths_allow_selection_but_no_base_and_invalid_tests_require_full_runs(self) -> None:
        self.write("untracked.txt", "pending\n")
        self.assertEqual(self.selection().modules, ())
        _ = self.commit()
        self.assertEqual(affected.select_affected(self.repo, affected.NoCertifiedBase(), self.modules, affected.dirty_paths(self.repo)),
                         affected.FullSuite("no certified base"))
        self.write("scripts/component/invalid.py", "this is invalid (\n")
        self.write("scripts/component/test_broken.py", "this is invalid (\n")
        _ = self.commit()
        result = affected.select_affected(self.repo, self.base, self.modules, affected.dirty_paths(self.repo))
        self.assertIsInstance(result, affected.FullSuite)
        assert isinstance(result, affected.FullSuite)
        self.assertIn("graph error:", result.reason)
        self.assertIn("broken.py", result.reason)

    def test_imports_through_each_step_and_same_folder_select(self) -> None:
        self.write("scripts/component/subject.py", "VALUE = 1\n")
        self.write("scripts/adapters/adapter.py", "import scripts.component.subject\n")
        self.write("scripts/adapters/adapter_cli.py", "import scripts.adapters.adapter\n")
        self.add_test("checks/test_direct.py", "import scripts.component.subject\n")
        self.add_test("checks/test_indirect.py", "import scripts.adapters.adapter\n")
        self.add_test("component/test_neighbor.py", "VALUE = 1\n")
        self.add_test("component/test_named.py", "SOURCE = 'subject.py'\n")
        self.add_test("component/test_plain.py", "import subject\n")
        self.add_test("component/test_comment.py", "# subject\n")
        self.add_test("component/test_fragment.py", "SOURCE = 'subjects my_subject subject_helper'\n")
        self.add_test("checks/test_named.py", "SOURCE = 'subject.py'\n")
        self.certify()
        self.write("scripts/component/subject.py", "VALUE = 2\n")
        _ = self.commit()
        for removed in (False, True):
            with self.subTest(removed=removed):
                if removed:
                    (self.repo / "scripts/component/subject.py").unlink()
                    _ = self.commit()
                self.assertCountEqual(self.selection().modules,
                                      [self.repo / "scripts" / path for path in
                                       ("checks/test_direct.py", "checks/test_indirect.py", "component/test_named.py",
                                        "component/test_plain.py", "component/test_comment.py")])

    def test_complete_path_tokens_select_only_the_test_that_names_the_path(self) -> None:
        self.write("config/custom.json", "{}\n")
        self.write("verify.sh", "true\n")
        self.write("scripts/adapters/adapter.py", "# config/custom.json\n")
        self.write("scripts/adapters/adapter_cli.py", "import scripts.adapters.adapter\n")
        self.add_test("checks/test_path.py", "# ./config/custom.json\n")
        self.add_test("checks/test_root_path.py", "SCRIPT = 'verify.sh'\n")
        self.add_test("checks/test_fragment.py", "PATHS = 'custom.json old/config/custom.json config/custom.json.bak'\n")
        self.add_test("checks/test_indirect_path.py", "import scripts.adapters.adapter\n")
        self.certify()
        self.write("config/custom.json", '{"changed": true}\n')
        self.write("verify.sh", "false\n")
        _ = self.commit()
        self.assertCountEqual([path.name for path in self.selection().modules],
                              ["test_path.py", "test_root_path.py"])

        self.certify()
        self.write("scripts/component/tool.sh", "true\n")
        self.write("scripts/component/reader_test_support.py",
                   'from pathlib import Path\nTOOL = Path(__file__).with_name("tool.sh")\n'
                   + 'from scripts.component import relay_test_support\n')
        self.write("scripts/component/relay_test_support.py",
                   "from scripts.component import reader_test_support\n")
        self.write("scripts/component/test_fixture.py", "from scripts.component import relay_test_support\n")
        self.write("scripts/adapters/path_adapter.py",
                   "from scripts.component import reader_test_support\n")
        self.write("scripts/adapters/adapter_cli.py", "from scripts.adapters import path_adapter\n")
        for path, text in (
            ("component/test_support_path.py", "from scripts.component import relay_test_support\n"),
            ("checks/test_folder_path.py", "PARTS = 'component tool.sh'\n"),
            ("checks/test_basename.py", "NAME = 'tool.sh'\n"),
            ("checks/test_inherited_fixture.py", "from scripts.component import test_fixture\n"),
            ("checks/test_support_through_production.py", "from scripts.adapters import path_adapter\n"),
        ):
            self.add_test(path, text)
        self.certify()
        self.write("scripts/component/tool.sh", "false\n")
        _ = self.commit()
        self.assertCountEqual([path.name for path in self.selection().modules],
                              ["test_support_path.py", "test_folder_path.py", "test_inherited_fixture.py"])

    def test_a_test_only_helper_without_a_support_name_brings_its_scan(self) -> None:
        self.write("scripts/data/input.txt", "before\n")
        self.write("scripts/component/copy_fixture.py", COPY_SCAN)
        self.write("scripts/component/recorder.py", "from scripts.component import copy_fixture\n"
                   + "def record():\n    return copy_fixture.copy_data()\n")
        self.add_test("checks/test_copy.py", "from scripts.component import recorder\nrecorder.record()\n")
        self.add_test("checks/test_import.py", "from scripts.component import recorder\n")
        self.certify()
        self.write("scripts/data/input.txt", "after\n")
        _ = self.commit()
        self.assertEqual(self.selection().modules, (self.repo / "scripts/checks/test_copy.py",))

    def test_scans_follow_calls_and_keep_unknown_module_uses(self) -> None:
        self.write("scripts/component/copy_test_support.py", COPY_SCAN
                   + "def write_tool():\n    pass\n")
        self.write("scripts/component/relay_test_support.py",
                   "from scripts.component.copy_test_support import copy_data as copied\n"
                   + "def relay():\n    return copied()\n"
                   + "class Fixture:\n    def scan_fixture(self, root):\n        return root.rglob('*')\n")
        self.write("scripts/component/import_test_support.py", COPY_SCAN + "FILES = copy_data()\n")
        uses = {
            "named": "from scripts.component.copy_test_support import copy_data as copy\ncopy()\n",
            "dotted": "import scripts.component.copy_test_support\nscripts.component.copy_test_support.copy_data()\n",
            "relay": "from scripts.component import relay_test_support as relay\nrelay.relay()\n",
            "reexport": "from scripts.component.relay_test_support import copied as copy\ncopy()\n",
            "unknown_reexport": "from scripts.component import relay_test_support as relay\ngetattr(relay, name)()\n",
            "star": "from scripts.component.copy_test_support import *\ncopy_data()\n",
            "getattr": "from scripts.component import copy_test_support as tool\ngetattr(tool, name)()\n",
            "dictionary": ('from scripts.component import copy_test_support as tool\n'
                           + 'registry = tool.__dict__\nregistry["copy_data"]()\n'),
            "passed": "from scripts.component import copy_test_support as tool\ninvoke(tool)\n",
            "callback": "from scripts.component.copy_test_support import copy_data\ninvoke(copy_data)\n",
            "import_time": "from scripts.component import import_test_support\n",
            "fixture_class": ("from scripts.component.relay_test_support import Fixture\n"
                              + "class TestFixture(Fixture):\n    pass\n"),
            "unused": "from scripts.component.copy_test_support import copy_data\n",
            "other_call": "from scripts.component import copy_test_support as tool\ntool.write_tool()\n",
        }
        for name, text in uses.items():
            self.add_test(f"checks/test_{name}.py", text)
        self.certify()
        self.write("scripts/data/added.txt", "")
        self.assertEqual({path.stem for path in self.selection().modules},
                         {f"test_{name}" for name in uses if name not in {"unused", "other_call", "fixture_class"}})

    def test_real_checkout_copier_callers_keep_the_scan(self) -> None:
        """Check calls to runtime_files, copy_runtime, helper_files and copy_helpers."""
        dirty = affected.dirty_paths(ROOT)
        paths, blobs = affected.worktree_files(ROOT, dirty)
        copier = {"scripts.lib.runtime_copy_test_support.runtime_files",
                  "scripts.lib.runtime_copy_test_support.copy_runtime",
                  "scripts.lib.helper_tree_test_support.helper_files",
                  "scripts.lib.helper_tree_test_support.copy_helpers"}
        copier.update(name.rpartition(".")[0] for name in tuple(copier))
        calls: defaultdict[str, set[str]] = defaultdict(set)
        tests: dict[str, set[str]] = {}

        def references(node: ast.AST, scope: str) -> Iterator[tuple[str, str]]:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                scope += "." + node.name
            if isinstance(node, (ast.Name, ast.Attribute)) and (spelling := affected.dotted_name(node)):
                yield scope, spelling
            else:
                for child in ast.iter_child_nodes(node):
                    yield from references(child, scope)

        for path in paths:
            file = Path(path)
            module = ".".join(file.with_suffix("").parts).removesuffix(".__init__")
            try:
                tree = ast.parse((ROOT / path).read_text(encoding="utf-8"), filename=path)
            except SyntaxError:
                if is_test_module(path):
                    raise
                continue
            aliases: defaultdict[str, set[str]] = defaultdict(set)
            for node in ast.walk(tree):
                if not isinstance(node, (ast.Import, ast.ImportFrom)):
                    continue
                package = (file.parent.parts[:len(file.parent.parts) - node.level + 1]
                           if isinstance(node, ast.ImportFrom) and node.level else ())
                names = (*package, node.module) if isinstance(node, ast.ImportFrom) and node.module else package
                for alias in node.names:
                    key, target = alias.asname or alias.name, ".".join((*names, alias.name))
                    aliases[key].add(target)
                    calls[module if key == "*" else f"{module}.{key}"].add(target.removesuffix(".*"))
            scopes = {module}
            for scope, spelling in references(tree, module):
                scopes.add(scope)
                spelling = spelling.removesuffix(".__dict__")
                targets = calls[scope]
                targets.update((spelling, f"{module}.{spelling}"))
                head, separator, rest = spelling.partition(".")
                if head in {"self", "cls"}:
                    targets.add(scope.rpartition(".")[0] + separator + rest)
                for key, imports in aliases.items():
                    if spelling.startswith(key + ".") or spelling == key:
                        targets.update(name + spelling.removeprefix(key) for name in imports)
                    elif key.startswith(spelling + "."):
                        targets.update(imports)
            if is_test_module(path):
                tests[path] = scopes

        # Add a pattern that only the copier contributes to the graph.
        pattern = "copyscan-audit-marker.py"
        extract = affected.extract_facts

        def mark_copier(text: str, path: str) -> affected.SourceFacts:
            facts = extract(text, path)
            if path != "scripts/lib/runtime_copy_test_support.py":
                return facts
            return replace(facts, scan_scopes=tuple(
                replace(scope, scans=(*scope.scans, *(replace(scan, pattern=pattern) for scan in scope.scans)))
                if scope.name == "runtime_files" else scope for scope in facts.scan_scopes))

        with mock.patch.object(affected, "extract_facts", side_effect=mark_copier):
            graph = affected.graph_for_files(ROOT, paths, blobs, dirty, {}, worktree=True)
        callers = affected.reaching_files(calls, copier)
        expected = {path for path, scopes in tests.items() if scopes & callers}
        self.assertTrue(expected)
        helpers = affected.test_only_helpers(graph)
        missing = {path for path in expected if not any(
            scan.directory == "scripts" and scan.pattern == pattern and scan.recursive
            for source in affected.fixture_sources(graph.imports, helpers, path)
            for scan in (graph.repository_scans[source] if source == path
                         else graph.imported_test_scans.get(source, graph.repository_scans[source])))}
        self.assertEqual(missing, set())

    def test_a_change_selects_through_a_helper_and_two_production_modules(self) -> None:
        self.write("scripts/component/second.py", "VALUE = 1\n")
        self.write("scripts/component/first.py", "from scripts.component import second\n")
        self.write("scripts/component/cli.py", "from scripts.component import first\nif __name__ == '__main__':\n    pass\n")
        self.write("scripts/fixtures/first_test_support.py", "from scripts.component import first\n")
        self.add_test("checks/test_through.py", "from scripts.fixtures import first_test_support\n")
        self.certify()
        self.write("scripts/component/second.py", "VALUE = 2\n")
        _ = self.commit()
        self.assertEqual(self.selection().modules, (self.repo / "scripts/checks/test_through.py",))

    def test_a_called_copier_wrapper_keeps_the_scan_when_production_imports_it(self) -> None:
        self.write("scripts/component/copy_test_support.py", COPY_SCAN)
        self.write("scripts/component/wrapper.py", "from scripts.component.copy_test_support import copy_data\n"
                   + "def copy():\n    return copy_data()\n")
        self.write("scripts/component/runner.py", "from scripts.component import wrapper\n")
        imported = "from scripts.component import wrapper\n"
        self.add_test("checks/test_calls.py", imported + "wrapper.copy()\n")
        self.add_test("checks/test_imports.py", imported)
        self.certify()
        self.write("scripts/data/added.txt", "")
        self.assertEqual(self.selection().modules, (self.repo / "scripts/checks/test_calls.py",))

    def test_a_module_that_production_imports_is_not_followed(self) -> None:
        self.write("scripts/data/input.txt", "before\n")
        self.write("scripts/component/copy_tool.py", COPY_SCAN)
        self.write("scripts/component/runner.py", "from scripts.component import copy_tool\n")
        self.write("scripts/component/copy_main.py", COPY_SCAN + "if __name__ == '__main__':\n    copy_data()\n")
        self.add_test("checks/test_tool.py", "from scripts.component import copy_tool\n")
        self.add_test("checks/test_main.py", "from scripts.component import copy_main\n")
        self.certify()
        self.write("scripts/data/input.txt", "after\n")
        _ = self.commit()
        self.assertEqual(self.selection().modules, ())

    def test_a_changed_script_selects_tests_of_every_script_that_calls_it(self) -> None:
        self.write("scripts/component/tool.sh", "# runner.sh calls this file.\ntrue\n")
        self.write("scripts/component/runner.sh", 'source "$SCRIPT_DIR/tool.sh"\n')
        self.write("scripts/entry/front.sh", 'exec "$HOME/.claude/scripts/component/runner.sh"\n')
        self.write("scripts/entry/launch", 'exec "$SCRIPT_DIR/front.sh"\n')
        (self.repo / "scripts/entry/launch").chmod(0o755)
        self.write("scripts/other/elsewhere.sh", 'source "$SCRIPT_DIR/tool.sh"\n')
        self.write("scripts/other/fragment.sh", "cat old/component/tool.sh\n")
        self.write("scripts/component/helper.py", 'COMMAND = ["scripts/component/tool.sh"]\n')
        for name, text in (
            ("test_tool.py", "SCRIPT = 'scripts/component/tool.sh'\n"),
            ("test_runner.py", "PARTS = 'component runner.sh'\n"),
            ("test_front.py", "SCRIPT = 'scripts/entry/front.sh'\n"),
            ("test_launch.py", "SCRIPT = 'scripts/entry/launch'\n"),
            ("test_elsewhere.py", "SCRIPT = 'scripts/other/elsewhere.sh'\n"),
            ("test_fragment.py", "SCRIPT = 'scripts/other/fragment.sh'\n"),
            ("test_helper.py", "SCRIPT = 'scripts/component/helper.py'\n"),
            ("test_relative_front.py", "SCRIPT = 'SCRIPT_DIR/front.sh'\n"),
        ):
            self.add_test(f"checks/{name}", text)
        self.certify()
        expected = ["test_tool.py", "test_runner.py", "test_front.py", "test_launch.py"]
        for removed in (False, True):
            with self.subTest(removed=removed):
                if removed:
                    (self.repo / "scripts/component/tool.sh").unlink()
                else:
                    self.write("scripts/component/tool.sh", "# runner.sh calls this file.\nfalse\n")
                _ = self.commit()
                self.assertCountEqual([path.name for path in self.selection().modules], expected)
                self.certify()

    def test_dirty_paths_include_edits_untracked_files_deletions_and_renames(self) -> None:
        self.write("scripts/component/subject.py", "VALUE = 1\n")
        self.write("scripts/component/deleted.py", "VALUE = 1\n")
        self.write("scripts/component/old.py", "VALUE = 1\n")
        self.add_test("checks/test_dirty.py", "import scripts.component.subject\n")
        self.add_test("checks/test_new.py", "import scripts.component.new\n")
        self.add_test("checks/test_deleted.py", "import scripts.component.deleted\n")
        self.add_test("checks/test_old.py", "import scripts.component.old\n")
        self.add_test("checks/test_renamed.py", "import scripts.component.renamed\n")
        self.certify()
        self.write("scripts/component/subject.py", "VALUE = 2\n")
        self.write("scripts/component/new.py", "VALUE = 3\n")
        (self.repo / "scripts/component/deleted.py").unlink()
        _ = self.git("mv", "scripts/component/old.py", "scripts/component/renamed.py")
        result = self.selection()
        self.assertCountEqual([path.name for path in result.modules],
                              ["test_dirty.py", "test_new.py", "test_deleted.py", "test_old.py", "test_renamed.py"])
        self.assertEqual(result.changed_files,
                         ("scripts/component/deleted.py", "scripts/component/new.py", "scripts/component/old.py",
                          "scripts/component/renamed.py", "scripts/component/subject.py"))

    def test_removed_python_sources_reuse_both_graphs_without_parsing_or_cache_writes(self) -> None:
        self.write("scripts/component/subject.py", "VALUE = 1\n")
        self.add_test("checks/test_deleted.py", "import scripts.component.subject\n")
        self.certify()
        (self.repo / "scripts/component/subject.py").unlink()
        self.write("scripts/checks/test_deleted.py", "import scripts.component.subject\n# Source removed.\n")
        _ = self.commit()
        first = affected.select_affected(self.repo, self.base, self.modules, affected.dirty_paths(self.repo),
                                         state_dir=self.cache_dir())
        self.assertIsInstance(first, affected.AffectedSelection)
        with (mock.patch.object(ast, "parse", wraps=ast.parse) as parse,
              mock.patch.object(affected, "write_fact_cache", wraps=affected.write_fact_cache) as write,
              mock.patch.object(affected, "blob_texts", wraps=affected.blob_texts) as read):
            second = affected.select_affected(self.repo, self.base, self.modules, affected.dirty_paths(self.repo),
                                              state_dir=self.cache_dir())
        self.assertEqual(second, first)
        self.assertEqual(parse.call_count, 0)
        write.assert_not_called()
        read.assert_not_called()

    def test_a_dirty_python_test_does_not_write_the_fact_cache(self) -> None:
        self.add_test("checks/test_dirty.py", "VALUE = 1\n")
        self.certify()
        expected = affected.select_affected(self.repo, self.base, self.modules, affected.dirty_paths(self.repo),
                                            state_dir=self.cache_dir())
        self.assertIsInstance(expected, affected.AffectedSelection)
        self.write("scripts/checks/test_dirty.py", "VALUE = 2\n")
        with mock.patch.object(affected, "write_fact_cache", wraps=affected.write_fact_cache) as write:
            result = affected.select_affected(self.repo, self.base, self.modules, affected.dirty_paths(self.repo),
                                              state_dir=self.cache_dir())
        self.assertIsInstance(result, affected.AffectedSelection)
        assert isinstance(result, affected.AffectedSelection)
        self.assertEqual([path.name for path in result.modules], ["test_dirty.py"])
        write.assert_not_called()

    def test_invalid_non_test_python_sources_still_select_their_importers(self) -> None:
        self.write("scripts/component/subject.py", "VALUE = 1\n")
        self.add_test("checks/test_importer.py", "import scripts.component.subject\n")
        self.certify()
        self.write("scripts/component/subject.py", "this is invalid (\n")
        _ = self.commit()
        self.assertEqual([path.name for path in self.selection().modules], ["test_importer.py"])

    def test_a_deleted_test_does_not_select_its_folder_neighbors(self) -> None:
        self.add_test("checks/test_deleted.py", "VALUE = 1\n")
        self.add_test("checks/test_neighbor.py", "VALUE = 2\n")
        self.certify()
        deleted = self.repo / "scripts/checks/test_deleted.py"
        deleted.unlink()
        self.modules.remove(deleted)
        _ = self.commit()
        self.assertEqual(self.selection().modules, ())


class RepositoryScanInferenceTests(unittest.TestCase):
    """Infer repository scans from source text, without a Git fixture."""

    PATH: str = "scripts/checks/test_scan.py"
    HEADER: str = ("import ast, os, shutil, tempfile, unittest\nfrom dataclasses import dataclass\nfrom pathlib import Path\n"
                   + "ROOT = Path(__file__).resolve().parents[2]\n")

    def scans(self, body: str) -> frozenset[affected.RepositoryScan]:
        facts = affected.extract_facts(self.HEADER + body, self.PATH)
        cached = cast(object, json.loads(json.dumps(affected.encoded_scan_scopes(facts.scan_scopes))))
        self.assertEqual(affected.decoded_scan_scopes(cached), facts.scan_scopes)
        scans, _ = affected.repository_scan_graph(Path("/fixture"), {self.PATH: facts}, {})
        return scans[self.PATH]

    def selects(self, body: str, changed: str) -> bool:
        graph = affected.SourceGraph({}, {}, {}, {self.PATH: self.scans(body)})
        return affected.scans_repository_changes(graph, {self.PATH}, {changed}, self.PATH, {})

    def test_a_literal_loop_gives_one_scan_root_for_each_value(self) -> None:
        scans = self.scans("def files():\n"
                           + "    return [path for folder in ('scripts', 'config') for path in (ROOT / folder).rglob('*')]\n"
                           + "def pages():\n    for folder in ['docs']:\n        yield from (ROOT / folder).glob('*.md')\n"
                           + "def notes():\n    folders = ('notes', 'plans')\n"
                           + "    for folder in folders:\n        yield from (ROOT / folder).glob('*.md')\n")
        self.assertEqual(scans, {affected.RepositoryScan("scripts", "*", True), affected.RepositoryScan("config", "*", True),
                                 affected.RepositoryScan("docs", "*.md", False),
                                 affected.RepositoryScan("notes", "*.md", False),
                                 affected.RepositoryScan("plans", "*.md", False)})

    def test_a_syntax_tree_walk_is_not_a_folder_scan(self) -> None:
        self.assertEqual(self.scans("NODES = list(ast.walk(ast.parse('VALUE = 1')))\n"), frozenset())
        whole = {affected.RepositoryScan(".", "*", True)}
        self.assertEqual(self.scans("FOLDERS = list(os.walk(Path(os.environ['ROOT'])))\n"), whole)
        self.assertEqual(self.scans("def scan(ast):\n    return list(ast.walk(Path(os.environ['ROOT'])))\n"
                                    + "FOUND = scan(Path())\n"), whole)

    def test_an_unproven_loop_value_keeps_the_whole_tree_scan(self) -> None:
        bodies = (
            "def scan():\n    for folder in ('scripts',):\n        folder = folder + 'x'\n"
            + "        yield from (ROOT / folder).rglob('*.py')\n",
            "def scan():\n    folders = ['scripts']\n    folders.append('lib')\n"
            + "    for folder in folders:\n        yield from (ROOT / folder).rglob('*.py')\n",
            "def scan():\n    folders = ('scripts',)\n    try:\n        pass\n    except OSError as folders:\n        pass\n"
            + "    for folder in folders:\n        yield from (ROOT / folder).rglob('*.py')\n",
            "def scan():\n    folders = ('scripts',)\n    def change():\n        nonlocal folders\n        folders = ('lib',)\n"
            + "    change()\n    for folder in folders:\n        yield from (ROOT / folder).rglob('*.py')\n",
            "def scan():\n    folder = 'scripts'\n    def change():\n        nonlocal folder\n        folder = 'lib'\n"
            + "    for folder in ('scripts',):\n        change()\n        yield from (ROOT / folder).rglob('*.py')\n",
            "FOLDERS = ('scripts',)\ndef change():\n    global FOLDERS\n    FOLDERS = ('lib',)\n"
            + "for folder in FOLDERS:\n    FOUND = list((ROOT / folder).rglob('*.py'))\n",
            "def scan():\n    folders = ('scripts',)\n    def folders():\n        pass\n"
            + "    for folder in folders:\n        yield from (ROOT / folder).rglob('*.py')\n",
            "def scan():\n    folders = ('scripts',)\n    @register(folders := ('lib',))\n    def change():\n        pass\n"
            + "    for folder in folders:\n        yield from (ROOT / folder).rglob('*.py')\n",
            "def scan():\n    names = ('a', 'b', 'c', 'd', 'e', 'f')\n    for first in names:\n        for second in names:\n"
            + "            yield from (ROOT / first / second).rglob('*.py')\n",
        )
        for body in bodies:
            with self.subTest(body=body):
                self.assertEqual(self.scans(body), {affected.RepositoryScan(".", "*.py", True)})

    def graph_scans(self, body: str, helper: str, helper_text: str, *,
                    bind_calls: bool = False) -> frozenset[affected.RepositoryScan]:
        """Resolve the scans of the test file with one helper module that it imports."""
        facts = {self.PATH: affected.extract_facts(self.HEADER + body, self.PATH),
                 helper: affected.extract_facts(helper_text, helper)}
        imports = affected.SourceGraph({self.PATH: {helper}, helper: set()}, {}, {}, {})
        graph, _ = affected.repository_scan_graph(Path("/fixture"), facts, {}, imports if bind_calls else None)
        self.assertEqual(graph[helper], frozenset())
        return graph[self.PATH]

    def test_a_copier_dictionary_call_retains_the_scan(self) -> None:
        helper = "scripts/lib/runtime_copy_test_support.py"
        source = (ROOT / helper).read_text(encoding="utf-8")
        alias = "from scripts.lib import runtime_copy_test_support as tool\n"
        dotted = "import scripts.lib.runtime_copy_test_support\n"
        cases = (
            (alias, 'tool.__dict__["copy_runtime"](temp)'),
            (alias, 'registry = tool.__dict__\n    registry["copy_runtime"](temp)'),
            (dotted, 'scripts.lib.__dict__["runtime_copy_test_support"].copy_runtime(temp)'),
        )
        for imported, call in cases:
            with self.subTest(call=call):
                scans = self.graph_scans(imported + f"def install(temp):\n    {call}\n", helper, source, bind_calls=True)
                self.assertEqual({scan.directory for scan in scans}, {"scripts", "config"})

    def test_a_method_on_an_imported_string_does_not_add_the_module_scan(self) -> None:
        helper = "scripts/component/copy_test_support.py"
        source = COPY_SCAN + "CARGO_STUB = 'cargo --version'\n"
        imported = "from scripts.component.copy_test_support import CARGO_STUB\n"
        self.assertEqual(self.graph_scans(imported + "CARGO_STUB.replace('cargo', 'rustc')\n", helper, source,
                                          bind_calls=True), frozenset())

    def test_an_unknown_argument_keeps_the_scan_of_an_imported_function(self) -> None:
        helper = "scripts/checks/scan_test_support.py"
        source = "from pathlib import Path\ndef files(root=Path.cwd()):\n    return root.rglob('*.py')\n"
        imported = "from scripts.checks.scan_test_support import files\n"
        for call in ("files()", "files(Path.cwd())"):
            with self.subTest(call=call):
                self.assertEqual(self.graph_scans(imported + call, helper, source, bind_calls=True),
                                 {affected.RepositoryScan(".", "*.py", True)})

    def test_a_scratch_tree_call_is_no_repository_scan(self) -> None:
        helper = "scripts/lib/scratch_tree_test_support.py"
        text = (ROOT / helper).read_text(encoding="utf-8")
        bodies = (
            "from scripts.lib.scratch_tree_test_support import scratch_rglob\n"
            + "def files(root):\n    return list(scratch_rglob(root))\ndef test():\n    return files(ROOT / 'docs')\n",
            "from scripts.lib import scratch_tree_test_support as tree\n"
            + "def test():\n    return list(tree.scratch_glob(ROOT / 'docs', '*.md'))\n",
            "from scripts.lib.scratch_tree_test_support import scratch_rglob\n"
            + "def files(case):\n    return sorted(scratch_rglob(case.root, '*.md'))\n",
            "from scripts.lib.scratch_tree_test_support import scratch_ls_files\n"
            + "def listed():\n    return scratch_ls_files(ROOT / 'docs', '--others').stdout\n",
        )
        for body in bodies:
            with self.subTest(body=body):
                self.assertEqual(self.graph_scans(body, helper, text), frozenset())

    def test_a_scan_function_with_the_scratch_tree_name_from_elsewhere_keeps_its_scan(self) -> None:
        local = ("def scratch_rglob(root, pattern='*'):\n    return root.rglob(pattern)\n"
                 + "FOUND = list(scratch_rglob(Path(os.environ['ROOT'])))\n")
        self.assertEqual(self.scans(local), {affected.RepositoryScan(".", "*", True)})
        helper = "scripts/checks/tree_support.py"
        imported = ("from scripts.checks.tree_support import scratch_rglob\n"
                    + "def test():\n    return list(scratch_rglob(ROOT / 'docs'))\n")
        self.assertEqual(self.graph_scans(imported, helper, "def scratch_rglob(root, pattern='*'):\n    return root.rglob(pattern)\n"),
                         {affected.RepositoryScan("docs", "*", True)})

    def test_a_module_that_binds_or_patches_a_scratch_tree_name_keeps_its_scan(self) -> None:
        helper = "scripts/lib/scratch_tree_test_support.py"
        text = (ROOT / helper).read_text(encoding="utf-8")
        imported = "from scripts.lib.scratch_tree_test_support import scratch_rglob\n"
        bodies = (
            imported + "def test():\n    for scratch_rglob in (lambda root: root.rglob('*'),):\n"
            + "        return list(scratch_rglob(ROOT / 'docs'))\n",
            imported + "def bind():\n    global scratch_rglob\n    scratch_rglob = lambda root: root.rglob('*')\n"
            + "def test():\n    return list(scratch_rglob(ROOT / 'docs'))\n",
            "from unittest import mock\nfrom scripts.lib import scratch_tree_test_support as tree\n" + imported
            + "def test():\n    with mock.patch.object(tree, '_refuse_checkout'):\n"
            + "        return list(scratch_rglob(ROOT / 'docs'))\n",
            "import scripts.lib.scratch_tree_test_support\n"
            + "def test():\n    return list(scripts.lib.scratch_tree_test_support.scratch_rglob(ROOT / 'docs'))\n",
            imported + "from another_module import *\n"
            + "def test():\n    return list(scratch_rglob(ROOT / 'docs'))\n",
            "from scripts.lib import scratch_tree_test_support as tree\n" + imported
            + "tree._refuse_checkout = lambda root: None\n"
            + "def test():\n    return list(scratch_rglob(ROOT / 'docs'))\n",
            "import scripts.lib.scratch_tree_test_support as tree\n"
            + "tree.scratch_rglob = lambda root: root.rglob('*')\n"
            + "def test():\n    return list(tree.scratch_rglob(ROOT / 'docs'))\n",
        )
        for body in bodies:
            with self.subTest(body=body):
                self.assertEqual(self.graph_scans(body, helper, text), {affected.RepositoryScan("docs", "*", True)})

    def test_scratch_tree_star_import_keeps_an_unknown_root(self) -> None:
        imports = (
            "from scripts.lib.scratch_tree_test_support import scratch_rglob\nfrom another_module import *\n",
            "from scripts.lib.scratch_tree_test_support import *\n",
        )
        for statement in imports:
            with self.subTest(statement=statement):
                self.assertEqual(self.scans(statement + "def test(case):\n    return list(scratch_rglob(case.root))\n"),
                                 {affected.RepositoryScan(".", "*", True)})

    def test_scratch_tree_imported_wrapper_keeps_an_unknown_root(self) -> None:
        helper = "scripts/checks/tree_support.py"
        imported = "from scripts.checks.tree_support import files\n"
        scratch_import = "from scripts.lib.scratch_tree_test_support import scratch_rglob\n"
        wrapped = scratch_import + "def files(root):\n    return list(scratch_rglob(root))\n"
        with_star = "from another_module import *\n" + wrapped
        plain = "def files(root):\n    return list(root.rglob('*'))\n"
        whole = {affected.RepositoryScan(".", "*", True)}
        cases: tuple[tuple[str, str, set[affected.RepositoryScan]], ...] = (
            ("case.root", with_star, whole),
            ("root=case.root", with_star, whole),
            ("ROOT / 'docs'", with_star, {affected.RepositoryScan("docs", "*", True)}),
            ("Path('/scratch')", with_star, set()),
            ("case.root", wrapped, set()),
            ("case.root", plain, set()),
        )
        for argument, source, expected in cases:
            with self.subTest(argument=argument, source=source):
                body = imported + f"def test(case):\n    return files({argument})\n"
                self.assertEqual(self.graph_scans(body, helper, source), expected)

    def test_scratch_tree_guard_changes_keep_the_scan(self) -> None:
        imported = "from scripts.lib.scratch_tree_test_support import scratch_rglob\n"
        changes = (
            "from unittest import mock\nfrom scripts.lib import scratch_tree_test_support as tree\n"
            + "mock.patch.object(tree, 'CHECKOUTS', ()).start()\n",
            "from unittest import mock\n"
            + "mock.patch('scripts.lib.scratch_tree_test_support.CHECKOUTS', ()).start()\n",
            "import scripts.lib.scratch_tree_test_support as t\nt.CHECKOUTS = ()\n",
            "from scripts.lib import scratch_tree_test_support\nscratch_tree_test_support.CHECKOUTS = ()\n",
            "import scripts.lib as lib\nlib.scratch_tree_test_support.CHECKOUTS = ()\n",
            "from scripts import lib as package\npackage.scratch_tree_test_support.CHECKOUTS = ()\n",
        )
        for change in changes:
            with self.subTest(change=change):
                body = imported + change + "def test(case):\n    return list(scratch_rglob(case.root))\n"
                self.assertEqual(self.scans(body), {affected.RepositoryScan(".", "*", True)})

    def test_a_scratch_tree_call_refuses_a_checkout_root(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            scratch = Path(folder)
            _ = (scratch / "a.md").write_text("a\n", encoding="utf-8")
            self.assertEqual(list(scratch_tree.scratch_glob(scratch, "*.md")), [scratch / "a.md"])
            self.assertEqual(list(scratch_tree.scratch_rglob(scratch)), [scratch / "a.md"])
            for variable in sorted(scratch_tree.GIT_REDIRECTS):
                with self.subTest(variable=variable), self.assertRaisesRegex(ValueError, f"sets {variable}"):
                    _ = scratch_tree.scratch_ls_files(scratch, environment={variable: str(ROOT / ".git")})
        refusals = (
            lambda: scratch_tree.scratch_glob(ROOT / "docs", "*.md"),
            lambda: scratch_tree.scratch_rglob(ROOT.parent),
            lambda: scratch_tree.scratch_ls_files(ROOT / "scripts"),
        )
        for refusal in refusals:
            with self.subTest(refusal=refusal), self.assertRaisesRegex(ValueError, "is not a temporary fixture folder"):
                _ = refusal()

    def test_scratch_tree_patterns_refuse_parent_parts(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            for scan in (scratch_tree.scratch_glob, scratch_tree.scratch_rglob):
                with self.subTest(scan=scan), self.assertRaisesRegex(ValueError, "contains a parent directory"):
                    _ = scan(Path(folder), "*/../outside")

    def test_scratch_tree_patterns_refuse_checkout_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "file-link").symlink_to(__file__)
            (root / "dir-link").symlink_to(ROOT / "docs", target_is_directory=True)
            for scan in (scratch_tree.scratch_glob, scratch_tree.scratch_rglob):
                for pattern in ("file-link", "dir-*/missing-name"):
                    with (self.subTest(scan=scan, pattern=pattern),
                          self.assertRaisesRegex(ValueError, "overlaps the checkout")):
                        _ = list(scan(root, pattern))

    def test_scratch_tree_glob_can_return_the_checked_root(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "scratch"
            root.mkdir()
            (root / "child").mkdir()
            checkout = Path(folder) / "checkout"
            checkout.mkdir()
            with mock.patch.object(scratch_tree, "CHECKOUTS", (checkout,)):
                for scan in (scratch_tree.scratch_glob, scratch_tree.scratch_rglob):
                    with self.subTest(scan=scan):
                        self.assertEqual(set(scan(root, "**")), {root, root / "child"})

    def test_the_loop_value_limit_allows_a_product_up_to_the_limit(self) -> None:
        scans = self.scans("def scan():\n    for first in ('a', 'b', 'c', 'd'):\n"
                           + "        for second in ('e', 'f', 'g', 'h', 'i', 'j', 'k', 'l'):\n"
                           + "            yield from (ROOT / first / second).glob('*.py')\n")
        self.assertEqual(len(scans), affected.LOOP_VARIANT_LIMIT)
        self.assertIn(affected.RepositoryScan("d/l", "*.py", False), scans)

    def test_a_name_filter_rejects_names_only_before_a_file_read(self) -> None:
        runtime = ("def runtime_files():\n    helpers = ('test_support.py',)\n"
                   + "    return tuple(path.relative_to(ROOT) for folder in ('scripts', 'config')\n"
                   + "                 for path in sorted((ROOT / folder).rglob('*'))\n"
                   + "                 if (path.is_file() or path.is_symlink() and path.is_dir()) and '__pycache__' not in path.parts\n"
                   + "                 and (path.suffix != '.py' or not path.name.startswith('test_') or path.name in helpers))\n")
        pages = ("def pages():\n    for path in (ROOT / 'docs').glob('*'):\n"
                 + "        if not path.is_file() or path.name.startswith('draft_'):\n            continue\n        yield path.read_text()\n")
        suffix = pages.replace("not path.is_file() or path.name.startswith('draft_')", "path.suffix == '.txt'")
        named = pages.replace("not path.is_file() or path.name.startswith('draft_')", "path.name not in ('a.md',)")
        whole_body = ("def pages():\n    for path in (ROOT / 'docs').glob('*'):\n"
                      + "        if not path.name.startswith('draft_'):\n            print(path.read_text())\n")
        cases = (
            (runtime, "scripts/x/test_x.py", False), (runtime, "scripts/a.py", True),
            (runtime, "scripts/x/test_support.py", True), (runtime, "scripts/x/test_notes.txt", True),
            (runtime, "config/gate.conf", True),
            (pages, "docs/draft_a.md", False), (pages, "docs/a.md", True),
            (suffix, "docs/a.txt", False), (suffix, "docs/a.md", True),
            (named, "docs/b.md", False), (named, "docs/a.md", True),
            (whole_body, "docs/draft_a.md", False), (whole_body, "docs/a.md", True),
            (runtime.replace("('test_support.py',)", "{'test_support.py'}"), "scripts/x/test_x.py", True),
            (pages.replace("        yield path.read_text()\n", "        yield path.read_text()\n    else:\n        pass\n"),
             "docs/draft_a.md", True),
            (pages.replace("        yield path.read_text()\n", "        yield path.read_text()\n    print(path)\n"),
             "docs/draft_a.md", True),
            (pages.replace("yield path.read_text()", "yield lambda: path.read_text()"), "docs/draft_a.md", True),
            ("def f():\n    for p in (ROOT / 'docs').glob('*'):\n        if (q := p).is_file() and not p.name.startswith('draft_'):\n"
             + "            print(q)\n", "docs/draft_a.md", True),
        )
        for body, changed, selected in cases:
            with self.subTest(body=body, changed=changed):
                self.assertEqual(self.selects(body, changed), selected)

    def test_a_missing_argument_takes_the_parameter_default(self) -> None:
        cases = (
            ("def scan(root=ROOT / 'docs'):\n    return list(root.glob('*.md'))\ndef test():\n    return scan()\n",
             "docs/a.md", True),
            ("def scan(root=ROOT / 'docs'):\n    return list(root.glob('*.md'))\ndef test():\n    return scan()\n",
             "notes/a.md", False),
            ("def scan(*, root=ROOT / 'docs'):\n    return list(root.glob('*.md'))\ndef test():\n    return scan()\n",
             "docs/a.md", True),
            ("def scan(root=Path.cwd()):\n    return list(root.glob('*.md'))\ndef test():\n    return scan()\n",
             "notes/a.md", True),
            ("def scan(root=None):\n    return list(root.glob('*.md'))\ndef test():\n    return scan(ROOT / 'docs')\n",
             "notes/a.md", False),
            ("def scan(root=None):\n    return list(root.glob('*.md'))\ndef test():\n    return scan(ROOT / 'docs')\n",
             "docs/a.md", True),
        )
        for body, changed, selected in cases:
            with self.subTest(body=body, changed=changed):
                self.assertEqual(self.selects(body, changed), selected)

    def test_unproven_reads_keep_their_scan(self) -> None:
        cases = (
            ("f = 'notes'\nclass Folders:\n    for f in ('docs',):\n"
             + "        FILES = [q for x in ('a',) for q in (ROOT / f).glob('*')]\n", "notes/a.md"),
            ("f = 'notes'\nclass Folders:\n    for f in ('docs',):\n"
             + "        FILES = [list((ROOT / f).glob('*')) for x in ('a',)]\n", "notes/a.md"),
            ("FOLDER = ROOT / 'notes'\nclass Folders:\n    FOLDER = ROOT / 'docs'\n"
             + "    FILES = [q for x in ('a',) for q in FOLDER.glob('*')]\n", "notes/a.md"),
            ("def collect():\n    global p\n    for p in (ROOT / 'docs').glob('*'):\n"
             + "        if p.name.startswith('draft_'):\n            continue\n"
             + "def later():\n    return p.read_text()\n", "docs/draft_a.md"),
            ("def outer():\n    p = None\n    def collect():\n        nonlocal p\n"
             + "        for p in (ROOT / 'docs').glob('*'):\n            if p.name.startswith('draft_'):\n"
             + "                continue\n    collect()\n    return p.read_text()\n", "docs/draft_a.md"),
            ("FOLDERS = ('docs', 'notes')\nclass Folders:\n    FOLDERS = ('docs',)\n"
             + "    FILES = [p for x in ('a',) for f in FOLDERS for p in (ROOT / f).glob('*.md')]\n", "notes/a.md"),
            ("FOLDERS = ('docs', 'notes')\nclass Folders:\n    for x in ('a',):\n        for f in FOLDERS:\n"
             + "            FOUND = list((ROOT / f).glob('*.md'))\n    FOLDERS = ('docs',)\n", "notes/a.md"),
            ("def f():\n    return [p for p in (ROOT / 'docs').glob('*') if p.read_text() if not p.name.startswith('draft_')]\n",
             "docs/draft_a.md"),
            ("def f():\n    for p in (ROOT / 'docs').glob('*'):\n        if 'x' in p.read_text() and not p.name.startswith('draft_'):\n"
             + "            print(p)\n", "docs/draft_a.md"),
            ("def f():\n    folders = ['docs']\n    folders.append('notes')\n    for folder in folders:\n"
             + "        yield from (ROOT / folder).glob('*.md')\n", "notes/a.md"),
            ("def f():\n    keep = {'a.md'}\n    keep.add('b.md')\n    return [p for p in (ROOT / 'docs').glob('*') if p.name in keep]\n",
             "docs/b.md"),
            ("class Other(unittest.TestCase):\n    def setUp(self):\n        self.root = Path(tempfile.mkdtemp())\n"
             + "class Case(unittest.TestCase):\n    @property\n    def root(self):\n        return ROOT / 'docs'\n"
             + "    def test_scan(self):\n        return list(self.root.glob('*.md'))\n", "docs/a.md"),
            ("class Other(unittest.TestCase):\n    def setUp(self):\n        self.root = Path(tempfile.mkdtemp())\n"
             + "@dataclass\nclass Fixture:\n    root: Path\n    def files(self):\n        return list(self.root.glob('*.md'))\n"
             + "def use():\n    return Fixture(ROOT / 'docs').files()\n", "docs/a.md"),
            ("from scripts.lib import support\nclass Case(unittest.TestCase):\n    def setUp(self):\n"
             + "        self.root = Path(tempfile.mkdtemp())\n        support.point_at_repository(self)\n"
             + "    def test_scan(self):\n        return list(self.root.glob('*.md'))\n", "a.md"),
            ("def f():\n    tmp = Path(tempfile.mkdtemp())\n    (tmp / 'link').symlink_to(ROOT / 'docs')\n"
             + "    return list((tmp / 'link').glob('*.md'))\n", "docs/a.md"),
            ("def f():\n    tmp = Path(tempfile.mkdtemp())\n    shutil.copytree(ROOT / 'docs', tmp / 'docs')\n"
             + "    return [p.read_text() for p in (tmp / 'docs').glob('*.md')]\n", "docs/a.md"),
            ("def f():\n    fns = []\n    for p in (ROOT / 'docs').glob('*'):\n        if p.name.startswith('draft_'):\n"
             + "            continue\n        fns.append(lambda: p.read_text())\n    return fns\n", "docs/draft_a.md"),
            ("def f():\n    folders = ('docs',)\n    try:\n        pass\n    except Exception as folders:\n        pass\n"
             + "    for folder in folders:\n        yield from (ROOT / folder).glob('*.md')\n", "docs/a.md"),
            ("def f():\n    found = [p for p in (ROOT / 'docs').glob('*') if (last := p) and not p.name.startswith('draft_')]\n"
             + "    return last.read_text()\n", "docs/draft_a.md"),
            ("def f():\n    with tempfile.TemporaryDirectory() as tmp:\n        for _ in range(2):\n"
             + "            list(Path(tmp).glob('*.md'))\n            tmp = ROOT / 'docs'\n", "docs/a.md"),
            ("from unittest import mock\nclass Case(unittest.TestCase):\n    def setUp(self):\n"
             + "        self.root = Path(tempfile.mkdtemp())\n"
             + "    @mock.patch('scripts.checks.test_scan.Case.root', ROOT / 'docs', create=True)\n"
             + "    def test_scan(self):\n        return list(self.root.glob('*.md'))\n", "docs/a.md"),
            ("class Case(unittest.TestCase):\n    def setUp(self):\n        self.root = Path(tempfile.mkdtemp())\n"
             + "        vars(self)['root'] = ROOT / 'docs'\n    def test_scan(self):\n        return list(self.root.glob('*.md'))\n",
             "docs/a.md"),
            ("def f():\n    return list(Path(tempfile.mkdtemp(dir=ROOT)).parent.glob('*.md'))\n", "a.md"),
        )
        for body, changed in cases:
            with self.subTest(body=body):
                self.assertTrue(self.selects(body, changed))


if __name__ == "__main__":
    _ = unittest.main()
