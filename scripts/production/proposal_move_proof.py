"""Exercise proposal writers after the sealed family move releases the List."""
from __future__ import annotations

import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import date

from scripts.lib.showrunner_state import state_root
from scripts.list_copy.wait import wait_for
from scripts.list_stop import admission, list_stop
from scripts.list_stop.proof import Proof
from scripts.prioritize import renumber, writer_lock
from scripts.production import family_move, list_records, list_settings, proposal_issue, proposal_move, staff, the_list
from scripts.production.issues import Issue
from scripts.production.list_records import ItemState, ItemType, ListReport
from scripts.review_links import change_browser, change_page, review_items, review_link, send_hold
from scripts.style import style_proposals


def ranking_in_flight() -> bool:
    """Start a stop while the ranking command holds admission and waits for the writer lock."""
    # The box copies the vault history and the issues. Read the goals from the same copy.
    goals = renumber.GOALS_PATH
    if not goals.exists():
        _ = goals.write_bytes(subprocess.check_output(
            ["git", "-C", str(goals.parent), "show", f"HEAD:{goals.name}"], timeout=30))

    def stop_list() -> bool:
        with list_stop.list_stop("ranking proof"):
            return admission.is_stopped()

    def gate_closed() -> bool:
        with admission.operation(wait=False) as result:
            return result is admission.Admission.STOPPED

    with ThreadPoolExecutor(max_workers=1) as worker, ExitStack() as lock:
        lock.enter_context(writer_lock.acquire_writer_lock())
        child = subprocess.Popen([sys.executable, renumber.__file__, "--apply"], stdout=subprocess.DEVNULL)
        try:
            root = state_root()
            wait_for("The ranking command did not take admission.",
                     lambda: child.poll() is not None or child.pid in admission.holders(root))
            if child.poll() is not None:
                raise RuntimeError(f"The ranking command ended before the stop with exit {child.returncode}.")
            stop = worker.submit(stop_list)
            wait_for("The List stop did not close the gate.", lambda: stop.done() or gate_closed())
            if stop.done() or child.pid not in admission.holders(root):
                raise RuntimeError("The List stop did not wait for the ranking command.")
            lock.close()
            status = child.wait(timeout=90)
            stopped = stop.result(timeout=list_stop.read_settings().drain_limit)
            if status:
                raise RuntimeError(f"The ranking command ended with exit {status}.")
            with admission.operation(wait=False) as result:
                return stopped and result is admission.Admission.ADMITTED
        finally:
            if child.poll() is None:
                child.kill()
                _ = child.wait(timeout=5)


