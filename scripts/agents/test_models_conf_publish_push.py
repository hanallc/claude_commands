#!/usr/bin/env python3
"""Shared-registry reads, atomic edits, and isolated Git publication."""
from __future__ import annotations

from typing import final
import unittest

from scripts.agents.models_conf_publish_test_support import DEFAULTS, RegistryPublishingFixture
from scripts.lib.test_models_registry import write_registry


@final
class RegistryPublishingTests(RegistryPublishingFixture):
    def test_a_successful_push_preserves_a_merge_started_before_local_reconciliation(self) -> None:
        self.assert_accepted_push_preserves_local_merge(unmerged=False)

    def test_a_successful_push_preserves_unmerged_entries_without_merge_head_before_local_reconciliation(self) -> None:
        self.assert_accepted_push_preserves_local_merge(unmerged=True)

    def test_a_rejected_push_refuses_a_new_unfinished_merge_before_another_write_or_push(self) -> None:
        self.assert_retry_refuses_before_rewriting(unfinished_merge=True)

    def test_a_rejected_push_refuses_a_dirty_peer_path_before_another_write_or_push(self) -> None:
        self.assert_retry_refuses_before_rewriting(obstruction="dirty.txt")

    def test_a_rejected_push_refuses_an_untracked_peer_path_before_another_write_or_push(self) -> None:
        self.assert_retry_refuses_before_rewriting(obstruction="untracked.txt")

    def test_an_accepted_push_reports_a_local_reconciliation_obstruction_as_shared(self) -> None:
        self.assert_retry_refuses_before_rewriting(obstruction="dirty.txt", accepted=True)

    def test_a_rejected_push_reapplies_the_same_row_on_the_new_remote_tip(self) -> None:
        count = self.install_push_race(always_refuse=False)
        before = self.dirty_state()
        result = self.edit()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(count.read_text(), "2")
        self.assert_published(before)
        self.assertIn("worker.review=codex:gpt-b:low, claude:opus:xhigh", self.registry.read_text())
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "2")

    def test_three_rejected_pushes_say_the_file_is_edited_but_not_shared(self) -> None:
        count = self.install_push_race(always_refuse=True)
        before = self.dirty_state()
        result = self.edit("models_registry_edit _agents_save_role_edits worker.implement.model=codex:gpt-b:max "
                           + "'Save the fixture worker profile'")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(count.read_text(), "3")
        self.assertRegex(result.stdout + result.stderr, "(?i)edited.*not shared")
        self.assertIn("worker.implement=codex:gpt-b:max, claude:opus:high", self.registry.read_text())
        self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main").strip(), self.initial)
        self.assertEqual(self.dirty_state(), before)

    def test_disabled_publishing_edits_without_committing_or_pushing(self) -> None:
        self.environment["MODELS_CONFIG_PUBLISH"] = "0"
        before = self.dirty_state()
        result = self.edit()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("worker.implement=codex:gpt-b:max, claude:opus:high", self.registry.read_text())
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.initial)
        self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main").strip(), self.initial)
        self.assertEqual(self.dirty_state(), before)

    def test_a_registry_outside_the_real_checkout_is_not_published(self) -> None:
        external = self.root / "external/models.conf"
        external.parent.mkdir()
        _ = write_registry(external, base_text=DEFAULTS)
        self.environment["CONF_DIR"] = str(external.parent)
        before = self.dirty_state()
        result = self.edit()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("worker.implement=codex:gpt-b:max, claude:opus:high", external.read_text())
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.initial)
        self.assertEqual(self.dirty_state(), before)


if __name__ == "__main__":
    _ = unittest.main()
