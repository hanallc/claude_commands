from __future__ import annotations

import hashlib
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import get_type_hints, override

from scripts.review_links import save_attempts as saves


class SaveAttemptsTests(unittest.TestCase):
    @override
    def __init__(self, methodName: str = 'runTest') -> None:
        super().__init__(methodName)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder: Path = Path(temporary.name)
        self.page: saves.PageId = saves.PageId('example')
        self.action: saves.ActionKind = saves.ActionKind('read')
        self.item: saves.ItemIdentity = saves.ItemIdentity('keeper/L1')
        self.attempt_id: saves.AttemptId = saves.AttemptId('a' * 32)
        self.native: Path = self.folder / 'native-receipt'
        self.attempt: saves.SaveAttempt = saves.SaveAttempt(
            self.page, self.action, self.item, self.attempt_id, saves.NoWords(), saves.NativeReceipt('request-1'),
            saves.AdmittedPayloadDigest(hashlib.sha256(b'request-1').hexdigest()), saves.DirectSave(),
            saves.SaveState.PENDING,
        )

    def open_attempts(self) -> saves.SaveAttempts:
        def read_receipt(attempt: saves.SaveAttempt) -> saves.SaveOutcome:
            self.assertEqual(attempt.receipt, self.attempt.receipt)
            if self.native.exists() and self.native.read_text() == 'request-1':
                return saves.Saved(False)
            return saves.SaveState.UNKNOWN

        attempts = saves.SaveAttempts(self.folder / '.review-link-save-attempts')
        attempts.register(self.page, self.action, lambda item, token: item == self.item and token == 'proof',
                          read_receipt, word_limit=40)
        return attempts

    def outcome(self, attempts: saves.SaveAttempts) -> saves.SaveOutcome:
        return attempts.outcome(*self.attempt.target(), self.attempt_id, self.attempt.words)

    def test_lost_before_admission_blocks_the_late_post_after_restart(self) -> None:
        self.assertIs(self.outcome(self.open_attempts()), saves.SaveState.MISSING)
        reopened = self.open_attempts()
        with reopened.processing(self.attempt) as admission:
            self.assertIs(admission, saves.SaveState.MISSING)
        self.assertFalse(self.native.exists())

    def test_restart_reads_the_exact_native_receipt_after_a_lost_reply(self) -> None:
        attempts = self.open_attempts()
        with attempts.processing(self.attempt) as admission:
            self.assertIs(admission, saves.SaveAdmission.ACCEPTED)
            self.assertIs(self.outcome(attempts), saves.SaveState.PENDING)
            _ = self.native.write_text('request-1')

        reopened = self.open_attempts()
        self.assertEqual(self.outcome(reopened), saves.Saved(False))
        self.native.unlink()
        with self.open_attempts().processing(self.attempt) as admission:
            self.assertEqual(admission, saves.Saved(False))

    def test_restart_keeps_an_admitted_request_without_a_receipt_unknown(self) -> None:
        attempts = self.open_attempts()
        with attempts.processing(self.attempt) as admission:
            self.assertIs(admission, saves.SaveAdmission.ACCEPTED)
        reopened = self.open_attempts()
        self.assertIs(self.outcome(reopened), saves.SaveState.UNKNOWN)
        with reopened.processing(self.attempt) as admission:
            self.assertIs(admission, saves.SaveState.UNKNOWN)
        changed = replace(self.attempt, request_digest=saves.AdmittedPayloadDigest('b' * 64))
        with self.assertRaises(saves.AttemptMismatch), reopened.processing(changed):
            self.fail('The changed request used the previous attempt.')

    def test_held_replay_can_write_once(self) -> None:
        attempts = self.open_attempts()
        held = replace(self.attempt, hold=saves.HeldSend('c' * 24))
        with attempts.processing(held) as admission:
            self.assertIs(admission, saves.SaveAdmission.ACCEPTED)
        with attempts.processing(held) as admission:
            self.assertIs(admission, saves.SaveState.PENDING)
        with attempts.processing(held, from_hold=True) as admission:
            self.assertIs(admission, saves.SaveAdmission.ACCEPTED)
            attempts.finish(held, saves.Saved(False))
        with self.open_attempts().processing(held, from_hold=True) as admission:
            self.assertEqual(admission, saves.Saved(False))

    def test_undo_of_a_shared_hold_survives_restart_and_expiry(self) -> None:
        attempts = self.open_attempts()
        held = replace(self.attempt, hold=saves.HeldSend('c' * 24))
        with attempts.processing(held) as admission:
            self.assertIs(admission, saves.SaveAdmission.ACCEPTED)
        self.open_attempts().undo('c' * 24)
        reopened = self.open_attempts()
        self.assertIs(self.outcome(reopened), saves.SaveState.UNDONE)
        with reopened.processing(held, from_hold=True) as admission:
            self.assertIs(admission, saves.SaveState.UNDONE)

    def test_shared_attempts_use_native_receipts_or_have_no_admission(self) -> None:
        self.assertEqual(get_type_hints(saves.SaveAttempt)['receipt'], saves.NativeReceipt | saves.NoSaveAdmitted)