def after_release(plan: family_move.Plan, proof: Proof,
                  post_form: Callable[[dict[str, str], dict[str, str]], None]) -> None:
    keeper = plan.keeper
    originals = {row["key"]: row["digest"] for row in plan.records}

    def check(label: str, action: Callable[[], bool]) -> None:
        try:
            proof.timed(label, action)
        except Exception as error:
            proof.check(f"{label} failed with {type(error).__name__} {error}", False, 0)
        try:
            files = {key: proposal_move.digest(key, path) for key, path, _ in proposal_move.records()}
            proof.check(f"The proposal files stay the same after {label}", files == originals, 0)
        except OSError as error:
            proof.check(f"Cannot read the files after {label} {error}", False, 0)

    list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
    owner = next(member.id for member in staff.active(staff.snapshot(), "showrunner") if member.id != keeper)
    words = "Show the total for each day."

    def file(title: str) -> Issue:
        return proposal_issue.NewProposal(owner, title, words, {"fields": {"proposed_by": [owner]}},
                                          ItemType.PROPOSAL).file()

    def page_cards() -> bool:
        """Count the cards of each item under its old key and under its List key."""
        cards = Counter(item.key for item in review_items.read(review_link.review_root(), show="all")
                        if item.type is review_items.ReviewType.PROPOSAL)
        wrong: list[str] = []
        opened = 0
        for row in plan.moved():
            item = list_records.load(keeper, row["item"])
            names = {row["key"], *(key for key in cards if key.endswith(f"/{item.id}"))}
            count = sum(cards[key] for key in names)
            is_open = item.state is not ItemState.CLOSED
            opened += is_open
            if count != 1 and (is_open or count):
                wrong.append(f"{item.id} has {count} cards: {row['key']}")
        print(f"Review page cards: {opened} open proposals of {len(plan.moved())}, {len(wrong)} with a wrong count.")
        for line in wrong:
            print(f"  {line}")
        return opened > 0 and not wrong

    def create() -> bool:
        new = proposal_issue.proposal_item(file("Daily totals").path)
        key = f"proposal/{owner}/{new.id}"
        return (isinstance(new.report, ListReport) and new.report.evidence_key == key
                and new.report.words == words and new.state is ItemState.NEW and new.owner == owner
                and key in new.record_details)

    def assign() -> bool:
        new = proposal_issue.proposal_item(file("Assign daily totals").path)
        _ = the_list.update(keeper, new.id, {"owner": keeper}, source="nate")
        assigned = list_records.load(keeper, new.id)
        return assigned.owner == keeper and assigned.record_details == new.record_details and assigned.report == new.report

    def close() -> bool:
        issue = file("Close daily totals")
        new = proposal_issue.proposal_item(issue.path)
        _ = proposal_issue.edit(issue.path, {"status": "closed", "reason": "Use the weekly total."}, date.today())
        closed = list_records.load(keeper, new.id)
        return (closed.state is ItemState.CLOSED and closed.closing_words == "Use the weekly total."
                and closed.record_details == new.record_details)

    def moved_new(exclude: str = "") -> tuple[str, list_records.ListItem]:
        for row in plan.moved():
            if row["item"] == exclude or row.get("state") != ItemState.NEW:
                continue
            item = list_records.load(keeper, row["item"])
            report = list_records.report_with_key(item, row["key"])
            if (isinstance(report, ListReport) and report.kind is list_records.ReportKind.PROPOSAL
                    and row["key"] in item.record_details):
                return row["key"], item
        raise ValueError("The map has no suitable New proposal.")

    def convert() -> bool:
        _, form_item = moved_new()
        _, study_item = moved_new(form_item.id)
        _ = the_list.work_on_now(keeper, study_item.id, "proposal-proof-start")
        report_path = str(family_move.report_path(plan.family))
        facts = the_list.DeliveryFacts("Checked the proposal destinations.", "The sealed List copy.", report_path)
        delivered = the_list.deliver(keeper, study_item.id, facts, source="proposal").item
        proof.check("a delivered proposal", delivered.state is ItemState.DELIVERED
                    and list_records.item_type(delivered) is ItemType.PROPOSAL
                    and the_list.study_report_link(delivered) == report_path, 0)
        _ = the_list.turn_into(keeper, delivered.id, ItemType.ENHANCEMENT, "proposal-proof-turn")
        turned = list_records.load(keeper, delivered.id)
        return (list_records.item_type(turned) is ItemType.ENHANCEMENT
                and turned.record_details == delivered.record_details and turned.report == delivered.report)

    def old_form() -> bool:
        key, current = moved_new()
        folder = change_page.console_folder(review_link.review_root())
        browser = change_page.ReviewBrowser(*change_browser.browser_manifest(folder))
        request = send_hold.new_hold_id()
        post_form({"row": key, "token": change_browser.row_token(browser, key),
                   "outcome": "decline", "feedback": "Keep the labels."}, {send_hold.REQUEST_HEADER: request})
        saved = list_records.load(keeper, current.id)
        notices = [entry.what for entry in saved.log
                   if isinstance(entry.what, list_records.PageFeedback) and entry.what.request == request]
        return (len(notices) == 1 and "nate: Decline" in notices[0].words and "Keep the labels." in notices[0].words
                and saved.record_details == current.record_details and saved.state == current.state)

    def refresh() -> bool:
        for issue, _ in proposal_issue.list_proposals():
            if (issue.value("style_rule") and issue.value("status") == "open"
                    and proposal_issue.GENERATED_START in issue.value("body")
                    and proposal_issue.GENERATED_END in issue.value("body")):
                break
        else:
            issue = proposal_issue.NewProposal(owner, "Style example", proposal_issue.decision_body("One example."),
                {"fields": {"proposed_by": [owner], "style_rule": ["example"], "style_crate": ["proof"],
                            "style_rule_blob": ["first"], "style_count": ["1"]}},
                ItemType.ENHANCEMENT).file()
        _ = proposal_issue.refresh_decision(issue.path, 7, "Seven examples from the proof.", "High", date.today())
        refreshed = proposal_issue.read_proposal(issue.path)
        return "Seven examples from the proof." in refreshed.value("body") and refreshed.value("style_count") == "7"

    def repeat() -> bool:
        # An old decision can name a unit. Only a production repeats a decision, and it must find the declined one.
        productions = staff.active(staff.snapshot(), "showrunner")
        declined, rule, production = next(
            (saved, rule, member.id) for saved, _ in proposal_issue.list_proposals()
            if saved.value("style_rule")
            and isinstance(proposal_issue.decision_answer(saved), proposal_issue.DeclinedDecision)
            for rule in (style_proposals.DecisionKey(saved.value("style_rule"), saved.value("style_crate"),
                                                     saved.value("style_rule_blob")),)
            for member in productions
            if style_proposals.find_decision(saved.path.parent, rule, owner=member.id) == saved.path)
        before = proposal_issue.proposal_item(declined.path)
        created = proposal_issue.create(declined.path, "hana", "Repeat", production, ["style"], rule.rule, rule.crate,
                                        rule.blob, 1, "One more example.", declined.path, date.today(),
                                        initial_fields={}, owner=production)
        return (not created and proposal_issue.proposal_item(declined.path) == before
                and list_records.load(keeper, before.id) == before)

    check("each open proposal is on the Review page one time", page_cards)
    check("a new proposal", create)
    check("an owner change", assign)
    check("a close", close)
    check("Turn into Enhancement", convert)
    check("an old form", old_form)
    check("a style refresh", refresh)
    check("a repeated declined decision", repeat)
    check("the List stop waits for the ranking command", ranking_in_flight)
