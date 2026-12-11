"""Test the proof that permits a build hold."""

from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import pwd
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

from scripts.lib import prompt_ledger
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import hold_words, prompt_record, transcript_quotes
from scripts.production.test_prompt_record import absorbed_row, queued_row, typed_row


class HoldWordsTests(TestCase):
    def test_only_current_typed_session_words_permit_a_hold(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        _ = write_config_fixture(root / "holds.conf", "quote_max_age_hours=6\n")
        now = datetime(2026, 12, 7, 15, tzinfo=UTC)
        local = ZoneInfo("America/New_York")
        fresh = (now - timedelta(hours=2)).astimezone(local)
        old = now - timedelta(hours=7)
        quote = "Hold builds for the render."
        cases: tuple[tuple[str, dict[str, datetime], set[str], tuple[str, ...]], ...] = (
            ("session.jsonl", {quote: fresh}, set(), ()),
            ("session.jsonl.zst", {quote: fresh}, set(), ()),
            ("session.jsonl", {quote: fresh}, {quote}, ()),
            ("L261.md", {quote: fresh}, {quote}, ("give the session record as --source.",)),
            ("session.jsonl", {}, {quote}, (transcript_quotes.UNRECORDED_QUOTE,)),
            ("session.jsonl", {}, set(), ("the source does not verify Nate's quote",)),
            ("session.jsonl", {quote: old}, set(), ("03:00 EST", "6 hours", "Ask Nate to type the words again.")),
        )
        with patch.dict(os.environ, {"CONF_DIR": str(root), "USER_ZONE": local.key}):
            for name, matches, unrecorded, refusal in cases:
                with (self.subTest(name=name, unrecorded=unrecorded, refusal=refusal),
                      patch.object(transcript_quotes, "verified_times", return_value=matches),
                      patch.object(transcript_quotes, "unrecorded_quotes", return_value=unrecorded)):
                    source = root / name
                    if refusal:
                        with self.assertRaises(hold_words.HoldWordsRefused) as error:
                            _ = hold_words.typed_hold_words(source, quote, now)
                        for text in refusal:
                            self.assertIn(text, str(error.exception))
                        if matches.get(quote) == old:
                            self.assertTrue(str(error.exception).endswith(refusal[-1]))
                    else:
                        words = hold_words.typed_hold_words(source, quote, now)
                        self.assertEqual(words, hold_words.HoldWords(quote, source, fresh.astimezone(UTC)))
                        self.assertEqual(words.said_at.utcoffset(), timedelta())

    def test_hold_proof_leaves_the_prompt_ledger_and_offsets_unchanged(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        ledger = root / "ledger"
        _ = write_config_fixture(root / "holds.conf", "quote_max_age_hours=6\n")
        _ = write_config_fixture(root / "prompt_ledger.conf", f"directory={ledger}\n")
        projects = root / ".claude" / "projects" / "fixture"
        projects.mkdir(parents=True)
        now = datetime(2026, 12, 7, 15, tzinfo=UTC)
        said_at = now - timedelta(minutes=5)
        quote = "Hold builds for the render."
        with (patch.dict(os.environ, {"CONF_DIR": str(root)}),
              patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(root)))):
            _ = prompt_record.import_recent(now - timedelta(hours=1))
            offsets = ledger / prompt_record.STATE_NAME
            for allowed in (False, True):
                with self.subTest(allowed=allowed):
                    source = projects / f"session-{allowed}.jsonl"
                    _ = source.write_text("\n".join(json.dumps(row) for row in (
                        typed_row(quote, said_at),
                        queued_row("Show the build queue.", now, "build-queue"),
                        absorbed_row("build-queue"),
                    )) + "\n")
                    if allowed:
                        prompt_ledger.append(source.stem, quote, said_at)
                    before = {path: path.read_bytes() for path in prompt_ledger.month_files(ledger)}
                    before_offsets = offsets.read_bytes()
                    if allowed:
                        self.assertEqual(hold_words.typed_hold_words(source, quote, now),
                                         hold_words.HoldWords(quote, source, said_at))
                    else:
                        with self.assertRaisesRegex(hold_words.HoldWordsRefused, "the prompt record has no line"):
                            _ = hold_words.typed_hold_words(source, quote, now)
                    self.assertEqual({path: path.read_bytes() for path in prompt_ledger.month_files(ledger)}, before)
                    self.assertEqual(offsets.read_bytes(), before_offsets)

    def test_read_words_refuses_a_time_before_the_utc_range(self) -> None:
        record = {"words": {
            "quote": "Hold builds for the render.", "source": "session.jsonl",
            "said_at": "0001-01-01T00:00:00+01:00",
        }}
        with self.assertRaisesRegex(ValueError, "^invalid hold words time$"):
            _ = hold_words.read_words(record)
