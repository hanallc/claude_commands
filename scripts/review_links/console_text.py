"""Keep one model refusal until a revised draft is saved."""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

from scripts.console_text import check as text_check
from scripts.notify import review


@dataclass(frozen=True)
class ModelReview:
    """Identify one draft across edits to its words."""

    identity: tuple[str, ...]

    @property
    def marker(self) -> Path:
        return review.state_path() / "console-refusals" / review.question_part_digest(self.identity)

    def key(self, marker: Path) -> review.QuestionKey:
        return review.QuestionKey(self.identity[0], marker.name, request_key=marker.name)

    def check(self, words: str, kind: str) -> review.QuestionOutcome:
        """Return the model result or accept a previously refused draft."""
        marker = self.marker
        if not words.strip() or marker.is_file():
            return review.QuestionAccepted(words)
        result = review.review_question(self.key(marker), words, console_kind=kind)
        if not isinstance(result, (review.QuestionAwaitingFacts, review.QuestionReviewFailed)):
            return result
        marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            with marker.open("x", encoding="utf-8"):
                pass
        except FileExistsError:
            return review.QuestionAccepted(words)
        return result

    def refusal(self, words: str, kind: str) -> str:
        """Return the first model refusal for this draft."""
        result = self.check(words, kind)
        if not isinstance(result, (review.QuestionAwaitingFacts, review.QuestionReviewFailed)):
            return ""
        details = result.questions if isinstance(result, review.QuestionAwaitingFacts) else result.details
        reasons = (*details, *(f"{failure.rule}: {failure.quote}" for failure in result.failures))
        return f"Revise the {kind} draft. " + (" ".join(reasons) or "Clarify the draft.")

    def saved(self) -> None:
        """Clear the refusal after a successful save."""
        marker = self.marker
        try:
            marker.unlink()
            review.save_question_review(self.key(marker), review.QuestionAccepted(""))
        except FileNotFoundError:
            return
        except OSError as error:
            print(f"Could not clear the text review refusal. {error}", file=sys.stderr)

    def require_reply(self, words: str, refusal: type[Exception]) -> None:
        """Apply the reply patterns and allow one model refusal."""
        if text_check.fast_check(words, "reply"):
            text_check.require(words, "reply", refusal=refusal)
        if reason := self.refusal(words, "reply"):
            raise refusal(reason)
