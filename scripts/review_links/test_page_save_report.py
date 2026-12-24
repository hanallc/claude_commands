"""The page save report sends a failed console page save to the save-faults duty (List 587)."""
from __future__ import annotations

import unittest
from typing import override
from unittest.mock import patch
from urllib.parse import urlencode

from scripts.review_links import (
    accounts_page, alerts_page, change_browser, for_you_page, images, list_page, new_item_dialog, page_frame,
    pause_actions, review_page, review_save_bug, serve, settings_page, settings_zone,
)
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture

ATTEMPT = "0123456789abcdef0123456789abcdef"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def report(page: str = "Settings", outcome: str = "failed", reason: str = "Not saved: HTTP 503",
           attempt: str = ATTEMPT) -> bytes:
    return urlencode({"page": page, "outcome": outcome, "reason": reason, "attempt": attempt}).encode()


class PageSaveReportTests(ReviewLinksServerFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))

    def report_post(self, body: bytes, headers: dict[str, str] | None = None) -> tuple[int, dict[str, object]]:
        status, _, reply = self.held_http("POST", page_frame.PAGE_SAVE_REPORT_PATH, body, headers={**FORM, **(headers or {})})
        return status, reply

    def test_stored_calls_have_no_failure_banner_or_report_queue(self) -> None:
        for script in (page_frame.PAGE_SAVE_SCRIPT, page_frame.HELD_SEND_SCRIPT, page_frame.SAVE_TIMEOUT_SCRIPT,
                       list_page.SCRIPT, list_page.WORK_SCRIPT, review_page.SCRIPT, review_page.REVIEW_CARD_SCRIPT,
                       change_browser.SCRIPT, for_you_page.STOPS_SCRIPT, new_item_dialog.SCRIPT, images.SCRIPT,
                       settings_page.SCRIPT, settings_page.THEME_SCRIPT, settings_zone.SCRIPT, settings_page.SETTING_REQUEST,
                       settings_page.STUDIO_CLOSED_SCRIPT, alerts_page.SCRIPT, accounts_page.SCRIPT, pause_actions.SCRIPT):
            for text in ("Not saved", "No answer in ", "console-page-save-reports"):
                # The row of a scheduled account move has this text one time. The repair of List 6217 removes this permit.
                expected = int(script is accounts_page.SCRIPT and text == "Not saved")
                self.assertEqual(script.count(text), expected, text)

    def test_a_failed_save_goes_to_the_save_faults_duty_and_returns_the_notice(self) -> None:
        notice: review_save_bug.SaveNotice = {"save_fault": "Save failed at 08:00; sent to receiver", "alert_pending": False}
        for page in ("Images", "Settings", "Accounts", "Alerts"):
            with self.subTest(page=page), patch.object(review_save_bug, "save_failed", return_value=notice) as failed:
                self.assertEqual(self.report_post(report(page)), (200, dict(notice)))
                failed.assert_called_once_with(review_save_bug.SavePage(page), "", "Not saved: HTTP 503", ATTEMPT)

    def test_a_later_good_save_clears_the_fault(self) -> None:
        with patch.object(review_save_bug, "save_succeeded") as succeeded:
            self.assertEqual(self.report_post(report("Alerts", "saved", "")), (200, {}))
        succeeded.assert_called_once_with(review_save_bug.SavePage.ALERTS)

    def test_a_bad_report_is_refused_and_sends_nothing(self) -> None:
        cases = {"card page": report("Review"), "unknown page": report("Nowhere"), "bad attempt": report(attempt="x"),
                 "no reason": report(reason=" "), "bad outcome": report(outcome="lost"),
                 "extra field": report() + b"&card=C1"}
        with patch.object(review_save_bug, "save_failed") as failed, patch.object(review_save_bug, "save_succeeded") as succeeded:
            for name, body in cases.items():
                with self.subTest(name):
                    self.assertEqual(self.report_post(body)[0], 400)
            self.assertEqual(self.report_post(report(), {"Origin": "http://elsewhere.example"})[0], 403)
        failed.assert_not_called()
        succeeded.assert_not_called()

    def test_a_record_fault_answers_503(self) -> None:
        with patch.object(review_save_bug, "save_failed", side_effect=OSError("disk full")):
            self.assertEqual(self.report_post(report())[0], 503)


if __name__ == "__main__":
    _ = unittest.main()
