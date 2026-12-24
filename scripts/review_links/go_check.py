"""Check one Go that nate pressed on the List page before the target session acts on it."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from http.client import HTTPConnection, HTTPException
from typing import cast
from urllib.parse import urlencode

from scripts.lib import conf
from scripts.production import list_records, staff
from scripts.review_links import for_you, go_ledger


def server_address() -> tuple[str, int]:
    """Find the console server. The Mac has its own review-links server, which does not hold the ledger."""
    try:
        address = for_you.console_address()
    except subprocess.SubprocessError as error:
        raise OSError(f"cannot find the console server address: {error}") from error
    return address.host, address.port


def ask_server(go_id: str, caller: str) -> go_ledger.GoCheckAnswer:
    """Send one GET; the server marks the Go used when it says yes."""
    return _get(go_ledger.GO_CHECK_PATH, {"id": go_id, "caller": caller})


def give_back(item: str, ask: str, reason: str, caller: staff.StaffId) -> str:
    """Tell the server that the action of a Go did not start; return the new state of the request."""
    try:
        answer = _get(go_ledger.GO_RETURN_PATH, {"item": item, "ask": ask, "result": reason, "caller": caller})
    except (OSError, ValueError) as error:
        raise list_records.ListError(f"the server is not available ({error}). Run the same command again") from error
    if not answer["ok"]:
        raise list_records.ListError(answer["text"])
    return answer["text"]


def _get(path: str, query: dict[str, str]) -> go_ledger.GoCheckAnswer:
    host, port = server_address()
    connection = HTTPConnection(host, port, timeout=conf.read("review_links").whole("page_request_timeout_seconds"))
    try:
        connection.request("GET", path + "?" + urlencode(query))
        response = connection.getresponse()
        payload = cast(object, json.loads(response.read()))
    except HTTPException as error:  # The server stopped during its answer.
        raise OSError(f"the answer is not complete: {error}") from error
    finally:
        connection.close()
    fields = cast(dict[str, object], payload) if isinstance(payload, dict) else {}
    text = fields.get("text", fields.get("reason"))
    if not isinstance(text, str):
        return {"ok": False, "text": f"the server gave HTTP {response.status}."}
    return {"ok": fields.get("ok") is True, "text": text}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check one List page Go for this session.")
    _ = parser.add_argument("go_id")
    args = parser.parse_args(argv)
    go_id = cast(str, args.go_id)
    try:
        caller = staff.snapshot().by_current_session(staff.caller_identity())
    except (OSError, ValueError) as error:
        print(f"go refused: the staff record is not available ({error}).")
        return 1
    if caller is None:
        print("go refused: this session has no staff row.")
        return 1
    try:
        answer = ask_server(go_id, caller.id)
    except (OSError, ValueError) as error:
        print(f"go refused: the server is not available ({error}). Run the same command again.")
        return 1
    if answer["ok"]:
        print(f"go ok: {answer['text']}")
        return 0
    print(f"go refused: {answer['text']}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
