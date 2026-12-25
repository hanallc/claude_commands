"""Mac usage credentials belong to the exact folder selected at launch."""
from __future__ import annotations

import fcntl
import hashlib
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import unicodedata
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import format_datetime
from threading import Barrier
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import cast, final, override
from unittest.mock import patch

from scripts.whoami import agent_accounts, agent_notes, run_out, usage_store
from scripts.accounts.home_test_support import scratch_accounts_config
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.whoami.account_test_support import FABLE_LIMIT
from scripts.whoami.agent_accounts import command_json
from scripts.whoami.credit_accounts_test_support import CLAUDE_CREDIT_CASES


def folder_service(folder: Path) -> str:
    """Independent vector from the service-name contract supplied by the director."""
    value = unicodedata.normalize("NFC", str(folder)).encode("utf-8")
    return "Claude Code-credentials-" + hashlib.sha256(value).hexdigest()[:8]


class ServiceKeychain:
    """A synthetic keychain that rejects every selector except a service name."""

    def __init__(self) -> None:
        self.entries: dict[str, str] = {}
        self.calls: list[tuple[str, ...]] = []
        self.after_delete: Callable[[], None] = lambda: None

    def run(self, arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
        argv = tuple(arguments)
        if Path(argv[0]).name == "ps":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if Path(argv[0]).name != "security":
            raise AssertionError("unexpected external command in isolated keychain test")
        if len(argv) < 4 or argv[2] != "-s":
            raise AssertionError("keychain item must be selected by service name only")
        action, service = argv[1], argv[3]
        if (action == "find-generic-password" and argv[4:] not in ((), ("-w",))
                or action == "delete-generic-password" and argv[4:]
                or action not in ("find-generic-password", "delete-generic-password")):
            raise AssertionError("unexpected keychain action or extra item selector")
        if action == "delete-generic-password" or not argv[4:]:
            if (_options.get("stdout") != subprocess.DEVNULL
                    or _options.get("stderr") != subprocess.DEVNULL):
                raise AssertionError("keychain mutations and presence probes must discard both streams")
        self.calls.append(argv)
        if service not in self.entries:
            return subprocess.CompletedProcess(argv, 44, "", "synthetic private diagnostic")
        if action == "find-generic-password":
            return subprocess.CompletedProcess(argv, 0, self.entries[service] if "-w" in argv else "", "")
        del self.entries[service]
        self.after_delete()
        return subprocess.CompletedProcess(argv, 0, "", "")


class NamedKeychainCredentialsTests(unittest.TestCase):
    home: Path = Path()
    keychain: ServiceKeychain = ServiceKeychain()
    output: io.StringIO = io.StringIO()
    errors: io.StringIO = io.StringIO()

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}, clear=True))
        _ = self.enterContext(patch.object(sys, "platform", "darwin"))
        self.keychain = ServiceKeychain()
        _ = self.enterContext(patch.object(subprocess, "run", side_effect=self.keychain.run))
        self.output, self.errors = io.StringIO(), io.StringIO()
        _ = self.enterContext(redirect_stdout(self.output))
        _ = self.enterContext(redirect_stderr(self.errors))
        self.addCleanup(self.assert_private_output)

    def assert_private_output(self) -> None:
        output = self.output.getvalue() + self.errors.getvalue()
        self.assertFalse(any(value in output for value in (
            "synthetic-named-token", "synthetic-home-token", "synthetic private diagnostic")))

    def test_named_folder_reads_only_its_hashed_service_with_unicode_normalization(self) -> None:
        # Decomposed Unicode distinguishes NFC hashing from hashing raw path bytes.
        folder = self.home / "cafe\u0301" / ".claude2"
        service = folder_service(folder)
        self.keychain.entries[service] = json.dumps({"claudeAiOauth": {"accessToken": "synthetic-named-token"}})
        self.keychain.entries["Claude Code-credentials"] = json.dumps({"claudeAiOauth": {"accessToken": "synthetic-home-token"}})
        credentials = agent_accounts.claude_credentials(folder)
        self.assertTrue(credentials.get("claudeAiOauth", {}).get("accessToken") == "synthetic-named-token")
        self.assertEqual([call[3] for call in self.keychain.calls], [service])

    def test_missing_named_entry_raises_without_reading_legacy_credentials(self) -> None:
        folder = self.home / ".claude2"
        self.keychain.entries["Claude Code-credentials"] = json.dumps({"claudeAiOauth": {"accessToken": "synthetic-home-token"}})
        with self.assertRaisesRegex(RuntimeError, "usage credentials unavailable"):
            _ = agent_accounts.claude_credentials(folder)
        self.assertEqual([call[3] for call in self.keychain.calls], [folder_service(folder)])

    def test_an_unreadable_credentials_file_names_session_access_without_leaking_its_error(self) -> None:
        folder = self.home / ".claude2"
        folder.mkdir()
        _ = (folder / ".credentials.json").write_text("{}")
        with patch.object(Path, "read_text", side_effect=PermissionError("synthetic private diagnostic")):
            with self.assertRaisesRegex(agent_accounts.ClaudeCredentialsUnavailable,
                                        "usage credentials unavailable"):
                _ = agent_accounts.claude_credentials(folder)
        self.assertEqual(self.keychain.calls, [])

    def test_empty_config_setting_reads_the_legacy_keychain_service(self) -> None:
        self.keychain.entries["Claude Code-credentials"] = json.dumps({
            "claudeAiOauth": {"accessToken": "synthetic-home-token"}})
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": ""}):
            credentials = agent_accounts.claude_credentials()
        self.assertTrue(credentials.get("claudeAiOauth", {}).get("accessToken") == "synthetic-home-token")
        self.assertEqual([call[3] for call in self.keychain.calls], ["Claude Code-credentials"])

    def test_implicit_folder_uses_the_callers_exact_config_setting(self) -> None:
        folder = self.home / ".claude3"
        service = folder_service(folder)
        self.keychain.entries[service] = json.dumps({"claudeAiOauth": {"accessToken": "synthetic-named-token"}})
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(folder)}):
            credentials = agent_accounts.claude_credentials()
        self.assertTrue(credentials.get("claudeAiOauth", {}).get("accessToken") == "synthetic-named-token")
        self.assertEqual([call[3] for call in self.keychain.calls], [service])

    def test_inaccessible_session_credentials_preserve_the_last_good_reading(self) -> None:
        folder = self.home / ".claude2"
        login = "desktop@example.invalid"
        at = datetime.now(timezone.utc)
        usage_store.save([agent_accounts.Report("Claude", email=login,
            source=agent_accounts.ClaudeDirectorySource(folder),
            quotas=[agent_accounts.Quota("Weekly", 25, at + timedelta(days=1))],
            usage_read_outcome=agent_accounts.UsageReadOutcome.OK)], at)
        before = usage_store.store_file().read_bytes()
        for logged_in in (False, True):
            with (self.subTest(logged_in=logged_in),
                patch.object(agent_accounts, "command_json", return_value={
                    "loggedIn": logged_in, "email": login, "authMethod": "claude.ai"}),
                patch.object(agent_accounts, "claude_credentials", side_effect=
                    agent_accounts.ClaudeCredentialsUnavailable("usage credentials unavailable")),
                patch.object(urllib.request, "urlopen", side_effect=AssertionError("usage request without credentials")),
                patch.object(usage_store, "claim_read") as claim,
            ):
                report = agent_accounts.claude_live(folder)
                self.assertEqual(report.usage_read_outcome, agent_accounts.UsageReadOutcome.CREDENTIALS_UNAVAILABLE)
                self.assertIn("credentials unavailable in this session", report.problem or report.quota_problem or "")
                report.last_known_login = agent_accounts.KnownUsageLogin(login)
                usage_store.save([report], at + timedelta(minutes=2))
                self.assertEqual(usage_store.store_file().read_bytes(), before)
                claim.assert_not_called()
        self.assertEqual(usage_store.latest_read_outcome(usage_store.load()[login]),
                         agent_accounts.UsageReadOutcome.OK)

    def test_keychain_entry_without_a_login_token_never_sends_a_usage_request(self) -> None:
        folder = self.home / ".claude2"
        folder.mkdir()
        _ = (folder / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "idle@example.invalid"}}))
        entries = (agent_accounts.ClaudeOauth(subscriptionType="max", expiresAt=1),
                   agent_accounts.ClaudeOauth(subscriptionType="max", expiresAt=1, accessToken=""),
                   agent_accounts.ClaudeOauth(subscriptionType="max"))
        for oauth in entries:
            with self.subTest(oauth=oauth):
                self.keychain.entries[folder_service(folder)] = json.dumps({"claudeAiOauth": oauth})
                with (patch.object(urllib.request, "urlopen", side_effect=AssertionError("missing token sent")) as http,
                      patch.object(usage_store, "claim_read") as claim):
                    report = agent_accounts.claude_live(folder, use_disk_identity=True)
                self.assertEqual(report.usage_read_outcome, agent_accounts.UsageReadOutcome.NO_LOGIN_TOKEN)
                self.assertIn("no login token", report.quota_problem or "")
                self.assertEqual(report.quotas, [])
                http.assert_not_called()
                claim.assert_not_called()
                usage_store.save([report], datetime.now(timezone.utc))
                self.assertEqual(usage_store.latest_read_outcome(usage_store.load()["idle@example.invalid"]),
                                 agent_accounts.UsageReadOutcome.NO_LOGIN_TOKEN)


