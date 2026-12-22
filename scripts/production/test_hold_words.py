"""Test how the reader handles saved words from a hold or block."""

from unittest import TestCase

from scripts.production import hold_words


class HoldWordsTests(TestCase):
    def test_read_words_refuses_a_time_before_the_utc_range(self) -> None:
        record = {"words": {
            "quote": "Hold builds for the render.", "source": "session.jsonl",
            "said_at": "0001-01-01T00:00:00+01:00",
        }}
        with self.assertRaisesRegex(ValueError, "^invalid hold words time$"):
            _ = hold_words.read_words(record)
