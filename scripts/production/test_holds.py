"""Check the hold registry and the transcript location check."""
from __future__ import annotations

from contextlib import redirect_stderr
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace
from typing import Literal, cast, override
from unittest.mock import patch
import io
import json
import os
import pwd
import tempfile
import unittest

from scripts.lib import atomic_file, conf, prompt_ledger, transcripts
from scripts.production import behavior_request, hold_registry, holds
from scripts.production.cli_fixture import invoke_cli


WORKER_HOLD_QUOTE = "Pause the fixture workers."
FIXTURE_VERIFIED_DATE = date(2026, 1, 1)


def write_holds_config(config: Path) -> None:
    config.mkdir(parents=True, exist_ok=True)
    _ = (config / "holds.conf").write_text(
        "# whole: 1..\nmax_hours=2\n"
        + "# whole: 1..\nwatch_edit_count=3\n"
        + "# whole: 1..\nwatch_minutes=5\n",
        encoding="utf-8",
    )


def hold_command(*arguments: str) -> CompletedProcess[str]:
    return invoke_cli(holds, lambda: holds.main(list(arguments)), list(arguments), os.environ.copy(), Path.cwd())


def add_fixture_hold(scope: str, source: Path, until: datetime, *, quote: str = WORKER_HOLD_QUOTE,
                     verified: bool = True) -> CompletedProcess[str]:
    def verify(requested_source: Path, requested_quotes: set[str]) -> dict[str, date]:
        if verified and requested_source == source and requested_quotes == {quote}:
            return {quote: FIXTURE_VERIFIED_DATE}
        return {}

    with patch.object(behavior_request, "verified_dates", side_effect=verify):
        return hold_command("add", "--scope", scope, "--quote", quote, "--source", str(source),
                            "--until", until.isoformat())


def end_fixture_hold(hold_id: str, source: Path) -> CompletedProcess[str]:
    quote = "Resume the fixture workers."
    with patch.object(behavior_request, "verified_dates", return_value={quote: FIXTURE_VERIFIED_DATE}):
        return hold_command("end", "--id", hold_id, "--quote", quote, "--source", str(source))


class HoldFixture(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root: Path = Path()
        self.state: Path = Path()
        self.registry: Path = Path()
        self.source: Path = Path()
        self.now: datetime = datetime.min.replace(tzinfo=timezone.utc)
        self.until: datetime = self.now

    @override
    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = self.root / "config"
        write_holds_config(config)
        self.state = self.root / "state"
        self.registry = self.state / "holds.json"
        self.source = self.root / "source.jsonl"
        self.source.touch()
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.until = self.now + timedelta(hours=1)
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "CONF_DIR": str(config), "XDG_STATE_HOME": str(self.state),
        })))


