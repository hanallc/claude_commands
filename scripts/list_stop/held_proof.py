"""The proof of the actions that wait in a List stop, on the real data of a sealed copy. It runs only in the box:

`list_copy.py run --new-base -- /sealed/code/scripts/lib/py /sealed/code/scripts/list_stop/held_proof.py`

In a stop, the proof does a send, an item action and a queue drag on the page, and starts a List tool command.
Then it restarts the page server, and ends the stop with a release. A second round ends it with a restore.
Each action must apply one time after the end of the stop. Then a page read must make the handoff caches again
after a restore. Exit 0 only when each check passes.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from scripts.list_copy import manifest
from scripts.list_copy.box import INSTALLED, SEALED
from scripts.list_copy.inside import LIST_TOOL, PY, PageServer, ScriptedRole, box_browser
from scripts.list_copy.proof import PAGE_ROOT, Checks, Item, Operations, Page, need, wait_for
from scripts.list_stop import admission, list_stop
from scripts.production import list_records, the_list
from scripts.review_links import send_hold

STOP_TOOL = INSTALLED / "scripts/list_stop/list_stop.py"
# A Tell saves one line for each state of its request.
REQUEST = re.compile(r'"request": "([^"]+)"')
SENT = '"state": "sent"'
WAIT_LINE = "The List is stopped. This command waits until the List is released."


def pending_holds() -> int:
    folder = PAGE_ROOT / send_hold.HOLD_FOLDER
    return sum('"pending"' in path.read_text(encoding="utf-8") for path in folder.glob("*.json"))


@dataclass
class Waiting:
    """The List tool command that starts in the stop and waits."""
    item: Item
    words: str
    process: subprocess.Popen[str]


@dataclass(frozen=True)
class Round:
    """The items of one round. Each one exists before the stop, so the backup holds it."""
    tell: Item
    paused: Item
    queue: tuple[Item, ...]
    changed: Item
    tool: Item


class HeldProof:
    def __init__(self, checks: Checks, operations: Operations, page: Page) -> None:
        self.checks: Checks = checks
        self.operations: Operations = operations
        self.page: Page = page

    @property
    def marker(self) -> str:
        return self.operations.marker

    def items(self, name: str) -> Round:
        operations = self.operations
        queue = tuple(operations.add(f"{name} queue {place}") for place in range(3))
        for item in queue:
            _ = operations.member.tool("queue", item.identity)
        return Round(operations.add(f"{name} tell"), operations.add(f"{name} paused", "--mark", "Paused"), queue,
                     operations.add(f"{name} changed"), operations.add(f"{name} tool"))

    def held(self, name: str, press: Callable[[int], None]) -> None:
        """Press one page action in the stop. The page stays open until the server saves it as a pending hold."""
        with self.checks.step(f"{name}: the server holds the page action in the stop"):
            press(pending_holds())

    @staticmethod
    def saved(before: int) -> None:
        wait_for("the server saved no pending hold", lambda: pending_holds() > before)

    def drag(self, items: Round, before: int) -> None:
        member = self.operations.member.row.id
        moved = items.queue[-1]
        with self.page.open(""):
            self.page.press('[data-studio-view-button="org-chart"]')
            self.page.press(f'[data-org-person="{member}"]')
            self.page.wait("the row has no grip", f"""
                const grip = document.querySelector('[data-org-row="{moved.identity}"] [data-org-grip]');
                if (!grip) return false;
                grip.focus();
                grip.dispatchEvent(new KeyboardEvent('keydown', {{key: 'ArrowUp', bubbles: true}}));
                return true;""")
            self.saved(before)

    def tell(self, item: Item, words: str, before: int) -> None:
        with self.page.item(item):
            self.page.type(item, words)
            self.page.press_action(item, "tell")
            self.saved(before)

    def unpause(self, item: Item, before: int) -> None:
        with self.page.item(item):
            self.page.press_action(item, "unpause")
            self.saved(before)

    def start_tool(self, item: Item, words: str) -> Waiting:
        member = self.operations.member.row
        process = subprocess.Popen(
            [str(PY), str(LIST_TOOL), "update", "--id", item.identity, "--latest-status", words],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env={**os.environ, "CLAUDE_CODE_SESSION_ID": member.current_session})
        return Waiting(item, words, process)

    def run(self, name: str, finish: str) -> None:
        """One stop with waiting actions, a server restart, then the `finish` command of `list_stop.py`."""
        items = self.items(name)
        before = self.operations.queue_order()
        moved = items.queue[-1].identity
        expected = list(before)
        place = expected.index(moved)
        expected[place - 1], expected[place] = expected[place], expected[place - 1]
        old_status = items.changed.record.latest_status
        new_status, told = f"Changed {name} {self.marker}", f"Told {name} {self.marker}"
        with self.checks.step(f"{name}: the stop and its change"):
            with list_stop.list_stop("held proof") as stop:
                stop.back_up()
                stop.start_change()
                _ = self.operations.member.tool("update", "--id", items.changed.identity,
                                                "--latest-status", new_status)
                stop.start_check()
                stop.switch()
            need(admission.is_stopped(), "the List is not stopped after the switch")
        self.held(f"{name} send", lambda before: self.tell(items.tell, told, before))
        self.held(f"{name} item action", lambda before: self.unpause(items.paused, before))
        self.held(f"{name} queue drag", lambda before: self.drag(items, before))
        waiting = self.start_tool(items.tool, f"Waited {name} {self.marker}")
        with self.checks.step(f"{name}: nothing applies in the stop"):
            time.sleep(admission.poll_seconds() * 3)
            need(not self.operations.sent(told), "the send left in the stop")
            need(list_records.ItemMark.PAUSED in items.paused.record.marks, "the item action applied in the stop")
            need(waiting.process.poll() is None, "the List tool command did not wait")
        with self.checks.step(f"{name}: a server restart keeps each waiting action"):
            held = pending_holds()
            self.page.server.stop()
            self.page.server.start()
            need(pending_holds() == held, "the restart lost a hold")
            need(admission.is_stopped(), "the restart ended the stop")
        with self.checks.step(f"{name}: list_stop.py {finish}"):
            # A process of its own: the page server and the waiting command are children of this proof, and a stop
            # admits the processes that it started.
            ended = subprocess.run([str(PY), str(STOP_TOOL), finish], capture_output=True, text=True, check=False)
            need(ended.returncode == 0, f"list_stop.py {finish} failed: {ended.stderr.strip()}")
            need(not admission.is_stopped(), "the List is still stopped")
        self.applied(name, items, waiting, told, expected)
        with self.checks.step(f"{name}: the change after the {finish}"):
            wanted = new_status if finish == "release" else old_status
            need(items.changed.record.latest_status == wanted,
                 f"the changed item does not show the data of the {finish}")

    def caches(self) -> None:
        """A restore leaves the handoff caches as they are. The next page read makes them again for the old data."""
        item = self.operations.add("caches")
        stamps = the_list.handoff_index_path().with_suffix(".stamps")
        with self.checks.step("caches: the handoff caches exist before the stop"):
            need(the_list.handoff_index_path().is_file() and stamps.is_file(), "the List has no handoff caches")
        with self.checks.step("caches: a page read makes them again after a restore"):
            with list_stop.list_stop("held proof caches") as stop:
                stop.back_up()
                stop.start_change()
                _ = self.operations.member.tool("update", "--id", item.identity,
                                                "--latest-status", f"Changed caches {self.marker}")
                stop.start_check()
                stop.switch()
            # No page is open now. The restore changes each List folder that it writes, so these stamps get old.
            changed = stamps.read_text(encoding="utf-8")
            ended = subprocess.run([str(PY), str(STOP_TOOL), "recover"], capture_output=True, text=True, check=False)
            need(ended.returncode == 0, f"list_stop.py recover failed: {ended.stderr.strip()}")
            with self.page.open(""):
                wait_for("no page read wrote the stamps again after the restore",
                         lambda: stamps.read_text(encoding="utf-8") not in ("", changed))
            index = cast(dict[str, object], json.loads(the_list.handoff_index_path().read_text(encoding="utf-8")))
            need(index.get("version") == the_list.HANDOFF_INDEX_VERSION, "the handoff index is not complete")

    def applied(self, name: str, items: Round, waiting: Waiting, told: str, expected: list[str]) -> None:
        """Each waiting action applies one time."""
        with self.checks.step(f"{name}: the List tool command applies one time"):
            _, error = waiting.process.communicate(timeout=manifest.read_proof().wait_seconds)
            ended = waiting.process.returncode
            need(ended == 0, f"the command ended with {ended}: {error.strip()}")
            need(error.count(WAIT_LINE) == 1, "the command did not tell that it waits")
            need(waiting.item.record.latest_status == waiting.words, "the status is not saved")
        with self.checks.step(f"{name}: the send applies one time"):
            wait_for("no send reached the outbox", lambda: bool(self.operations.sent(told)))
            wait_for("a hold is still pending", lambda: pending_holds() == 0)
            time.sleep(admission.poll_seconds() * 3)
            need(len(self.operations.sent(told)) == 1, "the send left more than one time")
            lines = items.tell.feedback_states(told)
            requests = {found.group(1) for line in lines if (found := REQUEST.search(line))}
            need(len(requests) == 1 and sum(SENT in line for line in lines) == 1,
                 f"the item does not hold one sent Tell: {lines}")
        with self.checks.step(f"{name}: the item action applies one time"):
            wait_for("the item is still Paused", lambda: list_records.ItemMark.PAUSED not in items.paused.record.marks)
        with self.checks.step(f"{name}: the queue drag applies one time"):
            order = self.operations.queue_order()
            need(order == expected, f"the queue order is {order}, not {expected}")


@contextmanager
def held_proof(checks: Checks) -> Generator[HeldProof]:
    settings = manifest.read_proof()
    producer, member = ScriptedRole.named(settings.producer), ScriptedRole.named(settings.member)
    operations = Operations(checks, "heldproof" + secrets.token_hex(4), producer, member)
    server = PageServer()
    try:
        with box_browser(Path("/tmp/browser")) as browser:
            server.start()
            yield HeldProof(checks, operations, Page(browser, server))
    finally:
        server.stop()


def main() -> int:
    if not SEALED.is_dir():
        print("held_proof: run this file on a sealed copy (list_copy.py run)", file=sys.stderr)
        return 2
    checks = Checks()
    with checks.step("start: the page server and the browser"), held_proof(checks) as proof:
        for name, finish in (("release", "release"), ("restore", "recover")):
            with checks.step(f"{name}: finish"):
                proof.run(name, finish)
        proof.caches()
    for row in checks.rows:
        detail = f": {row['detail']}" if row["detail"] else ""
        print(("PASS" if row["passed"] else "FAIL") + f" {row['name']}{detail}")
    return 0 if checks.rows and all(row["passed"] for row in checks.rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
