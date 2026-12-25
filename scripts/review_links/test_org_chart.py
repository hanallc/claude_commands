"""Test the org chart view of the Studio: the places, the counts, the render and the queue actions (List 1103)."""
from __future__ import annotations

import io
import json
import re
import threading
from collections import Counter
from collections.abc import Buffer
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from http.client import HTTPConnection
from pathlib import Path
from typing import IO, cast, override
from unittest.mock import patch
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import behavior_request, list_records
from scripts.production import list_destination, list_exchange, list_settings, queue_order, repeat_rule, staff, the_list, workflow
from scripts.review_links import (
    change_page, console, form_nonce, list_page, org_chart, pause_actions, review_actions, staff_names, serve, studio_cache,
)
from scripts.review_links.server_test_support import started_review_server
from scripts.review_links.list_page_test_support import DWIGHT, MORTY, NOW, OTHER, OWNER, ListPageFixture
from scripts.review_links.setting_controls_test_support import assert_shared_switches


def unit(identity: str, name: str, parent: staff.StaffId = OWNER.id) -> staff.StaffRow:
    return staff.StaffRow(staff.StaffId(identity), "unit", name, staff.ReportsTo(parent), current_session=staff.StaffId(identity),
                          unit_type=staff.UnitDetails("direct"))


ALPHA = unit("7a1f0b52-0c51-4e0e-9d3a-6c7f1c2a0001", "alpha")
BETA = unit("7a1f0b52-0c51-4e0e-9d3a-6c7f1c2a0002", "beta")
DELTA = unit("7a1f0b52-0c51-4e0e-9d3a-6c7f1c2a0003", "delta")
GAMMA = unit("7a1f0b52-0c51-4e0e-9d3a-6c7f1c2a0004", "gamma")
WRAPPED = staff.StaffRow(staff.StaffId("7a1f0b52-0c51-4e0e-9d3a-6c7f1c2a0006"), "showrunner", "old", staff.StaffRoot(),
                         current_session=staff.StaffId("7a1f0b52-0c51-4e0e-9d3a-6c7f1c2a0006"),
                         doc=staff.WrappedDoc("natedev", Path("/tmp/old-production.md")))
SOLO = unit("7a1f0b52-0c51-4e0e-9d3a-6c7f1c2a0005", "solo", WRAPPED.id)
MEMBERS = staff.StaffSnapshot((MORTY, DWIGHT, OWNER, OTHER, WRAPPED, ALPHA, BETA, DELTA, GAMMA, SOLO))
# sdlc reports to morty, and so do its units; beta reports to dwight. builds has no producer.
# solo has no producer, and its showrunner is wrapped.
MAP = f"{OWNER.id} = {MORTY.id}\n{BETA.id} = {DWIGHT.id}\n"


def shape(columns: tuple[org_chart.Column, ...]) -> list[tuple[str, list[tuple[str, int, list[tuple[str, int]]]]]]:
    """Name each column, then each team with its count, then the units with their counts."""
    return [(column.head.value if isinstance(column.head, org_chart.NoProducer) else column.head.row.name,
             [(team.lead.row.name, team.lead.count, [(person.row.name, person.count) for person in team.units])
              for team in column.teams]) for column in columns]


