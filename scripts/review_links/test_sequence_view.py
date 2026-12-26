"""Test the Sequence cards, completed steps and controls in Studio."""
from __future__ import annotations

import hashlib
import json
import shutil
import unittest
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import cast
from unittest.mock import patch

from scripts.production import list_records, list_settings, staff, the_list, workflow
from scripts.review_links import list_page, sequence_unlinks, studio_page
from scripts.review_links.list_page_test_support import (
    ListPageFixture, MORTY, NOW, OWNER, WAIT_FOR_LIST_CHANGE, load_tests as load_tests, sequence_numbers, sequence_section,
)


class SequenceViewTests(ListPageFixture):
    def test_studio_detail_lists_its_linked_items_with_titles(self) -> None:
        missing = self.add("Remove this fixture record", number=406)
        closed = self.add("Close this check", number=512, item_type=list_records.ItemType.ENHANCEMENT)
        _ = self.add("Check the notice", number=713, item_type=list_records.NoItemType.ABSENT)
        shown = self.add("Close works after a feedback button", number=716)
        shown = the_list.update(MORTY.id, shown.id, {"related_to": (512, 713, 406)}, source="morty")
        _ = the_list.close(MORTY.id, closed.id, "The check passed.", source="morty")
        (list_records.folder(MORTY.id) / f"{missing.id}.md").unlink()
        parsed = sequence_section(self.render_sequence_detail(shown))
        self.assertEqual(sequence_numbers(parsed), [[406, 512, 713, 716]])
        missing_box, typed, untyped, _ = parsed.findall(".//ol[@class='sequence-line']/li/ol/li")
        self.assertEqual(missing_box.findtext("span/a"), "#406 not found")
        self.assertEqual(typed.findtext("span[@class='sequence-title']"), "Close this check")
        self.assertEqual(untyped.findtext("span[@class='sequence-title']"), "Check the notice")
        icon = typed.find("span/span[@class='list-type']")
        assert icon is not None
        self.assertEqual(icon.attrib["aria-description"], "Enhancement")
        self.assertEqual(icon.attrib["tabindex"], "0")
        self.assertEqual(icon.attrib["style"], "color:#efbd63")
        self.assertNotIn("title", icon.attrib)
        # The number follows the icon. The title has its own line in the box.
        self.assertIsNone(icon.tail)
        top = typed.find("span[@class='sequence-top']")
        assert top is not None
        self.assertIs(top[0], icon)
        self.assertEqual(top[1].text, "#512")
        self.assertIsNotNone(icon.find("{*}svg/{*}path"))
        self.assertIsNone(untyped.find("span/span[@class='list-type']"))
        self.assertEqual([box.findtext("div/span[@class='sequence-state']/span") for box in (missing_box, typed, untyped)],
                         [None, "Closed", "Working"])
        self.assertEqual([box.findtext("div/span[@class='sequence-eta']") for box in (missing_box, typed, untyped)],
                         [None, None, self.sequence_fixture_eta()])

    def sequence_fixture_eta(self) -> str:
        return "ETA today 14:00–15:00 EST"

    def test_studio_lists_linked_items_with_states_and_missing_records(self) -> None:
        closed = self.add("Close this check", number=210)
        missing = self.add("Remove this fixture record", number=406)
        _ = self.add("Check <this> & that", number=413)
        _ = self.add("Check the dependency", list_records.ItemState.NEW, marks=frozenset({list_records.ItemMark.BLOCKED}),
                     number=414)
        _ = self.add("Ask for a decision", marks=frozenset({list_records.ItemMark.NEEDS_ME}), number=464)
        _ = self.add("Publish the result", list_records.ItemState.DELIVERED, number=467)
        umbrella = self.add("The workflow is consistent and simple", number=494)
        umbrella = the_list.update(MORTY.id, umbrella.id, {"related_to": (467, 413, 406, 210, 464, 414)}, source="morty")
        _ = the_list.close(MORTY.id, closed.id, "The check passed.", source="morty")
        (list_records.folder(MORTY.id) / f"{missing.id}.md").unlink()
        with patch.object(list_page, "records", wraps=list_page.records) as read_records:
            snapshot = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        read_records.assert_called_once()
        self.assertIs(cast(object, read_records.call_args.kwargs["include_closed"]), True)
        markup = snapshot.split(f'data-number="{umbrella.number}"', 1)[1].split('</tbody>', 1)[0]
        self.assertEqual(markup.count(' data-linked-items '), 1)
        self.assertNotIn('class="link-table"', markup)
        parsed = sequence_section(markup)
        numbers = (210, 406, 413, 414, 464, 467, 494)
        self.assertEqual(sequence_numbers(parsed), [list(numbers)])
        boxes = parsed.findall(".//ol[@class='sequence-line']/li/ol/li")
        self.assertEqual([[badge.text for badge in box.findall("div/span[@class='sequence-state']/span")]
                          for box in boxes], [["Closed"], [], ["Working"], ["Blocked"],
                                              ["Working", "Needs me"], ["Delivered"], ["Working"]])
        self.assertEqual(boxes[2].findtext("span[@class='sequence-title']"), "Check <this> & that")
        self.assertEqual(boxes[2].findtext("span/span[@class='sequence-owner']"),
                         list_page.owner_name(staff.snapshot(), OWNER.id))
        eta = self.sequence_fixture_eta()
        self.assertEqual([box.findtext("div/span[@class='sequence-eta']") for box in boxes],
                         [None, None, eta, eta, eta, None, eta])
        self.assertEqual([button.attrib["aria-label"] for button in parsed.findall(".//ol[@class='sequence-line']/li/ol/li/span/button")],
                         [f"Unlink #{number}" for number in numbers])
        anchors = parsed.findall(".//ol[@class='sequence-line']/li/ol/li/span/a")
        self.assertEqual([anchor.attrib["href"] for anchor in anchors], [
            list_page.item_link(MORTY.id, number) + ("&reveal=1" if number == 210 else "") for number in numbers])
        self.assertTrue(all(anchor.attrib.get("aria-haspopup") == "dialog" for anchor in anchors[:-1]))

    def test_sequence_card_shows_only_its_own_link_into_a_related_web(self) -> None:
        hub = self.add("Connect the related items", number=1)
        source = self.add("Open this item", number=2)
        source = the_list.update(MORTY.id, source.id, {"related_to": (hub.number,)}, source="morty")
        for number in range(3, 35):
            item = self.add(f"Related item {number}", number=number)
            _ = the_list.update(MORTY.id, item.id, {"related_to": (hub.number,)}, source="morty")
        snapshot = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        markup = snapshot.split(f'data-number="{source.number}"', 1)[1].split('</tbody>', 1)[0]
        sequence = sequence_section(markup)
        self.assertEqual(sequence_numbers(sequence), [[hub.number, source.number]])
        self.assertEqual(json.loads(sequence.attrib["data-sequence-links"]),
                         [[source.number, hub.number, "related"]])
        hub_markup = snapshot.split(f'data-number="{hub.number}"', 1)[1].split('</tbody>', 1)[0]
        hub_sequence = sequence_section(hub_markup)
        self.assertEqual(sequence_numbers(hub_sequence), [[hub.number]])
        self.assertNotIn("data-linked-items", hub_sequence.attrib)
        self.assertEqual(hub_sequence.findtext(".//span[@class='sequence-now']"), " · now")
        buttons = hub_sequence.findall(".//button[@data-sequence-add]")
        self.assertEqual([button.attrib["data-sequence-add"] for button in buttons], ["related", "after"])

    def test_card_distinguishes_a_day_from_an_unknown_eta(self) -> None:
        first = self.add("Confirm the launch date", number=1)
        second = self.add("Publish the notice", number=2)
        _ = the_list.update(MORTY.id, first.id, {"eta": (NOW + timedelta(days=1)).date()}, source="morty")
        shown = the_list.update(MORTY.id, second.id, {"eta": list_records.EtaStatus.NO_ETA_YET,
                                                     "related_to": (first.number,)}, source="morty")
        section = sequence_section(self.render_sequence_detail(shown))
        for hours, expected in ((2, "ETA today 14:00–15:00 EST"), (26, "ETA today 14:00 – Nov 17 15:00 EST")):
            with self.subTest(hours=hours):
                interval = list_records.EtaRange(NOW + timedelta(hours=1), NOW + timedelta(hours=hours))
                card = sequence_section(self.render_sequence_detail(replace(shown, eta=interval)))
                self.assertEqual(card.findtext(".//li[@aria-current='true']/div/span[@class='sequence-eta']"), expected)
        self.assertEqual(section.findtext("p"), "Items in one step can run in parallel.")
        self.assertIsNotNone(section.find("p/span[@hidden]"))
        self.assertEqual([eta.text for eta in section.findall(".//span[@class='sequence-eta']")],
                         ["ETA Nov 17", "No ETA yet"])

    def test_sequence_snapshot_reuses_the_group_layout_and_version(self) -> None:
        base = self.add("Check the first item")
        linked = self.add("Check the second item")
        self.add_after(linked, base.number)
        linked = list_records.load(MORTY.id, linked.id)
        path = list_records.list_folder_identity(MORTY.id)
        links = list_page.ListLinks.of_records([list_page.ListRecord(MORTY.id, item) for item in (base, linked)])[path]
        with (patch.object(links.sequence, "steps", wraps=links.sequence.steps) as steps,
              patch.object(hashlib, "sha256", wraps=hashlib.sha256) as version):
            model = list_settings.Model.OLD
            first = links.group(base, NOW, model=model)
            self.assertEqual(first.version, links.group(linked, NOW, model=model).version)
            self.assertIs(first, links.group(linked, NOW, model=model))
        steps.assert_called_once_with(base.number)
        version.assert_called_once()

        def opened_plan(number: int) -> str:
            entry = list_page.ListRecord(MORTY.id, replace(base, part_of=number))
            section = sequence_section(list_page.sequence_html(entry, first, staff.snapshot(), "secret", definition=workflow.FIXED))
            heading = section.find("h3")
            assert heading is not None
            self.assertIn(f"part of plan #{number}", "".join(heading.itertext()))
            return section.attrib["data-sequence-version"]

        self.assertNotEqual(opened_plan(1103), opened_plan(1104))

    def cold_projection_reader(self) -> Callable[..., object]:
        _ = the_list.refresh_list_projections()
        for name in ("_decoded_projections", "_after_indexes"):
            cast(dict[object, object], getattr(the_list, name)).clear()
        cast(dict[object, object], getattr(list_page, "_published_links")).clear()
        return cast(Callable[..., object], getattr(the_list, "_read_list_projection"))

    def test_sequence_plan_card_tracks_member_state(self) -> None:
        state = list_records.ItemState
        model = list_settings.Model
        plan = self.add("Prepare the release", state.QUEUED, item_type=list_records.ItemType.PLAN)
        member = self.add("Check the release", state.QUEUED)
        later = self.add("Publish the notes", state.QUEUED)
        outside = self.add("Review another release")
        self.add_after(later, plan.number)
        later = list_records.load(MORTY.id, later.id)
        folder = list_records.list_folder_identity(MORTY.id)
        saved = list_records.load(MORTY.id, plan.id)
        versions: dict[tuple[str, list_records.ItemState], str] = {}
        for member_state, mode, expected, completed in (
            (state.QUEUED, model.NEW, "Queued", False),
            (state.WORKING, model.NEW, "Working", False),
            (state.WORKING, model.OLD, "Queued", False),
            (state.DELIVERED, model.NEW, "Delivered", True),
        ):
            if member.part_of != plan.number or member.state is not member_state:
                member = the_list.update(MORTY.id, member.id, {"part_of": plan.number, "state": member_state}, source="morty")
            records = [list_page.ListRecord(MORTY.id, item) for item in (plan, member, later, outside)]
            page = list_page.ListLinks.of_records(records)[folder]
            read = self.cold_projection_reader()
            with patch.object(the_list, "_read_list_projection", side_effect=read) as reads:
                detail = list_page.ListLinks.loaded(MORTY.id).group(later, NOW, model=mode)
            self.assertNotIn(outside.id, {cast(Path, call.args[1]).stem for call in reads.call_args_list})
            for path, entry, group in (("page", records[0], page.group(plan, NOW, model=mode)),
                                       ("detail", records[2], detail)):
                with self.subTest(path=path, model=mode, member=member_state):
                    section = sequence_section(list_page.sequence_html(
                        entry, group, staff.snapshot(), "secret", model=mode, definition=workflow.FIXED))
                    card, following = section.findall(".//ol[@class='sequence-line']/li/ol/li")
                    self.assertEqual(card.get("data-state"), expected)
                    self.assertEqual(card.findtext("div/span[@class='sequence-state']/span"), expected)
                    self.assertEqual(following.get("data-state"), "Queued")
                    self.assertEqual(len(section.findall(".//li[@data-completed]")), int(completed))
                    self.assertEqual(group.waits[later.number], () if completed else (plan.number,))
                    if mode is model.NEW:
                        versions[path, member_state] = group.version
            self.assertEqual(list_records.load(MORTY.id, plan.id), saved)
        for path in ("page", "detail"):
            self.assertNotEqual(versions[path, state.QUEUED], versions[path, state.WORKING])

        plan = the_list.update(MORTY.id, plan.id, {
            "marks": frozenset({list_records.ItemMark.PAUSED}), "next_check": NOW - timedelta(hours=2)}, source="morty")
        records = [list_page.ListRecord(MORTY.id, item) for item in (plan, member, later)]
        page = list_page.ListLinks.of_records(records)[folder].group(plan, NOW, model=model.NEW)
        _ = self.cold_projection_reader()
        detail = list_page.ListLinks.loaded(MORTY.id).group(plan, NOW, model=model.NEW)
        linked = list_page.ListLinks.loaded(MORTY.id).group(later, NOW, model=model.NEW)
        self.assertEqual((page.version, detail.version), (linked.version, linked.version))
        for path, group in (("page", page), ("detail", detail)):
            with self.subTest(path=path, mark="Paused"):
                section = sequence_section(list_page.sequence_html(
                    records[0], group, staff.snapshot(), "secret", model=model.NEW, definition=workflow.FIXED))
                card = section.findall(".//ol[@class='sequence-line']/li/ol/li")[0]
                self.assertEqual(card.findtext("div/span[@class='sequence-state']/span"), "Paused")
                self.assertIn("Check overdue", card.findtext("small[@data-list-check]/span", ""))

    def test_sequence_heading_counts_all_items_of_the_plan(self) -> None:
        plan = self.add("Plan the checks", number=1, item_type=list_records.ItemType.PLAN)
        first = self.add("Check the first item", number=2)
        second = self.add("Check the second item", number=3)
        outside = self.add("Check an item outside the Sequence", number=4)
        alone = self.add("Check an item without a Plan", number=5)
        self.add_after(second, first.number)
        for item in (first, second, outside):
            _ = the_list.update(MORTY.id, item.id, {"part_of": plan.number}, source="morty")

        def shown(number: int) -> tuple[str, str, str]:
            item = list_records.load(MORTY.id, f"L{number}")
            section = sequence_section(self.render_sequence_detail(item))
            heading = section.find("h3")
            assert heading is not None
            card = list_page.ListLinks.loaded(MORTY.id).sequence_version(item, NOW, model=list_settings.Model.OLD)
            return "".join(heading.itertext()), section.attrib["data-sequence-version"], card

        before = {number: shown(number) for number in (2, 4, 5)}
        self.assertEqual([heading for heading, _, _ in before.values()], [
            "Sequence · step 1 of 2 · part of plan #1 · 0 of 3 closed",
            "Sequence · step 1 of 1 · part of plan #1 · 0 of 3 closed",
            "Sequence · step 1 of 1"])
        _ = the_list.close(MORTY.id, outside.id, "The check passed.", source="morty")
        after = {number: shown(number) for number in (2, 4, 5)}
        self.assertEqual([heading for heading, _, _ in after.values()], [
            "Sequence · step 1 of 2 · part of plan #1 · 1 of 3 closed",
            "Sequence · step 1 of 1 · part of plan #1 · 1 of 3 closed",
            "Sequence · step 1 of 1"])
        for number in (2, 4):
            self.assertNotEqual(before[number][1], after[number][1])
            self.assertNotEqual(before[number][2], after[number][2])
        self.assertEqual(before[5], after[5])
        self.assertEqual(alone.part_of, list_records.NoPlan.ABSENT)
        folder = list_records.list_folder_identity(MORTY.id)
        records = [list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, f"L{number}")) for number in range(1, 6)]
        page_links = list_page.ListLinks.of_records(records)[folder]
        self.assertEqual([page_links.plan_count(entry.item) for entry in records],
                         ["", "1 of 3 closed", "1 of 3 closed", "1 of 3 closed", ""])
        read = self.cold_projection_reader()
        with patch.object(the_list, "_read_list_projection", side_effect=read) as reads:
            self.assertEqual(shown(first.number), after[first.number])
        self.assertEqual({cast(Path, call.args[1]).stem for call in reads.call_args_list}, {first.id, second.id})

    def test_sequence_version_tracks_the_local_eta_day(self) -> None:
        item = self.add("Publish the result")
        # The fixture uses New York time. Both sides of local midnight have the same UTC date.
        midnight = NOW + timedelta(hours=11)
        item = replace(item, eta=midnight - timedelta(minutes=1))

        def at(minutes: int) -> tuple[str, str]:
            with patch.object(the_list, "now", return_value=midnight + timedelta(minutes=minutes)):
                section = sequence_section(self.render_sequence_detail(item))
            return section.attrib["data-sequence-version"], section.findtext(".//span[@class='sequence-eta']", "")

        before = at(-2)
        self.assertEqual(before, at(-1))
        after = at(0)
        self.assertEqual((before[1], after[1]), ("ETA today 23:59 EST", "ETA Nov 16 23:59 EST"))
        self.assertNotEqual(before[0], after[0])

    def test_sequence_version_changes_when_a_check_becomes_overdue(self) -> None:
        before = self.add("Check the first item")
        check = NOW + timedelta(minutes=10)
        waiting = self.add("Check the second item", next_check=check, marks=frozenset({list_records.ItemMark.BLOCKED}))
        self.add_after(waiting, before.number)
        with patch.object(the_list, "now", return_value=check):
            due = sequence_section(self.render_sequence_detail(before))
        with patch.object(the_list, "now", return_value=check + timedelta(seconds=1)):
            overdue = sequence_section(self.render_sequence_detail(before))
        self.assertIsNotNone(due.find(".//small[@data-list-check]"))
        self.assertIsNone(due.find(".//small[@data-list-check]/span"))
        self.assertIn("Check overdue", overdue.findtext(".//small[@data-list-check]/span", ""))
        self.assertNotEqual(due.attrib["data-sequence-version"], overdue.attrib["data-sequence-version"])

    def test_sequence_closed_box_omits_the_start_delay(self) -> None:
        before = self.add("Do the first check")
        closing = self.add("Close the second check")
        self.add_after(closing, before.number)
        _ = the_list.update(MORTY.id, closing.id, {"start_delay_hours": 24}, source="morty")
        closed = the_list.close(MORTY.id, closing.id, "The check passed.", source="morty")
        self.assertEqual(closed.start_delay_hours, 24)
        for item in (before, closed):
            with self.subTest(item=item.number):
                sequence = sequence_section(self.render_sequence_detail(item))
                box = sequence.find(f".//ol[@class='sequence-line']/li/ol/li[@data-sequence-number='{closed.number}']")
                assert box is not None
                self.assertEqual(box.findtext("div/span[@class='sequence-state']/span"), "Closed")
                self.assertIsNone(box.find("div[@class='sequence-start']"))

    def test_sequence_boxes_with_blocked_or_paused_keep_their_wait_and_check_lines(self) -> None:
        before = self.add("Check the first item")
        overdue = NOW - timedelta(hours=2)
        waiting = self.add("Check the second item", next_check=overdue)
        self.add_after(waiting, before.number)
        _ = the_list.update(MORTY.id, waiting.id, {"marks": frozenset({list_records.ItemMark.BLOCKED})}, source="morty")
        paused = self.add("Check the third item", next_check=overdue, marks=frozenset({list_records.ItemMark.PAUSED}))
        before = the_list.update(MORTY.id, before.id, {"related_to": (paused.number,)}, source="morty")
        new = self.add("Check the fourth item", list_records.ItemState.NEW, next_check=overdue)
        self.add_after(new, before.number)
        self.assertIs(list_records.load(MORTY.id, new.id).state, list_records.ItemState.NEW)
        sequence = sequence_section(self.render_sequence_detail(before))
        for item, mark in ((waiting, "Blocked"), (paused, "Paused"), (new, "Blocked")):
            with self.subTest(item=item.number, mark=mark):
                box = sequence.find(f".//ol[@class='sequence-line']/li/ol/li[@data-sequence-number='{item.number}']")
                assert box is not None
                self.assertEqual([pill.text for pill in box.findall("div/span[@class='sequence-state']/span")], [mark])
                self.assertIn("Check overdue", box.findtext("small[@data-list-check]/span", ""))
                if mark == "Blocked":
                    self.assertEqual(box.findtext("div[@class='sequence-start']/small"), f"Waits for item {before.number}")

    def test_studio_shows_the_sequence_the_order_and_the_items_each_item_waits_for(self) -> None:
        first = self.add("Ship the store", list_records.ItemState.DELIVERED, number=1)
        _ = self.add("Write the reader", number=2)
        middle = self.add("Show the sequence", list_records.ItemState.NEW, number=3)
        last = self.add("Check the phone layout", list_records.ItemState.NEW, number=4)
        _ = self.add("Keep a note", number=5)
        self.add_after(middle, 1, 2, related=(5,))
        self.add_after(last, 1, 2)
        middle = the_list.update(MORTY.id, middle.id, {"start_delay_hours": 1}, source="morty")
        _ = the_list.update(MORTY.id, last.id, {"start_delay_hours": 1}, source="morty")
        for entry, current in ((first, 1), (middle, 2)):
            with self.subTest(current=entry.number):
                sequence = sequence_section(self.render_sequence_detail(entry))
                self.assertEqual(sequence_numbers(sequence), [[1, 2], [3, 4] if current == 1 else [3, 4, 5]])
                heading = sequence.find("h3")
                assert heading is not None
                self.assertEqual("".join(heading.itertext()), f"Sequence · step {current} of 2")
                note = sequence.find("p")
                assert note is not None
                self.assertEqual("".join(note.itertext()), "Items in one step can run in parallel. "
                                 + "The next step starts when all items before it are Delivered.")
                self.assertIsNone(note.find("span[@hidden]"))
                self.assertEqual([step.text for step in sequence.findall(".//span[@data-step-number]")], ["1", "2"])
                self.assertEqual([item.get("data-sequence-number") for item in sequence.findall(
                    ".//ol[@class='sequence-line']/li/ol/li[@aria-current='true']")], [str(entry.number)])
                self.assertEqual([line.text for line in sequence.findall(
                    ".//ol[@class='sequence-line']/li/ol/li/div[@class='sequence-start']/small[@data-list-waits]")],
                    ["Starts 1 hour after item 2 is complete"] * (2 if current == 1 else 1))
                control = sequence.find(".//ol[@class='sequence-line']/li/ol/li/div[@data-start-delay]")
                if current == 2:
                    assert control is not None
                    self.assertEqual(control.findtext("span"), "Starts")
                    self.assertEqual(control.findall("span")[-1].text, "after item 2")
                    self.assertEqual(control.findtext("select/option[@selected]"), "1 hour later")
                    self.assertEqual([(option.get("value"), option.text, option.get("selected"))
                                      for option in control.findall("select/option")], [
                        ("0", "At once", None), ("1", "1 hour later", "selected"), ("24", "1 day later", None),
                        ("48", "2 days later", None), ("168", "1 week later", None), ("custom", "Custom", None)])
                    custom = control.find("span[@data-start-delay-custom]")
                    assert custom is not None
                    self.assertIn("hidden", custom.attrib)
                    self.assertIsNotNone(custom.find("input[@data-start-delay-count]"))
                    self.assertEqual([option.text for option in custom.findall("select/option")],
                                     ["hours", "days", "weeks"])
                else:
                    self.assertIsNone(control)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_sequence_add_buttons_align_and_have_contrast(self) -> None:
        first = self.add("Check the first result", list_records.ItemState.QUEUED, number=1,
                         item_type=list_records.ItemType.ENHANCEMENT)
        second = self.add("Check the second result", number=2)
        third = self.add("Check the parallel result", number=3)
        self.add_after(second, first.number)
        self.add_after(third, first.number)
        _ = self.add("Check the release", number=4)
        probe = r'''
const done=arguments[0];
void (async()=>{
 const result=[],check=(ok,message)=>{if(!ok) result.push(message);};
 const paint=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const box=element=>element.getBoundingClientRect();
 const channels=color=>color.match(/[0-9.]+/g).slice(0,3).map(value=>Number(value)/(color.startsWith('color(') ? 1 : 255));
 const luminance=color=>{
  const [red,green,blue]=channels(color).map(value=>value<=0.04045 ? value/12.92 : ((value+0.055)/1.055)**2.4);
  return 0.2126*red+0.7152*green+0.0722*blue;
 };
 const contrast=(first,second)=>{
  const colors=[luminance(first),luminance(second)];
  return (Math.max(...colors)+0.05)/(Math.min(...colors)+0.05);
 };
 try{
  const row=document.querySelector('[data-list-item][data-number="2"]');
  row.querySelector('.list-toggle').click();
  const section=await new Promise((resolve,reject)=>{
   const observer=new MutationObserver(read);
   const timer=setTimeout(()=>{observer.disconnect();reject(new Error('The Sequence did not load.'));},5000);
   function read(){
    const sequence=row.querySelector('[data-sequence]');
    if(sequence){observer.disconnect();clearTimeout(timer);resolve(sequence);}
   }
   observer.observe(row,{childList:true,subtree:true});
   read();
  });
  await document.fonts.ready;
  await paint();
  const steps=[...section.querySelectorAll('.sequence-step')];
  const frame=section.querySelector('.sequence-scroll');
  const parallel=steps.map(step=>step.querySelector('[data-sequence-add="related"]'));
  const after=steps.map(step=>step.querySelector('[data-sequence-add="after"]'));
  check(frame.tabIndex===0 && (frame.getAttribute('aria-label') || frame.getAttribute('aria-labelledby')),
   'The scroll area has a name and takes focus.');
  check(steps.every((step,i)=>box(parallel[i]).bottom<=box(step.querySelector('ol')).top &&
   box(after[i]).left>=box(step.querySelector('ol')).right),'The label and arrow have separate buttons.');
  if(innerWidth===390) check(frame.scrollWidth>frame.clientWidth,'The narrow view scrolls horizontally.');
  const buttons=[...section.querySelectorAll('[data-sequence-add]')];
  const tops=()=>parallel.map(button=>box(button).top);
  const aligned=()=>tops()[0]===tops()[1];
  const card=getComputedStyle(section.closest('[data-detail]>td')).backgroundColor;
  const touch=matchMedia('(hover:none)').matches;
  check(touch===(innerWidth===390),'The narrow view is a touch screen and the wide view has a pointer.');
  const drawn=button=>getComputedStyle(button,touch ? '::before' : null);
  const ratios=buttons.map(button=>{
   const style=drawn(button);
   return [contrast(style.borderTopColor,card),contrast(style.borderTopColor,style.backgroundColor)];
  });
  check(steps.map(step=>step.querySelector('ol').children.length).join()==='1,2','The steps have one and two items.');
  check(box(steps[0]).left<box(steps[1]).left && aligned(),'The label buttons share the same top in the row.');
  check(ratios.flat().every(ratio=>ratio>=3),'Each border has at least 3:1 contrast against both backgrounds.');
  const here=section.querySelector('.sequence-here'),item=here.closest('.sequence-item');
  const unlink=item.querySelector('[data-unlink-item]');
  for(const button of [...buttons,unlink]){
   const style=drawn(button),border=2*parseFloat(style.borderTopWidth);
   const size=parseFloat(style.width)+(style.boxSizing==='border-box' ? 0 : border);
   check(border===2 && size===22 && box(button).width===(touch ? 44 : 22) &&
    (!touch || getComputedStyle(button).borderTopWidth==='0px'),'The drawn box is 22 pixels wide: '+[size,box(button).width]);
  }
  check(box(here.parentElement).height<20,'Unlink does not make the top row taller: '+box(here.parentElement).height);
  const edge=box(item.querySelector('.sequence-details')).right,rest=box(here).right;
  unlink.focus({preventScroll:true});
  check(getComputedStyle(unlink).opacity==='1' && box(here).right===rest,'Unlink shows and the label does not move.');
  check(touch ? getComputedStyle(here).opacity==='1' && rest<=box(unlink).left+11 && Math.abs(box(unlink).right-11-edge)<1 :
   getComputedStyle(here).opacity==='0' && Math.abs(rest-edge)<1 && Math.abs(box(unlink).right-edge)<1,
   'The label and Unlink end at the edge of the content: '+[rest,box(unlink).left,box(unlink).right,edge]);
  unlink.blur();
  check(getComputedStyle(here).opacity==='1','The label shows at rest.');
  const sample=document.createElement('span');
  sample.style.color='var(--hover)';section.append(sample);
  const surface=getComputedStyle(section.querySelector('.sequence-frame')).backgroundColor;
  const cardColors=[getComputedStyle(item).backgroundColor,getComputedStyle(sample).color];
  const owner=item.querySelector('.sequence-owner'),number=item.querySelector('.list-number-reference');
  check(Math.abs(box(owner).left-box(number).right-8)<0.01,'The owner starts 8 px after the number.');
  for(const entry of section.querySelectorAll('.sequence-item')){
   const label=entry.querySelector('.list-state'),edge=getComputedStyle(label,'::before');
   check(edge.borderLeftWidth==='3px' && edge.borderLeftColor===getComputedStyle(label).color &&
    contrast(edge.borderLeftColor,surface)>=3,
    'The edge matches the state label and has 3:1 contrast. '+entry.dataset.sequenceNumber);
   const icon=getComputedStyle(entry.querySelector('.list-type svg')).color;
   check(cardColors.every(color=>contrast(icon,color)>=3),'The type icon has 3:1 contrast. '+icon);
  }
  const texts=[[here,cardColors],[number,cardColors],[section.querySelector('.sequence-toggle'),[surface]]].flatMap(([element,colors])=>
   colors.map(color=>contrast(getComputedStyle(element).color,color)));
  sample.remove();
  check(texts.every(ratio=>ratio>=4.5),'The blue text has at least 4.5:1 contrast: '+texts);
  const line=getComputedStyle(steps[0],'::before'),head=getComputedStyle(steps[0],'::after');
  const paper=channels(surface),shade=channels(line.backgroundColor).map((value,i)=>
   value*line.opacity+paper[i]*(1-line.opacity));
  const arrow=contrast('color(srgb '+shade.join(' ')+')',surface);
  check(arrow>=3.2 && head.borderLeftColor===line.backgroundColor && head.opacity===line.opacity,
   'The arrow has one color with more than 3:1 contrast: '+arrow);
  for(const button of buttons){
   const label=button.getAttribute('aria-label');
   button.focus({preventScroll:true});
   check(button.matches(':focus-visible') && getComputedStyle(button,'::after').content===JSON.stringify(label),
    'The tooltip shows the button label.');
   button.blur();
  }
  const inside=button=>box(button).left>=box(frame).left && box(button).right<=box(frame).left+frame.clientWidth;
  check(inside(after[1]),'The frame shows the entire right button.');
  check(getComputedStyle(item.querySelector('[data-start-delay-choice]')).appearance==='none','The select uses the thin arrow.');
  if(touch){
   frame.scrollLeft=0;
   const heading=box(steps[0].querySelector('.sequence-parallel'));
   check(heading.height===16 && heading.top-box(frame).top===heading.left-box(frame).left,
    'The heading keeps its 16 px line and equal top and left margins.');
   after[0].click();
   await paint();
   check(after[0].getAttribute('aria-expanded')==='true' && inside(after[0]),
    'The frame shows the entire button that opened the picker.');
  }
  parallel[1].click();
  await paint();
  const input=section.querySelector('[data-link-add-input]');
  check(!section.querySelector('[data-link-add]').hidden && aligned(),'The label buttons align when the picker opens.');
  check(document.activeElement===input,'The open picker takes focus.');
  check(frame.contains(input) && box(input).top>=box(parallel[1]).bottom &&
   box(input).left>=box(frame).left && box(input).right<=box(frame).right,
   'The picker opens below the label inside the frame.');
  input.value='release';
  input.dispatchEvent(new Event('input',{bubbles:true}));
  await paint();
  const match=section.querySelector('[data-link-add-number="4"]');
  check(box(match).top>=box(input).bottom && box(match).bottom<=box(frame).bottom,
   'The frame shows the matching item below the input.');
  const background=getComputedStyle(section.querySelector('.sequence-fade')).backgroundImage;
  if(innerWidth===390){
   const fade=Number(background.match(/to left,.*? ([0-9.]+)px\)/)?.[1]);
   const left=box(frame).left+fade,right=box(frame).left+frame.clientWidth-fade;
   check([input,match,steps[1].querySelector('.sequence-label'),steps[1].querySelector('.sequence-item')].every(element=>
    box(element).left>=left && box(element).right<=right),'The fades stay clear of the step: '+[fade,box(input).left-box(frame).left]);
  }else check(background.includes('min(90px, 20%)'),'The wide view keeps its fades.');
  window.sequenceFocus=[];
  frame.addEventListener('focusin', event=>{
   const button=event.target;
   if(!button.matches('[data-unlink-item],[data-sequence-add]')) return;
   if(button.matches(':focus-visible') && button.checkVisibility({opacityProperty:true,visibilityProperty:true}))
    window.sequenceFocus.push(button.hasAttribute('data-unlink-item') ? 'unlink '+button.dataset.unlinkItem :
     button.dataset.sequenceAdd+' '+button.closest('.sequence-step').querySelector('[data-step-number]').textContent);
  });
 }catch(error){result.push(String(error));}
 done(result);
})();
'''
        with self.studio_review_server() as origin:
            browser = self.firefox()
            destination = origin + studio_page.PAGE_PATH

            def pointer(script: str) -> None:
                _ = browser.command("Marionette:SetContext", {"value": "chrome"})
                try:
                    _ = browser.script(script, [])
                finally:
                    _ = browser.command("Marionette:SetContext", {"value": "content"})

            self.addCleanup(pointer, 'Services.prefs.clearUserPref("ui.primaryPointerCapabilities")')
            for dark in (False, True):
                for width in (1440, 390):
                    # Firefox uses bits for coarse (1), fine (2) and hover (4).
                    pointer(f'Services.prefs.setIntPref("ui.primaryPointerCapabilities",{1 if width == 390 else 6})')
                    with self.subTest(dark=dark, width=width), browser.page(destination, width, 900, dark=dark):
                        browser.wait_for_load(destination)
                        self.assertEqual(browser.command("WebDriver:ExecuteAsyncScript", {"script": probe, "args": []}),
                                         {"value": []})
                        tab = [{"type": action, "value": "\ue004"} for action in ("keyDown", "keyUp")]
                        reverse = [{"type": "keyDown", "value": "\ue008"}, *tab, {"type": "keyUp", "value": "\ue008"}]
                        for keys, expected in ((reverse, "related"), (tab, "picker")):
                            _ = browser.command("WebDriver:PerformActions", {"actions": [{
                                "type": "key", "id": "keyboard", "actions": keys,
                            }]})
                            self.assertEqual(browser.script("""
const focused=document.activeElement;
if(!focused.closest('.sequence-step')?.querySelector('[data-sequence-number="2"]')) return null;
return focused.hasAttribute('data-link-add-input') ? 'picker' : focused.dataset.sequenceAdd;
""", []), expected)
                        _ = browser.script("""
const input=document.activeElement;
input.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
input.closest('.sequence-scroll').focus();
window.sequenceFocus=[];
""", [])
                        _ = browser.command("WebDriver:PerformActions", {"actions": [{
                            "type": "key", "id": "keyboard", "actions": tab * 16,
                        }]})
                        self.assertEqual(browser.script("return window.sequenceFocus;", []), [
                            "related 1", "unlink 1", "after 1", "related 2", "unlink 2", "unlink 3", "after 2",
                        ])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_sequence_edits_show_the_choice_and_restore_the_controls_on_failure(self) -> None:
        source = self.add("Check the sequence", number=1)
        _ = self.add("Write the reader", number=2)
        self.add_after(source, 2)
        self.browser_action_sequence(WAIT_FOR_LIST_CHANGE + r"""
 const section=recordDetails(row).querySelector('[data-sequence]'),error=section.querySelector('[data-unlink-error]');
 const choice=section.querySelector('[data-start-delay-choice]'),line=choice.closest('[data-start-delay]');
 const custom=line.querySelector('[data-start-delay-custom]'),count=custom.querySelector('input');
 choice.value='custom';choice.dispatchEvent(new Event('change',{bubbles:true}));
 check(document.activeElement===count && count.getBoundingClientRect().width===64 &&
  getComputedStyle(custom).gap==='8px','Custom focuses the count and separates it from the unit.');
 choice.value='1';choice.dispatchEvent(new Event('change',{bubbles:true}));
 check(line.hidden && line.previousElementSibling.textContent.includes('1 hour later'),'The wait changes before the reply.');
 finishPost({reason:'Disk full.'});
 await changed(()=>!line.hidden && !error.hidden);
 check(choice.value==='0' && error.textContent.includes('Disk full.'),'The old wait returns with the failure.');
 const sample=document.createElement('span');
 sample.style.color='var(--error)';
 section.append(sample);
 check(!custom.checkVisibility() && error.checkVisibility() && getComputedStyle(error).color===getComputedStyle(sample).color,
  'The default delay hides the custom fields and shows the failure in the error color.');
 sample.remove();
 section.querySelector('[data-sequence-add]').click();
 const input=section.querySelector('[data-link-add-input]'),add=input.closest('[data-link-add]');
 input.value='#3';
 input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}));
 check(add.hidden && add.previousElementSibling.textContent==='#3','The new item appears before the reply.');
 finishPost({reason:'Link refused.'});
 await changed(()=>!add.hidden && error.textContent.includes('Link refused.'));
 check(input.value==='#3','The failed link keeps the number.');
""", add_item=False)

    def check_open_sequence(self, number: int, sequence: str, steps: str) -> None:
        # Use the real Studio detail with the Sequence from the in-memory records.
        page = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        row = page.index(f'data-number="{number}"')
        start = page.index('<section class="item-sequence"', row)
        end = page.index("</section>", start) + len("</section>")
        self.browser_action_sequence(steps, markup=page[:start] + sequence + page[end:],
                                     add_item=False, open_number=number, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_scheduled_and_plan_icons(self) -> None:
        scheduled = replace(self.add("Run the check", number=1), item_type=list_records.ItemType.SCHEDULED,
                            state=list_records.ItemState.SCHEDULED, related_to=(2,))
        plan = replace(self.add("Plan the checks", number=2), item_type=list_records.ItemType.PLAN)
        entries = [list_page.ListRecord(MORTY.id, item) for item in (scheduled, plan)]
        links = list_page.ListLinks.of_records(entries)[list_records.list_folder_identity(MORTY.id)]
        markup = list_page.sequence_html(entries[0], links.group(scheduled, NOW, model=list_settings.Model.OLD), staff.snapshot(), "secret",
                                         definition=workflow.FIXED)
        self.check_open_sequence(1, markup, """
 const section=recordDetails(row).querySelector('[data-sequence]');
 const clock=section.querySelector('[data-sequence-number="1"] [aria-label="Scheduled"] svg circle');
 const style=getComputedStyle(clock);
 check(style.fill==='none' && style.stroke===style.color && parseFloat(style.strokeWidth)>0 &&
  clock.checkVisibility({opacityProperty:true,visibilityProperty:true}),'The clock outline uses the type color.');
 const plan=section.querySelector('[data-sequence-number="2"] .list-type[aria-label="Plan"]');
 const icon=plan.querySelector('svg.lucide-clapperboard');
 check(plan.getAttribute('aria-description')==='Plan' && plan.tabIndex===0 &&
  icon.getBoundingClientRect().width===16 && icon.getBoundingClientRect().height===16,
  'The Plan card shows a clapperboard with a keyboard tooltip.');
""")

    def completed_prefix_cases(self) -> dict[str, str]:
        first = self.add("First result", list_records.ItemState.DELIVERED, number=1)
        second = self.add("Second result", list_records.ItemState.DELIVERED, number=2)
        current = self.add("Read the results", number=3)
        later = self.add("Later result", list_records.ItemState.DELIVERED, number=4)
        folder = list_records.list_folder_identity(MORTY.id)
        current = replace(current, part_of=1103, blocked_by=(
            list_records.ItemDependency(1, the_list.AFTER_CONDITION),
            list_records.ItemDependency(2, the_list.AFTER_CONDITION),
        ))
        later = replace(later, blocked_by=(list_records.ItemDependency(3, the_list.AFTER_CONDITION),))
        entries = [list_page.ListRecord(MORTY.id, item) for item in (first, second, current, later)]
        edges = list_page.ListLinks.of_records(entries)[folder].sequence.group(3)
        target = sequence_unlinks.SequenceUnlinkTarget(folder, MORTY.id, 3, 2, edges)
        hold = sequence_unlinks.HeldSequenceUnlink("held", target, NOW.timestamp() + 5)
        cases: dict[str, str] = {}
        for case, records, holds in (
            ("missing", [entries[0], *entries[2:]], ()),
            ("held", entries, (hold,)),
            ("complete", [*entries[:2], entries[2]._replace(item=replace(current, state=list_records.ItemState.CLOSED)),
                          entries[3]], ()),
        ):
            links = list_page.ListLinks.of_records(records, {folder: holds})[folder]
            entry = records[-2]
            cases[case] = list_page.sequence_html(entry, links.group(entry.item, NOW, model=list_settings.Model.OLD),
                                                  staff.snapshot(), "secret", definition=workflow.FIXED)
        return cases

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_completed_prefix_words(self) -> None:
        for case, markup in self.completed_prefix_cases().items():
            with self.subTest(case=case):
                self.check_open_sequence(3, markup, """
 const stack=recordDetails(row).querySelector('[data-sequence-stack]');
 const label=stack.querySelector('.sequence-label').textContent;
 const count=stack.querySelector('b').textContent;
 const action=stack.querySelector('.sequence-toggle').textContent;
 switch(CASE){
  case 'missing':
   check(!stack.checkVisibility(),'A missing item keeps the first step open.');
   break;
  case 'held':
   check(stack.checkVisibility() && label==='Step 1' && count==='1 item' && action==='Show the completed step ›',
    'The first step excludes the held item.');
   break;
  case 'complete':
   check(stack.checkVisibility() && count==='4 items' && action==='Hide the 3 completed steps ‹',
    'The open stack counts every item.');
 }
""".replace("CASE", json.dumps(case)))

    def test_completed_prefix_uses_only_visible_items_and_opens_for_the_current_item(self) -> None:
        for case, markup in self.completed_prefix_cases().items():
            with self.subTest(case=case):
                section = sequence_section(markup)
                heading = section.find("h3")
                assert heading is not None
                self.assertEqual("".join(heading.itertext()),
                                 "Sequence · step 2 of 3 · part of plan #1103")
                stack = section.find(".//button[@data-sequence-stack]")
                assert stack is not None
                if case == "missing":
                    self.assertIn("hidden", stack.attrib)
                    self.assertEqual(section.findall(".//li[@data-completed]"), [])
                    self.assertIn("#2 not found", markup)
                elif case == "held":
                    self.assertEqual(stack.get("aria-expanded"), "false")
                    self.assertEqual(len(section.findall(".//li[@data-completed]")), 1)
                    self.assertEqual([label.text for label in section.findall(".//span[@class='sequence-now']")],
                                     [None, " · now", None])
                    hidden = section.find(".//*[@data-sequence-number='2']")
                    assert hidden is not None
                    self.assertIn("hidden", hidden.attrib)
                else:
                    self.assertEqual(stack.get("aria-expanded"), "true")
                    self.assertTrue(all("hidden" not in step.attrib for step in section.findall(".//li[@data-completed]")))
                    self.assertNotIn("· now", "".join(section.itertext()).lower())

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_completed_steps_and_scroll_survive_a_detail_refresh(self) -> None:
        first = self.add("First result", list_records.ItemState.DELIVERED, number=1)
        other = self.add("Parallel result", list_records.ItemState.DELIVERED, number=2)
        done = self.add("Verify both results", number=3)
        self.add_after(done, first.number, other.number)
        _ = the_list.close(MORTY.id, done.id, "Both results passed.", source="morty")
        for number in range(4, 10):
            self.add_after(self.add(f"Stage {number}", number=number), number - 1)
        for number in range(10, 18):
            self.add_after(self.add(f"Parallel check {number}", number=number), 9)
        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        _ = the_list.update(MORTY.id, "L17", {"title": "Updated check"}, source="morty")
        fresh = self.render_card_fixture(root, include_counts=False).decode()
        steps = r"""
 const paint=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const group=()=>recordDetails(document.querySelector('[data-number="17"]')).querySelector('[data-sequence]');
 const frame=()=>group().querySelector('.sequence-scroll');
 const stack=()=>group().querySelector('button[data-sequence-stack]');
 const shown=()=>[1,2,3].filter(number=>
  group().querySelector('[data-sequence-number="'+number+'"]').getClientRects().length).length;
 await paint();
 const area=frame().getBoundingClientRect(),card=group().querySelector('[aria-current="true"]').getBoundingClientRect();
 check(area.height<=640 && frame().scrollLeft>0 && frame().scrollTop>0,'The frame scrolls on both axes.');
 check(area.left<=card.left && area.right>=card.right && area.top<=card.top && area.bottom>=card.bottom,
  'The frame shows the current card.');
 const faded=edge=>getComputedStyle(group().querySelector('.sequence-fade')).getPropertyValue('--'+edge).trim();
 check(faded('bottom')==='transparent' && faded('right')==='transparent','No fade covers the last card.');
 const fade=group().querySelector('.sequence-fade').getBoundingClientRect();
 check(frame().offsetWidth>frame().clientWidth && fade.left===area.left && fade.top===area.top &&
  fade.right===area.left+frame().clientWidth && fade.bottom===area.top+frame().clientHeight,
  'The fade covers the cards up to both scroll bars.');
 frame().scrollTo(0,0);
 await paint();
 check(faded('bottom')!=='transparent' && faded('right')!=='transparent','Fades show more cards below and to the right.');
 check(shown()===0 && stack().getAttribute('aria-expanded')==='false','Completed steps start folded.');
 const step=group().querySelector('.sequence-step:not([hidden])'),heading=step.querySelector('.sequence-parallel');
 const label=stack().querySelector('.sequence-label'),place=element=>element.getBoundingClientRect();
 check(matchMedia('(hover:none)').matches && place(label).top===place(heading).top && place(label).height===place(heading).height &&
  getComputedStyle(label).lineHeight===getComputedStyle(heading).lineHeight,'The headings of the pile and of the steps are level.');
 // The two back sheets of the pile rise 14 pixels above it.
 check(place(stack().querySelector('.sequence-pile')).top-14===place(step.querySelector('ol')).top,'The pile starts level with the cards.');
 const words=group().innerText.toLowerCase().replace(/\s+/g,' ');
 for(const text of ['steps 1 to 2','3 items','delivered and closed','show the 2 completed steps ›','step 3 · now'])
  check(words.includes(text),text);
 stack().click();
 await paint();
 check(shown()===3 && stack().getAttribute('aria-expanded')==='true' &&
  stack().innerText.includes('Hide the 2 completed steps ‹'),'One press shows both steps.');
 const old=frame();
 refreshMarkup=FRESH_PAGE;
 old.scrollTo(97,83);
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 await paint();
 check(!old.isConnected && group().innerText.includes('Updated check'),'The refreshed detail replaces the frame.');
 check(frame().scrollLeft===97 && frame().scrollTop===83 && shown()===3 && stack().getAttribute('aria-expanded')==='true',
  'The refresh keeps both scroll positions and the open stack.');
 const kept=frame();
 kept.scrollTo(61,47);
 await paint();
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 await paint();
 check(frame()===kept && kept.scrollLeft===61 && kept.scrollTop===47,
  'A refresh that moves the same detail keeps both scroll positions.');
 stack().click();
 await paint();
 check(shown()===0 && stack().getAttribute('aria-expanded')==='false','A second press hides the completed steps.');
"""
        self.browser_action_sequence(steps.replace("FRESH_PAGE", json.dumps(fresh).replace("</", "<\\/")),
                                     reduced_motion=True, add_item=False, markup=initial, open_number=17,
                                     window_size=(1100, 900))

    def check_add_box_in_completed_step(self, completed: range, open_number: int, before: str, after: str) -> None:
        """Open the add box in the step of the first completed item, complete the items and refresh the page."""
        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        for number in completed:
            _ = the_list.update(MORTY.id, f"L{number}", {"state": list_records.ItemState.DELIVERED}, source="morty")
        fresh = self.render_card_fixture(root, include_counts=False).decode()
        steps = r"""
 const paint=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const group=()=>recordDetails(document.querySelector('[data-number="OPEN_NUMBER"]')).querySelector('[data-sequence]');
 const frame=()=>group().querySelector('.sequence-scroll');
 const step=()=>group().querySelector('[data-sequence-number="BOX_NUMBER"]').closest('.sequence-step');
 const add=()=>group().querySelector('[data-link-add]'),input=()=>add().querySelector('input');
 const boxLeft=()=>add().getBoundingClientRect().left-frame().getBoundingClientRect().left;
 const old=frame();
 step().querySelector('[data-sequence-add="after"]').click();
 input().value='release';input().blur();
""".replace("OPEN_NUMBER", str(open_number)).replace("BOX_NUMBER", str(completed.start)) + before + r"""
 refreshMarkup=FRESH_PAGE;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 await paint();
 check(frame()!==old && step().hasAttribute('data-completed'),'The refresh shows that the step is complete.');
 check(step().contains(add()) && input().checkVisibility() && input().value==='release' &&
  step().querySelector('[data-sequence-add="after"]').getAttribute('aria-expanded')==='true',
  'The add box and its word stay in the same step.');
 check(group().querySelector('[data-sequence-stack]').getAttribute('aria-expanded')==='true','The stack is open.');
""".replace("FRESH_PAGE", json.dumps(fresh).replace("</", "<\\/")) + after
        self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=initial,
                                     open_number=open_number, window_size=(1100, 900))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_add_box_stays_in_its_step_when_the_step_completes(self) -> None:
        for number in range(1, 8):
            _ = self.add(f"Parallel check {number}", number=number)
        self.add_after(self.add("Read the checks", number=8), *range(1, 8))
        self.add_after(self.add("Publish the checks", number=9), 8)
        self.check_add_box_in_completed_step(range(1, 8), 9, r"""
 old.scrollTo(0,old.scrollHeight);
 await paint();
 const top=old.scrollTop;
 check(top>0 && top===old.scrollHeight-old.clientHeight,'The frame is at its end.');
""", r"""
 // The completed cards are shorter, so the end of the frame can be nearer.
 const end=frame().scrollHeight-frame().clientHeight;
 check(end>0 && frame().scrollTop===Math.min(top,end),'The scroll place stays: '+[top,frame().scrollTop,end]);
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_add_box_keeps_its_place_when_folded_steps_open(self) -> None:
        for number in range(1, 9):
            item = self.add(f"Stage {number}", number=number)
            if number > 1:
                self.add_after(item, number - 1)
        for number in (1, 2):
            _ = the_list.update(MORTY.id, f"L{number}", {"state": list_records.ItemState.DELIVERED}, source="morty")
        self.check_add_box_in_completed_step(range(3, 4), 8, r"""
 check(group().querySelector('[data-sequence-stack]').getAttribute('aria-expanded')==='false','Two steps are folded.');
 old.scrollTo(100,0);
 await paint();
 const left=boxLeft();
 check(old.scrollLeft===100 && left>0 && left<old.clientWidth,'The frame shows the box: '+[old.scrollLeft,left]);
""", r"""
 check(Math.abs(boxLeft()-left)<1,'The box stays at its place on the screen: '+[left,boxLeft()]);
""")
