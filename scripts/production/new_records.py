"""Store the facts that belong only to a record on a List item."""
from __future__ import annotations

import json
from typing import cast


type RecordDetails = dict[str, dict[str, object]]


def decode(text: str) -> RecordDetails:
    return cast(RecordDetails, json.loads(text)) if text else {}


def encode(details: RecordDetails) -> str:
    return json.dumps(details, ensure_ascii=False)
