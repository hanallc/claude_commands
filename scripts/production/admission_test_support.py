"""Admission receipt fixtures for tests."""

from __future__ import annotations

import json
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from scripts.production import production_admission, staff


def write_legacy_receipt(identity: staff.StaffId) -> None:
    """Write the original receipt for a legacy showrunner."""
    row = staff.snapshot().by_id(identity)
    assert row is not None and isinstance(row.doc, staff.LiveDoc)
    receipt = production_admission.AdmissionReceipt(row.doc.path.resolve(), row.doc.machine, "rollout inventory")
    path = production_admission.admission_folder() / f"{identity}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(json.dumps(receipt.fields()) + "\n", encoding="utf-8")


@contextmanager
def finished_move_receipt(receipt: Path, live: Path) -> Generator[None]:
    """Hold back a legacy receipt for a document change, then save it as a finished move left it."""
    fields = cast(dict[str, object], json.loads(receipt.read_text(encoding="utf-8")))
    receipt.unlink()
    yield
    moved = production_admission.AdmissionReceipt(Path(cast(str, fields["document"])), cast(str, fields["machine"]),
                                                  "rollout inventory", moved_document=live)
    _ = receipt.write_text(json.dumps(moved.fields()) + "\n", encoding="utf-8")
