"""Record nate's yes for new public Hana names, and verify it again at check time (Lists 2968 and 3007).

A producer shows nate a review item with its public names. nate gives the yes in that producer's tab,
or on the Review, List or Mockups page. `record` saves a pointer to the source of the yes. The public item check
reads each pointer and verifies the yes again from the source:

1. The source reader (behavior_request.source_words) gives the yes as words nate typed or sent.
   A session record needs a prompt record line. A List record or a staff question gives the page answers.
2. The words are a clear yes with no part-yes words.
3. The text that nate saw names each public name. In a session record, that is the assistant text before
   the prompt, after the last earlier clear yes, so a question and its answer stay in it. In a saved record,
   each answer keeps only the text of the thing nate answered: a picture, a question, or the item.
   A Tell keeps only the item fields with no change after the Tell.
4. A record path to a staff question must be in the state folders.

A pointer that fails a check approves nothing, so a record written by a claim alone does nothing.
"""
from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import NotRequired, TypedDict, cast

from scripts.list_stop.admission import admitted
from scripts.lib import atomic_file, transcripts
from scripts.lib.showrunner_state import state_root
from scripts.production import (
    behavior_request, change_routing, list_records, record_store, staff, transcript_quotes, update_registration,
)
from scripts.production.nate_turns import NateWords
from scripts.review_links import image_store

FOLDER = "typed-yes"
PICTURE_ID = re.compile(r"[0-9a-f]{12}")
PUBLIC_NAME = re.compile(r"(?P<crate>\w+) (?P<kind>\w+) (?P<path>\w+(?:::\w+)?)")
WORD = re.compile(r"[a-z']+")
YES_WORDS = frozenset(("yes", "y", "yep", "yeah", "approve", "approved", "ok", "okay", "fine", "good", "lgtm",
                       "sure", "agreed"))
PART_WORDS = frozenset(("no", "not", "nope", "never", "don't", "dont", "except", "but", "without", "instead",
                        "rename", "change", "wait", "later", "hold", "next", "skip", "show", "simplify",
                        "elaborate", "more"))
# nate often asks with no question mark.
QUESTION_WORDS = frozenset(("what", "what's", "whats", "why", "how", "which", "who", "where", "when", "does",
                            "mean", "explain", "concern", "question", "should", "could", "shall"))
ASK_AGAIN = "No record. Ask nate again in this sitting."


class YesRecord(TypedDict):
    time: str
    words: str
    names: list[str]
    # A record has one of the two pointers: a session id, or the path of a saved record.
    session: NotRequired[str]
    source: NotRequired[str]


@dataclass(frozen=True)
class Session:
    session_id: str


type Source = Session | Path


class YesRefused(Exception):
    """The prompt is not a yes that the check can count."""


@dataclass(frozen=True)
class SessionPrompts:
    prompts: tuple[NateWords, ...]
    screens: tuple[tuple[datetime, str], ...]

    def screen(self, prompt: NateWords) -> str:
        """Join the assistant text before this prompt and after the last earlier clear yes."""
        start = max((other.time for other in self.prompts
                     if other.time < prompt.time and not words_problem(other.text)), default=None)
        return "\n".join(text for moment, text in self.screens
                         if moment < prompt.time and (start is None or moment > start))


@dataclass(frozen=True)
class RecordPrompts:
    """The page answers in one saved record, each with the text that it answers."""

    answers: tuple[tuple[NateWords, str], ...]

    @property
    def prompts(self) -> tuple[NateWords, ...]:
        return tuple(words for words, _shown in self.answers)

    def screen(self, prompt: NateWords) -> str:
        """Give only the text of the thing that nate answered with these words."""
        return "\n".join(shown for words, shown in self.answers if words == prompt)


type Prompts = SessionPrompts | RecordPrompts


def _words(text: str) -> set[str]:
    return set(cast(list[str], WORD.findall(text.lower().replace("\u2019", "'"))))


def _line_problem(line: str) -> str:
    if "?" in line:
        return "The words ask a question."
    words = _words(line)
    if asks := sorted(words & QUESTION_WORDS):
        return f"The words hold {', '.join(repr(word) for word in asks)}, so they can ask a question."
    if not words & YES_WORDS:
        return "The words hold no clear yes."
    return ""


def words_problem(text: str) -> str:
    """Return the empty string for a clear yes, or the reason the words are not one.

    A part word in any line refuses the words. Otherwise one line that is a clear yes is enough,
    so a question in another line does not refuse them.
    """
    if part := sorted(_words(text) & PART_WORDS):
        return f"The words hold {', '.join(repr(word) for word in part)}, so they can be a part yes."
    problems = [_line_problem(line) for line in text.splitlines() if line.strip()] or [_line_problem(text)]
    return "" if "" in problems else problems[0]


