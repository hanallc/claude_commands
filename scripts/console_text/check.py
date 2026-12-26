"""Check Console text before a command publishes it."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import re
import sys
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from io import StringIO
from pathlib import Path
from typing import Literal, TypedDict, TypeGuard, cast, get_args, override

from scripts.lib.atomic_file import write_text_atomic
from scripts.notify import review

Kind = Literal["question", "reply", "change", "proposal", "investigation answer",
               "efficiency candidate", "list field", "image caption", "bug",
               "investigation", "efficiency", "enhancement", "feature", "task", "scheduled"]

_FAST_ONLY = frozenset(("efficiency candidate", "list field"))


type RewritePreparation = Callable[[review.ConsoleDraft], review.ConsoleDraft] | Literal["as written"]


class _ModelOptions(TypedDict, total=False):
    console_kind: str
    caption_layout: review.CaptionLayout
    runner: review.ProcessRunner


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
# A quoted screen text, such as 'Do you trust this folder?', ends no sentence of the draft.
_QUOTED = re.compile(r"""(?<![\w'‘"“`])(?:'[^'\n]+'|‘[^’\n]+’|"[^"\n]+"|“[^”\n]+”|`[^`\n]+`)(?![\w'’"”`])""")
_SENTENCE_END = re.compile(
    r"""(?:(?<!\b[A-Z])(?<!\b[A-Z][a-z])(?<!\b[A-Z][a-z]{2})\.|[!?])[.!?]*["'’”)]*(?=\s|$)"""
)
_YES_NO = re.compile(r"Choices:\s*\n- (yes|no)\b[^\n]*\n- (yes|no)\b[^\n]*\s*\Z", re.I)
_COMMAND_LABEL = re.compile(r"(?<![\w`])(?i:run) this command:")
_LABELED_CODE_COMMAND = re.compile(
    rf"{_COMMAND_LABEL.pattern}[ \t]*({_CODE_COMMAND.pattern}|`[\w.~+-]*/[\w./~+-]+`)(?!`)"
)


def _quoted_word(match: re.Match[str]) -> str:
    """Count a quote as one word. It keeps its last stop only when a new sentence or the end follows it."""
    stop = match[0][:-1].rstrip()[-1:]
    if stop in (".", "!", "?") and re.match(r"\s*$|\s+[A-Z0-9]", match.string[match.end():]):
        return "Q" + stop
    return "Q"


_SENTENCE_RULE = "point-at-most-three-sentences"


def _without_sentence_limit(failures: tuple[review.RuleFailure, ...]) -> tuple[review.RuleFailure, ...]:
    return tuple(failure for failure in failures if failure.rule != _SENTENCE_RULE)


def _first_point(text: str, kind: Kind) -> str:
    blocks = re.split(r"\n[ \t]*\n", text.strip())
    point_index = int(len(blocks) > 1 and (kind == "question" or blocks[0].startswith("#")))
    if blocks[point_index].strip("* ").casefold() == "the point" and len(blocks) > point_index + 1:
        point_index += 1
    point = blocks[point_index]
    if kind == "question" and (_ITEM.match(point) or point.startswith(("Choices:", "Recommended:"))):
        point = blocks[0]
    return point


def _sentence_count(point: str) -> int:
    counted = _QUOTED.sub(_quoted_word, point)
    sentences = len(_SENTENCE_END.findall(counted))
    if _SENTENCE_END.split(counted)[-1].strip():
        sentences += 1
    return sentences


def _length_failures(text: str, kind: Kind) -> list[review.RuleFailure]:
    point = _first_point(text, kind)
    points = point.splitlines() if kind == "image caption" else [point]
    failures = [review.RuleFailure(_SENTENCE_RULE, field) for field in points if _sentence_count(field) > 3]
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


_CAPTION_HISTORY = re.compile(
    r"\b(?:(?:item|list|l)[ \t]*(?P<number>[0-9]+)|l[0-9]+[a-z][a-z0-9]*"
    + r"|merge|on[ \t]+main|branch|commit|tip|gate|phase|whole-item)\b", re.I
)
_CAPTION_RULE = "picture-without-history"


def fast_check(text: str, kind: Kind, *, list_item: str | None = None) -> tuple[review.RuleFailure, ...]:
    """Return failed patterns with quotes. Put the question title in the first block."""
    failures = _length_failures(text, kind)
    if kind == "image caption":
        for match in _CAPTION_HISTORY.finditer(text):
            number = match["number"]
            if number is None or f"L{number}" != list_item:
                failures.append(review.RuleFailure(_CAPTION_RULE, match[0]))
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


