"""Test the staff references used by Review proposals."""
from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from scripts.agents.remote import local_machine
from scripts.production import proposal_issue, staff
from scripts.production.issues import Issue
from scripts.production.staff_test_support import fixture_runtime_id
from scripts.review_links import review_items, review_save_bug


class ReviewSourceReadTests(unittest.TestCase):
    def test_a_guard_reports_recovery_after_a_read(self) -> None:
        path = Path('/fixture/change.md')
        sources = review_items.ReviewSourceStamps(recover_failures=True)
        def deny_read() -> None:
            raise PermissionError('The file is unreadable.')

        with (mock.patch.object(review_save_bug, 'failed_sources', return_value={str(path)}),
              mock.patch.object(review_save_bug, 'source_loaded') as loaded):
            with review_items.guard_source(path, sources, reports_load=True):
                deny_read()
            with review_items.guard_source(path, sources):
                pass
            loaded.assert_not_called()
            with review_items.guard_source(path, sources, reports_load=True):
                pass
            loaded.assert_called_once_with(str(path))


    def test_only_the_failed_read_stage_can_clear_a_load(self) -> None:
        path = Path("/fixture/change.md")
        sources = review_items.ReviewSourceStamps(recover_failures=True)
        with (mock.patch.object(review_save_bug, "failed_sources", return_value={
                "details: /fixture/change.md (C7)", "change routing: /fixture/change.md"}),
              mock.patch.object(review_save_bug, "source_loaded") as loaded):
            sources.loaded(path, "C7", stage="summary")
            sources.loaded(path, "C7")
            with review_items.guard_source(path, sources, reports_load=True):
                pass
            loaded.assert_not_called()
            sources.loaded(path, "C7", stage="details")
            with review_items.guard_source(path, sources, stage="change routing"):
                pass
            self.assertEqual(loaded.call_args_list, [mock.call("details: /fixture/change.md (C7)"),
                                                     mock.call("change routing: /fixture/change.md")])


    def test_a_parsed_row_does_not_clear_an_owner_lookup_failure(self) -> None:
        path = Path("/fixture/change.md")
        sources = review_items.ReviewSourceStamps(recover_failures=True)
        label = "owner lookup: /fixture/change.md (C7)"
        with (mock.patch.object(review_save_bug, "failed_sources", return_value={label}),
              mock.patch.object(review_save_bug, "source_loaded") as loaded):
            sources.loaded(path, "C7")
            loaded.assert_not_called()
            with review_items.guard_record(path, sources, entry="C7", stage="owner lookup"):
                pass
            loaded.assert_called_once_with(label)


class ReviewProposalOwnersTests(unittest.TestCase):
    def test_legacy_name_and_staff_id_share_one_proposer_and_owner(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        doc = folder / "production.md"
        _ = doc.write_text("# Fixture production\n", encoding="utf-8")
        owner_id = staff.StaffId(fixture_runtime_id("proposal-production"))
        unit_id = staff.StaffId(fixture_runtime_id("proposal-unit"))
        owner = staff.StaffRow(owner_id, "showrunner", "production", staff.StaffRoot(), current_session=owner_id,
                               doc=staff.LiveDoc(local_machine(), doc))
        unit = staff.StaffRow(unit_id, "unit", "errors", staff.ReportsTo(owner.id), current_session=unit_id,
                              unit_type=staff.UnitDetails("direct"))
        members = staff.StaffSnapshot((owner, unit))
        issues: list[Issue] = []
        for number, proposer in enumerate((unit.name, unit.id), start=1):
            path = folder / f"proposal-{number}.md"
            _ = path.write_text("# Fixture proposal\n", encoding="utf-8")
            fields = {"proposed_by": [proposer], "proposal_id": [f"P{number}"], "status": ["open"],
                      "tags": ["proposal"], "date_created": ["2026-11-28"]}
            issues.append(Issue(path, fields))

        choices: dict[staff.StaffId, str] = {}
        with mock.patch.object(staff, "snapshot", side_effect=AssertionError("Review already has the staff snapshot")):
            items = review_items.proposal_items(members, (doc,), own=issues, owner_options=choices, zone=ZoneInfo("UTC"))

        self.assertEqual({item.title for item in items}, {"proposal-1", "proposal-2"})
        self.assertEqual({item.source_unit for item in items}, {unit.id})
        self.assertEqual({item.owner for item in items}, {owner.id})
        self.assertEqual(choices, {owner.id: owner.name})

    def test_a_linked_proposal_keeps_its_status_after_its_author_leaves(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        doc = folder / "production.md"
        _ = doc.write_text("# Fixture production\n", encoding="utf-8")
        owner_id = staff.StaffId(fixture_runtime_id("proposal-production"))
        author = staff.StaffId(fixture_runtime_id("proposal-author"))
        members = staff.StaffSnapshot((staff.StaffRow(owner_id, "showrunner", "production", staff.StaffRoot(),
                                                      current_session=owner_id, doc=staff.LiveDoc(local_machine(), doc)),))
        issues: list[Issue] = []
        for status in ("open", "closed"):
            path = folder / f"proposal-{status}.md"
            _ = path.write_text("# Fixture proposal\n", encoding="utf-8")
            issues.append(Issue(path, {"proposed_by": [author], "proposal_id": ["P1"], "status": [status],
                                       "tags": ["proposal"], "date_created": ["2026-11-28"]}))
        zone = ZoneInfo("UTC")
        self.assertEqual(review_items.proposal_items(members, (doc,), own=issues, zone=zone), [])
        linked = review_items.ReviewRecordPaths({issue.path: frozenset({review_items.proposal_record_key(issue.path)})
                                                 for issue in issues})
        items = review_items.proposal_items(members, (doc,), own=issues, selection=linked, zone=zone)
        self.assertEqual({item.title: (item.state, item.owner) for item in items},
                         {"proposal-open": (review_items.ReviewState.OPEN, author),
                          "proposal-closed": (review_items.ReviewState.DONE, author)})

    def test_unknown_or_ambiguous_legacy_name_keeps_its_key(self) -> None:
        first_id = staff.StaffId(fixture_runtime_id("errors-first"))
        second_id = staff.StaffId(fixture_runtime_id("errors-second"))
        first = staff.StaffRow(first_id, "unit", "errors", staff.StaffRoot(), current_session=first_id,
                               unit_type=staff.UnitDetails("direct"))
        second = replace(first, id=second_id, current_session=second_id)
        members = staff.StaffSnapshot((first, second))
        for reference in ("unknown", "errors", first.id):
            with self.subTest(reference=reference):
                issue = Issue(Path("proposal.md"), {"proposed_by": [reference]})
                self.assertEqual(proposal_issue.proposal_proposer(issue, members), reference)
                self.assertEqual(proposal_issue.proposal_owner(issue, members=members), reference)

        issue = Issue(Path("proposal.md"), {"proposed_by": [first.name]})
        self.assertEqual(proposal_issue.proposal_owner(issue, members=staff.StaffSnapshot((first,))), first.id)
        routed = Issue(issue.path, {**issue.fields, "production_id": [second.id]})
        self.assertEqual(proposal_issue.proposal_owner(routed, members=staff.StaffSnapshot((first,))), second.id)
