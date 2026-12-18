"""Verify the review command with private records and a fake reviewer."""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import date, datetime, timezone
import io
import json
import os
from pathlib import Path
import pwd
from tempfile import mkdtemp
from threading import Barrier
from types import SimpleNamespace
from typing import cast, override
from unittest import mock
from uuid import uuid4
from zoneinfo import ZoneInfo

from scripts.production.question_test_support import legacy_question_store
from scripts.accounts import role_map
from scripts.production import list_records
from scripts.lib.test_models_registry import write_registry
from scripts.production.staff_test_support import unit_membership
from scripts.astra import astra_review, astra_work
from scripts.direct import pass_record, progress_history
from scripts.lib import file_lock, process_start, prompt_ledger, transcripts, unit_runs
from scripts.lib.rerun_test_support import ScriptRepositoryTestCase
from scripts.lib.transcript_test_support import compressed_copy
from scripts.lint.memory_test_support import write_config_fixture
from scripts.notify import review
from scripts.production import (
    document_job,
    behavior_check, behavior_request, behavior_review, nate_turns, record_store, session_staff, staff, the_list,
    update_registration, worker,
)
from scripts.review_links import answer_sources, list_draft, question_record, reply_proofs, review_events, review_items


CLEAR_REPLY = '[{"test":"test_fixture.py::test_move","finding":"none"}]'
MOVE_QUOTE = "Move at once. Use scripts/direct/assign.py to restart the work."
MOVE_REQUEST = "Wait for the running step."
MOVE_REASON = "The change makes the move wait for the current step."
MOVE_FINDING: Mapping[str, str] = {
    "test": "test_fixture.py::test_move",
    "finding": "specified",
    "quote": MOVE_QUOTE,
    "date": "2026-11-23",
    "change": "The move waits for the current step.",
    "verdict": "against",
    "reason": MOVE_REASON,
}
MOVE_QUESTION = update_registration.QuestionParts(
    ask="Allow a wait before an account move? (2026-11-23)",
    context="You set a rule for immediate moves and restarts. A wait lets the running build finish.",
    items=["A build can take 90 minutes."],
    choices=["Yes (the change goes in: wait for the build)", "No (the change stays out: move at once)"],
    recommend="Yes, because the unit can finish the build.",
)


def absorbed_row(command_id: str = "fixture-source") -> dict[str, object]:
    return {"type": "queue-operation", "operation": "remove", "reason": "absorbed_mid_turn",
            "commandUuid": command_id, "timestamp": "2026-11-28T00:00:00Z"}


