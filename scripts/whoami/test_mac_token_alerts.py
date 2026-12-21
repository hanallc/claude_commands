"""Check reminders for configured token end dates."""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import timedelta
from io import StringIO
import json
import os
import subprocess
from typing import cast, override
from unittest.mock import patch

from scripts.lib import conf
from scripts.lib.user_zone import user_zone
from scripts.notify import push_texts, silence
from scripts.whoami import quota_alert, quota_alert_test_support as support

setUpModule = support.setUpModule


class TokenAlertTests(support.SeededQuotaReminderFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify")})))
        with conf.path("showrunners").open("a", encoding="utf-8") as settings:
            _ = settings.write("token_expiry.lead_days=30 7\n")

    def set_end_date(self, days: int) -> None:
        end = (self.now + timedelta(days=days)).astimezone(user_zone()).date()
        self.set_configured_token_dates(f"token_expiry.hana_linux_runners.ends={end}\n")

    def set_configured_token_dates(self, dates: str) -> None:
        config = conf.path("showrunners")
        lines = config.read_text(encoding="utf-8").splitlines(keepends=True)
        other_settings = "".join(line for line in lines
                                 if not (line.startswith("token_expiry.") and ".ends=" in line))
        _ = config.write_text(other_settings + dates, encoding="utf-8")

    def test_first_observation_inside_seven_days_uses_only_the_current_window(self) -> None:
        self.set_end_date(5)
        _ = self.alert([], self.now)
        _ = self.alert([], self.now + timedelta(days=1))
        self.assertEqual([push.id for push in self.noted], ["quota.token_expiry"])

    def test_config_tokens_each_send_once_per_window(self) -> None:
        end = self.now + timedelta(days=30)
        end_date = end.astimezone(user_zone()).date().isoformat()
        self.set_configured_token_dates(f"token_expiry.hana_linux_runners.ends={end_date}\n"
                                        + f"token_expiry.hana_macos_runner_query.ends={end_date}\n")
        for days, count in ((0, 2), (1, 2), (23, 4), (24, 4), (31, 4)):
            _ = self.alert([], self.now + timedelta(days=days))
            self.assertEqual(len(self.noted), count)
        expected = [{"token": name, "date": end_date}
                    for name in ("hana-linux-runners", "hana-macos-runner-query")] * 2
        self.assertEqual([push.values for push in self.noted], expected)
        self.assertEqual([push.id for push in self.noted], ["quota.token_expiry"] * 4)

    def test_invalid_and_missing_dates_report_one_anomaly_and_keep_other_alerts(self) -> None:
        end_date = (self.now + timedelta(days=7)).astimezone(user_zone()).date().isoformat()
        self.set_configured_token_dates("token_expiry.hana_linux_runners.ends=2027-11-31\n"
                                        + f"token_expiry.fixture_runner.ends={end_date}\n")
        log = self.alert([], self.now)
        anomalies = [line for line in log if "anomaly: token end dates unavailable" in line]
        self.assertEqual(anomalies, [
            "quota-alert: anomaly: token end dates unavailable: token_expiry.hana_linux_runners.ends, "
            + "token_expiry.hana_macos_runner_query.ends",
        ])
        self.assertEqual([push.values for push in self.noted], [{"token": "fixture-runner", "date": end_date}])

    def test_saved_delivery_survives_a_write_with_older_state_fields(self) -> None:
        self.set_end_date(30)
        day = (self.now + timedelta(days=30)).astimezone(user_zone()).date().isoformat()
        delivered = {"event": day, "attempted_at": self.now.isoformat(), "delivered": True}
        slot = "token_expiry.hana_linux_runners.ends/30"
        _ = quota_alert.STATE.write_text(json.dumps({
            "mac_token_alerts": {"quota.mac_token_expiry/7": delivered},
            "mac_token_login_claim": {"made": day, "failure": day},
            "token_expiry_alerts": {"mac_fallback/7": delivered, slot: delivered},
        }))
        _ = self.alert([], self.now)
        self.assertEqual(self.noted, [])
        _ = self.alert([], self.now + timedelta(days=23))
        self.assertEqual([push.id for push in self.noted], ["quota.token_expiry"])
        saved = cast(dict[str, object], json.loads(quota_alert.STATE.read_text()))
        attempts = cast(dict[str, object], saved["token_expiry_alerts"])
        self.assertEqual(set(attempts), {slot, "token_expiry.hana_linux_runners.ends/7"})
        self.assertEqual(attempts[slot], delivered)
        self.assertNotIn("mac_token_login_claim", saved)
        self.assertNotIn("mac_token_alerts", saved)

    def test_interrupted_attempt_retries_at_24_hours_and_confirms_once(self) -> None:
        self.set_end_date(20)
        with patch.object(quota_alert, "tell_user", side_effect=InterruptedError("fixture interruption")):
            with self.assertRaises(InterruptedError):
                _ = self.alert([], self.now)
        _ = self.alert([], self.now + timedelta(hours=23, minutes=59))
        self.assertEqual(self.noted, [])
        for hours in (24, 48):
            at = self.now + timedelta(hours=hours)
            _ = self.alert([], at)
        self.assertEqual([push.id for push in self.noted], ["quota.token_expiry"])

    def test_clear_failure_allows_retry_in_the_next_pass(self) -> None:
        self.set_end_date(20)
        self.push_errors.append(quota_alert.PushFailed("fixture refusal"))
        _ = self.alert([], self.now)
        _ = self.alert([], self.now + timedelta(minutes=2))
        _ = self.alert([], self.now + timedelta(minutes=4))
        self.assertEqual([push.id for push in self.noted], ["quota.token_expiry"] * 2)

    def test_phone_sender_marks_expiry_alert_timeout_unconfirmed(self) -> None:
        push = push_texts.render("quota.token_expiry", token="hana-linux-runners", date="2027-10-01")
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("send", 1)):
            delivery = support.REAL_TELL_USER(push)
        self.assertIsInstance(delivery, quota_alert.PushUnconfirmed)

    def test_silence_saves_no_attempt_and_next_pass_uses_current_window(self) -> None:
        self.set_end_date(30)
        with redirect_stdout(StringIO()):
            self.assertEqual(silence.on(None, lambda _argv: 0), 0)
            _ = self.alert([], self.now)
            self.assertEqual(self.noted, [])
            self.assertEqual(silence.read_kept(), [])
            with quota_alert.state_file() as state:
                self.assertEqual(state.get("token_expiry_alerts", {}), {})
            self.assertEqual(silence.off(lambda _argv: 0), 0)
        at = self.now + timedelta(days=23)
        _ = self.alert([], at)
        self.assertEqual([push.id for push in self.noted], ["quota.token_expiry"])
        with quota_alert.state_file() as state:
            self.assertEqual(set(state.get("token_expiry_alerts", {})), {"token_expiry.hana_linux_runners.ends/7"})