def missing_names(screen: str, names: Collection[str]) -> list[str]:
    """Name each public name whose parts the screen text does not show as whole words."""
    return [name for name in names
            if (match := PUBLIC_NAME.fullmatch(name)) is None
            or not all(re.search(rf"(?<![\w]){re.escape(part)}(?![\w])", screen)
                       for part in match.group("path").split("::"))]


def transcript_path(session: str) -> Path:
    """Find the session record of a Claude session in the account folders."""
    for folder in transcripts.config_dirs():
        try:
            candidates = list(transcripts.claude_transcript_candidates(folder, session))
        except OSError:
            continue
        for candidate in candidates:
            if transcripts.transcript_source(candidate).is_file():
                return candidate
    raise YesRefused(f"No session record for {session}.")


def assistant_texts(path: Path, part: transcripts.ByteRange = transcripts.WHOLE_FILE) -> Iterator[tuple[datetime, str]]:
    """Give each text that the session itself wrote, with its time. A subagent row does not count."""
    for line in transcripts.transcript_lines(path, offset=part.start, end=part.end):
        yield from line_texts(line)


def line_texts(line: bytes) -> Iterator[tuple[datetime, str]]:
    """Give the assistant texts of one transcript line, with their time."""
    try:
        row = cast(object, json.loads(line))
    except (ValueError, UnicodeError):
        return
    if not isinstance(row, dict):
        return
    fields = cast(dict[str, object], row)
    stamp, message = fields.get("timestamp"), fields.get("message")
    if fields.get("type") != "assistant" or fields.get("isSidechain") or not isinstance(stamp, str):
        return
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return
    if moment.utcoffset() is None or not isinstance(message, dict):
        return
    content = cast(dict[str, object], message).get("content")
    if isinstance(content, str):
        yield moment, content
    elif isinstance(content, list):
        for block in cast(list[object], content):
            if isinstance(block, dict) and (text := cast(dict[str, object], block).get("text")) and isinstance(text, str):
                yield moment, text


def read_session(path: Path) -> SessionPrompts:
    """Read the prompts the prompt record holds, and the assistant text, from one session record."""
    prompts = tuple(transcript_quotes.transcript_words(path, refresh_queued=False))
    return SessionPrompts(prompts, tuple(assistant_texts(path)))


def read_source(source: Source) -> Prompts:
    """Read nate's words and the text he saw from one source."""
    if isinstance(source, Session):
        return read_session(transcript_path(source.session_id))
    if behavior_request.is_session_record(source):
        return read_session(source)
    return RecordPrompts(tuple(behavior_request.source_answers(source)))


def _list_record(identity: str) -> Path:
    paths = list(record_store.owner_state_paths(state_root(), f"list/{identity}.md", strict=True))
    if len(paths) != 1:
        raise YesRefused(f"No single List record holds {identity}.")
    return paths[0].resolve()


def _item_sources(identity: str) -> tuple[Source, ...]:
    """Give the List record of the item and each staff question filed on it."""
    path = _list_record(identity)
    keeper = staff.StaffId(path.parent.parent.name)
    questions = (behavior_request.staff_question_path(exchange.source_key)
                 for exchange in list_records.load(keeper, identity).filed_exchanges)
    return (path, *dict.fromkeys(question.resolve() for question in questions if question is not None))


def sources(reference: str) -> tuple[Source, ...]:
    """Find the sources a yes can come from: a record path, a session id, a List item such as L2615 or a picture id."""
    if behavior_request.LIST_ID.fullmatch(reference):
        return _item_sources(reference)
    if PICTURE_ID.fullmatch(reference):
        try:
            picture = image_store.read_record(image_store.images_root(change_routing.review_root()) / reference)
        except (OSError, ValueError):
            picture = None
        if picture is not None:
            if "list_item" not in picture:
                raise YesRefused(f"Picture {reference} has no List item.")
            return _item_sources(picture["list_item"])
    if "/" in reference:
        path = Path(reference).expanduser().resolve()
        if path.name.startswith("question-") and not path.is_relative_to(state_root().resolve()):
            raise YesRefused(f"{path} is a staff question outside the state folders.")
        return (path,)
    return (Session(reference),)


def _choose(found: Sequence[tuple[Source, Prompts]], after: datetime | None) -> tuple[Source, Prompts, NateWords]:
    answers = [(source, prompts, prompt) for source, prompts in found for prompt in prompts.prompts
               if after is None or prompt.time >= after]
    if not answers:
        later = "" if after is None else f" at or after {after.isoformat()}"
        raise YesRefused(f"The source has no prompt that nate typed{later}.")
    if after is None:
        return max(answers, key=lambda answer: answer[2].time)
    return min(answers, key=lambda answer: answer[2].time)


