"""Production readers use explicit names and one document format."""
from __future__ import annotations

import json
import os
import re
import subprocess
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.agents import remote
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import production_doc, session_staff, showrunners, staff
from scripts.production.production_names import GUARD_READY_FILE, MERGE_CHECKOUT_FIELD, NOTES_DIRECTORY
from scripts.lib.user_zone import user_zone
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id


def enrolled_document(doc: Path, integration: Path) -> None:
    """Write an enrolled document."""
    doc.parent.mkdir(parents=True, exist_ok=True)
    _ = doc.write_text(f"- **{MERGE_CHECKOUT_FIELD}:** `{integration}`\n")


class ProductionUnitsSourceTests(unittest.TestCase):
    def test_scripts_do_not_read_or_write_production_units_tables(self) -> None:
        scripts = Path(__file__).resolve().parents[1]
        table_reference = re.compile(
            r"(?i:#{2}(?:[ \t]|\\[st][+*]?)+units\b)" +
            r"|\|[ \t]*Unit[ \t]*\|[ \t]*(?:Worktree|Branch|Plan|Port|Owns)[ \t]*\|" +
            r"""|["']Unit["'] in (\w+) and ["'](?:Worktree|Branch|Plan|Port|Owns)["'] in \1"""
        )
        source_suffixes = {"", ".py", ".sh", ".bash", ".zsh", ".rs", ".cjs", ".mjs", ".js", ".jq", ".tmpl", ".html"}
        findings: list[str] = []
        for path in sorted(scripts.rglob("*")):
            if (path.suffix not in source_suffixes or not path.is_file()
                    or path.name.startswith("test_") or path.stem.endswith(("_test", "_test_support"))
                    or any(part in {"tests", "fixtures"} for part in path.relative_to(scripts).parts)):
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if table_reference.search(line):
                    findings.append(f"{path.relative_to(scripts)}:{number}")
        self.assertEqual(findings, [], "Read unit membership from staff.")

    def test_scripts_do_not_read_or_write_production_log_lines(self) -> None:
        root = Path(__file__).resolve().parents[1]
        references = re.compile(r'''(?:\\?\*){2}Log:(?:\\?\*){2}|\b(?:production_field|optional_field)\([^)]*["']Log["']''')
        findings: list[str] = []
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            if ({"test", "tests", "fixtures", "__pycache__"}.intersection(relative.parts)
                    or "test" in path.stem.split("_") or not path.is_file()
                    or path.suffix not in {"", ".py", ".sh", ".zsh", ".bash", ".rs", ".js", ".ts"}):
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if references.search(line):
                    findings.append(f"{relative.as_posix()}:{number}")
        self.assertEqual(findings, [], "Read showrunner_log from staff.")


