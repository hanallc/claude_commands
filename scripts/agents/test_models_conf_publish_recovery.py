#!/usr/bin/env python3
"""Shared-registry reads, atomic edits, and isolated Git publication."""
from __future__ import annotations

from typing import final
import os
import sys
import unittest

from scripts.agents.models_conf_publish_test_support import (
    AGENTS, REPO, RegistryPublishingFixture, prepare_catalog,
)


@final
class RegistryPublishingTests(RegistryPublishingFixture):
    def test_pending_rows_publish_onto_another_writers_registry_commit(self) -> None:
        self.environment["MODELS_CONFIG_PUBLISH"] = "later"
        self.assert_ok(self.edit("agents_set_assignment direct claude"))
        self.environment["MODELS_CONFIG_PUBLISH"] = "1"
        path = self.competitor / "config/models.conf"
        _ = path.write_text(path.read_text().replace("design_reviewer=codex:gpt-a:high",
                                                                     "design_reviewer=codex:gpt-b:max"))
        _ = self.git("commit", "-am", "peer design reviewer row", cwd=self.competitor)
        _ = self.git("push", "origin", "main", cwd=self.competitor)
        before = self.dirty_state()
        self.assertEqual(self.publish_pending(), "True")
        self.assert_published(before, expected="worker.implement=claude:opus:high, codex:gpt-a:high")
        self.assertIn("design_reviewer=codex:gpt-b:max", self.git("show", "HEAD:config/models.conf"))

    def test_recovery_refuses_a_dirty_conflicting_file_without_changing_the_registry_index_or_head(self) -> None:
        self.assert_obstructed_fast_forward_is_refused("dirty.txt", accepted_push=True)

    def test_recovery_refuses_an_untracked_obstruction_without_changing_the_registry_index_or_head(self) -> None:
        self.assert_obstructed_fast_forward_is_refused("untracked.txt", accepted_push=True)

    def test_recovery_refuses_an_untracked_directory_in_the_way_of_a_remote_file(self) -> None:
        self.assert_obstructed_fast_forward_is_refused("untracked-directory", accepted_push=True,
                                                     directory_obstruction=True)

    def test_an_ordinary_fast_forward_refuses_a_dirty_conflicting_file_without_changing_the_index(self) -> None:
        self.assert_obstructed_fast_forward_is_refused("dirty.txt", accepted_push=False)

    def test_an_ordinary_fast_forward_refuses_an_untracked_obstruction_without_changing_the_index(self) -> None:
        self.assert_obstructed_fast_forward_is_refused("untracked.txt", accepted_push=False)

    def test_an_ordinary_fast_forward_refuses_an_untracked_directory_in_the_way_of_a_remote_file(self) -> None:
        self.assert_obstructed_fast_forward_is_refused("untracked-directory", accepted_push=False,
                                                     directory_obstruction=True)

    def test_a_lost_acknowledgement_does_not_reapply_an_already_shared_edit(self) -> None:
        count = self.install_push_race(always_refuse=False)
        self.environment.update(TEST_LOSE_ACK="1", TEST_ADVANCE_ACCEPTED="1")
        before = self.dirty_state()
        self.assert_ok(self.edit())
        self.assert_published(before, "worker.implement=codex:gpt-a:low, claude:opus:high")
        self.assertEqual(count.read_text(), "1")
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "2")

    def test_current_catalog_sync_recovers_its_previous_unshared_additions(self) -> None:
        prepare_catalog(self.root, self.environment)
        _ = self.install_push_race(always_refuse=True)
        self.assertNotEqual(self.command("bash", str(AGENTS / "sync_codex_catalog.sh")).returncode, 0)
        self.environment["PATH"] = str(self.root / "catalog-bin") + os.pathsep + os.environ["PATH"]
        before = self.dirty_state()
        self.assert_ok(self.command("bash", str(AGENTS / "sync_codex_catalog.sh")))
        self.assert_published(before, "gpt-new=high")
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "1")

    def test_the_showrunner_effort_writer_publishes_the_director_launch_row(self) -> None:
        before = self.dirty_state()
        program = ("from scripts.production import unit_effort; import os, sys; "
                   + "from scripts.lib import models_registry; "
                   + "problem=unit_effort.set_row('opus','max',models_registry.edit_base(os.environ)); "
                   + "print(problem); sys.exit(bool(problem))")
        result = self.command(str(REPO / "scripts/lib/py"), "-c", program)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_published(before, "unit=claude:opus:max")
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "1")

    def test_catalog_sync_publishes_additions_once_and_does_not_write_or_publish_without_new_rows(self) -> None:
        prepare_catalog(self.root, self.environment)
        before = self.dirty_state()
        result = self.command("bash", str(AGENTS / "sync_codex_catalog.sh"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_published(before, "gpt-new=high")
        self.assertIn("gpt-b=low,high,max", self.registry.read_text())
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "1")
        head, contents, snapshot = self.git("rev-parse", "HEAD"), self.registry.read_bytes(), self.registry.stat()
        second = self.command("bash", str(AGENTS / "sync_codex_catalog.sh"))
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("rev-parse", "origin/main"), head)
        self.assertEqual(self.registry.read_bytes(), contents)
        self.assertEqual((self.registry.stat().st_ino, self.registry.stat().st_mtime_ns),
                         (snapshot.st_ino, snapshot.st_mtime_ns))
        self.assertEqual(self.dirty_state(), before)

    @unittest.skipUnless(sys.platform == "linux", "the Mac publishes its catalog rows in place")
    def test_catalog_rows_are_live_at_once_on_natedev_and_the_notes_pass_publishes_them(self) -> None:
        prepare_catalog(self.root, self.environment)
        _ = self.environment.pop("MODELS_CONFIG_PUBLISH")
        before = self.dirty_state()
        self.assert_ok(self.command("bash", str(AGENTS / "sync_codex_catalog.sh")))
        self.assertIn("gpt-new=high", self.registry.read_text())
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.initial)
        self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main").strip(), self.initial)
        self.environment["MODELS_CONFIG_PUBLISH"] = "1"
        self.assertEqual(self.publish_pending(), "True")
        self.assert_published(before, "gpt-new=high")


if __name__ == "__main__":
    _ = unittest.main()
