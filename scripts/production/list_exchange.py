"""Question and answer history filed on a List item."""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import cast

from scripts.production.staff import StaffId, StaffSnapshot
from scripts.review_links import question_record


class Source(StrEnum):
    STAFF_QUESTION = "staff-question"
    SCOPED_REPLY = "sent-question/scoped-reply"
    LIST = "list"
    PICTURE = "picture"


class Direction(StrEnum):
    QUESTION_TO_NATE = "question to nate"
    ANSWER_TO_NATE = "answer to nate"


class AnswerRead(StrEnum):
    UNREAD = "unread"
    READ = "read"
    UNKNOWN = "read state not recorded"
    NOT_TRACKED = "the answer went to staff"


class TimeNotRecorded(StrEnum):
    ABSENT = "time not recorded"


class QuestionWithoutAnswer(StrEnum):
    OPEN = "waiting for an answer"
    CLOSED = "closed without a saved answer"


class Nate(StrEnum):
    USER = "nate"


@dataclass(frozen=True)
class RecordedAnswerer:
    """The source has no staff ID for the answerer."""

    name: str


UNRECORDED_ANSWERER = RecordedAnswerer("Answerer not recorded")


@dataclass(frozen=True)
class ExchangeAnswer:
    text: str
    time: datetime | TimeNotRecorded
    read: AnswerRead


@dataclass(frozen=True)
class QuestionRecord:
    identity: str
    slot_id: str = ""


@dataclass(frozen=True)
class QuestionSlot:
    identity: str


@dataclass(frozen=True)
class QuestionEvent:
    position: int
    slot_id: str = ""


type QuestionOrigin = QuestionRecord | QuestionSlot | QuestionEvent


@dataclass(frozen=True)
class TaggedReply:
    tag: str


@dataclass(frozen=True)
class LoggedReply:
    position: int
    digest: str


class ReplyWithoutEvent(StrEnum):
    SLOT = "slot answer"
    NATIVE_RECORD = "native record answer"
    NO_ANSWER = "no saved answer"


type ReplyOrigin = TaggedReply | LoggedReply | ReplyWithoutEvent


@dataclass(frozen=True)
class ExchangeBinding:
    question: QuestionOrigin
    reply: ReplyOrigin

    @property
    def slot_id(self) -> str:
        if isinstance(self.question, QuestionSlot):
            return self.question.identity
        return self.question.slot_id


class UnboundExchange(StrEnum):
    LEGACY = "no binding recorded"


@dataclass(frozen=True)
class Exchange:
    source: Source
    source_key: str
    exchange_id: str
    direction: Direction
    question: str
    asked_at: datetime | TimeNotRecorded
    asker: StaffId | Nate
    answerer: StaffId | Nate | RecordedAnswerer
    answer: ExchangeAnswer | QuestionWithoutAnswer
    binding: ExchangeBinding | UnboundExchange = field(default=UnboundExchange.LEGACY, kw_only=True)


def resolved_answerer(reference: str, members: StaffSnapshot) -> StaffId | RecordedAnswerer:
    member = members.by_member_reference(reference)
    if member is None:
        matches = [row for row in (*members.rows, *members.retired_producers)
                   if reference in (row.id, row.name)]
        member = matches[0] if len(matches) == 1 else None
    return member.id if member is not None else RecordedAnswerer(reference)


@dataclass(frozen=True)
class DatedReply:
    time: datetime
    words: str


def conflicting_reply_ids(exchanges: Iterable[Exchange], members: StaffSnapshot) -> frozenset[str]:
    """Find competing replies. An unknown author matches any author."""
    claims: dict[DatedReply, dict[StaffId | Nate | RecordedAnswerer, set[str]]] = defaultdict(dict)
    for exchange in exchanges:
        answer = exchange.answer
        if isinstance(answer, ExchangeAnswer) and isinstance(answer.time, datetime):
            author = exchange.answerer
            if not isinstance(author, Nate) and author != UNRECORDED_ANSWERER:
                author = resolved_answerer(author.name if isinstance(author, RecordedAnswerer) else author, members)
            by_author = claims[DatedReply(answer.time, answer.text.rstrip())]
            by_author.setdefault(author, set()).add(exchange.exchange_id)
    conflicts: set[str] = set()
    for by_author in claims.values():
        if any(isinstance(author, RecordedAnswerer) for author in by_author):
            ids = {exchange_id for group in by_author.values() for exchange_id in group}
            if len(ids) > 1:
                conflicts.update(ids)
        else:
            for ids in by_author.values():
                if len(ids) > 1:
                    conflicts.update(ids)
    return frozenset(conflicts)


