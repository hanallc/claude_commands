"""Move verified question history from a home directory copy to its List items."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import cast
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.user_zone import user_zone
from scripts.list_stop.admission import admitted
from scripts.production import change_review, change_routing, list_exchange as ex, list_records, staff, the_list, update_registration
from scripts.review_links import answer_sources, image_store, new_item_dialog, question_record, review_events, review_items

STATE = Path(".local/state/showrunner")
REVIEW = Path(".local/share/review-links")
ASKS = Path(".local/state/message/review-asks.jsonl")
VAULT = Path("rust/hanadocs/issues")
CHANGES = Path("rust/hanadocs/change-review")
STAFF = ".local/state/staff/staff.json"
PATTERNS = (STAFF, f"{CHANGES}/change-review - *.md", f"{STATE}/*/list/L*.md", f"{STATE}/*/questions/*.md", f"{VAULT}/*.md",
            f"{STATE}/outstanding/*.jsonl", f"{STATE}/.list-exchanges/*", str(ASKS),
            f"{REVIEW}/.review-link-delivery-*", f"{REVIEW}/images/*/.review-link-image.json",
            f"{REVIEW}/images/.review-link-image-answers-*.json")
type Fields = dict[str, object]


def fields(value: object) -> Fields:
    if not isinstance(value, dict):
        raise ValueError("Expected a record.")
    return cast(Fields, value)


def read(raw: str) -> Fields:
    return fields(cast(object, json.loads(raw)))


def archive(root: Path, output: Path) -> list[Path]:
    """Keep one complete archive before the first write. Never update it on retry."""
    files: list[Path] = []
    for pattern in PATTERNS:
        for path in sorted(root.glob(pattern)):
            if path.resolve() != path:
                raise ValueError(f"Cannot use a linked path {path}")
            if path.is_file() and path.suffix != ".lock":
                files.append(path)
    if not any(path.parent.name == "list" for path in files):
        raise ValueError("The root has no List items.")
    saved = output / "history.zip"
    if not saved.exists():
        with NamedTemporaryFile(dir=output) as temporary:
            with ZipFile(temporary, "w", ZIP_DEFLATED) as data:
                for path in files:
                    data.write(path, path.relative_to(root))
            temporary.flush()
            os.fsync(temporary.fileno())
            os.link(temporary.name, saved)
    with ZipFile(saved) as data:
        if set(data.namelist()) != {str(path.relative_to(root)) for path in files}:
            raise ValueError("The input files changed since the archive.")
        for path in files:
            original = data.read(str(path.relative_to(root)))
            if path.parent.name != "list" and original != path.read_bytes():
                raise ValueError(f"The source changed since the archive. Check {path}.")
    return files


@dataclass(frozen=True)
class DeliveryQuestion:
    words: str
    answer: str = ""
    message_id: str = ""
    slot_id: str = ""


@dataclass
class Row:
    keeper: staff.StaffId
    item: list_records.ListItem
    records: dict[str, str] = field(default_factory=dict)
    exchanges: dict[str, ex.FiledExchange] = field(default_factory=dict)
    slots: dict[str, DeliveryQuestion] = field(default_factory=dict)
    intents: dict[str, tuple[ex.SendIntent, str]] = field(default_factory=dict)

    def include(self, value: ex.Exchange) -> None:
        key = ex.exchange_message_id(value)
        saved = self.exchanges.get(key)
        if saved is None:
            self.exchanges[key] = ex.FiledExchange.from_exchange(value)
            return
        if saved.question != value.question or (isinstance(saved.answer, ex.ExchangeAnswer)
                and isinstance(value.answer, ex.ExchangeAnswer) and saved.answer.text != value.answer.text):
            raise ValueError(f"Conflicting words for {key}")
        if not isinstance(saved.answer, ex.ExchangeAnswer):
            self.exchanges[key] = saved.updated(value)

    def verify_deliveries(self, messages: tuple[ex.Message, ...]) -> None:
        """Reserve identified Asks before matching legacy slots by their words."""
        available = {m.id: m for m in messages if m.action is ex.ConversationAction.ASK}
        replies = {(m.reply_to, m.words) for m in messages
                   if m.action in (ex.ConversationAction.ANSWER, ex.ConversationAction.REPLY)}
        by_slot = {m.source_slot: m.id for m in available.values() if m.source_slot}

        def required_id(slot: DeliveryQuestion) -> str:
            return slot.message_id or by_slot.get(slot.slot_id, "")

        # An unanswered slot can match more Asks than a slot with a saved answer.
        for name, slot in sorted(self.slots.items(), key=lambda pair: (
                not required_id(pair[1]), not pair[1].answer)):
            identity = required_id(slot)
            match = next((m.id for m in available.values()
                          if (m.id == identity if identity else not m.source_slot)
                          and m.words.split() == slot.words.split()
                          and (not slot.answer or (m.id, slot.answer) in replies)), None)
            if match is None:
                raise ValueError(f"Missing conversation words for {name}")
            del available[match]

    def save(self) -> bool:
        before = self.item
        history = read(before.question_history or "{}")
        for key, value in self.records.items():
            if history.setdefault(key, value) != value:
                raise ValueError(f"Conflicting history for {key}")
        for key, value in self.exchanges.items():
            if isinstance(value.answer, ex.ExchangeAnswer):
                _ = history.setdefault("read/" + key, value.answer.read.value)
        encoded = json.dumps(history, ensure_ascii=False, sort_keys=True)
        old = before.conversation
        messages = {message.id: message for message in old.messages} if old else {}
        cancelled: set[str] = set(old.cancelled) if old else set()
        origin = old.origin if old else (ex.ConversationOrigin.TO_NATE
            if before.question_kind is list_records.QuestionItemKind.TO_NATE else ex.ConversationOrigin.FROM_NATE)
        local = {question.question_id: question for question in before.questions}
        for event in before.log:
            if isinstance(event.what, list_records.QuestionClosed):
                closed = event.what.question
                if closed.question_id not in local:
                    local[closed.question_id] = closed
                    cancelled.add(closed.question_id)
        for entry in self.exchanges.values():
            projected = ex.project_exchanges((entry,))
            if not projected:
                raise ValueError("The exchange has no verified binding.")
            prompt = projected[0]
            if entry.source is ex.Source.LIST and entry.exchange_id in local:
                question = local[entry.exchange_id]
                if question.words != prompt.words:
                    raise ValueError("The local question changed.")
                prompt = replace(prompt, id=question.question_id, local_question=question.question_id,
                                 recipient=question.recipient_id(self.keeper))
            if entry.answer is ex.QuestionWithoutAnswer.CLOSED:
                cancelled.add(prompt.id)
            for message in (prompt, *(replace(reply, reply_to=prompt.id) for reply in projected[1:])):
                previous = messages.get(message.id)
                if message.reply_to:
                    previous = next((m for m in messages.values() if m.reply_to == message.reply_to
                                     and m.action in (ex.ConversationAction.ANSWER, ex.ConversationAction.REPLY)), previous)
                if previous is not None and previous.words != message.words:
                    raise ValueError("The saved message changed.")
                if previous is None:
                    messages[message.id] = message
        for question in local.values():
            if question.question_id not in messages:
                messages[question.question_id] = ex.Message(question.question_id, ex.Nate.USER, question.words,
                    review_items.moment(question.asked_at, user_zone()), recipient=question.recipient_id(self.keeper),
                    local_question=question.question_id)
        for identity, (intent, words) in self.intents.items():
            message = messages[identity]
            if message.words != words:
                raise ValueError("The pending send names a different question.")
            if message.intent not in (None, intent):
                raise ValueError("The pending send changed.")
            messages[identity] = replace(message, intent=intent)
        ordered = tuple(messages.values())
        if ordered and (not old or tuple(messages) != tuple(m.id for m in old.messages)):
            if all(isinstance(m.time, datetime) for m in ordered):
                ordered = tuple(sorted(ordered, key=lambda m: cast(datetime, m.time)))
                for left, right in zip(ordered, ordered[1:]):
                    if left.time == right.time and right.reply_to != left.id:
                        raise ValueError("Two messages have the same time without a reply link.")
            elif len(ordered) > 1 and not (len(ordered) == 2 and ordered[1].reply_to == ordered[0].id):
                raise ValueError("Cannot prove the message order.")
        self.verify_deliveries(ordered)
        if (old.messages if old else ()) == ordered and before.question_history == encoded:
            return False
        the_list.save_question_history(self.keeper, before, encoded, ordered, origin, frozenset(cancelled))
        return True


class Move:
    def __init__(self, root: Path, members: staff.StaffSnapshot) -> None:
        self.root: Path = root
        self.members: staff.StaffSnapshot = members
        self.rows: dict[str, Row] = {}
        self.index: defaultdict[str, set[str]] = defaultdict(set)
        self.previous: defaultdict[str, set[str]] = defaultdict(set)
        self.note_counts: Counter[str] = Counter()
        self.change_logs: dict[str, tuple[str, str]] = {}
        self.counts: Counter[str] = Counter()
        self.missing: dict[str, str] = {}
        self.assigned: dict[str, str] = {}
        self.failures: dict[str, str] = {}

    def name(self, path: Path) -> str:
        return str(path.relative_to(self.root))

    def bind(self, path: Path, address: str) -> None:
        self.index[self.name(path)].add(address)
        for base in (Path.home(), self.root):
            self.index[change_routing.delivery_name(base / self.name(path), path.stem)].add(address)

    def destination(self, name: str, keys: list[str]) -> Row | None:
        matches = self.previous.get(name) or {address for key in keys for address in self.index.get(key, ())}
        if len(matches) != 1 or not matches.issubset(self.rows):
            self.missing[name] = "missing link" if not matches else "missing or conflicting item " + ", ".join(sorted(matches))
            return None
        address, = matches
        self.assigned[name] = address
        return self.rows[address]

    def add_list(self, path: Path) -> None:
        keeper = staff.StaffId(path.parent.parent.name)
        item = list_records.load(keeper, path.stem)
        address = f"{keeper}/{item.id}"
        row = self.rows[address] = Row(keeper, item)
        for name in read(item.question_history or "{}"):
            self.previous[name].add(address)
        self.bind(path, address)
        for key in (address, f"list/{address}", item.id, *item.reviews):
            self.index[key].add(address)
        if isinstance(item.native_question, list_records.NativeQuestionItem):
            self.index[item.native_question.source_key].add(address)
        for saved in item.filed_exchanges:
            self.index[saved.source_key].add(address)
            row.include(saved)
        if item.questions or item.filed_exchanges or item.conversation:
            self.counts["existing_items"] += 1
            # TEMPORARY. Phase 5 removes the legacy List exchange reader.
            for entry in answer_sources._list_exchanges(  # pyright: ignore[reportPrivateUsage]
                    list_records.ScannedListRow(keeper, item), self.members, user_zone()):
                row.include(entry)

    def note(self, path: Path) -> None:
        raw = path.read_text(encoding="utf-8")
        if not re.search(r"(?m)^record_type: question$", raw):
            return
        name = self.name(path)
        self.counts["notes"] += 1
        # TEMPORARY. Phase 5 removes the source Question reader.
        record = update_registration.read_question_record(path)
        question = record.item.get("question", record.item["text"])
        signature = json.dumps([record.owner, record.item["text"], question])
        self.note_counts[signature] += 1
        key = update_registration.staff_question_source_key(record)
        if "review_submission" in record.item:
            request = new_item_dialog.read_submission(record.item["review_submission"]).request_id
            key = f"submission/question/{request}"
        reservation = self.root / STATE / ".list-exchanges" / hashlib.sha256(key.encode()).hexdigest()
        if reservation.is_file():
            _, address = reservation.read_text().split()
            self.index[key].add(address)
        row = self.destination(name, [key, update_registration.staff_question_source_key(record)])
        if row is None:
            return
        address = self.assigned[name]
        self.bind(path, address)
        self.index[update_registration.staff_question_source_key(record)].add(address)
        self.index[signature].add(address)
        saved = tuple(value for value in row.exchanges.values() if value.source_key == key)
        events = review_events.decode(record.item.get("review_log", ""))
        for exchange in saved:
            if exchange.asked_at is ex.TimeNotRecorded.ABSENT:
                prompts = [event for event in events if event.who == "nate" and event.words == "question: " + exchange.question]
                if len(prompts) == 1 and sum(e.question == exchange.question for e in saved) == 1:
                    row.exchanges[ex.exchange_message_id(exchange)] = replace(exchange, asked_at=prompts[0].time)
        unresolved: list[tuple[str, int]] = []
        accepted = answer_sources.ExchangeVerifier(record, user_zone(), self.members, saved).resolve(key, (), unresolved)
        if unresolved or accepted.conflicting_ids:
            count = sum(number for _, number in unresolved)
            conflicts = ", ".join(sorted(accepted.conflicting_ids))
            detail = f" (conflicting exchanges: {conflicts})" if conflicts else ""
            raise ValueError(f"{key} has {count} unresolved replies{detail}")
        for exchange in accepted:
            row.include(exchange)
        if "review_submission" in record.item:
            filed = datetime.fromisoformat(record.item["since"])
            # Legacy submissions omit the zone. Compare their clock time with the saved receipt.
            if not any(value.source_key == key and value.question == question
                       and isinstance(value.asked_at, datetime)
                       and (value.asked_at if filed.tzinfo else value.asked_at.replace(tzinfo=None)) == filed
                       for value in row.exchanges.values()):
                superseded = any(e.who == "nate" and e.words == "Superseded followup: " + question for e in events)
                if not superseded and record.status != "closed":
                    raise ValueError("Cannot verify the original submission status.")
                row.include(ex.Exchange(ex.Source.SCOPED_REPLY, key, "initial", ex.Direction.ANSWER_TO_NATE,
                    question, review_items.aware(filed, user_zone()), ex.Nate.USER, record.owner,
                    ex.QuestionWithoutAnswer.CLOSED,
                    binding=ex.ExchangeBinding(ex.QuestionRecord("initial"), ex.ReplyWithoutEvent.NO_ANSWER)))
        row.records[name] = raw

    def picture(self, path: Path) -> None:
        # TEMPORARY. Phase 5 removes the picture and answer sidecar reads.
        record = cast(image_store.ImageRecord, cast(object, read(path.read_text())))
        if not record.get("questions"):
            return
        key = f"image/{record['id']}"
        keys = [key]
        if "list_item" in record:
            keys.append(f"{record['list_keeper']}/{record['list_item']}" if "list_keeper" in record else record["list_item"])
        entries = {value.exchange_id: value for value in answer_sources._picture_exchanges(  # pyright: ignore[reportPrivateUsage]
            self.root / REVIEW, {}, user_zone(), [record])}
        for value in record.get("questions", []):
            question = question_record.read(value)
            self.counts["picture_questions"] += 1
            name = f"{self.name(path)}#{question.question_id}"
            row = self.destination(name, keys)
            if row is None:
                continue
            self.bind(path, self.assigned[name])
            if question.question_id in entries:
                row.include(entries[question.question_id])
            else:
                row.include(ex.Exchange(ex.Source.PICTURE, key, question.question_id, ex.Direction.ANSWER_TO_NATE,
                    question.words, review_items.moment(question.asked_at, user_zone()), ex.Nate.USER,
                    question.recipient_id(staff.StaffId(record["owner"])), ex.QuestionWithoutAnswer.OPEN,
                    binding=ex.ExchangeBinding(ex.QuestionRecord(question.question_id), ex.ReplyWithoutEvent.NO_ANSWER)))
            row.records[name] = json.dumps(value, ensure_ascii=False)
            sidecar = path.parent.parent / f".review-link-image-answers-{record['id']}.json"
            if sidecar.exists():
                row.records[self.name(sidecar)] = sidecar.read_text()

    def log(self, path: Path) -> None:
        # TEMPORARY. Phase 5 removes both legacy log readers.
        for number, line in enumerate(path.read_text().splitlines(), 1):
            name = f"{self.name(path)}:{number}"
            try:
                entry = read(line)
                if path.name == ASKS.name:
                    keys = re.findall(r"--item\s+['\"]?([^\s'\"]+)", str(entry.get("text", "")))
                    kind = "review_asks"
                elif "question" in entry:
                    keys = [json.dumps([path.name.split(".")[0], entry["text"], entry["question"]])]
                    kind = "answers" if ".answered." in path.name else "history"
                else:
                    continue
                self.counts[kind] += 1
                if kind != "review_asks" and self.note_counts[keys[0]] > 1:
                    self.missing[name] = "ambiguous question history"
                    continue
                if row := self.destination(name, keys):
                    row.records[name] = line
            except (ValueError, KeyError) as error:
                self.failures[name] = str(error)

    def changes(self, path: Path) -> None:
        # TEMPORARY. Phase 5 removes the Change row lookup.
        columns: list[str] = []
        for line in path.read_text().splitlines():
            if not line.startswith("|"):
                continue
            cells = change_review._cells(line)  # pyright: ignore[reportPrivateUsage]
            if cells and cells[0] == "#":
                columns = cells
            if not cells or not re.fullmatch(r"C[1-9][0-9]*", cells[0]):
                continue
            row = dict(zip(columns, cells))
            key = path.stem.removeprefix("change-review - ") + "/" + cells[0]
            links = self.index[key] | self.index.get(row.get("Item", ""), set())
            for base in (self.root, Path.home()):
                name = change_routing.delivery_name(base / self.name(path), cells[0])
                self.index[name].update(links)
                self.change_logs[name] = key, change_review._plain(row.get("Review log", ""))  # pyright: ignore[reportPrivateUsage]

    def delivery(self, path: Path) -> None:
        # TEMPORARY. Phase 5 removes the delivery file reader.
        raw = path.read_text()
        data = read(raw)
        if not data.keys() & {"question", "question_attempt", "user_answer", "earlier_questions"}:
            return
        self.counts["delivery"] += 1
        name = self.name(path)
        attempt = fields(data.get("question_attempt", {}))
        source = fields(attempt.get("source", {}))
        keys = [path.name]
        for ref in (source.get("path"), fields(data.get("user_answer", {})).get("source")):
            if isinstance(ref, str):
                for base in (self.root, Path.home()):
                    if Path(ref).is_relative_to(base):
                        keys.append(str(Path(ref).relative_to(base)))
        row = self.destination(name, keys)
        if row is None:
            return
        slot = fields(data.get("question", {}))
        if change := self.change_logs.get(path.name):
            key, log = change
            if log:
                row.records[name + "#review-log"] = log
            if slot and slot.get("kind") != "feedback":
                answer = str(slot.get("answer") or "")
                events = review_items.dated_review_log(log, user_zone())
                identity = str(slot["question_id"])
                words = str(slot["text"])
                prompts = [e for e in events if e.who == "nate" and e.words == "question: " + words
                           and e.feedback_request_id in ("", identity)]
                replies = [e for e in events if e.words == "Answer: " + answer
                           and e.feedback_request_id in ("", "answer:" + identity)]
                if len(prompts) > 1 or len(replies) > 1:
                    raise ValueError("Ambiguous question or answer time.")
                if answer:
                    responder = ex.resolved_answerer(replies[0].who, self.members) if replies else ex.UNRECORDED_ANSWERER
                    response = ex.ExchangeAnswer(answer, replies[0].time if replies else ex.TimeNotRecorded.ABSENT,
                                                 ex.AnswerRead.UNKNOWN)
                else:
                    if isinstance(row.item.owner, list_records.UnassignedOwner) or not prompts:
                        raise ValueError("Missing Change question owner or prompt.")
                    responder = row.item.owner
                    response = ex.QuestionWithoutAnswer.OPEN
                row.include(ex.Exchange(ex.Source.SCOPED_REPLY, key, identity, ex.Direction.ANSWER_TO_NATE,
                    words, prompts[0].time if prompts else ex.TimeNotRecorded.ABSENT, ex.Nate.USER, responder,
                    response, binding=ex.ExchangeBinding(ex.QuestionSlot(identity),
                        ex.ReplyWithoutEvent.SLOT if answer else ex.ReplyWithoutEvent.NO_ANSWER)))
        if slot and slot.get("kind") != "feedback":
            row.slots[name] = DeliveryQuestion(str(slot["text"]), str(slot.get("answer") or ""),
                                               slot_id=str(slot.get("question_id", "")))
        for slot_id, text in fields(data.get("earlier_questions", {})).items():
            row.slots[f"{name}#earlier/{slot_id}"] = DeliveryQuestion(str(text), slot_id=slot_id)
        if attempt:
            identity = str(source["question_id"])
            if source.get("item_id") != row.item.id:
                identity = f"image/{source['item_id']}/{identity}"
            words = str(source["words"])
            row.slots[name + "#attempt"] = DeliveryQuestion(words, message_id=identity)
            if attempt.get("state") not in ("sent", "failed"):
                intent = ex.SendIntent(staff.StaffId(str(attempt["recipient_id"])), str(attempt["message_id"]))
                pending = intent, words
                if row.intents.setdefault(identity, pending) != pending:
                    raise ValueError("Two deliveries claim the same pending question.")
                self.counts["pending"] += 1
        row.records[name] = raw

    def run(self, files: list[Path], output: Path) -> None:
        for path in files:
            if path.parent.name == "list":
                self.add_list(path)
        for path in files:
            try:
                if path.parent == self.root / CHANGES:
                    self.changes(path)
                elif path.suffix == ".md" and path.parent.name in ("questions", "issues"):
                    self.note(path)
                elif path.name == ".review-link-image.json":
                    self.picture(path)
            except (ValueError, KeyError, OSError, update_registration.RegistrationFailure) as error:
                self.failures[self.name(path)] = str(error)
        for path in files:
            try:
                if path.suffix == ".jsonl":
                    self.log(path)
                elif path.name.startswith(".review-link-delivery-"):
                    self.delivery(path)
            except (ValueError, KeyError, OSError) as error:
                self.failures[self.name(path)] = str(error)
        blocked = {self.assigned[name] for name in self.failures if name in self.assigned}
        for address, row in self.rows.items():
            if address in blocked:
                self.failures[address] = "A source record failed validation."
                continue
            if not (row.records or row.exchanges or row.item.questions):
                continue
            try:
                if row.save():
                    self.counts["items_written"] += 1
            except (ValueError, KeyError, OSError) as error:
                self.failures[address] = str(error)
        for name, address in self.assigned.items():
            if address in self.failures or name in self.failures:
                continue
            item = self.rows[address].item
            merged = bool(item.questions or item.filed_exchanges or item.conversation)
            self.counts["merged" if merged else "moved"] += 1
        for key in ("moved", "merged", "items_written"):
            _ = self.counts.setdefault(key, 0)
        self.counts["no_destination"] = len(self.missing)
        self.counts["failures"] = len(self.failures)
        for label, values in (("no-destination", self.missing), ("failures", self.failures),
                              ("destinations", self.assigned), ("counts", self.counts)):
            write_text_atomic(output / f"{label}.json", json.dumps(values, indent=2, sort_keys=True) + "\n",
                              new_file_mode=0o600)


def move(root: Path, output: Path, *, live: bool = False) -> Move:
    root, output = root.resolve(strict=True), output.resolve()
    home = Path.home().resolve()
    if (root == home) != live or (root / STATE).resolve() != root / STATE:
        raise ValueError("Use a copy of the home directory. Only --live permits the actual home directory.")
    if output.is_relative_to(root) or any(output.is_relative_to(home / folder) for folder in (STATE, REVIEW, VAULT)):
        raise ValueError("Keep the archive outside the record folders.")
    if not live:
        for path in root.rglob("*"):
            if path.is_symlink():
                raise ValueError(f"Cannot use a linked path {path}")
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    files = archive(root, output)
    with patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(root / STATE), "REVIEW_LINKS_ROOT": str(root / REVIEW),
                                "STAFF_FILE": str(root / STAFF)}):
        members = staff.local_snapshot() if (root / STAFF).is_file() else staff.StaffSnapshot(())
        result = Move(root, members)
        result.run(files, output)
        return result


@admitted
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--root", type=Path, required=True)
    _ = parser.add_argument("--output", type=Path, required=True)
    _ = parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    result = move(cast(Path, args.root), cast(Path, args.output), live=cast(bool, args.live))
    print(json.dumps(result.counts, sort_keys=True))
    return int(bool(result.failures))


if __name__ == "__main__":
    raise SystemExit(main())
