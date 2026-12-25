"""A Codex director's prompt gets the same record steps as a Claude prompt (List 6176)."""
from __future__ import annotations

import hashlib
import json
import os
import pwd
import unittest
from contextlib import AbstractContextManager, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import cast, final, override
from unittest.mock import patch

from scripts.accounts import moves
from scripts.agents import remote
from scripts.hooks import hook_dispatch, review_hold_delivery
from scripts.lib import prompt_ledger
from scripts.message import escalate, review_hold
from scripts.production import prompt_record, staff
from scripts.production.staff_test_support import StaffTestCase, fixture_member

PEER = "Report from a peer\nSender native id: peer\nShown sender: {sender}\nSent: 08:54 +07\nDone."


@final
class CodexPromptStepTests(StaffTestCase):
    """The words of nate to a Codex director reach each record; other prompts reach only their own."""

    spawned: list[list[str]] = []
    row: staff.StaffRow = cast(staff.StaffRow, cast(object, None))
    transcript: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        config = Path(__file__).resolve().parents[2] / "config"
        _ = self.enterContext(cast(AbstractContextManager[object], patch.dict(os.environ, {
            "SHOWRUNNER_STATE_DIR": str(self.root / "state"),
            "CONVERSATION_PAUSE_STATE_DIR": str(self.root / "pause"),
            "NOTIFIER_STATE_DIR": str(self.root / "notifier"),
            "CONVERSATION_PAUSE_NOW_EPOCH": "1000",
            "CONF_DIR": str(config),
            "HERDR_PANE_ID": "w3:p2",
            "AUTO_SILENCE_COMMAND": "auto-silence-fixture",
        })))
        self.row = fixture_member("showrunner", name="codex-fixture")
        home = self.root / "home"
        self.transcript = (home / ".codex2/sessions/2026/12/23"
                           / f"rollout-2026-12-23T01-02-03-{self.row.current_session}.jsonl")
        self.transcript.parent.mkdir(parents=True)
        self.transcript.touch()
        self.spawned = []

        def spawn(_path: str, command: list[str], _environment: object, **_options: object) -> int:
            self.spawned.append(command)
            return 0

        for context in (patch("os.posix_spawnp", new=spawn),
                        patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(home))),
                        patch.object(escalate, "STATE", self.root / "escalate"),
                        patch.object(remote, "local_machine", return_value="natedev"),
                        patch.object(prompt_ledger, "start_daily_check"),
                        patch.object(prompt_record, "start_import_if_new")):
            _ = self.enterContext(cast(AbstractContextManager[object], context))

    def submit(self, prompt: str) -> str:
        """Send one prompt through the Codex role hook and return its context."""
        output = StringIO()
        with redirect_stdout(output):
            hook_dispatch.codex_role_prompt({
                "hook_event_name": "UserPromptSubmit", "session_id": self.row.current_session, "prompt": prompt,
                "transcript_path": str(self.transcript)})
        if not output.getvalue():
            return ""
        document = cast(dict[str, dict[str, str]], json.loads(output.getvalue()))
        return document["hookSpecificOutput"]["additionalContext"]

    def activity(self, source: str, prompt: str) -> list[str]:
        return ["auto-silence-fixture", "active", "--source", source, "--session-id", self.row.current_session,
                "--pane-id", "w3:p2", "--prompt-hash", hashlib.sha256(prompt.encode()).hexdigest()]

    def test_a_typed_prompt_reaches_each_record(self) -> None:
        prompt = "Compare /Users/fixture/shot.png with the page."
        with (patch.object(prompt_ledger, "append") as ledger,
              patch.object(review_hold_delivery, "release_saved_review") as release,
              patch.object(review_hold, "record_user_prompt") as user_prompt):
            context = self.submit(prompt)
        self.assertEqual([call.args[:2] for call in ledger.call_args_list], [(self.row.current_session, prompt)])
        self.assertTrue((self.root / "escalate/typed").is_file())
        release.assert_called_once()
        user_prompt.assert_called_once_with(review_hold.BatchRecipientKey(str(self.row.id)), 1000)
        self.assertEqual(self.spawned, [self.activity("UserTypedPrompt", prompt)])
        self.assertIn("The Mac file /Users/fixture/shot.png is on the Mac.", context)

    def test_a_typed_prompt_to_a_paused_director_reaches_each_record(self) -> None:
        _ = staff.pause(str(self.row.id), "maintenance")
        with (patch.object(prompt_ledger, "append") as ledger,
              patch.object(review_hold_delivery, "release_saved_review") as release):
            context = self.submit("Read this first.")
        ledger.assert_called_once()
        release.assert_called_once()
        self.assertTrue((self.root / "escalate/typed").is_file())
        self.assertEqual(self.spawned, [self.activity("UserTypedPrompt", "Read this first.")])
        self.assertIn("Hold at the prompt.", context)

    def test_a_peer_prompt_reaches_no_record_of_typed_words(self) -> None:
        prompt = PEER.format(sender="peer")
        with (patch.object(prompt_ledger, "append") as ledger,
              patch.object(review_hold_delivery, "release_saved_review") as release,
              patch.object(moves, "record_resume_delivery") as receipt):
            _ = self.submit(prompt)
        ledger.assert_not_called()
        release.assert_not_called()
        receipt.assert_not_called()
        self.assertFalse((self.root / "escalate/typed").exists())
        self.assertNotIn(self.activity("UserTypedPrompt", prompt), self.spawned)

    def test_the_resume_message_of_a_move_records_its_receipt(self) -> None:
        prompt = PEER.format(sender="shutdown")
        with patch.object(moves, "record_resume_delivery") as receipt:
            _ = self.submit(prompt)
        receipt.assert_called_once_with(self.row.current_session, prompt)


if __name__ == "__main__":
    _ = unittest.main()
