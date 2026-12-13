"""Test the org chart view of the Studio: the places, the counts, the render and the queue actions (List 1103)."""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import override
from unittest.mock import patch
from urllib.parse import urlencode

from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import record_store, staff, the_list
from scripts.review_links import change_page, console, list_page, org_chart, review_actions, staff_names
from scripts.review_links.list_page_test_support import DWIGHT, MORTY, NOW, OTHER, OWNER, ListPageFixture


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

    def item(self, title: str, owner: staff.StaffRow, state: the_list.ItemState = the_list.ItemState.NEW, *,
             dated: bool = True) -> the_list.ListItem:
        eta: the_list.EtaRange | the_list.EtaStatus = (
            the_list.EtaRange(NOW + timedelta(hours=1), NOW + timedelta(hours=2)) if dated else the_list.EtaStatus.NOT_ASKED)
        return the_list.add(MORTY.id, title, owner=owner.id, source="nate", changes={
            "state": state, "next_step": "Read the page.", "latest_status": "Not started.",
            "done_when": "The checks pass.", "eta": eta})

    def post(self, item: the_list.ListItem, action: str, words: str = "") -> object:
        """Save one queue action with the signed request that the row carries."""
        reviews = self.root / "reviews"
        current = the_list.load(MORTY.id, item.id)
        request, token = list_page.signed_item_request(list_page.ListRecord(MORTY.id, current), list_page.form_secret(reviews))
        return org_chart.save(reviews, urlencode(dict(keeper=MORTY.id, id=item.id, request=request, token=token,
                                                      action=action, words=words, until="")))

    def rows(self, owner: staff.StaffRow) -> list[tuple[str, str, int | None]]:
        read = org_chart.queues((entry.item for entry in list_page.records()), [owner.id], staff.snapshot())[owner.id]
        return [(row["id"], row["state"], row["place"]) for row in read["items"]]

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
        working = self.item("Fix the page", ALPHA, the_list.ItemState.WORKING)
        first, second, third = (self.item(title, ALPHA) for title in ("First", "Second", "Third"))
        for item, action in ((first, "queue-bottom"), (second, "queue-bottom"), (third, "queue-top")):
            self.assertIsInstance(self.post(item, action), change_page.NoMessageDelivery)
        self.assertEqual(self.rows(ALPHA), [(working.id, "Working", None), (third.id, "Queued", 1),
                                            (first.id, "Queued", 2), (second.id, "Queued", 3)])
        _ = self.post(second, "queue-move", third.id)
        _ = self.post(third, "queue-move", "")
        self.assertEqual([identity for identity, _, _ in self.rows(ALPHA)], [working.id, second.id, first.id, third.id])
        with self.assertRaisesRegex(the_list.ListError, "Move the item onto a row"):
            _ = self.post(first, "queue-move", "not an item")
        with self.assertRaisesRegex(the_list.ListError, "Use a button of the queue view"):
            _ = self.post(first, "queue-done")

    def test_start_now_with_no_date_asks_the_owner_for_a_time(self) -> None:
        undated = self.item("Start me", ALPHA, dated=False)
        delivery = self.post(undated, "queue-start")
        assert isinstance(delivery, review_actions.ListFeedbackDelivery)
        self.assertEqual((delivery.keeper, delivery.identity), (MORTY.id, undated.id))
        started = the_list.load(MORTY.id, undated.id)
        self.assertIs(started.state, the_list.ItemState.WORKING)
        self.assertIs(started.eta, the_list.EtaStatus.NO_ETA_YET)
        markup = org_chart.fragment(self.root / "reviews", ALPHA.id)
        self.assertIn('<span class="org-eta">No ETA yet</span>', markup)
        [feedback] = the_list.feedback_requests(started).values()
        self.assertEqual(feedback.recipient, ALPHA.id)
        self.assertEqual(feedback.words, f"Studio: nate started item {started.number} from your queue. No ETA yet."
                         + " Give it an ETA: `~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py "
                         + f'start {started.id} --keeper {MORTY.id} --eta "<Mon D HH:MM ZONE>"`.')
        dated = self.item("Start me too", ALPHA)
        _ = self.post(dated, "queue-start")
        [words] = (row.words for row in the_list.feedback_requests(the_list.load(MORTY.id, dated.id)).values())
        self.assertEqual(words, f"Studio: nate started item {dated.number} from your queue.")
        _ = the_list.update(MORTY.id, dated.id, {"marks": frozenset({the_list.ItemMark.PAUSED})}, source="morty")
        paused = org_chart.fragment(self.root / "reviews", ALPHA.id).split(f'data-org-row="{dated.id}"', 1)[1]
        self.assertIn('<span class="list-state state-paused">Paused</span>', paused)
        self.assertIn('<span class="org-eta">—</span>', paused)
        for eta in (the_list.EtaStatus.NOT_ASKED, the_list.EtaStatus.PENDING, the_list.EtaStatus.DELIVERED):
            with self.subTest(eta=eta):
                _ = the_list.update(MORTY.id, started.id, {"eta": eta}, source="morty")
                markup = org_chart.fragment(self.root / "reviews", ALPHA.id)
                row = markup.split(f'data-org-row="{started.id}"', 1)[1].split('</li>', 1)[0]
                self.assertIn('<span class="org-eta">No ETA yet</span>', row)

    def test_fragment_renders_the_open_queue_in_parts(self) -> None:
        working = self.item("Bug: Fix the page", ALPHA, the_list.ItemState.WORKING)
        queued, new = self.item("Queued one", ALPHA), self.item("New one", ALPHA)
        _ = self.post(queued, "queue-top")
        markup = org_chart.fragment(self.root / "reviews", ALPHA.id)
        parts = re.findall(r'data-org-part="([A-Za-z]+)"', markup)
        self.assertEqual(parts, ["Working", "Queued", "New"])
        self.assertIn('<span class="org-count">3</span>', markup)
        rows = {found[1]: found[2] for found in re.finditer(r'data-org-row="(L\d+)"(.*?)</li>', markup, re.DOTALL)}
        self.assertIn('class="org-eta"', rows[working.id])
        self.assertRegex(rows[working.id], r'<span class="list-type"[^>]+aria-label="Bug"[^>]*><svg[^>]*>\s*<path\b')
        self.assertIn('data-org-grip', rows[queued.id])
        self.assertIn('<span class="org-place">1</span>', rows[queued.id])
        self.assertEqual(re.findall(r'data-org-action="([a-z-]+)"', rows[new.id]),
                         ["queue-bottom", "queue-top", "queue-start"])
        self.assertNotIn('class="org-queue"', org_chart.fragment(self.root / "reviews", ""))

    def test_chart_and_news_leave_large_list_bodies_unread(self) -> None:
        large = self.item("A large List item", ALPHA)
        _ = the_list.update(MORTY.id, large.id, {"evidence": "a" * 1_100_000}, source=MORTY.name)
        shown = self.item("A queue item", BETA)
        root = self.root / "reviews"
        read = record_store.NumberedRecords.text

        def reject_large_read(store: record_store.NumberedRecords, identity: str, *,
                              sources: list[Path] | None = None, path: Path | None = None) -> str:
            self.assertNotEqual((store.collection, identity), ("list", large.id), "Read the whole large List record")
            return read(store, identity, sources=sources, path=path)

        with patch.object(record_store.NumberedRecords, "text", reject_large_read):
            with self.subTest(route="Org chart"):
                markup = org_chart.fragment(root, "")
                self.assertIn(f'data-org-person="{ALPHA.id}"', markup)
                self.assertIn('<span class="org-count">1</span>', markup)
            with self.subTest(route="Org chart with a queue"):
                markup = org_chart.fragment(root, BETA.id)
                self.assertIn(f'data-org-row="{shown.id}"', markup)
                self.assertNotIn(f'data-org-row="{large.id}"', markup)
            with self.subTest(route="Console news"):
                self.assertEqual(list_page.waiting_updates(console.NewsRequest(root)),
                                 {f"{MORTY.id}/{item.id}/{NOW.isoformat()}" for item in (large, shown)})
        _ = the_list.park(MORTY.id, large.id, the_list.ParkUntilDelivered.DELIVERED, source=MORTY.name)
        with patch.object(record_store.NumberedRecords, "text", reject_large_read):
            self.assertEqual(list_page.waiting_updates(console.NewsRequest(root)),
                             {f"{MORTY.id}/{shown.id}/{NOW.isoformat()}"})

    def test_an_empty_queue_says_so(self) -> None:
        context = org_chart.QueueContext({}, staff_names.StaffNames(MEMBERS), MEMBERS, "", NOW)
        markup = org_chart.queue_html(OTHER, {"owner": OTHER.id, "items": []}, context, Path(self.root / "avatars"))
        self.assertIn('<p class="org-empty">The queue is empty.</p>', markup)
        self.assertIn("<small>0 items</small>", markup)
