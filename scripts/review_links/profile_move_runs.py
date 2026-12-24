"""Run Accounts profile moves after the reply and keep their state for the page."""
from __future__ import annotations

import json
import sys
import threading
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from enum import StrEnum
from typing import NamedTuple, cast


class MoveRunState(StrEnum):
    MOVING = "moving"
    ENDED = "ended"
    FAILED = "failed"


class MoveReply(NamedTuple):
    status: int
    payload: dict[str, object]

    def failure(self) -> str:
        """Give the reason of a failed move. A pending move is no failure: its receipt shows it."""
        members = cast(list[dict[str, object]], self.payload.get("members", []))
        failed = next((member for member in members if member.get("state") == "failed"), None)
        if failed is None and self.status == 200 and any(member.get("operation_id") for member in members):
            return ""
        return str((failed or {}).get("reason") or self.payload.get("reason") or "The move result is unavailable.")


@dataclass(frozen=True)
class MoveRun:
    scope: object
    target: object
    request_id: str
    reply: Future[MoveReply] = field(default_factory=Future)

    def entry(self) -> dict[str, object]:
        """Describe this move in the page's own scope and target."""
        reason = self.reply.result().failure() if self.reply.done() else ""
        state = MoveRunState.MOVING if not self.reply.done() else MoveRunState.FAILED if reason else MoveRunState.ENDED
        return {"scope": self.scope, "target": self.target, "request_id": self.request_id, "state": state, "reason": reason}


def _row_values(scope: object, members: list[dict[str, object]], roles: list[dict[str, object]]) -> dict[str, str]:
    """Give the values that the page shows for each row of this scope. A role move changes only test members."""
    fields = cast(dict[str, str], scope)
    rows: list[dict[str, object]]
    match fields.get("role"):
        case None:
            rows = [row for row in members if row["id"] == (fields.get("member") or fields.get("profile_key"))]
        case "worker":
            rows = [row for row in members if row["group"] == "workers" and not row.get("live")]
        case role:
            rows = [row for row in (*roles, *members) if row.get("role") == role and not row.get("live")]
    return {str(row.get("id") or row["role"]): json.dumps([row.get(name) for name in ("profile", "account", "override")])
            for row in rows}


class ProfileMoveRuns:
    """Keep the last move of each row. One row has one running move."""

    def __init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._runs: dict[str, MoveRun] = {}
        self._failed_rows: dict[str, dict[str, str]] = {}

    def start(self, scope: object, target: object, request_id: str, move: Callable[[], MoveReply],
              start_worker: Callable[[str, Callable[[], None]], bool]) -> MoveRun | None:
        """Start the move, or give the move that runs for this row. None means that the server stops."""
        key = json.dumps(scope, sort_keys=True)
        with self._lock:
            current = self._runs.get(key)
            if current is not None and not current.reply.done():
                return current
            run = MoveRun(scope, target, request_id)

            def work() -> None:
                try:
                    reply = move()
                except Exception as error:
                    print(f"review-links Accounts move: {error}", file=sys.stderr)
                    reply = MoveReply(503, {"state": "unknown", "reason": str(error)})
                run.reply.set_result(reply)

            if not start_worker("Accounts profile move", work):
                return None
            self._runs[key] = run
            return run

    def entries(self) -> list[dict[str, object]]:
        with self._lock:
            runs = tuple(self._runs.values())
        return [run.entry() for run in runs]

    def current(self, entries: list[dict[str, object]], members: list[dict[str, object]],
                roles: list[dict[str, object]]) -> list[dict[str, object]]:
        """Drop each failure whose row has other values now: a different move changed it."""
        shown: list[dict[str, object]] = []
        with self._lock:
            for entry in entries:
                if entry["state"] == MoveRunState.FAILED:
                    request, key = str(entry["request_id"]), json.dumps(entry["scope"], sort_keys=True)
                    values = _row_values(entry["scope"], members, roles)
                    first = self._failed_rows.setdefault(request, values)
                    if any(values.get(row, value) != value for row, value in first.items()):
                        del self._failed_rows[request]
                        if (run := self._runs.get(key)) is not None and run.request_id == request:
                            del self._runs[key]
                        continue
                shown.append(entry)
        return shown

    def running(self) -> bool:
        with self._lock:
            return any(not run.reply.done() for run in self._runs.values())

    def find(self, request_id: str) -> MoveRun | None:
        with self._lock:
            return next((run for run in self._runs.values() if run.request_id == request_id), None)