class OrgChartTests(ListPageFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        config = self.root / "config"
        _ = (config / "producer_map.conf").write_text(MAP)
        _ = write_config_fixture(config / "review_links.conf", f"studio_avatar_root={self.root / 'avatars'}\n")
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [row.to_json() for row in MEMBERS.rows]}))

    def item(self, title: str, owner: staff.StaffRow, state: list_records.ItemState = list_records.ItemState.NEW, *,
             dated: bool = True) -> list_records.ListItem:
        eta: list_records.EtaRange | list_records.EtaStatus = (
            list_records.EtaRange(NOW + timedelta(hours=1), NOW + timedelta(hours=2)) if dated else list_records.EtaStatus.NOT_ASKED)
        return the_list.add(MORTY.id, title, owner=owner.id, source="nate", changes={
            "state": state, "next_step": "Read the page.", "latest_status": "Not started.",
            "done_when": "The checks pass.", "eta": eta})

    def queue_body(self, item: list_records.ListItem, action: str, words: str = "", *,
                   keeper: staff.StaffId = MORTY.id) -> str:
        reviews = self.root / "reviews"
        current = list_records.load(keeper, item.id)
        request, token = list_page.signed_item_request(list_page.ListRecord(keeper, current), list_page.form_secret(reviews))
        return urlencode(dict(keeper=keeper, id=item.id, request=request, token=token,
                              action=action, words=words, until=""))

    def post(self, item: list_records.ListItem, action: str, words: str = "", *,
             keeper: staff.StaffId = MORTY.id) -> object:
        return org_chart.save(self.root / "reviews", self.queue_body(item, action, words, keeper=keeper))

    def rows(self, owner: staff.StaffRow) -> list[tuple[str, str, int | None]]:
        markup = org_chart.fragment(self.root / "reviews", owner.id)
        rows: list[tuple[str, str, int | None]] = []
        for part in re.finditer(r'data-org-part="(\w+)"(.*?)</section>', markup, re.DOTALL):
            for row in re.finditer(r'data-org-row="(L\d+)"(.*?)</li>', part[2], re.DOTALL):
                place = re.search(r'class="org-place">(\d+)</span>', row[2])
                rows.append((row[1], part[1], int(place[1]) if place else None))
        return rows

    def test_chart_places_each_person_under_the_producer_of_the_map(self) -> None:
        counts: dict[str, int] = {ALPHA.id: 1, BETA.id: 2, DELTA.id: 3, OWNER.id: 4, SOLO.id: 1}
        owners: set[str] = {ALPHA.id, BETA.id, DELTA.id, SOLO.id}
        self.assertEqual(shape(org_chart.chart(MEMBERS, counts, owners)), [
            # sdlc shows under each producer of its units, with only the units of that producer.
            ("dwight", [("sdlc", 4, [("beta", 2)])]),
            ("morty", [("sdlc", 4, [("delta", 3), ("alpha", 1)])]),
            # morty, Dec 1: a member with no producer shows in one last column.
            # A unit with no active showrunner stands at the showrunner level.
            ("No producer", [("solo", 1, []), ("builds", 0, [])]),
        ])

    def test_a_paused_showrunner_disables_its_children_in_both_producer_columns(self) -> None:
        paused = staff.Paused(NOW.isoformat(), "nate", "fixture")
        held_ids = {OWNER.id, ALPHA.id, BETA.id}
        record = replace(MEMBERS, rows=tuple(replace(row, paused=paused) if row.id in held_ids else row
                                            for row in MEMBERS.rows))
        columns = org_chart.chart(record, {}, {ALPHA.id, BETA.id, GAMMA.id})
        markup = org_chart.chart_html(columns, staff_names.StaffNames(record), "", self.root / "avatars")
        self.assertEqual(markup.count(f'data-staff-id="{OWNER.id}" data-paused'), 2)
        self.assertEqual(markup.count(f'aria-checked="false" aria-label="Run {OWNER.name}" data-pause-member'), 2)
        for child in (ALPHA, BETA):
            self.assertIn(f'data-staff-id="{child.id}" data-paused', markup)
            self.assertIn(f'aria-checked="false" aria-label="Run {child.name}" disabled data-pause-member="{child.id}"',
                          markup)
        self.assertIn(f'aria-checked="true" aria-label="Run {GAMMA.name}" data-pause-member="{GAMMA.id}"', markup)
        self.assertNotIn("<dialog", markup)

    def test_a_paused_producer_disables_only_its_part_of_a_split_tree(self) -> None:
        paused = staff.Paused(NOW.isoformat(), "nate", "fixture")
        record = replace(MEMBERS, rows=tuple(replace(row, paused=paused) if row.id in (MORTY.id, ALPHA.id) else row
                                            for row in MEMBERS.rows))
        columns = org_chart.chart(record, {}, {ALPHA.id, BETA.id})
        markup = org_chart.chart_html(columns, staff_names.StaffNames(record), "", self.root / "avatars")
        self.assertIn(f'aria-checked="false" aria-label="Run {ALPHA.name}" disabled data-pause-member="{ALPHA.id}"',
                      markup)
        self.assertIn(f'aria-checked="true" aria-label="Run {BETA.name}" data-pause-member="{BETA.id}"', markup)
        self.assertEqual(markup.count(f'aria-checked="true" aria-label="Run {OWNER.name}" data-pause-member'), 2)

    def test_pause_post_requires_the_operator_and_returns_the_command_id(self) -> None:
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(serve, "builds_operator", return_value=False) as operator,
              patch.object(pause_actions.PauseActions, "start", return_value="fixture-command") as start,
              started_review_server(("127.0.0.1", 0), self.root / "reviews") as server):
            address = ("127.0.0.1", server.server_port)
            server.verified_tailscale_address = address[0]
            serving = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            serving.start()
            try:
                def submit(origin: str, target: str = ALPHA.id) -> tuple[int, object]:
                    with closing(HTTPConnection(*address, timeout=10)) as connection:
                        connection.request("POST", pause_actions.PATH, json.dumps({"verb": "resume", "target": target}),
                                           {"Content-Type": "application/json", "Origin": origin})
                        reply = connection.getresponse()
                        return reply.status, cast(object, json.loads(reply.read()))

                origin = f"http://{address[0]}:{address[1]}"
                self.assertEqual(submit(origin)[0], 403)
                operator.return_value = True
                self.assertEqual(submit("http://fixture.invalid")[0], 403)
                self.assertEqual(submit(origin, "units")[0], 400)
                start.assert_not_called()
                self.assertEqual(submit(origin), (202, {"id": "fixture-command"}))
                start.assert_called_once_with(pause_actions.Request("resume", ALPHA.id))
            finally:
                server.shutdown()
                serving.join(10)

    def test_chart_shows_a_unit_only_when_it_owns_an_open_item(self) -> None:
        columns = org_chart.chart(MEMBERS, {}, {ALPHA.id})
        self.assertEqual(sorted(org_chart.people(columns)), sorted(
            str(row.id) for row in (MORTY, DWIGHT, OWNER, OTHER, ALPHA)))
        self.assertEqual(shape(columns)[-1], ("No producer", [("builds", 0, [])]))

    def test_chart_has_no_empty_no_producer_column(self) -> None:
        _ = (self.root / "config" / "producer_map.conf").write_text(MAP + f"{OTHER.id} = {DWIGHT.id}\n")
        self.assertEqual([name for name, _ in shape(org_chart.chart(MEMBERS, {}, ()))], ["dwight", "morty"])

    def test_chart_columns_follow_the_producer_tabs(self) -> None:
        # morty, Dec 1 17:45: the same order as the producer tabs of the List view, not the size of a column.
        renamed = replace(MORTY, name="Alice")
        members = staff.StaffSnapshot(tuple(renamed if row.id == MORTY.id else row for row in MEMBERS.rows))
        owners: set[str] = {ALPHA.id, BETA.id, DELTA.id}
        tabs = [chip.label_html for chip in list_page.staff_chips(members, (DWIGHT.id, MORTY.id), Counter())[1:]]
        self.assertEqual(tabs, ["Alice", "dwight"])
        self.assertEqual([name for name, _ in shape(org_chart.chart(members, {}, owners))], [*tabs, "No producer"])

    def test_chart_html_marks_the_open_person_and_zero_counts(self) -> None:
        counts: dict[str, int] = {ALPHA.id: 2}
        columns = org_chart.chart(MEMBERS, counts, {ALPHA.id})
        markup = org_chart.chart_html(columns, staff_names.StaffNames(MEMBERS), ALPHA.id, self.root / "avatars")
        self.assertRegex(markup, rf'class="org-node org-unit" data-org-person="{ALPHA.id}" aria-expanded="true"')
        self.assertRegex(markup, rf'data-org-person="{OWNER.id}" aria-expanded="false"')
        self.assertIn('<span class="org-count zero">0</span>', markup)
        self.assertIn('<span class="org-count">2</span>', markup)
        self.assertIn('<span class="org-name">No producer</span>', markup)
        # A producer with no picture shows its initial.
        self.assertIn('<span class="org-picture" aria-hidden="true">M</span>', markup)

    def test_queue_buttons_move_and_start_items(self) -> None:
        working = self.item("Fix the page", ALPHA, list_records.ItemState.WORKING)
        first, second, third = (self.item(title, ALPHA) for title in ("First", "Second", "Third"))
        for item, action in ((first, "queue-bottom"), (second, "queue-bottom"), (third, "queue-top")):
            self.assertIsInstance(self.post(item, action), change_page.NoMessageDelivery)
        self.assertEqual(self.rows(ALPHA), [(working.id, "Working", None), (third.id, "Queued", 1),
                                            (first.id, "Queued", 2), (second.id, "Queued", 3)])
        _ = self.post(second, "queue-move", third.id)
        _ = self.post(third, "queue-move", "")
        self.assertEqual([identity for identity, _, _ in self.rows(ALPHA)], [working.id, second.id, first.id, third.id])
        with self.assertRaisesRegex(list_records.ListError, "Move the item onto a row"):
            _ = self.post(first, "queue-move", "not an item")
        with self.assertRaisesRegex(list_records.ListError, "Use a button of the queue view"):
            _ = self.post(first, "queue-done")

    def test_free_drag_across_list_folders(self) -> None:
        for keeper in (MORTY.id, DWIGHT.id):
            list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
        queued = list_records.ItemState.QUEUED
        first = self.item("First", ALPHA, queued)
        second = self.item("Second", ALPHA, queued)
        _ = write_config_fixture(self.root / "config/console.conf", f"page.list.owner={DWIGHT.id}\n")
        third = the_list.add(DWIGHT.id, "Third", owner=ALPHA.id, source="nate", changes={"state": queued})
        for order, a, b, c in (((), first, second, third), ((third.id,), third, first, second)):
            for item, target, expected in (
                (a, b.id, (a, b, c)), (a, c.id, (b, a, c)), (a, "", (b, c, a)),
                (b, a.id, (b, a, c)), (b, c.id, (a, b, c)), (b, "", (a, c, b)),
                (c, a.id, (c, a, b)), (c, b.id, (a, c, b)), (c, "", (a, b, c)),
            ):
                with self.subTest(order=order, item=item.id, target=target):
                    with queue_order.locked(ALPHA.id):
                        queue_order.write(ALPHA.id, order)
                    _ = self.post(item, "queue-move", target, keeper=item.producer)
                    self.assertEqual(self.rows(ALPHA), [(row.id, "Queued", place)
                                                        for place, row in enumerate(expected, 1)])

    def test_a_closed_copy_does_not_hide_a_drag_target(self) -> None:
        for keeper in (MORTY.id, DWIGHT.id):
            list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
        target, item = (self.item(title, ALPHA, list_records.ItemState.QUEUED) for title in ("First", "Second"))
        copy = list_records.folder(DWIGHT.id) / f"{target.id}.md"
        copy.parent.mkdir(parents=True, exist_ok=True)
        _ = copy.write_bytes((list_records.folder(MORTY.id) / copy.name).read_bytes())
        _ = the_list.close(DWIGHT.id, target.id, "Moved.", source="nate")
        _ = self.post(item, "queue-move", target.id)
        self.assertEqual(queue_order.read(ALPHA.id), (item.id, target.id))

    def test_bottom_places_a_new_item_after_the_unsaved_queue_rows(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        fresh = self.item("Fresh", ALPHA)
        queued = self.item("Earlier work", ALPHA, list_records.ItemState.QUEUED)
        _ = self.post(fresh, "queue-bottom")
        self.assertEqual(self.rows(ALPHA), [(queued.id, "Queued", 1), (fresh.id, "Queued", 2)])

    def test_old_model_keeps_the_file_when_the_target_is_missing(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.OLD)
        item = self.item("First", ALPHA)
        _ = self.post(item, "queue-bottom")
        target = self.item("Second", ALPHA, list_records.ItemState.QUEUED)
        path = queue_order.path(ALPHA.id)
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError, f"^{target.id} is not in this queue$"):
            _ = self.post(item, "queue-move", target.id)
        self.assertEqual(path.read_bytes(), before)

    def test_a_repeated_move_keeps_the_later_queue_order(self) -> None:
        reviews = self.root / "reviews"
        for model in list_settings.Model:
            list_settings.write_model(list_records.folder(MORTY.id), model)
            target = self.item("Target", ALPHA)
            _ = self.post(target, "queue-bottom")
            for action, words, first in (("queue-top", "", True), ("queue-bottom", "", False),
                                         ("queue-move", target.id, True), ("queue-move", "", False)):
                with self.subTest(model=model, action=action, words=words):
                    item = self.item("Move me" if model is list_settings.Model.OLD else "Movable item", ALPHA)
                    if action == "queue-move":
                        _ = self.post(item, "queue-bottom" if first else "queue-top")
                    body = self.queue_body(item, action, words)
                    _ = org_chart.save(reviews, body)
                    moved = list_records.load(MORTY.id, item.id)
                    self.assertEqual([entry.what.action for entry in moved.log
                                      if isinstance(entry.what, list_records.PageRequest) and entry.what.action == action],
                                     [action])
                    _ = the_list.queue_item(MORTY.id, item.id, top=not first, source="nate")
                    later = self.rows(ALPHA)
                    _ = org_chart.save(reviews, body)
                    self.assertEqual(self.rows(ALPHA), later)
                    self.assertEqual(list_records.load(MORTY.id, item.id).log, moved.log)

    def test_a_repeated_start_completes_only_the_missing_feedback(self) -> None:
        reviews = self.root / "reviews"
        item = self.item("Resume the message", ALPHA, dated=False)
        body = self.queue_body(item, "queue-start")
        with patch.object(the_list, "save_feedback", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            _ = org_chart.save(reviews, body)
        started = list_records.load(MORTY.id, item.id)
        self.assertIs(started.state, list_records.ItemState.WORKING)
        self.assertFalse(the_list.feedback_requests(started))
        with patch.object(the_list, "start_item", side_effect=AssertionError("The item already started.")):
            delivery = org_chart.save(reviews, body)
            self.assertEqual(org_chart.save(reviews, body), delivery)
        assert isinstance(delivery, review_actions.ListFeedbackDelivery)
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.log[:-1], started.log)
        [feedback] = the_list.feedback_requests(saved).values()
        self.assertEqual((feedback.request, feedback.recipient), (delivery.request, ALPHA.id))

    def test_start_now_saves_and_sends_a_message_of_the_page(self) -> None:
        item = self.item("Start me", ALPHA)
        delivery = self.post(item, "queue-start")
        assert isinstance(delivery, review_actions.ListFeedbackDelivery)
        saved = list_records.load(MORTY.id, item.id)
        [notice] = the_list.feedback_requests(saved).values()

        def log() -> str:
            record = list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, item.id))
            markup = list_page.item_log(record, NOW, staff_names.StaffNames(MEMBERS), frozenset()).markup
            return re.sub(r"<[^>]+>", "", markup)

        with self.subTest(part="saved notice"):
            self.assertEqual((notice.action, notice.has_user_words), ("action-words", False),
                             "Start now saved its text as words of nate.")
        with self.subTest(part="unsent notice"):
            self.assertEqual(list(list_page.unconfirmed_list_words(saved)), [],
                             "The card offers a Retry of words that nate did not write.")
        with self.subTest(part="pending log"):
            self.assertIn("Start message for alphaStudio: nate started", log(), "The log shows the start message as feedback of nate.")
        the_list.deliver_feedback(MORTY.id, item.id, delivery.request, lambda _, feedback: replace(feedback, state="alerted"))
        with self.subTest(part="failed log"):
            self.assertIn("Start message could not reach alphaStudio: nate started", log(),
                          "The log shows the failed start message as feedback of nate.")
        with patch.object(change_page, "send_once", return_value=[]) as send:
            list_page.deliver(delivery)
        with self.subTest(part="sent message"):
            self.assertEqual([call.args[1:] for call in send.call_args_list],
                             [((ALPHA.id,), the_list.start_words(MORTY.id, saved))],
                             "The owner must get only the start message.")
        with self.subTest(part="sent log"):
            self.assertIn("Start message sent to alphaStudio: nate started", log(),
                          "The log shows the sent start message as feedback of nate.")
        sent = list_records.load(MORTY.id, item.id)
        with self.subTest(part="log entries"):
            self.assertEqual(sum(isinstance(entry.what, list_records.PageFeedback) for entry in sent.log), 1,
                             "The start message has more than one log entry.")
        with self.subTest(part="row note"):
            self.assertIsNone(the_list.delivered_tell(sent), "The row says that the owner has your words.")
        with self.subTest(part="behavior check"):
            path = list_records.folder(MORTY.id) / f"{item.id}.md"
            self.assertEqual(list(behavior_request.list_words(path, MORTY.id)), [],
                             "The behavior check reads the start text as words of nate.")

    def test_start_now_removes_the_needs_me_mark(self) -> None:
        item = self.item("Start me", ALPHA)
        _ = the_list.update(MORTY.id, item.id, {"marks": frozenset({list_records.ItemMark.NEEDS_ME}),
                                                "needs_me_sentence": "Start this item."}, source="morty")
        _ = self.post(item, "queue-start")
        saved = list_records.load(MORTY.id, item.id)
        self.assertNotIn(list_records.ItemMark.NEEDS_ME, saved.marks, "Start now kept the Needs me mark.")
        self.assertEqual([change for change in list_records.unread_changes(saved)
                          if change.source == list_records.PAGE_SOURCE and isinstance(change.what, list_records.FieldChange)
                          and "marks" in change.what.fields], [], "The removed Needs me mark counts as an unread update.")

    def test_start_now_with_no_date_asks_the_owner_for_a_time(self) -> None:
        undated = self.item("Start me", ALPHA, dated=False)
        delivery = self.post(undated, "queue-start")
        assert isinstance(delivery, review_actions.ListFeedbackDelivery)
        self.assertEqual((delivery.keeper, delivery.identity), (MORTY.id, undated.id))
        started = list_records.load(MORTY.id, undated.id)
        self.assertIs(started.state, list_records.ItemState.WORKING)
        self.assertIs(started.eta, list_records.EtaStatus.NO_ETA_YET)
        markup = org_chart.fragment(self.root / "reviews", ALPHA.id)
        self.assertIn('<span class="org-eta">No ETA yet</span>', markup)
        [feedback] = the_list.feedback_requests(started).values()
        self.assertEqual(feedback.recipient, ALPHA.id)
        self.assertEqual(feedback.words, f"Studio: nate started item {started.number} from your queue. No ETA yet."
                         + " Give it an ETA: `~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py "
                         + f'start {started.id} --keeper {MORTY.id} --eta "<Mon D HH:MM ZONE>"`.')
        dated = self.item("Start me too", ALPHA)
        _ = self.post(dated, "queue-start")
        [words] = (row.words for row in the_list.feedback_requests(list_records.load(MORTY.id, dated.id)).values())
        self.assertEqual(words, f"Studio: nate started item {dated.number} from your queue.")
        _ = the_list.update(MORTY.id, dated.id, {"marks": frozenset({list_records.ItemMark.PAUSED})}, source="morty")
        paused = org_chart.fragment(self.root / "reviews", ALPHA.id).split(f'data-org-row="{dated.id}"', 1)[1]
        self.assertIn('<span class="list-state state-paused">Paused</span>', paused)
        self.assertIn('<span class="org-eta">—</span>', paused)
        for eta in (list_records.EtaStatus.NOT_ASKED, list_records.EtaStatus.PENDING, list_records.EtaStatus.DELIVERED):
            with self.subTest(eta=eta):
                _ = the_list.update(MORTY.id, started.id, {"eta": eta}, source="morty")
                markup = org_chart.fragment(self.root / "reviews", ALPHA.id)
                row = markup.split(f'data-org-row="{started.id}"', 1)[1].split('</li>', 1)[0]
                self.assertIn('<span class="org-eta">No ETA yet</span>', row)

    def test_fragment_renders_the_open_queue_in_parts(self) -> None:
        working = self.item("Bug: Fix the page", ALPHA, list_records.ItemState.WORKING)
        queued, new = self.item("Queued one", ALPHA), self.item("New one", ALPHA)
        _ = self.post(queued, "queue-top")
        markup = org_chart.fragment(self.root / "reviews", ALPHA.id)
        parts = re.findall(r'data-org-part="([A-Za-z]+)"', markup)
        self.assertEqual(parts, ["Working", "Queued", "New"])
        assert_shared_switches(self, markup.encode())
        self.assertIn('<span class="org-count">3</span>', markup)
        rows = {found[1]: found[2] for found in re.finditer(r'data-org-row="(L\d+)"(.*?)</li>', markup, re.DOTALL)}
        self.assertIn('class="org-eta"', rows[working.id])
        self.assertRegex(rows[working.id], r'<span class="list-type"[^>]+aria-label="Bug"[^>]*><svg[^>]*>\s*<path\b')
        self.assertIn('data-org-grip', rows[queued.id])
        self.assertIn('<span class="org-place">1</span>', rows[queued.id])
        self.assertEqual(re.findall(r'data-org-action="([a-z-]+)"', rows[new.id]),
                         ["queue-bottom", "queue-top", "queue-start"])
        self.assertNotIn('class="org-queue"', org_chart.fragment(self.root / "reviews", ""))

        _ = the_list.update(MORTY.id, working.id, {"marks": frozenset({list_records.ItemMark.PAUSED})},
                            source=MORTY.name)
        for item in (queued, new):
            key = f"submission/question/{item.id}"
            exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
                list_exchange.Direction.ANSWER_TO_NATE, "Which layout fits?", NOW, list_exchange.Nate.USER, ALPHA.id,
                list_exchange.ExchangeAnswer("Use the wide layout.", NOW, list_exchange.AnswerRead.UNREAD))
            with the_list.lock_exchange_source(key) as source:
                _ = the_list.file_exchanges(source, (exchange,), exchange.question,
                                            linked=list_destination.ListDestination(MORTY.id, item.number),
                                            owner=ALPHA.id, members=staff.snapshot())
        _ = the_list.update(MORTY.id, new.id, {"marks": frozenset({list_records.ItemMark.NEEDS_ME}),
                                               "needs_me_sentence": "Read the answer."}, source=MORTY.name)
        text = (conf.repository_root() / "config/workflow.conf").read_text(encoding="utf-8")
        text = text.replace("states.working.shown=Working", "states.working.shown=In progress")
        text = text.replace("states.queued.shown=Queued", "states.queued.shown=In line")
        text = text.replace("states.new.shown=New", "states.new.shown=Fresh")
        text = text.replace("marks.paused.shown=Paused", "marks.paused.shown=On hold")
        text = text.replace("marks.new_answer.shown=New answer", "marks.new_answer.shown=New reply")
        text = text.replace("types.bug.shown=Bug", "types.bug.shown=Defect")
        _ = conf.path("workflow").write_text(text, encoding="utf-8")
        with patch.object(workflow, "read", wraps=workflow.read) as reads:
            changed = org_chart.fragment(self.root / "reviews", ALPHA.id)
        reads.assert_called_once()
        self.assertEqual(re.findall(r'data-org-part="([^"]+)"><header><h3>([^<]+)</h3>', changed),
                         [("Working", "In progress"), ("Queued", "In line"), ("New", "Fresh")])
        bug = changed.split(f'data-org-row="{working.id}"', 1)[1].split("</li>", 1)[0]
        self.assertIn('aria-label="Defect" title="Defect" data-item-type="bug"', bug)
        self.assertIn(">On hold</span>", bug)
        for item, marks in ((queued, [("state-answered", "New reply")]),
                            (new, [("state-needs-me", "Needs me"), ("state-answered", "New reply")])):
            row = changed.split(f'data-org-row="{item.id}"', 1)[1].split("</li>", 1)[0]
            self.assertEqual(re.findall(r'<span class="list-state ([^"]+)">([^<]+)</span>', row), marks)

    def test_plan_counts_work_of_another_owner_only_in_the_new_model(self) -> None:
        folder = list_records.folder(MORTY.id)
        root = self.root / "reviews"
        plan = self.add("Prepare a release", owner=ALPHA.id)
        member = self.add("Check the release", list_records.ItemState.QUEUED, owner=BETA.id)
        queued = self.add("Read the notes", list_records.ItemState.QUEUED, owner=ALPHA.id)
        store = list_records.item_store(MORTY.id)
        with store.locked():
            the_list.save_item(store, replace(plan, item_type=list_records.ItemType.PLAN))
            the_list.save_item(store, replace(member, part_of=plan.number))
        with patch.object(form_nonce, "take", return_value="a" * 32):
            old = org_chart.fragment(root, ALPHA.id)
        self.assertEqual(self.rows(ALPHA), [(plan.id, "Working", None), (queued.id, "Queued", 1)])
        list_settings.write_model(folder, list_settings.Model.NEW)
        self.assertEqual(self.rows(ALPHA), [(queued.id, "Queued", 1), (plan.id, "Queued", None)])
        self.assertEqual(self.rows(BETA), [(member.id, "Queued", 1)])
        markup = org_chart.fragment(root, ALPHA.id)
        self.assertIn('<span class="org-count">2</span>', markup)
        self.assertIn("<small>2 items</small>", markup)
        self.assertNotIn("data-org-grip", markup.split(f'data-org-row="{plan.id}"')[1].split("</li>")[0])
        with store.locked():
            the_list.save_item(store, replace(member, part_of=plan.number, state=list_records.ItemState.WORKING))
        self.assertEqual(self.rows(ALPHA), [(plan.id, "Working", None), (queued.id, "Queued", 1)])
        list_settings.write_model(folder, list_settings.Model.OLD)
        with patch.object(form_nonce, "take", return_value="a" * 32):
            self.assertEqual(org_chart.fragment(root, ALPHA.id), old)
        list_settings.write_model(folder, list_settings.Model.NEW)
        facts = the_list.DeliveryFacts("Read the report", "Studio", "See https://example.org/report")
        _ = the_list.deliver(MORTY.id, member.id, facts, source=BETA.name)
        self.assertEqual(self.rows(ALPHA), [(queued.id, "Queued", 1)])
        markup = org_chart.fragment(root, ALPHA.id)
        self.assertIn('<span class="org-count">1</span>', markup)
        self.assertIn("<small>1 item</small>", markup)

    def test_scheduled_part_and_count(self) -> None:
        def check_unchanged_html() -> None:
            parts = (list_records.ItemState.WORKING, list_records.ItemState.QUEUED, list_records.ItemState.NEW)
            with patch.object(form_nonce, "take", return_value="a" * 32):
                with patch("scripts.review_links.org_chart._PARTS", parts):
                    before = org_chart.fragment(self.root / "reviews", ALPHA.id)
                after = org_chart.fragment(self.root / "reviews", ALPHA.id)
            self.assertEqual(after, before)
            self.assertNotIn('data-org-part="Scheduled"', after)

        queued = self.add("Review the text", list_records.ItemState.QUEUED, owner=ALPHA.id)
        new = self.add("Read the report", list_records.ItemState.NEW, owner=ALPHA.id)
        folder = list_records.folder(MORTY.id)
        list_settings.write_model(folder, list_settings.Model.NEW)
        check_unchanged_html()
        scheduled = the_list.add(MORTY.id, "Check the page", owner=ALPHA.id, source="nate", changes={
            "item_type": list_records.ItemType.SCHEDULED, "state": list_records.ItemState.SCHEDULED,
            "schedule": list_records.ScheduledRun(NOW + timedelta(days=1), "Check the page")})
        self.assertEqual(self.rows(ALPHA), [(queued.id, "Queued", 1), (scheduled.id, "Scheduled", None),
                                            (new.id, "New", None)])
        markup = org_chart.fragment(self.root / "reviews", ALPHA.id)
        self.assertIn('<span class="org-count">3</span>', markup)
        self.assertIn("<small>3 items</small>", markup)
        run = list_records.ScheduledRun(NOW + timedelta(days=2), "Read the logs")
        series = list_records.ScheduledSeries(run, repeat_rule.parse("FREQ=DAILY;COUNT=3"), 730)
        repeated = the_list.add(MORTY.id, "Read the logs", owner=ALPHA.id, source="nate", changes={
            "item_type": list_records.ItemType.SCHEDULED, "state": list_records.ItemState.SCHEDULED,
            "schedule": series})
        with patch.object(list_records, "load", wraps=list_records.load) as load:
            _ = org_chart.fragment(self.root / "reviews", BETA.id)
            load.assert_not_called()
            markup = org_chart.fragment(self.root / "reviews", ALPHA.id)
        for item, label in ((scheduled, "Starts Nov 17 13:00 EST"),
                            (repeated, "Daily for 3 runs · next Nov 18 13:00 EST")):
            row = markup.split(f'data-org-row="{item.id}"', 1)[1].split("</li>", 1)[0]
            self.assertIn(f'>{label}</span>', row.split('class="org-end">', 1)[1])
        self.assertCountEqual([call.args for call in load.call_args_list],
                              [(MORTY.id, scheduled.id), (MORTY.id, repeated.id)])
        with patch.object(list_records, "load", return_value=replace(scheduled, state=list_records.ItemState.CLOSED)):
            stale = org_chart.fragment(self.root / "reviews", ALPHA.id)
        row = stale.split(f'data-org-row="{scheduled.id}"', 1)[1].split("</li>", 1)[0]
        self.assertNotIn('class="org-eta', row)
        list_settings.write_model(folder, list_settings.Model.OLD)
        check_unchanged_html()
        self.assertEqual(self.rows(ALPHA), [(queued.id, "Queued", 1), (new.id, "New", None)])

    def test_open_queue_reports_an_unreadable_order(self) -> None:
        _ = self.add("Check the order", list_records.ItemState.QUEUED, owner=ALPHA.id)
        _ = self.add("Check the title", owner=ALPHA.id)
        other = self.add("Check another queue", owner=BETA.id)
        order = queue_order.path(ALPHA.id)
        order.parent.mkdir(parents=True, exist_ok=True)
        _ = order.write_text("{}")
        for model in (list_settings.Model.OLD, list_settings.Model.NEW):
            list_settings.write_model(list_records.folder(MORTY.id), model)
            for person in ("", BETA.id):
                with self.subTest(model=model, person=person):
                    markup = org_chart.fragment(self.root / "reviews", person)
                    for owner, count in ((ALPHA.id, 2), (BETA.id, 1)):
                        button = markup.split(f'data-org-person="{owner}"', 1)[1].split("</button>", 1)[0]
                        self.assertIn(f'<span class="org-count">{count}</span>', button)
                    self.assertEqual(f'data-org-row="{other.id}"' in markup, bool(person))
            with self.subTest(model=model), self.assertRaisesRegex(ValueError, "queue order"):
                _ = org_chart.fragment(self.root / "reviews", ALPHA.id)

    def test_list_read_routes_skip_large_unneeded_sections(self) -> None:
        large = self.item("A large List item", ALPHA)
        _ = the_list.update(MORTY.id, large.id, {"evidence": "é" * 600_000, "description": "x" * 600_000},
                            source=MORTY.name)
        legacy = self.item("A large legacy List item", ALPHA)
        _ = the_list.update(MORTY.id, legacy.id, {"evidence": "a" * 1_100_000}, source=MORTY.name)
        _ = the_list.start_item(MORTY.id, legacy.id, {}, source=MORTY.name)
        key = "submission/question/layout"
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which layout fits?", NOW, list_exchange.Nate.USER, ALPHA.id,
            list_exchange.ExchangeAnswer("Use the wide layout.", NOW, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(key) as source:
            destination = the_list.file_exchanges(source, (exchange,), exchange.question,
                                                  linked=the_list.NextNumber.AVAILABLE,
                                                  owner=ALPHA.id, members=staff.snapshot())
        identity = f"L{destination.number}"
        parked = self.item("A parked item with a read reply", ALPHA)
        park_key = "submission/question/parked"
        with the_list.lock_exchange_source(park_key) as source:
            _ = the_list.file_exchanges(source, (replace(exchange, source_key=park_key),), exchange.question,
                                        linked=replace(destination, number=parked.number),
                                        owner=ALPHA.id, members=staff.snapshot())
        closed = self.item("A large Closed item", ALPHA)
        _ = the_list.update(MORTY.id, closed.id, {"related_to": (large.number,), "evidence": "z" * 600_000},
                            source=MORTY.name)
        _ = the_list.close(MORTY.id, closed.id, "The checks passed.", source="nate")
        damaged = self.item("A damaged item", BETA)
        empty_log = self.item("An item with an empty log", BETA)
        folder = list_records.folder(MORTY.id)
        parked_path = folder / f"{parked.id}.md"
        receipt = list_records.PageRequest("parked", "park", "Wait for delivery.", parked_until=list_records.ParkUntilDelivered.DELIVERED)
        saved = parked_path.read_text().replace('parked_until: ""', 'parked_until: "delivered"', 1)
        _ = parked_path.write_text(saved.rstrip("\n") + "\n- " + json.dumps({
            "time": NOW.isoformat(), "source": list_records.PAGE_SOURCE, "receipt": the_list.request_fields(receipt)}))
        legacy_path = folder / f"{legacy.id}.md"
        legacy_text = legacy_path.read_text().replace('state: "Working"', 'state: "Answered"', 1)
        _ = legacy_path.write_text(legacy_text.rstrip("\n") + "\n- " + json.dumps({
            "time": NOW.isoformat(), "source": MORTY.name, "note": "Long legacy log. " * 60_000}))
        question_path = folder / f"{identity}.md"
        header, _, body = question_path.read_text().partition("\n---\n\n")
        header = re.sub(r'^evidence_length: "\d+"$', 'evidence_length: "550000"', header, flags=re.M)
        question_text = header + "\n---\n\n" + body.replace(
            "\n\n## Evidence\n\n", "\n\n## Evidence\n\n" + "é" * 550_000, 1)
        _ = question_path.write_text(question_text.rstrip("\n") + "\n- " + json.dumps({
            "time": NOW.isoformat(), "source": MORTY.name, "note": "Long Question log. " * 60_000}))
        damaged_path = folder / f"{damaged.id}.md"
        saved_damaged = damaged_path.read_text()
        _ = damaged_path.write_text(saved_damaged.replace("## Evidence", "## Missing", 1))
        empty_log_path = folder / f"{empty_log.id}.md"
        saved_log = empty_log_path.read_text()
        _ = empty_log_path.write_text(saved_log.split("\n\n## Log\n\n", 1)[0] + "\n\n## Log\n\n")
        root = self.root / "reviews"

        guarded = {folder / f"{item}.md" for item in (legacy.id, large.id, identity, closed.id, damaged.id, empty_log.id)}
        reads: Counter[Path] = Counter()
        limit = 64 * 1024
        open_path = Path.open

        class CountedListFile(io.FileIO):
            def __init__(self, path: Path) -> None:
                super().__init__(path, "rb")
                self.path: Path = path

            @override
            def readinto(self, buffer: Buffer, /) -> int | None:
                size = super().readinto(buffer)
                reads[self.path] += size or 0
                if reads[self.path] > limit:
                    raise OSError(f"{self.path.name}: read past the byte limit")
                return size

        def counted_open(path: Path, mode: str = "r", buffering: int = -1, encoding: str | None = None,
                         errors: str | None = None, newline: str | None = None) -> IO[str] | IO[bytes]:
            if path not in guarded:
                return open_path(path, mode, buffering, encoding, errors, newline)
            self.assertIn(mode, {"r", "rb"})
            raw = CountedListFile(path)
            stream = io.BufferedReader(raw, buffer_size=buffering if buffering > 0 else io.DEFAULT_BUFFER_SIZE)
            return stream if mode == "rb" else io.TextIOWrapper(stream, encoding=encoding, errors=errors, newline=newline)

        # Repair the index now, because the server has no background repair here.
        _ = the_list.refresh_list_projections()
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(studio_cache.StudioPageCache, "start"),
              patch.object(serve.ReviewLinksServer, "refresh_list_projections"),
              started_review_server(("127.0.0.1", 0), root) as server):
            def request(path: str, *, body: str = "", legacy_refresh: bool = False, status: int = 200) -> bytes:
                reads.clear()
                with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=10)) as connection:
                    headers = {"Content-Type": "application/x-www-form-urlencoded"} if body else {}
                    if legacy_refresh:
                        headers["Accept"] = "*/*"
                    connection.request("POST" if body else "GET", path, body, headers=headers)
                    reply = connection.getresponse()
                    result = reply.read()
                self.assertEqual(reply.status, status, result)
                self.assertFalse(any(reads.values()), reads)
                return result

            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                signed_request = signed_token = ""
                with patch.object(Path, "open", counted_open):
                    first = request("/console/studio.html")
                    self.assertIn(f'data-key="{MORTY.id}/{large.id}"'.encode(), first)
                    self.assertNotIn(b"Long Question log.", first)
                    for person in ("", ALPHA.id):
                        with self.subTest(person=person):
                            html = request("/console/studio.html?org-chart=1&person=" + person)
                            self.assertIn(b'<span class="org-count">3</span>', html)
                            self.assertNotIn(f'data-org-person="{BETA.id}"'.encode(), html)
                            if person:
                                self.assertIn(f'data-org-row="{large.id}"'.encode(), html)
                                self.assertIn(f'data-org-row="{legacy.id}"'.encode(), html)
                                self.assertIn(b"New answer", html)
                                signed = re.search(
                                    rf'data-org-row="{large.id}"[^>]* data-request="([^"]+)" data-token="([^"]+)"',
                                    html.decode())
                                assert signed is not None
                                signed_request, signed_token = signed[1], signed[2]
                    with self.subTest(route="news"):
                        _ = request("/console/news", body="open=studio")
                        seen = root / change_page.CONSOLE_FOLDER / console.SEEN_NAME
                        keys = cast(dict[str, list[str]], json.loads(seen.read_bytes()))["studio"]
                        self.assertCountEqual(keys, [f"{MORTY.id}/{item}/{NOW.isoformat()}"
                                                     for item in (large.id, legacy.id, identity)])
                    with self.subTest(route="closed"):
                        html = request("/console/studio.html?closed-rows=1")
                        self.assertIn(f'data-key="{MORTY.id}/{closed.id}"'.encode(), html)
                        self.assertNotIn(f'data-key="{MORTY.id}/{large.id}"'.encode(), html)
                    with self.subTest(route="incomplete delivered"):
                        html = request(serve.LEGACY_DELIVERED_PATH, legacy_refresh=True)
                        self.assertNotIn(b"data-script-version", html)
                _ = damaged_path.write_text(saved_damaged)
                _ = empty_log_path.write_text(saved_log)
                _ = server.publish_list_projections()
                with patch.object(Path, "open", counted_open):
                    html = request(serve.LEGACY_DELIVERED_PATH, legacy_refresh=True)
                    self.assertIn(b"data-script-version", html)
                    self.assertIn(f'data-delivered-key="{MORTY.id}/{large.id}"'.encode(), html)
                    self.assertIn(f'data-delivered-key="{MORTY.id}/{closed.id}"'.encode(), html)
                # Add a valid record without a projection to model a write from an older worker.
                added = self.item("A valid record awaiting its projection", ALPHA)
                entry = folder.with_name(".list-projection") / f"{added.id}.json.z"
                entry.unlink()
                guarded.add(folder / f"{added.id}.md")
                with (patch.object(server, "news_items", console.NewsItemCache(root)),
                      patch.object(Path, "open", counted_open)):
                    html = request(serve.LEGACY_DELIVERED_PATH, legacy_refresh=True)
                    self.assertIn(f'data-delivered-key="{MORTY.id}/{large.id}"'.encode(), html)
                    self.assertNotIn(b"data-script-version", html)
                    first = request("/console/studio.html")
                    self.assertIn(f'data-key="{MORTY.id}/{large.id}"'.encode(), first)
                    self.assertIn(b"List rows awaiting an index update", first)
                    closed_rows = request("/console/studio.html?closed-rows=1")
                    self.assertIn(b"data-closed-rows-pending", closed_rows)
                    self.assertIn(f'data-key="{MORTY.id}/{closed.id}"'.encode(), closed_rows)
                    previous = seen.read_bytes()
                    _ = request("/console/news", body="open=studio")
                    self.assertEqual(seen.read_bytes(), previous)
                _ = server.publish_list_projections()
                with patch.object(Path, "open", counted_open):
                    html = request(serve.LEGACY_DELIVERED_PATH, legacy_refresh=True)
                    self.assertIn(b"data-script-version", html)
                    self.assertIn(f'data-delivered-key="{MORTY.id}/{added.id}"'.encode(), html)
                    first = request("/console/studio.html")
                    self.assertIn(f'data-key="{MORTY.id}/{added.id}"'.encode(), first)
                saved = question_path.read_text()
                saved = re.sub(r'^state: "[^"]+"$', 'state: "Closed"', saved, count=1, flags=re.M)
                saved = saved.replace('closed: ""', f'closed: "{NOW.isoformat()}"', 1)
                saved = re.sub(r'^unread_since: "[^"]+"$', 'unread_since: ""', saved, count=1, flags=re.M)
                saved = saved.replace('closing_words: ""', 'closing_words: "The checks passed."', 1)
                _ = question_path.write_text(saved)
                _ = the_list.refresh_list_projections()
                with (patch.object(server, "news_items", console.NewsItemCache(root)),
                      patch.object(Path, "open", counted_open)):
                    _ = request("/console/news", body="open=studio")
                keys = cast(dict[str, list[str]], json.loads(seen.read_bytes()))["studio"]
                self.assertIn(f"{MORTY.id}/{identity}/{NOW.isoformat()}", keys)
                _ = request("/console/studio.html", body=urlencode({
                    "keeper": MORTY.id, "id": large.id, "request": signed_request, "token": signed_token,
                    "action": "queue-top", "words": "", "until": ""}))
                self.assertIs(list_records.load(MORTY.id, large.id).state, list_records.ItemState.QUEUED)
            finally:
                server.shutdown()
                thread.join(10)

    def test_closed_projection_keeps_a_row_with_no_unread_linked_change_reply(self) -> None:
        item = self.item("Show the Closed row", ALPHA)
        _, _, status = self.linked_change_records(item)
        _ = the_list.close(MORTY.id, item.id, "The checks passed.", source="nate")
        content = list_page.render_closed_rows(status.root)
        self.assertIn(f'data-key="{MORTY.id}/{item.id}"'.encode(), content)
        self.assertIn(b"sdlc/C1", content)

    def test_moving_a_review_link_publishes_both_rows(self) -> None:
        old = self.item("The original item", ALPHA)
        new = self.item("The replacement item", ALPHA)
        _ = the_list.link(MORTY.id, old.id, ("sdlc/C1",), source="nate")
        _ = the_list.link(MORTY.id, new.id, ("sdlc/C1",), source="nate")
        scan = the_list.list_projections()
        rows = {row.summary.id: row.summary for row in scan.rows}
        self.assertFalse(scan.unindexed)
        self.assertEqual(rows[old.id].reviews, ())
        self.assertEqual(rows[new.id].reviews, ("sdlc/C1",))

    def test_a_zone_change_rebuilds_a_legacy_parking_deadline(self) -> None:
        item = self.item("A date-only parking deadline", ALPHA)
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        data = path.read_text()
        _ = path.write_text(data.replace('parked_until: ""', 'parked_until: "2026-12-13"', 1))
        with (patch.object(the_list, "user_zone", return_value=ZoneInfo("America/New_York")),
              patch.object(list_records, "user_zone", return_value=ZoneInfo("America/New_York"))):
            first = the_list.refresh_list_projections().rows[0].summary.parked_until
        with (patch.object(the_list, "user_zone", return_value=ZoneInfo("America/Los_Angeles")),
              patch.object(list_records, "user_zone", return_value=ZoneInfo("America/Los_Angeles"))):
            self.assertTrue(the_list.list_projections().unindexed)
            second = the_list.refresh_list_projections().rows[0].summary.parked_until
        assert isinstance(first, datetime) and isinstance(second, datetime)
        self.assertEqual(second - first, timedelta(hours=3))

    def test_an_empty_queue_says_so(self) -> None:
        context = org_chart.QueueContext({}, staff_names.StaffNames(MEMBERS), MEMBERS, "", NOW, workflow.FIXED)
        markup = org_chart.queue_html(OTHER, {"owner": OTHER.id, "items": []}, context, Path(self.root / "avatars"))
        self.assertIn('<p class="org-empty">The queue is empty.</p>', markup)
        self.assertIn("<small>0 items</small>", markup)
