#!/usr/bin/env python3
"""Shared-registry reads, atomic edits, and isolated Git publication."""
from __future__ import annotations

from pathlib import Path
from typing import final
import sys
import unittest

from scripts.agents.models_conf_publish_test_support import RegistryPublishingFixture


@final
class RegistryPublishingTests(RegistryPublishingFixture):
    def test_a_behind_checkout_fast_forwards_before_applying_the_row_edit(self) -> None:
        path = self.competitor / "config/models.conf"
        _ = path.write_text(path.read_text().replace("worker.review=codex:gpt-a:high, claude:opus:xhigh", "worker.review=codex:gpt-b:low, claude:opus:xhigh"))
        _ = self.git("add", "config/models.conf", cwd=self.competitor)
        _ = self.git("commit", "-m", "peer review row", cwd=self.competitor)
        _ = self.git("push", "origin", "main", cwd=self.competitor)
        before = self.dirty_state()
        result = self.edit()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_published(before)
        self.assertIn("worker.review=codex:gpt-b:low, claude:opus:xhigh", self.registry.read_text())

    def test_an_ahead_checkout_keeps_the_row_live_and_never_pushes_its_local_commits(self) -> None:
        local_head = self.commit_local_work()
        registry = self.registry.read_bytes()
        unrelated_files = {name: (self.checkout / name).read_bytes()
                           for name in ("dirty.txt", "staged.txt", "local-commit.txt")}

        result = self.edit()

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("commits that are not on origin/main", result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), local_head)
        self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main").strip(), self.initial)
        self.assert_live_only(registry)
        for name, contents in unrelated_files.items():
            self.assertEqual((self.checkout / name).read_bytes(), contents)

    def test_an_already_contained_target_leaves_the_registry_index_and_head_unchanged(self) -> None:
        _ = self.registry.write_text(self.registry.read_text().replace("worker.implement=codex:gpt-a:high, claude:opus:high", "worker.implement=codex:gpt-b:max, claude:opus:high"))
        index = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "index").strip())
        registry_bytes, index_bytes = self.registry.read_bytes(), index.read_bytes()
        program = ("import sys; from pathlib import Path; from scripts.lib import models_registry; "
                   + "models_registry._fast_forward(Path.cwd(), models_registry.registry_path(), "
                   + "sys.argv[1], registry_already_shared=True)")
        self.assert_ok(self.command(sys.executable, "-c", program, self.initial))
        self.assertEqual(self.registry.read_bytes(), registry_bytes)
        self.assertEqual(index.read_bytes(), index_bytes)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.initial)

    def test_another_fetch_between_the_fetch_and_the_read_does_not_change_the_target(self) -> None:
        _ = self.git("checkout", "-b", "phases", cwd=self.competitor)
        _ = (self.competitor / "phases.txt").write_text("another branch\n")
        _ = self.git("add", "phases.txt", cwd=self.competitor)
        _ = self.git("commit", "-m", "another branch", cwd=self.competitor)
        _ = self.git("push", "origin", "phases", cwd=self.competitor)
        program = "\n".join((
            "from pathlib import Path",
            "from scripts.lib import models_registry",
            "real = models_registry._git",
            "def peer(repo, *arguments, **options):",
            "    output = real(repo, *arguments, **options)",
            "    if arguments[:1] == ('fetch',):",
            "        _ = real(repo, 'fetch', 'origin', 'phases')",
            "    return output",
            "models_registry._git = peer",
            "print(models_registry._fetch(Path.cwd(), 'main'))",
        ))
        result = self.command(sys.executable, "-c", program)
        self.assert_ok(result)
        self.assertEqual(result.stdout.strip(), self.initial)

    def test_an_equal_remote_refuses_a_fully_staged_unfinished_merge_before_publication(self) -> None:
        self.assert_unfinished_merge_is_refused(ahead=False, unmerged=False)

    def test_an_equal_remote_refuses_an_unresolved_merge_before_publication(self) -> None:
        self.assert_unfinished_merge_is_refused(ahead=False, unmerged=True)

    def test_an_ahead_checkout_refuses_a_fully_staged_unfinished_merge_before_publication(self) -> None:
        self.assert_unfinished_merge_is_refused(ahead=True, unmerged=False)

    def test_an_ahead_checkout_refuses_an_unresolved_merge_before_publication(self) -> None:
        self.assert_unfinished_merge_is_refused(ahead=True, unmerged=True)

    def test_unmerged_index_entries_refuse_publication_even_without_merge_head(self) -> None:
        self.assert_unfinished_merge_is_refused(ahead=False, unmerged=True, merge_head_present=False)

    def test_divergence_refuses_publication_and_keeps_only_the_row_live(self) -> None:
        _ = (self.checkout / "local-commit.txt").write_text("local history\n")
        _ = self.git("add", "local-commit.txt")
        _ = self.git("commit", "--only", "-m", "local divergence", "--", "local-commit.txt")
        _ = (self.competitor / "peer.txt").write_text("remote history\n")
        _ = self.git("add", "peer.txt", cwd=self.competitor)
        _ = self.git("commit", "-m", "remote divergence", cwd=self.competitor)
        _ = self.git("push", "origin", "main", cwd=self.competitor)
        before, contents = self.dirty_state(), self.registry.read_bytes()
        head = self.git("rev-parse", "HEAD")
        result = self.edit()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(result.stdout + result.stderr, "(?i)fast.forward|diverg")
        self.assert_live_only(contents)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.dirty_state(), before)


if __name__ == "__main__":
    _ = unittest.main()