class BehaviorReviewTests(ScriptRepositoryTestCase):
    producer: staff.StaffRow = staff.StaffRow(staff.StaffId("e31b40f3-fd25-4c3c-97e3-f80783736401"), "producer",
                                             "fixture", staff.STAFF_ROOT,
                                             current_session=staff.StaffId("8251a203-1684-4dc3-b197-76d352fc34e5"))
    keeper: staff.StaffRow = staff.StaffRow(staff.StaffId("b4fa4921-ac38-4516-ac9d-c4a0478aca47"), "producer", "morty",
                                           staff.STAFF_ROOT, current_session=staff.StaffId("ed841238-6636-42b1-b2b7-d68ae37f45fc"))
    identities: update_registration.QuestionStaff = update_registration.QuestionStaff(
        staff.StaffSnapshot((producer, keeper)), session_staff.MemberSources(()))
    folder: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.environment["SHOWRUNNER_STATE_DIR"] = str(self.root / "showrunner")
        config = self.root / "config"
        _ = write_config_fixture(config / "console.conf", f"page.list.owner={self.keeper.id}\n")
        _ = (config / "prompt_ledger.conf").write_text(
            f"# text: nonempty path\ndirectory={self.root / 'ledger'}\n# whole: 1..120\nmatch_seconds=10\n")
        self.environment["CONF_DIR"] = str(config)
        self.environment["USER_ZONE"] = "UTC"
        self.environment["STAFF_FILE"] = str(self.write(self.root / "staff.json", self.identities.record.encode()))
        self.folder = self.root / "review-run"
        self.folder.mkdir()
        # These tests prove the review path, so the switch stays on for them.
        _ = self.enterContext(mock.patch.object(behavior_check, "enabled", return_value=True))
        _ = self.enterContext(mock.patch.object(unit_runs, "ASTRA_RUN_ROOT", self.root))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, self.environment, clear=True)))
        # Session records are trusted only under the real user's home; the fixture home stands in for it.
        _ = self.enterContext(mock.patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(self.home))))
        _ = self.enterContext(mock.patch.object(astra_review, "review_attempt_folder", return_value=self.folder))
        _ = self.enterContext(mock.patch.object(update_registration.QuestionStaff, "read", return_value=self.identities))
        _ = self.enterContext(mock.patch.object(staff, "local_snapshot", return_value=self.identities.record))
        _ = self.enterContext(mock.patch.object(staff, "initial_snapshot", return_value=self.identities.record))
        _ = self.enterContext(staff.supplied_snapshot(self.identities.record))
        _ = self.enterContext(mock.patch.object(update_registration, "user_zone", return_value=ZoneInfo("UTC")))
        self.seed()

    def commit(self, path: str, content: str, message: str = "fixture") -> str:
        _ = self.write(self.repo / path, content)
        _ = self.git("add", path)
        _ = self.git("commit", "-m", message)
        return self.git("rev-parse", "HEAD").stdout.strip()

    def changed_range(self, *, phase_merge: bool = False) -> tuple[list[str], str]:
        base = self.commit("test_fixture.py", "def test_move():\n    assert 'move now'\n", "Set the current behavior.")
        if phase_merge:
            _ = self.git("switch", "-c", "unit")
        test_edit = self.commit("test_fixture.py", "def test_move():\n    assert 'wait first'\n", "Change move timing.")
        if phase_merge:
            unit_tip = self.commit("test_fixture.py", "def test_move():\n    assert 'wait first'\n\nVALUE = 1\n", "Set a value.")
            _ = self.git("switch", "main")
            _ = self.git("merge", "--no-ff", "unit", "-m", f"Merge moves phase 7 ({unit_tip[:7]}) into production")
            commit = self.git("rev-parse", "HEAD").stdout.strip()
        else:
            commit = test_edit
        return self.review_range(base, commit)

    def review_range(self, base: str, commit: str) -> tuple[list[str], str]:
        tests = behavior_check.changed_tests(behavior_check.GitRange(self.repo, base, commit))
        assert isinstance(tests, behavior_check.ChangedTests)
        key = tests.key
        return ["--repo", str(self.repo), "--base", base, "--commit", commit], key

    def two_changed_tests(self) -> tuple[list[str], str]:
        original = "def test_move():\n    assert 'move now'\n\ndef test_refresh():\n    assert 'refresh later'\n"
        base = self.commit("test_fixture.py", original)
        updated = original.replace("move now", "wait first").replace("refresh later", "refresh now")
        return self.review_range(base, self.commit("test_fixture.py", updated))

    def cli(self, *args: str) -> tuple[int, str]:
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(output):
            code = behavior_check.main(list(args))
        return code, output.getvalue()

    def reply(self, text: str) -> None:
        _ = self.write(self.folder / "review.md", text)

    def typed_turn(self, text: str) -> dict[str, object]:
        return {"type": "user", "origin": {"kind": "human"}, "turnOrigin": "human", "promptSource": "typed",
                "timestamp": "2026-11-25T23:30:00-08:00", "message": {"role": "user", "content": text}}

    def queued_turn(self, prompt: str | list[dict[str, object]], **attachment_fields: object) -> dict[str, object]:
        return {"type": "attachment", "timestamp": "2026-11-28T00:00:00Z", "isSidechain": False,
                "attachment": {"type": "queued_command", "prompt": prompt, "origin": {"kind": "human"},
                               "humanTurn": True, "commandMode": "prompt", "timestamp": "2026-11-27T17:47:57.687Z",
                               "source_uuid": "fixture-source", "delivery_id": "fixture-delivery", **attachment_fields}}

    def queued_prompt(self, text: str, **attachment: object) -> dict[str, object]:
        """Return the attachment row Claude Code writes for a prompt typed while the session works."""
        return {"type": "attachment", "isSidechain": False, "timestamp": "2026-11-25T23:30:00-08:00",
                "attachment": {"type": "queued_command", "prompt": text, "source_uuid": "fixture-source",
                               "commandMode": "prompt", "origin": {"kind": "human"},
                               "timestamp": "2026-11-25T23:30:00-08:00", "humanTurn": True, **attachment}}

    def transcript(self, *turns: dict[str, object]) -> Path:
        """Write the session record, and a prompt record line for each prompt nate typed in it."""
        path = self.home / ".claude/projects/fixture/conversation.jsonl"
        for turn in turns:
            for words in (*nate_turns.typed_turn(turn), *nate_turns.queued_turn(turn)):
                prompt_ledger.append(path.stem, words.text, words.time)
        return self.write(path, "".join(json.dumps(turn) + "\n" for turn in turns))

    def recorded_transcript(self, turn: dict[str, object], prompt: str) -> Path:
        path = self.home / ".claude/projects/fixture/recorded-conversation.jsonl"
        prompt_ledger.append(path.stem, prompt, datetime.fromisoformat(cast(str, turn["timestamp"])))
        return self.write(path, json.dumps(turn) + "\n")

    def requested(self, source: Path, quote: str, test: str = "test_move") -> dict[str, str]:
        return {"test": f"test_fixture.py::{test}", "finding": "requested", "quote": quote, "source": str(source),
                "date": "2000-01-01", "change": "Change the timing."}

    def verify_requested(self, source: Path, quote: str) -> behavior_review.BehaviorFinding:
        findings = behavior_review.read_findings(json.dumps([self.requested(source, quote)]))
        finding, = behavior_review.verify_requests(findings.values())
        return finding

    def new_list_record(self) -> tuple[record_store.NumberedRecords, str]:
        item = the_list.add(self.keeper.id, "Set the move timing", owner=self.producer.id, source="nate", changes={})
        return list_draft.list_records(self.keeper.id), item.id

    def question_file(self, parts: update_registration.QuestionParts) -> Path:
        return self.write(self.root / "question.json", json.dumps(parts))

    def test_run_without_changed_tests_starts_no_worker_and_writes_no_record(self) -> None:
        base = self.git("rev-parse", "HEAD").stdout.strip()
        commit = self.commit("application.txt", "change\n")
        with mock.patch.object(astra_review, "run_review") as runner:
            status, output = self.cli("run", "--repo", str(self.repo), "--base", base, "--commit", commit)
        self.assertEqual((status, output), (0, ""))
        runner.assert_not_called()
        self.assertFalse(Path(self.environment["SHOWRUNNER_STATE_DIR"]).exists())

    def test_reviewer_prompt_names_the_read_only_transcript_reader(self) -> None:
        args, _ = self.changed_range()
        self.reply(CLEAR_REPLY)
        with mock.patch.object(astra_review, "run_review", return_value=0) as runner:
            code, output = self.cli("run", *args)

        self.assertEqual(code, 0, output)
        prompt = cast(str, runner.call_args.args[1])
        self.assertIn("`with contextlib.closing(transcript_lines(Path(path))) as lines:`", prompt)
        self.assertIn("Import `transcript_lines` from `scripts.lib.transcripts`.", prompt)

    def test_reviewer_prompt_requires_a_quote_from_one_source_message(self) -> None:
        args, _ = self.changed_range()
        self.reply(CLEAR_REPLY)
        with mock.patch.object(astra_review, "run_review", return_value=0) as runner:
            code, output = self.cli("run", *args)

        self.assertEqual(code, 0, output)
        prompt = cast(str, runner.call_args.args[1])
        self.assertIn("Quote one or more complete sentences or lines in order from one source message only.", prompt)
        self.assertIn("If several messages contain relevant words, quote the newest message that sets the behavior.", prompt)

    def test_clear_requires_a_saved_reply_for_this_patch_and_each_test(self) -> None:
        args, key = self.changed_range()
        self.reply(CLEAR_REPLY)
        with mock.patch.object(astra_review, "run_review", return_value=0) as runner:
            code, output = self.cli("run", *args)
            self.assertEqual(code, 0, output)
            self.assertEqual(self.cli("run", *args), (0, output))
            behavior_check.record_path(key).unlink()
            self.assertEqual(self.cli("run", *args), (0, output))
        runner.assert_called_once()
        prompt = cast(str, runner.call_args.args[1])
        self.assertIn("Run each shell command to completion in one tool call.", prompt)
        self.assertIn("`timeout --kill-after=1s 20s` and set `yield_time_ms` to 25000", prompt)
        self.assertIn("Never call `write_stdin`.", prompt)
        self.assertIn("rg --search-zip --files-with-matches --hidden --no-ignore", prompt)
        self.assertIn("Parse only those files for matching user turns.", prompt)
        self.assertIn("Find Nate's newest words that set each affected behavior.", prompt)
        self.assertIn("saved question answer or feedback.", prompt)
        self.assertIn('Use "specified" when you find words to assess', prompt)
        self.assertIn('Use "against" only when the change removes or changes behavior Nate explicitly asked for.', prompt)
        self.assertIn('A refinement of a term Nate did not define, such as "history", does not warrant "against".', prompt)
        self.assertNotIn('Use "against" when a replacement', prompt)
        for verdict in ("follows", "different", "unclear"):
            self.assertIn(f'Use "{verdict}" when', prompt)
        self.assertIn('In "reason", write one plain line that explains the verdict.', prompt)
        self.assertEqual(behavior_check.read_record(key), behavior_check.Clear(self.folder / "completed-reply.txt"))
        self.assertEqual(behavior_check.record_path(key).with_suffix(".run").read_text().strip(), str(self.folder))
        self.assertFalse(list(behavior_check.record_path(key).parent.glob("*.part-*.run")))
        self.assertIn("move now", (self.folder / "tests.json").read_text())
        self.assertIn("+    assert 'wait first'", (self.folder / "code.diff").read_text())
        self.assertFalse(list(Path(self.environment["SHOWRUNNER_STATE_DIR"]).glob("*/questions/*")))

        (self.folder / "review-instructions").unlink()
        self.assertEqual(self.cli("check", *args), (0, ""))
        saved = self.folder / "completed-reply.txt"
        refusal = (1, f"{key}: the saved approval has no valid proof.\n")
        foreign = self.write(self.root / "another-reply.txt", CLEAR_REPLY)
        behavior_check.write_record(key, behavior_check.Clear(foreign))
        self.assertIn("no valid proof", self.cli("check", *args)[1])
        self.assertEqual(self.cli("status", "--key", key), refusal)
        behavior_check.write_record(key, behavior_check.Clear(saved))
        _ = self.write(self.folder / "review-key", "different patch")
        self.assertIn("no valid proof", self.cli("check", *args)[1])
        _ = self.write(self.folder / "review-key", key)
        _ = self.write(saved, "[]")
        self.assertIn("no valid proof", self.cli("check", *args)[1])
        self.assertEqual(self.cli("status", "--key", key), refusal)
        _ = self.write(saved, "invalid JSON")
        self.assertEqual(self.cli("status", "--key", key), refusal)
        saved.unlink()
        self.assertIn("no valid proof", self.cli("check", *args)[1])
        self.assertEqual(self.cli("status", "--key", key), refusal)

    def test_evidence_reads_newest_transcripts_until_the_byte_limit(self) -> None:
        args, _ = self.changed_range()
        change = behavior_check.GitRange(self.repo, args[3], args[5])
        tests = behavior_check.changed_tests(change)
        assert isinstance(tests, behavior_check.ChangedTests)
        part = behavior_review.ReviewPart(tests.tests, "", b"")
        _ = self.write(self.root / "config/production.conf", "# whole: 1..\nreview_part_bytes=512\n")
        old = self.write(self.home / ".claude/projects/a.jsonl", "")
        new = self.write(self.home / ".claude/projects/z.jsonl", "")
        os.utime(old, (1, 1))
        words = nate_turns.NateWords("move " + "é" * 512, datetime.now(timezone.utc))
        with (mock.patch.object(transcripts, "config_dirs", return_value=[self.home / ".claude"]),
              mock.patch.object(behavior_request, "source_words", return_value=[words]) as read):
            _ = behavior_review.prepare_review_evidence(change, part, self.folder, part.instructions)
        read.assert_called_once_with(new.resolve())
        evidence = (self.folder / "user-transcripts.txt").read_bytes()
        self.assertIn(str(new).encode(), evidence)
        self.assertIn(len(evidence), (511, 512))
        self.assertIn("move", evidence.decode())

    def test_review_skips_a_transcript_that_disappears_before_sorting(self) -> None:
        args, _ = self.changed_range()
        change = behavior_check.GitRange(self.repo, args[3], args[5])
        tests = behavior_check.changed_tests(change)
        assert isinstance(tests, behavior_check.ChangedTests)
        part = behavior_review.ReviewPart(tests.tests, "", b"")
        saved = self.transcript(self.typed_turn("Move at once."))
        missing = saved.with_name("missing.jsonl")
        with mock.patch.object(transcripts, "distinct_files", return_value=[missing, saved]):
            _ = behavior_review.prepare_review_evidence(change, part, self.folder, part.instructions)
        evidence = (self.folder / "user-transcripts.txt").read_text()
        self.assertIn("Move at once.", evidence)
        self.assertNotIn(str(missing), evidence)

    def split_range(self, shared_text: str) -> tuple[list[str], str]:
        config = self.root / "config"
        _ = self.write(config / "production.conf", "# whole: 1..\nreview_part_bytes=2400\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(config)})))
        first = f"def test_move():\n    assert 'old {'a' * 190}'\n\ndef test_stop():\n    assert 'old {'b' * 190}'\n"
        second = f"def test_start():\n    assert 'old {'c' * 310}'\n"
        _ = self.write(self.repo / "test_first.py", first)
        _ = self.write(self.repo / "test_second.py", second)
        _ = self.write(self.repo / "shared.py", "VALUE = 'old'\n")
        _ = self.git("add", ".")
        _ = self.git("commit", "-m", "Set the old behavior.")
        base = self.git("rev-parse", "HEAD").stdout.strip()
        _ = self.write(self.repo / "test_first.py", first.replace("old", "new"))
        _ = self.write(self.repo / "test_second.py", second.replace("old", "new"))
        _ = self.write(self.repo / "shared.py", shared_text)
        _ = self.git("add", ".")
        _ = self.git("commit", "-m", "Set the new behavior.")
        commit = self.git("rev-parse", "HEAD").stdout.strip()
        return self.review_range(base, commit)

    def part_tests(self, folder: Path) -> list[str]:
        rows = cast(list[dict[str, str]], json.loads((folder / "tests.json").read_text()))
        return [row["test"] for row in rows]

    def test_split_review_opens_a_fresh_job_for_each_part_and_waits_for_both(self) -> None:
        args, key = self.split_range("VALUE = 'new'\n")
        director = unit_membership("fixture-show", "fixture-unit")
        _ = write_registry(self.root / "config/models.conf")
        _ = self.write(self.home / ".local/state/accounts/accounts.json", '{"workers":"codex1"}')
        opened: list[Path] = []
        ready = Barrier(2, timeout=5)

        def part_folder() -> Path:
            _ = ready.wait()
            return Path(mkdtemp(dir=self.root))

        def start(folder: Path, caller: staff.StaffRow) -> astra_work.DocumentJob:
            job = astra_work.read_document_job(folder)
            self.assertEqual(caller.id, director.id)
            self.assertIn(str(folder / "tests.json"), [item.path for item in job.brief.documents])
            opened.append(folder)
            return job

        with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": director.current_session}),
              mock.patch.object(role_map, "is_role_map_host", return_value=True),
              mock.patch.object(astra_review, "review_attempt_folder", side_effect=part_folder),
              mock.patch.object(document_job, "start_document_job", side_effect=start)):
            code, output = self.cli("run", *args)

        self.assertNotIn("another operation holds this row", output)
        self.assertEqual(code, 1, output)
        self.assertNotIn("The reviewer exited", output)
        self.assertEqual(len(opened), 2, output)
        self.assertNotEqual(opened[0], opened[1])
        record = behavior_check.record_path(key)
        parts = [behavior_review.part_pointer(record, number) for number in (1, 2)]
        self.assertCountEqual(opened, [behavior_review.review_folder(pointer) for pointer in parts])
        for folder in opened:
            self.assertIn(f"The land waits for the independent review in {folder}.", output)
            self.assertFalse((folder / "completed-reply.txt").exists())
        self.assertIs(behavior_check.read_record(key), behavior_check.NoReview.MISSING)

    def test_split_review_reopens_only_the_part_whose_open_failed(self) -> None:
        args, key = self.split_range("VALUE = 'new'\n")
        attempts: dict[str, list[Path]] = {}

        def review_part(reply: Path, _prompt: str, _log: Path, **_options: object) -> int:
            folder = reply.parent
            test_file = self.part_tests(folder)[0].split("::", 1)[0]
            part_attempts = attempts.setdefault(test_file, [])
            part_attempts.append(folder)
            if test_file == "test_second.py" and len(part_attempts) == 1:
                return 2
            self.pass_status("active", folder)
            return worker.DispatchSubmission.SUBMITTED

        with (mock.patch.object(astra_review, "review_attempt_folder", side_effect=lambda: Path(mkdtemp(dir=self.root))),
              mock.patch.object(astra_review, "run_review", side_effect=review_part)):
            code, output = self.cli("run", *args)
            self.assertEqual(code, 1, output)
            first_folder, = attempts["test_first.py"]
            failed_folder, = attempts["test_second.py"]
            self.assertIn(f"The reviewer exited with status 2. See {failed_folder / 'codex.log'}.", output)
            self.assertIn(f"The land waits for the independent review in {first_folder}.", output)

            code, output = self.cli("run", *args)
            self.assertEqual(code, 1, output)
            self.assertNotIn("The reviewer exited", output)
            self.assertEqual(attempts["test_first.py"], [first_folder])
            previous, reopened = attempts["test_second.py"]
            self.assertEqual(previous, failed_folder)
            self.assertNotEqual(reopened, failed_folder)
            self.assertIn(f"The land waits for the independent review in {first_folder}.", output)
            self.assertIn(f"The land waits for the independent review in {reopened}.", output)
            path = behavior_check.record_path(key)
            self.assertEqual(path.with_suffix(".part-1.run").read_text().strip(), str(first_folder))
            self.assertEqual(path.with_suffix(".part-2.run").read_text().strip(), str(reopened))

    def test_split_review_retries_only_the_part_with_a_blocker(self) -> None:
        args, key = self.split_range("VALUE = 'new'\n")
        attempts: dict[str, list[Path]] = {}
        first_attempt = True
        concurrent = Barrier(2, timeout=5)

        def review_part(reply: Path, _log: Path, target: str, _cwd: Path, _lock: file_lock.ExclusiveLock) -> int:
            self.assertEqual(target, "consultation-pane")
            tests = self.part_tests(reply.parent)
            test_file = tests[0].split("::", 1)[0]
            attempts.setdefault(test_file, []).append(reply.parent)
            if first_attempt:
                _ = concurrent.wait()
                if test_file == "test_second.py":
                    _ = self.write(reply, "I could not read the diff.\nA second line.\nDONE fixture-pass\n")
                    return 0
            _ = self.write(reply, json.dumps([{"test": test, "finding": "none"} for test in tests]))
            return 0

        with (mock.patch.object(astra_review, "review_attempt_folder", side_effect=lambda: Path(mkdtemp(dir=self.root))),
              mock.patch.object(staff, "runtime_id", return_value=""),
              mock.patch.object(astra_review, "_managed_review", side_effect=review_part)):
            code, output = self.cli("run", *args)
            self.assertEqual(code, 1, output)
            self.assertIn("The reviewer could not complete part 2: I could not read the diff.\n", output)
            self.assertNotIn("A second line.", output)
            path = behavior_check.record_path(key)
            first_pointer = path.with_suffix(".part-1.run")
            second_pointer = path.with_suffix(".part-2.run")
            first_folder = attempts["test_first.py"][0]
            self.assertEqual(first_pointer.read_text().strip(), str(first_folder))
            self.assertFalse(second_pointer.exists())
            self.assertIs(behavior_check.read_record(key), behavior_check.NoReview.MISSING)
            first_attempt = False
            self.assertEqual(self.cli("run", *args), (0, f"{key} clear\n"))

        self.assertEqual(attempts["test_first.py"], [first_folder])
        self.assertEqual(len(attempts["test_second.py"]), 2)
        second_folder = attempts["test_second.py"][1]
        self.assertEqual(second_pointer.read_text().strip(), str(second_folder))
        self.assertEqual(self.part_tests(first_folder), ["test_first.py::test_move", "test_first.py::test_stop"])
        self.assertEqual(self.part_tests(second_folder), ["test_second.py::test_start"])
        for test_file, folder, other in (("test_first.py", first_folder, "test_second.py"),
                                         ("test_second.py", second_folder, "test_first.py")):
            diff = folder / "code.diff"
            self.assertLessEqual(diff.stat().st_size + (folder / "tests.json").stat().st_size, 2400)
            self.assertIn(test_file, diff.read_text())
            self.assertIn("shared.py", diff.read_text())
            self.assertNotIn(other, diff.read_text())
        self.assertEqual(self.cli("check", *args), (0, ""))
        self.assertEqual(self.cli("status", "--key", key), (0, f"{key} clear\n"))
        saved = first_folder / "completed-reply.txt"
        _ = self.write(saved, saved.read_text() + "\n")
        self.assertIn("no valid proof", self.cli("check", *args)[1])
        self.assertEqual(self.cli("status", "--key", key)[0], 1)

    def test_split_review_indexes_a_large_shared_diff(self) -> None:
        args, key = self.split_range(f"VALUE = '{'new' * 1500}'\n")

        def review_part(reply: Path, prompt: str, _log: Path, **_options: object) -> int:
            self.assertIn("Read the diffs for the listed tests and the files those tests exercise.", prompt)
            folder = reply.parent
            index = folder / "diffs" / "index.json"
            paths = cast(dict[str, str], json.loads(index.read_text()))
            shared, = (name for name, path in paths.items() if path == "shared.py")
            self.assertGreater((index.parent / shared).stat().st_size, 2400)
            self.assertFalse((folder / "code.diff").exists())
            _ = self.write(reply, json.dumps([{"test": test, "finding": "none"} for test in self.part_tests(folder)]))
            return 0

        with (mock.patch.object(astra_review, "review_attempt_folder", side_effect=lambda: Path(mkdtemp(dir=self.root))),
              mock.patch.object(astra_review, "run_review", side_effect=review_part) as runner):
            self.assertEqual(self.cli("run", *args), (0, f"{key} clear\n"))
        runner.assert_called()
        self.assertEqual(self.cli("check", *args), (0, ""))

    def test_verified_requests_clear_the_range_and_list_each_quote(self) -> None:
        args, key = self.two_changed_tests()
        move_quote = MOVE_REQUEST
        store, item = self.new_list_record()
        move_source = store.path(item)
        fields, body = store.read(item)
        question = question_record.Question("Q1", "2026-11-23T07:00:00Z", "When should the move start?",
                                           question_record.Answer(move_quote, "2026-11-24T10:00:00Z"))
        fields["questions"] = json.dumps([question_record.stored(question)])
        event = {"time": "2026-11-24T10:00:01+00:00", "source": "nate", "action": "Answered", "question_id": "Q1"}
        store.write(item, fields, body.rstrip() + "\n- " + json.dumps(event) + "\n")
        refresh_quote = 'Refresh "now" when an item opens.'
        refresh_source = self.transcript(self.typed_turn(f"Use the current title. {refresh_quote} Keep the item open."))
        compressed = compressed_copy(refresh_source)
        self.reply(json.dumps([self.requested(move_source, move_quote),
                               self.requested(refresh_source, refresh_quote, "test_refresh")]))
        output = (f"{key} clear\ntest_fixture.py::test_move\n"
                  f"Nate's request (2026-11-24, {move_source}): {move_quote}\n"
                  f"test_fixture.py::test_refresh\nNate's request (2026-11-25, {refresh_source}): {refresh_quote}\n")

        with (mock.patch.object(astra_review, "run_review", return_value=0) as runner,
              mock.patch.object(update_registration, "ask") as ask):
            self.assertEqual(self.cli("run", *args), (0, output))
            self.assertEqual(self.cli("run", *args), (0, output))
            self.assertEqual(self.cli("status", "--key", key), (0, output))
        runner.assert_called_once()
        ask.assert_not_called()
        self.assertEqual(behavior_check.read_record(key), behavior_check.Clear(self.folder / "completed-reply.txt"))
        self.assertEqual(self.cli("check", *args), (0, ""))
        store.write(item, fields, body.rstrip() + "\n- " + json.dumps({**event, "source": "producer"}) + "\n")
        self.assertIn("no valid proof", self.cli("check", *args)[1])
        store.write(item, fields, body.rstrip() + "\n- " + json.dumps(event) + "\n")
        compressed.unlink()
        self.assertIn("no valid proof", self.cli("check", *args)[1])
        self.assertEqual(self.cli("status", "--key", key), (1, f"{key}: the saved approval has no valid proof.\n"))

    def test_transcript_words_ignore_the_config_override(self) -> None:
        words = "Keep the current title."
        row = json.dumps(self.typed_turn(words)) + "\n"
        relative = Path("projects/fixture/conversation.jsonl")
        override = self.root / "other-config"
        outside = self.write(override / relative, row)
        account = self.write(self.home / ".claude2" / relative, row)
        for turn in nate_turns.typed_turn(self.typed_turn(words)):
            prompt_ledger.append(account.stem, turn.text, turn.time)

        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(override)}):
            self.assertEqual([turn.text for turn in behavior_request.transcript_words(account)], [words])
            self.assertEqual(list(behavior_request.transcript_words(outside)), [])

    def test_transcript_requests_match_complete_words_from_human_turns(self) -> None:
        queued_words = "Yes on the waiting and validating as items piece"
        queued = {**self.typed_turn(queued_words), "promptSource": "queued"}
        sentences = "read the roles on the mac.  show the unassigned count. check the next item."
        lines = "move @ 1% default - plus the % can be changed\nmove based on all models (default)"
        for case, turn, quote, expected in (
            ("queued human", queued, queued_words, behavior_review.NateRequest),
            ("queued peer", {**queued, "origin": {"kind": "peer"}}, queued_words, behavior_review.NateSpecified),
            ("typed during a turn", self.queued_prompt(queued_words), queued_words, behavior_review.NateRequest),
            ("lowercase after a period", self.typed_turn(sentences), "show the unassigned count.", behavior_review.NateRequest),
            ("lowercase after a question", self.typed_turn("is this clear? keep the row. next item."),
             "keep the row.", behavior_review.NateRequest),
            ("sentence fragment", self.typed_turn("do not approve"), "approve", behavior_review.NateSpecified),
            ("trailing space", self.typed_turn("okay - fine"), "okay - fine ", behavior_review.NateRequest),
            ("consecutive lines", self.typed_turn(f"move now\n{lines}\ncheck the item"),
             lines.replace("\n", "\n\n  "), behavior_review.NateRequest),
            ("consecutive sentences", self.typed_turn(sentences),
             "read the roles on the mac. show the unassigned count.", behavior_review.NateRequest),
            ("partial last sentence", self.typed_turn(sentences),
             "show the unassigned count. check the next", behavior_review.NateSpecified),
        ):
            with self.subTest(case=case):
                finding = self.verify_requested(self.transcript(turn, absorbed_row()), quote)
                self.assertIsInstance(finding, expected)

        pasted = ('Show the first row.\n<pasted_content id="first">\nHide the first row.\n</pasted_content>\n'
                  + 'Keep the middle row.\n<pasted_content id="second">\nHide the last row.\n</pasted_content id="second">\n'
                  + 'Show the last row.')
        turn = {**self.typed_turn(pasted), "pastedContents": {"first": "Hide the first row.", "second": "Hide the last row."}}
        source = self.recorded_transcript(turn, pasted)
        for quote, expected in (
            ("Show the first row.", behavior_review.NateRequest),
            ("Keep the middle row.", behavior_review.NateRequest),
            ("Show the last row.", behavior_review.NateRequest),
            ("Hide the first row.", behavior_review.NateSpecified),
            ("Hide the last row.", behavior_review.NateSpecified),
        ):
            with self.subTest(quote=quote):
                self.assertIsInstance(self.verify_requested(source, quote), expected)

    def test_queued_human_command_verifies_a_quote_and_uses_attachment_time(self) -> None:
        prompts: tuple[str | list[dict[str, object]], ...] = (MOVE_REQUEST, [{"type": "text", "text": MOVE_REQUEST}])
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                finding = self.verify_requested(self.transcript(self.queued_turn(prompt), absorbed_row()), MOVE_REQUEST)
                self.assertIsInstance(finding, behavior_review.NateRequest)
                assert isinstance(finding, behavior_review.NateRequest)
                self.assertEqual(finding.day, date(2026, 11, 27))

    def test_typed_turn_with_an_image_verifies_the_text_quote(self) -> None:
        content = [{"type": "text", "text": MOVE_REQUEST},
                   {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}}]
        turn = {**self.typed_turn(MOVE_REQUEST), "message": {"role": "user", "content": content}}
        self.assertIsInstance(self.verify_requested(self.transcript(turn), MOVE_REQUEST), behavior_review.NateRequest)

    def test_queued_command_with_an_image_verifies_the_text_quote(self) -> None:
        queued = self.queued_turn([
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}},
            {"type": "text", "text": MOVE_REQUEST},
        ])
        self.assertIsInstance(self.verify_requested(self.transcript(queued, absorbed_row()), MOVE_REQUEST),
                              behavior_review.NateRequest)

    def test_queued_peer_command_does_not_verify(self) -> None:
        turn = self.queued_turn(MOVE_REQUEST, origin={"kind": "peer", "from": "fixture-peer"})
        self.assertIsInstance(self.verify_requested(self.transcript(turn, absorbed_row()), MOVE_REQUEST),
                              behavior_review.NateSpecified)

    def test_queued_meta_or_sidechain_command_does_not_verify(self) -> None:
        queued = self.queued_turn(MOVE_REQUEST)
        for turn in ({**queued, "isMeta": True}, {**queued, "isSidechain": True},
                     self.queued_turn(MOVE_REQUEST, isMeta=True)):
            with self.subTest(turn=turn):
                finding = self.verify_requested(self.transcript(turn, absorbed_row()), MOVE_REQUEST)
                self.assertIsInstance(finding, behavior_review.NateSpecified)

    def test_queued_synthetic_command_does_not_verify(self) -> None:
        turn = {**self.queued_turn(MOVE_REQUEST), "isSynthetic": True}
        self.assertIsInstance(self.verify_requested(self.transcript(turn, absorbed_row()), MOVE_REQUEST),
                              behavior_review.NateSpecified)

    def test_queued_compact_summary_command_does_not_verify(self) -> None:
        turn = self.queued_turn(MOVE_REQUEST, isCompactSummary=True)
        self.assertIsInstance(self.verify_requested(self.transcript(turn, absorbed_row()), MOVE_REQUEST),
                              behavior_review.NateSpecified)

    def test_queued_command_with_bad_time_does_not_hide_a_later_quote(self) -> None:
        invalid = self.queued_turn(MOVE_REQUEST, timestamp="invalid", source_uuid="fixture-invalid")
        valid_quote = "Keep the item open."
        source = self.transcript(invalid, absorbed_row("fixture-invalid"), self.queued_turn(valid_quote), absorbed_row())
        self.assertIsInstance(self.verify_requested(source, MOVE_REQUEST), behavior_review.NateSpecified)
        self.assertIsInstance(self.verify_requested(source, valid_quote), behavior_review.NateRequest)

    def test_queued_command_requires_exact_provenance_text_and_time(self) -> None:
        for case, turn in (
            ("unknown attachment", self.queued_turn(MOVE_REQUEST, type="note")),
            ("extra origin field", self.queued_turn(MOVE_REQUEST, origin={"kind": "human", "extra": True})),
            ("numeric human turn", self.queued_turn(MOVE_REQUEST, humanTurn=1)),
            ("non-prompt mode", self.queued_turn(MOVE_REQUEST, commandMode="task-notification")),
            ("extra text field", self.queued_turn([{"type": "text", "text": MOVE_REQUEST, "extra": True}])),
            ("malformed image", self.queued_turn([
                {"type": "text", "text": MOVE_REQUEST}, {"type": "image", "source": "invalid"},
            ])),
            ("naive time", self.queued_turn(MOVE_REQUEST, timestamp="2026-11-27T17:47:57")),
            ("invalid time", self.queued_turn(MOVE_REQUEST, timestamp="invalid")),
            ("paste", self.queued_turn(f"<pasted_content>\n{MOVE_REQUEST}\n</pasted_content>")),
            ("generated tag", self.queued_turn(f'<system-reminder source="script">\n{MOVE_REQUEST}\n</system-reminder>')),
            ("generated prefix", self.queued_turn(f"Another Claude session sent a message.\n{MOVE_REQUEST}")),
        ):
            with self.subTest(case=case):
                finding = self.verify_requested(self.transcript(turn, absorbed_row()), MOVE_REQUEST)
                self.assertIsInstance(finding, behavior_review.NateSpecified)

    def test_typed_turn_with_a_tool_result_or_malformed_image_does_not_verify(self) -> None:
        invalid_parts: tuple[dict[str, object], ...] = (
            {"type": "tool_result", "tool_use_id": "fixture-tool", "content": "Fixture tool result."},
            {"type": "image", "source": "invalid"},
            {"type": "image", "source": {}, "text": "extra"},
        )
        for part in invalid_parts:
            with self.subTest(part=part):
                content = [{"type": "text", "text": MOVE_REQUEST}, part]
                turn = {**self.typed_turn(MOVE_REQUEST), "message": {"role": "user", "content": content}}
                finding = self.verify_requested(self.transcript(turn), MOVE_REQUEST)
                self.assertIsInstance(finding, behavior_review.NateSpecified)

    def test_only_sent_list_tell_feedback_from_nate_verifies(self) -> None:
        store, item = self.new_list_record()
        fields, body = store.read(item)
        path = store.path(item)
        sent = "2026-11-23T23:05:31.462624+00:00"
        quote = "i want white space between config sections"
        for source, action, state, expected in (
            ("nate via List", "tell", "sent", behavior_review.NateRequest),
            ("nate via Studio", "tell", "sent", behavior_review.NateRequest),
            ("producer", "tell", "sent", behavior_review.NateSpecified),
            ("nate via List", "tell", "pending", behavior_review.NateSpecified),
            ("nate via List", "read", "sent", behavior_review.NateSpecified),
        ):
            with self.subTest(source=source, action=action, state=state):
                event = {"time": sent, "source": source,
                         "feedback": {"request": "fixture", "action": action, "words": quote, "state": state}}
                store.write(item, fields, body.rstrip() + "\n- " + json.dumps(event) + "\n")
                finding = self.verify_requested(path, quote)
                self.assertIsInstance(finding, expected)
                if isinstance(finding, behavior_review.NateRequest):
                    self.assertEqual(finding.day.isoformat(), "2026-11-23")

    def test_unverified_sources_cannot_prove_a_request(self) -> None:
        quote = MOVE_REQUEST
        notes = self.write(self.root / "decision.md", quote)
        _ = self.git("commit", "--allow-empty", "-m", quote)
        commit_message = self.repo / ".git/COMMIT_EDITMSG"
        typed = self.typed_turn(quote)
        pasted = f"<pasted_content>\n{quote}\n</pasted_content>"
        generated = f"{quote}\n<system-reminder>Script output.</system-reminder>"
        prefixed = f"Another Claude session sent a message.\n{quote}"
        recorded = {"paste": pasted, "paste metadata": pasted,
                    "generated tag with typed words": generated, "generated prefix with typed words": prefixed}
        for case, source in (
            ("notes", notes), ("commit", commit_message), ("missing", self.root / "missing.md"),
            ("external JSONL", self.write(self.root / "fake.jsonl", json.dumps(typed))),
        ):
            with self.subTest(case=case):
                self.assertIsInstance(self.verify_requested(source, quote), behavior_review.NateSpecified)
        for case, turn in (
            ("assistant", {**typed, "type": "assistant"}),
            ("tool", {**typed, "message": {"role": "user", "content": [{"type": "tool_result", "content": quote}]}}),
            ("reminder", self.typed_turn(f'<system-reminder source="script">{quote}</system-reminder>')),
            ("postmaster", {**typed, "source": "postmaster"}),
            ("cross-session", {**typed, "origin": {"kind": "peer"}}),
            ("hook", {**typed, "promptSource": "system"}),
            ("forwarded", {**typed, "turnOrigin": "forwarded"}),
            ("paste", self.typed_turn(pasted)),
            ("paste metadata", {**typed, "pastedContents": {"1": quote}}),
            ("generated tag with typed words", self.typed_turn(generated)),
            ("generated prefix with typed words", self.typed_turn(prefixed)),
            ("missing provenance", {"type": "user", "timestamp": typed["timestamp"], "message": typed["message"]}),
            ("missing date", {**typed, "timestamp": ""}),
            ("missing quote", self.typed_turn("The move starts at once.")),
            ("sentence fragment", self.typed_turn("Do not move at once.")),
            ("abbreviation", self.typed_turn("Use no such instruction, e.g. Move at once.")),
            ("attachment peer", {**self.queued_prompt(quote, origin={"kind": "peer"}, humanTurn=None), "isMeta": True}),
            ("attachment peer with humanTurn", self.queued_prompt(quote, origin={"kind": "peer"})),
            ("attachment task result", self.queued_prompt(quote, origin={"kind": "task-notification"},
                                                          commandMode="task-notification")),
            ("attachment without humanTurn", self.queued_prompt(quote, humanTurn=None)),
            ("attachment humanTurn text", self.queued_prompt(quote, humanTurn="true")),
            ("attachment meta", {**self.queued_prompt(quote), "isMeta": True}),
            ("attachment sidechain", {**self.queued_prompt(quote), "isSidechain": True}),
            ("attachment command mode", self.queued_prompt(quote, commandMode="bash")),
            ("attachment extra field", self.queued_prompt(quote, sender="nate")),
            ("attachment other type", self.queued_prompt(quote, type="edited_text_file")),
            ("attachment paste", self.queued_prompt(f"<pasted_content>\n{quote}\n</pasted_content>")),
            ("attachment missing date", {**self.queued_prompt(quote), "timestamp": ""}),
            ("attachment prompt parts", self.queued_prompt(quote, prompt=[{"type": "text", "text": quote}])),
        ):
            with self.subTest(case=case):
                source = (self.recorded_transcript(turn, recorded[case]) if case in recorded
                          else self.transcript(turn, absorbed_row()))
                cited = {"sentence fragment": "move at once.", "abbreviation": "Move at once."}.get(case, quote)
                self.assertIsInstance(self.verify_requested(source, cited), behavior_review.NateSpecified)
                if case == "paste":
                    self.assertEqual(list(behavior_request.transcript_words(source)), [])

    def test_an_unverified_request_requires_a_question(self) -> None:
        args, key = self.changed_range()
        source = self.write(self.root / "decision.md", MOVE_REQUEST)
        self.reply(json.dumps([self.requested(source, MOVE_REQUEST)]))
        with (mock.patch.object(astra_review, "run_review", return_value=0),
              mock.patch.object(update_registration, "ask") as ask):
            code, output = self.cli("run", *args)
            self.assertEqual(code, 1, output)
            self.assertIn("test_fixture.py::test_move unclear The cited source did not verify the quote.\n", output)
            self.assertIn(f"Nate's words (2000-01-01, {source}): {MOVE_REQUEST}", output)
            self.assertIn("Nate was not asked.", output)
            ask.assert_not_called()
        self.assertEqual(behavior_check.read_record(key), behavior_check.NoReview.MISSING)
        self.assertEqual(self.cli("check", *args)[0], 1)
        _ = self.write(behavior_check.record_path(key), json.dumps({
            "state": "clear",
            "reply": str(self.folder / "completed-reply.txt"),
            "unverified_requests": ["test_fixture.py::test_move"],
        }))
        self.assertEqual(self.cli("status", "--key", key), (1, f"{key}: the saved approval has no valid proof.\n"))
        self.assertIn("no valid proof", self.cli("check", *args)[1])
        draft = self.question_file({**MOVE_QUESTION, "ask": "Allow a wait before an account move? (2000-01-01)"})

        def accept(_key: review.QuestionKey, text: str, *, console_kind: str) -> review.QuestionAccepted:
            self.assertEqual(console_kind, "question")
            return review.QuestionAccepted(text)

        with mock.patch.object(review, "review_question", side_effect=accept):
            code, output = self.cli("run", *args, "--production", self.producer.name, "--question", str(draft))
        self.assertEqual(code, 1, output)
        self.assertIn("The land waits", output)
        self.assertIsInstance(behavior_check.read_record(key), behavior_check.Waiting)

    def test_only_nates_answer_or_feedback_in_a_registered_question_verifies_a_request(self) -> None:
        args, key = self.changed_range()
        source = self.root / "configured-questions" / "question-fixture.md"
        moment = datetime.fromisoformat("2026-11-26T10:00:00-08:00")
        answer = review_events.ReviewLog(moment, "producer", f"Answer: {MOVE_REQUEST}")
        feedback_quote = "Wait for the current build to finish."
        feedback = review_events.ReviewLog(moment, "producer", f"feedback sent: {feedback_quote}")
        question = update_registration.QuestionRecord(source, self.producer.id, self.producer.id, {
            "since": "2026-11-25T09:00", "text": "When should the move start?",
            "question": "Should the move wait?", "asked_by": self.producer.id,
            "review_log": review_events.encode((answer, feedback)),
        }, "closed")
        update_registration.write_question_record(question, assign_id=True)
        self.assertIsInstance(self.verify_requested(source, MOVE_REQUEST), behavior_review.NateSpecified)
        self.assertIsInstance(self.verify_requested(source, feedback_quote), behavior_review.NateSpecified)
        question.item["review_log"] = review_events.encode((replace(answer, who="nate"), replace(feedback, who="nate")))
        update_registration.write_question_record(question)
        self.assertIsInstance(self.verify_requested(source, MOVE_REQUEST), behavior_review.NateRequest)
        copy = self.write(self.root / "question-copy.md", source.read_text())
        self.assertIsInstance(self.verify_requested(copy, feedback_quote), behavior_review.NateSpecified)
        self.reply(json.dumps([self.requested(source, feedback_quote)]))
        with mock.patch.object(astra_review, "run_review", return_value=0):
            output = f"{key} clear\ntest_fixture.py::test_move\nNate's request (2026-11-26, {source}): {feedback_quote}\n"
            self.assertEqual(self.cli("run", *args), (0, output))
        self.assertEqual(self.cli("check", *args), (0, ""))

    def test_mixed_findings_need_a_question_only_for_specified_behavior(self) -> None:
        args, key = self.two_changed_tests()
        refresh_quote = "Refresh at once when an item opens."
        source = self.transcript(self.typed_turn(f"{MOVE_QUOTE}\n{refresh_quote}"))
        self.reply(json.dumps([
            {"test": "test_fixture.py::test_move", "finding": "specified", "quote": MOVE_QUOTE,
             "source": str(source), "date": "2026-11-23", "change": "The move waits for the running step.",
             "verdict": "against", "reason": MOVE_REASON},
            {"test": "test_fixture.py::test_refresh", "finding": "requested", "quote": refresh_quote,
             "source": str(source), "date": "2026-11-25", "change": "An open item refreshes at once."},
        ]))
        draft = self.question_file(MOVE_QUESTION)

        def accept(_key: review.QuestionKey, question: str, *, console_kind: str) -> review.QuestionAccepted:
            self.assertEqual(console_kind, "question")
            return review.QuestionAccepted(question)

        with (mock.patch.object(astra_review, "run_review", return_value=0) as runner,
              mock.patch.object(review, "review_question", side_effect=accept) as text_check):
            code, output = self.cli("run", *args)
            self.assertEqual(code, 1)
            self.assertIn("test_fixture.py::test_move", output)
            self.assertIn(MOVE_QUOTE, output)
            self.assertNotIn("test_fixture.py::test_refresh", output)
            self.assertNotIn(refresh_quote, output)
            code, output = self.cli("run", *args, "--production", self.producer.name, "--question", str(draft))
            self.assertEqual(code, 1)
            self.assertIn("The land waits", output)
        runner.assert_called_once()
        text_check.assert_called_once()
        self.assertIsInstance(behavior_check.read_record(key), behavior_check.Waiting)
        records = update_registration.question_records_for_owner(self.producer.id, strict=True)
        self.assertEqual([record.item.get("parts") for record in records], [MOVE_QUESTION])

    def test_a_submitted_review_is_collected_without_starting_another_worker(self) -> None:
        args, key = self.changed_range()
        text = '[{"test":"test_fixture.py::test_move","finding":"none"}]\nDONE fixture-pass\n'
        with mock.patch.object(astra_review, "run_review", return_value=worker.DispatchSubmission.SUBMITTED) as runner:
            code, output = self.cli("run", *args)
            self.assertEqual(code, 1, output)
            self.assertEqual(behavior_check.read_record(key), behavior_check.NoReview.MISSING)
            self.pass_status("active")
            self.assertIn("waits for the independent review", self.cli("run", *args)[1])
            self.pass_status("completed")
            with mock.patch.object(progress_history, "read_completed_reply",
                                   return_value=progress_history.ValidatedDispatchReply(text)):
                code, output = self.cli("run", *args)
        runner.assert_called_once()
        self.assertEqual(code, 0, output)
        self.assertEqual(behavior_check.read_record(key), behavior_check.Clear(self.folder / "completed-reply.txt"))

    def test_behavior_review_collects_the_saved_explicit_astra_job(self) -> None:
        args, key = self.changed_range()
        transcript = self.transcript(self.typed_turn("Move at once."))
        _ = self.write(self.home / ".claude/docs/decision_criteria.md", "Retain the saved decisions.\n")
        caller = replace(self.producer, kind="test_producer", name=f"i1716-{uuid4().hex[:8]}-producer")
        membership = staff.StaffSnapshot((caller, self.keeper))
        profile = astra_work.JobProfile("codex", "gpt-6-astra", "xhigh", "", "codex1")
        starts: list[Path] = []

        def start(folder: Path, parent: staff.StaffRow) -> astra_work.DocumentJob:
            self.assertEqual(parent, caller)
            job = astra_work.read_document_job(folder)
            self.assertEqual(job.profile, profile)
            starts.append(folder)
            if len(starts) > 1:
                launch = astra_work.JobLaunchUnproved("natedev", datetime.now(timezone.utc).isoformat(),
                                                     "fixture-herdr", str(folder / "native"))
                job = replace(job, launch=launch)
                astra_work.write_document_job(folder, job)
            return job

        with (mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p0"}),
              mock.patch.object(transcripts, "config_dirs", return_value=[self.home / ".claude"]),
              mock.patch.object(staff, "runtime_id", return_value=caller.current_session),
              mock.patch.object(staff, "snapshot", return_value=membership),
              mock.patch.object(staff, "authority_snapshot", return_value=membership),
              mock.patch.object(document_job, "document_job_profile", return_value=profile) as selected,
              mock.patch.object(document_job, "explicit_astra_review_settings",
                                return_value=(profile.family, profile.model, profile.effort, profile.service_tier)),
              mock.patch.object(document_job, "start_document_job", side_effect=start)):
            code, output = self.cli("run", *args)
            self.assertEqual(code, 1, output)
            self.assertIn("waits for the independent review", output)
            self.assertIsInstance(behavior_review.recover_reply(self.folder), behavior_review.ReviewNeedsDispatch)
            self.assertIn("waits for the independent review", self.cli("run", *args)[1])
            self.assertIn("waits for the independent review", self.cli("run", *args)[1])
            job = astra_work.read_document_job(self.folder)
            self.assertEqual((job.brief.caller, job.brief.role), (caller.id, "reviewer"))
            self.assertEqual(job.brief.plan_paths, ())
            tests = self.folder / "tests.json"
            self.assertIn(str(tests), job.brief.prompt)
            self.assertIn("test_fixture.py::test_move", tests.read_text())
            commit_messages = self.folder / "commit-messages.txt"
            decisions = self.folder / "decision-records.txt"
            turns = self.folder / "user-transcripts.txt"
            self.assertIn("Change move timing.", commit_messages.read_text())
            self.assertIn("Retain the saved decisions.", decisions.read_text())
            self.assertIn("Move at once.", turns.read_text())
            self.assertIn(str(transcript), turns.read_text())
            inputs = (tests, self.folder / "code.diff", commit_messages, decisions, turns)
            self.assertEqual({revision.path for revision in job.brief.documents}, {str(path) for path in inputs})
            for path in inputs:
                if path in (commit_messages, decisions, turns):
                    self.assertIn(str(path), job.brief.prompt)
                self.assertEqual(astra_work.document_job_tool_denial(self.folder, {
                    "tool_name": "Read", "cwd": str(self.repo), "tool_input": {"file_path": str(path)}}, "codex"), "")
            outside = self.folder / "unlisted.md"
            _ = outside.write_text("Private marker.\n")
            self.assertIn("Read only the job documents", astra_work.document_job_tool_denial(self.folder, {
                "tool_name": "Read", "cwd": str(self.repo), "tool_input": {"file_path": str(outside)}}, "codex"))
            reply = f"{CLEAR_REPLY}\nDONE {job.id}\n"
            astra_work.write_document_job(self.folder, replace(job, outcome=astra_work.DocumentJobOutcome(
                "completed", reply, f"document-job:{job.id}", accepted=True, cleaned=True)))
            code, output = self.cli("run", *args)
        selected.assert_called_once_with("reviewer", "", explicit_astra=True)
        self.assertEqual(starts, [self.folder, self.folder])
        self.assertEqual(code, 0, output)
        self.assertEqual(behavior_check.read_record(key), behavior_check.Clear(self.folder / "completed-reply.txt"))
        self.assertEqual((self.folder / "completed-reply.txt").read_text(), reply)

    def pass_status(self, status: str, folder: Path | None = None) -> None:
        folder = folder or self.folder
        if status == "active":
            running = process_start.process_start(os.getpid())
            assert isinstance(running, process_start.Started)
            _ = self.write(folder / "reviewer-process", f"{os.getpid()} {running.start}\n")
        record = {"status": status}
        _ = self.write(pass_record.state_path(folder), json.dumps({"pass": {"review": record}}))

    def test_a_dead_reviewer_or_reused_pid_allows_a_new_dispatch(self) -> None:
        args, key = self.changed_range()
        pointer = behavior_check.record_path(key).with_suffix(".run")
        prior = self.root / "prior-review"
        normal_folder = self.folder
        self.pass_status("active", prior)
        _ = self.write(prior / "reviewer-process", f"{os.getpid()} original-start\n")
        self.reply(CLEAR_REPLY)
        for observed in (process_start.Gone(), process_start.Zombie("original-start"),
                         process_start.Started("different-start")):
            with self.subTest(observed=type(observed).__name__):
                _ = self.write(pointer, f"{prior}\n")
                with (mock.patch.object(process_start, "process_start", return_value=observed) as process,
                      mock.patch.object(astra_review, "run_review", return_value=0) as runner):
                    self.assertEqual(self.cli("run", *args), (0, f"{key} clear\n"))
                process.assert_called_once_with(os.getpid())
                runner.assert_called_once()
                self.assertEqual(pointer.read_text().strip(), str(normal_folder))
                behavior_check.record_path(key).unlink()
                (normal_folder / "completed-reply.txt").unlink()

    def test_retries_replace_unstarted_failed_and_stale_review_attempts(self) -> None:
        args, key = self.changed_range()
        pointer = behavior_check.record_path(key).with_suffix(".run")
        for state in ("unstarted", "canceled", "refused", "missing instructions", "different instructions"):
            with self.subTest(state=state):
                prior = self.root / state
                prior.mkdir()
                _ = self.write(pointer, f"{prior}\n")
                if state in ("missing instructions", "different instructions"):
                    _ = self.write(prior / "completed-reply.txt", "[]")
                    _ = self.write(prior / "review-key", key)
                    if state == "different instructions":
                        _ = self.write(prior / "review-instructions", "0" * 64)
                elif state != "unstarted":
                    _ = self.write(pass_record.state_path(prior), json.dumps({"pass": {"review": {"status": state}}}))
                behavior_check.record_path(key).unlink(missing_ok=True)
                self.reply(CLEAR_REPLY)
                with mock.patch.object(astra_review, "run_review", return_value=0) as runner:
                    self.assertEqual(self.cli("run", *args), (0, f"{key} clear\n"))
                runner.assert_called_once()
                self.assertEqual(pointer.read_text().strip(), str(self.folder))
                (self.folder / "completed-reply.txt").unlink()

    def test_an_incomplete_reply_refuses_land_and_permits_a_new_review(self) -> None:
        args, key = self.changed_range()
        self.reply("[]")
        with mock.patch.object(astra_review, "run_review", return_value=0) as runner:
            code, output = self.cli("run", *args)
            self.assertEqual(code, 1, output)
            self.assertIn("missing findings", output)
            self.assertEqual(behavior_check.read_record(key), behavior_check.NoReview.MISSING)
            self.reply(json.dumps([{"test": "test_fixture.py::test_move", "finding": "specified", "quote": "Move at once.",
                                    "source": str(self.root / "decision.md"), "date": "2026-11-23",
                                    "verdict": "against", "reason": MOVE_REASON,
                                    "change": "The move now waits.\nAn extra line."}]))
            code, output = self.cli("run", *args)
            self.assertEqual(code, 1, output)
            self.assertIn("one line about the change", output)
            self.assertFalse(behavior_check.record_path(key).with_suffix(".run").exists())
            self.reply('[{"test":"test_fixture.py::test_move","finding":"none"}]')
            self.assertEqual(self.cli("run", *args), (0, f"{key} clear\n"))
        self.assertEqual(runner.call_count, 3)

    def filed_question(self, finding: Mapping[str, str] = MOVE_FINDING,
                       parts: update_registration.QuestionParts = MOVE_QUESTION,
                       ) -> tuple[list[str], str, behavior_check.Waiting, update_registration.QuestionRecord]:
        args, key = self.changed_range()
        self.specified_move_reply(finding)
        draft = self.question_file(parts)

        def accept(_key: review.QuestionKey, question: str, *, console_kind: str) -> review.QuestionAccepted:
            self.assertEqual(console_kind, "question")
            return review.QuestionAccepted(question)

        with (mock.patch.object(astra_review, "run_review", return_value=0) as runner,
              mock.patch.object(review, "review_question", side_effect=accept) as text_check):
            code, output = self.cli("run", *args, "--production", self.producer.name, "--question", str(draft))
            self.assertEqual(code, 1, output)
            self.assertIn("The land waits", output)
            waiting = behavior_check.read_record(key)
            assert isinstance(waiting, behavior_check.Waiting)
            draft.unlink()
            self.assertEqual(self.cli("run", *args), (1, output))
            # Recover a question filed before the command could save the landing record.
            behavior_check.record_path(key).unlink()
            self.assertEqual(self.cli("run", *args), (1, output))
        runner.assert_called_once()
        prompt = cast(str, runner.call_args.args[1])
        self.assertIn("write one plain line for the author about how the behavior changes", prompt)
        self.assertFalse((self.folder / "commit-messages.txt").exists())
        text_check.assert_called_once()
        self.assertEqual(behavior_check.read_record(key), waiting)
        records = update_registration.question_records_for_owner(self.producer.id, strict=True)
        self.assertEqual(len(records), 1)
        question = records[0]
        if not update_registration.list_question_path(question.path):
            answer_sources.file_saved_question(question, staff.snapshot())
        item, = the_list.records(self.keeper.id)
        origin = item.native_question
        assert isinstance(origin, list_records.NativeQuestionItem)
        self.assertEqual(origin.source_key, review_items.question_record_key(question))
        self.assertIs(item.state, list_records.ItemState.NEW)
        self.assertIn(list_records.ItemMark.NEEDS_ME, item.marks)
        self.assertEqual(question.item.get("parts"), parts)
        self.assertIn(finding["quote"], (self.folder / "completed-reply.txt").read_text())
        self.assertNotIn("scripts/direct/assign.py", question.item.get("question", ""))
        self.assertNotIn("test_move", question.item.get("question", ""))
        self.assertNotIn("test_fixture.py", question.item.get("question", ""))
        return args, key, waiting, question

    def specified_move_reply(self, finding: Mapping[str, str] = MOVE_FINDING) -> None:
        source = self.write(self.root / "decision.md", finding["quote"])
        self.reply(json.dumps([{**finding, "source": str(source)}]))

    def test_against_verdict_files_the_author_draft(self) -> None:
        source_change = {
            **MOVE_FINDING,
            "quote": "guided by history from model-study",
            "date": "2026-10-17",
            "change": "The last hour of use sets the wait.",
            "reason": "The change replaces the named source for the wait.",
        }
        source_question = update_registration.QuestionParts(
            ask="Use the last hour of use to set the wait before a move? (2026-10-17)",
            context="You said the wait uses history from model-study.",
            items=["The change uses the last hour of use."],
            choices=["Yes (the change goes in with the last hour of use)", "No (the change stays out)"],
            recommend="No, because the change replaces the source you named.",
        )
        for case, finding, parts in (
            ("move timing", MOVE_FINDING, MOVE_QUESTION),
            # Nate wrote these words at 09:12 PST on 2026-11-27.
            # "i never explicitly asked for what usage history means"
            # "i explicitly asked for the last hour to be what IS USED to calculate"
            ("wrong assessment example for a replaced named source", source_change, source_question),
        ):
            with self.subTest(case=case):
                folder = self.root / case
                folder.mkdir()
                with (mock.patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(folder / "state")}),
                      mock.patch.object(astra_review, "review_attempt_folder", return_value=folder),
                      mock.patch.object(self, "folder", folder)):
                    _ = self.filed_question(finding, parts)

    def test_unclear_verdict_files_the_author_draft(self) -> None:
        _ = self.filed_question({
            **MOVE_FINDING, "verdict": "unclear", "reason": "The words do not give a time for a move during a build.",
        })

    def assert_clear_verdict(self, finding: Mapping[str, str]) -> None:
        args, key = self.changed_range()
        self.specified_move_reply(finding)
        expected = f"{key} clear\n{finding['test']} {finding['verdict']} {finding['reason']}\n"
        with (mock.patch.object(astra_review, "run_review", return_value=0) as runner,
              mock.patch.object(update_registration, "ask") as ask):
            self.assertEqual(self.cli("run", *args, "--question", str(self.question_file(MOVE_QUESTION))), (0, expected))
            self.assertEqual(self.cli("run", *args), (0, expected))
            self.assertEqual(self.cli("status", "--key", key), (0, expected))
            self.assertEqual(self.cli("check", *args), (0, ""))
        runner.assert_called_once()
        ask.assert_not_called()
        self.assertEqual(behavior_check.read_record(key), behavior_check.Clear(self.folder / "completed-reply.txt"))
        self.assertEqual((self.folder / "completed-reply.txt").read_bytes(), (self.folder / "review.md").read_bytes())

    def test_follows_verdict_clears_and_stays_in_the_proof(self) -> None:
        self.assert_clear_verdict({
            **MOVE_FINDING, "verdict": "follows", "reason": "The restart still occurs after the move.",
        })

    def test_different_verdict_clears_and_stays_in_the_proof(self) -> None:
        self.assert_clear_verdict({
            **MOVE_FINDING, "verdict": "different", "reason": "The words describe restarts during an account move.",
        })

    def test_account_pace_refinement_clears_without_a_question(self) -> None:
        self.assert_clear_verdict({
            **MOVE_FINDING,
            "quote": (
                "i never explicitly asked for what usage history means - in fact i explicitly asked for the last hour "
                "to be what IS USED to calculate"
            ),
            "date": "2026-11-27",
            "change": "The last hour of use sets the wait.",
            "verdict": "follows",
            "reason": "The wait uses the last hour as Nate asked.",
        })

    def test_specified_findings_require_a_known_verdict_and_a_one_line_reason(self) -> None:
        row: dict[str, object] = {"test": "test_fixture.py::test_move", "finding": "specified", "quote": MOVE_QUOTE,
                                  "source": str(self.root / "decision.md"), "date": "2026-11-23",
                                  "change": "The move waits.", "verdict": "against", "reason": MOVE_REASON}
        cases = (("verdict", "missing", "verdict"), ("verdict", "other", "verdict"),
                 ("reason", "missing", "reason"), ("reason", 123, "reason"), ("reason", " ", "reason"),
                 ("reason", "One line.\nAnother line.", "reason"), ("reason", "One line.\n", "reason"))
        for field, value, message in cases:
            with self.subTest(field=field, value=value):
                malformed = row.copy()
                if value == "missing":
                    _ = malformed.pop(field)
                else:
                    malformed[field] = value
                with self.assertRaisesRegex(behavior_check.BehaviorCheckError, message):
                    _ = behavior_review.read_findings(json.dumps([malformed]))

    def test_a_finding_without_a_question_reports_its_words_and_unit(self) -> None:
        args, key = self.changed_range(phase_merge=True)
        self.specified_move_reply()
        with (mock.patch.object(astra_review, "run_review", return_value=0),
              mock.patch.object(update_registration, "ask") as ask):
            code, output = self.cli("run", *args)
        self.assertEqual(code, 1)
        self.assertIn(f"test_fixture.py::test_move against {MOVE_REASON}\n", output)
        self.assertIn(f"Nate's words (2026-11-23, {self.root / 'decision.md'}): {MOVE_QUOTE}", output)
        self.assertIn("Change: The move waits for the current step.\nAsk moves (phase 7)\n", output)
        self.assertIn("Nate was not asked. Write the question for nate in the question template as JSON, "
                      + "then run again with --question FILE.\n", output)
        ask.assert_not_called()
        self.assertEqual(behavior_check.read_record(key), behavior_check.NoReview.MISSING)

    def test_failed_history_lookup_keeps_the_finding_and_names_the_tip(self) -> None:
        path = "test_fixture.py"
        base = self.commit(path, "def test_move():\n    assert 'move now'\n")
        updated = "def test_move():\n    assert 'wait first'\n"
        _ = self.commit(path, updated + "\n" + updated, "Duplicate the test.")
        head = self.commit(path, updated, "Keep one test definition.")
        args = ["--repo", str(self.repo), "--base", base, "--commit", head]
        self.specified_move_reply()
        with mock.patch.object(astra_review, "run_review", return_value=0) as runner:
            code, output = self.cli("run", *args)
            self.assertEqual(code, 1)
            self.assertIn(f"{MOVE_QUOTE}\nChange: The move waits for the current step.\n"
                          + f"{head} Keep one test definition.\nNate was not asked.", output)
            with mock.patch.object(behavior_check, "describe_tip", side_effect=OSError("Cannot read the subject.")):
                code, output = self.cli("run", *args)
            self.assertEqual(code, 1)
            self.assertIn(f"{MOVE_QUOTE}\nChange: The move waits for the current step.\n"
                          + f"Ask the author of {head}\nNate was not asked.", output)
        runner.assert_called_once()

    def test_four_findings_preserve_the_authors_three_facts(self) -> None:
        parts: update_registration.QuestionParts = {
            **MOVE_QUESTION, "items": [*MOVE_QUESTION["items"], "The account is idle.", "The move uses the current account."],
        }
        draft = self.question_file(parts)
        evidence = [
            behavior_review.NateSpecified(f"test_fixture.py::test_move_{number}", MOVE_QUOTE, self.root / "decision.md",
                                          date(2026, 11, 23), "The move waits.", behavior_review.BehaviorVerdict.AGAINST,
                                          "The flow in scripts/direct/assign.py waits for the build.")
            for number in range(4)
        ]
        self.assertEqual(behavior_review.read_question(draft, evidence), parts)

    def test_a_question_requires_both_choice_starts_and_the_date(self) -> None:
        args, key = self.changed_range()
        self.specified_move_reply()
        yes, no = MOVE_QUESTION["choices"]
        choice_error = 'start one choice with "Yes (the change goes in" and one with "No (the change stays out".'
        cases: list[tuple[update_registration.QuestionParts, str]] = [
            ({**MOVE_QUESTION, "choices": ["Yes. Keep moving at once.", no]}, choice_error),
            ({**MOVE_QUESTION, "choices": [yes, "No (wait for the build)"]}, choice_error),
            ({**MOVE_QUESTION, "choices": ["Yes (the change goes inside)", no]}, choice_error),
            ({**MOVE_QUESTION, "choices": [yes, no, "Later"]}, choice_error),
            ({**MOVE_QUESTION, "ask": "Allow a wait before an account move?"}, "omit 2026-11-23"),
        ]
        with (mock.patch.object(astra_review, "run_review", return_value=0) as runner,
              mock.patch.object(update_registration, "ask") as ask):
            for parts, reason in cases:
                with self.subTest(reason=reason):
                    code, output = self.cli("run", *args, "--question", str(self.question_file(parts)))
                    self.assertEqual(code, 1)
                    self.assertIn(reason, output)
        runner.assert_called_once()
        ask.assert_not_called()
        self.assertEqual(behavior_check.read_record(key), behavior_check.NoReview.MISSING)

    def test_a_console_hold_reports_that_nate_was_not_asked_and_refuses_land(self) -> None:
        args, key = self.changed_range()
        self.specified_move_reply()
        draft = self.question_file(MOVE_QUESTION)
        hold = review.QuestionAwaitingFacts("draft", ("Explain the wait.",))
        with (mock.patch.object(astra_review, "run_review", return_value=0),
              mock.patch.object(review, "review_question", return_value=hold) as text_check):
            code, output = self.cli("run", *args, "--production", self.producer.name, "--question", str(draft))
        text_check.assert_called_once()
        self.assertEqual(code, 1)
        self.assertIn("question held for review", output)
        self.assertIn("Explain the wait.", output)
        self.assertIn(f"{args[-1]} Change move timing.\n", output)
        self.assertIn(f"Nate was not asked. Revise {draft} and run again.\n", output)
        self.assertEqual(update_registration.question_records_for_owner(self.producer.id, strict=True), [])
        self.assertEqual(behavior_check.read_record(key), behavior_check.NoReview.MISSING)
        self.assertEqual(self.cli("check", *args)[0], 1)

    @legacy_question_store()
    def test_review_choice_text_maps_to_yes_and_no(self) -> None:
        _, key, waiting, question = self.filed_question()
        update_registration.write_question_record(replace(question, status="closed"))
        parts = question.item.get("parts")
        assert parts is not None
        yes, no = parts["choices"]
        for words, approval in ((yes, behavior_check.Approval.YES), (no, behavior_check.Approval.NO)):
            with self.subTest(answer=words):
                update_registration.record_review_log(question, f"answer: {words}")
                saved = update_registration.numbered_question(question.owner, waiting.question_id, question.path.parent)
                assert saved is not None
                event = review_events.decode(saved.item.get("review_log", ""))[-1]
                behavior_check.write_record(key, waiting)
                self.assertEqual(self.cli("status", "--key", key)[0], 0 if approval is behavior_check.Approval.YES else 1)
                self.assertEqual(behavior_check.read_record(key),
                                 behavior_check.Answered(waiting.question_id, waiting.owner, approval, words, event.time))

    def test_status_collects_an_answer_when_only_review_saved_the_question(self) -> None:
        args, key, waiting, question = self.filed_question()
        behavior_check.record_path(key).unlink()
        self.assertEqual(self.cli("status", "--key", key), (1, f"The land waits for Nate's Yes or No on {waiting.question_id}.\n"))
        self.assertEqual(behavior_check.read_record(key), waiting)

        behavior_check.record_path(key).unlink()
        update_registration.write_question_record(replace(question, status="closed"))
        update_registration.record_review_log(question, "answer: Yes")
        self.assertEqual(self.cli("status", "--key", key), (0, f"{key} yes ({waiting.question_id})\n"))
        saved = behavior_check.read_record(key)
        assert isinstance(saved, behavior_check.Answered)
        self.assertEqual(saved.approval, behavior_check.Approval.YES)
        self.assertEqual(saved.question_id, waiting.question_id)
        self.assertEqual(self.cli("check", *args), (0, ""))

    def test_the_first_word_sets_the_verdict_and_other_answers_record_a_refusal(self) -> None:
        args, key, waiting, question = self.filed_question()
        update_registration.write_question_record(replace(question, status="closed"))
        words = "Yesterday was too soon.\nPlease explain."
        update_registration.record_review_log(question, f"answer: {words}")
        reason = f"Nate's answer to {waiting.question_id}, {words!r}, is not Yes or No."
        self.assertEqual(self.cli("run", *args), (1, reason + "\n"))
        self.assertEqual(self.cli("status", "--key", key), (1, reason + "\n"))
        saved = behavior_check.read_record(key)
        self.assertEqual(saved, behavior_check.InvalidAnswer(waiting.question_id, waiting.owner, reason))
        status, output = self.cli("check", *args)
        self.assertEqual(status, 1)
        self.assertIn(reason, output)

        for words, approval in (("  yEs  ", behavior_check.Approval.YES),
                                ("Yes, please.", behavior_check.Approval.YES),
                                ("  nO  ", behavior_check.Approval.NO),
                                ("NO… keep it.", behavior_check.Approval.NO)):
            with self.subTest(answer=words):
                update_registration.record_review_log(question, f"answer: {words}")
                code = 0 if approval is behavior_check.Approval.YES else 1
                self.assertEqual(self.cli("run", *args), (code, f"{key} {approval} ({waiting.question_id})\n"))
                status, output = self.cli("check", *args)
                self.assertEqual(status, code, output)
                if approval is behavior_check.Approval.NO:
                    self.assertIn("answered No", output)
                behavior_check.write_record(key, waiting)

    def test_questions_with_the_same_behavior_title_keep_distinct_request_keys(self) -> None:
        _, key, first, question = self.filed_question()
        title = question.item["text"]
        second_key = "e" * 64
        keys: list[review.QuestionKey] = []

        def accept(key: review.QuestionKey, text: str, *, console_kind: str) -> review.QuestionAccepted:
            self.assertEqual(console_kind, "question")
            keys.append(key)
            return review.QuestionAccepted(text)

        with mock.patch.object(review, "review_question", side_effect=accept):
            second = behavior_review.ask(second_key, MOVE_QUESTION, self.producer.name)
            self.assertEqual(behavior_review.ask(second_key, MOVE_QUESTION, self.producer.name), second)
        self.assertEqual(len(keys), 1)
        self.assertIn(second_key, keys[0].text)
        self.assertNotEqual(first.question_id, second.question_id)
        scope = update_registration.ProducerQuestions(self.producer)
        records = update_registration.native_question_records(scope, self.identities, strict=True)
        by_id = {record.item.get("review_id"): record for record in records}
        for identity, expected in ((first.question_id, key), (second.question_id, second_key)):
            self.assertNotIn("request_key", by_id[identity].item)
            proof = reply_proofs.read(reply_proofs.StaffQuestionIdentity(self.producer.id, identity))
            self.assertEqual(proof.request, expected)
        self.assertEqual(by_id[second.question_id].item["text"], title)
        self.assertTrue(all(record.status == "open" for record in records))


    @legacy_question_store()
    def test_move_restores_staff_question_retry_and_answer(self) -> None:
        _, key, waiting, question = self.filed_question()
        clean = question.path.read_text()
        identity = reply_proofs.StaffQuestionIdentity(question.owner, waiting.question_id)
        reply_proofs.path_for(identity).unlink()
        old = clean.replace("registration: {", "registration: {" + json.dumps({"request_key": key})[1:-1] + ", ", 1)
        _ = question.path.write_text(old)
        with self.assertRaisesRegex(behavior_check.BehaviorCheckError, "Cannot read the behavior question"):
            _ = behavior_review.question_answer(key, waiting.owner, waiting.question_id)
        preview = reply_proofs.ProofMoveRun(True, record_store.configured_review_vaults)
        self.assertEqual(update_registration.move_reply_proof(question.path, run=preview), 1)
        self.assertTrue(question.path.read_text() == old)
        self.assertFalse(reply_proofs.path_for(identity).exists())
        move = reply_proofs.ProofMoveRun(False, record_store.configured_review_vaults)
        self.assertEqual(update_registration.move_reply_proof(question.path, run=move), 1)
        self.assertEqual(update_registration.move_reply_proof(question.path, run=move), 0)
        self.assertFalse("request_key" in question.path.read_text())
        self.assertEqual(behavior_review.ask(key, MOVE_QUESTION, self.producer.name), waiting)
        self.assertEqual(behavior_review.question_answer(key, waiting.owner, waiting.question_id), waiting)

    def test_yes_requires_the_original_closed_question_and_the_users_yes(self) -> None:
        args, key, waiting, question = self.filed_question()
        forged = behavior_check.Answered(waiting.question_id, waiting.owner, behavior_check.Approval.YES,
                                         "Yes", datetime.now(timezone.utc))
        behavior_check.write_record(key, forged)
        self.assertIn("no valid proof", self.cli("check", *args)[1])
        update_registration.write_question_record(replace(question, status="closed"))
        update_registration.record_review_log(question, "answer: Yes", who="producer")
        self.assertIn("no valid proof", self.cli("check", *args)[1])
        update_registration.record_review_log(question, "answer: Yes")
        self.assertEqual(self.cli("check", *args), (0, ""))
        update_registration.record_review_log(question, "answer: No")
        self.assertIn("no valid proof", self.cli("check", *args)[1])