def check_prompt(session: Prompts, prompt: NateWords, names: Collection[str]) -> None:
    """Raise YesRefused unless the prompt is a clear yes for each name on the screen before it."""
    if problem := words_problem(prompt.text):
        raise YesRefused(f"{problem} Words: {prompt.text.strip()!r}")
    if missing := missing_names(session.screen(prompt), names):
        raise YesRefused("The text before the yes does not show " + ", ".join(missing) + ".")


def folder() -> Path:
    return change_routing.review_root() / FOLDER


def record(reference: str, names: Sequence[str], after: datetime | None) -> tuple[Path, NateWords]:
    """Save a pointer to nate's yes for the names, after the same checks the public item check makes."""
    if not names:
        raise YesRefused("Give at least one public name.")
    if wrong := [name for name in names if PUBLIC_NAME.fullmatch(name) is None]:
        raise YesRefused("Write each name as '<crate> <kind> <name>': " + ", ".join(repr(name) for name in wrong))
    source, prompts, prompt = _choose([(source, read_source(source)) for source in sources(reference)], after)
    check_prompt(prompts, prompt, names)
    saved: YesRecord = {"time": prompt.time.isoformat(), "words": prompt.text, "names": sorted(set(names))}
    if isinstance(source, Session):
        saved["session"] = source.session_id
    else:
        saved["source"] = str(source)
    key = hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).hexdigest()[:32]
    path = folder() / f"{key}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text_atomic(path, json.dumps(saved, indent=2) + "\n", new_file_mode=0o600)
    return path, prompt


@dataclass(frozen=True)
class SavedYes:
    source: Source
    prompt: NateWords
    names: list[str]


def _read(path: Path) -> SavedYes | None:
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(value, dict):
        return None
    fields = cast(dict[str, object], value)
    session, source, moment, words, names = (fields.get(key) for key in ("session", "source", "time", "words", "names"))
    if (not isinstance(moment, str) or not isinstance(words, str)
            or not isinstance(names, list) or not all(isinstance(name, str) for name in cast(list[object], names))):
        return None
    if isinstance(session, str) and source is None:
        pointer: Source = Session(session)
    elif isinstance(source, str) and session is None and Path(source).is_absolute():
        pointer = Path(source)
    else:
        return None
    try:
        time = datetime.fromisoformat(moment)
    except ValueError:
        return None
    return SavedYes(pointer, NateWords(words, time), cast(list[str], names))


def approved_names(wanted: Collection[str]) -> set[str]:
    """Return each wanted name that a saved yes approves after the checks pass again."""
    approved: set[str] = set()
    read: dict[Source, Prompts | None] = {}
    for path in sorted(folder().glob("*.json")):
        saved = _read(path)
        if saved is None or not (matches := set(saved.names).intersection(wanted) - approved):
            continue
        if saved.source not in read:
            try:
                read[saved.source] = read_source(saved.source)
            except (YesRefused, OSError, ValueError, subprocess.CalledProcessError,
                    update_registration.InputError, update_registration.RegistrationFailure):
                read[saved.source] = None
        prompts = read[saved.source]
        if prompts is None or saved.prompt not in prompts.prompts:
            continue
        try:
            check_prompt(prompts, saved.prompt, saved.names)
        except YesRefused:
            continue
        approved.update(matches)
    return approved


@admitted
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("record", help="save nate's yes for the public names of one review item")
    _ = add.add_argument("--names-file", type=Path, required=True,
                         help="one public name a line, as the check writes it: hana_conduit struct CableSettled")
    _ = add.add_argument("--source", default="",
                         help="where nate gave the yes: a session id, a List item such as L2615, a picture id, or a"
                         + " record path; the caller's session by default")
    _ = add.add_argument("--at", default="", help="a past yes: the first answer at or after this ISO time with a zone")
    arguments = parser.parse_args(argv)
    names_file = cast(Path, arguments.names_file)
    source = cast(str, arguments.source) or staff.caller_identity()
    at = cast(str, arguments.at)
    try:
        names = [line.strip() for line in names_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        after = datetime.fromisoformat(at) if at else None
        if after is not None and after.utcoffset() is None:
            raise YesRefused("Give --at with a zone, for example 2026-12-16T15:45+07:00.")
        if not source:
            raise YesRefused("Give --source; the caller has no session.")
        path, prompt = record(source, names, after)
    except YesRefused as refusal:
        print(f"public_yes: {refusal} {ASK_AGAIN}", file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.CalledProcessError, update_registration.InputError,
            update_registration.RegistrationFailure) as error:
        print(f"public_yes: {error} {ASK_AGAIN}", file=sys.stderr)
        return 1
    print(f"Recorded nate's yes of {prompt.time.isoformat()} for {len(set(names))} public names: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
