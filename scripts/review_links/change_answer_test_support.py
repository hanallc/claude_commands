#!/usr/bin/env python3
"""Answer a question of nate as the agent that has the change."""

import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from scripts.production import staff
from scripts.review_links import change_page, review_items


@contextmanager
def calling_as(identity: staff.StaffId) -> Generator[None]:
    """Run a command in the session of this agent."""
    member = staff.snapshot().by_id(identity)
    assert member is not None
    with patch.dict(os.environ, {"CODEX_THREAD_ID": member.current_session}):
        yield


@contextmanager
def calling_as_owner(key: str, root: Path) -> Generator[None]:
    """Run a command in the session of the agent that has this Review item."""
    with calling_as(next(item.owner for item in review_items.read(root) if item.key == key)):
        yield


def answer_as_owner(key: str, words: str, question_id: str, status: change_page.DeliveryStatus) -> bool:
    """Save the answer of the agent that has this Review item."""
    with calling_as_owner(key, status.root):
        return change_page.answer_item(key, words, question_id, status)
