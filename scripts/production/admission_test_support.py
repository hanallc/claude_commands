"""Admission receipt fixtures for tests."""

from __future__ import annotations

import json
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from scripts.production import production_admission


@contextmanager
def finished_move_receipt(receipt: Path, live: Path) -> Generator[None]:
    """Hold back a legacy receipt for a document change, then save it as a finished move left it."""
    fields = cast(dict[str, object], json.loads(receipt.read_text(encoding="utf-8")))
    receipt.unlink()
    yield
    moved = production_admission.AdmissionReceipt(Path(cast(str, fields["document"])), cast(str, fields["machine"]),
                                                  "rollout inventory", moved_document=live)
    _ = receipt.write_text(json.dumps(moved.fields()) + "\n", encoding="utf-8")
