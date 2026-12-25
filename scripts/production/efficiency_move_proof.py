"""Exercise the nightly commands and the old Review form in a sealed List copy."""
from __future__ import annotations

import html
import io
import json
from collections import Counter
from collections.abc import Callable
from contextlib import redirect_stdout
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlencode

from scripts.list_stop.proof import Proof
from scripts.nightly_review import candidates
from scripts.production import efficiency_move, family_move, list_records, staff, the_list
from scripts.production.list_records import ItemState
from scripts.review_links import change_browser, change_page, efficiency_reviews, list_page, review_items, review_link, send_hold


def command(*arguments: str) -> str:
    with redirect_stdout(io.StringIO()) as output:
        if candidates.main(list(arguments)):
            raise ValueError(f"The nightly command failed {arguments}")
    return output.getvalue().strip()


def after_release(plan: family_move.Plan, proof: Proof, first: str,
                  post_form: Callable[[dict[str, str], dict[str, str]], None], address: tuple[str, int]) -> None:
    keeper = plan.keeper
    ledger = efficiency_move.ledger()
    originals = {path: path.read_bytes() for path in (ledger, efficiency_reviews.path(ledger))}

    def check(label: str, action: Callable[[], bool]) -> None:
        proof.timed(label, action)
        proof.check(f"The ledger and reviews stay the same after {label}",
                    all(path.read_bytes() == data for path, data in originals.items()), 0)

    def same_first() -> bool:
        number, _, line = command("next").partition(" ")
        current = candidates.efficiency_item(number)
        return line == first and current.candidate.line == first and current.path.stem == number

    def page_cards() -> bool:
        cards = Counter(item.key for item in review_items.read(review_link.review_root(), show="all")
                        if item.type is review_items.ReviewType.EFFICIENCY)
        wrong = [row["key"] for row in plan.records if cards[row["key"]] != (row["item"] != family_move.STORED)]
        print(f"Review page cards: {sum(cards.values())} cards, {len(plan.moved())} moved lines, wrong counts: {wrong}")
        return not wrong and sum(cards.values()) == len(plan.moved())

    def stored_cards() -> bool:
        lines = originals[ledger].decode().splitlines()
        faults: list[str] = []
        for row in plan.records:
            if row["item"] != family_move.STORED:
                continue
            key = row["key"]
            line = lines[int(key.rpartition("/")[2])]
            head = efficiency_reviews.split_efficiency_line(line)[0]
            title = head.split(" ", 2)[-1]
            path = list_page.STUDIO_CARD_PATH + "?" + urlencode({"stored-question": key})
            connection = HTTPConnection(*address, timeout=120)
            try:
                connection.request("GET", path)
                with connection.getresponse() as response:
                    page = response.read().decode()
                    if (response.status != 200 or json.dumps(title)[1:-1] not in html.unescape(page)
                            or 'value="answer"' in page):
                        faults.append(key)
            finally:
                connection.close()
        if faults:
            print(f"Invalid stored cards {faults}")
        return not faults

    check("each stored line opens without an answer button", stored_cards)
    check("each moved line is on the Review page one time", page_cards)
    check("next keeps the first candidate", same_first)
    report = ledger.parent / "2099-01-01" / "config.md"
    report.parent.mkdir(exist_ok=True)
    _ = report.write_text("# Show the weekly total\n**Target:** config\n**Gain per week:** 3 min\n")
    initial = {item.path for item in candidates.list_candidates()}

    def created() -> set[Path]:
        return {item.path for item in candidates.list_candidates()} - initial

    def record() -> bool:
        output = command("record", str(report))
        path, = created()
        item = candidates.efficiency_item(path.stem)
        return output.startswith(path.stem + " ") and item.candidate.title == "Show the weekly total" and (
            list_records.load(keeper, path.stem).state is ItemState.NEW)

    check("one new night report", record)
    added = created()
    check("a repeated report", lambda: command("record", str(report)) == "nothing new to record" and created() == added)

    def stored_again(report: Path) -> bool:
        """Read an old report again. Its other findings can be new, but its own finding is a stored line."""
        found = candidates.report_candidates(report.parent.name, candidates.read_lines(report))[0]
        earlier = created()
        output = command("record", str(report))
        items = [candidates.efficiency_item(path.stem).candidate.head for path in created() - earlier]
        print(f"{report.parent.name}/{report.name}: {len(items)} new items for its other findings")
        return found.head not in items and found.title not in output and command("record", str(report)) == "nothing new to record"

    for name in ("2026-09-29/rust.md", "2026-09-29-evening/config.md", "2026-09-29-evening/rust.md", "2026-10-04/config.md"):
        check(f"the stored report {name}", lambda name=name: stored_again(ledger.parent / name))
    rows = iter(row for row in plan.moved() if row.get("state") == ItemState.NEW)

    def outcome(state: str) -> bool:
        row = next(rows)
        number = row["item"]
        identity = f"E{int(row['key'].rsplit('/', 1)[1]) + 1}" if state == "accepted" else number
        reason = "The weekly total needs a second check."
        options = {"accepted": ["--applied", "claude abc123"], "deferred": ["--waiting-why", reason]}
        result = command("outcome", identity, state, *options.get(state, []))
        saved = list_records.load(keeper, number)
        if state == "deferred":
            return (saved.state is ItemState.NEW and saved.record_details[row["key"]].get("waiting_why") == reason
                    and saved.filed_exchanges[-1].question == "Deferred: " + reason)
        ending = efficiency_reviews.split_efficiency_line(result)[2]
        return (saved.state is ItemState.CLOSED and ending.startswith(state)
                and saved.closing_words == f"The efficiency ledger records: {ending}.")

    for state in candidates.OUTCOMES:
        check(f"the {state} outcome", lambda state=state: outcome(state))

    def close() -> bool:
        number = next(rows)["item"]
        before = list_records.load(keeper, number)
        _ = the_list.close(keeper, number, "The work is complete.", source="nate")
        saved = list_records.load(keeper, number)
        return (saved.state is ItemState.CLOSED and saved.closing_words == "The work is complete."
                and saved.record_details == before.record_details and saved.filed_exchanges == before.filed_exchanges)

    def assign() -> bool:
        number = next(rows)["item"]
        before = list_records.load(keeper, number)
        owner = next(member.id for member in staff.active(staff.snapshot(), "showrunner") if member.id != before.owner)
        _ = the_list.update(keeper, number, {"owner": owner}, source="nate")
        saved = list_records.load(keeper, number)
        return (saved.owner == owner and saved.record_details == before.record_details
                and saved.filed_exchanges == before.filed_exchanges)

    def old_form() -> bool:
        row = next(rows)
        key = row["key"]
        before = list_records.load(keeper, row["item"])
        browser = change_page.ReviewBrowser(*change_browser.browser_manifest(change_page.console_folder(review_link.review_root())))
        request = send_hold.new_hold_id()
        post_form({"row": key, "token": change_browser.row_token(browser, key),
                   "outcome": "decline", "feedback": "Keep the labels."}, {send_hold.REQUEST_HEADER: request})
        saved = list_records.load(keeper, before.id)
        notices = [entry.what for entry in saved.log
                   if isinstance(entry.what, list_records.PageFeedback) and entry.what.request == request]
        return (len(notices) == 1 and "nate: Decline" in notices[0].words and "Keep the labels." in notices[0].words
                and saved.record_details == before.record_details and saved.state == before.state)

    check("a close", close)
    check("an owner change", assign)
    check("an old form", old_form)