def draft_key(name: str, *identity: str) -> review.QuestionKey:
    """Identify one draft across edits to its words."""
    digest = review.question_part_digest((name, *identity))
    return review.QuestionKey(name, digest, request_key=digest)


def key_for_identity(kind: Kind, identity: str) -> review.QuestionKey:
    """Use the review key for a caller's existing identity."""
    return review.QuestionKey(f"{kind}/{identity}", "")


def draft_field_key(draft: review.QuestionKey, field: str) -> review.QuestionKey:
    """Keep each field refusal under the same draft."""
    key = draft_key(draft.name, draft.text, field)
    return replace(key, refusal_scope=draft.text)


def _refusal_path(key: review.QuestionKey) -> Path:
    folder = review.state_path() / "console-refusals"
    if key.request_key == key.text and re.fullmatch(r"[0-9a-f]{64}", key.text):
        if key.refusal_scope:
            return folder / "draft-fields" / key.refusal_scope / key.text
        # Keep the file name from draft_key.
        identity = key.text
    elif key.refusal_scope:
        identity = review.question_part_digest((key.name, key.text, key.refusal_scope))
    elif key.request_key:
        identity = review.question_part_digest((key.name, key.request_key))
    elif isinstance(key.title_change, review.QuestionTitleChange):
        identity = replace(key, text=key.title_change.former_title).digest
    else:
        identity = key.digest
    return folder / identity


def clear_refusal(key: review.QuestionKey) -> None:
    """Clear the refusal after a successful save."""
    try:
        _refusal_path(key).unlink(missing_ok=True)
        review.save_question_review(key, review.QuestionAccepted(""))
        if isinstance(key.title_change, review.QuestionTitleChange):
            former = replace(key, text=key.title_change.former_title)
            review.save_question_review(former, review.QuestionAccepted(""))
    except OSError as error:
        print(f"Could not clear the text review refusal. {error}", file=sys.stderr)


def keep_refusal(key: review.QuestionKey) -> None:
    """Mark the one refusal of a draft as used, when the refusal came from another draft or a caller's rule."""
    marker = _refusal_path(key)
    marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker.touch(exist_ok=True)


def draft_field_refusals(draft: review.QuestionKey) -> list[review.QuestionKey]:
    """Find all earlier refusals, including fields that the caller now omits."""
    folder = _refusal_path(draft).parent / "draft-fields" / draft.text
    return [review.QuestionKey(draft.name, marker.name, request_key=marker.name, refusal_scope=draft.text)
            for marker in folder.glob("*") if re.fullmatch(r"[0-9a-f]{64}", marker.name) and marker.is_file()]


def check(text: str, kind: Kind, *, key: review.QuestionKey | None = None,
          title: str = "", caption_layout: review.CaptionLayout | None = None,
          prepare_rewrite: RewritePreparation = "as written", keep_title: bool = False,
          runner: review.ProcessRunner | None = None, caller_refused: bool = False) -> review.QuestionOutcome:
    """Check a prepared draft and suggest one verified rewrite on failure.

    A filing path can supply a function that raises ValueError for a rewrite it cannot file.
    Set caller_refused when a fixed rule of the caller, such as a length limit, refuses the draft.
    """
    draft = review.ConsoleDraft(text, title)
    context = review.QuestionReview(key or review.QuestionKey(kind, ""), kind, caption_layout)
    result = _check_draft(draft, kind, context, key, runner=runner, caller_refused=caller_refused)
    if isinstance(result, (review.QuestionAwaitingFacts, review.QuestionReviewFailed)):
        return _check_rewrite(draft, kind, context, result, prepare_rewrite, keep_title=keep_title)
    return result


def _draft_failures(draft: review.ConsoleDraft, kind: Kind, list_item: str | None) -> tuple[review.RuleFailure, ...]:
    failures = fast_check(draft.text, kind, list_item=list_item)
    if draft.has_separate_title:
        failures += fast_check(draft.title, "list field")
    return failures


def _model_context(context: review.QuestionReview, draft: review.ConsoleDraft) -> review.QuestionReview:
    if not draft.title:
        return context
    key = replace(context.key, console_draft_digest=review.question_part_digest((draft.title, draft.text)),
                  console_title=draft.title)
    return replace(context, key=key)


def _new_lines(draft: review.ConsoleDraft, accepted_lines: Collection[str]) -> tuple[str, ...]:
    return tuple(line for line in draft.full_text.splitlines() if line.strip() and line not in accepted_lines)


