"""Check List conversations on a private copy of the saved records."""

from __future__ import annotations

import argparse
import json
import os
import shutil
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import patch

from scripts.list_stop.admission import admitted
from scripts.production import list_records, list_settings
from scripts.production import list_destination, issues, list_exchange, record_store, staff, the_list, update_registration
from scripts.review_links import answer_sources, list_page, staff_names
from scripts.review_links.page_chrome import PageChrome


def linked_questions(state: Path, keys: set[str]) -> dict[str, Path]:
    names = {key.rsplit("/", 1)[1]: key for key in keys if key.startswith("question/")}
    requests = {key.rsplit("/", 1)[1].encode(): key for key in keys if key.startswith("submission/question/")}
    folders: set[Path] = set()
    for registry in (state / "review-folders").glob("*/question.json"):
        folders.update(Path(path) for path in cast(list[str], json.loads(registry.read_text())))
        folders.add(state / registry.parent.name / "questions")
    matches: dict[str, set[Path]] = {}
    for path in record_store.stored_paths(folders):
        if key := names.get(path.name):
            matches.setdefault(key, set()).add(path.resolve())
        elif requests and path.name.startswith("question-"):
            content = path.read_bytes()
            for request, key in requests.items():
                if request in content:
                    matches.setdefault(key, set()).add(path.resolve())
    return {key: next(iter(paths)) for key, paths in matches.items() if len(paths) == 1}


def copy_records(source: Path, target: Path) -> dict[str, Path]:
    def ignore(folder: str, names: Sequence[str]) -> set[str]:
        return {name for name in names if name.startswith(".")
                and not (Path(folder) == source and name in list_settings.SETTINGS_PATHS)}

    _ = shutil.copytree(source, target / source.parent.name / "list", ignore=ignore)
    keys: set[str] = set()
    for path in (target / source.parent.name / "list").glob("L*.md"):
        with path.open(encoding="utf-8") as stream:
            fields = issues.numbered_header_fields(issues.read_numbered_header(stream))
        if "question_source_key" in fields:
            keys.add(fields["question_source_key"].text)
    copied: dict[str, Path] = {}
    for key, path in linked_questions(source.parent.parent, keys).items():
        folder = target / key
        folder.mkdir(parents=True)
        copied[key] = Path(shutil.copy2(path, folder))
    return copied


def check_row(keeper: staff.StaffId, original: list_records.ListItem, conversation: list_exchange.Conversation,
              members: staff.StaffSnapshot) -> dict[str, str]:
    restored = list_exchange.decode_conversation(list_exchange.encode_conversation(conversation))
    assert restored == conversation
    item = replace(original, conversation=restored)
    assert list_records.unread_answer_ids(item) == list_records.unread_answer_ids(original), item.id
    marks = {list_exchange.exchange_message_id(row): row.answer.read
             for row in the_list.displayed_exchanges(item) if isinstance(row.answer, list_exchange.ExchangeAnswer)}
    for row in original.filed_exchanges:
        if isinstance(row.answer, list_exchange.ExchangeAnswer):
            assert marks[list_exchange.exchange_message_id(row)] == row.answer.read, item.id
    entry = list_page.ListRecord(keeper, item)
    waiting = item.state is not list_records.ItemState.CLOSED and the_list.has_open_question(item)
    agent = the_list.question_needs_nate(item)
    approval = bool(the_list.needs_me_asks(item, members))
    needs_me = the_list.needs_nate(item, members, parked=False, asked_after_park=False)
    names = staff_names.StaffNames(members, read_colors=False)
    note = list_page.question_answering_note(entry, names) if waiting else ""
    if conversation.turn is list_exchange.ConversationTurn.CLOSED:
        expected = "closed"
    elif conversation.turn is list_exchange.ConversationTurn.NATE:
        expected = "question" if conversation.origin is list_exchange.ConversationOrigin.TO_NATE else "answered"
    else:
        expected = "answering"
        first = the_list.new_item_question_agent(item, keeper, members)
        owners = ((staff.StaffId(conversation.turn),) if first is None
                  else dict.fromkeys((first, *list_page.open_question_recipients(entry))))
        labels = ", ".join(names.html(owner, list_page.owner_name(members, owner)) for owner in owners)
        assert note == f'<small data-open-question-note>{labels} answering</small>', item.id
    assert bool(note) == (expected == "answering"), item.id
    unread = bool(list_records.unread_answer_ids(item))
    reply = list_page.item_reply(item, parked=False, unread_reply=unread,
                                 open_question=waiting, open_ask=approval, agent_question=agent)
    chip = reply.chip
    read = expected == "answered" and not unread
    if not isinstance(chip, the_list.ListChip):
        assert read or expected == "closed" and item.question_kind is list_records.NoQuestionItem.ORDINARY, item.id
        chip = list_page.list_chip(item.state, parked=False, marks=item.marks)
        expected = chip.value
    elif read:
        # nate read the answer, so the row shows the state of the item or a saved Tell.
        assert chip is not the_list.ListChip.ANSWERED, item.id
        expected = chip.value
    counts: dict[str, Counter[str]] = {facet.name: Counter() for facet in list_page.FILTER_FACETS}
    followup = the_list.has_open_followup(item)
    assert list_page.count_list_row(entry, chip, {"show": "all"}, counts, needs_me=needs_me, open_ask=approval,
                                    agent_question=agent, open_followup=followup, parked=False, matches_tags=True)
    chips = [expected]
    if expected != "needs-me" and (expected == "question" or approval or (
            list_records.ItemMark.NEEDS_ME in item.marks and item.question_kind is list_records.NoQuestionItem.ORDINARY)):
        chips.append("needs-me")
    assert counts["show"] == Counter(["all", *chips]), (item.id, counts["show"])
    return {"marks": json.dumps(list_records.ordered_marks(item.marks)), "id": item.id, "state": item.state.value, "replyChip": reply.chip.value,
            "conversationChip": reply.chip.value if list_page.conversation_membership(item) else "",
            "agentQuestion": str(agent).lower(), "openAsk": str(approval).lower(),
            "openFollowup": str(followup).lower(), "needsMe": str(needs_me).lower(), "expected": json.dumps(chips)}


