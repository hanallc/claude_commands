"""Test shared reviews with private files and session registry results."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from threading import Barrier
from typing import cast, final, override
from unittest.mock import patch

from scripts.adhoc_review import shared_review
from scripts.copies.copies_test_support import copies_environment
from scripts.herdr import herdr
from scripts.lib import atomic_file, process_start, scratch
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.message import session_records, sessions
from scripts.production import refused_actions, staff


OWNER = "10000000-0000-4000-8000-000000000001"
CLONE = "10000000-0000-4000-8000-000000000002"
OTHER = "10000000-0000-4000-8000-000000000003"
PIDS = {OWNER: 123, CLONE: 124, OTHER: 125}


@final
class SharedReviewTests(unittest.TestCase):
    home: Path = Path()
    liveness: dict[str, shared_review.SessionLiveness] = {}
    processes: dict[int, process_start.ProcessStart] = {}

    @override
    def setUp(self) -> None:
        fixture = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="adhoc-review-tests-")))
        environment = copies_environment(fixture)
        with (patch.dict(os.environ, {**environment, "SESSION_TEMP_ROOT": str(fixture / "session"),
                                     "SESSION_FORMER_ROOT": str(fixture / "former"),
                                     "CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": ""}),
              patch.object(scratch, "maker", return_value="")):
            self.home = scratch.new("gate:adhoc-review-test", "review")
        self.liveness = {
            identity: sessions.LiveSessionProcess(pid, self.process_start(pid)) for identity, pid in PIDS.items()
        }
        self.processes = {pid: process_start.Started(self.process_start(pid)) for pid in PIDS.values()}
        named_owner = staff.StaffRow(staff.StaffId(OWNER), "showrunner", "bob", staff.StaffRoot(),
                                     current_session=staff.StaffId(OWNER))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "STALL_WATCH_STATE_DIR": str(self.home / "watch")})))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((named_owner,))))
        _ = self.enterContext(patch.object(staff, "refusal_handoff_paths", return_value=[]))
        _ = self.enterContext(patch.object(sessions, "read_registry", return_value=sessions.RegistryRead((), ())))
        _ = self.enterContext(patch.object(sessions, "session_liveness", side_effect=self.observe_registry))
        _ = self.enterContext(patch.object(process_start, "process_start", side_effect=self.observe_process))

    def process_start(self, pid: int) -> str:
        self.assertIn(pid, PIDS.values())
        return str(pid * 10)

    def observe_process(self, pid: int) -> process_start.ProcessStart:
        return self.processes[pid]

    def observe(self, session: str) -> shared_review.SessionLiveness:
        return self.liveness[session]

    def observe_registry(self, session: str, registry: sessions.RegistryRead) -> shared_review.SessionLiveness:
        self.assertEqual(registry, sessions.RegistryRead((), ()))
        return self.observe(session)

    def cli(self, actor: str, *args: str, expected: int = 0) -> str:
        with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": actor}),
              redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as error):
            self.assertEqual(shared_review.main(list(args)), expected, error.getvalue())
        return output.getvalue() if expected == 0 else error.getvalue()

    def start(self, *items: str, actor: str = OWNER) -> shared_review.ReviewHandle:
        path = self.home / "items.json"
        _ = path.write_text(json.dumps(items), encoding="utf-8")
        return cast(shared_review.ReviewHandle, json.loads(self.cli(actor, "start", "--source", "Fixture", "--items", str(path))))

    def copy_session(self, former: str, current: str, name: str = "bob", *, older: tuple[str, ...] = ()) -> staff.StaffId:
        identity = staff.StaffId("s12345678901")
        member = staff.StaffRow(identity, "showrunner", name, staff.StaffRoot(), current_session=staff.native_id(current))
        rows = tuple(row for row in staff.snapshot().rows if row.current_session != former)
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((*rows, member))))

        folder = self.home / "watch/refused-actions"
        folder.mkdir(parents=True, exist_ok=True)
        _ = (folder / f"{identity}.json").write_text(json.dumps({"sessions": [*older, former]}))
        self.processes[PIDS[former]] = process_start.Gone()
        return identity

    def legacy_document(self, review: shared_review.ReviewHandle) -> Path:
        path = Path(review["document"])
        line, body = path.read_text().split("\n", 1)
        data = cast(shared_review.ActiveReview, json.loads(
            line.removeprefix(shared_review.RECORD_PREFIX).removesuffix(shared_review.RECORD_SUFFIX)))
        _ = data.pop("owner", None)
        _ = path.write_text(shared_review.RECORD_PREFIX + json.dumps(data) + shared_review.RECORD_SUFFIX + "\n" + body)
        return path

    def test_newest_saved_review_wins_and_an_older_file_does_not_block_start(self) -> None:
        old = self.legacy_document(self.start("old", actor=CLONE))
        os.utime(old, (1, 1))
        original = old.read_bytes()
        recent = self.start("recent")
        _ = self.legacy_document(recent)
        identity = self.copy_session(OWNER, OTHER, older=(CLONE,))
        handle = (identity, recent["review"])
        self.assertEqual(json.loads(self.cli(OTHER, "claim", OWNER, recent["review"]))["text"], "recent")
        _ = self.cli(OTHER, "end", *handle)
        _ = self.cli(OTHER, "end", *handle, "--finish")
        fresh = self.start("fresh", actor=OTHER)
        os.utime(old, (2000000000, 2000000000))
        self.assertEqual(json.loads(self.cli(OTHER, "resume")), fresh)
        self.assertEqual(old.read_bytes(), original)

    def test_join_reads_only_the_named_owner_and_caller_histories(self) -> None:
        review = self.start("first")
        _ = self.legacy_document(review)
        identity = self.copy_session(OWNER, OTHER)
        caller = staff.StaffRow(staff.StaffId(CLONE), "showrunner", "alice", staff.StaffRoot(),
                                current_session=staff.native_id(CLONE))
        unrelated = staff.StaffRow(staff.StaffId("s00000000000"), "showrunner", "eve", staff.StaffRoot(),
                                   current_session=staff.native_id("10000000-0000-4000-8000-000000000004"))
        members = staff.StaffSnapshot((*staff.snapshot().rows, caller, unrelated))
        with (patch.object(staff, "snapshot", return_value=members),
              patch.object(refused_actions, "member_sessions", wraps=refused_actions.member_sessions) as reader):
            self.assertEqual(json.loads(self.cli(CLONE, "join", "bob"))["review"], review["review"])
            self.assertCountEqual([cast(staff.StaffRow, call.args[0]).id for call in reader.call_args_list],
                                  [identity, caller.id])

    def test_only_the_current_conversation_can_resume_when_the_first_id_is_the_staff_id(self) -> None:
        review = self.start("first")
        member = staff.StaffRow(staff.StaffId(OWNER), "showrunner", "bob", staff.StaffRoot(),
                                current_session=staff.native_id(OTHER))
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((member,))):
            self.assertEqual(self.cli(OWNER, "resume", expected=2).strip(),
                             "adhoc review: This conversation is no longer bob. Run `resume` in the current conversation of bob.")
            self.assertEqual(json.loads(self.cli(OTHER, "resume")), review)

    def codex_member(self) -> None:
        member = staff.StaffRow(staff.StaffId(CLONE), "showrunner", "codex", staff.StaffRoot(),
                                current_session=staff.StaffId(CLONE))
        _ = self.enterContext(patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((member,))))

    def test_a_codex_member_owns_or_joins_a_review(self) -> None:
        handle = (OWNER, self.start("first", "second")["review"])
        self.liveness[CLONE] = sessions.SessionNotLive()
        thread = {"CODEX_THREAD_ID": CLONE}
        self.codex_member()
        with (patch.dict(os.environ, thread),
              patch.object(herdr, "codex_conversations",
                           return_value=herdr.CodexConversations({CLONE: (PIDS[CLONE],)}, ()))):
            _ = self.cli("", "join", "bob")
            claimed = cast(shared_review.ClaimedItem, json.loads(self.cli("", "next", *handle)))
            self.assertEqual(claimed["text"], "first")
            _ = self.cli("", "record", *handle, "1", "Accept")
        self.assertIn("first → Accept", self.cli(OWNER, "show", *handle))
        with patch.dict(os.environ, thread):
            self.assertEqual(self.start("mine", actor="")["owner"], CLONE)

    def test_an_unknown_codex_lookup_does_not_confirm_or_stop_the_member(self) -> None:
        _ = self.start("first")
        self.liveness[CLONE] = sessions.SessionNotLive()
        self.codex_member()
        with (patch.dict(os.environ, {"CODEX_THREAD_ID": CLONE}),
              patch.object(herdr, "codex_conversations",
                           return_value=herdr.CodexConversations({}, ("fixture process is unknown",)))):
            self.assertIn("Cannot confirm your process.", self.cli("", "join", "bob", expected=2))
            self.assertIsInstance(shared_review.codex_liveness(CLONE), sessions.SessionLivenessUnknown)

    def test_owner_resumes_and_closes_the_review_after_a_copy(self) -> None:
        review = self.start("first")
        handle = (OWNER, review["review"])
        _ = self.cli(OWNER, "claim", *handle)
        _ = self.legacy_document(review)
        identity = self.copy_session(OWNER, OTHER)
        self.assertEqual(json.loads(self.cli(CLONE, "join", "bob"))["owner"], identity)
        resumed = cast(shared_review.ReviewHandle, json.loads(self.cli(OTHER, "resume")))
        self.assertEqual(resumed["owner"], identity)
        self.assertEqual(json.loads(self.cli(CLONE, "join", "bob")), resumed)
        _ = self.cli(OTHER, "decide", *handle, "1", "Accept")
        self.assertIn("first → Accept", self.cli(OTHER, "end", identity, review["review"]))
        _ = self.cli(OTHER, "end", *handle, "--finish")
        self.assertFalse(Path(resumed["document"]).exists())
        self.assertFalse(Path(review["document"]).exists())

    def test_participant_keeps_the_claim_when_the_copy_has_a_new_process(self) -> None:
        review = self.start("first")
        handle = (OWNER, review["review"])
        participant = staff.StaffRow(staff.StaffId("s12345678901"), "showrunner", "alice", staff.StaffRoot(),
                                     current_session=staff.native_id(CLONE))
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((*staff.snapshot().rows, participant))):
            _ = self.cli(CLONE, "join", "bob")
            _ = self.cli(CLONE, "next", *handle)
        _ = self.copy_session(CLONE, OTHER, "alice")
        self.assertEqual(json.loads(self.cli(OWNER, "claim", *handle))["state"], "busy")
        _ = self.cli(OTHER, "record", *handle, "1", "Accept")
        self.assertIn("first → Accept", self.cli(OWNER, "show", *handle))

    def test_copied_participant_records_a_decision_with_a_legacy_claim(self) -> None:
        review = self.start("first", "second")
        handle = (OWNER, review["review"])
        _ = self.cli(CLONE, "join", "bob")
        _ = self.cli(CLONE, "next", *handle, "--item", "2")
        _ = self.copy_session(CLONE, OTHER, "alice")
        _ = self.cli(OTHER, "record", *handle, "2", "Accept")
        self.assertIn("second → Accept", self.cli(OWNER, "show", *handle))

    def test_unregistered_owner_uses_the_native_session(self) -> None:
        with patch.object(staff, "snapshot", side_effect=staff.StaffAbsent("no record")):
            review = self.start("first")
            self.assertEqual(review["owner"], OWNER)
            self.assertEqual(json.loads(self.cli(OWNER, "resume")), review)
            self.assertIn("No open review", self.cli(CLONE, "resume", expected=2))

    def test_a_reassigned_session_cannot_take_the_previous_members_review(self) -> None:
        review = self.start("private")
        _ = self.copy_session(OWNER, OTHER)
        second = staff.StaffRow(staff.StaffId(CLONE), "showrunner", "alice", staff.StaffRoot(),
                                current_session=staff.native_id(OWNER))
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((*staff.snapshot().rows, second))):
            for args in (("resume",), ("show", OWNER, review["review"]), ("claim", OWNER, review["review"])):
                with self.subTest(command=args[0]):
                    self.assertIn("More than one staff member", self.cli(OWNER, *args, expected=2))

    def test_simultaneous_claims_take_different_items(self) -> None:
        review = self.start("first", "second")
        _ = self.cli(CLONE, "join", "bob")
        root = Path(review["document"]).parent
        ready = Barrier(2, timeout=TEST_HANG_GUARD_SECS)

        def claim(actor: str) -> shared_review.ClaimedItem | shared_review.NoAvailableItem:
            store = shared_review.ReviewStore(root, self.observe)
            _ = ready.wait()
            return store.claim(actor, review["owner"], review["review"], shared_review.NextItem())

        with ThreadPoolExecutor(max_workers=2) as executor:
            calls = [executor.submit(claim, actor) for actor in (OWNER, CLONE)]
            results = [call.result(timeout=TEST_HANG_GUARD_SECS) for call in calls]

        self.assertCountEqual([row["item"] for row in results if row["state"] == "claimed"], [1, 2])
        for actor, result in zip((OWNER, CLONE), results, strict=True):
            verb = "claim" if actor == OWNER else "next"
            self.assertEqual(json.loads(self.cli(actor, verb, OWNER, review["review"])), result)

    def test_join_by_staff_name_reads_both_sessions_decisions_from_one_document(self) -> None:
        review = self.start("First choice\nDetails", "Second choice")
        handle = (review["owner"], review["review"])
        self.assertEqual(json.loads(self.cli(CLONE, "join", "bob")), review)
        self.assertEqual(json.loads(self.cli(OWNER, "resume")), review)
        self.assertEqual(json.loads(self.cli(OWNER, "claim", *handle))["text"], "First choice\nDetails")
        self.assertEqual(json.loads(self.cli(CLONE, "next", *handle))["item"], 2)
        self.assertIn("current claim", self.cli(CLONE, "record", *handle, "1", "Wrong item", expected=2))
        _ = self.cli(CLONE, "record", *handle, "2", "Defer")
        _ = self.cli(OWNER, "decide", *handle, "1", "Accept", "--actions", "Pending: update the plan")
        document = self.cli(CLONE, "show", *handle)
        self.assertEqual(document, self.cli(OWNER, "show", *handle))
        self.assertIn("1. First choice → Accept\n   Pending: update the plan", document)
        self.assertIn("2. Second choice → Defer", document)
        self.assertTrue(Path(review["document"]).read_text().endswith(document))
        self.assertEqual(json.loads(self.cli(CLONE, "next", *handle)), {
            "state": "complete", "remaining": 0, "items": [
                {"item": 1, "text": "First choice\nDetails",
                 "decision": {"words": "Accept", "actions": "Pending: update the plan"}},
                {"item": 2, "text": "Second choice", "decision": {"words": "Defer", "actions": ""}},
            ],
        })

    def test_next_keeps_a_live_claim_missing_from_the_registry(self) -> None:
        review = self.start("first")
        handle = (review["owner"], review["review"])
        _ = self.cli(CLONE, "join", "bob")
        self.assertEqual(json.loads(self.cli(CLONE, "next", *handle))["item"], 1)
        busy = {"state": "busy", "remaining": 1, "items": [{"item": 1, "text": "first"}]}
        self.liveness[CLONE] = sessions.SessionLivenessUnknown("fixture registry is unreadable")
        self.assertEqual(json.loads(self.cli(OWNER, "claim", *handle)), busy)
        self.liveness[CLONE] = sessions.SessionNotLive()
        self.assertEqual(json.loads(self.cli(OWNER, "claim", *handle)), busy)
        self.processes[PIDS[CLONE]] = process_start.Gone()
        self.assertEqual(json.loads(self.cli(OWNER, "claim", *handle))["item"], 1)
        self.assertIn("current claim", self.cli(CLONE, "record", *handle, "1", "Late decision", expected=2))

    def test_reused_pid_releases_a_claim_without_reading_the_registry(self) -> None:
        review = self.start("first")
        handle = (review["owner"], review["review"])
        _ = self.cli(CLONE, "join", "bob")
        self.assertEqual(json.loads(self.cli(CLONE, "next", *handle))["item"], 1)
        pid = PIDS[CLONE]
        self.liveness[CLONE] = sessions.LiveSessionProcess(pid)
        with (patch.object(process_start, "process_start", return_value=process_start.Started("9999")) as start,
              patch.object(sessions, "read_registry", return_value=sessions.RegistryRead((), ())) as registry):
            self.assertEqual(json.loads(self.cli(OWNER, "claim", *handle))["item"], 1)
        start.assert_called_once_with(pid)
        registry.assert_not_called()

    def test_zombie_with_the_saved_start_releases_the_claim(self) -> None:
        review = self.start("first")
        handle = (review["owner"], review["review"])
        _ = self.cli(CLONE, "join", "bob")
        self.assertEqual(json.loads(self.cli(CLONE, "next", *handle))["item"], 1)
        pid = PIDS[CLONE]
        proc_entry = self.home / str(pid)
        proc_entry.mkdir()
        _ = (proc_entry / "stat").write_text(f"{pid} (clone) Z " + "0 " * 18 + self.process_start(pid))

        def read_process(pid: int) -> process_start.ProcessStart:
            return process_start.proc_table_start(pid, self.home)

        with patch.object(process_start, "process_start", side_effect=read_process):
            self.assertEqual(json.loads(self.cli(OWNER, "claim", *handle))["item"], 1)

    def test_leave_releases_the_item_and_owner_end_invalidates_the_review_handle(self) -> None:
        review = self.start("first")
        handle = (review["owner"], review["review"])
        _ = self.cli(CLONE, "join", "bob")
        self.assertEqual(json.loads(self.cli(CLONE, "next", *handle))["item"], 1)
        self.assertIn("Only the owner", self.cli(CLONE, "end", *handle, expected=2))
        _ = self.cli(CLONE, "leave", *handle)
        self.assertEqual(json.loads(self.cli(OWNER, "claim", *handle))["item"], 1)
        _ = self.cli(OWNER, "decide", *handle, "1", "Accept")
        self.assertIn("1. first → Accept", self.cli(OWNER, "end", *handle))
        self.assertIn("review has ended", self.cli(CLONE, "next", *handle, expected=2))
        self.assertIn("Only the owner", self.cli(CLONE, "end", *handle, "--finish", expected=2))
        self.assertTrue(Path(review["document"]).exists())
        _ = self.cli(OWNER, "end", *handle, "--finish")
        self.assertFalse(Path(review["document"]).exists())
        replacement = self.start("replacement")
        self.assertNotEqual(replacement["review"], review["review"])
        self.assertIn("review has ended", self.cli(CLONE, "next", *handle, expected=2))

    def test_revisit_releases_the_old_claim_and_keeps_the_decision_until_recorded(self) -> None:
        review = self.start("first")
        handle = (review["owner"], review["review"])
        _ = self.cli(OWNER, "claim", *handle)
        _ = self.cli(OWNER, "decide", *handle, "1", "Accept")
        _ = self.cli(CLONE, "join", "bob")
        _ = self.cli(CLONE, "add", *handle, "second")
        self.assertEqual(json.loads(self.cli(OWNER, "claim", *handle))["item"], 2)
        revisit = cast(shared_review.ClaimedItem, json.loads(self.cli(OWNER, "claim", *handle, "--item", "1")))
        self.assertEqual((revisit["item"], revisit["remaining"]), (1, 2))
        self.assertEqual(json.loads(self.cli(CLONE, "next", *handle))["item"], 2)
        self.assertIn("first → Accept", self.cli(CLONE, "show", *handle))
        _ = self.cli(OWNER, "decide", *handle, "1", "Defer")
        self.assertIn("first → Defer", self.cli(CLONE, "show", *handle))

    def test_joined_session_claims_records_and_leaves_while_the_owner_is_absent(self) -> None:
        review = self.start("first", "second", "third")
        handle = (review["owner"], review["review"])
        self.assertEqual(json.loads(self.cli(OWNER, "claim", *handle))["item"], 1)
        del self.liveness[OWNER]
        del self.processes[PIDS[OWNER]]
        _ = self.cli(CLONE, "join", "bob")
        self.assertEqual(json.loads(self.cli(CLONE, "next", *handle))["item"], 2)
        _ = self.cli(CLONE, "record", *handle, "2", "Accept")
        self.assertEqual(json.loads(self.cli(CLONE, "next", *handle))["item"], 3)
        _ = self.cli(CLONE, "leave", *handle)
        self.assertEqual(json.loads(self.cli(OWNER, "resume")), {**review, "remaining": 2})
        self.assertIn("2. second → Accept", self.cli(OWNER, "show", *handle))
        self.assertEqual(json.loads(self.cli(OWNER, "claim", *handle))["item"], 1)
        self.assertEqual(json.loads(self.cli(OWNER, "claim", *handle, "--item", "3"))["item"], 3)

    def test_joined_claim_checks_the_saved_start_when_the_registry_omits_it(self) -> None:
        review = self.start("first")
        handle = (review["owner"], review["review"])
        _ = self.cli(CLONE, "join", "bob")
        pid = PIDS[CLONE]
        self.liveness[CLONE] = sessions.LiveSessionProcess(pid)
        self.processes[pid] = process_start.Gone()
        self.assertIn("Cannot confirm your process", self.cli(CLONE, "next", *handle, expected=2))
        self.processes[pid] = process_start.Started(self.process_start(pid))
        self.assertEqual(json.loads(self.cli(CLONE, "next", *handle))["item"], 1)

    def test_owner_mirrors_a_solo_decision_in_a_separate_private_file(self) -> None:
        document = self.home / "decisions.md"
        _ = document.write_text("# Review\n", encoding="utf-8")
        with patch("sys.stdin", StringIO('["First choice"]')):
            review = cast(shared_review.ReviewHandle, json.loads(
                self.cli(OWNER, "start", "--source", "Fixture", "--items", "-")))
        shared = Path(review["document"])
        self.assertEqual(stat.S_IMODE(shared.stat().st_mode), 0o600)
        handle = (review["owner"], review["review"])
        self.assertIn("owner uses claim", self.cli(OWNER, "next", *handle, expected=2))
        self.assertEqual(json.loads(self.cli(OWNER, "claim", *handle))["item"], 1)
        _ = document.write_text("# Review\nFirst choice → Accept\n", encoding="utf-8")
        _ = self.cli(OWNER, "decide", *handle, "1", "Accept")
        self.assertIn("First choice → Accept", self.cli(OWNER, "end", *handle))
        _ = self.cli(OWNER, "end", *handle, "--finish")
        self.assertFalse(shared.exists())
        self.assertEqual(document.read_text(encoding="utf-8"), "# Review\nFirst choice → Accept\n")

    def test_split_preserves_other_claims_and_offers_subitems_in_order(self) -> None:
        review = self.start("A: combined", "B: independent", "C: later")
        handle = (review["owner"], review["review"])
        _ = self.cli(CLONE, "join", "bob")
        _ = self.cli(OWNER, "claim", *handle)
        self.assertEqual(json.loads(self.cli(CLONE, "next", *handle))["item"], 2)
        self.assertEqual(json.loads(self.cli(OWNER, "split", *handle, "1", "A.1: first", "A.2: second")),
                         {"remaining": 4})
        self.assertEqual(json.loads(self.cli(OWNER, "claim", *handle))["text"], "A.1: first")
        _ = self.cli(OWNER, "decide", *handle, "1", "Accept")
        self.assertEqual(json.loads(self.cli(OWNER, "claim", *handle))["text"], "A.2: second")
        self.assertEqual(json.loads(self.cli(CLONE, "next", *handle))["text"], "B: independent")

    def test_join_counts_a_live_revisit_and_omits_it_after_the_holder_exits(self) -> None:
        review = self.start("first")
        handle = (review["owner"], review["review"])
        _ = self.cli(OWNER, "claim", *handle)
        _ = self.cli(OWNER, "decide", *handle, "1", "Accept")
        _ = self.cli(CLONE, "join", "bob")
        self.assertEqual(json.loads(self.cli(CLONE, "next", *handle, "--item", "1"))["remaining"], 1)
        self.assertEqual(json.loads(self.cli(OTHER, "join", "bob"))["remaining"], 1)
        self.liveness[CLONE] = sessions.SessionNotLive()
        self.processes[PIDS[CLONE]] = process_start.Gone()
        self.assertEqual(json.loads(self.cli(OTHER, "join", "bob"))["remaining"], 0)
        self.assertIn("first → Accept", self.cli(OTHER, "show", *handle))

    def test_joined_skip_records_a_decision_and_releases_the_item(self) -> None:
        review = self.start("first", "second")
        handle = (review["owner"], review["review"])
        self.assertIn("Join this review", self.cli(CLONE, "next", *handle, expected=2))
        _ = self.cli(CLONE, "join", "bob")
        self.assertEqual(json.loads(self.cli(CLONE, "next", *handle))["item"], 1)
        self.assertEqual(json.loads(self.cli(CLONE, "record", *handle, "1", "Skipped")), {"remaining": 1})
        self.assertIn("first → Skipped", self.cli(OWNER, "show", *handle))
        self.assertEqual(json.loads(self.cli(CLONE, "next", *handle))["item"], 2)

    def test_added_item_follows_its_prerequisite(self) -> None:
        review = self.start("prerequisite", "later")
        handle = (review["owner"], review["review"])
        _ = self.cli(OWNER, "add", *handle, "new", "--after", "1")
        self.assertEqual(json.loads(self.cli(OWNER, "claim", *handle))["text"], "prerequisite")
        _ = self.cli(OWNER, "decide", *handle, "1", "Accept")
        self.assertEqual(json.loads(self.cli(OWNER, "claim", *handle))["text"], "new")

    def command_text(self) -> str:
        return (Path(__file__).resolve().parents[2] / "commands/adhoc_review.md").read_text(encoding="utf-8")

    def test_interrupted_end_preserves_final_decisions_until_the_owner_saves_them(self) -> None:
        review = self.start("First choice", "Second choice")
        handle = (review["owner"], review["review"])
        document = self.home / "decisions.md"
        _ = document.write_text("# Review\n")
        _ = self.cli(CLONE, "join", "bob")
        _ = self.cli(CLONE, "next", *handle)
        _ = self.cli(CLONE, "record", *handle, "1", "Accept")
        _ = self.cli(CLONE, "next", *handle)
        self.assertIn("save the final decisions", self.cli(OWNER, "end", *handle, "--finish", expected=2))
        self.assertIn("First choice → Accept", self.cli(OWNER, "end", *handle))
        self.assertEqual(document.read_text(), "# Review\n")
        self.liveness[OWNER] = sessions.SessionNotLive()
        self.processes[PIDS[OWNER]] = process_start.Gone()
        self.assertIn("review has ended", self.cli(CLONE, "record", *handle, "2", "Late", expected=2))
        self.assertTrue(json.loads(self.cli(OWNER, "resume"))["closing"])
        _ = document.write_text(self.cli(OWNER, "end", *handle))
        _ = self.cli(OWNER, "end", *handle, "--finish")
        self.assertIn("First choice → Accept", document.read_text())
        self.assertFalse(Path(review["document"]).exists())

    def test_failed_sharing_setup_leaves_the_solo_steps_available(self) -> None:
        text = self.command_text()
        self.assertIn("Enable sharing only after `start` returns the review IDs.", text)
        self.assertIn("If `start` fails, continue the solo review silently.", text)
        self.assertIn("Use shared commands only when sharing is active.", text)
        document = self.home / "decisions.md"
        _ = document.write_text("# Review\n")
        with (patch.object(atomic_file, "write_text_atomic", side_effect=PermissionError("write denied")),
              patch("sys.stdin", StringIO('["First choice"]'))):
            self.assertIn("write denied", self.cli(
                OWNER, "start", "--source", "Fixture", "--items", "-", expected=2))
        old_review = self.start("First choice")
        old_record = Path(old_review["document"])
        before = old_record.read_text()
        with patch("sys.stdin", StringIO('["First choice"]')):
            self.assertIn("already has a review record", self.cli(
                OWNER, "start", "--source", "Fixture", "--items", "-", expected=2))
        self.assertEqual(old_record.read_text(), before)
        self.assertEqual(document.read_text(), "# Review\n")

    def test_new_claim_rejects_a_pid_reused_after_registry_verification(self) -> None:
        registry = sessions.RegistryRead(tuple(
            sessions.RegistryObservation(sessions.SessionRecord(
                sessionId=identity, pid=pid, name="", messagingSocketPath="", updatedAt=1,
                tmux="", formerNames=[], procStart=self.process_start(pid)), {})
            for identity, pid in PIDS.items()), ())
        with (patch.object(sessions, "read_registry", return_value=registry),
              patch.object(sessions, "session_liveness", new=session_records.session_liveness),
              patch.object(session_records, "headless", return_value=False),
              patch.object(os, "kill"),
              patch.object(session_records, "process_start", side_effect=self.process_start)):
            review = self.start("First choice")
            _ = self.cli(CLONE, "join", "bob")
            self.processes[PIDS[CLONE]] = process_start.Started("9999")
            self.assertIn("Cannot confirm your process", self.cli(CLONE, "next", OWNER, review["review"], expected=2))
        record = Path(review["document"]).read_text().splitlines()[0]
        parsed = cast(shared_review.ActiveReview, json.loads(
            record.removeprefix(shared_review.RECORD_PREFIX).removesuffix(shared_review.RECORD_SUFFIX)))
        self.assertEqual(parsed["participants"][CLONE], {"pid": PIDS[CLONE], "started": self.process_start(PIDS[CLONE])})
        self.assertEqual(parsed["claims"], {})

    def test_owner_claim_returns_new_joined_tasks_in_shared_order(self) -> None:
        review = self.start("First choice", "Second choice")
        handle = (review["owner"], review["review"])
        _ = self.cli(CLONE, "join", "bob")
        _ = self.cli(CLONE, "next", *handle)
        _ = self.cli(CLONE, "split", *handle, "1", "First part", "Second part")
        _ = self.cli(CLONE, "record", *handle, "1", "Accept")
        _ = self.cli(CLONE, "add", *handle, "New choice", "--after", "3")
        claim = cast(shared_review.ClaimedItem, json.loads(self.cli(OWNER, "claim", *handle)))
        self.assertEqual(claim["item"], 3)
        self.assertEqual(claim.get("items"), [
            {"item": 1, "text": "First part", "decision": {"words": "Accept", "actions": ""}},
            {"item": 3, "text": "Second part"},
            {"item": 4, "text": "New choice"},
            {"item": 2, "text": "Second choice"},
        ])

    def test_join_reports_the_count_before_the_first_item_and_when_busy(self) -> None:
        review = self.start("First choice", "Second choice")
        handle = (review["owner"], review["review"])
        self.assertEqual(json.loads(self.cli(CLONE, "join", "bob"))["remaining"], 2)
        self.assertEqual(json.loads(self.cli(CLONE, "next", *handle))["remaining"], 2)
        self.assertEqual(json.loads(self.cli(CLONE, "record", *handle, "1", "Accept")), {"remaining": 1})
        _ = self.cli(OWNER, "claim", *handle)
        self.assertEqual(json.loads(self.cli(CLONE, "next", *handle)), {
            "state": "busy", "remaining": 1, "items": [
                {"item": 1, "text": "First choice", "decision": {"words": "Accept", "actions": ""}},
                {"item": 2, "text": "Second choice"},
            ],
        })
        flow = self.command_text().split("## Join a review\n", 1)[1].split("## Step 1", 1)[0]
        self.assertNotIn("`show OWNER REVIEW`", flow)
        contract = (
            "Apply `remaining` from `join` with the Step 3 status command.",
            "Run `next OWNER REVIEW` to claim an item.",
            "Apply `remaining` from `next` before you handle the result, including `busy` or `complete`.",
            "Read the decisions in the returned `items`.",
            "On `busy`,",
            "On `complete`,",
            "Set this session's count to zero with the Step 3 status command.",
        )
        positions = [flow.index(line) for line in contract]
        self.assertEqual(positions, sorted(positions))
