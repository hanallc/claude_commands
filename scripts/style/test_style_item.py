"""Check the team item with a private List and a ticket ledger."""

import io
import os
import shlex
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from typing import NamedTuple
from unittest.mock import patch

from scripts.list_stop import admission
from scripts.production import list_records, list_settings, owner_work, session_work, staff, the_list, unit_queue_map
from scripts.production.staff_test_support import fixture_list_producer, fixture_member, recorded_unit
from scripts.production.work_read import WorkAction, WorkCase
from scripts.style import rules, style_item, style_ledger, style_plan
from scripts.style.ledger_test_support import LedgerTestCase, ticket_owner_id


class Team(NamedTuple):
    keeper: staff.StaffId
    owner: staff.StaffId
    rule_id: str
    tickets: style_ledger.Ledger


class StyleItemTests(LedgerTestCase):
    def move(self, keeper: staff.StaffId, owner: staff.StaffId) -> None:
        admission.prepare()
        list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
        unit_queue_map.save(owner, ())

    def team(self, *, moved: bool = True) -> Team:
        os.environ["UNIT_QUEUE_STATE_DIR"] = str(self.root / "queues")
        unit_queue_map.state_root().mkdir()
        owner = staff.StaffId(ticket_owner_id("names"))
        rule_id = self.rule("read")
        tickets = self.ledger()
        tickets.set_tip(self.initial_tip, "main")
        for ticket in ("1", "2"):
            tickets.ticket_add(ticket, owner, "read", "names", "crates/alpha",
                                    list(self.sources[:2]), [rule_id])

        keeper = fixture_list_producer().id
        if moved:
            self.move(keeper, owner)
            tickets.style_counts.refresh(owner, start=True)
        return Team(keeper, owner, rule_id, tickets)

    def test_one_item_tracks_the_team(self) -> None:
        keeper, owner, rule_id, tickets = self.team()
        item, = the_list.records(keeper)
        self.assertEqual((item.title, item.owner, item.item_type, item.state, item.eta, item.latest_status),
                         ("Style tickets", owner, list_records.ItemType.TASK, list_records.ItemState.WORKING,
                          list_records.EtaStatus.NO_ETA_YET, "0 open, 0 merged, 0 dropped"))
        tickets.style_counts.refresh(owner, start=True)
        self.assertEqual(the_list.records(keeper), [item])
        row, = owner_work.read(owner)
        self.assertEqual((row.item.id, row.case, row.action), (item.id, WorkCase.STYLE, WorkAction.TAKE_STYLE_TICKETS))
        instructions = session_work.text(staff.snapshot().by_id(owner))
        self.assertIn("take-style-tickets", instructions)
        self.assertIn("For 'take-style-tickets', run the refill of docs/direct/style_unit.md.", instructions)

        other = staff.StaffId(ticket_owner_id("values"))
        store = list_records.item_store(fixture_member("producer", name="former-keeper").id)
        with store.locked():
            the_list.save_item(store, replace(item, owner=other, title="Fix the report", tags=(),
                                              item_type=list_records.ItemType.BUG))
        bug, = owner_work.read(other)
        self.assertEqual((bug.item.id, bug.action), (item.id, WorkAction.CONTINUE))

        with tickets.selection_write():
            with self.assertRaisesRegex(RuntimeError, "Undo the selection"), tickets.selection_effect():
                with tickets.selection_write():
                    tickets.ticket_assign("1", "main")
                raise RuntimeError("Undo the selection")
        self.assertEqual(list_records.load(keeper, item.id).latest_status, item.latest_status)

        with tickets.selection_write():
            self.assertIsNone(tickets.assign_refill_ticket("1", "main"))
        self.assertEqual(list_records.load(keeper, item.id).latest_status, "1 open, 0 merged, 0 dropped")
        for path in self.sources[:2]:
            self.record(rule_id, path, self.initial_tip, ticket="1")
        tickets.ticket_checkpoint("1", self.initial_tip)
        _ = tickets.ticket_merge("1")
        self.assertEqual(list_records.load(keeper, item.id).latest_status, "0 open, 1 merged, 0 dropped")
        tickets.ticket_drop("2")
        self.assertEqual([(row.id, row.latest_status) for row in the_list.records(keeper, include_closed=True)],
                         [(item.id, "0 open, 1 merged, 1 dropped")])
        for database, status in ((None, "0 open, 0 merged, 0 dropped"),
                                 (style_ledger.ledger_location(self.repo).database, "0 open, 1 merged, 1 dropped")):
            self.assertEqual(style_item.publish_in_stop(owner, database).latest_status, status)

    def test_failed_write_keeps_the_assignment(self) -> None:
        keeper, owner, _, tickets = self.team()
        errors = io.StringIO()
        with redirect_stderr(errors), patch.object(the_list, "save_item", side_effect=OSError("disk full")):
            tickets.ticket_assign("1", "main")
        self.assertEqual(errors.getvalue().splitlines(), [f"style tickets for {owner}: disk full"])
        self.assertEqual(tickets.ticket_get("1")["state"], "assigned")
        tickets.ticket_drop("2")
        item, = the_list.records(keeper)
        self.assertEqual(item.latest_status, "1 open, 0 merged, 1 dropped")

        tickets.ticket_add("3", owner, "read", "names", "crates/beta", list(self.sources[2:]), [self.rule("beta")])
        stop = admission.StopRecord("style", admission.StopState.STOPPED, self.root / "backup")
        admission.write(stop)
        try:
            with redirect_stderr(io.StringIO()) as stopped:
                tickets.ticket_drop("1")
        finally:
            admission.write(replace(stop, state=admission.StopState.RELEASED))
        self.assertEqual(stopped.getvalue().splitlines(), [f"style tickets for {owner}: the List is stopped"])
        self.assertEqual(tickets.ticket_get("1")["state"], "dropped")
        tickets.ticket_drop("3")
        self.assertEqual(list_records.load(keeper, item.id).latest_status, "0 open, 0 merged, 3 dropped")

    def test_mac_count_goes_to_natedev(self) -> None:
        keeper, owner, _, tickets = self.team(moved=False)
        calls, fake = self.root / "calls", self.root / "ssh"
        _ = fake.write_text("""#!/bin/sh
if [ "$OFFLINE" = yes ]; then echo "natedev unavailable" >&2; exit 255; fi
for word; do :; done
printf '%s\\n' "$word" >> "$CALLS"
""")
        fake.chmod(0o700)
        os.environ.update({"ZONE_SSH": str(fake), "CALLS": str(calls), "OFFLINE": "yes"})
        with patch.object(staff, "is_owner", return_value=False):
            with redirect_stderr(io.StringIO()) as errors:
                tickets.ticket_assign("1", "main")
            self.assertEqual(errors.getvalue(), "style_item: natedev: natedev unavailable. The result is not known. " +
                                                "Read the record before you repeat the command.\n")
            self.assertEqual(tickets.ticket_get("1")["state"], "assigned")
            os.environ["OFFLINE"] = "no"
            with redirect_stderr(io.StringIO()) as errors:
                tickets.style_counts.refresh(owner, start=True)
                tickets.ticket_drop("2")
            self.assertEqual(errors.getvalue(), "")
        sent = [shlex.split(line) for line in calls.read_text().splitlines()]
        start, change = [line[line.index("$HOME/.claude/scripts/style/style_item.py") + 1:] for line in sent]
        self.assertEqual([start, change], [[owner, "1 open, 0 merged, 0 dropped", "start"],
                                           [owner, "1 open, 0 merged, 1 dropped"]])

        self.assertEqual(style_item.main(start), 0)
        self.assertEqual(the_list.records(keeper), [])
        self.move(keeper, owner)
        self.assertEqual(style_item.main(change), 0)
        self.assertEqual(the_list.records(keeper), [])
        for arguments in (start, change):
            self.assertEqual(style_item.main(arguments), 0)
            item, = the_list.records(keeper)
            self.assertEqual((item.owner, item.latest_status), (owner, arguments[1]))

    def test_withdrawal_and_checkpoint_restoration(self) -> None:
        os.environ["UNIT_QUEUE_STATE_DIR"] = str(self.root / "queues")
        unit_queue_map.state_root().mkdir()
        tickets, _, _, _, _ = self.withdrawn_checkpointed_ticket()
        owner = staff.StaffId(ticket_owner_id("names"))
        keeper = fixture_list_producer().id
        self.move(keeper, owner)
        tickets.style_counts.refresh(owner, start=True)
        item, = the_list.records(keeper)
        tickets.ticket_add("2", owner, "read", "names", "crates/beta", list(self.sources[2:]), [self.rule("beta")])
        rule_file = self.rule_dir / "beta.md"
        _ = rule_file.write_text(rule_file.read_text() + "Check the new name.\n")
        _ = tickets.withdraw_superseded({rule.rule_id: rule for rule in rules.load_rules(self.repo)})
        self.assertEqual(list_records.load(keeper, item.id).latest_status, "0 open, 0 merged, 2 dropped")
        tickets.ticket_restore_checkpoint("1")
        self.assertEqual(list_records.load(keeper, item.id).latest_status, "1 open, 0 merged, 1 dropped")

    def test_unmoved_team_keeps_its_ledger_only(self) -> None:
        keeper, owner, _, tickets = self.team(moved=False)
        folder = list_records.folder(keeper)
        before = list(folder.glob("*"))
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            tickets.style_counts.refresh(owner, start=True)
            tickets.ticket_assign("1", "main")
            tickets.ticket_drop("2")
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(list(folder.glob("*")), before)

        os.environ["STYLE_TEST_SELECTION_SOURCE"] = "rust"
        worktree = self.root / "names"
        _ = recorded_unit("sample-style", "names", worktree, self.repo / ".fixture-style-production.md", plan="plan.md")
        self.move(keeper, owner)
        wrong = self.root / "other.md"
        _ = wrong.write_text("### Phase 1 status: todo\n")
        with self.assertRaisesRegex(style_ledger.LedgerError, "--plan must be the unit worktree's own copy"):
            _ = style_plan.next_phase("names", wrong, self.repo)
        self.assertEqual(the_list.records(keeper), [])
        plan = worktree / "plan.md"
        _ = plan.write_text("### Phase 1 repair status: todo\n")
        self.assertIsInstance(style_plan.next_phase("names", plan, self.repo), style_plan.RepairFirst)
        item, = the_list.records(keeper)
        self.assertEqual((item.owner, item.latest_status), (owner, "1 open, 0 merged, 1 dropped"))

        # The Mac has no map. natedev gets the count and decides.
        unit_queue_map.map_path(owner).unlink()
        with (patch.object(staff, "snapshot", return_value=staff.snapshot()),
              patch.object(staff, "is_owner", return_value=False),
              patch.object(staff, "record_command", return_value=0) as send):
            self.assertIsInstance(style_plan.next_phase("names", plan, self.repo), style_plan.RepairFirst)
        send.assert_called_once_with(style_item.__file__, [owner, "1 open, 0 merged, 1 dropped", "start"], style_item.main)
