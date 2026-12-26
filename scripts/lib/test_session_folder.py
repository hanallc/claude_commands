"""Test the session folder: its name, a live clash, the index link and its restore."""

import json
import math
import os
import shutil
import tempfile
import subprocess
import sys
import threading
import unittest
from collections.abc import Generator, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stderr
from io import StringIO
from pathlib import Path
from typing import TextIO, cast, override
from unittest.mock import patch
from uuid import UUID

from scripts.lib import build_folders, file_lock, folder_publication, session_folder
from scripts.lib.session_folder import Member
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.message import session_records
from scripts.production import staff


class SessionFolderTests(unittest.TestCase):
    root: Path = Path()
    former: Path = Path()
    member: Member | None = None
    liveness: dict[str, session_records.LiveSessionProcess | session_records.SessionLivenessUnknown] = {}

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
        _ = cast(object, self.enterContext(patch.object(session_folder, "member_of", side_effect=self.member_of)))
        self.liveness = {}
        _ = cast(object, self.enterContext(patch.object(session_records, "session_liveness", side_effect=self.session_liveness)))

    def member_of(self, session_id: str) -> Member | None:
        del session_id
        return self.member

    def test_no_session_root_makes_nothing(self) -> None:
        self.assertIsNone(session_folder.session_root())
        self.assertIsNone(session_folder.session_folder("abc"))
        self.assertIsNone(session_folder.launch_folder(Member("m1", "verify"), "abc"))
        self.assertFalse(self.root.exists())

    def test_folder_publication_precedes_the_root_lock_and_last_index_write(self) -> None:
        self.root.mkdir()
        folder = self.root / "verify"
        names = build_folders.path_change_names((folder, self.root / session_folder.INDEX))
        self.assertEqual(len(names), 2)
        root_lock = session_folder.root_lock
        link = session_folder.link
        observed: list[str] = []

        def require_publication(event: str) -> None:
            for name in names:
                with self.assertRaises(build_folders.PublicationNameHeld), build_folders.hold_publication_names(
                        (name,), borrow=False):
                    self.fail(f"{name.path} was available")
            observed.append(event)

        @contextmanager
        def checked_lock(root: Path, *, deadline: float = math.inf) -> Generator[None]:
            require_publication("lock")
            with root_lock(root, deadline=deadline):
                yield

        def checked_link(root: Path, session: str, published: Path) -> None:
            require_publication("index")
            link(root, session, published)

        with (patch.object(session_folder, "root_lock", checked_lock),
              patch.object(session_folder, "link", checked_link)):
            self.assertEqual(session_folder.launch_folder(Member("owner", "verify"), "caller"), folder)
        self.assertEqual(observed, ["lock", "index"])
        with build_folders.hold_publication_names(names, borrow=False):
            self.assertEqual(session_folder.folder_for(self.root, "caller"), folder)

        shared = build_folders.path_change_names(tuple(self.root / name for name in (
            session_folder.HOLDS, session_folder.INDEX, session_folder.LOCK)))
        outer = build_folders.path_change_names((self.root / "source",))
        for borrowed in ((), shared):
            with (self.subTest(borrowed=borrowed), build_folders.hold_publication_names(outer, shared=borrowed),
                  session_folder.hold_folder_publication(self.root, (folder,))):
                with build_folders.hold_publication_names((), shared=shared, borrow=False):
                    require_publication("borrow")
                for name in shared:
                    with self.assertRaises(build_folders.PublicationNameHeld), build_folders.hold_publication_names(
                            (name,), borrow=False):
                        self.fail(f"{name.path} was available")

    def test_prepare_launch_selects_the_session_folder_or_keeps_the_environment(self) -> None:
        for case, expected in (("member", "verify"), ("saved", "previous"), ("cwd", "checkout"),
                               ("stale index", "checkout"), ("legacy member", "verify-2"),
                               ("same session", "prepared"), ("same member", "prepared"),
                               ("child", "checkout-2"), ("no root", ""), ("write fails", ""),
                               ("root locked", ""), ("parallel start", "checkout-2")):
            with self.subTest(case=case):
                self.liveness = {}
                root = self.root / case
                cwd = self.root / "checkout"
                environment = {session_folder.ROOT_ENV: str(root), "KEEP": "yes"}
                if case == "no root":
                    environment["TMPDIR"] = str(self.root / "caller-tmp")
                else:
                    root.mkdir(parents=True)
                member = (Member("m1", "verify") if case in ("member", "same member", "legacy member")
                          else session_folder.FolderOwner.UNSTAFFED)
                launch = session_folder.claude_launch(["--session-id", "next"])
                if case == "same member":
                    prior = session_folder.claude_launch(["--session-id", "prior"])
                    with session_folder.prepare_launch(prior, environment, cwd, member=Member("m1", expected)) as saved:
                        environment = saved.copy()
                    _ = (root / expected / session_folder.LEGACY_RECORD).write_text(
                        json.dumps({"owner": "old-owner", "session_id": "old-session"}), encoding="utf-8")
                if case in ("saved", "same session", "legacy member"):
                    if case == "legacy member":
                        existing = root / "verify"
                        record = session_folder.FolderRecord(owner="m1", session_id="prior")
                        self.liveness = {"prior": session_records.LiveSessionProcess(1)}
                    else:
                        existing = root / expected
                        record = session_folder.FolderRecord(owner="next", session_id="next")
                    existing.mkdir()
                    if case == "legacy member":
                        _ = (existing / session_folder.LEGACY_RECORD).write_text(json.dumps(record), encoding="utf-8")
                    else:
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
                    session_folder.link(root, launch.session_id, stale)
                diagnostic = StringIO()
                with ExitStack() as contexts:
                    _ = contexts.enter_context(redirect_stderr(diagnostic))
                    if case in ("child", "parallel start"):
                        first_launch = session_folder.claude_launch([])
                        first = contexts.enter_context(session_folder.prepare_launch(first_launch, environment, cwd))
                        self.assertEqual(first["TMPDIR"], str(session_folder.temp_folder(root / "checkout")))
                        launch = session_folder.claude_launch([])
                        if case == "child":
                            environment = first
                    if case == "root locked":
                        self.assertIs(contexts.enter_context(file_lock.exclusive(root / session_folder.LOCK)),
                                      file_lock.LockResult.ACQUIRED)
                    prepared = contexts.enter_context(session_folder.prepare_launch(
                        launch, environment, cwd, member=member,
                        deadline=0.0 if case == "root locked" else float("inf")))
                if expected:
                    self.assertEqual(prepared, {**environment, "TMPDIR": str(session_folder.temp_folder(root / expected)),
                                                session_folder.FOLDER_ENV: expected})
                    self.assertEqual(session_folder.folder_for(root, launch.session_id), root / expected)
                    self.assertEqual(session_folder.read_record(root / expected),
                                     {"owner": member.id if isinstance(member, Member) else launch.session_id,
                                      "session_id": launch.session_id})
                    self.assertEqual(diagnostic.getvalue(), "")
                    if case == "stale index":
                        self.assertEqual(session_folder.read_record(root / "previous"),
                                         {"owner": "replacement", "session_id": "replacement"})
                    if case == "legacy member":
                        self.assertEqual(session_folder.read_record(root / "verify"),
                                         {"owner": "m1", "session_id": "prior"})
                        self.assertFalse((root / session_folder.HOLDS / "verify.lock").exists())
                else:
                    self.assertEqual(prepared, environment)
                    self.assertEqual(prepared.pass_fds, ())
                    self.assertEqual(len(diagnostic.getvalue().splitlines()), 0 if case == "no root" else 1)
                    if case == "root locked":
                        self.assertIn("timed out waiting for the session root lock", diagnostic.getvalue())

    def test_a_helper_gets_a_private_folder_that_ends_with_its_call(self) -> None:
        self.root.mkdir()
        environment = {"KEEP": "yes", "TMPDIR": "/session/caller/unit/tmp", session_folder.FOLDER_ENV: "caller"}
        with patch.object(session_folder, "hold_folder_publication") as publication:
            with session_folder.helper_launch(environment) as first, session_folder.helper_launch(environment) as second:
                folder = Path(first["TMPDIR"])
                self.assertNotEqual(first["TMPDIR"], second["TMPDIR"])
                self.assertEqual(first, {"KEEP": "yes", "TMPDIR": str(folder), session_folder.HELPER_ENV: "1"})
                (folder / "claude-1000/started").mkdir(parents=True)
            publication.assert_not_called()
        self.assertFalse(folder.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_a_held_name_is_told_only_when_the_launch_fails(self) -> None:
        self.root.mkdir()
        held = folder_publication.PublicationNameHeld(folder_publication.PublicationKey(self.root, (session_folder.HOLDS,)))
        environment = {session_folder.ROOT_ENV: str(self.root), "KEEP": "yes"}
        launch = session_folder.claude_launch([])
        for cause, fails, told in ((held, False, ""), (held, True, f"session folder: {held}\n"),
                                   (OSError("no space"), False, "session folder: no space\n")):
            with (self.subTest(cause=cause, fails=fails), redirect_stderr(StringIO()) as errors,
                  patch.object(session_folder, "_lock_wait_seconds", return_value=0),
                  patch.object(session_folder, "hold_folder_publication", side_effect=cause) as publication):
                try:
                    with session_folder.prepare_launch(launch, environment, self.root) as prepared:
                        self.assertEqual(prepared, environment)
                        if fails:
                            raise FileNotFoundError("claude")
                except FileNotFoundError:
                    self.assertTrue(fails)
                publication.assert_called_once()
                self.assertEqual(errors.getvalue(), told)

    def test_launch_retries_when_cleanup_releases_the_holds_name(self) -> None:
        self.root.mkdir()
        names = folder_publication.path_change_names((self.root / session_folder.HOLDS,))
        self.assertTrue(names)
        refused = threading.Event()
        publish = session_folder.hold_folder_publication

        @contextmanager
        def observe(root: Path, folders: Iterable[Path], *, migrate: bool = False) -> Generator[None]:
            try:
                with publish(root, folders, migrate=migrate):
                    yield
            except folder_publication.PublicationNameHeld as error:
                self.assertEqual(error.key.components[-1], session_folder.HOLDS)
                refused.set()
                raise

        def start() -> str:
            with session_folder.prepare_launch(session_folder.claude_launch([]), {}, self.root / "checkout") as prepared:
                return prepared["TMPDIR"]

        with (patch.object(session_folder, "hold_folder_publication", new=observe),
              patch.object(session_folder, "_lock_wait_seconds", return_value=TEST_HANG_GUARD_SECS),
              ThreadPoolExecutor(max_workers=1) as pool):
            with folder_publication.hold_publication_names(names):
                result = pool.submit(start)
                self.assertTrue(refused.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(result.result(), str(session_folder.temp_folder(self.root / "checkout")))

    def test_a_worker_start_does_not_tell_a_held_name(self) -> None:
        self.root.mkdir()
        held = folder_publication.PublicationNameHeld(folder_publication.PublicationKey(self.root, (session_folder.HOLDS,)))
        for cause, told in ((held, ""), (OSError("no space"), "session folder: no space\n")):
            with (self.subTest(cause=cause), redirect_stderr(StringIO()) as errors,
                  patch.object(session_folder, "hold_folder_publication", side_effect=cause) as publication):
                session_folder.PendingWorkerFolder(self.root / "worker", "launch").publish("m1", "session")
                publication.assert_called_once()
                self.assertEqual(errors.getvalue(), told)

    def test_claude_holds_its_folder_across_exec_until_exit(self) -> None:
        self.root.mkdir()
        cwd = self.root / "checkout"
        setup = """import os, sys
from pathlib import Path
from scripts.lib import session_folder
with session_folder.prepare_launch(session_folder.claude_launch([]), dict(os.environ), Path(sys.argv[1])) as folder:
    os.execvpe(sys.executable, [sys.executable, "-u", "-c", sys.argv[2]], folder)
"""
        agent = 'import os, sys; print(os.environ["TMPDIR"]); _ = sys.stdin.readline()'
        launch = session_folder.claude_launch([])
        with subprocess.Popen([sys.executable, "-c", setup, str(cwd), agent],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
            assert child.stdout is not None and child.stdin is not None
            stdout = cast(TextIO, child.stdout)
            try:
                self.assertEqual(stdout.readline().strip(), str(session_folder.temp_folder(cwd)))
                with session_folder.prepare_launch(launch, dict(os.environ), cwd) as folder:
                    self.assertEqual(Path(folder["TMPDIR"]), session_folder.temp_folder(self.root / "checkout-2"))
            finally:
                child.stdin.close()
                self.assertEqual(child.wait(timeout=5), 0)
        with session_folder.prepare_launch(session_folder.claude_launch([]), dict(os.environ), cwd) as folder:
            self.assertEqual(Path(folder["TMPDIR"]), session_folder.temp_folder(cwd))

    def test_fifty_simultaneous_starts_keep_their_temp_folders(self) -> None:
        self.root.mkdir()
        sessions = [f"session-{index}" for index in range(50)]
        for name in sessions:
            folder = self.root / name
            folder.mkdir()
            session_folder.write_record(folder, {"owner": name, "session_id": name})
            with session_folder.ended_folder_hold(folder, create=True) as acquired:
                self.assertTrue(acquired)
        start = threading.Barrier(len(sessions), timeout=TEST_HANG_GUARD_SECS)

        def slow_registry(*, deadline: float) -> session_records.RegistryRead:
            del deadline
            _ = threading.Event().wait(0.2)
            return session_records.RegistryRead((), ())

        def resume(name: str) -> str:
            launch = session_folder.claude_launch(["--resume", name])
            _ = start.wait()
            with session_folder.prepare_launch(launch, {}, self.root / name,
                                               member=session_folder.FolderOwner.UNSTAFFED) as prepared:
                return prepared.get("TMPDIR", "")

        with (patch.object(session_folder, "_lock_wait_seconds", return_value=TEST_HANG_GUARD_SECS),
              patch.object(session_records, "read_registry", new=slow_registry),
              ThreadPoolExecutor(max_workers=len(sessions)) as pool):
            actual = list(pool.map(resume, sessions))
        self.assertEqual(actual.count(""), 0)
        self.assertEqual(actual, [str(session_folder.temp_folder(self.root / name)) for name in sessions])

    def test_simultaneous_starts_of_one_session_use_separate_folders(self) -> None:
        self.root.mkdir()
        together = threading.Barrier(2, timeout=TEST_HANG_GUARD_SECS)

        def start() -> str:
            launch = session_folder.claude_launch(["--resume", "conversation"])
            _ = together.wait()
            with session_folder.prepare_launch(launch, {}, self.root / "checkout") as prepared:
                _ = together.wait()
                return prepared["TMPDIR"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(start) for _ in range(2)]
            self.assertEqual({result.result() for result in results},
                             {str(session_folder.temp_folder(self.root / name)) for name in ("checkout", "checkout-2")})

    def test_resume_selects_another_folder_when_the_indexed_folder_is_held(self) -> None:
        self.root.mkdir()
        cwd = self.root / "checkout"
        launch = session_folder.claude_launch(["--session-id", "conversation"])
        resume = session_folder.claude_launch(["--resume", "conversation"])
        with session_folder.prepare_launch(launch, {}, cwd) as first:
            with session_folder.prepare_launch(resume, {}, cwd) as second:
                self.assertEqual(Path(first["TMPDIR"]), session_folder.temp_folder(cwd))
                self.assertEqual(Path(second["TMPDIR"]), session_folder.temp_folder(self.root / "checkout-2"))
                self.assertEqual(session_folder.folder_for(self.root, "conversation"), self.root / "checkout-2")
                self.assertEqual(session_folder.read_record(cwd), {"owner": "conversation", "session_id": "conversation"})

    def test_many_used_names_do_not_use_the_open_file_limit(self) -> None:
        start = """import os, resource, sys
from pathlib import Path
from unittest.mock import patch
from scripts.lib import session_folder
from scripts.message import session_records
hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
resource.setrlimit(resource.RLIMIT_NOFILE, (256, hard))
member = session_folder.Member("caller", "tmp")
unknown = session_records.SessionLivenessUnknown("the session can run")
with (patch.object(session_records, "read_registry", return_value=session_records.RegistryRead((), ())),
      patch.object(session_records, "session_liveness", return_value=unknown)):
    if sys.argv[1] == "launch":
        with session_folder.prepare_launch(session_folder.claude_launch(["--session-id", "next"]), dict(os.environ),
                                           Path("/tmp"), member=member) as folder:
            print(folder.get(session_folder.FOLDER_ENV, "no folder"))
    else:
        print(getattr(session_folder.launch_folder(member, "next"), "name", "no folder"))
"""
        for route in ("launch", "folder"):
            root = self.root / route
            root.mkdir(parents=True)
            with self.subTest(route=route), ExitStack() as running:
                for number in range(1, 201):
                    folder = root / ("tmp" if number == 1 else f"tmp-{number}")
                    folder.mkdir()
                    # The names of other staff need no hold. The other 150 names need more than 256 files if all holds stay.
                    other_staff = number % 4 == 0
                    owner = f"m{number}" if other_staff else f"s{number}"
                    session_folder.write_record(folder, {"owner": owner, "session_id": f"s{number}"})
                    lock = ExitStack()
                    self.assertTrue(lock.enter_context(session_folder.ended_folder_hold(folder, create=True)))
                    # A background session runs with a free lock. Only a Claude start checks for one.
                    if other_staff or (route == "launch" and number % 2 == 0):
                        lock.close()
                    else:
                        _ = running.enter_context(lock)
                result = subprocess.run([sys.executable, "-c", start, route], capture_output=True, text=True, check=False,
                                        env={**os.environ, session_folder.ROOT_ENV: str(root)}, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual((result.stdout.strip(), result.stderr), ("tmp-201", ""))

    def test_a_name_that_another_start_takes_after_the_first_read_is_skipped(self) -> None:
        publish = session_folder.hold_folder_publication
        member = Member("m1", "verify")
        for case in ("the start holds the folder", "the start ran a background session"):
            root = self.root / case
            root.mkdir(parents=True)
            folder = root / "verify"
            prior = session_folder.claude_launch(["--session-id", "prior"])
            self.liveness = {}
            with (self.subTest(case=case), patch.dict(os.environ, {session_folder.ROOT_ENV: str(root)}),
                  ExitStack() as other):
                with session_folder.prepare_launch(prior, {}, root, member=member) as ended:
                    self.assertEqual(ended[session_folder.FOLDER_ENV], "verify")
                pending = [folder]

                @contextmanager
                def take_first(root: Path, folders: Iterable[Path], *, migrate: bool = False) -> Generator[None]:
                    names = tuple(folders)
                    if folder in names and pending:
                        pending.clear()
                        taken = other.enter_context(session_folder.prepare_launch(prior, {}, root, member=member))
                        self.assertEqual(taken[session_folder.FOLDER_ENV], "verify")
                        if case == "the start ran a background session":
                            other.close()
                            self.liveness = {"prior": session_records.LiveSessionProcess(1)}
                    with publish(root, names, migrate=migrate):
                        yield

                launch = session_folder.claude_launch(["--session-id", "next"])
                with (patch.object(session_folder, "hold_folder_publication", new=take_first),
                      session_folder.prepare_launch(launch, {}, root, member=member) as prepared):
                    self.assertEqual(prepared.get(session_folder.FOLDER_ENV), "verify-2")
                self.assertEqual(pending, [])
                self.assertEqual(session_folder.read_record(folder), {"owner": "m1", "session_id": "prior"})

    def session_liveness(self, session_id: str, registry: session_records.RegistryRead | None = None, *,
                         deadline: float = math.inf
                         ) -> session_records.LiveSessionProcess | session_records.SessionNotLive | session_records.SessionLivenessUnknown:
        del registry, deadline
        return self.liveness.get(session_id, session_records.SessionNotLive())

    def walk(self, reading: session_records.RegistryRead,
             state: session_records.LiveSessionProcess | session_records.SessionLivenessUnknown, *, held: bool
             ) -> tuple[int, list[session_records.RegistryRead | None]]:
        """Launch past five folders. Return the count of full registry reads and the registry that each liveness check got."""
        self.root.mkdir()
        cwd = Path("/proof/verify")
        unstaffed = session_folder.FolderOwner.UNSTAFFED
        running = self.enterContext(ExitStack())
        for index in range(5):
            _ = running.enter_context(session_folder.prepare_launch(
                session_folder.claude_launch(["--session-id", f"s{index}"]), {}, cwd, member=unstaffed))
            if not held:
                running.close()
            self.liveness[f"s{index}"] = state
        seen: list[session_records.RegistryRead | None] = []

        def liveness(session_id: str, registry: session_records.RegistryRead | None = None, *, deadline: float = math.inf
                     ) -> session_records.LiveSessionProcess | session_records.SessionNotLive | session_records.SessionLivenessUnknown:
            seen.append(registry)
            return self.session_liveness(session_id, registry, deadline=deadline)

        def read_unlocked(*, deadline: float) -> session_records.RegistryRead:
            del deadline
            with session_folder.root_lock(self.root, deadline=0):
                return reading

        with (patch.object(session_records, "read_registry", side_effect=read_unlocked) as read,
              patch.object(session_records, "session_liveness", side_effect=liveness)):
            launch = session_folder.claude_launch(["--session-id", "new"])
            with session_folder.prepare_launch(launch, {}, cwd, member=unstaffed) as folder:
                self.assertEqual(Path(folder["TMPDIR"]), session_folder.temp_folder(self.root / "verify-6"))
        return read.call_count, seen

    def test_a_launch_walk_reads_the_registry_once(self) -> None:
        reading = session_records.RegistryRead((), ())
        self.assertEqual(self.walk(reading, session_records.LiveSessionProcess(1), held=False), (1, [reading] * 5))

    def test_an_unreadable_registry_record_adds_no_read_for_a_held_folder(self) -> None:
        reading = session_records.RegistryRead((), (Path("/proof/1.json"),))
        unknown = session_records.SessionLivenessUnknown("session registry unreadable")
        self.assertEqual(self.walk(reading, unknown, held=True), (1, [reading] * 5))

    def test_an_unknown_session_with_a_free_folder_lock_is_read_again_under_the_hold(self) -> None:
        reading = session_records.RegistryRead((), (Path("/proof/1.json"),))
        unknown = session_records.SessionLivenessUnknown("session registry unreadable")
        self.assertEqual(self.walk(reading, unknown, held=False), (6, [reading, None] * 5))

    def test_a_launch_never_takes_the_folder_of_a_running_background_session(self) -> None:
        unknown = session_records.SessionLivenessUnknown("session registry unreadable")
        for case, state, options, expected in (
                ("resume running", session_records.LiveSessionProcess(1), ["--resume", "worker"], "verify-2"),
                ("new running", session_records.LiveSessionProcess(1), ["--session-id", "next"], "verify-2"),
                ("resume unknown", unknown, ["--resume", "worker"], "verify-2"),
                ("resume stopped", None, ["--resume", "worker"], "verify")):
            root = self.root / case
            root.mkdir(parents=True)
            with self.subTest(case=case), patch.dict(os.environ, {session_folder.ROOT_ENV: str(root)}):
                worker = session_folder.claude_launch(["--session-id", "worker"])
                with session_folder.prepare_launch(worker, {}, root, member=Member("m1", "verify")) as started:
                    self.assertEqual(Path(started["TMPDIR"]), session_folder.temp_folder(root / "verify"))
                # `claude --bg` runs the worker under the Claude daemon, which never holds the folder lock.
                self.liveness = {} if state is None else {"worker": state}
                launch = session_folder.claude_launch(options)
                with session_folder.prepare_launch(launch, {}, root, member=Member("m1", "verify")) as folder:
                    self.assertEqual(Path(folder["TMPDIR"]), session_folder.temp_folder(root / expected))
                if state is not None:
                    self.assertEqual(session_folder.read_record(root / "verify"), {"owner": "m1", "session_id": "worker"})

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

    def test_an_indexed_folder_lookup_requires_the_root_lock(self) -> None:
        folder = self.root / "verify"
        folder.mkdir(parents=True)
        session_folder.write_record(folder, {"owner": "m1", "session_id": "existing"})
        with session_folder.root_lock(self.root):
            session_folder.link(self.root, "existing", folder)
            with self.assertRaisesRegex(TimeoutError, "timed out waiting for the session root lock"):
                _ = session_folder.session_folder("existing")

        self.assertEqual(session_folder.session_folder("existing"), folder)

    def test_a_staff_folder_stays_reserved_when_the_hold_ends(self) -> None:
        first = session_folder.claude_launch(["--session-id", "a"])
        second = session_folder.claude_launch(["--session-id", "b"])
        for identity, claimant, expected in (("raw", session_folder.FolderOwner.UNSTAFFED, "verify-4"),
                                             ("foreign", Member("m4", "verify"), "verify-4"),
                                             ("next", Member("m1", "verify"), "verify")):
            root = self.root / identity
            root.mkdir(parents=True)
            with self.subTest(claimant=claimant), patch.dict(os.environ, {session_folder.ROOT_ENV: str(root)}):
                with session_folder.prepare_launch(first, {}, root, member=Member("m1", "verify")) as one:
                    self.assertEqual(Path(one["TMPDIR"]), session_folder.temp_folder(root / "verify"))
                    with session_folder.prepare_launch(second, {}, root, member=Member("m2", "verify")) as two:
                        self.assertEqual(Path(two["TMPDIR"]), session_folder.temp_folder(root / "verify-2"))
                        self.assertEqual(session_folder.launch_folder(Member("m3", "verify"), "c"), root / "verify-3")
                third = session_folder.claude_launch(["--session-id", identity])
                shutil.rmtree(root / "verify")
                with session_folder.prepare_launch(third, {}, root / "verify", member=claimant) as folder:
                    self.assertEqual(Path(folder["TMPDIR"]), session_folder.temp_folder(root / expected))
                self.assertEqual(session_folder.read_record(root / "verify"),
                                 {"owner": "m1", "session_id": "next" if identity == "next" else "a"})

    def test_selector_and_launcher_choose_the_same_available_folder(self) -> None:
        self.root.mkdir()
        first = self.root / "verify"
        launch = session_folder.claude_launch(["--session-id", "live"])
        with session_folder.prepare_launch(launch, {}, self.root, member=Member("m1", "verify")):
            (self.root / "verify-2").symlink_to(first, target_is_directory=True)
            before = sorted(self.root.iterdir())

            selected = session_folder.select_folder(self.root, "verify", {"owner": "next", "session_id": "next"})

            self.assertEqual(selected, self.root / "verify-3")
            self.assertEqual(sorted(self.root.iterdir()), before)
            self.assertEqual(session_folder.read_record(first), {"owner": "m1", "session_id": "live"})
            self.assertEqual(session_folder.launch_folder(Member("m2", "verify"), "next"), selected)

    def test_first_selection_moves_legacy_records_before_a_folder_is_removed(self) -> None:
        self.root.mkdir()
        reserved = self.root / "verify"
        updated = self.root / "updated"
        legacy = {"owner": "m1", "session_id": "prior"}
        current = session_folder.staff_folder_record("m2", "current")
        self.liveness = {"prior": session_records.LiveSessionProcess(1)}
        for folder in (reserved, updated):
            folder.mkdir()
            _ = (folder / session_folder.LEGACY_RECORD).write_text(json.dumps(legacy), encoding="utf-8")
        session_folder.write_record(updated, current)

        self.assertEqual(session_folder.session_folder("independent", "/checkout"), self.root / "checkout")
        reserved.rmdir()
        self.assertEqual(session_folder.read_record(reserved), legacy)
        self.assertEqual(session_folder.read_record(updated), current)

        launch = session_folder.claude_launch(["--session-id", "next"])
        with session_folder.prepare_launch(launch, {}, self.root, member=Member("m1", "verify")) as folder:
            self.assertEqual(folder["TMPDIR"], str(session_folder.temp_folder(self.root / "verify-2")))
        self.assertEqual(session_folder.read_record(reserved), legacy)

    def test_unreadable_legacy_record_blocks_claims_until_the_next_selection_moves_it(self) -> None:
        reserved = self.root / "verify"
        reserved.mkdir(parents=True)
        legacy = reserved / session_folder.LEGACY_RECORD
        broken = "{"
        _ = legacy.write_text(broken, encoding="utf-8")

        self.assertEqual(session_folder.launch_folder(Member("m1", "verify"), "next"), self.root / "verify-2")
        self.assertEqual(legacy.read_text(encoding="utf-8"), broken)

        owner = session_folder.staff_folder_record("m1", "prior")
        _ = legacy.write_text(json.dumps(owner), encoding="utf-8")
        self.assertEqual(session_folder.session_folder("independent", "/checkout"), self.root / "checkout")
        reserved.rmdir()
        self.assertEqual(session_folder.read_record(reserved), owner)

    def test_cutover_reserves_the_indexed_name_of_a_running_session_without_a_folder(self) -> None:
        self.root.mkdir()
        session_folder.link(self.root, "running", self.root / "verify")
        session_folder.link(self.root, "ended", self.root / "checkout")
        self.liveness = {"running": session_records.LiveSessionProcess(1)}

        self.assertEqual(session_folder.launch_folder(Member("m2", "verify"), "next"), self.root / "verify-2")
        self.assertEqual(session_folder.read_record(self.root / "verify"), {"owner": "running", "session_id": "running"})
        self.assertEqual(session_folder.session_folder("other", "/checkout"), self.root / "checkout")
        self.assertTrue((self.root / session_folder.HOLDS / session_folder.LEGACY_RECORDS_MOVED).is_file())

    def test_a_record_without_a_lock_file_ends_with_its_folder_and_its_session(self) -> None:
        self.root.mkdir()
        session_folder.write_record(self.root / "checkout", {"owner": "moved", "session_id": "moved"})
        session_folder.write_record(self.root / "verify", session_folder.staff_folder_record("m1", "prior"))
        self.liveness = {"moved": session_records.LiveSessionProcess(1)}
        self.assertEqual(session_folder.session_folder("next", "/checkout"), self.root / "checkout-2")

        self.liveness = {}
        self.assertEqual(session_folder.session_folder("later", "/checkout"), self.root / "checkout")
        self.member = Member("m1", "verify")
        self.assertEqual(session_folder.session_folder("current"), self.root / "verify")
        self.member = None
        kept = self.root / "kept"
        kept.mkdir()
        session_folder.write_record(kept, {"owner": "copied", "session_id": "copied"})
        self.assertEqual(session_folder.session_folder("other", "/kept"), self.root / "kept-2")

    def test_cutover_syncs_the_replacement_before_removing_the_legacy_record(self) -> None:
        reserved = self.root / "verify"
        reserved.mkdir(parents=True)
        legacy = reserved / session_folder.LEGACY_RECORD
        owner = session_folder.staff_folder_record("m1", "prior")
        _ = legacy.write_text(json.dumps(owner), encoding="utf-8")
        replacement = session_folder.record_path(reserved)
        sync = os.fsync
        synced: list[os.stat_result] = []

        def fail_folder_sync(fd: int) -> None:
            info = os.fstat(fd)
            if replacement.parent.exists() and os.path.samestat(info, replacement.parent.stat()):
                self.assertEqual(json.loads(legacy.read_text(encoding="utf-8")), owner)
                self.assertTrue(any(os.path.samestat(item, replacement.stat()) for item in synced))
                raise OSError("injected replacement directory sync failure")
            sync(fd)
            synced.append(info)

        with (patch.object(os, "fsync", side_effect=fail_folder_sync),
              self.assertRaisesRegex(OSError, "injected replacement directory sync failure")):
            _ = session_folder.session_folder("independent", "/checkout")
        self.assertEqual(json.loads(legacy.read_text(encoding="utf-8")), owner)

        self.assertEqual(session_folder.session_folder("independent", "/checkout"), self.root / "checkout")
        reserved.rmdir()
        self.assertEqual(session_folder.read_record(reserved), owner)

    def test_failed_legacy_unlink_preserves_the_record_and_allows_other_launches(self) -> None:
        read_only = self.root / "verify"
        writable = self.root / "other"
        owner = session_folder.staff_folder_record("m1", "prior")
        for folder in (read_only, writable):
            folder.mkdir(parents=True)
            _ = (folder / session_folder.LEGACY_RECORD).write_text(json.dumps(owner), encoding="utf-8")
        legacy = read_only / session_folder.LEGACY_RECORD
        unlink = Path.unlink

        def refuse_legacy_unlink(path: Path, missing_ok: bool = False) -> None:
            if path == legacy:
                raise PermissionError("the legacy folder is read-only")
            unlink(path, missing_ok=missing_ok)

        launch = session_folder.claude_launch(["--session-id", "next"])
        checkout = self.root / "checkout"
        with (patch.object(Path, "unlink", refuse_legacy_unlink),
              session_folder.prepare_launch(launch, {}, checkout) as launched):
            self.assertEqual(launched["TMPDIR"], str(session_folder.temp_folder(checkout)))
        self.assertEqual(session_folder.read_record_at(session_folder.record_path(read_only)), owner)
        self.assertEqual(json.loads(legacy.read_text(encoding="utf-8")), owner)
        writable.rmdir()
        self.assertEqual(session_folder.read_record(writable), owner)

        self.assertEqual(session_folder.session_folder("later", "/later"), self.root / "later")
        read_only.rmdir()
        self.assertEqual(session_folder.read_record(read_only), owner)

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
        launch = session_folder.claude_launch(["--session-id", "abc"])
        with session_folder.prepare_launch(launch, {}, self.root) as prepared:
            shutil.rmtree(self.root / "verify")
            self.member = Member("m1", "renamed")
            session_folder.restore("abc")
            self.assertEqual(session_folder.folder_for(self.root, "abc"), self.root / "verify")
            self.assertEqual(session_folder.read_record(self.root / "verify"), {"owner": "m1", "session_id": "abc"})
            # A session that started before List 5699 has no temporary folder to make again.
            self.assertFalse(session_folder.temp_folder(self.root / "verify").exists())
            with patch.dict(os.environ, prepared):
                for lost in (self.root / "verify", session_folder.temp_folder(self.root / "verify")):
                    shutil.rmtree(lost)
                    session_folder.restore("abc")
                    self.assertEqual(Path(prepared["TMPDIR"]).stat().st_mode & 0o777, 0o700)

            with session_folder.prepare_launch(launch, {}, self.root, member=Member("m1", "verify")) as resumed:
                self.assertEqual(Path(resumed["TMPDIR"]), session_folder.temp_folder(self.root / "verify-2"))

    def test_a_temporary_folder_holds_tasks_as_its_session_folder_does(self) -> None:
        self.root.mkdir()
        folder = self.root / "verify"
        temporary = session_folder.temp_folder(folder)
        for path, expected in ((folder / "clone-x", True), (temporary / "clone-x", True), (temporary, False),
                               (temporary / "clone-x" / "target", False), (folder / "L1" / "tmp" / "clone-x", False)):
            with self.subTest(path=path):
                self.assertEqual(session_folder.in_session_folder(path), expected)
        self.assertTrue(session_folder.is_unit_folder(folder / "unit"))
        self.assertFalse(session_folder.is_unit_folder(temporary / "unit"))
        # The session root is read only in a closed copy.
        with patch.object(os, "access", return_value=False):
            self.assertIsNone(session_folder.session_root())
            self.assertTrue(session_folder.is_unit_folder(folder / "unit"))

    def test_a_link_at_the_temporary_folder_is_refused(self) -> None:
        folder = self.root / "verify"
        (folder / "unit").mkdir(parents=True)
        session_folder.temp_folder(folder).symlink_to(self.former)
        with self.assertRaises(OSError):
            _ = session_folder.make_temp_folder(folder)

    def test_restore_without_an_owned_link_makes_no_folder(self) -> None:
        self.root.mkdir()
        for case in ("no link", "stale link"):
            with self.subTest(case=case):
                if case == "stale link":
                    occupied = self.root / "occupied"
                    occupied.mkdir()
                    record = session_folder.FolderRecord(owner="current", session_id="current")
                    session_folder.write_record(occupied, record)
                    session_folder.link(self.root, "abc", occupied)
                session_folder.restore("abc")
                self.assertFalse(self.former.exists())
                self.assertEqual([folder.name for folder, _ in session_folder.session_folders(self.root)],
                                 ["occupied"] if case == "stale link" else [])
                if case == "stale link":
                    self.assertEqual(session_folder.read_record(self.root / "occupied"),
                                     {"owner": "current", "session_id": "current"})

    def start_folder(self, session_id: str) -> str:
        variables = session_folder.start_variables(session_id, "/checkout")
        folder = self.root / variables[session_folder.FOLDER_ENV]
        self.assertEqual(variables["TMPDIR"], str(session_folder.temp_folder(folder)))
        self.assertTrue(session_folder.temp_folder(folder).is_dir())
        record = session_folder.read_record(folder)
        assert record is not None
        self.assertEqual(record["session_id"], session_id)
        return folder.name

    def test_a_start_without_a_launch_folder_takes_no_folder_of_a_running_session(self) -> None:
        self.root.mkdir()
        self.assertEqual(self.start_folder("first"), "checkout")
        self.liveness = {"first": session_records.LiveSessionProcess(1)}
        for session_id, state, name in (
                ("live", session_records.LiveSessionProcess(2), "checkout-2"),
                ("unknown", session_records.SessionLivenessUnknown("unreadable"), "checkout-3"),
                ("last", session_records.LiveSessionProcess(3), "checkout-4")):
            with self.subTest(session_id=session_id):
                self.assertEqual(self.start_folder(session_id), name)
                self.liveness[session_id] = state
                # A compaction or a resume keeps the folder of the session.
                self.assertEqual(self.start_folder(session_id), name)
        self.liveness = {}
        self.assertEqual(self.start_folder("third"), "checkout")
        self.member = Member("m1", "verify")
        self.assertEqual(self.start_folder("staffed"), "verify")

    def test_a_start_without_a_launch_folder_leaves_a_folder_that_another_process_holds(self) -> None:
        self.root.mkdir()
        launch = session_folder.claude_launch(["--session-id", "same"])
        with session_folder.prepare_launch(launch, {}, Path("/checkout")) as held:
            self.liveness = {"same": session_records.LiveSessionProcess(1)}
            self.assertEqual(held[session_folder.FOLDER_ENV], "checkout")
            self.assertEqual(self.start_folder("same"), "checkout-2")

    def test_one_lock_wait_limits_a_start_without_a_launch_folder(self) -> None:
        self.root.mkdir()
        with (session_folder.root_lock(self.root), patch.object(session_folder, "_lock_wait_seconds", return_value=0),
              self.assertRaisesRegex(TimeoutError, "timed out waiting for the session root lock")):
            _ = session_folder.start_variables("abc", "/checkout")
        self.assertEqual(session_folder.session_folders(self.root), [])


if __name__ == "__main__":
    _ = unittest.main()
