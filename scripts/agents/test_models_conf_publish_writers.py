#!/usr/bin/env python3
"""Shared-registry reads, atomic edits, and isolated Git publication."""
from __future__ import annotations

from pathlib import Path
from typing import final
import fcntl
import os
import sys
import unittest

from scripts.agents.models_conf_publish_test_support import AGENTS, GIT, RegistryPublishingFixture
from scripts.lib import main_push_lock
from scripts.lib.main_push_lock_test_support import publish_after_contender


@final
class RegistryPublishingTests(RegistryPublishingFixture):
    def test_a_row_writer_publishes_only_the_registry_and_preserves_dirty_and_staged_files(self) -> None:
        self.assert_writer_publishes("agents_set_row direct.impl gpt-b:max", "worker.implement=codex:gpt-b:max, claude:opus:high")

    def test_publication_uses_models_prefixes_for_its_private_git_indexes(self) -> None:
        binaries = self.root / "git-probe"
        binaries.mkdir()
        captured = self.root / "index-paths"
        wrapper = binaries / "git"
        _ = wrapper.write_text('#!/bin/bash\n'
                               + 'if [[ -n "${GIT_INDEX_FILE:-}" ]]; then\n'
                               + '  printf "%s\\n" "$GIT_INDEX_FILE" >> "$TEST_INDEX_PATHS"\n'
                               + 'fi\nexec "$TEST_REAL_GIT" "$@"\n')
        wrapper.chmod(0o755)
        self.environment.update(PATH=str(binaries) + os.pathsep + self.environment["PATH"],
                                TEST_INDEX_PATHS=str(captured), TEST_REAL_GIT=GIT)
        self.assert_writer_publishes("agents_set_row direct.impl gpt-b:max", "worker.implement=codex:gpt-b:max, claude:opus:high")
        paths = captured.read_text().splitlines()
        self.assertTrue(paths)
        # The checkout move keeps its private index beside the live index, so one rename can replace it.
        self.assertTrue(all(Path(path).parent.name.startswith("models-") or Path(path).name == "waiting-rows.index"
                            for path in paths), paths)

    def test_an_assignment_writer_publishes_only_the_registry(self) -> None:
        self.assert_writer_publishes("agents_set_assignment direct claude", "worker.implement=claude:opus:high, codex:gpt-a:high")

    def test_the_all_assignments_writer_publishes_only_the_registry(self) -> None:
        self.assert_writer_publishes("agents_set_all_assignments claude", "worker.implement=claude:opus:high, codex:gpt-a:high")

    def test_a_model_sweep_publishes_only_the_registry(self) -> None:
        self.assert_writer_publishes("agents_set_model gpt-b direct", "worker.implement=codex:gpt-b:high, claude:opus:high")

    def test_a_service_tier_writer_publishes_only_the_registry(self) -> None:
        self.assert_writer_publishes("agents_set_service_tier fast direct", "worker=fast")

    def test_the_agent_admin_command_publishes_its_row_edit(self) -> None:
        before = self.dirty_state()
        result = self.command("bash", str(AGENTS / "default_models.sh"), "worker.implement", "gpt-b:max")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_published(before)
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "1")

    def test_the_python_writer_publishes_only_the_registry(self) -> None:
        before = self.dirty_state()
        program = ("from pathlib import Path; from scripts.lib import models_registry; "
                   + "p=models_registry.registry_path(); before=p.read_text(); "
                   + "models_registry.store_registry(p,before,before.replace('worker.implement=codex:gpt-a:high, claude:opus:high','worker.implement=codex:gpt-b:max, claude:opus:high'),'row edit')")
        result = self.command(sys.executable, "-c", program)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_published(before)
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "1")

        with self.subTest(holder="another process"):
            program = ("from scripts.lib import models_registry; "
                       "p=models_registry.registry_path(); before=p.read_text(); "
                       "models_registry.store_registry(p,before,before.replace('worker.review=codex:gpt-a:high, claude:opus:xhigh','worker.review=codex:gpt-b:max, claude:opus:xhigh'),'row edit')")
            _ = publish_after_contender(self, self.checkout, self.remote, [sys.executable, "-c", program],
                                    self.environment, cwd=self.checkout)
            self.assert_published(before, expected="worker.review=codex:gpt-b:max, claude:opus:xhigh")

    def test_identical_edit_publishes_after_interruption_following_the_atomic_write(self) -> None:
        before = self.dirty_state()
        program = '''
from scripts.lib import models_registry
name = 'write_text_atomic' if hasattr(models_registry, 'write_text_atomic') else '_atomic_write'
write = getattr(models_registry, name)
def interrupted(path, text):
    write(path, text)
    raise SystemExit(17)
setattr(models_registry, name, interrupted)
p = models_registry.registry_path()
text = p.read_text()
models_registry.store_registry(p, text, text.replace('worker.implement=codex:gpt-a:high, claude:opus:high', 'worker.implement=codex:gpt-b:max, claude:opus:high'), 'row edit')
'''
        result = self.command(sys.executable, "-c", program)
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertIn("worker.implement=codex:gpt-b:max, claude:opus:high", self.registry.read_text())
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.initial)
        self.assert_ok(self.edit())
        self.assert_published(before)
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "1")

    def test_push_retry_preserves_an_earlier_unpublished_registry_row(self) -> None:
        _ = self.registry.write_text(self.registry.read_text().replace("worker.review=codex:gpt-a:high, claude:opus:xhigh",
                                                                     "worker.review=codex:gpt-b:max, claude:opus:xhigh"))
        _ = self.install_push_race(always_refuse=False)
        before = self.dirty_state()
        self.assert_ok(self.edit())
        self.assert_published(before)
        self.assertEqual(self.value("roles", "worker.review"), "codex:gpt-b:max, claude:opus:xhigh")
        self.assertIn("worker.review=codex:gpt-b:max, claude:opus:xhigh", self.git("show", "HEAD:config/models.conf"))

    def test_a_lost_push_acknowledgement_reconciles_without_another_commit(self) -> None:
        count = self.install_push_race(always_refuse=False)
        self.environment["TEST_LOSE_ACK"] = "1"
        before = self.dirty_state()
        self.assert_ok(self.edit())
        self.assert_published(before)
        self.assertEqual(count.read_text(), "1")
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "1")

    def test_identical_edit_recovers_after_all_push_attempts_were_rejected(self) -> None:
        _ = self.install_push_race(always_refuse=True)
        self.assertNotEqual(self.edit().returncode, 0)
        self.environment["PATH"] = os.path.dirname(GIT) + os.pathsep + os.environ["PATH"]
        before = self.dirty_state()
        self.assert_ok(self.edit())
        self.assert_published(before)

    def test_a_later_edit_is_live_while_main_is_locked_and_publishes_when_main_is_free(self) -> None:
        before = self.dirty_state()
        common = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir").strip())
        with (common / "main-push.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.environment["MODELS_CONFIG_PUBLISH"] = "later"
            self.assert_ok(self.edit("agents_set_assignment direct claude"))
            self.environment["MODELS_CONFIG_PUBLISH"] = "1"
            self.assertEqual(self.value("roles", "worker.implement"), "claude:opus:high, codex:gpt-a:high")
            self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main").strip(), self.initial)
            self.assertEqual(self.publish_pending(), "False")
            self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.initial)
        self.assertEqual(self.publish_pending(started=True), "True")
        self.assert_published(before, expected="worker.implement=claude:opus:high, codex:gpt-a:high")
        self.assertEqual(self.publish_pending(), "False")

    def test_an_edit_during_a_merge_is_live_and_waits_for_the_merge_push(self) -> None:
        before = self.dirty_state()
        common = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir").strip())
        with (common / f"{main_push_lock.MERGE_LOCK_PREFIX}fixture.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assert_ok(self.edit("agents_set_assignment direct claude"))
            self.assertEqual(self.value("roles", "worker.implement"), "claude:opus:high, codex:gpt-a:high")
            self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main").strip(), self.initial)
            self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.initial)
            program = ("from scripts.lib import models_registry; print(models_registry.publish_pending("
                       + "models_registry.registry_path(), leave_to_merge=True))")
            left = self.command(sys.executable, "-c", program)
            self.assert_ok(left)
            self.assertEqual(left.stdout.strip(), "False")
            self.assertEqual(self.publish_pending(), "True")
        self.assert_published(before, expected="worker.implement=claude:opus:high, codex:gpt-a:high")


if __name__ == "__main__":
    _ = unittest.main()
