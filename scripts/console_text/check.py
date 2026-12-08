"""Check Console text before a command publishes it."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from io import StringIO
from pathlib import Path
from typing import Literal, cast, get_args, override

from scripts.notify import review

Kind = Literal["question", "reply", "change", "proposal", "investigation answer",
                    "efficiency candidate", "list field", "image caption"]
type RewritePreparation = Callable[[review.ConsoleDraft], review.ConsoleDraft] | Literal["as written"]

_URL = re.compile(r"https?://[^\s<>()`]+")
_PATH_PART = r"[\w.-]+"
_PATH = re.compile(
    rf"(?<![\w./])(?:(?:~|\.\.?)?/{_PATH_PART}(?:/{_PATH_PART})*"
    + rf"|(?:{_PATH_PART}/)+{_PATH_PART}\.[\w-]+)(?<!\.)"
)
_SESSION = re.compile(r"(?<![\w-])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![\w-])", re.I)
_RUN = re.compile(
    rf"(?<![\w-])\d{{8}}T\d{{6}}Z?-\d+(?:-[0-9a-f]{{4,}})?(?:@{_SESSION.pattern})?(?![\w-])",
    re.I,
)
_COMMIT = re.compile(r"\b(?:[0-9a-f]{40}|[0-9a-f]{64}|"
                     + r"(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{7,39})\b", re.I)
_SHELL_FENCE = re.compile(r"```(?:sh|bash|zsh|shell|console)\s*$", re.I)
_SHELL_LINE = re.compile(
    r"\$\s+\S|[a-z./~][\w./~+-]*(?: +[^\s-]+)* +"
    + r"(?:--?[a-zA-Z0-9][\w-]*(?:\s|=|$)|(?:\|\|?|&&|>>?)\s+\S)"
)
_CODE_COMMAND = re.compile(r"`(?:[a-z_][\w-]*|[\w./~+-]+\s+[^\n`]+)`")
_ITEM = re.compile(r"^(?:\d+\. |[-*] )")
_SENTENCE_END = re.compile(
    r"""(?:(?<!\b[A-Z])(?<!\b[A-Z][a-z])(?<!\b[A-Z][a-z]{2})\.|[!?])[.!?]*["'’”)]*(?=\s|$)"""
)
_YES_NO = re.compile(r"Choices:\s*\n- (yes|no)\b[^\n]*\n- (yes|no)\b[^\n]*\s*\Z", re.I)
_COMMAND_LABEL = re.compile(r"(?<![\w`])(?i:run) this command:")
_LABELED_CODE_COMMAND = re.compile(
    rf"{_COMMAND_LABEL.pattern}[ \t]*({_CODE_COMMAND.pattern}|`[\w.~+-]*/[\w./~+-]+`)(?!`)"
)


def _length_failures(text: str, kind: Kind) -> list[review.RuleFailure]:
    blocks = re.split(r"\n[ \t]*\n", text.strip())
    point_index = int(len(blocks) > 1 and (kind == "question" or blocks[0].startswith("#")))
    if blocks[point_index].strip("* ").casefold() == "the point" and len(blocks) > point_index + 1:
        point_index += 1
    point = blocks[point_index]
    if kind == "question" and (_ITEM.match(point) or point.startswith(("Choices:", "Recommended:"))):
        point = blocks[0]
    failures: list[review.RuleFailure] = []
    sentences = len(_SENTENCE_END.findall(point))
    if _SENTENCE_END.split(point)[-1].strip():
        sentences += 1
    if sentences > 3:
        failures.append(review.RuleFailure("point-at-most-three-sentences", point))
    choices = _YES_NO.search(text)
    if choices and choices[1].casefold() != choices[2].casefold():
        facts = [line for line in text[:choices.start()].splitlines() if _ITEM.match(line)]
        if len(facts) > 3:
            failures.append(review.RuleFailure("yes-no-at-most-three-fact-lines", facts[3]))
    return failures


def _check_visible_text(content: str, failures: list[review.RuleFailure]) -> None:
    visible = _URL.sub(" ", content)
    for rule, pattern in (("omit-run-id", _RUN), ("omit-session-id", _SESSION),
                          ("omit-file-path", _PATH), ("omit-commit-hash", _COMMIT)):
        for match in pattern.finditer(visible):
            failures.append(review.RuleFailure(rule, match[0]))
        visible = pattern.sub(" ", visible)


