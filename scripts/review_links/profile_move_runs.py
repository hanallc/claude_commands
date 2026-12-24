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
    PENDING = "pending"
    ENDED = "ended"
    FAILED = "failed"


# A longer reason makes the row too tall. Its full text is in the title of the reason.
ROW_REASON_LENGTH = 56


def row_reason(reason: str) -> str:
    """Give a reason that fits in a row."""
    text = " ".join(reason.split())
    return text if len(text) <= ROW_REASON_LENGTH else text[:ROW_REASON_LENGTH].rsplit(" ", 1)[0].rstrip(".,:;") + "…"


class MoveReply(NamedTuple):
    status: int
    payload: dict[str, object]

    def _member_reasons(self, state: MoveRunState, field_name: str = "reason") -> list[str]:
        """Give the reason of each member in this state. Several members need their names."""
        members = cast(list[dict[str, object]], self.payload.get("members", []))
        reasons = [(member.get("name"), member.get(field_name) or member["reason"]) for member in members
                   if member.get("state") == state and member.get("reason")]
        return [f"{name}: {reason}" if name and len(members) > 1 else str(reason) for name, reason in reasons]

    def _full_reason(self, state: MoveRunState) -> str:
        reasons = self._member_reasons(state)
        return "; ".join(reason.removesuffix(".") for reason in reasons) if len(reasons) > 1 else "".join(reasons)

    def failure(self) -> str:
        """Give the reason of a failed move. A pending move is no failure."""
        members = cast(list[dict[str, object]], self.payload.get("members", []))
        if (self.status == 200 and any(member.get("operation_id") for member in members)
                and all(member.get("state") != MoveRunState.FAILED for member in members)):
            return ""
        return self._full_reason(MoveRunState.FAILED) or self._reason()

    def pending(self) -> str:
        """Give the reason of a move that some members still wait for."""
        if self.payload.get("state") != MoveRunState.PENDING:
            return ""
        return self._full_reason(MoveRunState.PENDING) or self._reason()

    def short_reason(self, state: MoveRunState, reason: str) -> str:
        """Give the text that the row shows for this reason. Several reasons give the number of sessions."""
        reasons = self._member_reasons(state, "short_reason")
        if len(reasons) > 1:
            return f"{len(reasons)} sessions wait." if state == MoveRunState.PENDING else f"{len(reasons)} sessions."
        return row_reason("".join(reasons) or reason)

    def _reason(self) -> str:
        return str(self.payload.get("reason") or "The move result is unavailable.")


@dataclass(frozen=True)
class MoveRun:
    scope: object
    target: object
    request_id: str
    reply: Future[MoveReply] = field(default_factory=Future)

    def entry(self) -> dict[str, object]:
        """Describe this move in the page's own scope and target."""
        state, reason, short = MoveRunState.MOVING, "", ""
        if self.reply.done():
            reply = self.reply.result()
            state = MoveRunState.ENDED
            if reason := reply.failure():
                state = MoveRunState.FAILED
            elif reason := reply.pending():
                state = MoveRunState.PENDING
            short = reply.short_reason(state, reason)
        entry: dict[str, object] = {"scope": self.scope, "target": self.target, "request_id": self.request_id,
                                    "state": state, "reason": reason}
        return entry if short == reason else {**entry, "short_reason": short}


def _row_values(scope: object, members: list[dict[str, object]], roles: list[dict[str, object]]) -> dict[str, str]:
    """Give the values that the page shows for each row of this scope.

    A role move changes the live members that inherit, or only the test members on the pilot registry.
    """
    fields = cast(dict[str, str], scope)
    live_roles = any(row.get("live") for row in roles)

    def moves_with_role(row: dict[str, object]) -> bool:
        return not row.get("live") or live_roles and not row.get("override")

    rows: list[dict[str, object]]
    match fields.get("role"):
        case None:
            rows = [row for row in members if row["id"] == (fields.get("member") or fields.get("profile_key"))]
        case "worker":
            rows = [row for row in members if row["group"] == "workers" and moves_with_role(row)]
        case role:
            rows = [row for row in (*roles, *members) if row.get("role") == role and moves_with_role(row)]
    return {str(row.get("id") or row["role"]): json.dumps([row.get(name) for name in ("profile", "account", "override")])
            for row in rows}


def _waits_for_result(entry: dict[str, object], receipts: list[dict[str, object]],
                      first: dict[str, str], values: dict[str, str]) -> bool:
    """Tell if this pending move is the newest move of its session and has no final result.

    A different move can leave no receipt. The row then has a value that is not in the target.
    It is also not the value at the first page read after the move became pending.
    """
    fields = cast(dict[str, str], entry["scope"])
    member = fields.get("member") or fields.get("profile_key") or ""
    newest = next((receipt for receipt in reversed(receipts) if receipt["member_id"] == member), None)
    if (newest is None or newest["request_id"] != entry["request_id"] or newest["state"] != MoveRunState.PENDING
            or member not in first or member not in values):
        return False
    first_profile, first_account, _ = cast(list[object], json.loads(first[member]))
    profile, account, _ = cast(list[object], json.loads(values[member]))
    target = cast(dict[str, object], entry["target"])
    # A removal has no profile in its target. The row gets the role default.
    return (account in (first_account, newest["desired_account"])
            and ("remove_override" in target or profile in (first_profile, target.get("profile"))))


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
            # A retry has the same request ID. Remove the row values of the first try.
            _ = self._failed_rows.pop(request_id, None)
            self._runs[key] = run
            return run

    def entries(self) -> list[dict[str, object]]:
        with self._lock:
            runs = tuple(self._runs.values())
        return [run.entry() for run in runs]

    def current(self, entries: list[dict[str, object]], members: list[dict[str, object]],
                roles: list[dict[str, object]], receipts: list[dict[str, object]]) -> list[dict[str, object]]:
        """Drop each failed or pending move that its row does not show now.

        A pending move of one session ends with its saved receipt, or when a different move changed the row.
        The session can have its new values before the receipt has a result.
        Each other move ends when its row has other values: a different move changed it.
        """
        shown: list[dict[str, object]] = []
        with self._lock:
            for entry in entries:
                if entry["state"] in (MoveRunState.FAILED, MoveRunState.PENDING):
                    request, key = str(entry["request_id"]), json.dumps(entry["scope"], sort_keys=True)
                    values = _row_values(entry["scope"], members, roles)
                    first = self._failed_rows.setdefault(request, values)
                    if entry["state"] == MoveRunState.PENDING and "role" not in cast(dict[str, str], entry["scope"]):
                        if _waits_for_result(entry, receipts, first, values):
                            shown.append(entry)
                        continue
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