def _keep_accepted_text(result: review.QuestionOutcome, text: str, new_lines: Sequence[str]) -> review.QuestionOutcome:
    """Drop each model finding that quotes only words that an earlier check accepted."""
    if not _takes_the_refusal(result):
        return result

    def quotes_new_words(quote: str) -> bool:
        return not quote.strip() or any(
            part.strip() and part.strip() in line for piece in review.quote_pieces(quote, text) or (quote,)
            for part in piece.splitlines() for line in new_lines)

    failures = tuple(failure for failure in result.failures if quotes_new_words(failure.quote))
    if isinstance(result, review.QuestionAwaitingFacts):
        accepted = {item.text for item in result.asked} - {
            item.text for item in result.asked if quotes_new_words(item.quote)}
        questions = tuple(question for question in result.questions if question not in accepted)
        if questions:
            return replace(result, questions=questions, failures=failures)
        details: tuple[str, ...] = ()
    else:
        details = result.details
    if failures or details:
        return review.QuestionReviewFailed(result.question, details, failures)
    return review.QuestionAccepted(result.question)


def _takes_the_refusal(result: review.QuestionOutcome) -> TypeGuard[HeldDraft]:
    return (isinstance(result, review.QuestionAwaitingFacts) and not result.model_unavailable
            or isinstance(result, review.QuestionReviewFailed) and result.model_refusal)


def _after_refusal(text: str, kind: Kind, key: review.QuestionKey,
                   failures: tuple[review.RuleFailure, ...]) -> review.QuestionOutcome:
    if kind == "image caption":
        failures = _without_sentence_limit(failures)
    if not failures:
        return review.QuestionAccepted(text)
    fixed = review.QuestionReviewFailed(text, (), failures, model_refusal=False)
    review.save_question_review(key, fixed)
    return fixed


def _check_draft(draft: review.ConsoleDraft, kind: Kind, context: review.QuestionReview,
                 key: review.QuestionKey | None, *, list_item: str | None = None, runner: review.ProcessRunner | None = None,
                 caller_refused: bool = False,
                 accepted_lines: Collection[str] = ()) -> review.QuestionOutcome:
    """Give model feedback once per key, even when a fixed rule fails.

    Check fixed rules on each call. Skip the sentence limit for a corrected caption.
    The model gives no finding on the accepted lines, which an earlier check of the same request accepted (List 2237).
    """
    failures = _draft_failures(draft, kind, list_item) if kind == "image caption" else ()
    if (not failures and not caller_refused and kind not in _FAST_ONLY
            and review.accept_approved_console_rewrite(context, draft)):
        if key is not None:
            clear_refusal(key)
        return review.QuestionAccepted(draft.text)
    if kind != "image caption":
        failures = _draft_failures(draft, kind, list_item)
    marker = _refusal_path(key) if key is not None else None
    if key is not None and marker is not None and marker.is_file():
        return _after_refusal(draft.text, kind, key, failures)
    fixed = review.QuestionReviewFailed(draft.text, (), failures, model_refusal=False)
    if failures and key is None:
        return fixed
    if kind in _FAST_ONLY and key is None:
        return review.QuestionAccepted(draft.text)
    words = draft.full_text
    model_key = replace(key or review.QuestionKey(kind, words), console_filing=True)
    model = _model_context(replace(context, key=model_key), draft)
    options: _ModelOptions = {"console_kind": kind}
    if model.caption_layout is not None:
        options["caption_layout"] = model.caption_layout
    if runner is not None:
        options["runner"] = runner
    new_lines = _new_lines(draft, accepted_lines)
    if new_lines or not accepted_lines:
        result = review.review_question(model.key, words, **options)
        if accepted_lines:
            result = _keep_accepted_text(result, words, new_lines)
            review.save_question_review(model.key, result)
    else:
        result = review.QuestionAccepted(words)
    if marker is not None and (_takes_the_refusal(result) or failures or caller_refused):
        marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            with marker.open("x", encoding="utf-8"):
                pass
        except FileExistsError:
            # A parallel call took the one refusal.
            if kind == "image caption" and key is not None:
                return _after_refusal(draft.text, kind, key, failures)
            if not failures:
                return review.QuestionAccepted(draft.text)
    if failures:
        result = (replace(result, failures=(*failures, *result.failures))
                  if _takes_the_refusal(result) else fixed)
        if key is not None:
            review.save_question_review(key, result)
    return replace(result, question=draft.text) if draft.has_separate_title else result


type HeldDraft = review.QuestionReviewFailed | review.QuestionAwaitingFacts


