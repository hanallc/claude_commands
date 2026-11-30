"""Production readers use explicit names and one document format."""
from __future__ import annotations

import json
import os
import subprocess
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.agents import remote
from scripts.production import production_doc, session_staff, showrunners, staff
from scripts.production.production_names import GUARD_READY_FILE, MERGE_CHECKOUT_FIELD, NOTES_DIRECTORY
from scripts.lib.user_zone import user_zone
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id


def enrolled_document(doc: Path, integration: Path, *, log: str = "production.log") -> None:
    doc.parent.mkdir(parents=True, exist_ok=True)
    _ = doc.write_text(
        f"- **{MERGE_CHECKOUT_FIELD}:** `{integration}`\n- **Log:** `{log}`\n")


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
        with document.open("a") as stream:
            _ = stream.write("\n- **Log:** `log.md`\n")
        production = production_doc.read_new_production(document, "new-showrunner")
        self.assertEqual((production.name, production.doc, production.checkout, production.log),
                         ("new-showrunner", document, self.root, self.root / "log.md"))
        self.assertIsNone(staff.initial_snapshot().by_path("new-showrunner"))

    def test_existing_document_uses_the_same_fields_with_its_staff_name(self) -> None:
        _ = self.fixture_git(self.root, "init", "-qb", "release")
        document = self.root / "different-production.md"
        _ = document.write_text("- **Log:** `nested/log.md`\n")
        row = fixture_member("showrunner", name="retained-name", doc=staff.LiveDoc("natedev", document))
        expected = production_doc.Production(document, row.name, "release", self.root,
                                             self.root / "nested/log.md", user_zone(), row)
        self.assertEqual(production_doc.read_production(row.name, staff.snapshot()), expected)
        wrapped = staff.set_doc(row.id, staff.WrappedDoc("natedev", document))
        self.assertEqual(production_doc.read_production(row.name, staff.snapshot()), replace(expected, owner=wrapped))

    def test_both_readers_refuse_an_absolute_log_path(self) -> None:
        _ = self.fixture_git(self.root, "init", "-qb", "main")
        document = self.root / "different-production.md"
        _ = document.write_text("- **Log:** `/outside/log.md`\n")
        row = fixture_member("showrunner", name="retained-name", doc=staff.LiveDoc("natedev", document))
        with self.assertRaisesRegex(production_doc.Refusal, "Log must be relative"):
            _ = production_doc.read_new_production(document, row.name)
        with self.assertRaisesRegex(production_doc.Refusal, "Log must be relative"):
            _ = production_doc.read_production(row.name, staff.snapshot())

    def test_old_checkout_field_does_not_select_the_showrunner_folder(self) -> None:
        _ = self.fixture_git(self.root, "init", "-qb", "main")
        document = self.root / "old-production.md"
        _ = document.write_text(f"- **Showrunner checkout:** `{self.root / 'old-folder'}`\n"
                                + "- **Log:** `production.log`\n")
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
                owner = fixture_member("showrunner", name=name, parent=parent.id, doc=staff.LiveDoc("natedev", old))
                legacy_server = staff.serving_merge_unit(owner.id)
                assert legacy_server is not None
                self.assertEqual(legacy_server.id, merge_unit.id)
                self.assertIsInstance(production_doc.resolve_production_paths(old), production_doc.LegacyProduction)
                notes = repository / NOTES_DIRECTORY / owner.id
                self.assertIsNone(production_doc.staged_notes_directory(old))
                if staged:
                    notes.mkdir(parents=True)
                    self.assertEqual(production_doc.staged_notes_directory(old), notes)
                enrolled_document(document, integration, log=f"logs/{name}.md")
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
        with patch.object(showrunners, "SHOWRUNNER_STATE_DIR", state), patch.object(production_doc, "GUARD_REPOSITORY", repo):
            for case, tip, registry, rows in (
                ("current", revision, installed, codex),
                ("command changed", revision, installed.replace("codex-PreToolUse-Bash", "codex-PreToolUse-Bash "), codex),
                ("matcher changed", revision, installed.replace('"matcher": "Bash"', '"matcher": "Bash|Edit"'), codex),
                ("missing matcher", revision, installed, no_matcher),
                ("matcher omits tool", revision, registrations(wrong_tool), wrong_tool),
                ("revision outside main", other, installed, codex),
            ):
                with self.subTest(case=case):
                    _ = hooks.write_text(registry)
                    _ = proof.write_text(json.dumps({"version": 1, "revision": tip, "recorded_at": "2026-11-20T00:00:00Z",
                                                     "claude": claude, "codex": rows}))
                    self.assertEqual(isinstance(production_doc.read_guard_ready(), production_doc.GuardReady), case == "current")


if __name__ == "__main__":
    _ = unittest.main()
