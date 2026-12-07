"""Test the words that the behavior check reads from saved records."""
from datetime import UTC, datetime
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import behavior_request, staff, the_list
from scripts.production.nate_turns import NateWords


class BehaviorRequestTests(TestCase):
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
            source = the_list.folder(keeper.id) / f"{item.id}.md"
            self.assertEqual(list(behavior_request.source_words(source)), [NateWords(words, moment)])
            self.assertEqual(behavior_request.verified_dates(source, {feedback}), {feedback: moment.date()})