def fast_check(text: str, kind: Kind) -> tuple[review.RuleFailure, ...]:
    """Return failed patterns with quotes. Put the question title in the first block."""
    failures = _length_failures(text, kind)
    command_allowed = used_command = shell_fence = False
    for line in text.splitlines():
        content = _ITEM.sub("", line.strip(), count=1)
        parts = _LABELED_CODE_COMMAND.split(content) if not shell_fence else [content]
        if len(parts) > 1:
            for command in parts[1::2]:
                if used_command:
                    failures.append(review.RuleFailure("command-for-user-only", command))
                used_command = True
            command_allowed = False
            for prose in parts[::2]:
                for command in _CODE_COMMAND.finditer(prose):
                    failures.append(review.RuleFailure("command-for-user-only", command[0]))
                prose = _CODE_COMMAND.sub(" ", prose).strip()
                if _SHELL_LINE.match(prose):
                    failures.append(review.RuleFailure("command-for-user-only", prose))
                else:
                    _check_visible_text(prose, failures)
            continue
        if label := _COMMAND_LABEL.match(content):
            command_allowed = not used_command
            content = content[label.end():].strip()
        if not content:
            continue
        if _SHELL_FENCE.fullmatch(content):
            shell_fence = True
            continue
        if content == "```":
            shell_fence = command_allowed = False
            continue
        if shell_fence or _SHELL_LINE.match(content) or _CODE_COMMAND.fullmatch(content):
            if command_allowed:
                used_command = True
            else:
                failures.append(review.RuleFailure("command-for-user-only", content))
            command_allowed = False
            continue
        command_allowed = False
        _check_visible_text(content, failures)
    return tuple(failures)


def check(text: str, kind: Kind, *, key: review.QuestionKey | None = None,
          title: str = "", caption_layout: review.CaptionLayout | None = None,
          prepare_rewrite: RewritePreparation = "as written", keep_title: bool = False) -> review.QuestionOutcome:
    """Check a prepared draft and suggest one verified rewrite on failure.

    A filing path can supply a function that raises ValueError for a rewrite it cannot file.
    """
    draft = review.ConsoleDraft(text, title)
    context = review.QuestionReview(key or review.QuestionKey(kind, ""), kind, caption_layout)
    result = _check_draft(draft, kind, context, key)
    if isinstance(result, (review.QuestionAwaitingFacts, review.QuestionReviewFailed)):
        return _check_rewrite(draft, kind, context, result, prepare_rewrite, keep_title=keep_title)
    return result


def _draft_failures(draft: review.ConsoleDraft, kind: Kind) -> tuple[review.RuleFailure, ...]:
    failures = fast_check(draft.text, kind)
    if draft.has_separate_title:
        failures += fast_check(draft.title, "list field")
    return failures


def _model_context(context: review.QuestionReview, draft: review.ConsoleDraft) -> review.QuestionReview:
    if not draft.title:
        return context
    key = replace(context.key, console_draft_digest=review.question_part_digest((draft.title, draft.text)),
                  console_title=draft.title)
    return replace(context, key=key)


def _check_draft(draft: review.ConsoleDraft, kind: Kind, context: review.QuestionReview,
                 key: review.QuestionKey | None) -> review.QuestionOutcome:
    if review.accept_approved_console_rewrite(context, draft):
        if key is not None:
            review.save_question_review(key, review.QuestionAccepted(draft.text))
        return review.QuestionAccepted(draft.text)
    failures = _draft_failures(draft, kind)
    if failures:
        outcome = review.QuestionReviewFailed(draft.text, (), failures)
        if key is not None:
            review.save_question_review(key, outcome)
        return outcome
    if kind in review.FAST_ONLY_CONSOLE_KINDS:
        return review.QuestionAccepted(draft.text)
    words = draft.full_text
    model_key = replace(key or review.QuestionKey(kind, words), console_filing=True)
    model = _model_context(replace(context, key=model_key), draft)
    if model.caption_layout is None:
        result = review.review_question(model.key, words, console_kind=kind)
    else:
        result = review.review_question(model.key, words, console_kind=kind, caption_layout=model.caption_layout)
    return replace(result, question=draft.text) if draft.has_separate_title else result


type HeldDraft = review.QuestionReviewFailed | review.QuestionAwaitingFacts


