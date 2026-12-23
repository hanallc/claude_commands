"""Prove the ten Studio saves over HTTP in a fresh sealed List copy."""

from __future__ import annotations

import json
import secrets
import signal
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast
from urllib.parse import urlencode

from scripts.agents.remote import local_machine
from scripts.lib import atomic_file, conf
from scripts.list_copy import manifest
from scripts.list_copy.box import OUTBOX, REPORT, SEALED
from scripts.list_copy.inside import PageServer, proof_roles
from scripts.list_copy.proof import PAGE_ROOT, Checks, Item, Operations, need
from scripts.list_copy.wait import wait_for
from scripts.list_stop import admission
from scripts.production import list_records, staff, the_list
from scripts.review_links import (
    list_page, pasted_image, review_page, send_hold, settings_page, studio_page,
)
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture

WAYS = ("long title", "closed item", "old page token", "killed during apply", "late result",
        "server unavailable", "unreadable picture", "lost answer", "same ID with other words", "List stop")


def stored(hold: str) -> Path:
    return PAGE_ROOT / send_hold.HOLD_FOLDER / f"{hold}.json"


def state(hold: str) -> str:
    return str(cast(dict[str, object], json.loads(stored(hold).read_bytes()))["state"])


def kill(server: PageServer) -> None:
    process = server.process
    if process is None:
        raise RuntimeError("The console has no process.")
    server.stop()
    need(process.returncode == -signal.SIGKILL, "The console did not exit on SIGKILL.")


def new_task(server: PageServer, client: ReviewLinksServerFixture, operations: Operations,
             words: str, *, restart: bool) -> Item:
    status, _, fields = client.held_http("GET", review_page.NEW_ITEM_PATH + "?page=studio",
                                         headers={"X-New-Item-Route": "producer"})
    token = fields.get("token")
    if status != 200 or not isinstance(token, str) or not token:
        raise RuntimeError(f"The options returned HTTP {status} without a token.")
    keeper = operations.producer.row.id
    producers = [row["id"] for row in cast(list[dict[str, str]], fields["recipients"])]
    need(keeper in producers, "Studio does not offer the List producer for New item.")
    body = json.dumps({
        "token": token, "request_id": "r6-" + secrets.token_hex(16), "kind": "task",
        "page": "studio", "page_recipient": "producer", "assignee_id": None,
        "recipient_id": keeper,
        "words": words, "images": [], "evidence": {"kind": "none"},
    }).encode()
    if restart:
        server.stop()
        server.start()

    def ready() -> bool:
        code, _, result = client.held_http("GET", review_page.PAGE_PATH + "?version=1")
        if code == 503 and result.get("code") == "starting":
            return False
        need(code == 200, f"Review returned HTTP {code}.")
        return True

    wait_for("The first Review build did not finish.", ready)
    status, _, reply = client.held_http("POST", review_page.NEW_ITEM_PATH, body)
    number = reply.get("list_number")
    reason = reply.get("error") or reply.get("reason") or "No List number."
    need(status == 200 and isinstance(number, int), f"New item returned HTTP {status}. {reason}")
    return Item(keeper, f"L{number}")


def counts(item: Item, texts: list[str]) -> list[int]:
    """Count each saved message once across its pending and sent log entries."""
    record = item.record
    messages = [entry.form_words if entry.action == "not-applied" else entry.words
                for entry in the_list.feedback_requests(record).values() if not entry.assignment_notice]
    messages.extend(report.words for report in list_records.item_reports(record))
    return [messages.count(text) for text in texts]


def finish(client: ReviewLinksServerFixture, hold: str) -> dict[str, object]:
    path = f"{send_hold.HOLD_PATH}/{hold}"
    deadline = time.monotonic() + manifest.read_proof().wait_seconds
    status, _, reply = client.held_http("GET", path)
    while status == 202 and time.monotonic() < deadline:
        status, _, reply = client.held_http("GET", path)
    need(status == 200, f"The result returned HTTP {status}.")
    need(client.held_http("POST", path + "/confirm", b"")[0] == 200, "Confirmation failed.")
    return reply


def sent_once(operations: Operations, text: str) -> None:
    wait_for("The producer did not get the words.", lambda: bool(operations.sent(text)))
    need(len(operations.sent(text)) == 1, "The producer got the words more than one time.")


def kill_after_apply(server: PageServer, release: Callable[[], None], hold: str, item: Item, text: str) -> None:
    """Kill the console after the List write, when only the receipt shows that the action ran."""
    folder = stored(hold).parent
    mode = folder.stat().st_mode & 0o777
    try:
        with list_records.item_store(item.keeper).locked():
            release()
            wait_for("The hold did not start.", lambda: state(hold) == "applying")
            # The result cannot reach the disk, so the next server finds the state "applying".
            folder.chmod(0o500)
        wait_for("The words did not reach the item.", lambda: counts(item, [text]) == [1])
        kill(server)
        need(state(hold) == "applying", "The result reached the disk before the stop.")
    finally:
        folder.chmod(mode)
    server.start()