@dataclass(frozen=True)
class FiledExchange(Exchange):
    """An exchange stored on a List item."""

    # Keep the old encoding for receipt verification until the writer saves the new form.
    legacy_binding: str = field(default="", kw_only=True)

    @classmethod
    def from_exchange(cls, value: Exchange) -> FiledExchange:
        return cls(value.source, value.source_key, value.exchange_id, value.direction, value.question,
                   value.asked_at, value.asker, value.answerer, value.answer, binding=value.binding)

    def updated(self, current: Exchange) -> FiledExchange:
        """Keep the saved answer and binding as the source changes."""
        incoming = current if isinstance(current, FiledExchange) else self.from_exchange(current)
        binding = incoming.binding
        if isinstance(self.binding, ExchangeBinding):
            if not isinstance(binding, ExchangeBinding) or self.binding.question != binding.question:
                return self
            if isinstance(self.answer, ExchangeAnswer):
                if self.binding.reply != binding.reply:
                    if not isinstance(binding.question, QuestionRecord):
                        return self
                    if self.binding.reply is not ReplyWithoutEvent.NATIVE_RECORD:
                        binding = self.binding
        if isinstance(self.answer, QuestionWithoutAnswer):
            return incoming
        if not isinstance(incoming.answer, ExchangeAnswer) or self.answer.text != incoming.answer.text:
            return self
        time = self.answer.time if isinstance(self.answer.time, datetime) else incoming.answer.time
        return replace(incoming, answer=ExchangeAnswer(self.answer.text, time, incoming.answer.read), binding=binding)


def _store_binding(binding: ExchangeBinding) -> dict[str, dict[str, str | int]]:
    match binding.question:
        case QuestionEvent(position, slot_id):
            question: dict[str, str | int] = {"kind": "log", "position": position}
            if slot_id:
                question["slot_id"] = slot_id
        case QuestionSlot(identity):
            question = {"kind": "slot", "id": identity}
        case QuestionRecord(identity, slot_id):
            question = {"kind": "record", "id": identity}
            if slot_id:
                question["slot_id"] = slot_id
    match binding.reply:
        case TaggedReply(tag):
            reply: dict[str, str | int] = {"kind": "tag", "tag": tag}
        case LoggedReply(position, digest):
            reply = {"kind": "event", "position": position, "digest": digest}
        case ReplyWithoutEvent() as unlogged:
            reply = {"kind": unlogged}
    return {"question": question, "reply": reply}


