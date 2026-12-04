"""Use a fixed Console text verdict in filing tests."""
from collections.abc import Generator
from contextlib import contextmanager
import runpy
import subprocess
import sys
from unittest.mock import patch

from scripts.notify import review


real_review_question = review.review_question


def _accept(_key: review.QuestionKey, words: str, *_args: object, **_options: object) -> review.QuestionAccepted:
    return review.QuestionAccepted(words)


def _unavailable(argv: list[str], *, timeout: float, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    raise subprocess.TimeoutExpired(argv, timeout)


@contextmanager
def unavailable_console_rewrite() -> Generator[None]:
    """Make the rewrite runner unavailable in a filing test."""
    with patch.object(review, "run_process", new=_unavailable):
        yield


@contextmanager
def accepting_console_text() -> Generator[None]:
    """Accept model requests and keep the fast checks active."""
    with patch.object(review, "review_question", new=_accept), unavailable_console_rewrite():
        yield


if __name__ == "__main__":
    sys.argv = sys.argv[1:]
    with accepting_console_text():
        _ = runpy.run_path(sys.argv[0], run_name="__main__")