def _check_rewrite(draft: review.ConsoleDraft, kind: Kind, context: review.QuestionReview,
                   held: HeldDraft, prepare_rewrite: RewritePreparation, *, keep_title: bool) -> HeldDraft:
    if isinstance(held, review.QuestionReviewFailed) and not held.failures:
        return held
    rewritten = review.rewrite_console_text(context, draft, held, keep_title=keep_title)
    if rewritten == "no rewrite":
        return held
    if prepare_rewrite != "as written":
        try:
            rewritten = prepare_rewrite(rewritten)
        except ValueError:
            return held
    if rewritten == draft or _draft_failures(rewritten, kind):
        return held
    if rewritten.has_separate_title != draft.has_separate_title:
        return held
    if not review.console_rewrite_passes(_model_context(context, rewritten), rewritten.full_text, original=draft):
        return held
    if not review.save_approved_console_rewrite(context, rewritten, original=draft):
        return held
    details = held.questions if isinstance(held, review.QuestionAwaitingFacts) else held.details
    return review.QuestionRewriteSuggested(held.question, details, held.failures, checked_rewrite=rewritten)


@dataclass(frozen=True)
class ConsoleRefusal:
    findings: str
    rewrite_block: str

    @override
    def __str__(self) -> str:
        return f"{self.findings}\n\n{self.rewrite_block}" if self.rewrite_block else self.findings


def format_console_refusal(held_drafts: Sequence[HeldDraft], *, finding_hint: str = "") -> ConsoleRefusal:
    findings: list[str] = []
    rewrite = ""
    for held in held_drafts:
        findings.extend(held.questions if isinstance(held, review.QuestionAwaitingFacts) else held.details)
        findings.extend(f"{failure.rule}: {failure.quote}" for failure in held.failures)
        if isinstance(held, review.QuestionRewriteSuggested):
            rewrite = held.checked_rewrite.full_text
    message = "; ".join(findings)
    if finding_hint:
        message += f". {finding_hint}"
    block = ("The Console check rewrote the draft.\n\n"
             f"{rewrite}\n\n"
             "Send this text again as written only if it is clear and keeps the same facts. "
             "Otherwise, send your own corrected text.") if rewrite else ""
    return ConsoleRefusal(message, block)


def require(text: str | Sequence[str], kind: Kind, *, identity: str | review.QuestionKey = "", title: str = "",
            refusal: type[Exception] = ValueError, caption_layout: review.CaptionLayout | None = None,
            prepare_rewrite: RewritePreparation = "as written", keep_title: bool = False) -> None:
    """Refuse a failed draft. Use a sequence for separate fields that need only the fast check."""
    if isinstance(identity, str):
        key = review.QuestionKey(f"{kind}/{identity}", "") if identity else None
    else:
        key = identity
    drafts = (text,) if isinstance(text, str) else text
    context = review.QuestionReview(key or review.QuestionKey(kind, ""), kind, caption_layout)
    held_drafts: list[tuple[review.ConsoleDraft, HeldDraft]] = []
    for words in drafts:
        if not words.strip():
            continue
        draft = review.ConsoleDraft(words, title)
        result = _check_draft(draft, kind, context, key)
        if isinstance(result, (review.QuestionReviewFailed, review.QuestionAwaitingFacts)):
            held_drafts.append((draft, result))
    for index, (draft, held) in enumerate(held_drafts):
        if held.failures or isinstance(held, review.QuestionAwaitingFacts):
            held_drafts[index] = draft, _check_rewrite(draft, kind, context, held, prepare_rewrite,
                                                       keep_title=keep_title)
            break
    message = format_console_refusal(tuple(held for _, held in held_drafts))
    if message.findings or message.rewrite_block:
        raise refusal(f"Revise the {kind} draft. {message}")


def require_fast(text: str, kind: Kind, *, refusal: type[Exception]) -> None:
    """Check text without the model or the approval cache."""
    failures = fast_check(text, kind)
    if failures:
        message = format_console_refusal((review.QuestionReviewFailed(text, (), failures),))
        raise refusal(f"Revise the {kind} draft. {message}")


def _prepare_file_rewrite(draft: review.ConsoleDraft) -> review.ConsoleDraft:
    with StringIO(draft.text, newline=None) as reader:
        return replace(draft, text=reader.read())


def main(arguments: Sequence[str]) -> int:
    """Check a draft before the filing command writes it."""
    parser = argparse.ArgumentParser(description=main.__doc__)
    _ = parser.add_argument("--kind", choices=get_args(Kind), required=True)
    _ = parser.add_argument("--file", type=Path, required=True)
    args = parser.parse_args(arguments)
    try:
        path = cast(Path, args.file).resolve()
        draft = path.read_text(encoding="utf-8", newline=None)
        if not draft.strip():
            raise ValueError("The draft is empty.")
        kind = cast(Kind, args.kind)
        require(draft, kind, identity=review.QuestionKey(kind, str(path)), prepare_rewrite=_prepare_file_rewrite)
    except (OSError, ValueError) as error:
        print(f"Console text: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