def _fields(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("invalid exchange binding")
    return cast(dict[str, object], value)


def _value(row: dict[str, object], key: str) -> object:
    """Read a stored value. A missing key is damage, so it gives the same error type as a wrong value."""
    if key not in row:
        raise ValueError(f"missing exchange field {key}")
    return row[key]


def _position(fields: dict[str, object]) -> int:
    value = _value(fields, "position")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("invalid exchange event position")
    return value


def _read_binding(value: object) -> tuple[ExchangeBinding, str]:
    fields = _fields(value)
    question, reply = _fields(_value(fields, "question")), _fields(_value(fields, "reply"))
    match _field(question, "kind"):
        case "event":
            position = _position(question)
            tag, slot_id = _field(question, "tag"), _field(question, "slot_id")
            origin: QuestionOrigin = QuestionSlot(tag) if tag else QuestionEvent(position, slot_id)
        case "log":
            origin = QuestionEvent(_position(question), _nonempty_field(question, "slot_id") if "slot_id" in question else "")
        case "slot":
            origin = QuestionSlot(_nonempty_field(question, "id"))
        case "record":
            origin = QuestionRecord(_nonempty_field(question, "id"), _nonempty_field(question, "slot_id") if "slot_id" in question else "")
        case _:
            raise ValueError("invalid exchange question origin")
    match _field(reply, "kind"):
        case "tag":
            answer: ReplyOrigin = TaggedReply(_nonempty_field(reply, "tag"))
        case "event":
            digest = _field(reply, "digest")
            if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
                raise ValueError("invalid exchange event digest")
            answer = LoggedReply(_position(reply), digest)
        case "answer held only in the slot":
            answer = ReplyWithoutEvent.NATIVE_RECORD if isinstance(origin, QuestionRecord) else ReplyWithoutEvent.SLOT
            if isinstance(origin, QuestionEvent) and origin.slot_id:
                origin = QuestionSlot(origin.slot_id)
        case kind:
            answer = ReplyWithoutEvent(kind)
    legacy = _field(question, "kind") == "event" or _field(reply, "kind") == "answer held only in the slot"
    return ExchangeBinding(origin, answer), json.dumps(fields, ensure_ascii=False) if legacy else ""


def _time_text(time: datetime | TimeNotRecorded) -> str:
    return time.isoformat() if isinstance(time, datetime) else ""


def _read_time(value: str) -> datetime | TimeNotRecorded:
    return datetime.fromisoformat(value) if value else TimeNotRecorded.ABSENT


def encode(exchanges: tuple[FiledExchange, ...]) -> str:
    rows: list[dict[str, object]] = []
    for exchange in exchanges:
        answer = exchange.answer
        answerer = exchange.answerer
        rows.append({
            "source": exchange.source, "source_key": exchange.source_key, "exchange_id": exchange.exchange_id,
            "direction": exchange.direction, "question": exchange.question, "asked_at": _time_text(exchange.asked_at),
            "asker": exchange.asker, "answerer": {"name": answerer.name} if isinstance(answerer, RecordedAnswerer)
            else answerer, "answer": {"text": answer.text, "time": _time_text(answer.time), "read": answer.read}
            if isinstance(answer, ExchangeAnswer) else answer,
        })
        if isinstance(exchange.binding, ExchangeBinding):
            rows[-1]["binding"] = (cast(object, json.loads(exchange.legacy_binding))
                                   if exchange.legacy_binding else _store_binding(exchange.binding))
    return json.dumps(rows, ensure_ascii=False)


def _field(row: dict[str, object], key: str) -> str:
    value = _value(row, key)
    if not isinstance(value, str):
        raise ValueError(f"invalid exchange field {key}")
    return value


def _nonempty_field(row: dict[str, object], key: str) -> str:
    value = _field(row, key)
    if not value:
        raise ValueError(f"empty exchange field {key}")
    return value


def decode(raw: str) -> tuple[FiledExchange, ...]:
    rows = cast(object, json.loads(raw))
    if not isinstance(rows, list):
        raise ValueError("expected a list of exchanges")
    exchanges: list[FiledExchange] = []
    seen: set[tuple[str, str]] = set()
    for value in cast(list[object], rows):
        if not isinstance(value, dict):
            raise ValueError("invalid filed exchange")
        row = cast(dict[str, object], value)
        key, identity = _field(row, "source_key"), _field(row, "exchange_id")
        if not key or not identity or (key, identity) in seen:
            raise ValueError("invalid or repeated exchange identity")
        seen.add((key, identity))
        answer = _value(row, "answer")
        if isinstance(answer, dict):
            fields = cast(dict[str, object], answer)
            answer = ExchangeAnswer(_field(fields, "text"), _read_time(_field(fields, "time")),
                                    AnswerRead(_field(fields, "read")))
        elif isinstance(answer, str):
            answer = QuestionWithoutAnswer(answer)
        else:
            raise ValueError("invalid filed answer")
        asker = _field(row, "asker")
        answerer = _value(row, "answerer")
        if isinstance(answerer, dict):
            answerer = RecordedAnswerer(_field(cast(dict[str, object], answerer), "name"))
        elif isinstance(answerer, str):
            answerer = Nate.USER if answerer == Nate.USER else StaffId(answerer)
        else:
            raise ValueError("invalid filed answerer")
        binding, legacy = _read_binding(row["binding"]) if "binding" in row else (UnboundExchange.LEGACY, "")
        exchanges.append(FiledExchange(Source(_field(row, "source")), key, identity,
            Direction(_field(row, "direction")), _field(row, "question"), _read_time(_field(row, "asked_at")),
            Nate.USER if asker == Nate.USER else StaffId(asker), answerer, answer,
            binding=binding, legacy_binding=legacy))
    return tuple(exchanges)


class ConversationOrigin(StrEnum):
    TO_NATE = "to nate"
    FROM_NATE = "from nate"


class ConversationTurn(StrEnum):
    NATE = "nate"
    CLOSED = "closed"


class ConversationAction(StrEnum):
    ASK = "ask"
    ANSWER = "answer"
    REPLY = "reply"
    MARK_READ = "mark read"


class ConversationMembership(StrEnum):
    QUESTIONS = "question"
    ANSWERED = "answered"
    WAITING = "answering"
    CLOSED = "closed"


@dataclass(frozen=True)
class SendIntent:
    recipient: StaffId
    key: str


@dataclass(frozen=True)
class Message:
    id: str
    sender: StaffId | Nate | RecordedAnswerer
    words: str
    time: datetime | TimeNotRecorded
    reply_to: str = ""
    request: str = ""
    action: ConversationAction = ConversationAction.ASK
    intent: SendIntent | None = None
    local_question: str = ""
    recipient: StaffId | None = None
    unavailable_producer: StaffId | None = None
    source_slot: str = ""
    review_unavailable: str = ""


@dataclass(frozen=True)
class Conversation:
    origin: ConversationOrigin
    first: str
    turn: StaffId | ConversationTurn
    messages: tuple[Message, ...]
    cancelled: frozenset[str] = frozenset()

    def cancel_closed(self, exchanges: Iterable[FiledExchange]) -> Conversation:
        closed = frozenset(exchange_message_id(row) for row in exchanges if row.answer is QuestionWithoutAnswer.CLOSED)
        changed = replace(self, cancelled=self.cancelled | closed)
        return replace(changed, turn=changed.next_turn(end=self.turn is ConversationTurn.CLOSED))

    def membership(self) -> ConversationMembership:
        if self.turn is ConversationTurn.CLOSED:
            return ConversationMembership.CLOSED
        if self.turn is ConversationTurn.NATE:
            return (ConversationMembership.QUESTIONS if self.origin is ConversationOrigin.TO_NATE
                    else ConversationMembership.ANSWERED)
        return ConversationMembership.WAITING

    def replies(self) -> dict[str, Message]:
        return {message.reply_to: message for message in self.messages
                if message.action in (ConversationAction.ANSWER, ConversationAction.REPLY)}

    def waiting(self) -> tuple[Message, ...]:
        """Return each question that names a recipient and has no reply and no cancel."""
        ended = self.replies().keys() | self.cancelled
        return tuple(message for message in self.messages if message.action is ConversationAction.ASK
                     and message.recipient is not None and message.id not in ended)

    def next_turn(self, *, end: bool = False, reopen: bool = False) -> StaffId | ConversationTurn:
        """The owner has the turn while Nate awaits a reply, otherwise Nate has it, and an end action closes it."""
        if end:
            return ConversationTurn.CLOSED
        replies = self.replies()
        for message in reversed(self.messages):
            if (message.action is ConversationAction.ASK and message.recipient is not None
                    and message.id not in replies and message.id not in self.cancelled):
                return message.recipient
        if not reopen and self.origin is ConversationOrigin.TO_NATE and self.first in replies:
            return ConversationTurn.CLOSED
        return ConversationTurn.NATE

    def append(self, message: Message, *, keep_closed: bool = False) -> Conversation:
        changed = replace(self, first=self.first or message.id, messages=(*self.messages, message))
        if message.action is ConversationAction.MARK_READ:
            return changed
        followup = message.action is ConversationAction.REPLY and message.reply_to != self.first
        return replace(changed, turn=changed.next_turn(reopen=followup and not keep_closed))


def encode_conversation(conversation: Conversation) -> str:
    rows: list[dict[str, object]] = []
    for message in conversation.messages:
        sender = message.sender
        rows.append({
            "id": message.id, "sender": sender.name if isinstance(sender, RecordedAnswerer) else sender,
            "recorded_sender": isinstance(sender, RecordedAnswerer), "words": message.words,
            "time": _time_text(message.time), "reply_to": message.reply_to, "request": message.request,
            "action": message.action, "local_question": message.local_question,
            "source_slot": message.source_slot,
            **({"review_unavailable": message.review_unavailable} if message.review_unavailable else {}),
            "recipient": message.recipient or "", "unavailable_producer": message.unavailable_producer or "",
            "intent": [message.intent.recipient, message.intent.key] if message.intent is not None else None,
        })
    return json.dumps({
        "version": 1, "origin": conversation.origin, "first": conversation.first, "turn": conversation.turn,
        "messages": rows, "cancelled": sorted(conversation.cancelled),
    }, ensure_ascii=False)


def decode_conversation(raw: str) -> Conversation | None:
    if not raw:
        return None
    data = _fields(cast(object, json.loads(raw)))
    rows = _value(data, "messages")
    if _value(data, "version") != 1 or not isinstance(rows, list):
        raise ValueError("Invalid List conversation.")
    messages: list[Message] = []
    ids: set[str] = set()
    requests: set[str] = set()
    for value in cast(list[object], rows):
        row = _fields(value)
        identity = _nonempty_field(row, "id")
        request = _field(row, "request")
        reply_to = _field(row, "reply_to")
        if identity in ids or (request and request in requests) or (reply_to and reply_to not in ids):
            raise ValueError("Invalid List message reference.")
        ids.add(identity)
        requests.add(request)
        sender_value = _nonempty_field(row, "sender")
        sender = (RecordedAnswerer(sender_value) if _value(row, "recorded_sender") is True
                  else Nate.USER if sender_value == Nate.USER else StaffId(sender_value))
        delivery = _value(row, "intent")
        match delivery:
            case [str(recipient), str(key)] if recipient and key:
                intent = SendIntent(StaffId(recipient), key)
            case None:
                intent = None
            case _:
                raise ValueError("Invalid List message send intent.")
        receiver = _field(row, "recipient")
        unavailable = _field(row, "unavailable_producer") if "unavailable_producer" in row else ""
        messages.append(Message(identity, sender, _field(row, "words"), _read_time(_field(row, "time")),
                                reply_to, request, ConversationAction(_field(row, "action")), intent,
                                _field(row, "local_question"), StaffId(receiver) if receiver else None,
                                StaffId(unavailable) if unavailable else None,
                                _field(row, "source_slot") if "source_slot" in row else "",
                                _field(row, "review_unavailable") if "review_unavailable" in row else ""))
    first = _nonempty_field(data, "first")
    if not messages or first != messages[0].id:
        raise ValueError("Invalid first List message.")
    saved_turn = _nonempty_field(data, "turn")
    turn = ConversationTurn(saved_turn) if saved_turn in ConversationTurn else StaffId(saved_turn)
    cancelled: object = data.get("cancelled", [])
    if not isinstance(cancelled, list) or not all(isinstance(value, str) and value in ids for value in cast(list[object], cancelled)):
        raise ValueError("Invalid cancelled List message.")
    return Conversation(ConversationOrigin(_nonempty_field(data, "origin")), first, turn, tuple(messages),
                        frozenset(cast(list[str], cancelled)))


def exchange_message_id(exchange: Exchange) -> str:
    return f"{exchange.source_key}/{exchange.exchange_id}"


def project_exchanges(exchanges: Iterable[FiledExchange]) -> tuple[Message, ...] | None:
    """Read exchanges with saved bindings and a provable order."""
    messages: list[Message] = []
    for exchange in exchanges:
        if not isinstance(exchange.binding, ExchangeBinding):
            return None
        identity = exchange_message_id(exchange)
        recipient = (exchange.answerer if exchange.direction is Direction.ANSWER_TO_NATE
                     and isinstance(exchange.answerer, str) and not isinstance(exchange.answerer, Nate) else None)
        if exchange.answer is QuestionWithoutAnswer.OPEN and exchange.direction is Direction.ANSWER_TO_NATE and recipient is None:
            return None
        messages.append(Message(identity, exchange.asker, exchange.question, exchange.asked_at,
                                recipient=recipient, source_slot=exchange.binding.slot_id))
        if isinstance(answer := exchange.answer, ExchangeAnswer):
            messages.append(Message(f"{identity}/reply", exchange.answerer, answer.text, answer.time, identity,
                                    action=ConversationAction.REPLY))
    if len(messages) <= 1:
        return tuple(messages)
    if any(isinstance(message.time, TimeNotRecorded) for message in messages):
        return (tuple(messages) if len(messages) == 2 and messages[1].reply_to == messages[0].id else None)
    # A stable sort keeps a question before its reply if both have the same time.
    messages.sort(key=lambda message: cast(datetime, message.time))
    for before, after in zip(messages, messages[1:]):
        if before.time == after.time and after.reply_to != before.id:
            return None
    positions = {message.id: index for index, message in enumerate(messages)}
    if len(positions) != len(messages) or any(
            message.reply_to and positions[message.reply_to] >= index for index, message in enumerate(messages)):
        return None
    return tuple(messages)


def work_prefix(key: str) -> str:
    return "work/" + hashlib.sha256(key.encode()).hexdigest() + "/"


def work_questions(item_questions: tuple[question_record.Question, ...], conversation: Conversation | None,
                   key: str) -> tuple[question_record.Question, ...]:
    if conversation is None:
        return ()
    prefix = work_prefix(key)
    ids = {message.local_question for message in conversation.messages
           if message.request.startswith(prefix) and message.id not in conversation.cancelled}
    return tuple(question for question in item_questions if question.question_id in ids)


def replacement_refusal(conversation: Conversation | None, key: str) -> str:
    """Name the open List question that replaces the request of a card. Give no text when nate asked no later question."""
    replaced = work_questions(project_questions((), conversation), conversation, key)
    if not replaced:
        return ""
    waiting = " or ".join(question.question_id for question in replaced if question.answer is None)
    return "This request has a replacement." + (f" Answer question {waiting}." if waiting else "")


def uncancelled_questions(
    questions: tuple[question_record.Question, ...], conversation: Conversation,
) -> tuple[question_record.Question, ...]:
    """Exclude legacy questions that the conversation ended."""
    if not conversation.cancelled:
        return questions
    ended = {ask.local_question for ask in conversation.messages if ask.id in conversation.cancelled}
    return tuple(q for q in questions if q.answer is not None or q.question_id not in ended)


def project_questions(
    saved: tuple[question_record.Question, ...], conversation: Conversation | None,
) -> tuple[question_record.Question, ...]:
    if conversation is None:
        return saved
    questions = {question.question_id: question for question in saved}
    replies = conversation.replies()
    for message in conversation.messages:
        identity = message.local_question
        if not identity or not isinstance(message.time, datetime) or message.id in conversation.cancelled:
            continue
        question = questions.get(identity)
        if question is None and message.recipient is not None:
            question = question_record.Question(identity, message.time.isoformat(), message.words,
                                                recipient=(question_record.KeeperForUnavailableProducer(
                                                    message.recipient, message.unavailable_producer)
                                                    if message.unavailable_producer else message.recipient))
        if question is None:
            continue
        reply = replies.get(message.id)
        if reply is not None and isinstance(reply.time, datetime) and reply.request:
            question = replace(question, answer=question_record.Answer(reply.words, reply.time.isoformat()))
        questions[identity] = question
    return tuple(questions.values())
