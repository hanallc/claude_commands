"""Create Question notes from before List 2973 for migration tests."""
from collections.abc import Callable, Generator
from dataclasses import replace
from pathlib import Path
from scripts.review_links import reply_tokens
from contextlib import contextmanager
from unittest.mock import patch

from scripts.production import record_store, staff, update_registration


@contextmanager
def legacy_question_store() -> Generator[None]:
    """Reproduce the split store that a restart must still recover."""
    def legacy(record: update_registration.QuestionRecord, _members: staff.StaffSnapshot) -> None:
        text = update_registration._question_text(record, new_record=True)  # pyright: ignore[reportPrivateUsage]
        assert text is not None
        record.path.parent.mkdir(parents=True, exist_ok=True)
        record_store.create_record_text(record.path, text)

    def original_path(record: update_registration.QuestionRecord, _members: staff.StaffSnapshot
                      ) -> update_registration.QuestionRecord:
        return record

    file_question = update_registration._file_question  # pyright: ignore[reportPrivateUsage]

    def file_note(record: update_registration.QuestionRecord,
                  before_write: Callable[[str, Path], None] = lambda _id, _path: None, *,
                  reply_proof: reply_tokens.ReplyProof = reply_tokens.MISSING_REPLY_PROOF
                  ) -> update_registration.QuestionRecord:
        # Old clients kept the reserved Q number when a peer used the filename.
        selected = replace(record, path=record_store.free_record_path(record.path))
        try:
            return file_question(selected, before_write, reply_proof=reply_proof)
        except record_store.OccupiedRecordPath:
            number = update_registration.question_number_at(selected.path)
            with update_registration.question_numbers() as numbers:
                identity = numbers.next_id_after_collision(f"Q{numbers.high_water}", selected.path)
            if number == identity:
                raise
            with patch.object(record_store.LockedRecordNumbers, "next_id", return_value=identity):
                return file_question(replace(record, path=record_store.free_record_path(record.path)),
                                     before_write, reply_proof=reply_proof)

    with (patch.object(update_registration, "_file_question", new=file_note),
          patch.object(update_registration, "_allocate_question", side_effect=original_path),
          patch.object(update_registration, "_create_question", side_effect=legacy)):
        yield
