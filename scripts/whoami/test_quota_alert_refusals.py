"""Quota alerts: refusals."""

from __future__ import annotations

from scripts.lib import conf
from scripts.lib.test_models_registry import write_registry

import os
import fcntl
import json
import io
import shutil
import socket
import subprocess
import sys
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import timedelta
from typing import cast
from unittest import mock
from scripts.whoami import quota_alert_test_support as support
from scripts.whoami import quota_alert
from scripts.whoami import agent_accounts
from scripts.accounts import accounts, next_moves, refusals, role_map
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.message import review_hold, send, send_result
from scripts.notify.push_texts import catalog, render_entry
from scripts.notify.user_action import ActionRequired
from scripts.whoami.quota_alert_test_support import Notes, REFUSAL_ACTION, REGISTRY as REGISTRY

setUpModule = support.setUpModule


class ManualRefusalNoticeTests(unittest.TestCase):
    def test_marked_cli_refusal_reuses_the_relay_after_lost_acknowledgment(self) -> None:
        from scripts.whoami import agent_notes

        for outcome in ("queued", "sent"):
            with self.subTest(outcome=outcome), ExitStack() as scope:
                case = set_up_fixture(scope.callback, support.CodexZeroEpisodeFixture())
                name = support.manual_role_name("worker")
                recipient = "session:fixture-director"
                at = case.now
                missing = agent_accounts.NoWorkersHome("fixture has no workers selection")
                selection = quota_alert.CodexAlertPassReadings(missing, missing, ())
                observed: list[send.Options] = []

                def accept(options: send.Options) -> send.Result:
                    if outcome == "queued":
                        send.enqueue(send.Message(options.to, "quota_alert", "", send.body_text(options), options.key,
                            once_per_key=options.once_per_key), "fixture director offline", at)
                        return send.Result("queued", "fixture transport accepted")
                    return send.Result("sent", "fixture transport accepted")

                def run_sender(command: list[str], *, input: str, **_options: object) -> subprocess.CompletedProcess[str]:
                    options = send.parse([*command[2:], "--text", input])
                    observed.append(options)
                    result = send.send(options)
                    if len(observed) == 1:
                        raise subprocess.TimeoutExpired(command, 1)
                    return subprocess.CompletedProcess(command, send_result.EXIT[result.outcome],
                        f"{result.outcome.upper()}: {result.detail}\n", "")

                with (support.manual_quota_role(name),
                      mock.patch.object(sys, "argv", ["agent_notes.py", "blocked", str(case.root / ".codex1"),
                          "account1@example.invalid", "codex1", "--window", "weekly", "--refused-at", at.isoformat(),
                          "--stopped", recipient.removeprefix("session:"), name]),
                      mock.patch.object(quota_alert, "resolve_codex_readings", return_value=selection),
                      mock.patch.object(quota_alert, "relay", wraps=support.REAL_RELAY),
                      mock.patch("scripts.whoami.quota_alert.subprocess.run", side_effect=run_sender),
                      mock.patch.object(send, "STATE", case.root / "message-state"),
                      mock.patch.object(send, "send_with_membership", side_effect=accept) as transport,
                      mock.patch.object(review_hold, "sweep_legacy_reviews"),
                      mock.patch.object(review_hold, "kept_once", return_value=False),
                      redirect_stdout(io.StringIO()) as output):
                    agent_notes.main()
                    self.assertIn("timed out", output.getvalue())
                    agent_notes.main()
                    self.assertIn(f"quota relay {name} -> fixture-director: sent", output.getvalue())
                    key = f"quota-refusal:{name}:{at.isoformat()}"
                    self.assertEqual([(item.to, item.key, item.once_per_key) for item in observed],
                                     [(recipient, key, True), (recipient, key, True)])
                    self.assertTrue(send.once_accepted(key))
                    self.assertEqual([row["key"] for row in send.read_queue(send.queue_for(recipient))],
                                     [key] if outcome == "queued" else [])
                transport.assert_called_once()

    def test_provider_refusal_and_saved_retry_name_the_account_and_work_state(self) -> None:
        for host in ("natedev", "mac"):
            with self.subTest(host=host), ExitStack() as scope:
                case = set_up_fixture(scope.callback, support.CodexZeroEpisodeFixture())
                _ = scope.enter_context(mock.patch("socket.gethostname", return_value=host))
                _ = scope.enter_context(support.manual_quota_role(support.manual_role_name("worker")))
                note = case.note(1, "off")
                before = conf.path("models").read_bytes()

                def refuse(minutes: int) -> list[str]:
                    at = case.now + timedelta(minutes=minutes)
                    readings = case.readings(at)
                    owner = readings.selected_account
                    assert isinstance(owner, agent_accounts.KnownCodexAccount)
                    return quota_alert.blocked([note], owner, at, selection=readings,
                                               window=refusals.KnownWindow("weekly")).lines

                case.phone.return_value = quota_alert.PushFailed("fixture phone offline")
                first = refuse(0)
                original, = case.zero_pushes()
                entry = next(item for item in catalog() if item.id == "quota.codex_refused")
                self.assertEqual(original, render_entry(entry, original.values))
                self.assertEqual((original.sender, original.title, original.action),
                                 ("quota_alert", "Codex work stopped for lack of usage", ActionRequired(REFUSAL_ACTION)))
                self.assertEqual(original.values["account"], "codex1")
                with quota_alert.state_file() as state:
                    outcome = "Codex workers are paused." if state.get("no_worker_mode") else "The affected work is waiting."
                self.assertIn(outcome, original.body)
                self.assertIn("codex1", original.body)
                self.assertIn("quota refusal codex1 -> user: not delivered: fixture phone offline", first)

                saved = cast(quota_alert.StoredState, json.loads(quota_alert.STATE.read_text()))
                assert "refusal_notices" in saved
                notice = saved["refusal_notices"][str(case.root / ".codex1")]
                assert notice["kind"] == "known"
                notice["switch_failed"] = "fixture legacy Claude switch failed"
                _ = quota_alert.STATE.write_text(json.dumps(saved))
                case.phone.return_value = quota_alert.PushSent()
                retry = refuse(2)
                self.assertIn("quota refusal codex1 -> user: sent", retry)
                _ = refuse(3)
                fresh, delivered = case.zero_pushes()
                self.assertEqual(delivered, fresh)
                self.assertNotIn("claude", "\n".join([*first, *retry, delivered.body]).lower())
                self.assertEqual(conf.path("models").read_bytes(), before)
                case.swap.assert_not_called()
                case.relay.assert_not_called()


