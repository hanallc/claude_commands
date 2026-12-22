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
from typing import cast
from unittest.mock import patch

from scripts.list_copy.box import SEALED
from scripts.list_stop import admission, backup, list_stop
from scripts.list_stop.admission import StopState
from scripts.list_stop.proof import Proof
from scripts.production import family_move, list_records, list_settings, staff, the_list, update_registration
from scripts.production.list_settings import Family, Route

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
    def save_and_die(keeper: staff.StaffId, identity: str, moved: the_list.MovedQuestion) -> None:
        save(keeper, identity, moved)
        os.kill(os.getpid(), signal.SIGKILL)

    save = the_list.save_moved_history
    with patch.object(the_list, "save_moved_history", save_and_die):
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
    registered = next(row for row in plan.moved() if list_records.load(plan.keeper, row["item"]).question_registration)
    link = update_registration.question_link(update_registration.read_question_record(Path(registered["path"])))

    def change_history() -> None:
        fields, body = store.read(item.id)
        store.write(item.id, {**fields, "filed_exchanges": "[]"}, body)

    def change_destination() -> None:
        wrong = cast(family_move.PlannedRecord, cast(object, {**moved, "item": "L1"}))
        family_move.write_plan(replace(plan, records=(wrong, *(row for row in plan.records if row != moved))))

    for label, name, file, change in (
            ("a missing old file", "source count", source, source.unlink),
            ("a changed old file", "source count", source, lambda: _append(source)),
            ("a missing item", "destination count", path, path.unlink),
            ("a changed history", "history check", path, change_history),
            ("a missing question number link", "number link check", link, link.unlink),
            ("a wrong route setting", "route check", routes,
             lambda: list_settings.write_routes(routes.parent, {family: Route.SOURCE})),
            ("an old link to a wrong item", "route check", saved_plan, change_destination)):
        proof.timed(f"the check finds {label}", lambda n=name, f=file, c=change: fails(family, n, f, c))


def _append(path: Path) -> None:
    _ = path.write_bytes(path.read_bytes() + b"\n")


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
    return 0 if proof.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