@final
class SharedUsageReadTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.home = Path()
        self.now = datetime(2026, 10, 19, 12, 11, tzinfo=timezone.utc)
        self.claim = usage_store.claim_read

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}, clear=True))
        _ = self.enterContext(scratch_accounts_config())
        for module in (agent_notes, run_out):
            _ = self.enterContext(patch.object(module, "READINGS_LOG", self.home / "readings.jsonl"))
        self.now = datetime(2026, 10, 19, 12, 11, tzinfo=timezone.utc)
        _ = self.enterContext(patch.object(agent_accounts, "command_json", return_value={
            "loggedIn": True, "email": "shared@example.invalid", "authMethod": "claude.ai"}))
        _ = self.enterContext(patch.object(agent_accounts, "claude_credentials", return_value={
            "claudeAiOauth": {"accessToken": "fixture"}}))
        self.claim = usage_store.claim_read
        _ = self.enterContext(patch.object(usage_store, "claim_read", side_effect=self.claim_now))

    def claim_now(self, login: str, _now: datetime) -> agent_accounts.UsageReadClaim | agent_accounts.UsageReadHeld:
        return self.claim(login, self.now)

    def read(self) -> agent_accounts.Report:
        return agent_accounts.claude_live(self.home / ".claude2")

    def response(self, _request: urllib.request.Request, *, timeout: int) -> io.BytesIO:
        self.assertEqual(timeout, 15)
        return io.BytesIO(b'{"seven_day":{"utilization":25,"resets_at":"2026-10-25T12:00:00Z"}}')

    def test_account_commands_read_the_current_timeout_with_and_without_an_environment(self) -> None:
        config = self.enterContext(scratch_accounts_config()) / "accounts.conf"
        original = config.read_text()
        done = subprocess.CompletedProcess([], 0, "{}", "")
        for limit in (15, 27):
            _ = config.write_text(original.replace("account_command_timeout_seconds=15", f"account_command_timeout_seconds={limit}"))
            for environment in (None, {"FIXTURE": "1"}):
                with (self.subTest(limit=limit, environment=environment),
                      patch.object(agent_accounts, "executable", return_value="fixture-command"),
                      patch.object(subprocess, "run", return_value=done) as run):
                    self.assertEqual(command_json("fixture-command", environment=environment), {})
                self.assertEqual(run.call_args.kwargs["timeout"], limit)
                if environment is None:
                    self.assertNotIn("env", run.call_args.kwargs)
                else:
                    self.assertEqual(run.call_args.kwargs["env"], environment)

    def test_usage_http_request_reads_the_account_timeout(self) -> None:
        config = self.enterContext(scratch_accounts_config()) / "accounts.conf"
        _ = config.write_text(config.read_text().replace("claude_usage_timeout_seconds=15", "claude_usage_timeout_seconds=23"))
        install = self.home / ".local"
        command = install / "bin" / "claude"
        command.parent.mkdir(parents=True)
        for entry, version in (("share/claude/versions/2.1.999", "2.1.999"),
                               ("lib/node_modules/@anthropic-ai/claude-code/cli.js", "2.1.998")):
            with self.subTest(entry=entry):
                program = install / entry
                program.parent.mkdir(parents=True)
                _ = program.write_text(f"#!/bin/sh\n[ \"$1\" = --version ] || exit 2\nprintf '%s\\n' '{version} (Claude Code)'\n")
                program.chmod(0o700)
                command.unlink(missing_ok=True)
                command.symlink_to(program)
                self.now += timedelta(minutes=2)
                with patch.object(urllib.request, "urlopen", return_value=self.response(
                        urllib.request.Request("https://example.invalid"), timeout=15)) as request:
                    self.assertEqual(self.read().usage_read_outcome, agent_accounts.UsageReadOutcome.OK)
                self.assertEqual(request.call_args.kwargs["timeout"], 23)
                outbound = cast(urllib.request.Request, request.call_args.args[0])
                self.assertEqual(outbound.get_header("User-agent"), f"claude-cli/{version} (external, cli)")

    def test_claude_usage_reads_normal_and_fable_reset_counts(self) -> None:
        cases: tuple[tuple[dict[str, object], tuple[int | None, int | None]], ...] = (
            ({"cedar_ember": {"grants": [
                {"type": "full", "resets_left": 2},
                {"type": "weekly", "resets_left": 8},
                {"type": "full", "gives_back_weekly": False, "resets_left": 7},
                {"type": "full", "gives_back_weekly": True, "resets_left": 1},
            ]}}, (8, 10)),
            ({"cedar_ember": {"grants": [{"resets_left": 2}]}}, (None, None)),
            ({"cedar_ember": {"grants": [
                {"type": "weekly", "resets_left": 2},
                {"type": "weekly", "resets_left": "4"},
                {"type": "full", "resets_left": 7},
                {"type": "weekly", "resets_left": 3},
            ]}}, (None, 7)),
            ({"cedar_ember": {"grants": [
                {"type": "weekly", "resets_left": 8},
                {"type": "full", "resets_left": -1},
            ]}}, (8, None)),
            ({"cedar_ember": {"grants": []}}, (0, 0)),
            ({"cedar_ember": {"grants": [], "ineligible_reason": "cli_version"}}, (0, 0)),
            ({"cedar_ember": {"ineligible_reason": "cli_version", "grants": [
                {"type": "weekly", "gives_back_weekly": False, "resets_left": 2},
                {"type": "weekly", "gives_back_weekly": False, "resets_left": 3},
            ]}}, (5, 0)),
            ({"cedar_ember": {"grants": {}}}, (None, None)),
            ({"cedar_ember": False}, (None, None)),
            ({}, (None, None)),
        )
        for fields, expected in cases:
            with self.subTest(fields=fields):
                self.now += timedelta(minutes=2)
                payload = {**fields, "seven_day": {"utilization": 25, "resets_at": "2026-10-25T12:00:00Z"}}
                with patch.object(urllib.request, "urlopen", return_value=io.BytesIO(json.dumps(payload).encode())) as request:
                    report = self.read()
                request.assert_called_once()
                weekly, fable = expected
                unavailable = agent_accounts.ClaudeResetCountUnavailable.UNAVAILABLE
                self.assertEqual(report.claude_reset_counts, agent_accounts.ClaudeResetCounts(
                    weekly=unavailable if weekly is None else weekly, fable=unavailable if fable is None else fable))
                self.assertIsNone(report.limit_reset_count)
                self.assertEqual(report.weekly_remaining, 75)
                stored, = usage_store.load().values()
                self.assertEqual((stored.get("weekly_reset_count"), stored.get("fable_reset_count")), expected)

    def test_claude_reset_counts_require_a_recognized_type_for_every_grant(self) -> None:
        known = [{"type": "weekly", "resets_left": 3}, {"type": "full", "resets_left": 5}]
        for grant in (None, {"resets_left": 2}, {"type": 0}, {"type": ""}, {"type": "other"}):
            with self.subTest(grant=grant):
                usage = {"cedar_ember": {"grants": [*known, grant]}}
                self.assertEqual(agent_accounts.claude_reset_counts(usage), agent_accounts.ClaudeResetCounts())
        empty = agent_accounts.claude_reset_counts({"cedar_ember": {"grants": []}})
        self.assertEqual(empty, agent_accounts.ClaudeResetCounts(weekly=0, fable=0))

    def test_claude_reset_counts_name_each_unavailable_count(self) -> None:
        unavailable = agent_accounts.ClaudeResetCountUnavailable.UNAVAILABLE
        counts = agent_accounts.claude_reset_counts({})
        self.assertEqual(counts, agent_accounts.ClaudeResetCounts(weekly=unavailable, fable=unavailable))
        for invalid in (True, 1.0, None):
            with self.subTest(invalid=invalid):
                counts = agent_accounts.claude_reset_counts({"cedar_ember": {"grants": [
                    {"type": "weekly", "resets_left": 0},
                    {"type": "full", "resets_left": invalid},
                ]}})
                self.assertEqual(counts.weekly, 0)
                self.assertIs(counts.fable, unavailable)

    def test_claude_credit_usage_comes_from_the_same_response_as_weekly_usage(self) -> None:
        for case in CLAUDE_CREDIT_CASES:
            with self.subTest(case=case.name):
                self.now += timedelta(minutes=2)
                payload = {**case.response, "seven_day": {"utilization": 25, "resets_at": "2026-10-25T12:00:00Z"}}
                with patch.object(urllib.request, "urlopen", return_value=io.BytesIO(json.dumps(payload).encode())) as request:
                    report = self.read()
                request.assert_called_once()
                self.assertEqual(report.claude_credits, case.credit_usage)
                self.assertEqual(report.weekly_remaining, 75)
                stored, = usage_store.load().values()
                assert "claude_credits" in stored
                self.assertEqual(usage_store.stored_claude_credit_usage(stored["claude_credits"]), case.credit_usage)

    def test_claude_credit_omission_replaces_a_reading_and_request_failure_keeps_it(self) -> None:
        with patch.object(urllib.request, "urlopen",
                          return_value=io.BytesIO(b'{"spend":{"enabled":true,"currency":"USD","balance":42}}')):
            self.assertEqual(self.read().claude_credits,
                             agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.ENABLED, balance_usd=42))
        self.now += timedelta(minutes=2)
        with patch.object(urllib.request, "urlopen", return_value=io.BytesIO(b"{}")):
            unknown = agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.UNKNOWN)
            self.assertEqual(self.read().claude_credits, unknown)
        stored, = usage_store.load().values()
        self.assertEqual(stored.get("claude_credits"), {
            "provider_use": "unknown", "credits_can_pay": "unknown", "at": self.now.isoformat(),
        })
        self.now += timedelta(minutes=2)
        with patch.object(urllib.request, "urlopen", side_effect=urllib.error.URLError("fixture request failed")):
            self.assertEqual(self.read().claude_credits, agent_accounts.NoClaudeCreditReading())
        after, = usage_store.load().values()
        self.assertEqual(after.get("claude_credits"), stored.get("claude_credits"))

    def test_unrecognized_credit_payment_values_are_unknown(self) -> None:
        values: tuple[object, ...] = (None, 0, 1, "YES", "false", "", [], {})
        for value in values:
            with self.subTest(value=value):
                usage = agent_accounts.claude_credit_usage({"extra_usage": {"is_enabled": True, "credits_can_pay": value}})
                self.assertEqual(usage, agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.ENABLED))

    def test_claude_credit_amounts_refuse_bad_values(self) -> None:
        for invalid in (True, -1, "100", float("inf"), float("nan"), 10 ** 999,
                        {"amount_minor": 100, "currency": "USD", "exponent": True},
                        {"amount_minor": 100, "currency": "USD", "exponent": -2},
                        {"amount_minor": 100, "currency": "EUR", "exponent": 2}):
            with self.subTest(value=invalid):
                self.assertEqual(agent_accounts.claude_credit_usage({"spend": {"balance": invalid}}),
                                 agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.UNKNOWN))
        non_usd = {"spend": {"balance": 100}, "extra_usage": {"currency": "EUR"}}
        self.assertEqual(agent_accounts.claude_credit_usage(non_usd),
                         agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.UNKNOWN))

    def test_malformed_usage_response_records_a_failed_read(self) -> None:
        with patch.object(urllib.request, "urlopen", side_effect=self.response):
            self.assertEqual(self.read().usage_read_outcome, agent_accounts.UsageReadOutcome.OK)
        observed = self.now.isoformat(timespec="seconds")
        for payload in (b"[]", b"null", b'{"seven_day":[]}', b'{"seven_day":{"utilization":"25"}}',
                        b'{"seven_day":{"utilization":50},"five_hour":{"resets_at":1e100}}'):
            with self.subTest(payload=payload):
                self.now += timedelta(minutes=2)
                with patch.object(urllib.request, "urlopen", return_value=io.BytesIO(payload)):
                    report = self.read()
                self.assertEqual(report.usage_read_outcome, agent_accounts.UsageReadOutcome.ERROR)
                self.assertEqual(report.quotas, [])
                stored, = usage_store.load().values()
                self.assertEqual(stored.get("attempt_outcome"), agent_accounts.UsageReadOutcome.ERROR)
                assert "weekly" in stored
                self.assertEqual((stored["weekly"]["at"], stored["weekly"]["left"]), (observed, 75))

    def test_usage_read_ignores_optional_weekly_fields_that_are_not_windows(self) -> None:
        payload = (b'{"seven_day":{"utilization":25,"resets_at":"2026-10-25T12:00:00Z"},'
                   b'"seven_day_metadata":42,"seven_day_other_metadata":{"resets_at":"garbled"},'
                   b'"seven_day_opus":{"utilization":50,"resets_at":null}}')
        with patch.object(urllib.request, "urlopen", return_value=io.BytesIO(payload)):
            report = self.read()
        self.assertEqual(report.usage_read_outcome, agent_accounts.UsageReadOutcome.OK)
        self.assertEqual([quota.label for quota in report.quotas], ["Weekly", "Weekly opus"])
        self.assertEqual(report.weekly_remaining, 75)

    def test_fable_window_comes_from_the_fable_entry_of_the_limits_list(self) -> None:
        weekly_all: dict[str, object] = {**FABLE_LIMIT, "kind": "weekly_all", "percent": 59, "scope": None, "is_active": True}
        other_model: dict[str, object] = {**FABLE_LIMIT, "percent": 90, "scope": {"model": {"id": None, "display_name": "Opus"}}}
        fable = agent_accounts.claude_fable_weekly({"limits": [weekly_all, other_model, {**FABLE_LIMIT, "percent": 31}]})
        assert isinstance(fable, agent_accounts.Quota)
        self.assertEqual(fable.used_percent, 31)
        for limits in ([weekly_all, other_model], {"weekly_scoped": FABLE_LIMIT}, None):
            with self.subTest(limits=limits):
                self.assertIsInstance(agent_accounts.claude_fable_weekly({"limits": limits}), agent_accounts.NoFableQuota)

    def test_usage_read_preserves_saved_resets_when_a_window_has_an_invalid_reset(self) -> None:
        good_reset = "2026-10-25T12:00:00+00:00"
        weekly: dict[str, object] = {"utilization": 25, "resets_at": good_reset}
        fable: dict[str, object] = {**FABLE_LIMIT, "percent": 35, "resets_at": good_reset}
        good = {"seven_day": weekly, "limits": [fable]}
        with patch.object(urllib.request, "urlopen", return_value=io.BytesIO(json.dumps(good).encode())):
            self.assertEqual(self.read().usage_read_outcome, agent_accounts.UsageReadOutcome.OK)
        before, = usage_store.load().values()
        self.assertIn("weekly_fable", before)
        for invalid in (
            {**good, "seven_day": {**weekly, "resets_at": "garbled"}},
            {**good, "seven_day": {**weekly, "resets_at": "2026-10-26T12:00:00"}},
            {**good, "seven_day_opus": {**weekly, "resets_at": ""}},
            {**good, "five_hour": {**weekly, "resets_at": False}},
            {**good, "limits": [{**fable, "resets_at": "garbled"}]},
            {**good, "limits": [{**fable, "percent": None, "resets_at": "garbled"}]},
        ):
            with self.subTest(response=invalid):
                self.now += timedelta(minutes=2)
                with patch.object(urllib.request, "urlopen", return_value=io.BytesIO(json.dumps(invalid).encode())):
                    report = self.read()
                self.assertEqual(report.usage_read_outcome, agent_accounts.UsageReadOutcome.ERROR)
                self.assertEqual(report.quotas, [])
                stored, = usage_store.load().values()
                self.assertEqual(stored.get("attempt_outcome"), agent_accounts.UsageReadOutcome.ERROR)
                self.assertEqual(stored.get("weekly"), before.get("weekly"))
                self.assertEqual(stored.get("weekly_fable"), before.get("weekly_fable"))

    def test_checked_usage_account_rejects_a_changed_sign_in_before_claiming_a_read(self) -> None:
        folder = self.home / ".claude2"
        folder.mkdir()
        expected = agent_accounts.NumberedAccount("claude2", folder, "shared@example.invalid")
        identity_file = folder / ".claude.json"
        _ = identity_file.write_text(json.dumps({"oauthAccount": {"emailAddress": "other@example.invalid"}}))
        with (patch.object(agent_accounts, "claude_credentials", return_value={
                  "claudeAiOauth": {"accessToken": "fixture", "subscriptionType": "max"}}),
              patch.object(agent_accounts, "command_json", side_effect=AssertionError("unexpected CLI call")),
              patch.object(urllib.request, "urlopen", side_effect=self.response) as read):
            rejected = agent_accounts.claude_live(expected)
            self.assertEqual(rejected.usage_read_outcome, agent_accounts.UsageReadOutcome.CREDENTIALS_UNAVAILABLE)
            self.assertIsNone(rejected.email)
            self.assertEqual(usage_store.load(), {})
            read.assert_not_called()
            _ = identity_file.write_text(json.dumps({"oauthAccount": {"emailAddress": expected.login.upper()}}))
            accepted = agent_accounts.claude_live(expected)
        read.assert_called_once()
        self.assertEqual(accepted.usage_read_outcome, agent_accounts.UsageReadOutcome.OK)
        self.assertEqual(accepted.source, agent_accounts.ClaudeDirectorySource(folder))

    def test_signed_out_cli_exit_preserves_the_last_good_reading(self) -> None:
        folder = self.home / ".claude2"
        login = "shared@example.invalid"
        usage_store.save([agent_accounts.Report("Claude", email=login,
            source=agent_accounts.ClaudeDirectorySource(folder),
            quotas=[agent_accounts.Quota("Weekly", 25, self.now + timedelta(days=1))],
            usage_read_outcome=agent_accounts.UsageReadOutcome.OK)], self.now)
        before = usage_store.store_file().read_bytes()
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        claude = bin_dir / "claude"
        _ = claude.write_text('#!/bin/sh\n[ "$1 $2" = "auth status" ] || exit 9\n'
                              + 'printf \'{"loggedIn":false}\\n\'\nexit 1\n')
        claude.chmod(0o700)
        with (patch.dict(os.environ, {"PATH": str(bin_dir)}),
              patch.object(agent_accounts, "command_json", new=command_json),
              patch.object(agent_accounts, "claude_credentials", side_effect=AssertionError("credentials read")),
              patch.object(urllib.request, "urlopen", side_effect=AssertionError("usage request")),
              patch.object(usage_store, "claim_read") as claim):
            for config_dir in (None, folder):
                with self.subTest(config_dir=config_dir):
                    report = agent_accounts.claude_live(config_dir)
                    self.assertEqual(report.usage_read_outcome,
                                     agent_accounts.UsageReadOutcome.CREDENTIALS_UNAVAILABLE)
                    self.assertEqual(report.problem, "Login credentials unavailable in this session")
                    report.last_known_login = agent_accounts.KnownUsageLogin(login)
                    usage_store.save([report], self.now + timedelta(minutes=2))
                    self.assertEqual(usage_store.store_file().read_bytes(), before)
            claim.assert_not_called()
        self.assertEqual(usage_store.latest_read_outcome(usage_store.load()[login]),
                         agent_accounts.UsageReadOutcome.OK)

    def test_the_http_call_does_not_hold_the_store_lock(self) -> None:
        def unlocked_response(request: urllib.request.Request, *, timeout: int) -> io.BytesIO:
            with usage_store.store_file().with_name("usage.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(lock, fcntl.LOCK_UN)
            return self.response(request, timeout=timeout)

        with patch.object(urllib.request, "urlopen", side_effect=unlocked_response):
            self.assertEqual(self.read().usage_read_outcome, agent_accounts.UsageReadOutcome.OK)

    def test_named_live_read_uses_disk_identity_without_starting_claude(self) -> None:
        folder = self.home / ".claude2"
        folder.mkdir()
        _ = (folder / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "shared@example.invalid"}}))
        with patch.object(agent_accounts, "claude_credentials", return_value={
                "claudeAiOauth": {"accessToken": "fixture", "subscriptionType": "max"}}), \
             patch.object(agent_accounts, "command_json", side_effect=AssertionError("CLI started")) as cli, \
             patch.object(urllib.request, "urlopen", side_effect=self.response):
            report = agent_accounts.claude_live(folder, use_disk_identity=True)
        cli.assert_not_called()
        self.assertEqual(report.email, "shared@example.invalid")
        self.assertEqual(report.plan, "max")
        self.assertEqual(report.weekly_remaining, 75)

    def test_live_login_end_uses_the_same_loaded_metadata_with_or_without_disk_identity(self) -> None:
        end = datetime(2026, 12, 4, 21, 7, tzinfo=timezone.utc)
        cases: tuple[agent_accounts.ClaudeOauth, ...] = ({}, {"refreshTokenExpiresAt": None},
                                                       {"refreshTokenExpiresAt": int(end.timestamp() * 1000)})
        for disk_identity in (False, True):
            for metadata in cases:
                with self.subTest(disk_identity=disk_identity, metadata=metadata):
                    self.now += timedelta(seconds=100)
                    oauth: agent_accounts.ClaudeOauth = {"accessToken": "fixture", "subscriptionType": "max"}
                    oauth.update(metadata)
                    with (patch.object(agent_accounts, "claude_on_disk", return_value=agent_accounts.Report(
                              "Claude", email="shared@example.invalid")),
                          patch.object(agent_accounts, "claude_credentials", return_value={"claudeAiOauth": oauth}) as credentials,
                          patch.object(agent_accounts, "command_json", return_value={
                              "loggedIn": True, "email": "shared@example.invalid", "authMethod": "claude.ai",
                              "subscriptionType": "max"}) as cli,
                          patch.object(urllib.request, "urlopen", side_effect=self.response)):
                        report = agent_accounts.claude_live(self.home / ".claude2", use_disk_identity=disk_identity)
                    credentials.assert_called_once_with(self.home / ".claude2")
                    self.assertEqual(cli.call_count, 0 if disk_identity else 1)
                    self.assertEqual(report.login_ends_at, agent_accounts.LoginEndKnown(end)
                                     if metadata.get("refreshTokenExpiresAt") is not None else agent_accounts.LoginEndUnknown())
                    self.assertEqual(report.weekly_remaining, 75)

    def test_stale_access_token_keeps_the_separate_login_end(self) -> None:
        end = datetime(2026, 12, 4, 21, 7, tzinfo=timezone.utc)
        with (patch.object(agent_accounts, "claude_credentials", return_value={"claudeAiOauth": {
                  "accessToken": "fixture", "expiresAt": 1, "refreshTokenExpiresAt": int(end.timestamp() * 1000)}}),
              patch.object(urllib.request, "urlopen", side_effect=AssertionError("stale token sent"))):
            report = self.read()
        self.assertEqual(report.login_ends_at, agent_accounts.LoginEndKnown(end))
        self.assertEqual(report.usage_read_outcome, agent_accounts.UsageReadOutcome.STALE_TOKEN)

    def test_missing_disk_subscription_keeps_cli_plan_label(self) -> None:
        folder = self.home / ".claude2"
        folder.mkdir()
        _ = (folder / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "shared@example.invalid"}}))
        with (patch.object(agent_accounts, "command_json", return_value={
                "loggedIn": True, "email": "shared@example.invalid", "authMethod": "claude.ai",
                "subscriptionType": "max"}) as cli,
              patch.object(urllib.request, "urlopen", side_effect=self.response)):
            report = agent_accounts.claude_live(folder, use_disk_identity=True)
        cli.assert_called_once()
        self.assertEqual(report.plan, "max")
        self.assertEqual(report.weekly_remaining, 75)

    def test_unreadable_disk_credentials_keeps_cli_plan_label(self) -> None:
        folder = self.home / ".claude2"
        folder.mkdir()
        _ = (folder / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "shared@example.invalid"}}))
        with (patch.object(agent_accounts, "claude_credentials", side_effect=OSError("fixture")),
              patch.object(agent_accounts, "command_json", return_value={
                "loggedIn": True, "email": "shared@example.invalid", "authMethod": "claude.ai",
                "subscriptionType": "max"}) as cli):
            report = agent_accounts.claude_live(folder, use_disk_identity=True)
        cli.assert_called_once()
        self.assertEqual(report.plan, "max")

    def test_named_disk_subscription_reads_credentials_once(self) -> None:
        folder = self.home / ".claude2"
        folder.mkdir()
        _ = (folder / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "shared@example.invalid"}}))
        with (patch.object(agent_accounts, "claude_credentials", return_value={
                "claudeAiOauth": {"accessToken": "fixture", "subscriptionType": "max"}}) as credentials,
              patch.object(urllib.request, "urlopen", side_effect=self.response)):
            report = agent_accounts.claude_live(folder, use_disk_identity=True)
        credentials.assert_called_once_with(folder)
        self.assertEqual(report.plan, "max")
        self.assertEqual(report.weekly_remaining, 75)

    def test_threads_share_one_read_then_a_read_after_ninety_seconds_runs(self) -> None:
        start = Barrier(2)

        def read_together() -> agent_accounts.Report:
            _ = start.wait(timeout=TEST_HANG_GUARD_SECS)
            return self.read()

        with patch.object(urllib.request, "urlopen", side_effect=self.response) as http:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first, second = pool.submit(read_together), pool.submit(read_together)
                reports = [first.result(timeout=TEST_HANG_GUARD_SECS), second.result(timeout=TEST_HANG_GUARD_SECS)]
            self.assertCountEqual([report.usage_read_outcome for report in reports],
                [agent_accounts.UsageReadOutcome.OK, agent_accounts.UsageReadOutcome.HELD])
            held = next(report for report in reports if report.usage_read_outcome == agent_accounts.UsageReadOutcome.HELD)
            self.assertEqual(held.quotas, [])
            self.assertIsNone(held.quota_problem)
            http.assert_called_once()
            self.now += timedelta(seconds=91)
            self.assertEqual(self.read().usage_read_outcome, agent_accounts.UsageReadOutcome.OK)
            self.assertEqual(http.call_count, 2)
        stored = usage_store.load()["shared@example.invalid"]
        self.assertEqual(stored.get("attempted_at"), self.now.isoformat())
        self.assertEqual(stored.get("attempt_outcome"), agent_accounts.UsageReadOutcome.OK)

    def test_a_second_process_holds_a_claim_made_by_this_reader(self) -> None:
        with patch.object(urllib.request, "urlopen", side_effect=self.response):
            self.assertEqual(self.read().usage_read_outcome, agent_accounts.UsageReadOutcome.OK)
        script = """
from pathlib import Path
from unittest.mock import patch
from scripts.whoami import agent_accounts
with (patch.object(agent_accounts, 'command_json', return_value={
        'loggedIn': True, 'email': 'shared@example.invalid', 'authMethod': 'claude.ai'}),
      patch.object(agent_accounts, 'claude_credentials', return_value={
        'claudeAiOauth': {'accessToken': 'fixture'}}),
      patch('urllib.request.urlopen', side_effect=AssertionError('held read reached HTTP'))):
    report = agent_accounts.claude_live(Path.home() / '.claude3')
    assert report.usage_read_outcome == agent_accounts.UsageReadOutcome.HELD
    assert not report.quotas and report.quota_problem is None
"""
        # The child uses the same synthetic time as the parent's claim.
        script = ("from datetime import datetime, timezone\nfrom scripts.whoami import usage_store\n"
                  + "claim = usage_store.claim_read\n"
                  + f"usage_store.claim_read = lambda login, now: claim(login, datetime.fromisoformat({self.now.isoformat()!r}))\n"
                  + script)
        result = subprocess.run([str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", script], capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rate_limit_holds_for_ten_minutes_even_when_the_caller_does_not_save(self) -> None:
        with patch.object(urllib.request, "urlopen", side_effect=urllib.error.HTTPError(
                "https://fixture.invalid", 429, "fixture", Message(), None)) as http:
            self.assertEqual(self.read().usage_read_outcome, agent_accounts.UsageReadOutcome.RATE_LIMITED_429)
            self.now += timedelta(minutes=9)
            self.assertEqual(self.read().usage_read_outcome, agent_accounts.UsageReadOutcome.HELD)
            http.assert_called_once()
        with patch.object(urllib.request, "urlopen", side_effect=self.response) as http:
            self.now += timedelta(minutes=1)
            self.assertEqual(self.read().usage_read_outcome, agent_accounts.UsageReadOutcome.OK)
            http.assert_called_once()

    def test_http_errors_are_kept_without_a_later_save(self) -> None:
        for code, outcome in ((401, agent_accounts.UsageReadOutcome.REFUSED_401),
                              (503, agent_accounts.UsageReadOutcome.ERROR)):
            with self.subTest(code=code):
                self.now += timedelta(minutes=11)
                with patch.object(urllib.request, "urlopen", side_effect=urllib.error.HTTPError(
                        "https://fixture.invalid", code, "fixture", Message(), None)):
                    _ = self.read()
                stored = usage_store.load()["shared@example.invalid"]
                self.assertEqual(stored.get("attempt_outcome"), outcome)
                self.assertEqual(stored.get("attempted_at"), self.now.isoformat())

    def refused_read(self, code: int, headers: Message) -> tuple[agent_accounts.Report, str]:
        """Read usage after the last hold and return the report and the error text."""
        self.now += timedelta(minutes=11)
        with (patch.object(urllib.request, "urlopen", side_effect=urllib.error.HTTPError(
                "https://fixture.invalid", code, "private message", headers, io.BytesIO(b"private body"))),
              redirect_stderr(io.StringIO()) as errors):
            return self.read(), errors.getvalue()

    def saved_refusals(self) -> list[dict[str, object]]:
        if not run_out.READINGS_LOG.exists():
            return []
        return [cast(dict[str, object], json.loads(line)) for line in run_out.READINGS_LOG.read_text().splitlines()]

    def test_a_refused_read_saves_its_status_and_wait_time(self) -> None:
        notes = self.home / "rust/hanadocs/agents"
        notes.mkdir(parents=True)
        note = notes / "claude4.md"
        _ = note.write_text("---\nlogin: shared@example.invalid\n---\n")
        date = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1)
        past = date - timedelta(days=1)
        cases = (
            ("seconds", 429, "120", 120),
            ("date", 429, format_datetime(date, usegmt=True), date),
            ("past date", 429, format_datetime(past, usegmt=True), 0),
            ("absent", 429, None, None),
            ("bad", 503, "soon", None),
            ("negative", 503, "-5", None),
            ("too long", 503, "9" * 5000, None),
        )
        for count, (name, code, header, expected) in enumerate(cases, start=1):
            headers = Message()
            headers["X-Private"] = "private header"
            if header is not None:
                headers["Retry-After"] = header
            with self.subTest(name=name):
                started = datetime.now(timezone.utc)
                _, errors = self.refused_read(code, headers)
                self.assertEqual(errors, "")
                records = self.saved_refusals()
                self.assertEqual(len(records), count)
                record = records[-1]
                self.assertEqual(set(record), {"account", "at", "http_status", "retry_after_seconds"})
                self.assertEqual((record["account"], record["http_status"]), ("claude4", code))
                at = datetime.fromisoformat(cast(str, record["at"]))
                self.assertTrue(started <= at <= datetime.now(timezone.utc))
                self.assertEqual(record["retry_after_seconds"],
                                 math.ceil((expected - at).total_seconds()) if isinstance(expected, datetime) else expected)
        kept = [(record["http_status"], record["retry_after_seconds"]) for record in self.saved_refusals()]
        self.assertEqual((kept[0], kept[3]), ((429, 120), (429, None)))
        note.unlink()
        _ = self.refused_read(429, Message())
        self.assertEqual(self.saved_refusals()[-1]["account"], "unknown")
        text = run_out.READINGS_LOG.read_text()
        for private in ("shared@example.invalid", "private", "fixture"):
            self.assertNotIn(private, text)

    def test_a_refusal_record_error_prints_one_line_and_keeps_the_read(self) -> None:
        with patch.object(agent_notes, "append_readings", side_effect=OSError("disk full\nmore")):
            report, errors = self.refused_read(429, Message())
        self.assertEqual(report.usage_read_outcome, agent_accounts.UsageReadOutcome.RATE_LIMITED_429)
        self.assertEqual(errors, "usage readings: could not save the refusal; disk full\n")
        self.assertEqual(usage_store.load()["shared@example.invalid"].get("attempt_outcome"),
                         agent_accounts.UsageReadOutcome.RATE_LIMITED_429)

    def test_a_refused_read_is_finished_before_its_record_and_survives_missing_headers(self) -> None:
        def saved_outcome(*_args: object, **_options: object) -> None:
            self.assertEqual(usage_store.load()["shared@example.invalid"].get("attempt_outcome"),
                             agent_accounts.UsageReadOutcome.RATE_LIMITED_429)

        with patch.object(agent_notes, "append_readings", side_effect=saved_outcome) as append:
            _, errors = self.refused_read(429, Message())
        append.assert_called_once()
        self.assertEqual(errors, "")
        report, errors = self.refused_read(429, cast(Message, cast(object, None)))
        self.assertEqual(report.usage_read_outcome, agent_accounts.UsageReadOutcome.RATE_LIMITED_429)
        self.assertTrue(errors.startswith("usage readings: could not save the refusal; "))
        self.assertEqual(errors.count("\n"), 1)

    def test_a_late_save_keeps_a_newer_failure_from_live_reads(self) -> None:
        with patch.object(urllib.request, "urlopen", side_effect=self.response):
            good = self.read()
        self.now += timedelta(seconds=91)
        with patch.object(urllib.request, "urlopen", side_effect=urllib.error.HTTPError(
                "https://fixture.invalid", 429, "fixture", Message(), None)):
            _ = self.read()
        before = usage_store.store_file().read_bytes()
        usage_store.save([good], self.now, {"claude2": "shared@example.invalid"})
        self.assertEqual(usage_store.store_file().read_bytes(), before)
        self.assertEqual(usage_store.load()["shared@example.invalid"].get("read_outcome"),
                         agent_accounts.UsageReadOutcome.RATE_LIMITED_429)
        self.assertTrue(usage_store.label_file().exists())

    def test_a_claim_store_error_still_returns_the_live_read(self) -> None:
        for error in (OSError("disk full"), ValueError("bad store")):
            with (self.subTest(error=type(error).__name__),
                  patch.object(usage_store, "claim_read", side_effect=error),
                  patch.object(usage_store, "finish_read") as finish,
                  patch.object(urllib.request, "urlopen", side_effect=self.response) as http,
                  redirect_stderr(io.StringIO()) as errors):
                report = self.read()
            self.assertEqual(report.usage_read_outcome, agent_accounts.UsageReadOutcome.OK)
            self.assertEqual(report.quotas[0].remaining_percent, 75)
            self.assertIsNone(report.quota_problem)
            http.assert_called_once()
            finish.assert_not_called()
            self.assertEqual(errors.getvalue().splitlines(),
                [f"usage store: could not claim the read; {error}; read without a hold"])

    def test_a_finish_store_error_keeps_the_good_live_report(self) -> None:
        for error in (OSError("disk full"), ValueError("bad store")):
            self.now += timedelta(minutes=2)
            with (self.subTest(error=type(error).__name__),
                  patch.object(usage_store, "finish_read", side_effect=error),
                  patch.object(urllib.request, "urlopen", side_effect=self.response) as http,
                  redirect_stderr(io.StringIO()) as errors):
                report = self.read()
            self.assertEqual(report.usage_read_outcome, agent_accounts.UsageReadOutcome.OK)
            self.assertEqual(report.quotas[0].remaining_percent, 75)
            self.assertIsNone(report.quota_problem)
            http.assert_called_once()
            self.assertEqual(errors.getvalue().splitlines(),
                [f"usage store: could not save the read; {error}; keep the live report"])

    def test_stale_token_makes_no_attempt(self) -> None:
        with (patch.object(agent_accounts, "claude_credentials", return_value={
                "claudeAiOauth": {"accessToken": "fixture", "expiresAt": 1}}),
              patch.object(urllib.request, "urlopen", side_effect=AssertionError("stale token sent"))):
            self.assertEqual(self.read().usage_read_outcome, agent_accounts.UsageReadOutcome.STALE_TOKEN)
        self.assertFalse(usage_store.store_file().exists())


if __name__ == "__main__":
    _ = unittest.main()


class CodexAllowanceRoomTests(unittest.TestCase):
    def test_positive_weekly_usage_without_a_reset_can_serve_work(self) -> None:
        now = datetime.now(timezone.utc)
        for left in (0, 100):
            with self.subTest(left=left):
                report = agent_accounts.Report("Codex", quotas=[
                    agent_accounts.Quota("Weekly", 100 - left, None)])
                result = agent_accounts.codex_can_work(report, now, agent_accounts.CreditsOff())
                self.assertIsInstance(result, agent_accounts.CodexWorkAvailable if left else
                                      agent_accounts.CodexWorkExhausted)
