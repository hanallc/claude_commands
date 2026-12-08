"""Use a fixed Console text verdict in filing tests."""
from collections.abc import Generator
from contextlib import contextmanager
import os
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts.console_text import check
from scripts.notify import review


real_review_question = review.review_question


def _accept(_key: review.QuestionKey, words: str, *_args: object, **_options: object) -> review.QuestionAccepted:
    return review.QuestionAccepted(words)


def settled_as_given(text: str, _kind: str, *, key: review.QuestionKey) -> check.Settled:
    """Settle the words as given, with no reader call."""
    del key
    return check.Settled(text)


@contextmanager
def rewriting_reader(simple: str) -> Generator[list[str]]:
    """Refuse each Console draft but `simple`, and give `simple` as the rewrite (List 2495).

    The list holds each draft that the reader saw.
    """
    seen: list[str] = []

    def read(_key: review.QuestionKey, words: str, *_args: object, **_options: object) -> review.QuestionOutcome:
        seen.append(words)
        return (review.QuestionAccepted(words) if words == simple
                else review.QuestionReviewFailed(words, ("Write it simply.",)))

    with (patch.object(review, "review_question", new=read),
          patch.object(review, "rewrite_question", return_value=simple)):
        yield seen


@contextmanager
def accepting_console_text() -> Generator[None]:
    """Accept model requests and keep the fast checks active."""
    with TemporaryDirectory(prefix="console-text-test-") as folder:
        def state_path() -> Path:
            return Path(os.environ.get("NOTIFY_STATE_DIR", folder))

        with (patch.object(review, "state_path", new=state_path),
              patch.object(review, "review_question", new=_accept)):
            yield


if __name__ == "__main__":
    sys.argv = sys.argv[1:]
    with accepting_console_text():
        _ = runpy.run_path(sys.argv[0], run_name="__main__")