def save(server: PageServer, client: ReviewLinksServerFixture, operations: Operations,
         way: int, item: Item, texts: list[str]) -> None:
    record = item.record
    request, token = list_page.signed_item_request(list_page.ListRecord(item.keeper, record), list_page.form_secret(PAGE_ROOT))
    fields = dict(keeper=item.keeper, id=item.identity, request=request, token=token, action="tell", words=texts[0], until="")
    key = send_hold.new_hold_id()
    headers = {"Content-Type": "application/x-www-form-urlencoded", send_hold.REQUEST_HEADER: key, send_hold.HOLD_HEADER: "1"}
    if way == 2:
        fields.update(action="edit-title", words=json.dumps([record.title, texts[0]]))
        _ = operations.producer.tool("close", "--source", "nate", "--id", item.identity, "--words", "The work is complete.")
    if way == 7:
        headers[send_hold.PICTURES_HEADER] = "1"

    def post() -> str:
        status, _, reply = client.held_http("POST", studio_page.PAGE_PATH, urlencode(fields).encode(), headers=headers)
        hold = reply.get("hold")
        if status != 202 or not isinstance(hold, str):
            raise RuntimeError(f"The hold returned HTTP {status}.")
        return hold

    def release(hold: str) -> None:
        status, _, _ = client.held_http("POST", f"{send_hold.HOLD_PATH}/{hold}/send", b"")
        need(status == 200, f"Early release returned HTTP {status}.")

    if way == 6:
        kill(server)
        try:
            _ = post()
        except ConnectionRefusedError:
            pass
        else:
            raise RuntimeError("The stopped console accepted a request.")
        finally:
            server.start()
    if way == 10:
        with client.list_stop():
            need(admission.is_stopped(), "The List did not stop.")
            hold = post()
            release(hold)
            # Give the server several looks at the stop.
            time.sleep(5 * admission.poll_seconds())
            need(state(hold) == "pending" and counts(item, texts) == [0], "The action ran during the stop.")
        need(not admission.is_stopped(), "The List did not resume.")
    else:
        hold = post()
        if way == 4:
            # Block the List write until the server records the applying state.
            with list_records.item_store(item.keeper).locked():
                release(hold)
                wait_for("The hold did not start.", lambda: state(hold) == "applying")
                kill(server)
            server.start()
        else:
            release(hold)
    if way in (5, 8):
        wait_for("The result did not reach disk.", lambda: state(hold) == "released")
        if way == 5:
            server.stop()
            result = cast(send_hold.ReleasedFile, json.loads(stored(hold).read_bytes()))
            result["released_at"] = time.time() - 86400
            atomic_file.write_text_atomic(stored(hold), json.dumps(result), new_file_mode=0o600)
            server.start()
        else:
            # Discard the first answer and repeat the original POST before confirmation.
            need(post() == hold, "The retry created another hold.")
    reply = finish(client, hold)
    if way == 2:
        need(reply.get("applied") is False and item.record.title == record.title
             and item.record.state == list_records.ItemState.CLOSED, "The old edit changed the closed item.")
    elif way == 7:
        need(counts(item, texts) == [1], "The words did not arrive before the picture.")
        name = "unreadable.png"
        path = pasted_image.PICTURE_PATH + "?" + urlencode(dict(hold=hold, number=1, name=name))
        status, _, picture = client.held_http("POST", path, b"", headers={"Content-Type": "image/png"})
        need(status == 200 and picture.get("result") == "unreadable", "The server did not report the unreadable picture.")
        need(any(name in entry.words and entry.state == "sent" for entry in the_list.feedback_requests(item.record).values()),
             "The producer did not get the picture name.")
    elif way == 9:
        fields["words"] = texts[1]
        second = post()
        need(second != hold, "The second text reused the first receipt.")
        release(second)
        _ = finish(client, second)
    elif way == 4:
        fields["words"] = texts[1]
        second = post()
        kill_after_apply(server, lambda: release(second), second, item, texts[1])
        _ = finish(client, second)
    if way not in (2, 7):
        for text in texts:
            sent_once(operations, text)


def main() -> int:
    if not SEALED.is_dir() or not OUTBOX.is_file() or not (SEALED / "stand_ins/sender.py").is_file():
        print("save_proof: run inside a sealed copy with list_copy.py run.", file=sys.stderr)
        return 2
    checks = Checks()
    operations = Operations(checks, "saveproof" + secrets.token_hex(4), *proof_roles())
    # The copy includes showrunner documents only. Give the producer a local directory in the copy.
    producer = operations.producer.row
    _ = staff.set_doc(producer.id, staff.LiveDoc(local_machine(), REPORT), expected=producer.doc)
    client = ReviewLinksServerFixture()
    settings = conf.read("review_links")
    client.port = settings.whole("server_port")
    _ = settings_page.save(PAGE_ROOT, settings, "10")
    with PageServer() as server:
        for way, name in enumerate(WAYS, 1):
            texts = [f"Check the layout for {operations.marker} case {way}."]
            if way == 1:
                texts[0] += " Keep the complete request on the item." * 12
            if way in (4, 9):
                texts.append(f"Keep the second message for {operations.marker} case {way}.")
            totals = [0] * len(texts)
            with checks.step(name):
                if way in (1, 3):
                    item = new_task(server, client, operations, texts[0], restart=way == 3)
                    totals = counts(item, texts)
                    if way == 1:
                        need(len(item.record.title) < len(texts[0]), "The title still contains the full message.")
                else:
                    item = operations.add(f"Save {way}")
                    try:
                        save(server, client, operations, way, item, texts)
                    finally:
                        totals = counts(item, texts)
                need(all(count == 1 for count in totals), "Each text must occur once.")
            check = checks.rows[-1]
            outcome = "PASS" if check["passed"] else "FAIL"
            detail = " ".join(check["detail"].splitlines())
            print(f"{way} {name} {outcome} words={','.join(map(str, totals))} {detail}".rstrip(), flush=True)
    passed = sum(check["passed"] for check in checks.rows)
    print(f"Total {passed}/{len(WAYS)} PASS")
    return int(passed != len(WAYS))


if __name__ == "__main__":
    raise SystemExit(main())
