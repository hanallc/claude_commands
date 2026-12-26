"""Keep each alert of a cargo-berth answer until this program shows it.

cargo-berth can give an alert beside an answer that permits the change. It gives `holder_unread` one time in 24 hours for
each folder and error. So the reader of an answer keeps the text here, where no later refusal, fault or time limit drops it.
The edit hooks and `phase_reservation.py` take the texts at their end and show them.
"""
from __future__ import annotations

import json
from typing import cast

HOLDER_UNREAD = "holder_unread"
# cargo-berth repeats these alerts at each check while their cause stays, and its board shows them.
BOARD_ALERTS = frozenset({"target_missing", "target_uncovered", "merge_extent_unavailable", "lost_integration_evidence",
                          "orphaned_outstanding"})
# The start of an alert line that `phase_reservation.py` prints. A launcher finds the line by it.
LINE_START = "cargo-berth alert: "

_waiting: dict[str, None] = {}


def _text(alert: object) -> str:
    """Give the text of one alert; "" for an alert that only the board shows."""
    fields = cast(dict[str, object], alert) if isinstance(alert, dict) else {}
    kind, data = fields.get("kind"), fields.get("data")
    if isinstance(kind, str) and kind in BOARD_ALERTS:
        return ""
    if kind == HOLDER_UNREAD and isinstance(data, dict):
        match cast(dict[str, object], data):
            case {"worktree": str(worktree), "failure": str(failure)}:
                error = " ".join(failure.split()).rstrip(".")
                return (f"cargo-berth cannot read the worktree {worktree}: {error}. The files that this worktree changed but "
                        + "did not reserve have no protection. Send this alert to your showrunner.")
            case _:
                pass
    return f"cargo-berth gave an alert that this tool does not know: {json.dumps(alert, ensure_ascii=False)}"


def keep(envelope: dict[str, object]) -> None:
    """Keep the alerts of one answer. An earlier cargo-berth gives none."""
    payload = envelope.get("payload")
    alerts = cast(dict[str, object], payload).get("alerts") if isinstance(payload, dict) else None
    for alert in cast(list[object], alerts) if isinstance(alerts, list) else []:
        if text := _text(alert):
            _waiting[text] = None


def take() -> tuple[str, ...]:
    """Return each kept text one time, in order."""
    texts = tuple(_waiting)
    _waiting.clear()
    return texts
