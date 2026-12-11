"""Claim lock contention during standalone peer recovery."""

from __future__ import annotations

import os
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import cast
from unittest.mock import patch
from uuid import uuid4

from scripts.accounts import moves
from scripts.accounts.test_accounts import observe_claim_lock_attempt, run_with_claim_lock_contention
from scripts.backup import state_backup_peer, test_state_backup
from scripts.direct import pass_record, progress_history
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import staff


class PeerClaimLockTests(unittest.TestCase):
    def test_standalone_peer_recovery_waits_for_saved_claims(self) -> None:
        for stage in ("export", "restore admission", "owner publication"):
            with self.subTest(stage=stage), ExitStack() as scope:
                fixture = set_up_fixture(scope.callback, test_state_backup.StateBackupTests())
                fixture.use_private_recovery_config()
                _ = write_config_fixture(fixture.root / "config/waits.conf", "lock.seconds=1\n")
                producer, showrunner, unit, reviewer = fixture.staff_for_recovery("claude", phase="3g")
                run = fixture.root / "unit-open-run"
                unit = replace(unit, run=staff.OpenRun(run), ownership=reviewer.ownership,
                               worktree=staff.PresentWorktree("natedev", fixture.root))
                _ = fixture.save_recovery_staff((producer, showrunner, unit, reviewer))
                instance, operation = str(uuid4()), str(uuid4())
                key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id,
                                                        "review", instance, instance)
                fixture.recorder_fixture(run, unit, reviewer, key, True, pass_record.AssignmentDeliveryState.PREPARED)
                prompt = run / "phases/3/prompt"
                original = prompt.read_bytes()
                proof = staff.NativeOwnerStart("codex", "natedev", datetime.now(UTC))
                destination, reviewer_destination = staff.StaffId(str(uuid4())), staff.StaffId(str(uuid4()))
                home = fixture.root / "destination-account"
                members = (unit.id, reviewer.id)

                def export() -> None:
                    state_backup_peer.export_for_switch(operation=operation, members=members)

                def restore() -> None:
                    state_backup_peer.restore_for_switch(member=unit.id, destination=destination,
                                                         native_start=proof.encode(), account_home=home)

                with (patch.dict(os.environ, fixture.env, clear=True),
                      patch("socket.gethostname", return_value="natedev"),
                      patch("scripts.production.worker_admission.catch_up_context", return_value=b"fixture context"),
                      patch.object(state_backup_peer, "_foreground_account", return_value=str(home))):
                    fixture.stop_switch_fixture(operation, proof.started_at, (unit, reviewer))
                    if stage == "export":
                        run_with_claim_lock_contention(export)
                    else:
                        export()
                    _ = fixture.prove_switch_fixture(unit.id, operation, proof.started_at, destination)
                    _ = fixture.prove_switch_fixture(reviewer.id, operation, proof.started_at, reviewer_destination)
                    prompt.unlink()
                    if stage == "restore admission":
                        run_with_claim_lock_contention(restore)
                    elif stage == "owner publication":
                        self.restore_under_contention(restore, prompt, original)
                    else:
                        restore()
                    owner = staff.resolve_owner(staff.authority_snapshot(), unit.id)
                    assert isinstance(owner, staff.StaffOwner), owner
                    self.assertEqual(owner.native_session, destination)
                    self.assertEqual(prompt.read_bytes(), original)

    def restore_under_contention(self, restore: Callable[[], None], prompt: Path, original: bytes) -> None:
        imported = Event()
        proceed = Event()
        save = progress_history.restore_assignment

        def import_assignment(*args: object, **kwargs: object) -> object:
            result = cast(Callable[..., object], save)(*args, **kwargs)
            if prompt.is_file():
                imported.set()
                self.assertTrue(proceed.wait(5))
            return result

        with (patch.object(progress_history, "restore_assignment", side_effect=import_assignment),
              ThreadPoolExecutor(1) as pool):
            work = pool.submit(restore)
            try:
                self.assertTrue(imported.wait(5))
                self.assertEqual(prompt.read_bytes(), original)
                with moves.claim_lock(), observe_claim_lock_attempt() as attempted:
                    proceed.set()
                    reached_lock = attempted.wait(5)
                    if reached_lock:
                        with suppress(TimeoutError):
                            _ = work.exception(timeout=2)
            finally:
                proceed.set()
            work.result(timeout=5)
            self.assertTrue(reached_lock)
