"""Apply the question rules to a List item."""
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime

from scripts.production import list_records as r


def open_questions(item: r.ListItem) -> tuple[r.AgentQuestion, ...]:
    return tuple(q for q in item.agent_questions if isinstance(q.status, r.AgentQuestionOpen))


def question(item: r.ListItem, identity: str) -> r.AgentQuestion:
    for q in item.agent_questions:
        if q.question_id == identity:
            return q
    raise r.ActionChanged(f"{item.id} has no question {identity}.")


def apply_mark(item: r.ListItem) -> r.ListItem:
    if not item.agent_questions:
        return item
    mark = r.ItemMark.WAITING_ON_QUESTION
    waits = item.state in r.MARKABLE_STATES and any(isinstance(q.subject, r.WaitingWork) for q in open_questions(item))
    if waits == (mark in item.marks):
        return item
    return r.with_marks(item, item.marks | {mark} if waits else item.marks - {mark})


def ask(item: r.ListItem, new: r.AgentQuestion) -> r.ListItem:
    for q in item.agent_questions:
        if q.request == new.request:
            if (q.asker, q.words, q.subject) != (new.asker, new.words, new.subject):
                raise r.ListError(f"Request already used for {q.question_id} on {item.id}.")
            return item
    if item.state is r.ItemState.CLOSED:
        raise r.ListError(f"{item.id} is Closed.")
    r.validate_agent_question(new)
    return apply_mark(replace(item, agent_questions=(*item.agent_questions, new)))


def _resolve(item: r.ListItem, identity: str, status: r.AgentQuestionAnswer | r.AgentQuestionWithdrawal) -> r.ListItem:
    current = question(item, identity)
    if not isinstance(current.status, r.AgentQuestionOpen):
        number = current.status.number if isinstance(current.status, r.AgentQuestionAnswer) else r.NoNewItem.ABSENT
        detail = f" See L{number}." if isinstance(number, int) else ""
        raise r.ActionChanged(f"{identity} on {item.id} is no longer open.{detail}")
    changed = replace(current, status=status)
    r.validate_agent_question(changed)
    return apply_mark(replace(item, agent_questions=tuple(changed if q is current else q for q in item.agent_questions)))


def answer(item: r.ListItem, identity: str, status: r.AgentQuestionAnswer) -> r.ListItem:
    return _resolve(item, identity, status)


def withdraw(item: r.ListItem, identity: str, moment: datetime, reason: str) -> r.ListItem:
    return _resolve(item, identity, r.AgentQuestionWithdrawal(moment, reason))


def settle(item: r.ListItem, moment: datetime, source: str, pending_answers: Iterable[str]) -> r.ListItem:
    """Keep the mark current. Leave questions with pending answers open when the item closes."""
    if item.state is r.ItemState.CLOSED:
        pending = set(pending_answers)
        for q in open_questions(item):
            if q.question_id in pending:
                continue
            item = withdraw(item, q.question_id, moment, "The item closed.")
            event = r.AgentQuestionWithdrawn(question(item, q.question_id))
            item = replace(item, log=(*item.log, r.ItemChange(moment, event, source)))
    return apply_mark(item)
