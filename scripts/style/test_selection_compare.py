"""Test selection comparison against private copies of a unit."""

from __future__ import annotations

import io
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing, redirect_stdout
from dataclasses import replace
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.lib import conf
from scripts.lib.git_blob import git_blob_id
from scripts.style import selection_compare, style_config, style_ledger, style_reader
from scripts.style.style_plan_test_support import CLASS_RULES, StylePlanFixture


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


class SelectionCompareTests(StylePlanFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        binary = shutil.which("cargo-style")
        if binary is None:
            self.skipTest("requires the installed cargo-style")
        if shutil.which("bwrap") is None:
            self.skipTest("requires bubblewrap")
        _ = self.rule("read")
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
        _ = conf.path("style_reader").write_text(
            f"reader=python\nselection=python\nmembership=python\n# whole: 1..\nprotocol={protocol}\n"
            + f"# text:\nminimum_version={crate_version}\n")
        style_reader.reset_reader_cache()
        self.addCleanup(style_reader.reset_reader_cache)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"STYLE_READER_BINARY": binary})))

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
        _ = shutil.copytree(conf.directory(), config_folder)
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


if __name__ == "__main__":
    _ = unittest.main()
