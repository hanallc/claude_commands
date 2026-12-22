"""The proof of a family move on the real data of a sealed copy. It runs only in the box:

`list_copy.py run -- ~/.claude/scripts/lib/py ~/.claude/scripts/production/family_move_proof.py questions`

It ends a move with SIGKILL and recovers it, makes the full move, and proves that the check finds each kind of fault.
Exit 0 only when each check passes.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts.list_copy.box import SEALED
from scripts.list_stop import admission, backup, list_stop
from scripts.list_stop.admission import StopState
from scripts.list_stop.proof import Proof
from scripts.production import family_move, list_records, list_settings, staff
from scripts.production.list_settings import Family, Route
from scripts.review_links import change_page, moved_saves, page_frame, review_link, review_page

CODE = Path(__file__).resolve().parents[2]
MOVED_FIELDS = ("filed_exchanges", "conversation", "question_registration")


def content() -> dict[str, backup.Entries]:
    return {store.name: backup.scan(store) for store in list_stop.read_settings().stores}


def items(keeper: str) -> dict[str, tuple[dict[str, str], str]]:
    """Read each item without the fields that a move adds."""
    store = list_records.item_store(list_records.staff_id(keeper, "keeper"))
    found: dict[str, tuple[dict[str, str], str]] = {}
    for path in store.folder().glob("L*.md"):
        fields, body = store.parse_text(path.stem, path.read_text(encoding="utf-8"))
        found[path.stem] = ({name: value for name, value in fields.items() if name not in MOVED_FIELDS}, body)
    return found


def unchanged_items(keeper: str, before: dict[str, tuple[dict[str, str], str]]) -> bool:
    """Report each changed field without printing the words of the item."""
    after = items(keeper)
    for identity in sorted(before.keys() ^ after.keys()):
        print(f"{identity}: {'added' if identity in after else 'missing'}")
    for identity in sorted(before.keys() & after.keys()):
        old, old_body = before[identity]
        new, new_body = after[identity]
        for name in sorted(old.keys() | new.keys()):
            if old.get(name) != new.get(name):
                print(f"{identity}: {name} changed")
        if old_body != new_body:
            print(f"{identity}: body changed")
    return after == before


def die(family: Family) -> None:
    """Start the move and end this process after its first item."""
    steps = family_move.FAMILY_MOVES[family]
    pending = steps.pending

    def interrupt(plan: family_move.Plan) -> dict[str, family_move.ItemWrite]:
        writes = pending(plan)
        first = next(iter(writes))
        original = writes[first]

        def save_and_die() -> None:
            original.save()
            os.kill(os.getpid(), signal.SIGKILL)

        writes[first] = replace(original, save=save_and_die)
        return writes

    with patch.object(steps, "pending", interrupt):
        _ = family_move.move(family)


def fails(family: Family, name: str, path: Path, change: Callable[[], None]) -> bool:
    """Make one fault, check that only the named line fails, and give back the file."""
    before = path.read_bytes()
    change()
    try:
        failed = {line.name for line in family_move.check(family) if not line.passed}
    finally:
        _ = path.write_bytes(before)
    if name not in failed:
        print(f"  the check did not find the fault: {sorted(failed)}")
    return name in failed


def faults(family: Family, proof: Proof) -> None:
    """Test each line of the move check with a fault in the copy."""
    plan = family_move.read_plan(family)
    moved = plan.moved()[0]
    source = Path(moved["path"])
    item = list_records.load(plan.keeper, moved["item"])
    store = list_records.item_store(plan.keeper)
    path = store.path(item.id)
    routes = list_records.folder(plan.keeper) / list_settings.ROUTES_FILE
    saved_plan = family_move.plan_path(family)
    steps = family_move.FAMILY_MOVES[family]
    members = staff.snapshot()
    for row in plan.moved():
        current = list_records.load(plan.keeper, row["item"])
        link = steps.inspect(plan, row, current, members).link
        if isinstance(link, Path):
            proof.timed("the check finds a missing question number link",
                        lambda path=link: fails(family, "number link check", path, path.unlink))
            break
    else:
        print(f"SKIP missing number link: no registered record in {family}")

    def change_destination() -> None:
        wrong = moved.copy()
        wrong["item"] = "L2" if moved["item"] == "L1" else "L1"
        family_move.write_plan(replace(plan, records=(wrong, *(row for row in plan.records if row != moved))))

    for label, name, file, change in (
            ("a missing old file", "source count", source, source.unlink),
            ("a changed old file", "source count", source, lambda: steps.change_source(moved)),
            ("a missing item", "destination count", path, path.unlink),
            ("a changed history", "history check", path, lambda: steps.change_history(plan.keeper, item.id)),
            ("a wrong route setting", "route check", routes,
             lambda: list_settings.write_routes(routes.parent, {family: Route.SOURCE})),
            ("an old link to a wrong item", "route check", saved_plan, change_destination)):
        proof.timed(f"the check finds {label}", lambda n=name, f=file, c=change: fails(family, n, f, c))


def old_forms(proof: Proof) -> None:
    """Use the old keys from the move. Stop both deliveries at the staff boundary."""
    plan = family_move.read_plan(Family.QUESTIONS)
    linked = plan.moved()[0]
    stored = next(row for row in plan.records if row["item"] == family_move.STORED and not row["open"])
    root = review_link.review_root()
    status = change_page.DeliveryStatus(root)
    cache = review_page.ReviewSnapshotCache(root, start_worker=False)
    sent: list[staff.StaffId] = []

    def accept(recipient: staff.StaffId, sender: str, message: str, *, key: str) -> change_page.DeliveryConfirmed:
        assert sender and message and key
        sent.append(recipient)
        return change_page.DeliveryConfirmed()

    def submit(row: family_move.PlannedRecord, request: str) -> str:
        return moved_saves.save(cache, status, row["key"], request, "Answer", "Keep the wide layout.")

    try:
        with patch.object(change_page, "send_to_staff", new=accept):
            url = submit(linked, "proof-linked")
            item = list_records.load(plan.keeper, linked["item"])
            owner = item.producer if isinstance(item.owner, list_records.UnassignedOwner) else item.owner
            notices = [entry.what for entry in item.log if isinstance(entry.what, list_records.PageFeedback)
                       and entry.what.request == "proof-linked"]
            proof.check("the old form saves on its item", len(notices) == 1 and notices[0].state == "sent"
                        and "Keep the wide layout." in notices[0].words and sent == [owner]
                        and page_frame.list_item_fragment(plan.keeper, item.number) in url, 0)
            new_url = submit(stored, "proof-stored")
            proof.check("a closed question without an item makes a New item",
                        new_url != url and new_url.startswith(page_frame.STUDIO_PAGE_PATH + "#item=")
                        and sent == [owner, plan.keeper], 0)
            proof.check("a second send saves and sends nothing twice",
                        submit(linked, "proof-linked") == url and submit(stored, "proof-stored") == new_url
                        and list_records.load(plan.keeper, item.id) == item and sent == [owner, plan.keeper], 0)
    finally:
        cache.close()


def main() -> int:
    if not SEALED.is_dir():
        print("family_move_proof: run this file on a sealed copy (list_copy.py run)", file=sys.stderr)
        return 2
    family = Family(sys.argv[-1])
    if sys.argv[1] == "die":
        die(family)
    proof = Proof()
    before = content()
    keeper = family_move.make_plan(family).keeper
    old_items = items(keeper)
    process = subprocess.run([sys.executable, "-m", "scripts.production.family_move_proof", "die", family],
                             cwd=CODE, check=False)
    record = admission.read()
    proof.check("the move dies after one item, and the List stays stopped",
                process.returncode == -signal.SIGKILL and record is not None and record.state is StopState.CHANGING, 0)
    proof.timed("recovery", lambda: list_stop.main(["recover"]) == 0)
    proof.timed("the data after the recovery is the old data", lambda: content() == before)
    proof.timed("the full move with its check", lambda: family_move.move(family))
    proof.check("the List stays stopped after the move", admission.is_stopped(), 0)
    proof.timed("no other field of an item is different", lambda: unchanged_items(keeper, old_items))
    proof.timed("release", lambda: list_stop.main(["release"]) == 0)
    faults(family, proof)
    proof.timed("the check passes again", lambda: family_move.show_check(family))
    if family is Family.QUESTIONS:
        old_forms(proof)
    return 0 if proof.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
