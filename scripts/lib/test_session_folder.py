"""Test the session folder: its name, a live clash, the index link and its restore."""

import math
import os
import tempfile
import time
import unittest
from contextlib import ExitStack, redirect_stderr
from io import StringIO
from pathlib import Path
from typing import cast, override
from unittest.mock import patch
from uuid import UUID

from scripts.lib import file_lock, session_folder
from scripts.lib.session_folder import Member
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import session_records
from scripts.message.session_records import session_liveness
from scripts.production import staff


class SessionFolderTests(unittest.TestCase):
    root: Path = Path()
    former: Path = Path()
    member: Member | None = None
    live: frozenset[str] = frozenset()

    @override
    def setUp(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = base / "session"
        self.former = base / "former"
        environment = {session_folder.ROOT_ENV: str(self.root), session_folder.FORMER_ROOT_ENV: str(self.former)}
        _ = cast(object, self.enterContext(patch.dict(os.environ, environment)))
        for name in (session_folder.FOLDER_ENV, "TMPDIR"):
            _ = os.environ.pop(name, None)
        self.member = None
        self.live = frozenset()
        _ = cast(object, self.enterContext(patch.object(session_folder, "member_of", side_effect=self.member_of)))
        _ = cast(object, self.enterContext(patch.object(session_records, "session_liveness", side_effect=self.liveness)))

    def liveness(self, session_id: str, *, deadline: float = math.inf
                 ) -> session_records.LiveSessionProcess | session_records.SessionNotLive:
        del deadline
        return session_records.LiveSessionProcess(1) if session_id in self.live else session_records.SessionNotLive()

    def member_of(self, session_id: str) -> Member | None:
        del session_id
        return self.member

    def test_no_session_root_makes_nothing(self) -> None:
        self.assertIsNone(session_folder.session_root())
        self.assertIsNone(session_folder.session_folder("abc"))
        self.assertIsNone(session_folder.launch_folder(Member("m1", "verify"), "abc"))
        self.assertFalse(self.root.exists())

    def test_prepare_launch_selects_the_session_folder_or_keeps_the_environment(self) -> None:
        for case, expected in (("member", "verify"), ("saved", "previous"), ("cwd", "checkout"),
                               ("stale index", "checkout"),
                               ("same session", "prepared"), ("same member", "prepared"),
                               ("child", "checkout-2"), ("no root", ""), ("write fails", ""),
                               ("root locked", ""), ("parallel start", "checkout-2"),
                               ("expired claim", "checkout")):
            with self.subTest(case=case):
                root = self.root / case
                cwd = self.root / "checkout"
                environment = {session_folder.ROOT_ENV: str(root), "KEEP": "yes"}
                if case != "no root":
                    root.mkdir(parents=True)
                member = Member("m1", "verify") if case in ("member", "same member") else session_folder.FolderOwner.UNSTAFFED
                launch = session_folder.claude_launch(["--session-id", "next"])
                if case in ("saved", "same session", "same member"):
                    existing = root / expected
                    existing.mkdir()
                    record = (session_folder.FolderRecord(owner="m1", session_id="prior") if case == "same member"
                              else session_folder.FolderRecord(owner="next", session_id="next"))
                    session_folder.write_record(existing, record)
                    if case == "saved":
                        session_folder.link(root, launch.session_id, existing)
                    else:
                        environment.update(TMPDIR=str(existing), CLAUDE_SESSION_FOLDER=existing.name)
                if case == "write fails":
                    (root / session_folder.LOCK).mkdir()
                if case == "stale index":
                    stale = root / "previous"
                    stale.mkdir()
                    session_folder.write_record(stale, {"owner": "replacement", "session_id": "replacement"})
                    os.utime(stale / session_folder.RECORD, (0, 0))
                    session_folder.link(root, launch.session_id, stale)
                if case in ("child", "parallel start", "expired claim"):
                    first_launch = session_folder.claude_launch([])
                    first = session_folder.prepare_launch(first_launch, environment, cwd)
                    self.assertEqual(first["TMPDIR"], str(root / "checkout"))
                    launch = session_folder.claude_launch([])
                    if case == "child":
                        self.live = frozenset({first_launch.session_id})
                        environment = first
                diagnostic = StringIO()
                with ExitStack() as contexts:
                    _ = contexts.enter_context(redirect_stderr(diagnostic))
                    if case == "expired claim":
                        config = root / "config"
                        _ = write_config_fixture(config / "build_folders.conf", "session.claim_start_seconds=0\n")
                        _ = cast(object, contexts.enter_context(patch.dict(os.environ, {"CONF_DIR": str(config)})))
                    if case == "root locked":
                        self.assertIs(contexts.enter_context(file_lock.exclusive(root / session_folder.LOCK)),
                                      file_lock.LockResult.ACQUIRED)
                    prepared = session_folder.prepare_launch(launch, environment, cwd, member=member,
                                                             deadline=0.0 if case == "root locked" else float("inf"))
                if expected:
                    self.assertEqual(prepared, {**environment, "TMPDIR": str(root / expected),
                                                session_folder.FOLDER_ENV: expected})
                    self.assertEqual(session_folder.folder_for(root, launch.session_id), root / expected)
                    self.assertEqual(session_folder.read_record(root / expected),
                                     {"owner": member.id if isinstance(member, Member) else launch.session_id,
                                      "session_id": launch.session_id})
                    self.assertEqual(diagnostic.getvalue(), "")
                    if case == "stale index":
                        self.assertEqual(session_folder.read_record(root / "previous"),
                                         {"owner": "replacement", "session_id": "replacement"})
                else:
                    self.assertEqual(prepared, environment)
                    self.assertEqual(len(diagnostic.getvalue().splitlines()), 1)
                    if case == "root locked":
                        self.assertIn("timed out waiting for the session root lock", diagnostic.getvalue())

    def test_launch_stops_the_same_name_scan_at_the_preparation_deadline(self) -> None:
        self.root.mkdir()
        cwd = self.root / "checkout"
        cwd.mkdir()
        session_folder.write_record(cwd, {"owner": "older", "session_id": "older"})
        os.utime(cwd / session_folder.RECORD, (0, 0))
        registry = self.root / "registry"
        registry.mkdir()
        incomplete = registry / "unfinished.json"
        _ = incomplete.write_text("{")
        now = 0.0
        retries: list[float] = []
        read_text = Path.read_text

        def read(path: Path, *args: str, **kwargs: str) -> str:
            nonlocal now
            text = read_text(path, *args, **kwargs)
            if path == incomplete:
                now += 0.05
            return text

        def retry(seconds: float) -> None:
            nonlocal now
            retries.append(seconds)
            now += seconds

        environment = {"KEEP": "yes"}
        launch = session_folder.claude_launch(["--session-id", "new-id"])
        with (patch.dict(os.environ, {"NOTIFIER_SESSIONS_DIR": str(registry)}),
              patch.object(time, "monotonic", lambda: now), patch.object(time, "sleep", retry),
              patch.object(Path, "read_text", read), patch.object(session_records, "session_liveness", session_liveness),
              redirect_stderr(StringIO()) as diagnostic):
            self.assertEqual(session_folder.prepare_launch(launch, environment, cwd, deadline=0.05), environment)
        self.assertEqual(retries, [])
        self.assertEqual(diagnostic.getvalue(), "session folder: timed out selecting a session folder\n")
        self.assertEqual(session_folder.read_record(cwd), {"owner": "older", "session_id": "older"})

    def test_claude_launch_adds_an_id_only_for_a_new_conversation(self) -> None:
        for options in (["--", "--resume"], ["--resume", "source", "--fork-session"]):
            with self.subTest(options=options):
                launch = session_folder.claude_launch(options)
                self.assertEqual(UUID(launch.session_id).version, 4)
                self.assertEqual(launch.arguments, ["--session-id", launch.session_id, *options])
        for options in (["--resume", "existing"], ["--session-id=existing"], ["-r"], ["--continue"]):
            with self.subTest(options=options):
                launch = session_folder.claude_launch(options)
                self.assertEqual(launch.arguments, options)
                if options not in (["-r"], ["--continue"]):
                    self.assertEqual(launch.session_id, "existing")

    def test_a_member_keeps_its_folder_across_conversations(self) -> None:
        self.root.mkdir()
        self.member = Member("m1", "verify")
        first = session_folder.session_folder("first")
        second = session_folder.session_folder("second")
        self.assertEqual(first, self.root / "verify")
        self.assertEqual(second, first)
        assert second is not None
        self.assertEqual(session_folder.read_record(second), {"owner": "m1", "session_id": "second"})
        self.assertEqual(session_folder.folder_for(self.root, "first"), second)
        self.assertEqual(second.stat().st_mode & 0o777, 0o700)

    def test_a_name_gets_a_number_only_while_a_live_session_holds_it(self) -> None:
        self.root.mkdir()
        self.assertEqual(session_folder.launch_folder(Member("m1", "verify"), "a"), self.root / "verify")
        self.live = frozenset({"a"})
        self.assertEqual(session_folder.launch_folder(Member("m2", "verify"), "b"), self.root / "verify-2")
        self.live = frozenset({"a", "b"})
        self.assertEqual(session_folder.launch_folder(Member("m3", "verify"), "c"), self.root / "verify-3")
        self.live = frozenset()
        self.assertEqual(session_folder.launch_folder(Member("m4", "verify"), "d"), self.root / "verify")
        self.assertEqual(session_folder.read_record(self.root / "verify"), {"owner": "m4", "session_id": "d"})

    def test_selector_and_launcher_choose_the_same_available_folder(self) -> None:
        self.root.mkdir()
        first = self.root / "verify"
        first.mkdir()
        record = session_folder.FolderRecord(owner="m1", session_id="live")
        session_folder.write_record(first, record)
        (self.root / "verify-2").symlink_to(first, target_is_directory=True)
        self.live = frozenset({"live"})
        before = sorted(self.root.iterdir())

        selected = session_folder.select_folder(self.root, "verify", "next")

        self.assertEqual(selected, self.root / "verify-3")
        self.assertEqual(sorted(self.root.iterdir()), before)
        self.assertEqual(session_folder.read_record(first), record)
        with patch.object(session_folder, "select_folder", wraps=session_folder.select_folder) as select:
            self.assertEqual(session_folder.launch_folder(Member("m2", "verify"), "next"), selected)
        select.assert_called_once_with(self.root, "verify", "next")

    def test_unknown_liveness_counts_as_live(self) -> None:
        self.root.mkdir()
        _ = session_folder.launch_folder(Member("m1", "verify"), "a")
        with patch.object(session_records, "session_liveness",
                          return_value=session_records.SessionLivenessUnknown("registry unreadable")):
            self.assertEqual(session_folder.launch_folder(Member("m2", "verify"), "b"), self.root / "verify-2")

    def test_a_session_without_staff_takes_its_working_folder_name(self) -> None:
        self.root.mkdir()
        self.assertEqual(session_folder.session_folder("abcdef123", "/home/x/worktrees/hana-fix"),
                         self.root / "hana-fix")
        self.assertEqual(session_folder.session_folder("fedcba987"), self.root / "session-fedcba")

    def test_a_worker_name_starts_with_its_unit_name(self) -> None:
        unit = staff.StaffRow(staff.StaffId("u1"), "unit", "demo", staff.StaffRoot(), current_session=staff.StaffId("s1"))
        rows = (unit,
                staff.StaffRow(staff.StaffId("w1"), "worker", "impl", staff.ReportsTo(unit.id),
                               current_session=staff.StaffId("s2")),
                staff.StaffRow(staff.StaffId("w2"), "worker", "demo-test", staff.ReportsTo(unit.id),
                               current_session=staff.StaffId("s3")))
        record = staff.StaffSnapshot(rows)
        self.assertEqual([session_folder.member_for(row, record).name for row in rows], ["demo", "demo-impl", "demo-test"])

    def test_an_unsafe_member_name_is_cleaned(self) -> None:
        self.assertEqual(session_folder.folder_name(Member("m1", "../a b"), "x"), "a-b")
        self.assertEqual(session_folder.folder_name(Member("m1", "///"), "abcdefgh"), "session-abcdef")

    def test_the_hook_adopts_the_folder_a_launcher_made(self) -> None:
        self.root.mkdir()
        launch = session_folder.claude_launch(["--continue"])
        prepared = session_folder.prepare_launch(launch, {}, self.root, member=Member("m1", "builds"))
        made = self.root / "builds"
        self.member = Member("other", "other")
        with patch.dict(os.environ, prepared):
            self.assertEqual(session_folder.session_folder("new-id", use=session_folder.FolderUse.SESSION_START), made)
        self.assertEqual(session_folder.read_record(made), {"owner": "m1", "session_id": "new-id"})
        self.assertFalse((self.root / "other").exists())

    def test_the_caller_folder_follows_the_codex_thread_then_the_claude_session(self) -> None:
        self.root.mkdir()
        self.member = Member("m1", "verify")
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": ""}):
            self.assertIsNone(session_folder.caller_folder())
            os.environ["CLAUDE_CODE_SESSION_ID"] = "claude-id"
            self.assertEqual(session_folder.caller_folder(), self.root / "verify")
            os.environ["CODEX_THREAD_ID"] = "codex-id"
            self.member = Member("m2", "demo-impl")
            self.assertEqual(session_folder.caller_folder(), self.root / "demo-impl")
        self.assertEqual(session_folder.folder_for(self.root, "codex-id"), self.root / "demo-impl")

    def test_restore_makes_a_removed_folder_again_under_its_linked_name(self) -> None:
        self.root.mkdir()
        self.member = Member("m1", "verify")
        folder = session_folder.session_folder("abc")
        assert folder is not None
        (folder / session_folder.RECORD).unlink()
        folder.rmdir()
        self.member = Member("m1", "renamed")
        session_folder.restore("abc")
        self.assertEqual(session_folder.folder_for(self.root, "abc"), self.root / "verify")
        self.assertEqual(session_folder.read_record(self.root / "verify"), {"owner": "m1", "session_id": "abc"})

    def test_restore_without_a_link_makes_the_former_folder(self) -> None:
        session_folder.restore("abc")
        self.assertTrue((self.former / "abc").is_dir())
        self.assertEqual((self.former / "abc").stat().st_mode & 0o777, 0o700)


if __name__ == "__main__":
    _ = unittest.main()
