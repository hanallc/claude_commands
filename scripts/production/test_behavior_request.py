"""Test the words that the behavior check reads from saved records."""
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import pwd
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from scripts.production import list_records
from scripts.lib import prompt_ledger
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import behavior_request, staff, the_list
from scripts.production.nate_turns import NateWords
from scripts.review_links import image_store


class BehaviorRequestTests(TestCase):
    def test_queued_transcript_words_require_delivery_and_a_prompt_record_line(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        projects = root / ".claude2" / "projects" / "fixture"
        projects.mkdir(parents=True)
        config = root / "config"
        ledger = root / "ledger"
        _ = write_config_fixture(config / "prompt_ledger.conf", f"directory={ledger}\nmatch_seconds=10\n")
        moment = datetime(2026, 12, 2, 15, 30, tzinfo=UTC)
        prompt = "Keep the first row."
        queue = {"type": "queue-operation", "timestamp": moment.isoformat()}
        absorbed = {**queue, "operation": "remove", "reason": "absorbed_mid_turn"}
        delivered = {**absorbed, "commandUuid": "fixture-command"}
        has_id = {"source_uuid": "fixture-command"}
        with (patch.dict(os.environ, {"CONF_DIR": str(config)}),
              patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(root)))):
            for case, attachment_fields, operation, recorded, expected in (
                ("absorbed", has_id, delivered, True, [(prompt, moment)]),
                ("no record", has_id, delivered, False, []),
                ("enqueue", has_id, {**queue, "operation": "enqueue", "commandUuid": "fixture-command"}, True, []),
                ("other command", has_id, {**delivered, "commandUuid": "fixture-other"}, True, []),
                ("other reason", has_id, {**delivered, "reason": "delivered_to_agent"}, True, []),
                ("old attachment", {}, absorbed, True, []),
            ):
                with self.subTest(case=case):
                    path = projects / f"{case}.jsonl"
                    attachment = {"type": "attachment", "timestamp": moment.isoformat(), "attachment": {
                        "type": "queued_command", "prompt": prompt, "origin": {"kind": "human"},
                        "humanTurn": True, "commandMode": "prompt", **attachment_fields}}
                    _ = path.write_text(json.dumps(attachment) + "\n" + json.dumps(operation) + "\n")
                    if recorded:
                        prompt_ledger.append(path.stem, prompt, moment, folder=ledger)
                    self.assertEqual([(words.text, words.time) for words in behavior_request.transcript_words(path)],
                                     expected)

    def test_verified_times_uses_the_latest_complete_quote_with_a_prompt_record(self) -> None:
        moment = datetime(2026, 12, 7, 15, 30, tzinfo=UTC)
        root = Path(self.enterContext(TemporaryDirectory()))
        config = root / "config"
        _ = write_config_fixture(config / "prompt_ledger.conf", f"directory={root / 'ledger'}\n")
        source = root / ".claude" / "projects" / "fixture" / "session.jsonl"
        source.parent.mkdir(parents=True)
        quote = "Hold builds for the render."
        earlier = moment - timedelta(hours=1)
        unrecorded = moment + timedelta(hours=1)
        _ = source.write_text("".join(json.dumps({
            "type": "user", "origin": {"kind": "human"}, "turnOrigin": "human", "promptSource": "typed",
            "timestamp": said_at.isoformat(), "message": {"role": "user", "content": quote},
        }) + "\n" for said_at in (moment, earlier, unrecorded)))
        with (patch.dict(os.environ, {"CONF_DIR": str(config)}),
              patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(root)))):
            for said_at in (earlier, moment):
                prompt_ledger.append(source.stem, quote, said_at)
            self.assertEqual(behavior_request.verified_times(source, {quote, "Hold builds"}), {quote: moment})

    def test_reads_saved_image_answer_words_and_time(self) -> None:
        keeper = staff.StaffRow(staff.StaffId("b4fa4921-ac38-4516-ac9d-c4a0478aca47"),
                                "producer", "fixture", staff.StaffRoot(),
                                current_session=staff.StaffId("ed841238-6636-42b1-b2b7-d68ae37f45fc"))
        members = staff.StaffSnapshot((keeper,))
        moment = datetime(2026, 12, 2, 15, 30, tzinfo=UTC)
        image = "000000000001"
        feedback = "Keep the first row.\nShow the full title."
        words = f"Image {image}: Feedback.\n{feedback}"
        root = Path(self.enterContext(TemporaryDirectory()))
        config = root / "config"
        state = root / "state"
        _ = write_config_fixture(config / "console.conf", f"page.list.owner={keeper.id}\n")
        with (patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(state), "CONF_DIR": str(config), "USER_ZONE": "UTC"}),
              patch.object(staff, "authority_snapshot", return_value=members)):
            item = the_list.add(keeper.id, "Check the picture", owner=keeper.id, source="nate", changes={})
            with patch.object(the_list, "now", return_value=moment):
                _ = the_list.save_image_answer(keeper.id, item.id, "review:fixture", words,
                                               image_id=image, approved=False)
            source = list_records.folder(keeper.id) / f"{item.id}.md"
            self.assertEqual(list(behavior_request.source_words(source)), [NateWords(words, moment)])
            self.assertEqual(behavior_request.verified_dates(source, {feedback}), {feedback: moment.date()})

            details = "Image: https://example.org/image.png\nTitle: Keep the first row."
            message = image_store.ANSWER_PREFIX + image_store.ANSWERS["feedback"] + "\nFeedback: Try again.\n" + details
            _ = the_list.save_image_answer(keeper.id, item.id, "review:legacy", message,
                                           image_id=image, approved=False)
            self.assertEqual(behavior_request.verified_dates(source, {details}), {})
            typed = f"Image {image}: {image_store.ANSWERS['feedback']}\n{details}"
            _ = the_list.save_image_answer(keeper.id, item.id, "review:typed", typed,
                                           image_id=image, approved=False)
            self.assertIn(details, behavior_request.verified_dates(source, {details}))