class QuotaAlertTests(support.SeededQuotaReminderFixture):
    def test_no_capacity_announces_once_after_a_zero_episode_without_holding_the_state_lock(self) -> None:
        for hostname, enabled in ((role_map.ROLE_MAP_HOST + ".local", True), ("other-host.local", False)):
            with self.subTest(hostname=hostname):
                shutil.rmtree(self.root)
                _ = shutil.copytree(self.seed, self.root)
                self.credits.add("codex1")
                notes: Notes = [self.note("codex1.md", "active", "0")]
                _ = self.alert(notes, self.now)
                self.assertEqual(self.broadcasts, [])
                self.credits.discard("codex1")
                calls: list[list[str]] = []
                stops: list[list[str]] = []
                copies: list[list[str]] = []

                def record_broadcast(arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                    del options
                    with quota_alert.STATE.with_name(f".{quota_alert.STATE.name}.lock").open() as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    saved = cast(quota_alert.StoredState, json.loads(quota_alert.STATE.read_text()))
                    self.assertTrue(saved.get("no_worker_mode", False))
                    self.assertIn("--no-block", arguments)
                    if os.path.basename(arguments[arguments.index("--") + 2]) == "send.py":
                        copies.append(arguments[arguments.index("--to"):])
                    elif "--from" in arguments:
                        calls.append(arguments[arguments.index("--from"):])
                    else:
                        stops.append(arguments[arguments.index("--") + 2:])
                    return subprocess.CompletedProcess(arguments, 0, "", "")

                with mock.patch.object(socket, "gethostname", return_value=hostname), \
                     mock.patch("scripts.whoami.quota_alert.subprocess.run", side_effect=record_broadcast):
                    _ = self.block(notes, self.now)
                    _ = self.block(notes, self.now + timedelta(minutes=1))
                if enabled:
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0][2::2], ["--showrunners", "--units"])
                    self.assertIn("Send no assign.", calls[0][3])
                    self.assertEqual(calls[0][3], calls[0][5])
                    self.assertEqual(copies, [["--to", producer, "--from", "quota-alert", "--text", f"FYI, no action: {calls[0][3]}"]
                                              for producer in ("morty", "dwight")])
                    with quota_alert.state_file() as state:
                        self.assertTrue(state.get("no_worker_mode", False))
                    self.assertEqual(len(calls), 1)
                    self.assertEqual([[os.path.basename(stop[0]), *stop[1:]] for stop in stops], [["worker_capacity.py", "stop"]])
                else:
                    self.assertEqual(calls, [])
                    self.assertEqual(stops, [])
                    self.assertEqual(copies, [])
                    with quota_alert.state_file() as state:
                        self.assertFalse(state.get("no_worker_mode", False))

    def test_failed_notice_start_logs_once_and_keeps_the_refusal_pass_running(self) -> None:
        self.credits.discard("codex1")
        for failure, detail in ((7, "exit 7"), (OSError("manager unavailable"), "manager unavailable")):
            with self.subTest(failure=detail):
                shutil.rmtree(self.root)
                _ = shutil.copytree(self.seed, self.root)
                notes: Notes = [self.note("codex1.md", "active", "0")]
                output = io.StringIO()

                def fail_start(arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                    del options
                    if isinstance(failure, OSError):
                        raise failure
                    return subprocess.CompletedProcess(arguments, failure, "", "")

                with redirect_stdout(output), mock.patch("scripts.whoami.quota_alert.subprocess.run", side_effect=fail_start) as start:
                    log = self.block(notes, self.now)
                    _ = self.block(notes, self.now + timedelta(minutes=1))
                self.assertEqual(output.getvalue().splitlines(), [f"quota-alert: no-worker mode broadcast failed: {detail}",
                                                                  f"quota-alert: no-worker mode FYI to morty failed: {detail}",
                                                                  f"quota-alert: no-worker mode FYI to dwight failed: {detail}",
                                                                  f"quota-alert: Codex worker stop failed: {detail}"])
                self.assertEqual(start.call_count, 4)
                self.assertIn("quota status codex1: Codex refused work on codex1. No credit balance is reported for codex1. "
                              + "New work moved to Claude, the other coding assistant.", log)
                self.assertEqual(self.assignments()["direct"], "claude")
                with quota_alert.state_file() as state:
                    self.assertTrue(state.get("no_worker_mode", False))

    def test_explicit_refusal_time_is_recorded_without_replacing_it_with_pass_time(self) -> None:
        notes = [self.note("codex1.md", "active", "0")]
        readings = self.alert_readings(notes, self.now)
        identity = readings.selected_account
        assert isinstance(identity, agent_accounts.KnownCodexAccount)
        earlier = self.now - timedelta(minutes=1)
        _ = quota_alert.blocked(notes, identity, self.now, selection=readings,
            refused_at=quota_alert.RefusedAt(earlier), window=refusals.KnownWindow("weekly"))
        self.assertEqual(refusals.load()[refusals.key("codex", identity.login)].at, earlier)

    def test_unknown_refusal_time_uses_pass_time_and_ignores_inherited_handoff_environment(self) -> None:
        notes = [self.note("codex1.md", "active", "0")]
        readings = self.alert_readings(notes, self.now)
        identity = readings.selected_account
        assert isinstance(identity, agent_accounts.KnownCodexAccount)
        with mock.patch.dict(os.environ, {"ACCOUNT_REFUSAL_AT": (self.now - timedelta(days=1)).isoformat()}):
            _ = quota_alert.blocked(notes, identity, self.now, selection=readings,
                refused_at=quota_alert.RefusalTimeUnknown(), window=refusals.KnownWindow("weekly"))
        self.assertEqual(refusals.load()[refusals.key("codex", identity.login)].at, self.now)

    def test_codex_reaching_the_threshold_switches_nothing_and_only_reminds_the_phone(self) -> None:
        log = self.alert([self.note("codex1.md", "active", "1")], self.now)
        self.assertEqual([line for line in log if "switch" in line], [])
        self.assertEqual(self.assignments(),
                         {"direct": "codex", "cli": "claude", "design_roles": "codex"})
        self.assertEqual(self.sent, [])
        self.assertEqual([push.id for push in self.noted], ["quota.codex_next_move"])
        self.assertIsNone(quota_alert.notice(lambda: "natedev"))

    def test_failed_refusal_push_retries_on_the_next_refusal_then_stops(self) -> None:
        _ = write_registry(conf.path("models"), {"direct.claude": {"impl": "opus:ultra"}}, base_text=REGISTRY)
        notes: Notes = [self.note("codex1.md", "active", "0")]
        _ = self.alert(notes, self.now)
        self.pushed.clear()
        self.push_errors.append(quota_alert.PushFailed("phone offline"))
        first = self.block(notes, self.now + timedelta(minutes=1))
        self.assertIn("quota refusal codex1 -> user: not delivered: phone offline", first)
        second = self.block(notes, self.now + timedelta(minutes=2))
        self.assertIn("quota refusal codex1 -> user: sent", second)
        third = self.block(notes, self.now + timedelta(minutes=3))
        self.assertFalse(any(line.endswith("-> user: sent") for line in third))
        self.assertEqual(len(self.pushed), 2)

    def test_unmarked_refusal_relays_even_when_the_phone_push_fails(self) -> None:
        _ = write_registry(conf.path("models"), {"direct.claude": {"impl": "opus:ultra"}}, base_text=REGISTRY)
        notes: Notes = [self.note("codex1.md", "active", "0")]
        _ = self.alert(notes, self.now)
        self.pushed.clear()
        self.sent.clear()
        recipient = "session:fixture-director"
        for index, worker in enumerate(("live-worker", support.manual_role_name("worker")), start=1):
            with self.subTest(worker=worker), mock.patch.dict(os.environ, {"QUOTA_TEST_ROLE": ""}):
                at = self.now + timedelta(minutes=index)
                readings = self.alert_readings(notes, at)
                owner = readings.selected_account
                assert isinstance(owner, agent_accounts.KnownCodexAccount)
                self.push_errors.append(quota_alert.PushFailed("phone offline"))
                result = quota_alert.blocked(notes, owner, at, selection=readings,
                    stopped=quota_alert.StoppedWorker("fixture-director", worker))
                self.assertIn("quota refusal codex1 -> user: not delivered: phone offline", result.lines)
                self.assertEqual(result.lines[0], f"quota relay {worker} -> fixture-director: sent")
                self.assertEqual(len(self.sent), index)
                address, relay = self.sent[-1]
                self.assertEqual(address, recipient)
                self.assertTrue(relay.startswith(f"Codex refused worker {worker} for quota."))
                self.assertTrue(relay.endswith("Do not rerun its assign command."))
                self.assertIn("Moving those jobs to Claude", self.pushed[-1][1])
        self.assertEqual(len(self.pushed), 2)

    def test_a_row_pinned_to_codex_starts_no_switch_and_writes_no_route(self) -> None:
        pinned = "\n\n".join(block for block in REGISTRY.split("\n\n") if not block.startswith("[design_roles.claude]"))
        _ = write_registry(conf.path("models"), {"assignments": {"direct": "claude"}}, base_text=pinned)
        notes: Notes = [self.note("codex1.md", "active", "0")]
        with (mock.patch.object(role_map, "write_role_map") as route,
              mock.patch.object(quota_alert, "edit_registry") as edit):
            log = self.block(notes, self.now)
        self.assertIn("switch to claude for codex1: nothing was on codex", log)
        route.assert_not_called()
        edit.assert_not_called()
        self.assertEqual(quota_alert.registry_assignments()["design_roles"], "codex")

    def test_a_refused_switch_still_alerts_and_says_why(self) -> None:
        registry = conf.path("models")
        _ = write_registry(registry, {"direct.claude": {"impl": "opus:ultra"}}, base_text=REGISTRY)
        notes: Notes = [self.note("codex1.md", "active", "0")]
        _ = self.alert(notes, self.now)
        self.credits.discard("codex1")
        self.pushed.clear()
        log = self.block(notes, self.now)
        self.assertTrue(any(line.startswith("switch to claude for codex1 failed: ERROR: [direct.impl] effort 'ultra'") for line in log))
        self.assertIn("quota refusal codex1 -> user: sent", log)
        self.assertEqual(self.pushed[0][0::2], ("Codex work stopped for lack of usage", quota_alert.Ask("decision", REFUSAL_ACTION)))
        self.assertIn("Moving those jobs to Claude", self.pushed[0][1])
        second = self.block(notes, self.now)
        self.assertFalse(any(line.startswith("quota push") for line in second))
        self.assertEqual(len(self.pushed), 1)
        self.assertEqual(self.assignments()["direct"], "codex")
        self.sent.clear()
        _ = self.alert(notes, self.now + timedelta(minutes=30))
        self.assertEqual(self.sent, [])
        with quota_alert.state_file() as state:
            failed = state.get("refusal_notices", {})[str(self.root / ".codex")].get("switch_failed")
        self.assertIsInstance(failed, str)
        # A registry fixed mid-episode is not switched by the next run.
        _ = write_registry(registry, base_text=REGISTRY)
        _ = self.alert(notes, self.now + timedelta(minutes=60))
        self.assertEqual(self.assignments()["direct"], "codex")
        _ = self.alert([self.note("codex1.md", "active", "100")], self.now + timedelta(minutes=61))
        self.assertEqual(len(self.broadcasts), 2)
        self.assertIn("Use workers again.", self.broadcasts[1][3])
        with quota_alert.state_file() as state:
            self.assertFalse(state.get("no_worker_mode", False))


class RefusalOwnershipTests(support.CodexZeroEpisodeFixture):
    def test_manual_refusal_reports_a_future_reset_after_the_old_reset(self) -> None:
        note = self.note(1, "off")
        selection = self.readings(self.now)
        source = selection.selected_account
        assert isinstance(source, agent_accounts.KnownCodexAccount)
        past = self.now - timedelta(minutes=5)
        future = self.now + timedelta(hours=2)
        reading = refusals.FreshReading(refusals.ReadingWindow(0, refusals.KnownReset(past), past),
                                        refusals.NoWindow(), "")
        with (mock.patch.dict(os.environ, {"QUOTA_TEST_ROLE": support.manual_role_name("unit")}),
              mock.patch.object(refusals, "stored_reading", return_value=reading),
              mock.patch.object(accounts, "pick", return_value=accounts.NoAccountWithRoom(accounts.EarliestReset(future), ()))):
            result = quota_alert.blocked([note], source, self.now, selection=selection, window=refusals.KnownWindow("weekly"))
        self.assertIsInstance(result, quota_alert.RefusalRecordedAndRouted)
        push, = self.zero_pushes()
        self.assertIn(quota_alert.reset_display(refusals.KnownReset(future)), push.body)
        self.assertNotIn(quota_alert.reset_display(refusals.KnownReset(past)), push.body)

    def test_manual_queued_move_relay_omits_expired_source_reset(self) -> None:
        note = self.note(1, "off")
        head = next_moves.add_next_move("workers", 1, "codex3")
        selection = self.readings(self.now)
        source = selection.selected_account
        assert isinstance(source, agent_accounts.KnownCodexAccount)
        past = self.now - timedelta(minutes=5)
        future = self.now + timedelta(hours=2)
        reading = refusals.FreshReading(refusals.ReadingWindow(0, refusals.KnownReset(past), past),
                                        refusals.NoWindow(), "")
        name = support.manual_role_name("worker")
        with (support.manual_quota_role(name),
              mock.patch.object(refusals, "stored_reading", return_value=reading),
              mock.patch.object(accounts, "pick", return_value=accounts.NoAccountWithRoom(accounts.EarliestReset(future), ()))):
            result = quota_alert.blocked([note], source, self.now, selection=selection,
                window=refusals.KnownWindow("weekly"), stopped=quota_alert.StoppedWorker("fixture-director", name))
        self.assertIsInstance(result, quota_alert.RefusalRecordedAndRouted)
        relay, = self.relayed_texts()
        self.assertIn(quota_alert.reset_display(refusals.KnownReset(future)), relay)
        self.assertNotIn(quota_alert.reset_display(refusals.KnownReset(past)), "\n".join([relay, *result.lines]))
        self.assertEqual(next_moves.read_next_moves(), (head,))
        self.swap.assert_not_called()

    def test_login_faults_and_other_homes_never_route_workers_or_announce_no_capacity(self) -> None:
        identities = (
            agent_accounts.UnknownCodexAccount(self.root / ".codex", "Codex (~/.codex): Not logged in"),
            agent_accounts.UnknownCodexAccount(self.root / ".codex1", "Not logged in"),
            agent_accounts.KnownCodexAccount(self.root / ".codex", "account2@example.invalid", "codex2"),
            agent_accounts.KnownCodexAccount(self.root / ".codex", "account1@example.invalid", "codex1"),
        )
        before = quota_alert.registry_assignments()
        with mock.patch.object(socket, "gethostname", return_value=role_map.ROLE_MAP_HOST):
            for left, balance in ((96, "2544"), (0, "2544"), (0, "0")):
                for identity in identities:
                    with self.subTest(left=left, balance=balance, identity=identity):
                        readings = self.readings(self.now, left=left, balance=balance)
                        with mock.patch.object(quota_alert, "switch_to_claude") as switch:
                            _ = quota_alert.blocked([self.note(1)], identity, self.now, selection=readings,
                                                    window=refusals.KnownWindow("weekly"))
                        switch.assert_not_called()
                        self.assertEqual(quota_alert.registry_assignments(), before)
                        self.assertEqual((self.broadcasts, self.broadcasts.stops, self.broadcasts.fyi), ([], [], []))
                        self.swap.assert_not_called()
                        self.phone.assert_not_called()
                        self.relay.assert_not_called()
                        with quota_alert.state_file() as state:
                            self.assertFalse(state.get("no_worker_mode", False))
                            self.assertIsInstance(state["fallback"], quota_alert.NoCodexQuotaFallback)


if __name__ == "__main__":
    _ = unittest.main()
