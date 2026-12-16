"""Provide the notice hook for a saved Go request."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from scripts.production.list_records import Ask


def changed(key: str, ask: Ask) -> None:
    """Receive one saved state change for this key and ask.

    Devtools supplies the text and sends at open.
    It retires the notice at given, closed_in_tab, closed_no, and withdrawn.
    The other states require no notice action.
    """
    del key, ask
    return
