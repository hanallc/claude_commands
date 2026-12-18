"""Save an answer through the question store."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

from scripts.lib.file_lock import exclusive
from scripts.production import list_records
from scripts.production.staff import StaffId

from scripts.review_links import question_record


class AnswerStore(Protocol):
    def questions(self, item: str) -> tuple[question_record.Question, ...]: ...
    def set_answer(self, item: str, question_id: str, answer: question_record.Answer) -> None: ...


@runtime_checkable
class ListStore(AnswerStore, Protocol):
    @property
    def keeper(self) -> StaffId: ...


@dataclass(frozen=True)
class Answered:
    question: question_record.Question


@dataclass(frozen=True)
class AnswerRefused:
    reason: str


def answer(store: AnswerStore, item: str, question_id: str, text: str) -> Answered | AnswerRefused:
    """Write one answer; the store checks the id again under its record lock."""
    if not text.strip():
        return AnswerRefused('Enter an answer first.')
    questions = store.questions(item)
    question = next((question for question in questions if question.question_id == question_id), None)
    if question is None:
        return AnswerRefused(_unknown_question_text(question_id, questions))
    if question.answer is not None:
        return AnswerRefused('This question already has an answer.')
    response = question_record.Answer(text.strip(), datetime.now(UTC).isoformat())
    try:
        if isinstance(store, ListStore):
            source = list_records.item_store(store.keeper).path(item)
            with exclusive(question_record.lock_path(source, question_id)):
                store.set_answer(item, question_id, response)
        else:
            store.set_answer(item, question_id, response)
    except question_record.AnswerRefused as error:
        return AnswerRefused(str(error))
    return Answered(replace(question, answer=response))


def _unknown_question_text(question_id: str, questions: tuple[question_record.Question, ...]) -> str:
    """Name the open questions, so a caller with a wrong id needs no guess."""
    open_ids = [question.question_id for question in questions if question.answer is None]
    if not open_ids:
        return f'Unknown question id {question_id}. This item has no open question.'
    return f'Unknown question id {question_id}. Open question: {", ".join(open_ids)}.'
