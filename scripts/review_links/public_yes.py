"""Record the yes nate types for new public Hana names, and verify it again at check time (List 2968).

A producer shows nate a review item with its public names, and nate types his answer in that producer's tab.
`record` saves a pointer to that typed prompt. The public item check reads each pointer and verifies the
prompt again from the session record:

1. The prompt record (prompt_ledger) has a line for the prompt, so the prompt is one nate typed.
2. The words are a clear yes with no part-yes words.
3. The assistant text before the prompt, which nate saw, names each public name. The text starts after
   the last earlier prompt of the session that is a clear yes, so a question and its answer stay in it.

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
from typing import TypedDict, cast

from scripts.lib import atomic_file, transcripts
from scripts.production import change_routing, staff, transcript_quotes
from scripts.production.nate_turns import NateWords

FOLDER = "typed-yes"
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
    session: str
    time: str
    words: str
    names: list[str]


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


def _screens(path: Path) -> Iterator[tuple[datetime, str]]:
    for line in transcripts.transcript_lines(path):
        try:
            row = cast(object, json.loads(line))
        except (ValueError, UnicodeError):
            continue
        if not isinstance(row, dict):
            continue
        fields = cast(dict[str, object], row)
        stamp, message = fields.get("timestamp"), fields.get("message")
        if fields.get("type") != "assistant" or fields.get("isSidechain") or not isinstance(stamp, str):
            continue
        try:
            moment = datetime.fromisoformat(stamp)
        except ValueError:
            continue
        if moment.utcoffset() is None or not isinstance(message, dict):
            continue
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
    return SessionPrompts(prompts, tuple(_screens(path)))


def _choose(session: SessionPrompts, after: datetime | None) -> NateWords:
    if after is None:
        if not session.prompts:
            raise YesRefused("The session record has no prompt that nate typed.")
        return max(session.prompts, key=lambda prompt: prompt.time)
    later = [prompt for prompt in session.prompts if prompt.time >= after]
    if not later:
        raise YesRefused(f"The session record has no prompt that nate typed at or after {after.isoformat()}.")
    return min(later, key=lambda prompt: prompt.time)


def check_prompt(session: SessionPrompts, prompt: NateWords, names: Collection[str]) -> None:
    """Raise YesRefused unless the prompt is a clear yes for each name on the screen before it."""
    if problem := words_problem(prompt.text):
        raise YesRefused(f"{problem} Words: {prompt.text.strip()!r}")
    if missing := missing_names(session.screen(prompt), names):
        raise YesRefused("The text before the yes does not show " + ", ".join(missing) + ".")


def folder() -> Path:
    return change_routing.review_root() / FOLDER


def record(session_id: str, names: Sequence[str], after: datetime | None) -> tuple[Path, NateWords]:
    """Save a pointer to nate's yes for the names, after the same checks the public item check makes."""
    if not names:
        raise YesRefused("Give at least one public name.")
    if wrong := [name for name in names if PUBLIC_NAME.fullmatch(name) is None]:
        raise YesRefused("Write each name as '<crate> <kind> <name>': " + ", ".join(repr(name) for name in wrong))
    session = read_session(transcript_path(session_id))
    prompt = _choose(session, after)
    check_prompt(session, prompt, names)
    saved: YesRecord = {"session": session_id, "time": prompt.time.isoformat(), "words": prompt.text,
                        "names": sorted(set(names))}
    key = hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).hexdigest()[:32]
    path = folder() / f"{key}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text_atomic(path, json.dumps(saved, indent=2) + "\n", new_file_mode=0o600)
    return path, prompt


def _read(path: Path) -> YesRecord | None:
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(value, dict):
        return None
    fields = cast(dict[str, object], value)
    session, moment, words, names = (fields.get(key) for key in ("session", "time", "words", "names"))
    if (not isinstance(session, str) or not isinstance(moment, str) or not isinstance(words, str)
            or not isinstance(names, list) or not all(isinstance(name, str) for name in cast(list[object], names))):
        return None
    return {"session": session, "time": moment, "words": words, "names": cast(list[str], names)}


def approved_names(wanted: Collection[str]) -> set[str]:
    """Return each wanted name that a typed yes approves after the checks pass again."""
    approved: set[str] = set()
    sessions: dict[str, SessionPrompts | None] = {}
    for path in sorted(folder().glob("*.json")):
        saved = _read(path)
        if saved is None or not (matches := set(saved["names"]).intersection(wanted) - approved):
            continue
        if saved["session"] not in sessions:
            try:
                sessions[saved["session"]] = read_session(transcript_path(saved["session"]))
            except (YesRefused, OSError, ValueError, subprocess.CalledProcessError):
                sessions[saved["session"]] = None
        session = sessions[saved["session"]]
        try:
            moment = datetime.fromisoformat(saved["time"])
        except ValueError:
            continue
        prompt = NateWords(saved["words"], moment)
        if session is None or prompt not in session.prompts:
            continue
        try:
            check_prompt(session, prompt, saved["names"])
        except YesRefused:
            continue
        approved.update(matches)
    return approved


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("record", help="save nate's typed yes for the public names of one review item")
    _ = add.add_argument("--names-file", type=Path, required=True,
                         help="one public name a line, as the check writes it: hana_conduit struct CableSettled")
    _ = add.add_argument("--session", default="", help="the session nate typed in; the caller's session by default")
    _ = add.add_argument("--at", default="", help="a past yes: the first prompt at or after this ISO time with a zone")
    arguments = parser.parse_args(argv)
    names_file = cast(Path, arguments.names_file)
    session = cast(str, arguments.session) or staff.caller_identity()
    at = cast(str, arguments.at)
    try:
        names = [line.strip() for line in names_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        after = datetime.fromisoformat(at) if at else None
        if after is not None and after.utcoffset() is None:
            raise YesRefused("Give --at with a zone, for example 2026-12-16T15:45+07:00.")
        if not session:
            raise YesRefused("Give --session; the caller has no session.")
        path, prompt = record(session, names, after)
    except YesRefused as refusal:
        print(f"public_yes: {refusal} {ASK_AGAIN}", file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"public_yes: {error} {ASK_AGAIN}", file=sys.stderr)
        return 1
    print(f"Recorded nate's yes of {prompt.time.isoformat()} for {len(set(names))} public names: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