def check_filters(root: Path, rows: list[dict[str, str]]) -> None:
    start = list_page.SCRIPT.index("let stopQuestions=")
    end = list_page.SCRIPT.index("const questionType=", start)
    page = root / "filters.html"
    constants = "\n".join(line for line in list_page.SCRIPT.splitlines() if line.startswith((
        "const deliveryParking=", "const chipByState=", "const isParked=", "const itemMarks=", "const chipByMark=")))
    _ = page.write_text("<body><script>" + constants + list_page.SCRIPT[start:end] + "const rows=" + json.dumps(rows) + """
const failures=rows.filter(row=>JSON.stringify(listFilterChips(row))!==JSON.stringify(JSON.parse(row.expected)));
document.body.textContent=failures.length ? JSON.stringify(failures) : "filters passed";
</script></body>""")
    browser = PageChrome("google-chrome", ())
    try:
        dom = browser.dom(page.as_uri(), None)
        assert "<body>filters passed</body>" in dom.stdout, dom.stdout[:600]
    finally:
        browser.close()
    print(f"PASS read marks, wait lines, server counts and Chrome filters for {len(rows)} rows")


def exercise(keeper: staff.StaffId, template: list_records.ListItem, recipient: staff.StaffId,
             members: staff.StaffSnapshot, checks: list[dict[str, str]]) -> None:
    origin = template.native_question
    assert isinstance(origin, list_records.NativeQuestionItem)
    initial, = (exchange for exchange in template.filed_exchanges if exchange.exchange_id == "initial")
    initial = list_exchange.FiledExchange(
        initial.source, initial.source_key, initial.exchange_id, initial.direction, initial.question, initial.asked_at,
        initial.asker, initial.answerer, list_exchange.QuestionWithoutAnswer.OPEN,
        binding=list_exchange.ExchangeBinding(list_exchange.QuestionRecord("initial"), list_exchange.ReplyWithoutEvent.NO_ANSWER))
    seeded = the_list.add(keeper, "Copied proof question to Nate", owner=recipient, source="nate", changes={})
    store = record_store.NumberedRecords(keeper, "list", "L", "list item", list_records.ListError)
    with store.locked():
        fields, body = store.read(seeded.id)
        fields.update(question_kind=origin.kind.value, question_source_key=origin.source_key,
                      item_type=list_records.ItemType.QUESTION.value,
                      filed_exchanges=list_exchange.encode((initial,)))
        store.write(seeded.id, fields, body)
    followup, = (exchange for exchange in template.filed_exchanges if exchange.exchange_id == "followup:1")
    asked = the_list.save_message(
        keeper, seeded.id, sender=list_exchange.Nate.USER, action=list_exchange.ConversationAction.ASK,
        words=followup.question, request="L2900-ask", recipient=recipient)
    assert asked is not None and asked.item.conversation is not None
    assert asked.item.conversation.membership() is list_exchange.ConversationMembership.WAITING
    assert asked.message.words == followup.question
    checks.append(check_row(keeper, asked.item, asked.item.conversation, members))
    assert isinstance(followup.answer, list_exchange.ExchangeAnswer)
    replied = the_list.save_message(
        keeper, seeded.id, sender=recipient, action=list_exchange.ConversationAction.REPLY,
        words=followup.answer.text, request="L2900-reply", reply_to=asked.message.id)
    assert replied is not None and replied.item.conversation is not None
    assert replied.item.conversation.membership() is list_exchange.ConversationMembership.QUESTIONS
    print("PASS L2900 replay saves the Ask before the reply and returns only to Questions")
    answer = the_list.save_message(keeper, seeded.id, sender=list_exchange.Nate.USER,
                                  action=list_exchange.ConversationAction.ANSWER, words="The check passed.",
                                  request="first-answer", reply_to=list_exchange.exchange_message_id(initial))
    assert answer is not None and answer.item.conversation is not None
    assert answer.item.conversation.membership() is list_exchange.ConversationMembership.CLOSED
    print("PASS new question to Nate ends when Nate answers its first message")

    for order in ((0, 1), (1, 0)):
        item = the_list.add(keeper, "Copied proof question from Nate", owner=recipient, source="nate", changes={})
        asks: list[the_list.SavedMessage] = []
        for index in range(3):
            saved = the_list.save_message(
                keeper, item.id, sender=list_exchange.Nate.USER, action=list_exchange.ConversationAction.ASK,
                words=f"Proof question {index}", request=f"ask-{index}", recipient=recipient, notify=True)
            assert saved is not None and saved.item.conversation is not None
            assert saved.item.conversation.membership() is list_exchange.ConversationMembership.WAITING
            asks.append(saved)
            if index == 0:
                first = the_list.save_message(
                    keeper, item.id, sender=recipient, action=list_exchange.ConversationAction.REPLY,
                    words="First reply", request="reply-first", reply_to=saved.message.id)
                assert first is not None and first.item.conversation is not None
                assert first.item.conversation.membership() is list_exchange.ConversationMembership.ANSWERED
                print(f"PASS new question from Nate returns to Answered (reply order {order})")
        for position, index in enumerate(order):
            result = the_list.save_message(
                keeper, item.id, sender=recipient, action=list_exchange.ConversationAction.REPLY,
                words=f"Reply to follow-up {index}", request=f"reply-{index}", reply_to=asks[index + 1].message.id)
            assert result is not None and result.item.conversation is not None
            expected = (list_exchange.ConversationMembership.WAITING if position == 0
                        else list_exchange.ConversationMembership.ANSWERED)
            assert result.item.conversation.membership() is expected
        print(f"PASS two follow-ups and both replies (reply order {order})")

    item = the_list.add(keeper, "Copied proof failed send", owner=recipient, source="nate", changes={})
    def save() -> the_list.SavedMessage | None:
        return the_list.save_message(
            keeper, item.id, sender=list_exchange.Nate.USER, action=list_exchange.ConversationAction.ASK,
            words="Was the proof saved?", request="failed-send", recipient=recipient, notify=True)

    saved = save()
    assert saved is not None and saved.message.intent is not None

    def send(_: list_exchange.SendIntent) -> None:
        current = list_records.load(keeper, item.id)
        assert current.conversation is not None and current.conversation.messages == (saved.message,)
        raise OSError("Proof transport failure")

    try:
        send(saved.message.intent)
    except OSError:
        print("PASS failed transport sees the saved words, turn, and intent")
    retry = save()
    assert retry is not None and retry.repeated and retry.message == saved.message
    print("PASS replay returns the same message and send intent")


