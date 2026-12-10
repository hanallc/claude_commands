"""Use simulated Console verdicts in filing tests."""
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from functools import partial
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Literal, final
from unittest.mock import patch

from scripts.console_text import check
from scripts.notify import review


real_review_question = review.review_question


@final
class ConsoleEditingReviewer:
    def __init__(self, responses: Sequence[Mapping[str, object] | Literal["timeout"]]) -> None:
        self.responses = iter(responses)
        self.prompts: list[str] = []

    def __call__(self, argv: list[str], *, timeout: float,
                 env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        if argv[0] == "zsh":
            return subprocess.CompletedProcess(argv, 0, "Loaded Console rules", "")
        if argv[0] == "bash":
            return subprocess.CompletedProcess(argv, 0, "agent=sonnet effort=high", "")
        if Path(argv[0]).name != "claude":
            raise AssertionError(f"unexpected process: {argv}")
        self.prompts.append(argv[-1])
        response = next(self.responses)
        if response == "timeout":
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"structured_output": response}), "")


def _accept(_key: review.QuestionKey, words: str, *_args: object, **_options: object) -> review.QuestionAccepted:
    return review.QuestionAccepted(words)


def _unavailable(argv: list[str], *, timeout: float, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    _ = env
    raise subprocess.TimeoutExpired(argv, timeout)


@contextmanager
def unavailable_console_rewrite() -> Generator[None]:
    """Make the rewrite runner unavailable in a filing test."""
    # The Investigation test still patches the former rewrite helper.
    with (patch.object(review, "run_process", new=_unavailable),
          patch.object(review, "rewrite_question", create=True, return_value="")):
        yield


def settled_as_given(text: str, _kind: str, *, key: review.QuestionKey) -> check.Settled:
    """Settle the words as given, with no reader call."""
    del key
    return check.Settled(text)


@contextmanager
def rewriting_reader(simple: str) -> Generator[list[str]]:
    """Refuse each Console draft but `simple`, and give `simple` as the rewrite (List 2495).

    The list holds the drafts and rewrites that the reader checked.
    """
    seen: list[str] = []

    def read(_key: review.QuestionKey, words: str, *_args: object, **_options: object) -> review.QuestionOutcome:
        seen.append(words)
        if words == simple:
            return review.QuestionAccepted(words)
        return review.QuestionReviewFailed(words, (), (review.RuleFailure("console-standard-4", words),))

    def check_rewrite(_context: review.QuestionReview, words: str, *, original: review.ConsoleDraft) -> bool:
        seen.append(words)
        return words == simple and original.full_text != words

    with (patch.object(review, "review_question", new=read),
          patch.object(review, "rewrite_console_text", return_value=review.ConsoleDraft(simple)),
          patch.object(review, "console_rewrite_passes", new=check_rewrite)):
        yield seen


@contextmanager
def accepting_console_text() -> Generator[None]:
    """Accept model requests and keep the fast checks active."""
    with TemporaryDirectory(prefix="console-text-test-") as folder:
        def state_path() -> Path:
            return Path(os.environ.get("NOTIFY_STATE_DIR", folder))

        with (patch.object(review, "state_path", new=state_path),
              patch.object(review, "review_question", new=_accept), unavailable_console_rewrite()):
            yield


@contextmanager
def using_console_reviewer(runner: ConsoleEditingReviewer, guide: Path) -> Generator[None]:
    """Use the fake runner for the draft review, rewrite, and fact check."""
    with (patch.object(review, "review_question", new=partial(real_review_question, runner=runner)),
          patch.object(review, "GUIDE", guide),
          patch.object(review, "reviewer_environment", return_value=({}, "claude2")),
          patch.object(review, "reviewer_binary", return_value=review.ResolvedReviewerBinary(Path("claude"))),
          patch.object(review, "run_process", new=runner)):
        yield


if __name__ == "__main__":
    sys.argv = sys.argv[1:]
    with accepting_console_text():
        _ = runpy.run_path(sys.argv[0], run_name="__main__")