def _check_rewrite(draft: review.ConsoleDraft, kind: Kind, context: review.QuestionReview,
                   held: HeldDraft, prepare_rewrite: RewritePreparation, *, keep_title: bool,
                   list_item: str | None = None) -> HeldDraft:
    if any(failure.rule == _CAPTION_RULE for failure in held.failures):
        return held
    if kind in _FAST_ONLY or (isinstance(held, review.QuestionReviewFailed) and not held.failures):
        return held
    rewritten = review.rewrite_console_text(context, draft, held, keep_title=keep_title)
    if rewritten == "no rewrite":
        return held
    if prepare_rewrite != "as written":
        try:
            rewritten = prepare_rewrite(rewritten)
        except ValueError:
            return held
    if rewritten == draft or _draft_failures(rewritten, kind, list_item):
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


# A model refusal names the fixed rules too. An edit for the model findings then keeps them, so a
# second refusal of the edited text names no rule that the first refusal did not name (List 2474).
_OTHER_RULES = ("yes-no-at-most-three-fact-lines, omit-file-path, omit-commit-hash, omit-session-id, omit-run-id "
                "and command-for-user-only.")
FIXED_RULES = (f"Keep the fixed rules: {_SENTENCE_RULE} (at most 3 sentences in the first block "
               f"or on each line of a picture caption), {_OTHER_RULES}")
FIXED_RULES_AFTER_REFUSAL = f"Keep the fixed rules: {_OTHER_RULES}"


def _model_refused(held: HeldDraft) -> bool:
    if isinstance(held, review.QuestionAwaitingFacts):
        return not held.model_unavailable
    return held.model_refusal and not held.model_unavailable


def format_console_refusal(held_drafts: Sequence[HeldDraft], *, finding_hint: str = "",
                           name_fixed_rules: bool = True) -> ConsoleRefusal:
    findings: list[str] = []
    rewrite = ""
    for held in held_drafts:
        findings.extend(held.questions if isinstance(held, review.QuestionAwaitingFacts) else held.details)
        words = dict.fromkeys(failure.quote for failure in held.failures if failure.rule == _CAPTION_RULE)
        if words:
            quoted = ", ".join(f'"{word}"' for word in words)
            findings.append(f"Replace {quoted} with what Nate does and sees on the screen.")
        findings.extend(f"{failure.rule}: {failure.quote}" for failure in held.failures if failure.rule != _CAPTION_RULE)
        if isinstance(held, review.QuestionRewriteSuggested):
            rewrite = held.checked_rewrite.full_text
    message = "; ".join(findings)
    if finding_hint:
        message += f". {finding_hint}"
    if name_fixed_rules and any(map(_model_refused, held_drafts)):
        end = " " if message.endswith((".", "?", "!")) else ". "
        message = f"{message}{end}{FIXED_RULES}" if message else FIXED_RULES
    block = ("The Console check rewrote the draft.\n\n"
             f"{rewrite}\n\n"
             "Send this text again as written only if it is clear and keeps the same facts. "
             "Otherwise, send your own corrected text.") if rewrite else ""
    return ConsoleRefusal(message, block)


def require(text: str | Sequence[str], kind: Kind, *, identity: str | review.QuestionKey = "", title: str = "",
            refusal: type[Exception] = ValueError, caption_layout: review.CaptionLayout | None = None,
            prepare_rewrite: RewritePreparation = "as written", keep_title: bool = False,
            list_item: str | None = None, caller_findings: str = "",
            accepted_lines: Collection[str] = ()) -> None:
    """Refuse a failed draft. Use a sequence for separate fields that need only the fast check.

    Pass the findings of the caller's own fixed rules, such as a length limit, so one refusal gives all findings.
    Pass the lines that an earlier check of the same request accepted, so the model gives no finding on them.
    """
    if isinstance(identity, str):
        key = key_for_identity(kind, identity) if identity else None
    else:
        key = identity
    drafts = (text,) if isinstance(text, str) else text
    context = review.QuestionReview(key or review.QuestionKey(kind, ""), kind, caption_layout)
    held_drafts: list[tuple[review.ConsoleDraft, HeldDraft]] = []
    for words in drafts:
        if not words.strip():
            continue
        draft = review.ConsoleDraft(words, title)
        result = _check_draft(draft, kind, context, key, list_item=list_item,
                              caller_refused=bool(caller_findings), accepted_lines=accepted_lines)
        if isinstance(result, (review.QuestionReviewFailed, review.QuestionAwaitingFacts)):
            held_drafts.append((draft, result))
    for index, (draft, held) in enumerate(held_drafts):
        if held.failures or isinstance(held, review.QuestionAwaitingFacts):
            held_drafts[index] = draft, _check_rewrite(draft, kind, context, held, prepare_rewrite,
                                                       keep_title=keep_title, list_item=list_item)
            break
    message = format_console_refusal(tuple(held for _, held in held_drafts))
    findings = f"Revise the {kind} draft. {str(message) or 'Clarify the draft.'}" if held_drafts else ""
    if caller_findings or findings:
        raise refusal("\n".join(filter(None, (caller_findings, findings))))