class ProductionDocumentTests(StaffTestCase):
    def test_showrunner_folder_uses_git_and_refuses_a_document_outside_git(self) -> None:
        checkout = self.root / "checkout"
        nested = checkout / "docs/plans"
        nested.mkdir(parents=True)
        _ = self.fixture_git(checkout, "init", "-qb", "main")
        document = nested / "production.md"
        _ = document.write_text("# Production\n")
        link = self.root / "linked-docs"
        link.symlink_to(nested, target_is_directory=True)
        self.assertEqual(session_staff.showrunner_folder(link / document.name), checkout)
        with self.assertRaisesRegex(production_doc.Refusal, "must be in a Git checkout"):
            _ = session_staff.showrunner_folder(self.root / "other.md")

    def test_new_document_keeps_its_explicit_name_before_staff_publication(self) -> None:
        _ = self.fixture_git(self.root, "init", "-qb", "main")
        document = self.root / "different-production.md"
        _ = document.write_text("# New production\n")
        production = production_doc.read_new_production(document, "new-showrunner", log=staff.ShowrunnerLog(Path("log.md")))
        self.assertEqual((production.name, production.doc, production.checkout, production.log),
                         ("new-showrunner", document, self.root, self.root / "log.md"))
        self.assertIsNone(staff.initial_snapshot().by_path("new-showrunner"))

    def test_existing_document_uses_the_same_fields_with_its_staff_name(self) -> None:
        _ = self.fixture_git(self.root, "init", "-qb", "release")
        document = self.root / "different-production.md"
        _ = document.write_text("# Existing production\n")
        row = fixture_member("showrunner", name="retained-name", doc=staff.LiveDoc("natedev", document),
                             showrunner_log=staff.ShowrunnerLog(Path("nested/log.md")))
        expected = production_doc.Production(document, row.name, "release", self.root,
                                             self.root / "nested/log.md", user_zone(), row)
        self.assertEqual(production_doc.read_production(row.name, staff.snapshot()), expected)
        wrapped = staff.set_doc(row.id, staff.WrappedDoc("natedev", document))
        self.assertEqual(production_doc.read_production(row.name, staff.snapshot()), replace(expected, owner=wrapped))

    def test_current_production_reads_a_moved_document_at_its_new_path(self) -> None:
        _ = self.fixture_git(self.root, "init", "-qb", "main")
        old = self.root / "old-production.md"
        _ = old.write_text("# Production\n")
        row = fixture_member("showrunner", name="moved", doc=staff.LiveDoc("natedev", old))
        production = production_doc.read_production(row)
        self.assertIs(production_doc.current_production(production), production)
        new = self.root / "new-production.md"
        _ = old.rename(new)
        moved = staff.set_doc(row.id, staff.LiveDoc("natedev", new))
        self.assertEqual(production_doc.current_production(production), replace(production, doc=new, owner=moved))

    def test_staff_log_must_name_a_separate_file_below_the_checkout(self) -> None:
        _ = self.fixture_git(self.root, "init", "-qb", "main")
        document = self.root / "different-production.md"
        _ = document.write_text("# Production\n")
        row = fixture_member("showrunner", name="retained-name", doc=staff.LiveDoc("natedev", document))
        for log in ("/outside/log.md", "../log.md", "."):
            with self.subTest(log=log), self.assertRaisesRegex(staff.StaffUnreadable, "must name a file relative"):
                _ = staff.StaffRow.from_json({**row.to_json(), "showrunner_log": log})
        (self.root / "escape").symlink_to(self.root.parent, target_is_directory=True)
        for log in ("escape/log.md", document.name):
            binding = staff.ShowrunnerLog(Path(log))
            with self.subTest(log=log), self.assertRaisesRegex(production_doc.Refusal, "must name a separate file"):
                _ = production_doc.read_production(replace(row, showrunner_log=binding))
        with self.assertRaisesRegex(production_doc.Refusal, "the staff row has no showrunner_log"):
            _ = production_doc.read_production(replace(row, showrunner_log=staff.SHOWRUNNER_LOG_UNFILLED))

    def test_no_reader_reads_a_document_log_line(self) -> None:
        _ = self.fixture_git(self.root, "init", "-qb", "main")
        document = self.root / "legacy-production.md"
        _ = document.write_text("# Production\n- **Log:** `document.log`\n")
        row = fixture_member("showrunner", name="legacy-log", doc=staff.LiveDoc("natedev", document),
                             showrunner_log=staff.ShowrunnerLog(Path("staff.log")))
        self.assertEqual(production_doc.read_production(row).log, self.root / "staff.log")
        unfilled = replace(row, showrunner_log=staff.SHOWRUNNER_LOG_UNFILLED)
        with self.assertRaisesRegex(production_doc.Refusal, "the staff row has no showrunner_log"):
            _ = production_doc.read_production(unfilled)
        with self.assertRaisesRegex(production_doc.Refusal, "the staff row has no showrunner_log"):
            _ = session_staff.showrunner_log(document, staff.SHOWRUNNER_LOG_UNFILLED, self.root)
        default = staff.ShowrunnerLog(Path("legacy-log-log.md"))
        self.assertEqual(session_staff.showrunner_log_binding(document, staff.SHOWRUNNER_LOG_UNFILLED, default=default),
                         default)

    def test_old_checkout_field_does_not_select_the_showrunner_folder(self) -> None:
        _ = self.fixture_git(self.root, "init", "-qb", "main")
        document = self.root / "old-production.md"
        _ = document.write_text(f"- **Showrunner checkout:** `{self.root / 'old-folder'}`\n")
        row = fixture_member("showrunner", name="old", doc=staff.LiveDoc("natedev", document))
        production = production_doc.read_production(row)
        self.assertEqual((production.checkout, production.log), (self.root, self.root / "production.log"))
        self.assertEqual(session_staff.production_session_directory(document), self.root)

    def test_enrolled_documents_share_main_and_keep_distinct_live_paths(self) -> None:
        repository = self.root / "main"
        environment = {**fixture_git_environment(self.root), "GIT_CONFIG_SYSTEM": os.devnull}
        self.enterContext(patch.dict(os.environ, environment, clear=True))
        _ = subprocess.run(["git", "init", "-qb", "main", str(repository)], env=environment, check=True)
        _ = commit_repository(repository, "Fixture", allow_empty=True, env=environment)
        parent = fixture_member("showrunner", name="parent")
        staging = self.root / "merge-staging"
        _ = subprocess.run(["git", "-C", str(repository), "worktree", "add", "-qb", "merge-staging", str(staging)],
                           env=environment, check=True)
        merge_unit = staff.ensure("unit", name="parent-merges", parent=staff.ReportsTo(parent.id),
                                  worktree=staff.PresentWorktree("natedev", staging), unit_type="merge",
                                  runtime_id=fixture_runtime_id("parent-merges"))
        for name, staged in (("alpha", False), ("beta", False), ("gamma", True)):
            with self.subTest(production=name):
                integration = self.root / name
                _ = subprocess.run(["git", "-C", str(repository), "worktree", "add", "-qb", name, str(integration)],
                                   env=environment, check=True)
                document = repository / f"{name}-production-live.md"
                old = integration / f"{name}-production.md"
                _ = old.write_text("# Legacy production\n")
                owner = fixture_member("showrunner", name=name, parent=parent.id, doc=staff.LiveDoc("natedev", old),
                                       showrunner_log=staff.ShowrunnerLog(Path(f"logs/{name}.md")))
                legacy_server = staff.serving_merge_unit(owner.id)
                assert legacy_server is not None
                self.assertEqual(legacy_server.id, merge_unit.id)
                self.assertIsInstance(production_doc.resolve_production_paths(old), production_doc.LegacyProduction)
                notes = repository / NOTES_DIRECTORY / owner.id
                self.assertIsNone(production_doc.staged_notes_directory(old))
                if staged:
                    notes.mkdir(parents=True)
                    self.assertEqual(production_doc.staged_notes_directory(old), notes)
                enrolled_document(document, integration)
                paths = production_doc.EnrolledPaths(repository, document, repository / f"logs/{name}.md",
                                                     notes, integration)
                self.assertEqual(production_doc.resolve_production_paths(document), paths)
                _ = staff.set_doc(owner.id, replace(owner.doc, path=document) if isinstance(owner.doc, staff.LiveDoc)
                                  else staff.LiveDoc("natedev", document))
                self.assertEqual(production_doc.resolve_production_paths(document), paths)
                self.assertEqual(production_doc.staged_notes_directory(document), notes if staged else None)
                enrolled_server = staff.serving_merge_unit(owner.id)
                assert enrolled_server is not None
                self.assertEqual(enrolled_server.id, merge_unit.id)
                parsed = production_doc.read_production(owner.id)
                self.assertEqual((parsed.checkout, parsed.log, parsed.merge_branch), (integration, paths.log, name))

    def test_enrolled_merge_branch_follows_git_and_refuses_invalid_checkouts(self) -> None:
        repository = self.root / "main"
        repository.mkdir()
        _ = self.fixture_git(repository, "init", "-qb", "main")
        _ = self.fixture_git(repository, "commit", "--allow-empty", "-qm", "Fixture")
        integration = self.root / "integration"
        _ = self.fixture_git(repository, "worktree", "add", "-qb", "integration", str(integration))
        document = repository / "production-live.md"
        enrolled_document(document, integration)
        with document.open("a", encoding="utf-8") as stream:
            _ = stream.write("- **Merge branch:** obsolete\n")
        member = fixture_member("showrunner", name="fixture", doc=staff.LiveDoc("natedev", document))
        resolver = session_staff.RowResolver(staff.snapshot())
        before = document.read_bytes()
        self.assertEqual(resolver.merge_branch(member), session_staff.Branch("integration"))
        _ = self.fixture_git(integration, "branch", "-m", "renamed")
        self.assertEqual(production_doc.read_production(member).merge_branch, "renamed")
        self.assertEqual(document.read_bytes(), before)
        _ = self.fixture_git(integration, "switch", "--detach")
        with self.assertRaisesRegex(production_doc.Refusal, f"{integration}.*detached HEAD"):
            _ = production_doc.read_production(member)
        enrolled_document(document, repository)
        self.assertEqual(production_doc.read_production(member).merge_branch, "main")
        self.assertEqual(production_doc.origin_ref_protection("refs/heads/integration"), "")
        missing = self.root / "missing"
        enrolled_document(document, missing)
        with self.assertRaisesRegex(production_doc.Refusal, f"must name a Git checkout: {missing}"):
            _ = production_doc.read_production(member)

    def test_publication_ignores_an_alias_document_row_without_a_log(self) -> None:
        repository = self.root / "main"
        repository.mkdir()
        _ = self.fixture_git(repository, "init", "-qb", "main")
        _ = self.fixture_git(repository, "commit", "--allow-empty", "-qm", "Fixture")
        document = repository / "production-live.md"
        enrolled_document(document, repository)
        machine = remote.local_machine()
        alias = "staff-alternate"
        config = self.root / "config"
        _ = write_config_fixture(config / "machines.conf", f"{machine}.hosts={machine} {alias}\n")
        _ = write_config_fixture(config / "user_zone.conf", "zone=UTC\n")
        with patch.dict(os.environ, {"CONF_DIR": str(config)}):
            self.assertEqual(staff.worktree_host(alias), staff.worktree_host(machine))
            _ = fixture_member("showrunner", name="exact", doc=staff.LiveDoc(machine, document))
            _ = staff.ensure("showrunner", name="alternate", doc=staff.LiveDoc(alias, document),
                             runtime_id=fixture_runtime_id("alternate"))

            production_doc.require_no_live_file_conflicts(repository, "HEAD")

    def test_remote_merge_checkout_protection_reads_the_branch_with_git(self) -> None:
        document = self.root / "remote" / "production-live.md"
        integration = Path("/srv/fixture/integration")
        enrolled_document(document, integration)
        _ = fixture_member("showrunner", name="fixture", doc=staff.LiveDoc("fixture-remote", document))
        calls: list[tuple[str, ...]] = []

        def command(_host: remote.MachineAlias, *args: str) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            if args[0] == "cat":
                return subprocess.CompletedProcess(args, 0, document.read_text(encoding="utf-8"), "")
            return subprocess.CompletedProcess(args, 0, "refs/heads/integration\n", "")

        with (patch.object(remote, "machine_alias", remote.MachineAlias),
              patch.object(production_doc, "_remote_protection_command", side_effect=command)):
            self.assertEqual(production_doc.origin_ref_protection("refs/heads/integration"),
                             "fixture uses this production merge branch")
        self.assertEqual(calls, [("cat", str(document)),
                                 ("git", "-C", str(integration), "symbolic-ref", "--quiet", "HEAD")])

    def test_guard_ready_requires_current_registrations_and_a_revision_in_main(self) -> None:
        repo = self.root / "installed"
        environment = {**fixture_git_environment(self.root), "GIT_CONFIG_SYSTEM": os.devnull}
        self.enterContext(patch.dict(os.environ, environment, clear=True))
        _ = subprocess.run(["git", "init", "-qb", "main", str(repo)], env=environment, check=True)
        revision = commit_repository(repo, "Install guard", allow_empty=True, env=environment)
        _ = subprocess.run(["git", "-C", str(repo), "switch", "-qc", "other"], env=environment, check=True)
        other = commit_repository(repo, "Other change", allow_empty=True, env=environment)
        state = self.root / "guard"
        state.mkdir()
        codex_home = self.root / "codex"
        codex_home.mkdir()
        settings = self.root / "settings.json"
        events = ("PreToolUse", "PostToolUse")
        claude = [{"settings": str(settings), "event": event, "matcher": "Bash", "command": f"claude-{event}"}
                  for event in events]
        codex = [{"codex_home": str(codex_home), "event": event, "tool": tool, "matcher": tool,
                  "command": f"codex-{event}-{tool}"}
                 for event in events for tool in ("Bash", "apply_patch")]

        def registrations(entries: list[dict[str, str]]) -> str:
            return json.dumps({"hooks": {event: [
                {"matcher": entry["matcher"], "hooks": [{"type": "command", "command": entry["command"]}]}
                for entry in entries if entry["event"] == event] for event in events}})

        _ = settings.write_text(registrations(claude))
        hooks = codex_home / "hooks.json"
        proof = state / GUARD_READY_FILE
        installed = registrations(codex)
        no_matcher = [dict(entry) for entry in codex]
        del no_matcher[0]["matcher"]
        wrong_tool = [{**codex[0], "matcher": "apply_patch"}, *codex[1:]]
        every_tool = [claude[0], {**claude[1], "matcher": "*"}]
        installed_settings = json.dumps({"hooks": {
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "claude-PreToolUse"}]}],
            "PostToolUse": [{"hooks": [{"type": "command", "command": "claude-PostToolUse"}]}],
        }})
        with patch.object(showrunners, "SHOWRUNNER_STATE_DIR", state), patch.object(production_doc, "GUARD_REPOSITORY", repo):
            for case, tip, registry, rows, claude_rows, claude_registry in (
                ("current", revision, installed, codex, claude, registrations(claude)),
                ("command changed", revision, installed.replace("codex-PreToolUse-Bash", "codex-PreToolUse-Bash "), codex,
                 claude, registrations(claude)),
                ("matcher changed", revision, installed.replace('"matcher": "Bash"', '"matcher": "Bash|Edit"'), codex,
                 claude, registrations(claude)),
                ("missing matcher", revision, installed, no_matcher, claude, registrations(claude)),
                ("matcher omits tool", revision, registrations(wrong_tool), wrong_tool, claude, registrations(claude)),
                ("revision outside main", other, installed, codex, claude, registrations(claude)),
                ("installed Claude group has no matcher", revision, installed, codex, every_tool,
                 installed_settings),
                ("Claude group for other tools", revision, installed, codex, every_tool, registrations(claude)),
            ):
                with self.subTest(case=case):
                    _ = settings.write_text(claude_registry)
                    _ = hooks.write_text(registry)
                    _ = proof.write_text(json.dumps({"version": 1, "revision": tip, "recorded_at": "2026-11-20T00:00:00Z",
                                                     "claude": claude_rows, "codex": rows}))
                    self.assertEqual(isinstance(production_doc.read_guard_ready(), production_doc.GuardReady),
                                     case in ("current", "installed Claude group has no matcher"))


if __name__ == "__main__":
    _ = unittest.main()
