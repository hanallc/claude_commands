"""Check the filing patterns and the shared model review."""
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from typing import cast
import unittest
from unittest.mock import patch

from scripts.console_text import check
from scripts.notify import review


class ConsoleTextCheckTests(unittest.TestCase):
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
                  patch.object(review, "state_path", return_value=Path(folder))):
                failing = f"## {title}\n\nRead ../notes/proof."
                _ = draft.write_text(failing)
                # One refusal names the code rule and the model rule (List 2237).
                reader.return_value = review.QuestionReviewFailed(
                    failing, (), (review.RuleFailure("console-standard-3", "Read"),))
                self.assertEqual(check.main(arguments), 1)
                self.assertIn("omit-file-path: ../notes/proof; console-standard-3: Read", errors.getvalue())

                accepted = f"## {title}\n\nThe labels stay visible."
                _ = draft.write_text(accepted)
                reader.return_value = review.QuestionAccepted(accepted)
                self.assertEqual(check.main(arguments), 0)
                reader.assert_called_with(review.QuestionKey("proposal", str(draft.resolve())), accepted,
                                          console_kind="proposal")
                self.assertEqual(reader.call_count, 2)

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
            self.assertEqual(errors.getvalue(), f"Console text: Revise the question draft. {reason}\n")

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
            self.assertIn("Console text kind: reply", cast(str, reader.call_args.kwargs["prompt"]))
            hold = root / "questions" / f"{key.digest}.json"
            self.assertIn("console-standard-5: Step B", hold.read_text())

    def test_console_reader_checks_a_separate_title(self) -> None:
        title = "Phase 15 is ready"
        text = "The display is ready."
        draft = f"## {title}\n\n{text}"
        key = review.QuestionKey("example", title)
        failure = review.RuleFailure("console-standard-5", "Phase 15")
        with patch.object(review, "review_question", side_effect=(
                review.QuestionReviewFailed(draft, (), (failure,)), review.QuestionAccepted(draft))) as reader:
            self.assertEqual(check.check(text, "question", key=key, title=title),
                             review.QuestionReviewFailed(text, (), (failure,)))
            reader.assert_called_once_with(key, draft, console_kind="question")
            self.assertEqual(check.check(text, "question", key=key, title=title),
                             review.QuestionAccepted(text))