class HoldRegistryTests(HoldFixture):
    def test_repository_hold_settings_declare_whole_number_limits(self) -> None:
        template = Path(__file__).resolve().parents[2] / "config/holds.conf"
        settings = conf.settings(template.read_text(encoding="utf-8"))
        for key in ("max_hours", "watch_edit_count", "watch_minutes"):
            with self.subTest(key=key):
                self.assertEqual(settings[key].limit, "# whole: 1..")

    def test_add_writes_only_verified_words(self) -> None:
        self.assertEqual(hold_registry.in_force(self.now), [])
        refused = add_fixture_hold("workers", self.source, self.until, verified=False)
        self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
        self.assertIn("verif", refused.stderr.lower())
        self.assertFalse(self.registry.exists())

        added = add_fixture_hold("workers", self.source, self.until)
        self.assertEqual(added.returncode, 0, added.stdout + added.stderr)
        self.assertTrue(self.registry.is_file())
        [hold] = hold_registry.in_force(self.now + timedelta(minutes=1))
        self.assertTrue(hold.id)
        self.assertEqual(hold.scope, "workers")
        self.assertEqual(hold.quote, WORKER_HOLD_QUOTE)
        self.assertEqual(Path(hold.source), self.source)
        self.assertEqual(hold.verified_date, FIXTURE_VERIFIED_DATE)
        self.assertGreaterEqual(hold.start, self.now)
        self.assertLess(hold.start, hold.end)
        self.assertEqual(hold.end, self.until)

        listed = hold_command("list")
        self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
        for field in (hold.scope, hold.quote, str(hold.source), self.until.isoformat()):
            self.assertIn(field, listed.stdout)

    def test_add_refuses_an_end_outside_the_configured_window(self) -> None:
        for offset, reason in ((timedelta(minutes=-1), "past|future|after the current time"),
                               (timedelta(hours=3), "max_hours|2 hours")):
            with self.subTest(offset=offset):
                refused = add_fixture_hold("workers", self.source, self.now + offset)
                self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
                self.assertRegex(refused.stderr.lower(), reason)
                self.assertFalse(self.registry.exists())

    def test_add_retry_returns_the_published_hold_after_folder_sync_fails(self) -> None:
        with patch.object(atomic_file, "sync_folder", side_effect=OSError("fixture folder sync failed")):
            first = add_fixture_hold("workers", self.source, self.until)
        self.assertEqual(first.returncode, 2, first.stdout + first.stderr)
        self.assertIn("fixture folder sync failed", first.stderr)
        active = self.now + timedelta(minutes=1)
        [published] = hold_registry.in_force(active)
        with patch.object(atomic_file, "write_locked_atomic", wraps=atomic_file.write_locked_atomic) as write:
            with patch.object(atomic_file, "sync_folder", side_effect=OSError("fixture retry sync failed")):
                failed_retry = add_fixture_hold("workers", self.source, self.until)
            self.assertEqual(failed_retry.returncode, 2, failed_retry.stdout + failed_retry.stderr)
            self.assertIn("fixture retry sync failed", failed_retry.stderr)
            self.assertEqual(hold_registry.in_force(active), [published])

            retry = add_fixture_hold("workers", self.source, self.until)
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertEqual(retry.stdout.strip(), published.id)
        write.assert_not_called()
        self.assertEqual(hold_registry.in_force(active), [published])

    def test_blocking_matches_scope_and_stops_at_expiry(self) -> None:
        worker_targets: tuple[tuple[Literal["claude", "codex"], str], ...] = (
            ("claude", "claude2"), ("codex", "codex2"), ("codex", "codex3"),
        )
        for scope, expected in (("workers", (True, True, True)), ("codex", (False, True, True)),
                                ("account:codex2", (False, True, False)), ("account:claude2", (True, False, False))):
            with (self.subTest(scope=scope),
                  patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / scope.replace(":", "-"))})):
                added = add_fixture_hold(scope, self.source, self.until)
                self.assertEqual(added.returncode, 0, added.stdout + added.stderr)
                active = self.until - timedelta(minutes=1)
                expired = self.until + timedelta(seconds=1)
                [hold] = hold_registry.in_force(active)
                for (kind, account), blocked in zip(worker_targets, expected, strict=True):
                    self.assertEqual(hold_registry.blocking(kind, account, active), hold if blocked else None)
                    self.assertIsNone(hold_registry.blocking(kind, account, expired))
                self.assertEqual(hold_registry.in_force(expired), [])

    def test_end_requires_verified_words(self) -> None:
        added = add_fixture_hold("workers", self.source, self.until)
        self.assertEqual(added.returncode, 0, added.stdout + added.stderr)
        active = self.now + timedelta(minutes=1)
        [hold] = hold_registry.in_force(active)
        end_quote = "Resume the fixture workers."
        arguments = ("end", "--id", hold.id, "--quote", end_quote, "--source", str(self.source))
        with patch.object(behavior_request, "verified_dates", return_value={}) as verify:
            refused = hold_command(*arguments)
        verify.assert_called_once_with(self.source, {end_quote})
        self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
        self.assertIn("verif", refused.stderr.lower())
        self.assertEqual(hold_registry.in_force(active), [hold])

        with patch.object(behavior_request, "verified_dates", return_value={end_quote: self.now.date()}):
            ended = hold_command(*arguments)
        self.assertEqual(ended.returncode, 0, ended.stdout + ended.stderr)
        self.assertEqual(hold_registry.in_force(active), [])

    def test_unreadable_registry_warns_once(self) -> None:
        self.state.mkdir()
        self.registry.mkdir()
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(hold_registry.in_force(self.now), [])
        [warning] = errors.getvalue().splitlines()
        self.assertIn("holds.json", warning)


class TranscriptLocationTests(HoldFixture):
    def test_transcript_reader_uses_only_account_folders(self) -> None:
        override_config = self.root / "other-config"
        caller_home = self.root / "caller-home"
        for config, allowed in ((self.root / ".claude", True), (self.root / ".claude2", True),
                                (override_config, False), (caller_home / ".claude", False)):
            with self.subTest(config=config):
                source = config / "projects" / "fixture" / "empty.jsonl"
                source.parent.mkdir(parents=True)
                source.touch()
                with (patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(self.root))),
                      patch.object(Path, "home", return_value=caller_home),
                      patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(override_config)}),
                      patch.object(transcripts, "open_transcript", wraps=transcripts.open_transcript) as open_record):
                    self.assertEqual(list(behavior_request.transcript_words(source)), [])
                self.assertEqual(open_record.call_count, int(allowed))

    def test_a_typed_quote_counts_only_with_its_prompt_record_line(self) -> None:
        words = "Pause the fixture workers."
        ledger = self.root / "ledger"
        _ = (self.root / "config" / "prompt_ledger.conf").write_text(
            f"# text: nonempty path\ndirectory={ledger}\n# whole: 1..120\nmatch_seconds=10\n")
        source = self.root / ".claude" / "projects" / "fixture" / "s1.jsonl"
        source.parent.mkdir(parents=True)
        row = {"type": "user", "origin": {"kind": "human"}, "turnOrigin": "human", "promptSource": "typed",
               "timestamp": self.now.isoformat(), "message": {"role": "user", "content": words}}
        _ = source.write_text(json.dumps(row) + "\n")
        with patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(self.root))):
            self.assertEqual(behavior_request.verified_dates(source, {words}), {})
            self.assertEqual(behavior_request.unrecorded_quotes(source, {words, "Other words."}), {words})
            prompt_ledger.append("s2", words, self.now)
            prompt_ledger.append("s1", words, self.now - timedelta(minutes=1))
            self.assertEqual(behavior_request.verified_dates(source, {words}), {})
            prompt_ledger.append("s1", words, self.now + timedelta(seconds=2))
            self.assertEqual(behavior_request.verified_dates(source, {words}), {words: self.now.date()})
            self.assertEqual(behavior_request.unrecorded_quotes(source, {words}), set())
