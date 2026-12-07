"""Registration behavior against a private seeded fixture."""

from __future__ import annotations

import json
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from scripts.production import staff, waiting
from scripts.production.production_doc import read_production
from scripts.production.update_registration_test_support import RegistrationFixture

from scripts.production.update_registration_test_support import setUpModule as setUpModule


class RegistrationTests(RegistrationFixture):
    @property
    def log(self) -> Path:
        return self.checkout / "production.log"

    def test_time_converts_midnight_and_daylight_change_to_document_zone(self) -> None:
        midnight = self.run_command("time", "2026-10-07T06:30:00+00:00")
        self.assertEqual(midnight.returncode, 0, midnight.stdout + midnight.stderr)
        self.assertIn("23:30 PDT", midnight.stdout)
        winter = self.run_command("time", "2026-11-01T10:30:00+00:00")
        self.assertEqual(winter.returncode, 0, winter.stdout + winter.stderr)
        self.assertIn("02:30 PST", winter.stdout)
        self.assertNotIn("UTC", midnight.stdout + winter.stdout)

    def test_time_accepts_one_digit_hour_in_document_zone(self) -> None:
        result = self.run_command("time", "9:05")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r"^time: ok — 09:05 P[DS]T\n$")

    def test_log_replaces_state_and_retains_the_footer(self) -> None:
        _ = self.outstanding().write_text(json.dumps([
            {"since": "2026-10-04T10:00", "text": "review colors"},
        ]))
        state = self.root / "judgment.json"
        _ = state.write_text(json.dumps({
            "units": [{"unit": self.fixture_staff_id("alpha"), "phase": "Phase 2", "wait": "review"}],
            "merges_held": ["alpha phase 2"],
            "open_for_user": ["stale state item"],
            "next": ["check the gate"],
        }))
        for number in range(1, 12):
            result = self.run_command("log", f"sdlc: event {number}", "--state", str(state))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(f"event {number}", result.stdout)
            self.assertEqual("with STATE" in result.stdout, number == 10)
        history, _, footer = self.log.read_text().partition("### STATE ")
        self.assertEqual(footer.splitlines()[1:], [
            "Merges accepted but held: alpha phase 2",
            "Open for the user: review colors",
            "Next: check the gate",
        ])
        self.assertEqual(sum("sdlc: event " in line for line in history.splitlines()), 11)

        _ = state.write_text(json.dumps({"next": ["send the result"]}))
        result = self.run_command("log", "sdlc: compaction", "--state", str(state), "--before-compaction")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = self.log.read_text()
        self.assertTrue(text.startswith(history))
        self.assertEqual(text.count("### STATE "), 1)
        self.assertNotIn("check the gate", text)
        self.assertTrue(text.endswith("Next: send the result\n"))

    def test_log_refuses_one_character_over_the_configured_limit(self) -> None:
        _ = (self.config.parent / "production.conf").write_text("# whole: 1..\nlog_event_max_chars=30\n")
        event = "a: " + "x" * 14
        accepted = self.run_command("log", event)
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        original = self.log.read_bytes()
        self.assertEqual(len(original.splitlines()[-1]), 30)
        for invalid in (event + "x", "a: multi\rline"):
            with self.subTest(invalid=invalid):
                result = self.run_command("log", invalid)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("Use one line of at most 30 characters for one event.", result.stdout)
                self.assertIn("Include the time and the actor.", result.stdout)
                self.assertEqual(self.log.read_bytes(), original)

    def test_compact_preserves_events_and_the_wait_hold_and_defect_counts(self) -> None:
        original = (
            "# Production log\r\n\r\n"
            "- 08:00 PST: sdlc held alpha phase 2.\r\n"
            "### STATE 08:00 PST\r\n"
            "alpha: Phase 2; last merged none; waits on review\r\n"
            "Merges accepted but held: alpha phase 2\r\n"
            "Open for the user: none\r\n"
            "Next: review the output\r\n"
            "- 08:01 PST: sdlc found a merge defect in alpha phase 2.\r\n"
            "- 08:02 PST: sdlc found a merge defect in alpha phase 2.\r\n"
            "- 08:03 PST: block: alpha on beta (code: api), clears ~10:00\r\n"
            "### STATE 08:04 PST\r\n"
            "alpha: Phase 2; last merged none; waits on beta\r\n"
            "Merges accepted but held: none\r\n"
            "Open for the user: review colors\r\n"
            "Next: check beta\r\n"
            "- 08:05 PST: block: beta on gamma (code: tests), clears ~10:30\r\n"
            "- 08:06 PST: block cleared: beta on gamma\r\n"
            "- 08:07 PST: sdlc merged alpha phase 2."
        ).encode()
        _ = self.log.write_bytes(original)
        production = read_production("example")

        def count_waits() -> str:
            output = StringIO()
            with (mock.patch.object(waiting, "run_command"),
                  mock.patch.object(waiting, "berth_board", return_value=waiting.BerthNotConfigured()),
                  redirect_stdout(output)):
                waiting.waits(production)
            return output.getvalue().splitlines()[0]

        waits = count_waits()
        self.assertIn("1 open", waits)
        result = self.run_command("log-compact")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        backup = self.log.with_name(self.log.name + ".before-764")
        self.assertIn(str(backup), result.stdout)
        self.assertEqual(backup.read_bytes(), original)
        compacted = self.log.read_bytes()
        self.assertEqual(compacted.count(b"### STATE "), 1)
        self.assertTrue(compacted.endswith(
            b"### STATE 08:04 PST\nMerges accepted but held: none\nOpen for the user: review colors\nNext: check beta\n"
        ))
        before_events = [line for line in original.splitlines() if line.startswith(b"- ")]
        after_events = [line for line in compacted.splitlines() if line.startswith(b"- ")]
        self.assertEqual(before_events, after_events)
        self.assertEqual(sum(b"sdlc held " in line for line in after_events), 1)
        self.assertEqual(sum(b"found a merge defect" in line for line in after_events), 2)
        self.assertEqual(count_waits(), waits)
        result = self.run_command("log-compact")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(self.log.read_bytes(), compacted)

    def test_the_first_call_moves_the_scratchpad_state_without_rewriting_a_legacy_prompt(self) -> None:
        owner = staff.by_id(self.fixture_staff_id())
        assert owner is not None
        timer = self.state / "notifier" / f"showrunner-{owner.id}"
        timer.mkdir(parents=True)
        _ = (timer / "conf").write_text(f"TARGET=session:{owner.id}\n", encoding="utf-8")
        scratch = self.root / "tmp" / "claude-1000" / "-project" / owner.current_session / "scratchpad"
        (scratch / "unit_status").mkdir(parents=True)
        _ = (scratch / "unit_status" / "blocks_open").write_text("alpha\n", encoding="utf-8")
        _ = (scratch / "showrunner_state.json").write_text('{"merges_held": ["from scratch"]}\n', encoding="utf-8")
        owner = self.fixture_staff_id()
        target = self.state / "showrunner" / owner / "session"
        target.mkdir(parents=True)
        _ = (target / "showrunner_state.json").write_text('{"merges_held": ["kept"]}\n', encoding="utf-8")
        prompt = self.state / "showrunner" / owner / "prompt.txt"
        _ = prompt.write_text("an old prompt with <SCRATCH>/unit_status\n", encoding="utf-8")
        env = {**self.env, "SHOWRUNNER_SCRATCH_ROOT": str(self.root / "tmp")}

        result = self.run_command("log", "first event", env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"state-dir: ok — copied unit_status to {target}", result.stdout)
        self.assertEqual((target / "unit_status" / "blocks_open").read_text(encoding="utf-8"), "alpha\n")
        self.assertIn("kept", (target / "showrunner_state.json").read_text(encoding="utf-8"))
        self.assertEqual(prompt.read_text(encoding="utf-8"), "an old prompt with <SCRATCH>/unit_status\n")

        again = self.run_command("log", "second event", env=env)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertNotIn("state-dir", again.stdout)

    def test_invalid_state_fails_log_without_writing(self) -> None:
        log = self.checkout / "production.log"
        _ = log.write_text("existing line\n", encoding="utf-8")
        for key, value in (("unknown", 1), ("units", "wrong"), ("merges_held", "wrong"), ("next", ["two\nlines"])):
            with self.subTest(key=key):
                state = self.root / f"{key}.json"
                _ = state.write_text(json.dumps({key: value}), encoding="utf-8")
                before = log.read_bytes()
                result = self.run_command("log", "event", "--state", str(state), "--before-compaction")
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(f"log: failed — {state}: {key} must be", result.stdout)
                self.assertEqual(log.read_bytes(), before)


if __name__ == "__main__":
    _ = unittest.main()