def check_corrected_list_field(text: str) -> review.QuestionOutcome:
    """After one List add or update refusal, keep all fixed checks except the sentence limit."""
    failures = _without_sentence_limit(fast_check(text, "list field"))
    if failures:
        return review.QuestionReviewFailed(text, (), failures, model_refusal=False)
    return review.QuestionAccepted(text)


def fast_refusal(text: str, kind: Kind) -> str:
    """Return the fixed-rule refusal of the text, or an empty string. Use no model and no approval cache."""
    failures = fast_check(text, kind)
    if not failures:
        return ""
    message = format_console_refusal((review.QuestionReviewFailed(text, (), failures),))
    return f"Revise the {kind} draft. {message}"


def require_fast(text: str, kind: Kind, *, refusal: type[Exception]) -> None:
    """Check text without the model or the approval cache."""
    if message := fast_refusal(text, kind):
        raise refusal(message)


def _prepare_file_rewrite(draft: review.ConsoleDraft) -> review.ConsoleDraft:
    with StringIO(draft.text, newline=None) as reader:
        return replace(draft, text=reader.read())


@dataclass(frozen=True)
class Settled:
    """The words to save, and the reason when the reader was unavailable."""
    words: str
    unavailable: str | None = None


def _saved_form_path(text: str, key: review.QuestionKey) -> Path:
    identity = review.question_part_digest((key.name, key.text, key.request_key, text.strip()))
    return review.state_path() / "console-saved-forms" / identity


def saved_form(text: str, key: review.QuestionKey) -> str:
    """Return the words that an earlier settle saved for this text, else the text (List 2495).

    Every answer path maps its words through this before it looks for a repeat.
    So a repeat with the same original words is a success with no second save.
    """
    try:
        return _saved_form_path(text, key).read_text(encoding="utf-8") or text
    except (FileNotFoundError, NotADirectoryError):
        return text
    except OSError as error:
        print(f"Could not read the saved form of an answer. {error}", file=sys.stderr)
        return text


def settle(text: str, kind: Kind, *, key: review.QuestionKey,
           prepare_rewrite: RewritePreparation = "as written") -> Settled:
    """Return the words to save at the first call. Never refuse them (List 2495).

    Save a rewrite when the review confirms that it preserves the original facts.
    Otherwise, save the original words.
    """
    earlier = saved_form(text, key)
    if earlier != text:
        return Settled(earlier)
    draft = review.ConsoleDraft(text)
    if failures := _draft_failures(draft, kind, None):
        # The rewrite repairs these findings. A review before it only makes nate wait.
        fixed = review.QuestionReviewFailed(text, (), failures, model_refusal=False)
        result = _check_rewrite(draft, kind, review.QuestionReview(key, kind), fixed, prepare_rewrite, keep_title=False)
    else:
        result = check(text, kind, key=key, prepare_rewrite=prepare_rewrite)
    if isinstance(result, review.QuestionReviewUnavailable):
        return Settled(text, result.reason)
    if not isinstance(result, review.QuestionRewriteSuggested):
        return Settled(text)
    rewrite = result.checked_rewrite.text.replace("\r\n", "\n").strip()
    if not rewrite:
        return Settled(text)
    try:
        path = _saved_form_path(text, key)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_text_atomic(path, rewrite, new_file_mode=0o600)
    except OSError as error:
        print(f"Could not save the rewritten answer form. {error}", file=sys.stderr)
    return Settled(rewrite)


def refusal_reason(result: review.QuestionOutcome, kind: Kind, *, name_fixed_rules: bool = True) -> str:
    """Return the feedback for a refused draft. A caller that names the fixed rules once for all its fields turns them off."""
    if not isinstance(result, (review.QuestionReviewFailed, review.QuestionAwaitingFacts)):
        return ""
    message = str(format_console_refusal((result,), name_fixed_rules=name_fixed_rules))
    return f"Revise the {kind} draft. " + (message or "Clarify the draft.")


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
        require(draft, kind, identity=review.QuestionKey(kind, str(path), markdown_file=True),
                prepare_rewrite=_prepare_file_rewrite)
    except (OSError, ValueError) as error:
        print(f"Console text: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
