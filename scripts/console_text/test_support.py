"""Use a fixed Console text verdict in filing tests."""
from collections.abc import Callable, Generator
from contextlib import contextmanager
import os
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts.notify import review


real_review_question = review.review_question


def _accept(_key: review.QuestionKey, words: str, *_args: object, **_options: object) -> review.QuestionAccepted:
    return review.QuestionAccepted(words)


def rewriting_reader(failed: review.QuestionOutcome, simple: str) -> Callable[..., review.QuestionOutcome]:
    """Return a reader that refuses the Console draft and gives `simple` as the checked rewrite (List 2495)."""
    def read(_key: review.QuestionKey, _words: str, *_args: object, console_kind: str = "",
             **_options: object) -> review.QuestionOutcome:
        return failed if console_kind else review.QuestionAccepted(simple)
    return read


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