@admitted
def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("list_directory", type=Path)
    source = cast(Path, parser.parse_args().list_directory)
    keeper = staff.StaffId(source.parent.name)
    members = staff.local_snapshot()
    with TemporaryDirectory(prefix="list-conversation-proof-") as directory:
        root = Path(directory)
        copies = copy_records(source, root)
        with patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": directory, "REVIEW_LINKS_ROOT": str(root / "delivery")}):
            rows = the_list.records(keeper, include_closed=True)
            cases = [item for item in rows if any(exchange.exchange_id.startswith("followup:")
                                                 for exchange in the_list.question_item_exchanges(item))]
            print(f"Copied {len(rows)} List records and {len(copies)} linked Question records")
            print(f"Found {len(cases)} items with a filed follow-up")
            assert len(cases) >= 32 and any(item.id == "L2900" for item in cases)
            checks: list[dict[str, str]] = []
            for item in cases:
                origin = item.native_question
                assert isinstance(origin, list_records.NativeQuestionItem)
                path = copies.get(origin.source_key)
                if path is None:
                    print(f"LEGACY {item.id}: no unique source Question")
                    continue
                # TEMPORARY: removed in List 2973 phase 4
                record = update_registration.read_question_record(path)
                selected = answer_sources.conversation_source(
                    record, members, destination=list_destination.ListDestination(keeper, item.number))
                if selected is None:
                    print(f"LEGACY {item.id}: no verified binding or message order")
                    continue
                conversation = selected.conversation
                assert len({message.id for message in conversation.messages}) == len(conversation.messages)
                checks.append(check_row(keeper, item, conversation, members))
                print(f"PASS {item.id}: {len(conversation.messages)} messages, {conversation.membership()}")
            item = next(item for item in cases if item.id == "L2900")
            assert not isinstance(item.owner, list_records.UnassignedOwner)
            exercise(keeper, item, item.owner, members, checks)
            check_filters(root, checks)


if __name__ == "__main__":
    main()
