"""Check List delivery through the sender and the page."""
from __future__ import annotations

import io
import json
import os
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import cast
from unittest.mock import Mock, patch
from uuid import uuid4

from scripts.lib import conf
from scripts.message import review_hold, send, test_send_batches
from scripts.message.send_test_support import write_send_config
from scripts.production import list_records, staff, the_list, unrouted_alert
from scripts.production.staff_test_support import duty_holder_fixture
from scripts.review_links import change_page, list_page
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture, setUpModule as setUpModule


class NoticeStates(ReviewLinksServerFixture):
    def test_notice_states(self) -> None:
        """A and A3 have no queue or current receipt. The stop limit precedes the deadline.
        C and D have no drain or transport failure before release or resume.
        E has no open notice, send, drain, failure, stop, deadline or retry button.
        """
        morty, _ = self.list_keeper_item("List owner")
        config = {key: os.environ[key] for key in ("CONF_DIR", "REVIEW_LINKS_ROOT", "CHANGE_REVIEW_DIR")}
        fixture = test_send_batches.SendTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        _ = cast(object, self.enterContext(patch.dict(os.environ, config)))
        _ = write_send_config(conf.path("send"), "delivery_copy_limit=3\nproducer_batch_minutes=15\nsession_batch_minutes=15")
        _ = self.enterContext(patch.object(review_hold, "request_kept_delivery", return_value=True))
        _ = self.enterContext(patch.object(review_hold, "start_kept_delivery"))
        reader = duty_holder_fixture(staff.Duty.MESSAGE_OWNER_NOTICES)
        fixture.staff_rows.clear()
        fixture.staff_rows["id-1"] = reader
        fixture.staff_rows[morty.id] = morty
        parent = replace(morty, id=staff.StaffId(str(uuid4())), kind="showrunner", name="parent",
                         current_session=staff.StaffId("parent"))
        fixture.session(parent.current_session, parent.name)
        fixture.staff_rows["parent"] = parent
        for place in ("C", "D", "B", "A", "B3"):
            with (self.subTest(place=place), patch.dict(os.environ, SHOWRUNNER_STATE_DIR=str(fixture.root / place))):
                owner = replace(morty, id=staff.StaffId(str(uuid4())), name="owner" + place,
                                current_session=staff.StaffId("recipient" if place == "D" else "session-" + place))
                if place not in ("C", "B3"):
                    owner = replace(owner, kind="unit", unit_type=staff.UnitDetails("direct"), parent=staff.ReportsTo(parent.id))
                if place == "B3":
                    owner = replace(owner, kind="showrunner")
                if place == "D":
                    fixture.session(owner.current_session, owner.name)
                    owner = replace(owner, paused=staff.Paused("2026-11-29T21:59:00-05:00", "operator", "maintenance"))
                fixture.staff_rows[owner.current_session] = owner
                fixture.relayed.clear()
                self.walk(fixture, place, morty, owner, reader)

    def walk(self, fixture: test_send_batches.SendTests, place: str, keeper: staff.StaffRow, owner: staff.StaffRow,
             reader: staff.StaffRow) -> None:
        item = the_list.add(keeper.id, "Check the notice", owner=owner.id, source="nate", changes={})
        request = uuid4().hex
        words = "Check the total and include every word after the first ten. Final word " + place
        _ = the_list.save_feedback(keeper.id, item.id, list_records.PageFeedback(request, words, recipient=owner.id))
        at = datetime.now(timezone.utc)
        group = review_hold.BatchRecipientKey(owner.id)
        source = list_records.folder(keeper.id) / f"{item.id}.md"
        key = change_page.review_delivery_key(source, item.id, request)
        address = "session:" + owner.current_session
        responses: list[str] = []
        stop = place == "A"

        refuse = place == "B"

        def bridge(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if stop and key in command:
                raise subprocess.TimeoutExpired(command, 55)
            if refuse and key in command:
                command = [*command, "--unknown-option"]
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                try:
                    code = send.main(command[2:])
                except SystemExit as error:
                    self.assertEqual(error.code, 2)
                    code = 2
            responses.append(output.getvalue() + errors.getvalue())
            return subprocess.CompletedProcess(command, code, output.getvalue(), errors.getvalue())

        def check(missing: bool, copies: int, alerts: int) -> None:
            self.assertEqual(f"Not sent to {owner.name}." in list_page.render(self.root).decode(), missing, responses)
            self.assertEqual(send.review_copies(key, owner.id), copies)
            self.assertEqual(len(fixture.relayed), alerts, responses)

        with (patch.object(unrouted_alert, "subprocess", Mock(run=bridge, TimeoutExpired=subprocess.TimeoutExpired)),
              patch.object(send, "now", return_value=at) as clock,
              patch.object(review_hold, "time", side_effect=lambda: send.now().timestamp())):
            if place == "B3":
                with fixture.unconfirmed_review(owner.current_session) as (_, tick):
                    fixture.staff_rows[owner.current_session] = owner
                    self.server.resend_list_words()
                    check(False, 1, 1)
                    for count in (2, 3):
                        tick.return_value = send.now() + timedelta(minutes=1)
                        _ = send.deliver_kept(staff.StaffId(address))
                        self.server.resend_list_words()
                        check(count == 3, count if count < 3 else 0, count)
                    self.assertTrue(send.read_key_states()[key].get("missed_reviews", {})[owner.id].get("copies_exhausted"))
                    notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
                    self.assertIn(words, notice["text"])
                    self.assertIn("Possibly delivered", notice["text"])
                    logs = [cast(dict[str, str], json.loads(line)) for line in (fixture.root / "log.jsonl").read_text().splitlines()]
                    self.assertEqual([r["outcome"] for r in logs if r["key"] == key and r.get("kept_event") == "handoff"], ["kept"])
                    proof = fixture.relayed[-1].delivery_id
                    assert proof
                    path = send.STATE / "postmaster/results" / (proof + ".json")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    _ = path.write_text(json.dumps({"id": proof, "outcome": "delivered", "sha256": "a" * 64,
                        "detail": "Delivered.", "claimed_ms": 1, "finished_ms": 2, "session_id": owner.current_session}))
                    self.server.resend_list_words()
                    check(False, 0, 3)
                return
            if place == "C":
                self.assertEqual(send.main(["--here", "--to", address, "--from", "fixture", "--text", "Earlier."]), 0)
            self.server.resend_list_words()
            check(place in ("A", "D", "B"), 0, int(refuse))
            if refuse:
                self.assertIn("List feedback needs attention", fixture.relayed[0].text)
                refuse = False
                self.server.resend_list_words()
                check(True, 0, 1)
            if place == "A":
                for count in (2, 3, 4):
                    self.server.resend_list_words()
                    check(True, 0, int(count >= 3))
                stop = False
                for _ in range(2):
                    self.server.resend_list_words()
                check(True, 0, 1)
            clock.return_value = at + timedelta(minutes=31)
            if place == "C":
                self.assertTrue(group.state_path.exists(), responses)
                send.report_overdue_messages(group)
                send.report_overdue_messages(group)
                notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
                self.assertIn(words, notice["text"])
                self.assertIn("Not delivered yet", notice["text"])
                self.assertIn(words, send.pending(send.staff_queue_key(reader.id)))
            elif place in ("A", "B"):
                member = send.kept_member(staff.StaffId(address))
                _ = send.check_kept_notices(member)
                _ = send.check_kept_notices(member)
                alert = fixture.relayed[-1]
                self.assertEqual(alert.to, fixture.relayed[0].to)
                self.assertIn(words, alert.text)
                self.assertIn("Not delivered yet", alert.text)
            self.server.resend_list_words()
            check(True, 0, {"A": 2, "B": 2}.get(place, 0))
            logs = [cast(dict[str, str], json.loads(line)) for line in (fixture.root / "log.jsonl").read_text().splitlines()]
            self.assertIn("queued" if place in ("A", "B") else "kept", [row["outcome"] for row in logs if row["key"] == key])
            if place == "D":
                self.assertEqual(send.send(fixture.resume_recipient(owner)).outcome, "sent")
                self.assertIn(words, fixture.continuation_file().read_text())
                fixture.staff_rows[owner.current_session] = replace(owner, paused=staff.Active())
            elif place in ("A", "B"):
                fixture.session(owner.current_session, owner.name)
                fixture.staff_rows[owner.current_session] = owner
                self.assertEqual(send.deliver_kept(staff.StaffId(address)), 0)
                self.assertIn(words, fixture.relayed[-1].text)
            else:
                return
            with self.subTest(place="E", after=place):
                total = len(fixture.relayed)
                self.server.resend_list_words()
                check(False, 0, total)
                self.server.resend_list_words()
                check(False, 0, total)
