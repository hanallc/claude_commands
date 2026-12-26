"""Check the filing patterns and the shared model review."""
from contextlib import redirect_stderr
from dataclasses import replace
from io import StringIO
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from typing import cast, override
import unittest
from unittest.mock import patch

from scripts.console_text import check
from scripts.console_text.test_support import rewriting_reader, unavailable_console_rewrite
from scripts.notify import review
from scripts.notify.user_action import NoActionRequired


class ConsoleTextCheckTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"NOTIFY_STATE_DIR": folder}))
        self.enterContext(unavailable_console_rewrite())

    def test_first_caption_check_quotes_only_the_line_with_four_sentences(self) -> None:
        line = "Look for: Open the card. Select a date. Press Save. The card closes."
        caption = f"The card shows the date.\n{line}\nDecision: Approve the date position."
        self.assertEqual(check.fast_check(caption, "image caption"),
                         (review.RuleFailure("point-at-most-three-sentences", line),))
        self.assertEqual(check.fast_check(f"The card shows the date.\n\n{line}", "image caption"), ())

    def test_parallel_caption_refusal_keeps_only_the_other_fixed_findings(self) -> None:
        def refuse(key: review.QuestionKey, words: str, **_options: object) -> review.QuestionReviewFailed:
            check.keep_refusal(key)
            return review.QuestionReviewFailed(words, ("Name the card.",))

        caption = "Open the card. Select a date. Press Save. The card closes."
        mixed = caption + "\nLook for: Read /tmp/card.png."
        path = review.RuleFailure("omit-file-path", "/tmp/card.png")
        with patch.object(review, "review_question", side_effect=refuse) as reader:
            self.assertEqual(check.check(caption, "image caption", key=check.draft_key("image-caption", "1")),
                             review.QuestionAccepted(caption))
            self.assertEqual(check.check(mixed, "image caption", key=check.draft_key("image-caption", "2")),
                             review.QuestionReviewFailed(mixed, (), (path,), model_refusal=False))
            self.assertEqual(reader.call_count, 2)

    def test_image_caption_requires_no_work_history(self) -> None:
        words = ("Item 585", "List 585", "L585", "l2929u", "merge", "On main", "branch", "commit",
                 "tip", "gate", "phase", "whole-item")
        failures = check.fast_check(", ".join(words), "image caption", list_item="L2929")
        self.assertEqual(tuple(failure.quote for failure in failures), words)
        self.assertTrue(check.fast_check("Item 585", "image caption"))
        self.assertFalse(check.fast_check("The tips appear when you open the panel.", "image caption"))
        for label in ("Item 2929", "List 2929", "L2929"):
            self.assertFalse(check.fast_check(f"{label} shows a dash for delivered changes.",
                                              "image caption", list_item="L2929"))
        self.assertFalse(check.fast_check("On main", "reply"))

    def test_model_refuses_once_and_a_save_clears_the_refusal(self) -> None:
        key = check.draft_key("test-reply", "4")
        other = check.draft_key("test-reply", "5")
        first = "The first check passed."
        revised = "The first download check passed."
        verdict = review.QuestionAwaitingFacts(first, ("Name the check.",))
        with patch.object(review, "review_question", return_value=verdict) as reader:
            with self.assertRaisesRegex(ValueError, "Name the check"):
                check.require(first, "reply", identity=key)
            check.require(revised, "reply", identity=key)
            reader.assert_called_once_with(key, first, console_kind="reply")
            with self.assertRaisesRegex(ValueError, "Name the check"):
                check.require(first, "reply", identity=other)
            check.clear_refusal(key)
            with self.assertRaisesRegex(ValueError, "Name the check"):
                check.require(first, "reply", identity=key)
            self.assertEqual(reader.call_count, 3)

    def test_fixed_rules_refuse_each_time_after_a_model_refusal(self) -> None:
        key = check.draft_key("test-reply", "7")
        first = "The check passed."
        too_long = "The check ran. The display opened. The label moved. The test ended."
        with patch.object(review, "review_question",
                          return_value=review.QuestionReviewFailed(first, ("Name the check.",))) as reader:
            with self.assertRaisesRegex(ValueError, "Name the check"):
                check.require(first, "reply", identity=key)
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, "point-at-most-three-sentences"):
                    check.require(too_long, "reply", identity=key)
                with self.assertRaisesRegex(ValueError, "omit-file-path"):
                    check.require("Read /tmp/proof.", "reply", identity=key)
            self.assertEqual(check.check_corrected_list_field(too_long), review.QuestionAccepted(too_long))
            mixed = too_long + " Read /tmp/proof.txt."
            path = review.RuleFailure("omit-file-path", "/tmp/proof.txt")
            self.assertEqual(check.check_corrected_list_field(mixed), review.QuestionReviewFailed(mixed, (), (path,)))
            check.require("The display check passed.", "reply", identity=key)
            reader.assert_called_once()

    def test_settle_saves_the_simple_form_and_never_refuses(self) -> None:
        """List 2495: an answer saves at the first call; a failed answer saves in its simple form."""
        key = check.draft_key("test-reply", "2495")
        simple = "The display check passed."
        with TemporaryDirectory() as folder, patch.object(review, "state_path", return_value=Path(folder)):
            with rewriting_reader(simple) as seen:
                self.assertEqual(check.settle("The check passed.", "reply", key=key), check.Settled(simple))
                # The rewrite is checked once as a reply; a repeat reads the saved form with no reader call.
                self.assertEqual(seen, ["The check passed.", simple])
                self.assertEqual(check.settle("The check passed.", "reply", key=key), check.Settled(simple))
                self.assertEqual(len(seen), 2)
                self.assertEqual(check.saved_form("The check passed.", key), simple)
                self.assertEqual(check.settle("Read /tmp/proof.", "reply", key=check.draft_key("test-reply", "2496")),
                                 check.Settled(simple))
        refused = review.QuestionAwaitingFacts("x", ("Name the check.",))
        with patch.object(review, "review_question", return_value=refused):
            words = "The check passed again."
            self.assertEqual(check.settle(words, "reply", key=check.draft_key("test-reply", "2497")),
                             check.Settled(words))
        outage = review.QuestionReviewUnavailable("x", "timeout")
        with patch.object(review, "review_question", return_value=outage):
            self.assertEqual(check.settle("The run passed.", "reply", key=check.draft_key("test-reply", "2498")),
                             check.Settled("The run passed.", "timeout"))

    def test_settle_makes_no_review_before_the_rewrite_of_a_fixed_rule_finding(self) -> None:
        """Nate waits for the save, and the rewrite repairs the finding."""
        simple = "The display check passed."
        with rewriting_reader(simple) as seen:
            self.assertEqual(check.settle("Read /tmp/proof.", "reply", key=check.draft_key("test-reply", "2237")),
                             check.Settled(simple))
            self.assertEqual(seen, [simple])

    def test_settle_keeps_the_answer_when_the_first_review_gives_no_findings(self) -> None:
        original = "Keep the current display."
        draft = review.Draft("test-reply", "0", "", NoActionRequired(), original, False)
        rewrite = replace(draft, body="Replace the current display.")
        responses = [review.Failed(draft, ["The reviewer returned invalid verdict fields."]),
                     review.Rewritten(rewrite, []), review.Approved(rewrite)]
        key = check.draft_key("test-reply", "invalid-verdict")
        with patch.object(review, "_review", side_effect=responses) as reader:
            self.assertEqual(check.settle(original, "reply", key=key), check.Settled(original))
            self.assertEqual(check.saved_form(original, key), original)
            reader.assert_called_once()

    def test_reviewer_outage_leaves_the_one_refusal_available(self) -> None:
        key = check.draft_key("test-reply", "8")
        draft = "The check passed."
        unavailable = review.QuestionReviewUnavailable(draft, "timeout")
        refused = review.QuestionAwaitingFacts(draft, ("Name the check.",))
        with patch.object(review, "review_question", side_effect=[unavailable, refused]) as reader:
            self.assertEqual(check.check(draft, "reply", key=key), unavailable)
            self.assertEqual(check.check(draft, "reply", key=key), refused)
            self.assertEqual(check.check(draft, "reply", key=key), review.QuestionAccepted(draft))
            self.assertEqual(reader.call_count, 2)

    def test_no_key_keeps_each_model_verdict(self) -> None:
        draft = "The first check passed."
        refused = review.QuestionReviewFailed(draft, ("Name the check.",))
        with patch.object(review, "review_question", return_value=refused) as reader:
            for _ in range(2):
                self.assertEqual(check.check(draft, "reply"), refused)
            self.assertEqual(reader.call_count, 2)

    def test_point_and_small_yes_no_length(self) -> None:
        point = "Your download needs 2.5 GB. The disk is full. The download waits"
        self.assertEqual(check.fast_check("Start the download?\n\n" + point, "question"), ())
        extra = point + ". Other downloads still work."
        self.assertEqual(check.fast_check("Start the download?\n\n" + extra, "question"),
                         (review.RuleFailure("point-at-most-three-sentences", extra),))

        facts = "1. The test takes one minute.\n2. You can keep working.\n3. It runs on your Mac."
        choices = "\n\nChoices:\n- Yes, start it.\n- No, wait."
        title = "May the test start?\n\n"
        self.assertEqual(check.fast_check(title + facts + choices, "question"), ())
        extra_fact = "4. You can cancel it."
        self.assertEqual(check.fast_check(title + facts + "\n" + extra_fact + choices, "question"),
                         (review.RuleFailure("yes-no-at-most-three-fact-lines", extra_fact),))

    def test_command_patterns_require_the_user_to_run_the_command(self) -> None:
        for command in ("`pwd`", "`git status`", "git log --oneline", "$ git status", "```sh\npwd\n```"):
            with self.subTest(command=command):
                failures = check.fast_check(command, "reply")
                self.assertEqual([failure.rule for failure in failures], ["command-for-user-only"])
                self.assertIn(failures[0].quote, command)
                self.assertEqual(check.fast_check("Run this command:\n\n" + command, "reply"), ())
        text = "Run this command: `cat /tmp/check.txt`\nRun this command: `git status`"
        self.assertEqual(check.fast_check(text, "reply"),
                         (review.RuleFailure("command-for-user-only", "`git status`"),))

        script = "`~/.claude/scripts/agents/foo.sh`"
        inline = f"On the Mac, run this command: {script}"
        for text in (
                f"Run this command: {script}",
                "On the Mac, run this command: `~/.claude/scripts/lib/py ~/.claude/scripts/agents/foo.py --x 1`",
                f"On the Mac, RUN this command: {script}."):
            with self.subTest(text=text):
                self.assertEqual(check.fast_check(text, "reply"), ())

        for text, rule, quote in (
                (f"{inline}\nRun this command: `git status`", "command-for-user-only", "`git status`"),
                (f"{inline}. Run this command: `git status`", "command-for-user-only", "`git status`"),
                (f"{inline} and `git status`", "command-for-user-only", "`git status`"),
                (f"{inline} and see /tmp/result", "omit-file-path", "/tmp/result"),
                (f"On the Mac, use {script}", "omit-file-path", script.strip("`"))):
            with self.subTest(text=text):
                self.assertEqual(check.fast_check(text, "reply"), (review.RuleFailure(rule, quote),))

    def test_paths_commits_runs_and_sessions(self) -> None:
        for rule, rejected, accepted in (
                ("omit-file-path", "/tmp/layout.toml", "the layout settings"),
                ("omit-file-path", "scripts/build.py", "the build command"),
                ("omit-commit-hash", "07ffc9e69e", "build 20261125"),
                ("omit-run-id", "20261120T183844-3231580-a4b0", "20 November at 18:38"),
                ("omit-run-id", "20261120T183844-3231580-a4b0@01a1b67d-cd80-7e90-805b-0a4f8d9169c5", "the test"),
                ("omit-session-id", "da479fe0-42f8-492c-8634-a721a2c3bbac", "your editor")):
            with self.subTest(rejected=rejected):
                self.assertEqual(check.fast_check(f"The result is in {rejected}.", "reply"),
                                 (review.RuleFailure(rule, rejected),))
                self.assertEqual(check.fast_check(f"The result is in {accepted}.", "reply"), ())
        self.assertEqual(check.fast_check("Open the image at https://example.org/image/07ffc9e69e.", "image caption"), ())

    def test_question_allows_a_path_in_the_labeled_command(self) -> None:
        text = "Update the Mac?\n\nOn the Mac, open a terminal. Run this command: `git -C ~/nixos pull && rebuild`."
        self.assertEqual(check.fast_check(text, "question"), ())
        self.assertEqual(check.fast_check(text + " The log is in /tmp/update.log.", "question"),
                         (review.RuleFailure("omit-file-path", "/tmp/update.log"),))

    def test_paths_require_a_file_sign(self) -> None:
        for text in ("The date is 11/25/2026.", "Open Tools/Audio/Output."):
            with self.subTest(text=text):
                self.assertEqual(check.fast_check(text, "reply"), ())
        for path in ("/tmp/proof", "~/notes/proof", "./notes/proof", "../notes/proof", "scripts/review_links/check.py"):
            with self.subTest(path=path):
                self.assertEqual(check.fast_check(f"Open {path}.", "reply"),
                                 (review.RuleFailure("omit-file-path", path),))

    def test_a_quoted_screen_text_ends_no_sentence(self) -> None:
        """List 2474: a question mark in a quoted screen text is not a sentence end."""
        for quoted in ("'Do you trust the files in this folder?'", "‘Do you trust it? Yes.’",
                       '"Trust this folder?"', "“Trust this folder?”", "`trust?`"):
            with self.subTest(quoted=quoted):
                point = f"The tab shows {quoted} and waits. You do nothing. The fix is due Dec 21."
                self.assertEqual(check.fast_check(point, "reply"), ())
                long_point = point + " Then it runs."
                self.assertEqual(check.fast_check(long_point, "reply"),
                                 (review.RuleFailure("point-at-most-three-sentences", long_point),))
        ends = "The tab asks 'Trust this folder?' Nate says yes. It runs. It stops."
        self.assertEqual(check.fast_check(ends, "reply"), (review.RuleFailure("point-at-most-three-sentences", ends),))

    def test_short_capitalized_token_does_not_end_a_sentence(self) -> None:
        point = "Ask Dr. Lane. The window opens. The test starts."
        self.assertEqual(check.fast_check(point, "reply"), ())
        long_point = point + " Wait for the result."
        self.assertEqual(check.fast_check(long_point, "reply"),
                         (review.RuleFailure("point-at-most-three-sentences", long_point),))

    def test_proposal_cli_reports_failures_before_filing(self) -> None:
        with TemporaryDirectory() as folder:
            draft = Path(folder) / "draft.md"
            arguments = ["--kind", "proposal", "--file", str(draft)]
            errors = StringIO()
            title = "Show the new layout"
            with (redirect_stderr(errors), patch.object(review, "review_question") as reader,
                  patch.object(review, "state_path", return_value=Path(folder)), unavailable_console_rewrite()):
                _ = draft.write_text(f"## {title}\n\nRead ../notes/proof.")
                self.assertEqual(check.main(arguments), 1)
                self.assertIn("omit-file-path: ../notes/proof", errors.getvalue())
                # The refusal of the fixed rule gives the review too, and it is the one refusal.
                reader.assert_called_once_with(review.QuestionKey("proposal", str(draft.resolve())),
                                               f"## {title}\n\nRead ../notes/proof.", console_kind="proposal")

                _ = draft.write_text(f"## {title}\n\nThe labels stay visible.")
                self.assertEqual(check.main(arguments), 0)
                reader.assert_called_once()

    def test_cli_uses_the_resolved_file_for_the_review_scope(self) -> None:
        with TemporaryDirectory() as folder:
            first, alias, second = (Path(folder) / name for name in ("first.md", "alias.md", "second.md"))
            alias.symlink_to(first)

            with patch.object(review, "review_question", return_value=review.QuestionAccepted("")) as reader:
                for path, text in ((first, "Retry the download?"),
                                   (alias, "Resume the download?"),
                                   (second, "Resume the download?")):
                    _ = path.write_text(text)
                    self.assertEqual(check.main(["--kind", "question", "--file", str(path)]), 0)
            original, revised, independent = (cast(review.QuestionKey, call.args[0]) for call in reader.call_args_list)
            self.assertEqual(original, revised)
            self.assertNotEqual(revised, independent)

    def test_fast_only_kinds_skip_the_model(self) -> None:
        text = "The image shows the old layout."
        with patch.object(review, "review_question") as reviewer:
            for kind in ("list field", "efficiency candidate"):
                with self.subTest(kind=kind):
                    self.assertEqual(check.check(text, kind), review.QuestionAccepted(text))
            reviewer.assert_not_called()

    def test_keyed_list_fields_and_efficiency_candidates_keep_the_original_refusal(self) -> None:
        text = "Step B finished."
        failure = review.RuleFailure("console-standard-5", "Step B")
        held = review.QuestionReviewFailed(text, (), (failure,))
        rewrite = review.ConsoleDraft("The step finished.")
        for kind in ("list field", "efficiency candidate"):
            with (self.subTest(kind=kind), patch.object(review, "review_question", return_value=held) as reader,
                  patch.object(review, "rewrite_console_text", return_value=rewrite) as rewriter,
                  patch.object(review, "console_rewrite_passes", return_value=True),
                  patch.object(review, "accept_approved_console_rewrite", return_value=False) as approval):
                key = check.draft_key("test-field", kind)
                with self.assertRaises(ValueError) as refused:
                    check.require(text, kind, identity=key)
                self.assertEqual(str(refused.exception),
                                 f"Revise the {kind} draft. console-standard-5: Step B. {check.FIXED_RULES}")
                reader.assert_called_once()
                rewriter.assert_not_called()
                approval.assert_not_called()

    def test_cli_prints_the_full_quote_mismatch(self) -> None:
        text = "Retry the download?\n\n1. The download stopped.\n\nRecommended: Yes."
        reason = ('The reviewer gave a quote that does not match the draft: '
                  'console-standard-5: "The download stopped." (part 3)')
        with TemporaryDirectory() as folder:
            draft = Path(folder) / "question.md"
            _ = draft.write_text(text)
            errors = StringIO()
            with (redirect_stderr(errors),
                  patch.object(review, "review_question", return_value=review.QuestionReviewFailed(text, (reason,)))):
                self.assertEqual(check.main(["--kind", "question", "--file", str(draft)]), 1)
            self.assertEqual(errors.getvalue(), f"Console text: Revise the question draft. {reason}. {check.FIXED_RULES}\n")

    def test_console_reader_holds_a_rewrite_with_its_quote(self) -> None:
        text = "Step B finished."
        key = review.QuestionKey("example", "Review the layout")
        failure = review.RuleFailure("console-standard-5", "Step B")
        response = review.VerdictRecord(
            verdict="rewrite", title="", action=None, body="The display is ready.", questions=[],
            failed_rules=[{"rule": failure.rule, "quote": failure.quote}],
        )
        call = review.StructuredCall("opus", review.StructuredAnswer(response))

        def guide(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, 0, "Question rules", "")

        with TemporaryDirectory() as folder:
            root = Path(folder)
            with (patch.object(review, "state_path", return_value=root),
                  patch.object(review, "GUIDE", root),
                  patch.object(review, "reviewer_environment", return_value=({}, "fixture")),
                  patch.object(review, "reviewer_binary", return_value=review.ResolvedReviewerBinary(root / "claude")),
                  patch.object(review, "reviewer_assignment", return_value=("opus", "medium")),
                  patch.object(review, "structured_call", return_value=call) as reader):
                result = review.review_question(key, text, runner=guide, console_kind="reply")
            self.assertEqual(result, review.QuestionReviewFailed(text, (), (failure,)))
            reader.assert_called_once()
            system_prompt = cast(str, reader.call_args.kwargs["system_prompt"])
            self.assertIn(review.CONSOLE_STANDARD.read_text(), system_prompt)
            self.assertIn("console-standard-N", system_prompt)
            prompt = cast(str, reader.call_args.kwargs["prompt"])
            self.assertIn("Console text kind: reply", prompt)
            self.assertTrue(prompt.endswith(f"\nRevision: false\nDraft:\n{text}"), prompt)
            hold = root / "questions" / f"{key.digest}.json"
            self.assertIn("console-standard-5: Step B", hold.read_text())

    def test_console_reader_checks_a_separate_title(self) -> None:
        title = "Phase 15 is ready"
        text = "The display is ready."
        draft = f"## {title}\n\n{text}"
        key = review.QuestionKey("example", title)
        failure = review.RuleFailure("console-standard-5", "Phase 15")
        with (unavailable_console_rewrite(), patch.object(review, "review_question", side_effect=(
                review.QuestionReviewFailed(draft, (), (failure,)), review.QuestionAccepted(draft))) as reader):
            self.assertEqual(check.check(text, "question", key=key, title=title),
                             review.QuestionReviewFailed(text, (), (failure,)))
            reader.assert_called_once_with(key, draft, console_kind="question")
            self.assertEqual(check.check(text, "question", key=key, title=title),
                             review.QuestionAccepted(text))
