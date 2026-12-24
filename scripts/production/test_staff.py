"""Exercise the staff contract with isolated state and an actual fake SSH process."""
from __future__ import annotations

from scripts.copies import remote_copy_records
from scripts.production.staff_test_support import fixture_list_producer, fixture_member, fixture_unit_saved_name, fixture_worker, fixture_runtime_id, legacy_producer_fixture

import fcntl
import io
import json
import multiprocessing
import os
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from collections import deque
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, chdir, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from contextvars import Context, ContextVar, copy_context
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone, tzinfo
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from multiprocessing.synchronize import Barrier
from functools import cached_property
from pathlib import Path
from typing import ClassVar, IO, cast, override
from unittest import mock
from uuid import UUID, uuid4

from scripts.production import demote_showrunner, production_lifecycle, promote_showrunner, staff
from scripts.production.production_names import LIVE_DOCUMENT_SUFFIX, MERGE_CHECKOUT_FIELD
from scripts.accounts import role_map
from scripts.agents import pane_record, producer_creation, remote, shutdown, status_entry, stop_resume, restart_support, worker_lifecycle, unit_retirement
from scripts.agents.remote import local_machine
from scripts.agents.inventory import Inventory
from scripts.agents.stop_results import ClaudeStartState, shutdown_state_root
from scripts.production.cli_fixture import ImmutableGitSeed, invoke_cli
from scripts.copies import copies
from scripts.herdr import herdr, pane_reader, launch_records, worker_panes
from scripts.lib import atomic_file, build_folder_lock, build_folders, transcripts, unit_runs, folder_publication
from scripts.lib.build_copies_test_support import write_private_build_roots
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.message import review_hold, send, sessions, session_records
from scripts.production.staff_test_support import (
    CHECKOUT, STAFF_SCRIPT, SharedStaffOwner, StaffTestCase, foreign_hostname, isolated_staff_file, previous_main_show,
    previous_main_staff_store,
)
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.python_startup.message_guard_test_support import check_failures, private_report, protect_fixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.transcript_test_support import compressed_copy


MISSING_ID = staff.StaffId("s00000000000")


class UnreadRequestIsolationTests(unittest.TestCase):
    @cached_property
    def private(self) -> Path:
        return Path(self.enterContext(tempfile.TemporaryDirectory()))

    @cached_property
    def outside(self) -> Path:
        return Path(self.enterContext(tempfile.TemporaryDirectory())) / "outside"

    def test_inherited_home_cannot_receive_a_kept_marker(self) -> None:
        environment = {"HOME": str(self.outside)}
        with (mock.patch.dict(os.environ, environment),
              isolated_staff_file(self.private / "staff.json", environment)):
            identity = staff.StaffId("fixture")
            review_hold.mark_kept(identity)
            self.assertTrue(review_hold.kept_marker(identity).is_relative_to(self.private))
            self.assertEqual(Path(environment["HOME"]), Path.home())
        self.assertFalse(self.outside.exists())

    def test_staff_keeps_messages_private_without_a_report(self) -> None:
        environment = {"HOME": str(self.outside)}
        path = self.private / "staff.json"
        with (private_report(str(self.outside)), mock.patch.dict(os.environ),
              mock.patch.object(tempfile, "tempdir", str(self.outside))):
            del os.environ["DEVTOOLS_TEST_MESSAGE_REPORT"]
            with isolated_staff_file(path, environment):
                self.assertEqual(Path(environment["HOME"]), self.private.resolve())
                self.assertTrue(review_hold.message_state_directory().is_relative_to(self.private.resolve()))

    def test_relative_state_stays_private_after_a_child_changes_directory(self) -> None:
        link = self.private / "alias"
        link.symlink_to(self.private, target_is_directory=True)
        environment = dict(os.environ, HOME="alias", XDG_STATE_HOME="alias/state")
        with (chdir(self.private), isolated_staff_file(self.private / "staff.json", environment)):
            for child in (environment, dict(os.environ)):
                values = subprocess.check_output([sys.executable, "-c",
                    "import os; print(os.environ['HOME']); print(os.environ['XDG_STATE_HOME'])"],
                    env=child, cwd=self.outside.parent, text=True)
                self.assertEqual(values.splitlines(), [str(self.private.resolve()), str(self.private.resolve() / "state")])

    def check_child_write(self, program: str, path: Path) -> None:
        from scripts.lib.python_startup.sitecustomize import startup_environment

        environment = startup_environment(inherit=False)
        environment["PYTHONPATH"] = str(Path(environment["PYTHONPATH"]).resolve())
        environment.update(HOME=str(self.private), XDG_STATE_HOME=str(self.private / "state"),
                           DEVTOOLS_TEST_MESSAGE_ROOT=str(self.outside))
        with private_report():
            result = subprocess.run([sys.executable, "-c", program, str(path)], env=environment,
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0, result.stderr)
            self.assertIn("Unsafe", result.stderr)
            self.assertIn(str(self.outside), result.stderr)
            self.assertIn("caller", result.stderr)
            with self.assertRaisesRegex(AssertionError, "Unsafe message write .*caller"):
                check_failures()

    def test_importing_send_keeps_the_guard_for_a_grandchild(self) -> None:
        self.check_child_write("""import os, sys
from scripts.message import send
os.execv(sys.executable, [sys.executable, "-c", "import sys; open(sys.argv[1], 'w').close()", sys.argv[1]])
""", self.outside)
        self.assertFalse(self.outside.exists())

    def test_folder_only_child_keeps_the_guard_for_a_grandchild(self) -> None:
        from scripts.lib.python_startup.sitecustomize import startup_environment

        environment = startup_environment({"DEVTOOLS_TEST_RUN_FOLDER": str(self.private),
                                           "DEVTOOLS_TEST_MESSAGE_ROOT": str(self.outside)}, inherit=False)
        environment["PYTHONPATH"] = str(Path(environment["PYTHONPATH"]).resolve())
        marked = dict(environment, DEVTOOLS_TEST_MESSAGE_GUARD="1")
        del marked["PYTHONPATH"]
        replaced = dict(marked, PYTHONPATH=str(self.private))
        for child in (environment, marked, replaced):
            with (self.subTest(marker=child.get("DEVTOOLS_TEST_MESSAGE_GUARD")),
                  protect_fixture(str(self.outside)), private_report()):
                result = subprocess.run([sys.executable, "-c", """import os, sys
os.execv(sys.executable, [sys.executable, "-c", "import sys; open(sys.argv[1], 'w').close()", sys.argv[1]])
""", str(self.outside)], env=child, capture_output=True, text=True)
                self.assertIn("Unsafe message write", result.stderr)
                self.assertFalse(self.outside.exists())
                with self.assertRaisesRegex(AssertionError, "Unsafe message write .*caller"):
                    check_failures()

    def test_python_replacements_preserve_the_active_guard(self) -> None:
        target = self.outside
        _ = target.write_text("original")
        program = """import os, sys
command = [sys.executable, "-I", "-S", "-c", "import sys; open(sys.argv[1], 'w').close()", sys.argv[2]]
if sys.argv[1] == "exec":
    os.execve(sys.executable, command, {})
if sys.argv[1] == "keywords":
    os.execve(path=sys.executable, argv=command, env={})
pid = os.posix_spawn(sys.executable, command, {})
sys.exit(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))
"""
        for operation in ("exec", "keywords", "spawn"):
            with self.subTest(operation=operation):
                results: list[subprocess.CompletedProcess[str]] = []
                with self.assertRaisesRegex(AssertionError, "Unsafe message write"), protect_fixture(str(target)):
                    results.append(subprocess.run([sys.executable, "-c", program, operation, str(target)],
                                                  env={}, capture_output=True, text=True))
                result, = results
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertEqual(target.read_text(), "original")

    def test_isolated_commands_keep_the_parent_guard(self) -> None:
        _ = self.outside.write_text("original")
        for flags, container in ((["-I"], list[str]), (["-S"], list[str]), (["-I", "-S"], list[str]), (["-I", "-S"], deque[str])):
            with self.subTest(flags=flags, container=container):
                command = container([sys.executable, *flags, "-c", "import sys; open(sys.argv[1], 'w').close()",
                                     str(self.outside)])
                results: list[subprocess.CompletedProcess[str]] = []
                with self.assertRaisesRegex(AssertionError, "Unsafe message write"), protect_fixture(str(self.outside)):
                    results.append(subprocess.run(command, cwd=self.private if isinstance(command, deque) else None,
                                                  capture_output=True, text=True))
                result, = results
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.outside.read_text(), "original")

    def test_old_checkout_runs_a_case_without_a_guard_module(self) -> None:
        from scripts.lib.python_startup.sitecustomize import startup_environment

        library = self.private / "scripts/lib"
        library.mkdir(parents=True)
        (library.parent / "__init__.py").touch()
        (library / "py").touch()
        result = subprocess.run([sys.executable, "-c", """import unittest
class Example(unittest.TestCase):
    def test_sample(self):
        print("ran sample")
unittest.main()
"""], cwd=self.private, env=startup_environment(inherit=False), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ran sample", result.stdout)

    def test_first_class_setup_reports_a_caught_child_refusal(self) -> None:
        from scripts.lib.python_startup.sitecustomize import startup_environment

        environment = startup_environment(inherit=False)
        environment["DEVTOOLS_TEST_MESSAGE_ROOT"] = str(self.outside)
        program = """import os, subprocess, sys, unittest
class Example(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        subprocess.run([sys.executable, "-c", '''import os
try:
    open(os.environ["DEVTOOLS_TEST_MESSAGE_ROOT"], "w").close()
except AssertionError:
    print("caught")
'''], check=True)
    def test_sample(self):
        pass
unittest.main()
"""
        for phase in ("setUpClass", "tearDownClass", "load_tests"):
            with self.subTest(phase=phase), private_report():
                source = program.replace("setUpClass", phase)
                if phase == "load_tests":
                    source = source.replace("unittest.main()", """def load_tests(loader, tests, pattern):
    Example.load_tests()
    return tests
unittest.main()""")
                result = subprocess.run([sys.executable, "-c", source],
                                        env=environment, capture_output=True, text=True)
                self.assertIn("caught", result.stdout)
                self.assertIn("Unsafe message write", result.stderr)
                self.assertNotEqual(result.returncode, 0)

    def test_configured_message_state_stays_protected_after_test_setup(self) -> None:
        from scripts.lib.python_startup.sitecustomize import startup_environment

        environment = startup_environment({"XDG_STATE_HOME": str(self.outside), "HOME": str(self.private),
                                           "TMPDIR": str(self.private)}, inherit=False)
        self.outside.mkdir()
        home = dict(environment, HOME=str(self.private))
        del home["XDG_STATE_HOME"]
        default = self.private / ".local/state"
        default.mkdir(parents=True)
        review = default / "adhoc_review"
        for child, folder in ((environment, self.outside), (home, default), (dict(environment, PAUSE="1"), review)):
            if "PAUSE" in child:
                review.mkdir()
            with self.subTest(folder=folder), private_report():
                result = subprocess.run([sys.executable, "-c", """import os, sys, unittest
from pathlib import Path
from scripts.message.review_hold import message_state_directory, _pause_root
live = _pause_root() if "PAUSE" in os.environ else message_state_directory()
class Example(unittest.TestCase):
    def test_write(self):
        os.environ["XDG_STATE_HOME"] = os.environ["HOME"]
        live.mkdir()
unittest.main()
"""], env=child, capture_output=True, text=True)
                self.assertIn("Unsafe message write", result.stderr)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(list(folder.iterdir()), [])

        shim = Path(__file__).parents[1] / "lib/py"
        isolated = """import subprocess, sys
subprocess.run([sys.argv[1], "-c", "import os, sys; os.mkdir(sys.argv[1])", sys.argv[2]],
               env={"DEVTOOLS_TEST_MESSAGE_GUARD": "1", "HOME": sys.argv[3], "CLAUDE_PYTHON": sys.executable}, check=True)
"""
        for target in (self.outside / "message", review / ".pause-holds"):
            with self.subTest(target=target), private_report():
                child = dict(os.environ, DEVTOOLS_TEST_LIVE_STATE=str(self.outside),
                             DEVTOOLS_TEST_LIVE_PAUSE=str(review / ".pause-holds"))
                result = subprocess.run([str(shim), "-c", """import subprocess, sys
subprocess.run([sys.executable, "-I", "-c", *sys.argv[1:]], env={}, check=True)
""", isolated, str(shim), str(target), str(self.private)], env=child, capture_output=True, text=True)
                self.assertIn("Unsafe message write", result.stderr)
                self.assertFalse(target.exists())

    def test_child_cannot_change_live_file_attributes(self) -> None:
        if not hasattr(os, "setxattr"):
            self.skipTest("This platform has no os.setxattr")
        self.outside.touch()
        key = "user.message"
        os.setxattr(self.outside, key, b"original")
        for operation in ("setxattr(sys.argv[1], 'user.message', b'changed')",
                          "removexattr(sys.argv[1], 'user.message')"):
            with self.subTest(operation=operation):
                self.check_child_write("import os, sys; os." + operation, self.outside)
                self.assertEqual(os.getxattr(self.outside, key), b"original")

    def test_child_cannot_create_a_socket_or_database_in_live_state(self) -> None:
        self.outside.mkdir()
        for name, command in (("socket", "import socket; socket.socket(socket.AF_UNIX).bind('socket')"),
                              ("database", "import sqlite3; sqlite3.connect('database').close()")):
            with self.subTest(name=name):
                self.check_child_write("import os, sys; os.chdir(sys.argv[1]); " + command, self.outside)
                self.assertFalse((self.outside / name).exists())

    def test_remove_and_rename_check_the_link_location(self) -> None:
        self.outside.mkdir()
        target = self.private / "target"
        target.touch()
        for operation in ("unlink", "rename", "utime", "link", "chown", "lchown"):
            with self.subTest(operation=operation):
                private = self.private / operation
                live = self.outside / operation
                live.symlink_to(target)
                private.symlink_to(self.outside / "protected")
                if operation in ("utime", "link", "chown", "lchown"):
                    def change(link: Path) -> None:
                        if operation == "chown":
                            os.chown(link, os.getuid(), os.getgid(), follow_symlinks=False)
                        elif operation == "lchown":
                            os.lchown(link, os.getuid(), os.getgid())
                        elif operation == "utime":
                            os.utime(link, ns=(0, 0), follow_symlinks=False)
                        else:
                            os.link(link, self.private / (link.parent.name + "-copy"), follow_symlinks=False)

                    with protect_fixture(str(self.outside)):
                        change(private)
                    with (self.assertRaisesRegex(AssertionError, "Unsafe message write .*caller"),
                          protect_fixture(str(self.outside))):
                        change(live)
                    continue
                with protect_fixture(str(self.outside)):
                    if operation == "rename":
                        _ = private.rename(self.private / "moved")
                    else:
                        private.unlink()
                with self.assertRaisesRegex(AssertionError, "Unsafe message write .*caller"), protect_fixture(str(self.outside)):
                    if operation == "rename":
                        _ = live.rename(private)
                    else:
                        live.unlink()
                self.assertTrue(live.is_symlink())
                self.assertFalse(private.is_symlink())

    def test_child_cannot_create_a_fifo_or_node_in_live_state(self) -> None:
        self.outside.mkdir()
        for operation in ("mkfifo", "mknod"):
            if hasattr(os, operation):
                with self.subTest(operation=operation):
                    path = self.outside / operation
                    self.check_child_write(f"import os, sys; os.{operation}(sys.argv[1])", path)
                    self.assertFalse(path.exists())

    def test_parent_reports_a_refusal_that_a_child_catches(self) -> None:
        from scripts.lib.python_startup.sitecustomize import startup_environment

        environment = startup_environment()
        environment["DEVTOOLS_TEST_MESSAGE_ROOT"] = str(self.outside)
        missing = environment.copy()
        _ = missing.pop("DEVTOOLS_TEST_MESSAGE_REPORT", None)
        replacement = self.private / "report"
        _ = replacement.write_text("private")
        for child in (environment, missing, dict(environment, DEVTOOLS_TEST_MESSAGE_REPORT=str(replacement))):
            with self.subTest(report=child.get("DEVTOOLS_TEST_MESSAGE_REPORT")), private_report():
                result = subprocess.run([sys.executable, "-c", """import sys
try:
    open(sys.argv[1], "w").close()
except AssertionError:
    print("caught")
""", str(self.outside)], env=child, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "caught")
                self.assertFalse(self.outside.exists())
                with self.assertRaisesRegex(AssertionError, "Unsafe message write .*caller"):
                    check_failures()

        shim = Path(__file__).parents[1] / "lib/py"
        for case in ("missing", "exhausted"):
            with self.subTest(case=case), private_report():
                child = startup_environment()
                child["DEVTOOLS_TEST_MESSAGE_ROOT"] = str(self.outside)
                if case == "missing":
                    del child["DEVTOOLS_TEST_MESSAGE_REPORT"]
                result = subprocess.run([str(shim), "-c", """import resource, sys
if sys.argv[2] == "exhausted":
    resource.setrlimit(resource.RLIMIT_NOFILE, (0, 0))
try:
    open(sys.argv[1], "w").close()
except (AssertionError, OSError):
    print("caught")
""", str(self.outside), case], env=child, capture_output=True, text=True)
                self.assertEqual(result.stdout.strip(), "caught", result.stderr)
                self.assertFalse(self.outside.exists())

        self.assertEqual(replacement.read_text(), "private")

    def test_failed_direct_release_cannot_append_to_the_live_log(self) -> None:
        self.check_child_write("""import sys
from pathlib import Path
from unittest.mock import patch
from scripts.message import review_hold
from scripts.production import staff
with patch.object(review_hold, "release_log_directory", return_value=Path(sys.argv[1])), \
     patch.object(review_hold, "release_request", side_effect=OSError("fixture")):
    review_hold.start_kept_delivery(staff.StaffId("fixture"))
""", self.outside)
        self.assertFalse(self.outside.exists())

    def test_message_locks_and_wake_refuse_links_to_live_state(self) -> None:
        self.outside.mkdir()
        for name in (".lock", "releases/wake", "releases/owner"):
            with self.subTest(name=name):
                path = self.private / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to(self.outside / path.name)
                self.check_child_write("import sys; open(sys.argv[1], 'ab').close()", path)
                self.assertFalse(path.exists())

    def test_child_cannot_create_a_relative_file_in_a_live_directory(self) -> None:
        self.outside.mkdir()
        self.check_child_write("""import os, sys
directory = os.open(sys.argv[1], os.O_RDONLY)
os.close(os.open("relative", os.O_CREAT | os.O_WRONLY, dir_fd=directory))
""", self.outside)
        self.assertFalse((self.outside / "relative").exists())

    def test_child_cannot_publish_or_link_into_live_state(self) -> None:
        self.outside.mkdir()
        for operation in ("rename", "link", "symlink"):
            with self.subTest(operation=operation):
                source = self.private / operation
                source.touch()
                self.check_child_write(f"import os, sys; os.{operation}({str(source)!r}, sys.argv[1])",
                                       self.outside / operation)
                self.assertTrue(source.exists())
                self.assertFalse((self.outside / operation).exists())

    def test_direct_release_refuses_a_redirect(self) -> None:
        for protection in (protect_fixture(str(self.outside)), nullcontext()):
            with self.subTest(protection=type(protection).__name__):
                with (self.assertRaisesRegex(AssertionError, "Unsafe message write .*caller"),
                      protection,
                      isolated_staff_file(self.private / "staff.json", {}),
                      mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.outside)})):
                    _ = review_hold.release_request(["python", "send.py", "deliver-kept", "fixture"])
                self.assertFalse(self.outside.exists())

    def test_failed_notice_refuses_a_redirect(self) -> None:
        for protection in (protect_fixture(str(self.outside)), nullcontext()):
            with self.subTest(protection=type(protection).__name__):
                with (self.assertRaisesRegex(AssertionError, "Unsafe message write .*caller"),
                      protection,
                      isolated_staff_file(self.private / "staff.json", {}),
                      mock.patch.object(send, "STATE", self.outside),
                      mock.patch.object(send, "enqueue"), redirect_stderr(io.StringIO())):
                    _ = send.save_failed_message("target", "sender", "body", "reason", "receipt")
                self.assertFalse(self.outside.exists())

    def test_child_inherits_the_private_state(self) -> None:
        environment = dict(os.environ, XDG_STATE_HOME=str(self.outside))
        with (mock.patch.dict(os.environ, environment),
              isolated_staff_file(self.private / "staff.json", environment)):
            for child in (environment, dict(os.environ)):
                folder = subprocess.check_output(
                    [sys.executable, "-c", "import os; print(os.environ['XDG_STATE_HOME'])"], env=child, text=True)
                self.assertTrue(Path(folder.strip()).is_relative_to(self.private))

    def test_director_notice_refuses_a_redirect_before_enqueue(self) -> None:
        with (self.assertRaisesRegex(AssertionError, "Unsafe message write .*caller"),
              protect_fixture(str(self.outside)),
              isolated_staff_file(self.private / "staff.json", {})):
            director = fixture_member("showrunner", name="director")
            with (mock.patch.object(send, "STATE", self.outside),
                  mock.patch.object(review_hold, "request_kept_delivery"),
                  mock.patch.object(fcntl, "flock", side_effect=AssertionError("Reached queue lock"))):
                _ = send.queue_reader_notice(director, staff.initial_snapshot(), "missing-recipient:director:r",
                                             "target", "sender", "reason", "body")
        self.assertFalse(self.outside.exists())

    def test_nested_staff_uses_its_own_inbox(self) -> None:
        case = StaffTestCase()
        self.addCleanup(case.doCleanups)
        case.setUp()
        outer = review_hold.release_inbox()
        with (isolated_staff_file(self.private / "staff.json", {}),
              mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.private / "state")})):
            self.assertTrue(review_hold.release_inbox().is_relative_to(self.private))
        self.assertEqual(review_hold.release_inbox(), outer)

    def test_failed_notice_refuses_an_archive_link(self) -> None:
        archive = self.private / "state/message/undelivered-messages"
        archive.parent.mkdir(parents=True)
        self.outside.mkdir()
        archive.symlink_to(self.outside, target_is_directory=True)
        with (self.assertRaisesRegex(AssertionError, "Unsafe message write .*caller"),
              protect_fixture(str(self.outside)),
              isolated_staff_file(self.private / "staff.json", {}),
              mock.patch.object(send, "STATE", archive.parent),
              mock.patch.object(send, "enqueue"), redirect_stderr(io.StringIO())):
            _ = send.save_failed_message("target", "sender", "body", "reason", "receipt")
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_guard_reports_a_caught_failure_when_the_body_raises(self) -> None:
        identity = staff.StaffId("fixture")
        with (self.assertRaisesRegex(AssertionError, "Unsafe message write .*caller"),
              protect_fixture(str(self.outside)),
              isolated_staff_file(self.private / "staff.json", {}),
              mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.outside)})):
            with self.assertRaises(AssertionError):
                review_hold.request_unread_delivery(identity, identity)
            raise ValueError("body failed")

    def test_each_fixture_uses_the_current_notice_writer(self) -> None:
        case = StaffTestCase()
        self.addCleanup(case.doCleanups)
        case.setUp()
        for detail in ("first", "second"):
            with mock.patch.object(send, "save_failed_message", return_value=send.Result("kept", detail)) as writer:
                case.bind_message_state()
                result = send.save_failed_message("target", "sender", "body", "reason", "receipt")
                self.assertEqual(result, send.Result("kept", detail))
                writer.assert_called_once()

    def test_isolated_staff_keeps_requests_private_and_reports_a_late_redirect(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        outside = root / "outside"
        private = root / "private"
        with (mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(outside)}),
              self.assertRaisesRegex(AssertionError, "Unsafe message write .*caller"),
              protect_fixture(str(outside)),
              isolated_staff_file(private / "staff.json", {})):
            owner = fixture_member("showrunner", name="style-owner")
            unit = fixture_member("unit", name="names", parent=owner.id,
                                  worktree=staff.PresentWorktree(remote.local_machine(), private))
            first = staff.native_id(fixture_runtime_id("names-current"))
            _ = staff.update_current_session(unit.current_session, first)
            request, = (private / "state/message/releases").glob("*.json")
            self.assertEqual(json.loads(request.read_text()), ["deliver-kept", unit.id, "--unread", unit.current_session])
            with (mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(outside / "redirect")}),
                  redirect_stderr(io.StringIO())):
                _ = staff.update_current_session(first, staff.native_id(fixture_runtime_id("names-next")))
        self.assertFalse(outside.exists())


class StaffCommandTestCase(StaffTestCase):
    """Run local CLI logic with the real parser, handlers, and private state."""

    owner_server: ClassVar[SharedStaffOwner]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        # The server forks each request with the current test's environment and private files.
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.owner_server = SharedStaffOwner(root)
        cls.addClassCleanup(cls.owner_server.close)

    @cached_property
    @override
    def shared_owner(self) -> SharedStaffOwner:
        return self.owner_server

    @override
    def setUp(self) -> None:
        super().setUp()
        startup = str(CHECKOUT / "scripts/lib/python_startup")
        _ = self.enterContext(cast(AbstractContextManager[object], mock.patch.dict(os.environ, {
            **fixture_git_environment(self.root),
            "GIT_CONFIG_SYSTEM": os.devnull,
            # The fake owner starts outside the checkout and imports test support.
            "PYTHONPATH": os.pathsep.join(filter(None, (startup, os.environ.get("PYTHONPATH", "")))),
            "ROSTER_RUN_ROOT": str(self.root / "unit"),
            "UNIT_RUN_ROOT": str(self.root / "unit"),
            "SCRATCH_ROOT": str(self.root / "scratch"),
        }, clear=True)))
        _ = self.enterContext(mock.patch.object(unit_runs, "RUN_ROOT", self.root / "unit"))

    @override
    def cli(self, *arguments: str, code: int = 0) -> subprocess.CompletedProcess[str]:
        result = invoke_cli(staff, lambda: staff.main(list(arguments)), list(arguments),
                            dict(os.environ), CHECKOUT)
        self.assertEqual(result.returncode, code, result.stderr)
        return result

    def agents(self, *arguments: str, code: int = 0) -> subprocess.CompletedProcess[str]:
        with (mock.patch.object(stop_resume, "stop_unit_workers", return_value=[]),
              mock.patch.object(stop_resume, "resume", return_value=stop_resume.ClaudeUp("fixture", "w1:p1", "claude2")),
              mock.patch.object(restart_support, "send_message", return_value={"kind": "sent", "how": "fixture"})):
            result = invoke_cli(shutdown, lambda: shutdown.main(list(arguments)), list(arguments), dict(os.environ), CHECKOUT)
        self.assertEqual(result.returncode, code, result.stderr)
        return result


KILLED_WRITER = """import os, sys
sys.platform = 'linux'
from scripts.production import staff
os.replace = lambda *args, **kwargs: os._exit(73)
staff.ensure('showrunner', name='interrupted', runtime_id='196bcb82-c226-5d2c-8b39-94b20dd50f8d')
"""



def concurrent_ensure(
    ready: Barrier,
    result: Connection,
    kind: staff.Kind,
    name: str,
    parent: staff.StaffId | None,
) -> None:
    """Release both real writer processes together and return an id or failure."""
    with result:
        try:
            _ = ready.wait(timeout=TEST_HANG_GUARD_SECS)
            row = fixture_member(kind, name=name, parent=parent)
            result.send((True, str(row.id)))
        except Exception as error:
            result.send((False, repr(error)))


class StaffKindTests(StaffTestCase):
    def test_unit_process_is_checked_after_staff_file_sync(self) -> None:
        runner = fixture_member("test_showrunner", name="process-owner")
        before = self.staff_file.read_bytes()
        synced = False
        original_sync = os.fsync

        def sync(descriptor: int) -> None:
            nonlocal synced
            original_sync(descriptor)
            if stat.S_ISREG(os.fstat(descriptor).st_mode) and any(
                    self.staff_file.parent.glob(f".{self.staff_file.name}.*")):
                synced = True

        def alive() -> bool:
            return not synced

        process = staff.UnitProcess(199101, 123, local_probe=alive)
        with (mock.patch.object(os, "fsync", side_effect=sync),
              mock.patch.object(pane_reader.HerdrReader, "result", side_effect=AssertionError("staff queried Herdr")),
              self.assertRaisesRegex(staff.StaffRefused, "generation changed")):
            _ = staff.ensure("test_unit", name="process-test", parent=staff.ReportsTo(runner.id),
                             worktree=staff.PresentWorktree(remote.local_machine(), self.root / "unit"),
                             runtime_id=fixture_runtime_id("process-test-unit"), unit_process=process)
        self.assertTrue(synced)
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_production_unit_refuses_a_changed_process_generation(self) -> None:
        runner = fixture_member("showrunner", name="process-parent")
        before = self.staff_file.read_bytes()
        process = staff.UnitProcess(199101, 123, local_probe=lambda: False)
        with self.assertRaisesRegex(staff.StaffRefused, "generation changed"):
            _ = staff.ensure("unit", name="process-director", parent=staff.ReportsTo(runner.id),
                             worktree=staff.PresentWorktree(remote.local_machine(), self.root / "unit"),
                             runtime_id=fixture_runtime_id("process-director"), unit_process=process)
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_peer_unit_admission_proves_the_process_before_the_owner_lock(self) -> None:
        runner = fixture_member("test_showrunner", name="peer-process-owner")
        before = self.staff_file.read_bytes()
        lock_path = self.staff_file.with_name(self.staff_file.name + ".lock")
        process = staff.UnitProcess(199101, 123)
        checks: list[str] = []

        def peer(arguments: list[str], *, machine: str = staff.OWNER_MACHINE) -> object:
            match arguments[0]:
                case "publication-unmanaged":
                    return "unmanaged"
                case "unit-process-proof":
                    self.assertEqual(machine, "mac")
                    self.assertEqual(arguments, ["unit-process-proof", "mac", process.encode()])
                    with lock_path.open("a") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.assertEqual(self.staff_file.read_bytes(), before)
                    checks.append("process")
                    with (mock.patch.object(remote, "local_machine", return_value="mac"),
                          mock.patch.object(staff.UnitProcess, "matches_here", return_value=False),
                          redirect_stderr(io.StringIO()) as errors):
                        self.assertEqual(staff.main([*arguments, "--json"]), 2)
                    raise staff.StaffRefused(errors.getvalue().removeprefix("StaffRefused: ").strip())
                case "ensure":
                    checks.append("admission")
                    with (mock.patch.object(staff, "is_owner", return_value=True),
                          mock.patch.object(remote, "local_machine", return_value=staff.OWNER_MACHINE),
                          redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                        code = staff.main([*arguments, "--json"])
                    if code == 2:
                        raise staff.StaffRefused(errors.getvalue().removeprefix("StaffRefused: ").strip())
                    self.assertEqual(code, 0, errors.getvalue())
                    return cast(object, json.loads(output.getvalue()))
                case _:
                    self.fail(f"unexpected staff command {arguments}")

        with (mock.patch.object(staff, "is_owner", return_value=False),
              mock.patch.object(remote, "local_machine", return_value="mac"),
              mock.patch.object(staff, "_remote", side_effect=peer),
              self.assertRaisesRegex(staff.StaffRefused, "generation changed")):
            _ = staff.ensure("test_unit", name="peer-process", parent=staff.ReportsTo(runner.id),
                             worktree=staff.PresentWorktree("mac", self.root / "peer-unit"),
                             runtime_id=fixture_runtime_id("peer-process-unit"), unit_process=process)
        self.assertEqual(checks, ["admission", "process"])
        self.assertEqual(self.staff_file.read_bytes(), before)

    def assert_staff_unlocked(self) -> None:
        with self.staff_file.with_name(self.staff_file.name + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def peer_unit(self) -> staff.StaffRow:
        runner = fixture_member("test_showrunner", name="peer-parent")
        with mock.patch.object(staff, "_remote", return_value="unmanaged"):
            return fixture_member("test_unit", name="peer-unit", parent=runner.id,
                                  worktree=staff.PresentWorktree("mac", self.root / "peer"))

    def test_interrupted_peer_publication_retries_before_saving_once(self) -> None:
        unit = self.peer_unit()
        started = datetime.now(timezone.utc)
        process = staff.UnitProcess(199101, 123)
        before = self.staff_file.read_bytes()
        checks: list[staff.StaffRow | None] = []

        def peer(arguments: list[str], *, machine: str) -> bool:
            self.assert_staff_unlocked()
            self.assertEqual(arguments, ["unit-process-proof", machine, process.encode()])
            checks.append(staff.local_snapshot().by_id(unit.id))
            if len(checks) == 1:
                raise InterruptedError()
            return len(checks) > 2

        def publish() -> staff.StaffRow:
            return staff.publish_owner(unit, unit.id, "codex", "mac", started_at=started, unit_process=process)

        with mock.patch.object(staff, "_remote", side_effect=peer):
            with self.assertRaises(InterruptedError):
                _ = publish()
            self.assertEqual(self.staff_file.read_bytes(), before)
            with self.assertRaisesRegex(staff.StaffRefused, "generation changed"):
                _ = publish()
            self.assertEqual(self.staff_file.read_bytes(), before)
            saved = publish()
        self.assertEqual(checks, [unit, unit, unit])
        self.assertEqual(saved.ownership, staff.RecordedOwnership(1, "codex", "mac"))
        self.assertEqual(len(saved.owner_receipts), 1)
        self.assertEqual(staff.local_snapshot().by_id(unit.id), saved)

    def test_committed_unit_publication_requires_a_live_process_on_replay(self) -> None:
        unit = self.peer_unit()
        started = datetime.now(timezone.utc)
        process = staff.UnitProcess(199101, 123)

        def publish() -> staff.StaffRow:
            return staff.publish_owner(unit, unit.id, "codex", "mac", started_at=started, unit_process=process)

        with mock.patch.object(staff, "_remote", return_value=True):
            saved = publish()
        with mock.patch.object(staff, "_remote", return_value=False) as peer:
            with self.assertRaises(staff.StaffRefused):
                _ = publish()
            peer.assert_called_once()
            self.assertEqual(staff.local_snapshot().by_id(unit.id), saved)
        updated = staff.set_code_mode(unit.id)
        self.assertNotEqual(saved, updated)
        with mock.patch.object(staff, "_remote", return_value=True) as peer:
            self.assertEqual(publish(), updated)
            peer.assert_called_once()
            with self.assertRaises(staff.StaffRefused):
                _ = staff.publish_owner(unit, unit.id, "codex", "mac", started_at=started,
                                        unit_process=replace(process, generation=124))

    def test_peer_replay_refuses_an_owner_change_during_the_check(self) -> None:
        unit = self.peer_unit()
        started = datetime.now(timezone.utc)
        process = staff.UnitProcess(199101, 123)

        def publish() -> staff.StaffRow:
            return staff.publish_owner(unit, unit.id, "codex", "mac", started_at=started, unit_process=process)

        with mock.patch.object(staff, "_remote", return_value=True):
            saved = publish()

        def change_owner(_arguments: list[str], *, machine: str) -> bool:
            self.assert_staff_unlocked()
            _ = staff.publish_owner(saved, staff.native_id(fixture_runtime_id("replacement")), "codex", machine,
                                    started_at=started)
            return True

        with (mock.patch.object(staff, "_remote", side_effect=change_owner),
              self.assertRaisesRegex(staff.StaffRefused, "owner changed")):
            _ = publish()

    def test_peer_locations_check_once_after_the_remote_location_check(self) -> None:
        runner = fixture_member("test_showrunner", name="peer-parent")
        process = staff.UnitProcess(199101, 123)
        for admission in (True, False):
            with self.subTest(admission=admission):
                name = "peer-admit" if admission else "peer-move"
                location = staff.PresentWorktree("mac", self.root / name)
                identity = staff.native_id(fixture_runtime_id(name))
                if not admission:
                    _ = fixture_member("test_unit", name=name, parent=runner.id, runtime_id=identity)
                before = self.staff_file.read_bytes()
                calls: list[str] = []

                def publish() -> staff.StaffRow:
                    if admission:
                        return staff.ensure("test_unit", name=name, parent=staff.ReportsTo(runner.id),
                                            worktree=location, runtime_id=identity, unit_process=process)
                    return staff.set_worktree(identity, location, expected=staff.WORKTREE_UNFILLED, unit_process=process)

                def peer(arguments: list[str], *, machine: str) -> object:
                    self.assert_staff_unlocked()
                    self.assertEqual(machine, "mac")
                    calls.append(arguments[0])
                    if arguments[0] == "publication-unmanaged":
                        return "unmanaged"
                    self.assertEqual(self.staff_file.read_bytes(), before)
                    if calls.count("unit-process-proof") == 1:
                        raise InterruptedError()
                    return calls.count("unit-process-proof") > 2

                with mock.patch.object(staff, "_remote", side_effect=peer):
                    with self.assertRaises(InterruptedError):
                        _ = publish()
                    self.assertEqual(self.staff_file.read_bytes(), before)
                    with self.assertRaises(staff.StaffRefused):
                        _ = publish()
                    self.assertEqual(self.staff_file.read_bytes(), before)
                    saved = publish()
                self.assertEqual(calls, ["publication-unmanaged", "unit-process-proof"] * 3)
                self.assertEqual(saved.worktree, location)
                self.assertEqual(staff.local_snapshot().by_id(identity), saved)
                with (mock.patch.object(staff, "_remote", side_effect=["unmanaged", False]),
                      self.assertRaises(staff.StaffRefused)):
                    _ = publish()

    def test_peer_reservation_precedes_process_check_outside_staff_lock(self) -> None:
        runner = fixture_member("test_showrunner", name="peer-parent")
        unit = fixture_member("test_unit", name="peer-unit", parent=runner.id)
        location = staff.PresentWorktree("mac", self.root / "peer")
        request = staff.PeerStaffPublication(uuid4(), "mac", (location.path,), self.root, location.path)
        calls: list[str] = []

        def peer(arguments: list[str], *, machine: str) -> object:
            self.assert_staff_unlocked()
            self.assertEqual(machine, request.machine)
            calls.append(arguments[0])
            return str(request.operation) if arguments[0] == "publication-proof" else True

        with (mock.patch.object(staff, "_peer_staff_publication", ContextVar[staff.PeerStaffPublication]("peer", default=request)),
              mock.patch.object(staff, "_remote", side_effect=peer)):
            saved = staff.set_worktree(unit.id, location, expected=unit.worktree,
                                       unit_process=staff.UnitProcess(199101, 123))
        self.assertEqual(calls, ["publication-proof", "unit-process-proof"])
        self.assertEqual(saved.worktree, location)

    def test_peer_locations_refuse_an_owner_change_during_the_check(self) -> None:
        runner = fixture_member("test_showrunner", name="peer-parent")
        process = staff.UnitProcess(199101, 123)
        for admission in (True, False):
            with self.subTest(admission=admission):
                name = "peer-admit" if admission else "peer-move"
                unit = fixture_member("test_unit", name=name, parent=runner.id)
                location = staff.PresentWorktree("mac", self.root / name)
                replacement = staff.native_id(fixture_runtime_id(name + "-replacement"))

                def peer(arguments: list[str], *, machine: str) -> object:
                    self.assertEqual(machine, "mac")
                    if arguments[0] == "publication-unmanaged":
                        return "unmanaged"
                    self.assert_staff_unlocked()
                    if staff.local_snapshot().by_id(unit.id) == unit:
                        _ = staff.update_current_session(unit.current_session, replacement)
                    return True

                with (mock.patch.object(staff, "_remote", side_effect=peer),
                      self.assertRaisesRegex(staff.StaffRefused, "owner changed")):
                    if admission:
                        _ = staff.ensure("test_unit", name=name, parent=unit.parent, runtime_id=unit.current_session,
                                         worktree=location, unit_process=process)
                    else:
                        _ = staff.set_worktree(unit.id, location, expected=unit.worktree, unit_process=process)
                self.assertEqual(staff.local_snapshot().by_id(unit.id), replace(unit, current_session=replacement))

    def test_a_live_codex_start_records_its_owner_and_can_switch_program(self) -> None:
        from scripts.lib import models_registry

        machine, started = remote.local_machine(), datetime.now(timezone.utc)
        runner = fixture_member("showrunner", name="live-runner")
        worktree = staff.PresentWorktree(machine, self.root / "live-unit")
        members = (fixture_member("producer", name="live-producer"), runner,
                   fixture_member("unit", name="live-unit", parent=runner.id, worktree=worktree))
        for member in members:
            with self.subTest(kind=member.kind):
                before = self.staff_file.read_bytes()
                self.assertEqual(staff.publish_owner(member, member.current_session, "claude", machine, started_at=started), member)
                self.assertEqual(self.staff_file.read_bytes(), before)

                process = staff.UnitProcess(199101, 123, local_probe=lambda: True) if member.kind == "unit" else None
                saved = staff.publish_owner(member, member.current_session, "codex", machine,
                                            started_at=started, unit_process=process)
                self.assertEqual(saved, replace(member, ownership=staff.RecordedOwnership(1, "codex", machine)))
                self.assertEqual(staff.publish_owner(saved, saved.current_session, "codex", machine,
                                                     started_at=started, unit_process=process), saved)
                self.assertEqual(models_registry.member_family(saved), "codex")
                self.assertEqual(staff.resolve_owner(staff.local_snapshot(), saved.id), staff.LegacyOwner(saved))

                replacement = staff.native_id(fixture_runtime_id(f"{member.name}-codex"))
                changed = staff.update_current_session(saved.current_session, replacement, expected_owner=saved,
                                                       owner_start=staff.NativeOwnerStart("codex", machine, started))
                self.assertEqual(changed.ownership, staff.RecordedOwnership(2, "codex", machine))
                saved = changed

                fenced = staff.fence_switch_owner(staff.record_switch_source(saved, "codex", machine, started_at=started))
                session = staff.native_id(fixture_runtime_id(f"{member.name}-claude"))
                switched = staff.publish_switch_owner(fenced, session, staff.NativeOwnerStart("claude", machine, started),
                                                      home=staff.SessionHome(self.root / ".claude2"))
                ended = staff.end_live_switch(switched)
                self.assertEqual((ended.current_session, ended.ownership), (session, staff.LegacyOwnership()))
                self.assertEqual(models_registry.member_family(ended), "claude")

    def test_a_live_worker_start_on_codex_records_no_owner(self) -> None:
        machine, started = remote.local_machine(), datetime.now(timezone.utc)
        runner = fixture_member("showrunner", name="live-runner")
        unit = fixture_member("unit", name="live-parent", parent=runner.id)
        worker = fixture_member("worker", name="live-worker", parent=unit.id)
        before = self.staff_file.read_bytes()
        self.assertEqual(staff.publish_owner(worker, worker.current_session, "codex", machine, started_at=started), worker)
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_unit_owner_publication_rechecks_after_admission(self) -> None:
        runner = fixture_member("test_showrunner", name="pending-process-owner")
        machine = remote.local_machine()
        unit = staff.ensure("test_unit", name="pending-process", parent=staff.ReportsTo(runner.id),
                            worktree=staff.PresentWorktree(machine, self.root / "worktree"),
                            runtime_id=fixture_runtime_id("pending-process"))
        before = self.staff_file.read_bytes()
        process = staff.UnitProcess(199101, 123, local_probe=lambda: False)
        with self.assertRaisesRegex(staff.StaffRefused, "generation changed"):
            _ = staff.publish_owner(unit, unit.current_session, "codex", machine, started_at=datetime.now(timezone.utc),
                                    unit_process=process)
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_test_kinds_round_trip_in_the_staff_file(self) -> None:
        producer = staff.ensure("producer", name="i1716-private-11-producer",
                                runtime_id=fixture_runtime_id("i1716-private-11-producer"))
        showrunner = fixture_member(
            "test_showrunner", name="i1716-private-11-showrunner",
            doc=staff.LiveDoc("natedev", self.root / "production.md"),
            showrunner_log=staff.ShowrunnerLog(Path("log.md")),
        )
        unit = staff.ensure(
            "unit", name="i1716-private-11-models", parent=staff.ReportsTo(showrunner.id),
            worktree=staff.PresentWorktree("natedev", self.root / "unit"),
            unit_type="merge", runtime_id=fixture_runtime_id("i1716-private-11-models"),
        )
        worker = fixture_member("test_worker", name="i1716-private-11-worker", parent=unit.id)

        record = staff.authority_snapshot()
        for row in (producer, showrunner, unit, worker):
            with self.subTest(kind=row.kind):
                self.assertEqual(record.by_id(row.id), row)
                self.assertEqual(record.find(kind=row.kind), [row])
        self.assertEqual((producer.kind, showrunner.kind, unit.kind, worker.kind),
                         ("test_producer", "test_showrunner", "test_unit", "test_worker"))
        self.assertEqual(record.children(showrunner.id, "unit"), [unit])
        self.assertEqual(record.children(unit.id, "worker"), [worker])
        self.assertEqual(record.owner_of(worker.id), unit)
        self.assertEqual(unit.unit_type, staff.UnitDetails("merge"))
        for kind in ("producer", "showrunner", "unit", "worker"):
            self.assertEqual(record.find(kind=kind), [])

    def test_prefixed_live_kinds_keep_their_parent_and_document_job(self) -> None:
        live = fixture_member("showrunner", name="live")
        prefix = "i1716-legacy"
        producer = fixture_member("test_producer", name=f"{prefix}-producer")
        runner = fixture_member("test_showrunner", name=f"{prefix}-runner")
        unit = fixture_member("test_unit", name=f"{prefix}-unit", parent=runner.id)
        native = staff.native_id(fixture_runtime_id(f"{prefix}-worker"))
        worker = staff.publish_document_job(producer, native, f"{prefix}-worker",
            staff.SessionHome(self.root), staff.NativeOwnerStart("codex", "natedev", datetime.now(timezone.utc)),
            f"{prefix}-job", "designer")
        producer = replace(producer, kind="producer")
        runner = replace(runner, kind="showrunner", parent=staff.ReportsTo(live.id))
        unit = replace(unit, kind="unit")
        worker = replace(worker, kind="worker")
        saved = (live, producer, runner, unit, worker)
        _ = self.write_document({"schema": 2, "rows": [row.to_json() for row in saved]})

        record = staff.local_snapshot()
        self.assertCountEqual([row.to_json() for row in record.rows], [row.to_json() for row in saved])
        self.assertCountEqual(record.find(kind="showrunner"), (live, runner))
        [recorded_worker] = record.find(kind="worker")
        self.assertEqual(recorded_worker.job_binding, worker.job_binding)
        self.assertEqual(staff.resolve_owner(record, worker.id), staff.LegacyOwner(recorded_worker))
        self.assertIsInstance(staff.resolve_document_job(record, worker.current_session), staff.NoDocumentJob)
        added = fixture_member("showrunner", name="another-live")
        written = cast(dict[str, list[dict[str, object]]], json.loads(self.staff_file.read_text(encoding="utf-8")))
        self.assertCountEqual(written["rows"], [row.to_json() for row in (*saved, added)])
        self.assertCountEqual(staff.local_snapshot().rows, (*record.rows, added))

    def test_rename_preserves_pending_delivery_for_a_test_member(self) -> None:
        member = fixture_member("test_showrunner", name="i1716-fixture-scheduled")
        _ = staff.publish_owner(member, member.current_session, "codex", "natedev",
                                started_at=datetime.now(timezone.utc))
        owner = staff.resolve_owner(staff.local_snapshot(), member.id)
        assert isinstance(owner, staff.StaffOwner)
        reservation = staff.reserve_delivery(owner, "fixture-delivery")
        assert isinstance(reservation, staff.DeliveryReservation)
        self.assertTrue(staff.start_delivery(reservation))
        before = staff.local_snapshot().by_id(member.id)
        assert before is not None
        self.assertIn("fixture-delivery", before.pending_deliveries)
        renamed = staff.rename(member.id, "fixture-renamed-scheduled")
        self.assertEqual(renamed.pending_deliveries, before.pending_deliveries)
        self.assertEqual(staff.local_snapshot().by_id(member.id), renamed)

    def test_admission_reuses_the_stored_kind_of_an_existing_member(self) -> None:
        live = fixture_member("showrunner", name="live-runner")
        live = staff.rename(live.id, "i1716-live-runner")
        test = fixture_member("test_showrunner", name="renamed-test-runner")
        for member in (live, test):
            with self.subTest(kind=member.kind):
                admitted = staff.ensure("showrunner", name=member.name)
                self.assertEqual((admitted.id, admitted.kind), (member.id, member.kind))

    def test_profile_rename_recovery_checks_both_stored_kinds(self) -> None:
        live = staff.rename(fixture_member("showrunner", name="fixture-live").id, "i1716-fixture-live")
        test = fixture_member("test_showrunner", name="fixture-test")
        with mock.patch.object(staff, "_profile_receipts", return_value=[]) as receipts:
            self.assertIsNone(staff.pending_profile_rename(live.name, "i1716-destination"))
            receipts.assert_called_once_with()
            receipts.reset_mock()
            self.assertIsNone(staff.pending_profile_rename(test.name, "fixture-destination"))
            receipts.assert_called_once_with()


class NativeRuntimeIdentityTests(StaffCommandTestCase):
    def test_live_pid_without_registry_does_not_read_process_environment(self) -> None:
        pid = os.getpid()
        registry = session_records.sessions_dir() / f"{pid}.json"
        with (mock.patch.object(session_records, "process_start", return_value="fixture-start"),
              mock.patch.object(Path, "exists", autospec=True, return_value=False) as exists,
              mock.patch("scripts.herdr.pane_reader.process_environment") as process_environment):
            self.assertEqual(staff.runtime_id(pid), "")
        exists.assert_called_once_with(registry)
        process_environment.assert_not_called()

    def test_older_writer_unit_type_on_other_kinds_is_removed(self) -> None:
        runner, _, worker = self.tree()
        producer = fixture_member("producer", name="producer")
        for row in (runner, worker, producer):
            for value in ("merge", None, {"future": "type"}):
                with self.subTest(kind=row.kind, value=value):
                    decoded = staff.StaffRow.from_json({**row.to_json(), "unit_type": value})
                    self.assertEqual(decoded, row)
                    self.assertNotIn("unit_type", decoded.to_json())
                    self.assertNotIn("unit_type", decoded.unknown_fields)
        document = cast(dict[str, object], json.loads(self.staff_file.read_text()))
        rows = cast(list[dict[str, object]], document["rows"])
        next(item for item in rows if item["id"] == runner.id)["unit_type"] = "merge"
        self.write_json(self.staff_file, document)
        self.assertEqual(staff.by_id(runner.id), runner)
        renamed = staff.rename(runner.id, "renamed")
        self.assertNotIn("unit_type", renamed.to_json())
        saved = cast(dict[str, object], json.loads(self.staff_file.read_text()))
        self.assertNotIn("unit_type", next(item for item in cast(list[dict[str, object]], saved["rows"])
                                         if item["id"] == runner.id))

    def test_unit_details_have_distinct_variants(self) -> None:
        runner, unit, _ = self.tree()
        self.assertIsInstance(runner.unit_type, staff.NotUnit)
        self.assertEqual(unit.unit_type, staff.UnitDetails("direct"))
        self.assertNotIn("__post_init__", staff.StaffRow.__dict__)

    def test_demotion_selects_unit_type_locally_and_remotely(self) -> None:
        parent, unit, _ = self.tree()
        location = staff.PresentWorktree("natedev", self.root / "typed-unit")
        doc = staff.LiveDoc("natedev", self.root / "typed-production.md")
        for machine in ("natedev", "mac"):
            for unit_type in staff.UNIT_TYPES:
                with self.subTest(machine=machine, unit_type=unit_type), self.machine(machine):
                    promoted = staff.promote_unit(unit.id, name=unit.name, parent=parent.id, doc=doc)
                    self.assertNotIn("unit_type", promoted.to_json())
                    demoted = staff.change_director(unit.id,
                        staff.UnitRole(unit.name, parent.id, location, unit_type=unit_type))
                    self.assertEqual(demoted.to_json()["unit_type"], unit_type)
                    self.assertEqual(staff.unit_command(demoted), f"/unit:{unit_type}")

    def test_unit_types_round_trip_and_select_commands(self) -> None:
        _, unit, _ = self.tree()
        for unit_type in staff.UNIT_TYPES:
            with self.subTest(unit_type=unit_type):
                typed = replace(unit, unit_type=staff.UnitDetails(unit_type))
                decoded = staff.StaffRow.from_json(typed.to_json())
                self.assertEqual(decoded, typed)
                self.assertEqual(decoded.to_json()["unit_type"], unit_type)
                self.assertNotIn("unit_type", decoded.unknown_fields)
                self.assertEqual(staff.unit_command(decoded), f"/unit:{unit_type}")

    def test_code_mode_mark_sets_clears_and_round_trips(self) -> None:
        runner, unit, worker = self.tree()
        producer = fixture_member("producer", name="code-mode-producer")
        for row in (unit, runner):
            with self.subTest(kind=row.kind):
                self.assertNotIn("code_mode", row.to_json())
                marked = staff.set_code_mode(row.id)
                self.assertEqual(marked.code_mode, staff.CodeMode())
                self.assertIs(marked.to_json()["code_mode"], True)
                self.assertEqual(staff.StaffRow.from_json(marked.to_json()), marked)
                self.assertEqual(staff.authority_snapshot().by_id(row.id), marked)
                self.assertEqual(staff.set_code_mode(row.id), marked)
                cleared = staff.clear_code_mode(row.id)
                self.assertEqual(cleared.code_mode, staff.NoCodeMode())
                self.assertNotIn("code_mode", cleared.to_json())
                self.assertEqual(staff.authority_snapshot().by_id(row.id), cleared)
                self.assertEqual(staff.clear_code_mode(row.id), cleared)
        for row in (producer, worker):
            with self.subTest(kind=row.kind):
                with self.assertRaises(staff.StaffRefused):
                    _ = staff.set_code_mode(row.id)
                with self.assertRaisesRegex(staff.StaffRefused, "clear-code-mode requires a unit or showrunner"):
                    _ = staff.clear_code_mode(row.id)
                with self.assertRaisesRegex(staff.StaffRefused, "cannot hold code_mode"):
                    _ = replace(row, code_mode=staff.CodeMode()).to_json()
        for row, value in ((unit, False), (unit, "yes"), (runner, False), (producer, True), (worker, True)):
            with (self.subTest(kind=row.kind, value=value),
                  self.assertRaisesRegex(staff.StaffUnreadable, "invalid code_mode")):
                _ = staff.StaffRow.from_json({**row.to_json(), "code_mode": value})

    def test_old_unit_defaults_to_direct_and_writes_the_type_on_change(self) -> None:
        _, unit, _ = self.tree()
        document = cast(dict[str, object], json.loads(self.staff_file.read_text()))
        fields = next(row for row in cast(list[dict[str, object]], document["rows"]) if row["id"] == unit.id)
        _ = fields.pop("unit_type", None)
        self.write_json(self.staff_file, document)
        decoded = staff.by_id(unit.id)
        assert decoded is not None
        self.assertEqual(decoded.unit_type, staff.UnitDetails("direct"))
        changed = staff.rename(unit.id, "renamed")
        self.assertEqual(changed.to_json()["unit_type"], "direct")
        self.assertIn('"unit_type": "direct"', self.staff_file.read_text())

    def test_invalid_unit_type_is_unreadable(self) -> None:
        _, unit, _ = self.tree()
        for value in ("unknown", "", None, 1, list[object](), dict[str, object]()):
            with self.subTest(value=value), self.assertRaisesRegex(staff.StaffUnreadable, "unit_type"):
                _ = staff.StaffRow.from_json({**unit.to_json(), "unit_type": value})

    def test_other_kinds_drop_stored_unit_type_and_refuse_admission_type(self) -> None:
        runner, _, worker = self.tree()
        producer = fixture_member("producer", name="producer")
        for row in (runner, worker, producer):
            with self.subTest(kind=row.kind):
                self.assertNotIn("unit_type", row.to_json())
                decoded = staff.StaffRow.from_json({**row.to_json(), "unit_type": "direct"})
                self.assertNotIn("unit_type", decoded.to_json())
                with self.assertRaisesRegex(staff.StaffRefused, "unit_type"):
                    _ = staff.ensure(row.kind, name=row.name, parent=row.parent, unit_type="merge")
                with self.assertRaises(staff.StaffRefused):
                    _ = staff.unit_command(row)

    def test_mac_admission_preserves_unit_type_and_refuses_conflicts(self) -> None:
        runner, _, _ = self.tree()
        with self.machine("mac"):
            typed = staff.ensure("unit", name="merges", parent=staff.ReportsTo(runner.id),
                runtime_id=fixture_runtime_id("merge-director"), unit_type="merge")
            self.assertEqual(typed.unit_type, staff.UnitDetails("merge"))
            self.assertEqual(staff.ensure("unit", name=typed.name, parent=typed.parent), typed)
            with self.assertRaisesRegex(staff.StaffRefused, "unit_type"):
                _ = staff.ensure("unit", name=typed.name, parent=typed.parent, unit_type="style")
        self.assertEqual(staff.by_id(typed.id), typed)


    def test_old_row_keeps_unknown_role_and_home_absent(self) -> None:
        _, unit, member = self.tree()
        value = member.to_json()
        self.assertNotIn("role", value)
        self.assertNotIn("home", value)
        decoded = staff.StaffRow.from_json(value)
        self.assertEqual(decoded.to_json(), value)
        self.assertEqual(staff.snapshot().by_id(member.id), decoded)
        before = self.staff_file.read_bytes()
        with redirect_stderr(io.StringIO()):
            staff._transaction(lambda rows: None)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(self.staff_file.read_bytes(), before)
        for machine in ("natedev", "mac"):
            row = fixture_worker(f"home-{machine}", unit.id)
            initial = self.root / f"{machine}-initial-home"
            newer = self.root / f"{machine}-newer-home"
            with self.subTest(machine=machine), self.machine(machine):
                for requested, flags, expected in ((initial, ("--only-unknown",), initial),
                                                   (newer, ("--only-unknown",), initial),
                                                   (newer, (), newer)):
                    with self.subTest(requested=requested, flags=flags):
                        before_home = self.staff_state()
                        result = self.cli("set-home", row.id, str(requested), *flags, "--json")
                        changed = replace(row, home=staff.SessionHome(expected))
                        self.assertEqual(json.loads(result.stdout), changed.to_json())
                        self.assertEqual(staff.by_id(row.id), changed)
                        if requested == newer and flags:
                            self.assertEqual(self.staff_state(), before_home)
        self.assertTrue(any("--only-unknown" in command for command in self.ssh_commands()))

    def test_run_pointer_edits_preserve_other_fields_and_a_newer_run(self) -> None:
        _, unit, _ = self.tree()
        old = self.root / "old-run"
        new = self.root / "new-run"
        cases = (
            ("set", old, staff.OpenRun(old)),
            ("clear", self.root / "other-run", staff.OpenRun(old)),
            ("set", new, staff.OpenRun(new)),
            ("clear", old, staff.OpenRun(new)),
            ("clear", new / ".." / "new-run", staff.NoRun()),
            ("clear", new, staff.NoRun()),
        )
        self.assertIsInstance(unit.run, staff.NoRun)
        self.assertNotIn("run", unit.to_json())
        for action, path, expected in cases:
            with self.subTest(action=action, path=path):
                result = (staff.set_run(unit.id, staff.OpenRun(path)) if action == "set"
                          else staff.clear_run(unit.id, path))
                self.assertEqual(result, replace(unit, run=expected))
                self.assertEqual(staff.local_by_current_session(unit.current_session), result)
                self.assertEqual(staff.StaffRow.from_json(result.to_json()), result)
                self.assertEqual(staff.by_id(unit.id), result)
                if isinstance(expected, staff.OpenRun):
                    self.assertEqual(result.to_json()["run"], str(expected.path))
                else:
                    self.assertNotIn("run", result.to_json())

    def test_run_pointer_cli_uses_the_current_session_and_reports_missing_rows(self) -> None:
        _, unit, _ = self.tree()
        current = staff.native_id(fixture_runtime_id("run-current"))
        unit = staff.update_current_session(unit.current_session, current)
        run = self.root / "run"
        for verb, expected in (("set-run", staff.OpenRun(run)), ("clear-run", staff.NoRun())):
            with self.subTest(verb=verb):
                _ = self.cli(verb, current, str(run))
                self.assertEqual(staff.by_id(unit.id), replace(unit, run=expected))
                result = self.cli(verb, unit.id, str(run), code=1)
                self.assertEqual(len(result.stderr.splitlines()), 1)

    def test_staff_admission_does_not_read_pane_publications(self) -> None:
        from scripts.herdr import pane_launch

        _, parent, member = self.tree()
        with mock.patch.object(pane_launch, "staff_admitted", wraps=pane_launch.staff_admitted) as publication:
            _ = staff.ensure("producer", name="TEST-no-pane-read", runtime_id=fixture_runtime_id("TEST-no-pane-read"))
            _ = staff.ensure_worker(staff.native_id(fixture_runtime_id("TEST-no-worker-pane-read")), "TEST-new", parent.id)
            _ = staff.update_current_session(member.current_session, staff.native_id(fixture_runtime_id("TEST-next-native")))
        publication.assert_not_called()

    def test_invalid_role_and_home_preserve_the_staff_file_and_raw_values(self) -> None:
        runner, _, member = self.tree()
        document = cast(dict[str, object], json.loads(self.staff_file.read_text()))
        rows = cast(list[dict[str, object]], document["rows"])
        fields = next(row for row in rows if row["id"] == member.id)
        fields.update(role="future-worker-role", home="relative-home")
        self.write_json(self.staff_file, document)
        with redirect_stderr(io.StringIO()) as errors:
            record = staff.snapshot()
        current = record.by_id(member.id)
        assert current is not None
        self.assertIsInstance(current.role, staff.WorkerRoleUnknown)
        self.assertIsInstance(current.home, staff.HomeUnknown)
        self.assertEqual(current.unknown_fields, {"role": "future-worker-role", "home": "relative-home"})
        self.assertEqual(current.to_json(), fields)
        self.assertEqual(record.by_id(runner.id), runner)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        with redirect_stderr(io.StringIO()):
            _ = staff.rename(member.id, "TEST-renamed")
        saved_document = cast(dict[str, object], json.loads(self.staff_file.read_text()))
        saved_rows = cast(list[dict[str, object]], saved_document["rows"])
        saved = next(row for row in saved_rows if row["id"] == member.id)
        self.assertEqual(saved, {**fields, "name": "TEST-renamed"})

    def test_running_claude_registry_identifies_a_worker_before_its_first_transcript(self) -> None:
        runner = fixture_member("showrunner", name="sdlc")
        unit = fixture_member("unit", name="models", parent=runner.id)
        native = staff.native_id(fixture_runtime_id("claude-before-first-message"))
        worker = staff.ensure_worker(native, "impl", unit.id)
        registry = Path(os.environ["NOTIFIER_SESSIONS_DIR"]) / f"{os.getpid()}.json"
        _ = registry.write_text(json.dumps({
            "pid": os.getpid(), "sessionId": native, "name": worker.name,
            "messagingSocketPath": "", "procStart": sessions.process_start(os.getpid()), "updatedAt": 1,
        }))
        self.assertEqual(sessions.transcript_locations(native), [])
        self.assertEqual(staff.backend(worker), staff.ClaudeBackend())
        registry.unlink()
        self.assertIsInstance(staff.backend(worker), staff.BackendUnavailable)

    def test_codex_backend_requires_the_recorded_home_to_hold_the_transcript(self) -> None:
        runner = fixture_member("showrunner", name="sdlc")
        unit = fixture_member("unit", name="models", parent=runner.id)
        shared = Path.home() / ".codex" / "sessions"
        shared.mkdir(parents=True)
        numbered = Path.home() / ".codex1"
        numbered.mkdir()
        (numbered / "sessions").symlink_to(shared, target_is_directory=True)
        absent = Path.home() / ".codex2"
        absent.mkdir()
        sibling = Path.home() / ".codex3"
        sibling.mkdir()
        (sibling / "sessions").symlink_to(shared, target_is_directory=True)
        expected_backends: dict[staff.StaffId, staff.CodexBackend] = {}
        for label, home, expected in (
            ("recorded", staff.SessionHome(numbered), staff.CodexBackend(numbered)),
            ("shared", staff.SessionHome(sibling), staff.CodexBackend(sibling)),
            ("unknown", staff.HomeUnknown(), staff.BACKEND_UNAVAILABLE),
            ("absent", staff.SessionHome(absent), staff.BACKEND_UNAVAILABLE),
        ):
            with self.subTest(home=label):
                native = staff.native_id(fixture_runtime_id(label))
                row = staff.ensure_worker(native, label, unit.id)
                transcript = shared / f"{native}.jsonl"
                transcript.touch()
                if isinstance(home, staff.SessionHome):
                    row = staff.set_home(row.id, home)
                if isinstance(expected, staff.CodexBackend):
                    expected_backends[row.id] = expected
                with mock.patch.dict(os.environ, {"CODEX_HOME": str(shared.parent)}):
                    for compressed in (False, True):
                        with self.subTest(compressed=compressed):
                            if compressed:
                                _ = compressed_copy(transcript)
                            with mock.patch.object(transcripts, "transcript_stems", wraps=transcripts.transcript_stems) as listed:
                                self.assertEqual(staff.backend(row), expected)
                                backends = staff.local_snapshot().backends
                                self.assertEqual(backends.get(row.id, staff.BACKEND_UNAVAILABLE), expected)
                            self.assertEqual(dict(backends), expected_backends)
                            self.assertEqual(
                                [cast(Path, call.args[0]).resolve() for call in listed.call_args_list].count(shared),
                                2,
                            )

    def test_agent_environment_removes_launch_and_editor_configuration(self) -> None:
        environment = {"MODELS_LAUNCH_CONFIGURATION": "launch-generation",
                       "MODELS_REGISTRY_EDIT_BASE": "editor-generation", "KEEP": "agent-value"}
        self.assertEqual(staff.child_environment(environment), {"KEEP": "agent-value"})
        self.assertEqual(environment["MODELS_LAUNCH_CONFIGURATION"], "launch-generation")
        self.assertEqual(environment["MODELS_REGISTRY_EDIT_BASE"], "editor-generation")

    def test_worker_rename_cli_keeps_identity_for_each_backend_and_holder(self) -> None:
        from scripts.production.rename_test_support import RenameDisplays

        runner, unit, _ = self.tree()
        for backend in ("claude", "codex"):
            for holder in (runner, unit):
                for live in (False, True):
                    with self.subTest(backend=backend, holder=holder.kind, live=live):
                        name = f"cli-{backend}-{holder.kind}-{'live' if live else 'stopped'}"
                        worker = fixture_worker(name, holder.id)
                        worker = staff.update_current_session(worker.current_session,
                            staff.native_id(fixture_runtime_id(name + "-current")))
                        displays = RenameDisplays(worker, live=live, backend=backend)
                        arguments = ["rename", worker.id, "--name", name + "-renamed", "--json"]
                        with displays.installed():
                            result = invoke_cli(staff, lambda: staff.main(arguments), arguments, dict(os.environ), self.root)
                            self.assertEqual(result.returncode, 0, result.stderr)
                            renamed = staff.StaffRow.from_json(cast(object, json.loads(result.stdout)))
                            self.assertEqual(renamed, replace(worker, name=name + "-renamed"))
                            before = self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns
                            rerun = invoke_cli(staff, lambda: staff.main(arguments), arguments, dict(os.environ), self.root)
                        self.assertEqual(rerun.returncode, 0, rerun.stderr)
                        self.assertIn("unchanged", rerun.stderr)
                        self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), before)
                        self.assertEqual(displays.commands,
                                         [("pane", "rename", "probe-pane", worker_panes.agent_name(holder, renamed.name))] if live else [])
                        self.assertEqual(displays.tab, "previous")
                        self.assertEqual(staff.by_id(holder.id), holder)


    def test_worker_rename_keeps_identity_for_each_backend_and_holder(self) -> None:
        from scripts.production.rename_test_support import RenameDisplays

        runner, unit, _ = self.tree()
        for backend in ("claude", "codex"):
            for holder in (runner, unit):
                for live in (False, True):
                    with self.subTest(backend=backend, holder=holder.kind, live=live):
                        name = f"{backend}-{holder.kind}-{'live' if live else 'stopped'}"
                        worker = fixture_worker(name, holder.id)
                        current = staff.native_id(fixture_runtime_id(name + "-current"))
                        worker = staff.update_current_session(worker.current_session, current)
                        displays = RenameDisplays(worker, live=live, backend=backend)
                        layout = self.root / (name + "-layout.json")
                        self.write_json(layout, {"row_id": worker.id, "terminal_id": "probe-terminal"})
                        before = layout.read_bytes(), layout.stat().st_mtime_ns
                        with displays.installed():
                            renamed = staff.rename(worker.id, name + "-renamed")
                            self.assertEqual(renamed, replace(worker, name=name + "-renamed"))
                            self.assertEqual(displays.pane, worker_panes.agent_name(holder, renamed.name) if live else "previous")
                            settled = self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns
                            self.assertEqual(staff.rename(worker.id, renamed.name), renamed)
                        self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), settled)
                        self.assertEqual((layout.read_bytes(), layout.stat().st_mtime_ns), before)
                        self.assertEqual(displays.commands,
                                         [("pane", "rename", "probe-pane", worker_panes.agent_name(holder, renamed.name))] if live else [])
                        self.assertEqual(displays.tab, "previous")
                        self.assertEqual(staff.by_id(holder.id), holder)


    def test_guarded_cli_adds_a_producer_without_a_parent_and_reads_its_locations(self) -> None:
        identity = fixture_runtime_id("morty-agent")
        for field, state in (("worktree", "present"), ("doc", "live")):
            with self.subTest(field=field):
                self.staff_file.unlink(missing_ok=True)
                result = self.cli("ensure", "producer", "--name", "morty", "--runtime-id", identity,
                                  "--" + field, "natedev", str(self.root / "morty"), state, "--json")
                payload = cast(object, json.loads(result.stdout))
                row = staff.StaffRow.from_json(payload)
                self.assertEqual((row.id, row.current_session, row.kind, row.name, row.parent),
                                 (identity, identity, "producer", "morty", staff.StaffRoot()))
                self.assertEqual(staff.snapshot().rows, (row,))
                self.assertEqual(staff.by_path("morty"), row)
                shown = self.cli("show", "--kind", "producer")
                self.assertIn("morty", shown.stdout)
                self.assertIn("producer", shown.stdout)
                self.assertEqual(staff.StaffRow.from_json(row.to_json()), row)

    def test_unit_lookup_keeps_exact_removed_worktrees_and_ignores_showrunners(self) -> None:
        runner, unit, _ = self.tree()
        location = self.root / "retired"
        unit = staff.set_worktree(unit.id, staff.RemovedWorktree("natedev", location), expected=unit.worktree)
        record = staff.snapshot()
        self.assertEqual(record.unit_by_worktree("natedev", location), unit)
        self.assertIsNone(record.unit_by_worktree("mac", location))
        self.assertIsNone(record.unit_by_worktree("natedev", location / "src"))
        self.assertIsNone(record.by_worktree("natedev", location))
        self.assertIsNone(record.unit_by_worktree("natedev", self.root))
        self.assertEqual(record.by_id(runner.id), runner)

    def test_a_present_worktree_wins_over_a_removed_worktree_in_either_order(self) -> None:
        runner, unit, _ = self.tree()
        location = self.root / "reused"
        removed = replace(unit, worktree=staff.RemovedWorktree("natedev", location))
        present = replace(unit, id=runner.id, worktree=staff.PresentWorktree("natedev", location))
        for rows in ((removed, present), (present, removed)):
            with self.subTest(rows=rows):
                self.assertEqual(staff.StaffSnapshot(rows).unit_by_worktree("natedev", location), present)

    def test_the_latest_removed_worktree_wins_for_a_reused_path(self) -> None:
        runner, unit, _ = self.tree()
        location = self.root / "reused"
        older = replace(unit, worktree=staff.RemovedWorktree("natedev", location))
        newer = replace(older, id=runner.id)
        self.assertEqual(staff.StaffSnapshot((older, newer)).unit_by_worktree("natedev", location), newer)

    def test_the_latest_present_worktree_wins_for_a_reused_path(self) -> None:
        runner, unit, _ = self.tree()
        location = self.root / "reused"
        older = replace(unit, worktree=staff.PresentWorktree("natedev", location))
        newer = replace(older, id=runner.id)
        self.assertEqual(staff.StaffSnapshot((older, newer)).unit_by_worktree("natedev", location), newer)

    def test_schema_two_decoder_keeps_native_sessions_and_wire_parent_fields(self) -> None:
        owner = fixture_runtime_id("stored-owner")
        unit = fixture_runtime_id("stored")
        current = fixture_runtime_id("stored-unit-after-clear")
        rows: list[dict[str, object]] = [
            {"id": owner, "kind": "showrunner", "name": "owner", "parent": None,
             "current_session": owner},
            {"id": unit, "kind": "unit", "name": "member", "parent": owner,
             "current_session": current,
             "worktree": {"machine": "mac", "path": str(self.root / "member"), "state": "removed"}},
        ]
        before = self.write_document({"schema": 2, "rows": rows, "pending_retire": [unit]})
        record = staff.snapshot()
        self.assertEqual(record.schema, 2)
        self.assertEqual([row.to_json() for row in record.rows], [rows[0], {**rows[1], "unit_type": "direct"}])
        self.assertEqual(record.pending_retire, (unit,))
        self.assertIsNone(record.by_current_session(unit))
        self.assertEqual(record.by_current_session(current), record.by_id(staff.StaffId(unit)))
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_worker_name_checks_shape_without_requiring_a_role_suffix(self) -> None:
        for name in ("impl2", "reader", "one.two-three_4", "astra"):
            with self.subTest(name=name):
                self.assertEqual(staff.WorkerName.parse(name).value, name)
        for name in ("", ".", "..", "bad worker", "bad/worker", "bad\nworker"):
            with self.subTest(name=name), self.assertRaises(staff.StaffRefused):
                _ = staff.WorkerName.parse(name)

    def test_new_members_use_only_the_native_id_supplied_by_the_backend(self) -> None:
        runner_id = "00000000-0000-4000-8000-000000000001"
        unit_id = "00000000-0000-4000-8000-000000000002"
        thread_id = "019b3a40-4250-7000-8000-000000000003"
        runner = staff.ensure("showrunner", name="demo", runtime_id=runner_id)
        unit = staff.ensure("unit", name="models", parent=staff.ReportsTo(runner.id), runtime_id=unit_id)
        worker = staff.ensure_worker(staff.native_id(thread_id), "impl", unit.id)
        self.assertEqual([runner.id, unit.id, worker.id], [runner_id, unit_id, thread_id])
        self.assertEqual([runner.current_session, unit.current_session, worker.current_session],
                         [runner_id, unit_id, thread_id])
        self.assertEqual([unit.parent, worker.parent], [staff.ReportsTo(staff.StaffId(runner_id)), staff.ReportsTo(staff.StaffId(unit_id))])
        self.assertEqual(staff.by_id(staff.StaffId(thread_id)), worker)
        before = self.staff_file.read_bytes()
        with self.assertRaisesRegex(staff.StaffRefused, "invalid native runtime id"):
            _ = staff.ensure_worker(staff.StaffId(""), "unstarted", unit.id)
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_removing_a_worker_refuses_its_live_native_session_and_names_that_session(self) -> None:
        _, _, worker = self.tree()
        _ = self.session_record(worker.id, worker.name)
        before = self.staff_file.read_bytes()
        with mock.patch.object(session_records, "session_liveness", return_value=sessions.LiveSessionProcess(os.getpid())):
            with self.assertRaisesRegex(staff.StaffRefused, worker.id):
                _ = staff.retire(worker.id)
        self.assertEqual(self.staff_file.read_bytes(), before)
        self.assertEqual(staff.by_id(worker.id), worker)

    def test_removing_a_worker_removes_its_id_from_the_restart_record(self) -> None:
        from scripts.agents import shutdown_record

        _, unit, worker = self.tree()
        shutdown_record.save([str(unit.id), str(worker.id)])
        with mock.patch.object(session_records, "session_liveness", return_value=sessions.SessionNotLive()):
            self.assertEqual(staff.retire(worker.id), worker)
        self.assertEqual(shutdown_record.read(), [str(unit.id)])

    def test_removing_a_member_removes_its_failed_start_record(self) -> None:
        from scripts.agents import shutdown_failures

        _, unit, worker = self.tree()
        for member in (unit, worker):
            _ = shutdown_failures.reserve_notice_key(member.current_session)
        # A record whose quota wait is over also goes.
        failure = shutdown_failures.active(worker.current_session)
        assert isinstance(failure, shutdown_failures.ActiveRestartFailure)
        shutdown_failures.end_at(worker.current_session, failure.id, datetime(2026, 1, 1, tzinfo=timezone.utc))
        with mock.patch.object(session_records, "session_liveness", return_value=sessions.SessionNotLive()):
            self.assertEqual(staff.retire(worker.id), worker)
        saved = cast(dict[str, object], json.loads((shutdown_state_root() / "restart-failures.json").read_text()))
        self.assertEqual(list(saved), [unit.current_session])

    def test_runtime_session_changes_only_current_session_in_one_write_and_rerun_changes_no_byte(self) -> None:
        runner, unit, worker = self.tree()
        unit = staff.set_worktree(unit.id, staff.PresentWorktree(remote.local_machine(), self.root / "unit"),
                                  expected=unit.worktree)
        new_id = staff.StaffId("00000000-0000-4000-8000-000000000004")
        before_bytes = self.staff_file.read_bytes()
        calls: list[bytes] = []
        original = os.replace

        def record_publication(source: str | Path, destination: str | Path) -> None:
            if Path(destination) == self.staff_file:
                calls.append(Path(source).read_bytes())
            original(source, destination)

        errors = io.StringIO()
        with (mock.patch.object(os, "replace", side_effect=record_publication),
              mock.patch.object(review_hold, "message_state_directory", return_value=self.staff_file),
              redirect_stderr(errors)):
            changed = staff.update_current_session(unit.id, new_id)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn("releases", errors.getvalue())
        self.assertEqual(changed, replace(unit, current_session=new_id))
        self.assertEqual(staff.by_id(runner.id), runner)
        self.assertEqual(staff.by_id(unit.id), changed)
        self.assertEqual(staff.by_id(worker.id), worker)
        self.assertEqual(len(calls), 1)
        published = cast(dict[str, object], json.loads(calls[0]))
        rows = cast(list[dict[str, object]], published["rows"])
        self.assertTrue(any(row["id"] == worker.id and row["parent"] == unit.id for row in rows))
        self.assertTrue(any(row["id"] == unit.id and row["current_session"] == new_id for row in rows))
        self.assertEqual(self.staff_file.read_bytes(), before_bytes.replace(
            f'"current_session": "{unit.current_session}"'.encode(),
            f'"current_session": "{new_id}"'.encode(), 1))
        before = self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns
        self.assertEqual(staff.update_current_session(unit.id, new_id), changed)
        self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), before)
        with self.subTest(scenario="the authority slot is busy"), staff.slot_operation(unit.id, unit.name), self.machine("mac"):
            with self.assertRaises(staff.StaffSlotBusy):
                _ = staff.update_current_session(unit.id, staff.native_id(fixture_runtime_id("new-busy-session")))
        self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), before)

    def test_running_session_lookup_after_clear_does_not_match_the_fixed_first_session(self) -> None:
        _, unit, worker = self.tree()
        live = staff.native_id(fixture_runtime_id("current-unit-after-clear"))
        changed = staff.update_current_session(unit.current_session, live)
        self.assertEqual(staff.by_id(unit.id), changed)
        self.assertEqual(staff.by_current_session(live), changed)
        self.assertIsNone(staff.by_current_session(unit.id))
        snapshot = staff.snapshot()
        self.assertEqual(snapshot.by_current_session(live), changed)
        self.assertIsNone(snapshot.by_current_session(unit.id))
        self.assertEqual(snapshot.by_id(worker.id), worker)

    def test_failed_runtime_publication_keeps_the_old_graph_and_all_other_stores(self) -> None:
        _, unit, worker = self.tree()
        untouched = self.root / "panes.json"
        _ = untouched.write_text('{"session_id":"old"}\n')
        parked = self.root / "units" / (unit.id + ".toml")
        parked.parent.mkdir()
        _ = parked.write_text('plan = "plan.md"\n')
        before = self.staff_file.read_bytes(), untouched.read_bytes(), parked.read_bytes()
        with mock.patch.object(os, "replace", side_effect=OSError("publication interrupted")):
            with self.assertRaises((OSError, staff.StaffUnreadable)):
                _ = staff.update_current_session(unit.id, staff.StaffId("00000000-0000-4000-8000-000000000005"))
        self.assertEqual((self.staff_file.read_bytes(), untouched.read_bytes(), parked.read_bytes()), before)
        self.assertEqual(staff.by_id(worker.id), worker)
        self.assertEqual(staff.by_id(unit.id), unit)

    def test_runtime_session_refuses_another_members_identity_without_a_write(self) -> None:
        _, unit, worker = self.tree()
        before = self.staff_file.read_bytes()
        with self.assertRaisesRegex(staff.StaffRefused, "already belongs"):
            _ = staff.update_current_session(worker.id, unit.id)
        self.assertEqual(self.staff_file.read_bytes(), before)
        self.assertEqual(staff.by_id(worker.id), worker)


class RecordedWorkerRoleTests(StaffCommandTestCase):

    def test_rows_share_one_publication_for_admission_replacement_and_retirement(self) -> None:
        for action in ("admit", "replace", "retire"):
            for stage in ("before", "after"):
                with self.subTest(action=action, stage=stage), mock.patch.dict(
                    os.environ, {"STAFF_FILE": str(self.root / action / stage / "staff.json")},
                ):
                    owner = fixture_member("showrunner", name="owner")
                    identity = staff.native_id(fixture_runtime_id(f"atomic-{action}-{stage}"))
                    if action != "admit":
                        _ = staff.ensure_worker(identity, "impl2", owner.id)
                    path = Path(os.environ["STAFF_FILE"])
                    before = path.read_bytes()
                    current = staff.native_id(fixture_runtime_id(f"atomic-current-{action}-{stage}"))
                    proposals: list[dict[str, object]] = []
                    publish = os.replace

                    def interrupt(source: str | Path, destination: str | Path) -> None:
                        if Path(destination) != path:
                            publish(source, destination)
                            return
                        proposals.append(cast(dict[str, object], json.loads(Path(source).read_text())))
                        self.assertEqual(path.read_bytes(), before)
                        if stage == "after":
                            publish(source, destination)
                        raise OSError(f"{stage} atomic publication")

                    def change() -> object:
                        if action == "admit":
                            return staff.ensure_worker(identity, "impl2", owner.id)
                        if action == "replace":
                            return staff.update_current_session(identity, current)
                        return staff.retire(identity)

                    with mock.patch.object(os, "replace", side_effect=interrupt):
                        with self.assertRaises(staff.StaffUnreadable):
                            _ = change()
                    self.assertEqual(len(proposals), 1)
                    proposed = proposals[0]
                    rows = cast(list[dict[str, object]], proposed["rows"])
                    matching = [row for row in rows if row["id"] == identity]
                    if action == "retire":
                        self.assertEqual(matching, [])
                    else:
                        self.assertEqual(len(matching), 1)
                        self.assertEqual(matching[0]["current_session"], current if action == "replace" else identity)
                    if stage == "before":
                        self.assertEqual(path.read_bytes(), before)
                    else:
                        self.assertEqual(cast(object, json.loads(path.read_bytes())), proposed)
                    _ = change()
                    record = staff.snapshot()
                    if action == "retire":
                        self.assertIsNone(record.by_id(identity))
                    else:
                        row = record.by_id(identity)
                        assert row is not None
                        self.assertEqual(row.current_session, current if action == "replace" else identity)




class DocumentLookupTests(StaffCommandTestCase):
    def git(self, checkout: Path, *arguments: str) -> None:
        result = subprocess.run(["git", *arguments], cwd=checkout, capture_output=True,
                                text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)

    def checkouts(self) -> tuple[Path, Path, Path]:
        main = self.root / "main"
        main.mkdir()
        self.git(main, "init", "-b", "main")
        self.git(main, "config", "maintenance.auto", "false")
        self.git(main, "config", "user.name", "Document Test")
        self.git(main, "config", "user.email", "document@example.invalid")
        document = main / "docs/plans/example-production.md"
        document.parent.mkdir(parents=True)
        _ = document.write_text("# Example production\n")
        self.git(main, "add", ".")
        self.git(main, "commit", "-m", "Add production document")
        owner = self.root / "owner-checkout"
        unit = self.root / "unit-checkout"
        self.git(main, "worktree", "add", "-b", "owner", str(owner))
        self.git(main, "worktree", "add", "-b", "unit", str(unit))
        return main, owner, unit

    def test_document_lookup_joins_checkouts_without_an_external_command(self) -> None:
        main, owner, unit = self.checkouts()
        relative = Path("docs/plans/example-production.md")
        runner = fixture_member("showrunner", name="example", doc=staff.LiveDoc("natedev", owner / relative))
        git_file = unit / ".git"
        git_directory = Path(git_file.read_text().removeprefix("gitdir: ").strip())
        _ = git_file.write_text(f"gitdir: {os.path.relpath(git_directory, unit)}\n")
        separate = self.root / "separate-repository"
        separate.mkdir()
        self.git(separate, "init", "-b", "main")
        (separate / relative).parent.mkdir(parents=True)
        _ = (separate / relative).write_text((main / relative).read_text())
        record = staff.snapshot()
        before = self.staff_file.read_bytes()
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("No external command expected")):
            self.assertEqual(record.by_doc("natedev", main / relative), runner)
            self.assertEqual(record.by_doc("natedev", unit / relative), runner)
            with chdir(unit):
                self.assertEqual(record.by_doc("natedev", relative), runner)
            self.assertIsNone(record.by_doc("mac", unit / relative))
            self.assertIsNone(record.by_doc("natedev", unit / "docs/other-production.md"))
            self.assertIsNone(record.by_doc("natedev", separate / relative))
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_document_outside_git_matches_only_its_exact_path(self) -> None:
        document = self.root / "outside/example-production.md"
        document.parent.mkdir()
        _ = document.write_text("# Example production\n")
        copy = self.root / "another/example-production.md"
        copy.parent.mkdir()
        _ = copy.write_text(document.read_text())
        runner = fixture_member("showrunner", name="example", doc=staff.LiveDoc("natedev", document))
        record = staff.snapshot()
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("No external command expected")):
            self.assertEqual(record.by_doc("natedev", document), runner)
            self.assertIsNone(record.by_doc("natedev", copy))

    def test_document_lookup_refuses_unreadable_git_metadata_after_no_exact_match(self) -> None:
        document = self.root / "owner/example-production.md"
        document.parent.mkdir()
        _ = document.write_text("# Example production\n")
        _ = fixture_member("showrunner", name="example", doc=staff.LiveDoc("natedev", document))
        record = staff.snapshot()
        before = self.staff_file.read_bytes()
        for name, metadata, unreadable in (("missing-gitdir", b"gitdir: missing-folder\n", "missing-folder"),
                                           ("invalid-encoding", b"gitdir: \xff\n", ".git")):
            with self.subTest(metadata=name):
                checkout = self.root / name
                checkout.mkdir()
                _ = (checkout / ".git").write_bytes(metadata)
                copy = checkout / "example-production.md"
                _ = copy.write_text(document.read_text())
                with (mock.patch.object(subprocess, "run", side_effect=AssertionError("No external command expected")),
                      self.assertRaises(staff.StaffRefused) as refusal):
                    _ = record.by_doc("natedev", copy)
                self.assertIn(str(copy), str(refusal.exception))
                self.assertIn(str(checkout / unreadable), str(refusal.exception))
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_document_lookup_skips_an_unreadable_candidate_checkout(self) -> None:
        stale = self.root / "stale-checkout"
        stale.mkdir()
        _ = (stale / ".git").write_text("gitdir: missing-folder\n")
        relative = Path("docs/plans/example-production.md")
        _ = fixture_member("showrunner", name="stale", doc=staff.LiveDoc("natedev", stale / relative))
        _, owner, unit = self.checkouts()
        runner = fixture_member("showrunner", name="example", doc=staff.LiveDoc("natedev", owner / relative))
        record = staff.snapshot()
        before = self.staff_file.read_bytes()
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("No external command expected")):
            self.assertEqual(record.by_doc("natedev", unit / relative), runner)
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_exact_document_match_does_not_require_readable_git_metadata(self) -> None:
        checkout = self.root / "unreadable-checkout"
        checkout.mkdir()
        _ = (checkout / ".git").write_text("gitdir: missing-folder\n")
        document = checkout / "example-production.md"
        _ = document.write_text("# Example production\n")
        runner = fixture_member("showrunner", name="example", doc=staff.LiveDoc("natedev", document))
        record = staff.snapshot()
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("No external command expected")):
            self.assertEqual(record.by_doc("natedev", document), runner)

    def test_document_lookup_refuses_multiple_repository_matches(self) -> None:
        main, owner, unit = self.checkouts()
        relative = Path("docs/plans/example-production.md")
        _ = fixture_member("showrunner", name="first", doc=staff.LiveDoc("natedev", main / relative))
        _ = fixture_member("showrunner", name="second", doc=staff.LiveDoc("natedev", owner / relative))
        record = staff.snapshot()
        before = self.staff_file.read_bytes()
        with self.assertRaises(staff.StaffRefused):
            _ = record.by_doc("natedev", unit / relative)
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_exact_document_match_wins_over_a_repository_match(self) -> None:
        main, owner, unit = self.checkouts()
        relative = Path("docs/plans/example-production.md")
        _ = fixture_member("showrunner", name="first", doc=staff.LiveDoc("natedev", main / relative))
        exact = fixture_member("showrunner", name="second", doc=staff.LiveDoc("natedev", owner / relative))
        record = staff.snapshot()
        self.assertEqual(record.by_doc("natedev", owner / relative), exact)
        self.assertIsNone(record.by_doc("natedev", unit / "docs/other-production.md"))

        with self.subTest(documents="enrolled in the same checkout"):
            first = main / "docs/plans" / f"example-production{LIVE_DOCUMENT_SUFFIX}"
            second = main / "docs/plans" / f"other-production{LIVE_DOCUMENT_SUFFIX}"
            for document in (first, second):
                _ = document.write_text(f"- **{MERGE_CHECKOUT_FIELD}:** `{main}`\n")
            bound = fixture_member("showrunner", name="enrolled-example", doc=staff.LiveDoc("natedev", first))
            other = fixture_member("showrunner", name="enrolled-other", doc=staff.LiveDoc("natedev", second))
            pointer = unit / relative
            _ = pointer.write_text(f"Staff: {bound.id}\n")
            record = staff.StaffSnapshot((bound, other))
            self.assertEqual(record.by_doc("natedev", first), bound)
            self.assertEqual(record.by_doc("natedev", second), other)
            self.assertIsNone(record.by_doc("natedev", pointer))
            self.assertIsNone(record.by_doc("natedev", unit / first.relative_to(main)))
            self.assertEqual(record.by_member_reference(bound.id), bound)


class StaffDutyTests(StaffCommandTestCase):
    def test_agents_duty_list_shows_the_holder(self) -> None:
        holder = fixture_member("producer", name="cleaner")
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        _ = staff.move_duty(duty, holder.id)
        before = self.staff_state()
        result = self.agents("duty", "list")
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout.splitlines(), [
            f"{value}: {holder.name} ({holder.id})" if value == duty else f"{value}: no holder"
            for value in staff.Duty
        ])
        self.assertEqual(self.staff_state(), before)

    def test_agents_duty_list_shows_no_holder(self) -> None:
        _ = fixture_member("producer", name="producer")
        result = self.agents("duty", "list")
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout.splitlines(), [f"{duty}: no holder" for duty in staff.Duty])

    def test_known_duty_round_trips_and_non_string_duty_refuses(self) -> None:
        row = fixture_member("producer", name="cleaner")
        self.assertNotIn("duties", row.to_json())
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        holder = replace(row, duties=(duty,))
        raw = holder.to_json()
        self.assertEqual(raw["duties"], [duty.value])
        self.assertEqual(staff.StaffRow.from_json(raw), holder)
        self.assertNotIn("duties", staff.StaffRow.from_json({**raw, "duties": []}).to_json())
        with self.assertRaisesRegex(staff.StaffUnreadable, "duties must be a list of strings"):
            _ = staff.StaffRow.from_json({**raw, "duties": [1]})

    def test_unknown_duties_survive_a_staff_read_and_duty_move(self) -> None:
        holder = fixture_member("producer", name="cleaner")
        recipient = fixture_member("producer", name="recipient")
        moved = staff.Duty.SCRATCH_FOLDER_CLEANER
        retained = staff.Duty.UNIT_ANOMALIES
        saved = ["future-first", moved.value, "future-second", retained.value]
        _ = self.write_document({"schema": 2, "rows": [
            {**holder.to_json(), "duties": saved},
            {**recipient.to_json(), "duties": ["future-third"]},
        ]})

        record = staff.snapshot()
        parsed = record.by_id(holder.id)
        assert parsed is not None
        self.assertEqual(parsed.duties, (moved, retained))
        self.assertEqual(parsed.unknown_duties, ("future-first", "future-second"))
        self.assertEqual(parsed.to_json()["duties"], [moved.value, retained.value, "future-first", "future-second"])
        self.assertEqual(staff.duty_holder(record, moved), parsed)

        _ = staff.move_duty(moved, recipient.id)
        reloaded = staff.snapshot()
        old = reloaded.by_id(holder.id)
        new = reloaded.by_id(recipient.id)
        assert old is not None and new is not None
        self.assertEqual(old.to_json()["duties"], [retained.value, "future-first", "future-second"])
        self.assertEqual(new.to_json()["duties"], [moved.value, "future-third"])
        self.assertEqual(staff.duty_holder(reloaded, moved), new)

    def test_unknown_duties_refuse_retirement(self) -> None:
        holder = fixture_member("producer", name="cleaner")
        recipient = fixture_member("producer", name="recipient")
        before = self.write_document({"schema": 2, "rows": [
            {**holder.to_json(), "duties": [staff.Duty.SCRATCH_FOLDER_CLEANER.value, "future-duty"]},
            recipient.to_json(),
        ]})
        record = staff.snapshot()
        row = record.by_id(holder.id)
        assert row is not None
        refusal = "cleaner holds duties unknown to this copy: 'future-duty'. Run retirement from a current copy."

        with self.assertRaises(staff.StaffRefused) as handover_error:
            _ = staff.hand_over_retirement_duties(record, row, recipient.id)
        self.assertEqual(str(handover_error.exception), refusal)
        with (mock.patch.object(staff, "require_stopped"),
              self.assertRaises(staff.StaffRefused) as retire_error):
            _ = staff.retire(holder.id)
        self.assertEqual(str(retire_error.exception), refusal)
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_staff_write_refuses_two_current_duty_holders(self) -> None:
        first = fixture_member("producer", name="first")
        second = fixture_member("producer", name="second")
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        holder = replace(first, duties=(duty,))
        parked = replace(second, duties=(duty,), doc=staff.WrappedDoc("natedev", self.root / "wrapped.md"))
        before = self.write_document({"schema": 2, "rows": [holder.to_json(), parked.to_json()]})
        with self.assertRaisesRegex(staff.StaffRefused, "several current staff rows hold the duty"):
            _ = staff.set_doc(second.id, staff.LiveDoc("natedev", self.root / "live.md"))
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_agents_duty_moves_one_holder_and_rejects_ineligible_recipients(self) -> None:
        runner, unit, worker = self.tree()
        test_runner = fixture_member("test_showrunner", name="i1716-duty-runner")
        test_unit = fixture_member("test_unit", name="i1716-duty-unit", parent=test_runner.id)
        test_producer = fixture_member("test_producer", name="i1716-duty-producer")
        retired = fixture_member("unit", name="old", parent=runner.id,
                                 worktree=staff.RemovedWorktree("natedev", self.root / "old"))
        exited = fixture_member("producer", name="exited")
        _ = staff.set_hold(exited.id, staff.Exited("2026-12-08T00:00:00+00:00", "operator", "fixture"))
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        command = ("duty", "move", duty.value, "--to")
        self.assertIsInstance(staff.duty_holder(staff.snapshot(), duty), staff.NoDutyHolder)
        first = self.agents(*command, runner.id)
        self.assertEqual((first.stdout, first.stderr), (f"{duty}: none -> {runner.name}\n", ""))
        with self.machine("mac"):
            second = self.agents(*command, unit.name)
        self.assertEqual((second.stdout, second.stderr), (f"{duty}: {runner.name} -> {unit.name}\n", ""))
        record = staff.snapshot()
        self.assertEqual(record.by_id(runner.id), runner)
        self.assertEqual(staff.duty_holder(record, duty), replace(unit, duties=(duty,)))
        before = self.staff_file.read_bytes()
        same = self.agents(*command, unit.id)
        self.assertEqual((same.stdout, same.stderr), (f"{duty}: {unit.name} -> {unit.name}\n", ""))
        self.assertEqual(self.staff_file.read_bytes(), before)
        for rejected in (worker, retired, exited, test_runner, test_unit, test_producer):
            with self.subTest(recipient=rejected.name):
                result = self.agents(*command, rejected.id, code=2)
                self.assertIn("choose an active unit, showrunner, or producer", result.stderr)
                self.assertEqual(self.staff_file.read_bytes(), before)
        with self.assertRaises(staff.StaffRefused) as handover:
            _ = staff.hand_over_retirement_duties(record, replace(unit, duties=(duty,)), None)
        self.assertIn(f"--duty-to {runner.id}", str(handover.exception))
        for test_member in (test_runner, test_unit, test_producer):
            self.assertNotIn(test_member.name, str(handover.exception))


class StaffTests(StaffCommandTestCase):
    def test_guard_classifies_every_staff_record_field(self) -> None:
        relevant = staff.GUARD_ENROLLMENT_FIELDS
        unrelated = staff.GUARD_UNRELATED_FIELDS
        self.assertFalse(relevant & unrelated)
        self.assertEqual(relevant | unrelated, frozenset(staff.StaffRecord.__annotations__))

    def test_guard_skips_priority_proofs(self) -> None:
        runner, _, worker = self.tree()
        record = staff.snapshot()
        saved = {
            **cast(dict[str, object], json.loads(record.encode())),
            "priority_request_proofs": {"review:" + "0" * 64: "saved"},
            "publication_receipts": {str(uuid4()): ["unit location change", "committed"]},
        }
        _ = self.write_document(saved)
        with mock.patch.object(staff.StaffRow, "from_json", side_effect=AssertionError("parsed a staff row")):
            self.assertIs(staff.local_guard_member(worker.current_session), staff.GuardMembership.UNENROLLED)
        with mock.patch.object(staff.StaffRow, "from_json", wraps=staff.StaffRow.from_json) as parse:
            self.assertEqual(staff.local_guard_member(runner.current_session), runner)
            parse.assert_called_once()

    def test_guard_needs_authority_when_staff_completeness_is_unconfirmed(self) -> None:
        runner, _, _ = self.tree()
        row = runner.to_json()
        for value in ("incomplete", "unknown", None):
            with self.subTest(completeness=value):
                _ = self.write_document({"schema": 2, "rows": [row], "completeness": value})
                self.assertIs(staff.local_guard_member(MISSING_ID), staff.GuardMembership.NEEDS_AUTHORITY)
                self.assertIs(staff.local_guard_member(runner.current_session), staff.GuardMembership.NEEDS_AUTHORITY)

    def test_staff_write_preserves_incomplete_authority(self) -> None:
        runner, _, _ = self.tree()
        document = cast(dict[str, object], json.loads(staff.snapshot().encode()))
        document["completeness"] = "incomplete"
        _ = self.write_document(document)

        self.assertEqual(staff.rename(runner.id, "renamed").name, "renamed")
        self.assertIs(staff.authority_snapshot().completeness, staff.StaffCompleteness.INCOMPLETE)
        self.assertIs(staff.local_guard_member(MISSING_ID), staff.GuardMembership.NEEDS_AUTHORITY)

    def test_guard_checks_the_owner_host_on_linux(self) -> None:
        with self.machine("mac"), mock.patch.object(sys, "platform", "linux"):
            self.assertFalse(staff.is_owner())
            self.assertIs(staff.local_guard_member("session"), staff.GuardMembership.NEEDS_AUTHORITY)

    def retirement_document(self, runner: staff.StaffRow, filename: str) -> staff.StaffRow:
        repository = ImmutableGitSeed.create(self.root / "retirement", "main", "Staff Test",
                                             "staff@example.invalid", {
                                                 "file": "merged\n",
                                                 filename: "# Production\n- **Merge branch:** main\n",
                                             })
        runner = staff.set_doc(runner.id, staff.LiveDoc("natedev", repository.checkout / filename))
        return staff.rename(runner.id, runner.name, showrunner_log=staff.ShowrunnerLog(Path("log.md")))

    def save_retirement_branch(self, unit: staff.StaffRow, branch: str = "models") -> None:
        path = production_lifecycle.wrap_branch_path(unit)
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({**production_lifecycle.wrap_branch_facts(unit), "branch": branch}))

    def test_record_start_clears_only_the_exit_for_the_matching_session_and_generation(self) -> None:
        runner = fixture_member("showrunner", name="runner")
        unit = fixture_member("unit", name="started", parent=runner.id)
        older_exit = staff.Exited("2000-01-01T00:00:00+00:00", "operator", "fixture")
        later_exit = staff.Exited("2099-01-01T00:00:00+00:00", "operator", "fixture")
        pid = os.getpid()
        started = session_records.process_start(pid)
        assert started
        generation = staff.SessionProcessGeneration(pid, started)
        proof = staff.ProvedSessionStart(unit.id, unit.current_session, generation)
        held = staff.set_hold(unit.id, older_exit)
        for stale in (replace(proof, native_id=staff.native_id(fixture_runtime_id("other session"))),
                      replace(proof, process_generation=replace(generation, start="another generation"))):
            staff.record_start(stale)
            self.assertEqual(staff.by_id(unit.id), held)
        staff.record_start(proof)
        self.assertEqual(staff.by_id(unit.id), replace(held, exited=staff.Active()))
        newer_hold = staff.set_hold(unit.id, later_exit)
        staff.record_start(proof)
        self.assertEqual(staff.by_id(unit.id), newer_hold)

    def test_local_producer_pause_writes_under_the_receiving_pause_lock(self) -> None:
        producer = fixture_member("producer", name="planner", worktree=staff.PresentWorktree("natedev", self.root))
        pause = staff.Paused("2026-11-24T08:31:00-08:00", "operator", "maintenance")
        paused = replace(producer, paused=pause)
        pause_lock = review_hold.pause_lock

        @contextmanager
        def observe_write(identity: staff.StaffId) -> Generator[None]:
            with pause_lock(identity):
                self.assertEqual(staff.by_id(producer.id), producer)
                yield
                self.assertEqual(staff.by_id(producer.id), paused)

        with mock.patch.object(review_hold, "pause_lock", side_effect=observe_write) as lock:
            self.assertEqual(staff.set_hold(producer.id, pause), paused)
        lock.assert_called_once_with(producer.id)

    def test_remote_producer_pause_forwards_to_the_receiving_machine(self) -> None:
        producer = fixture_member("producer", name="planner", worktree=staff.PresentWorktree("mac", self.root))
        pause = staff.Paused("2026-11-24T08:31:00-08:00", "operator", "maintenance")
        paused = replace(producer, paused=pause)
        with (mock.patch.object(staff, "_file_override", return_value=""),
              mock.patch.object(staff, "_file", return_value=self.staff_file),
              mock.patch.object(remote, "machine_alias", return_value=remote.MachineAlias("mac")),
              mock.patch.object(remote, "this_machine", return_value="natedev"),
              mock.patch.object(staff, "_remote", return_value=paused.to_json()) as forward):
            self.assertEqual(staff.set_hold(producer.id, pause), paused)
        forward.assert_called_once_with(
            ["set-hold", producer.id, "--state", "paused", "--record", json.dumps(pause.to_json())], machine="mac")
        self.assertEqual(staff.by_id(producer.id), producer)

    def test_manual_hold_clear_on_mac_forwards_without_the_owner_operation_lock(self) -> None:
        _, unit, _ = self.tree()
        _ = staff.set_worktree(unit.id, staff.PresentWorktree("mac", self.root), expected=unit.worktree)
        paused = staff.pause(unit.id, "maintenance")
        assert isinstance(paused.paused, staff.Paused)
        hold = review_hold.director_pause(paused, directory=review_hold.message_state_directory())
        assert isinstance(hold, review_hold.DirectorPauseHold)
        hold.keep_review((review_hold.ReviewMessage("impl", 100, "Report before manual clear."),), 100)
        operation_lock = self.staff_file.with_name("operation.lock")

        def forward(arguments: list[str], *, machine: str) -> object:
            self.assertEqual(machine, "mac")
            with operation_lock.open("a", encoding="utf-8") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with review_hold.pause_lock(unit.id):
                result = self.cli(*arguments, "--hold-write=preserve-messages", "--json")
            return cast(object, json.loads(result.stdout))

        with (mock.patch.object(staff, "_file_override", return_value=""),
              mock.patch.object(staff, "_file", return_value=self.staff_file),
              mock.patch.object(remote, "machine_alias", return_value=remote.MachineAlias("mac")),
              mock.patch.object(remote, "this_machine", return_value="natedev"),
              mock.patch.object(staff, "_remote", side_effect=forward) as ssh):
            result = self.cli("set-hold", unit.id, "--state", "active", "--json")
        ssh.assert_called_once()
        cleared = staff.StaffRow.from_json(cast(object, json.loads(result.stdout)))
        self.assertEqual(cleared.paused, staff.Active())
        self.assertEqual(cleared.resume_pending, staff.ResumePending(hold.continuation_key, paused.paused))
        self.assertEqual(staff.by_id(unit.id), cleared)
        self.assertIn("Report before manual clear.", hold.path.read_text())

    def test_staff_row_without_pending_resume_uses_the_named_state(self) -> None:
        _, unit, _ = self.tree()
        encoded = unit.to_json()
        self.assertNotIn("resume_pending", encoded)
        self.assertEqual(staff.StaffRow.from_json(encoded).resume_pending, staff.NoPendingResume())

    def test_resume_transaction_saves_the_pause_and_checks_the_key_on_completion(self) -> None:
        _, unit, _ = self.tree()
        pause = staff.Paused("2026-11-24T08:31:00-08:00", "operator", "review", keep_workers=True,
                             unknown_fields={"future": "hold data"})
        paused = staff.set_hold(unit.id, pause)
        started = self.cli("begin-resume", unit.id, "--record", json.dumps(pause.to_json()), "--json")
        pending = staff.StaffRow.from_json(cast(object, json.loads(started.stdout)))
        key = f"agents-resume:{unit.id}:{pause.since}"
        self.assertEqual(pending.paused, staff.Active())
        self.assertEqual(pending.resume_pending, staff.ResumePending(key, pause))
        self.assertEqual(staff.by_id(unit.id), pending)
        self.assertEqual(staff.finish_resume(unit.id, "another-key"), pending)
        self.assertEqual(staff.finish_resume(unit.id, key, restore_pause=True), paused)

        _ = staff.begin_resume(unit.id, pause)
        newer_pause = replace(pause, since="2026-11-24T08:45:00-08:00")
        _ = staff.set_hold(unit.id, newer_pause)
        finished = self.cli("finish-resume", unit.id, "--resume-key", key, "--restore-pause", "--json")
        self.assertEqual(staff.StaffRow.from_json(cast(object, json.loads(finished.stdout))), replace(paused, paused=newer_pause))

    def test_pause_keeps_the_worker_mode_in_the_staff_record(self) -> None:
        _, unit, _ = self.tree()
        hold = staff.Paused("2026-11-24", "caller", "maintenance", keep_workers=True,
                            unknown_fields={"future": "field"})
        kept = staff.set_hold(str(unit.id), hold)
        self.assertEqual(staff.by_id(unit.id), kept)
        self.assertEqual(staff.StaffSnapshot.decode(staff.snapshot().encode()).by_id(unit.id), kept)
        self.assertEqual(hold.to_json()["keep_workers"], True)
        self.assertEqual(hold.to_json()["future"], "field")
        self.assertEqual(staff.pause(str(unit.id), "other reason", keep_workers=True), kept)

        paused = staff.pause(str(unit.id), "other reason")
        self.assertEqual(paused.paused, replace(hold, keep_workers=False))
        self.assertEqual(staff.by_id(unit.id), paused)
        self.assertEqual(staff.pause(str(unit.id), "maintenance", keep_workers=True), paused)
        encoded = replace(hold, keep_workers=False).to_json()
        self.assertNotIn("keep_workers", encoded)
        self.assertFalse(staff.Paused.from_json(encoded).keep_workers)

    def test_old_producer_mark_reads_and_stays_out_of_active_lookups(self) -> None:
        producer = fixture_member("producer", name="planner")
        stopped = legacy_producer_fixture(producer.id, "claude:sonnet:high")
        _ = fixture_member("showrunner", name="another-production")
        record = staff.StaffSnapshot.decode(staff.snapshot().encode())
        self.assertEqual(record.by_id(producer.id), stopped)
        self.assertIsNone(record.by_path(producer.name))
        self.assertIsNone(record.by_current_session(producer.current_session))
        self.assertNotIn(producer, staff.active(record, "producer"))
        self.assertTrue(stopped.awaits_legacy_removal)

    def test_producer_top_item_round_trips_and_the_setter_replaces_it(self) -> None:
        producer = fixture_member("producer", name="planner")
        runner = fixture_member("showrunner", name="another-production")
        initial = cast(dict[str, object], self.assert_rerun("set-producer-top-item", producer.id, "--number=233"))
        self.assertEqual(initial["top_item"], 233)
        legacy = staff.StaffRow.from_json({**producer.to_json(), "top_item": 240, "priority_generation": 7})
        self.assertEqual(legacy.top_item, staff.TopItem(240))
        self.assertNotIn("top_item_revision", legacy.to_json())
        self.assertNotIn("priority_generation", legacy.to_json())
        named = staff.set_producer_top_item(producer.id, staff.TopItem(240))
        assert isinstance(named.top_item, staff.TopItem)
        self.assertEqual(named.top_item.number, 240)
        self.assertNotEqual(named.top_item.revision, staff.LegacyTopPriority.UNVERSIONED)
        self.assertEqual(named, replace(producer, top_item=named.top_item))
        self.assertEqual(staff.StaffSnapshot.decode(staff.snapshot().encode()).by_id(producer.id), named)
        self.assertEqual(staff.StaffRow.from_json(named.to_json()), named)
        for row, value in ((producer, 0), (producer, -1), (producer, True), (producer, "233"), (runner, 1)):
            with self.subTest(kind=row.kind, value=value), self.assertRaises(staff.StaffUnreadable):
                _ = staff.StaffRow.from_json({**row.to_json(), "top_item": value})
        self.assert_refused(lambda: staff.set_producer_top_item(runner.id, staff.TopItem(1)))
        self.assert_refused(lambda: staff.set_producer_top_item(producer.id, staff.TopItem(0)))
        for number in ("L1", ""):
            with self.subTest(number=number):
                _ = self.cli("set-producer-top-item", producer.id, f"--number={number}", code=2)
        _ = legacy_producer_fixture(producer.id, "claude:sonnet:high")
        self.assert_refused(lambda: staff.set_producer_top_item(producer.id, staff.TopItem(1)))

    def test_owner_refuses_an_empty_top_priority_revision(self) -> None:
        producer = fixture_member("producer", name="planner")
        before = self.staff_file.read_bytes()
        refused = self.cli("set-producer-top-item", producer.id, "--number=7", "--clear=", code=2)
        self.assertIn("invalid top priority revision", refused.stderr)
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_remote_top_item_setter_uses_one_owner_write(self) -> None:
        producer = fixture_member("producer", name="planner")
        with self.machine("mac"):
            changed = staff.set_producer_top_item(producer.id, staff.TopItem(7))
        self.assertEqual([command[0] for command in self.ssh_commands()], ["set-producer-top-item"])
        assert isinstance(changed.top_item, staff.TopItem)
        self.assertEqual(changed.top_item.number, 7)
        self.assertEqual(staff.by_id(producer.id), changed)

    def test_remote_top_item_clear_checks_the_current_item_under_the_owner_write(self) -> None:
        producer = fixture_member("producer", name="planner")
        named = staff.set_producer_top_item(producer.id, staff.TopItem(7))
        top_item = named.top_item
        assert isinstance(top_item, staff.TopItem)
        with self.machine("mac"):
            with self.assertRaisesRegex(staff.StaffRefused, "planner has a different top priority item"):
                _ = staff.clear_producer_top_item(producer.id, staff.TopItem(8))
            self.assertEqual(staff.by_id(producer.id), named)
            self.assertEqual(staff.clear_producer_top_item(producer.id, top_item), producer)
            latest = staff.set_producer_top_item(producer.id, staff.TopItem(7))
            with self.assertRaisesRegex(staff.StaffRefused, "top priority changed"):
                _ = staff.clear_producer_top_item(producer.id, top_item)
            assert isinstance(latest.top_item, staff.TopItem)
            cleared = staff.clear_producer_top_item(producer.id, latest.top_item)
        self.assertEqual(cleared, producer)
        self.assertEqual(staff.by_id(producer.id), cleared)
        self.assertEqual(staff.clear_producer_top_item(producer.id, top_item), cleared)

    def test_priority_request_proof_survives_later_priority_changes(self) -> None:
        producer = fixture_member("producer", name="planner")
        command = staff.ApplyPriorityRequest(producer.id, staff.TopItem(7))
        applied = staff.PriorityRequestKey.read("review:" + "a" * 64)
        refused = staff.PriorityRequestKey.read("review:" + "b" * 64)
        with mock.patch.object(atomic_file, "sync_folder", side_effect=OSError("The staff folder did not sync.")):
            with self.assertRaisesRegex(staff.StaffUnreadable, "The staff folder did not sync"):
                _ = staff.settle_priority_request(applied, command)
        outcome = staff.settle_priority_request(applied, staff.RefuseUnappliedPriority.REQUEST)
        self.assertIs(outcome, staff.PriorityRequestOutcome.SAVED)
        current = staff.by_id(producer.id)
        assert current is not None
        assert isinstance(current.top_item, staff.TopItem)
        self.assertEqual(current.top_item.number, command.item.number)
        self.assertNotEqual(current.top_item.revision, command.item.revision)
        outcome = staff.settle_priority_request(refused, staff.RefuseUnappliedPriority.REQUEST)
        self.assertIs(outcome, staff.PriorityRequestOutcome.NOT_SAVED)
        latest = staff.set_producer_top_item(producer.id, staff.TopItem(8))
        saved = staff.local_snapshot()
        self.assertIs(saved.priority_request_proofs[applied], staff.PriorityRequestOutcome.SAVED)
        self.assertIs(saved.priority_request_proofs[refused], staff.PriorityRequestOutcome.NOT_SAVED)
        self.assertIs(staff.settle_priority_request(refused, command), staff.PriorityRequestOutcome.NOT_SAVED)
        self.assertIs(staff.settle_priority_request(applied, command), staff.PriorityRequestOutcome.SAVED)
        current = staff.by_id(producer.id)
        assert current is not None
        self.assertEqual(current, latest)

    def test_owner_lookup_returns_the_unit_for_a_worker_reference(self) -> None:
        showrunner, unit, worker = self.tree()
        record = staff.local_snapshot()
        for reference in (worker.id, worker.current_session, unit.id, unit.current_session):
            with self.subTest(reference=reference):
                self.assertEqual(record.owner_of(reference), unit)
        self.assertEqual(record.owner_of(showrunner.id), showrunner)
        self.assertIsNone(record.owner_of("absent"))

    def test_caller_identity_uses_codex_before_claude_and_allows_no_identity(self) -> None:
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "codex", "CLAUDE_CODE_SESSION_ID": "claude"}):
            self.assertEqual(staff.caller_identity(), "codex")
            del os.environ["CODEX_THREAD_ID"]
            self.assertEqual(staff.caller_identity(), "claude")
            del os.environ["CLAUDE_CODE_SESSION_ID"]
            self.assertEqual(staff.caller_identity(), "")

    def resume_live_units(self, *arguments: str, units: tuple[staff.StaffRow, ...]) -> subprocess.CompletedProcess[str]:
        live = {row.current_session for row in units}

        def observed_account(identity: str, pane: str, *, kind: str) -> stop_resume.ClaudeUp | sessions.SessionNotLive:
            if kind != "claude" or identity not in live:
                return sessions.SessionNotLive()
            return stop_resume.ClaudeUp(identity, pane or "w1:p1", "claude2", start_state=ClaudeStartState.ALREADY_RUNNING)

        with mock.patch.object(stop_resume, "running_on_account", side_effect=observed_account):
            return self.agents("resume", *arguments)

    def test_pause_and_resume_one_unit_preserve_membership_and_allow_reruns(self) -> None:
        from scripts.production.fake_showrunner import write_session

        owner, unit, worker = self.tree()
        unit = staff.set_worktree(unit.id, staff.PresentWorktree(local_machine(), self.root / unit.name),
                                  expected=unit.worktree)
        before = unit.to_json()
        caller = fixture_member("showrunner", name="fixture-director")
        listener = write_session(sessions.sessions_dir(), "registry-name", caller.current_session)
        self.addCleanup(listener.close)
        self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": ""}))
        _ = self.enterContext(mock.patch.object(staff, "runtime_id", return_value=str(caller.current_session)))
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                result = self.agents("pause", f"{owner.name}/{unit.name}", "--why", "review the change")
                self.assertEqual(result.returncode, 0, result.stderr)
                current = staff.by_id(unit.id)
                assert current is not None
                paused = cast(dict[str, object], current.to_json()["paused"])
                self.assertIsInstance(paused, dict)
                self.assertEqual(paused["why"], "review the change")
                self.assertTrue(paused["since"])
                self.assertEqual(paused["by"], "fixture-director")
                self.assertEqual({key: value for key, value in current.to_json().items() if key != "paused"}, before)
                self.assertEqual(staff.by_id(worker.id), worker)
        for attempt in range(2):
            with self.subTest(resume=attempt):
                result = self.resume_live_units(f"{owner.name}/{unit.name}", units=(unit,))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(staff.by_id(unit.id), unit)

    def test_pause_records_the_codex_callers_staff_name(self) -> None:
        owner, unit, worker = self.tree()
        caller = fixture_worker("codex-director", owner.id, backend=staff.CodexBackend(self.root / "codex"))
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": caller.current_session}):
            result = self.agents("pause", f"{owner.name}/{unit.name}", "--why", "review the change")
        self.assertEqual(result.returncode, 0, result.stderr)
        current = staff.by_id(unit.id)
        assert current is not None
        self.assertEqual(cast(dict[str, object], current.to_json()["paused"])["by"], caller.name)
        self.assertEqual(staff.by_id(worker.id), worker)

    def test_production_pause_and_resume_change_only_its_units(self) -> None:
        owner, first, worker = self.tree()
        second = fixture_member("unit", name="registry", parent=owner.id)
        other_owner = fixture_member("showrunner", name="hana")
        other = fixture_member("unit", name="other", parent=other_owner.id)
        _ = self.agents("pause", "--production", owner.name, "--why", "review the production")
        for original in (first, second):
            current = staff.by_id(original.id)
            assert current is not None
            self.assertEqual(cast(dict[str, object], current.to_json()["paused"])["why"], "review the production")
        self.assertEqual(staff.by_id(other.id), other)
        self.assertEqual(staff.by_id(worker.id), worker)
        _ = self.resume_live_units("--production", owner.name, units=(first, second))
        self.assertEqual(staff.by_id(first.id), first)
        self.assertEqual(staff.by_id(second.id), second)

    def test_production_pause_except_keeps_each_named_unit_active(self) -> None:
        owner, selected, worker = self.tree()
        first = fixture_member("unit", name="registry", parent=owner.id)
        second = fixture_member("unit", name="builds", parent=owner.id)
        _ = self.agents("pause", "--production", owner.name, "--except", first.name, "--except", second.name,
                 "--why", "review the selected unit")
        current = staff.by_id(selected.id)
        assert current is not None
        self.assertEqual(cast(dict[str, object], current.to_json()["paused"])["why"], "review the selected unit")
        for original in (first, second, worker):
            self.assertEqual(staff.by_id(original.id), original)
        _ = self.resume_live_units("--production", owner.name, units=(selected,))
        self.assertEqual(staff.by_id(selected.id), selected)

    def test_production_pause_except_accepts_the_unit_suffix(self) -> None:
        owner, selected, worker = self.tree()
        excluded = fixture_member("unit", name="fastest", parent=owner.id)
        result = self.agents("pause", "--production", owner.name, "--except", "fastest-unit",
                          "--why", "review the selected unit")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(staff.by_id(excluded.id), excluded)
        self.assertEqual(staff.by_id(worker.id), worker)
        current = staff.by_id(selected.id)
        assert current is not None
        self.assertIsInstance(current.paused, staff.Paused)
        self.assertEqual(cast(staff.Paused, current.paused).why, "review the selected unit")

    def test_production_pause_except_accepts_the_unit_id(self) -> None:
        owner, selected, worker = self.tree()
        excluded = fixture_member("unit", name="fastest", parent=owner.id)
        result = self.agents("pause", "--production", owner.name, "--except", str(excluded.id),
                          "--why", "review the selected unit")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(staff.by_id(excluded.id), excluded)
        self.assertEqual(staff.by_id(worker.id), worker)
        current = staff.by_id(selected.id)
        assert current is not None
        self.assertIsInstance(current.paused, staff.Paused)
        self.assertEqual(cast(staff.Paused, current.paused).why, "review the selected unit")

    def test_production_pause_except_prefers_the_exact_staff_name(self) -> None:
        owner, selected, worker = self.tree()
        alias = fixture_member("unit", name="a", parent=owner.id)
        exact = fixture_member("unit", name="a-unit", parent=owner.id)
        result = self.agents("pause", "--production", owner.name, "--except", exact.name,
                          "--why", "review the selected units")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(staff.by_id(exact.id), exact)
        self.assertEqual(staff.by_id(worker.id), worker)
        for original in (selected, alias):
            current = staff.by_id(original.id)
            assert current is not None
            self.assertIsInstance(current.paused, staff.Paused)

    def test_production_pause_except_accepts_a_staff_name_with_spaces(self) -> None:
        owner, selected, worker = self.tree()
        excluded = fixture_member("unit", name="phase 9", parent=owner.id)
        result = self.agents("pause", "--production", owner.name, "--except", excluded.name,
                          "--why", "review the selected unit")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(staff.by_id(excluded.id), excluded)
        self.assertEqual(staff.by_id(worker.id), worker)
        current = staff.by_id(selected.id)
        assert current is not None
        self.assertIsInstance(current.paused, staff.Paused)

    def test_production_pause_refuses_an_unmatched_exclusion_without_a_write(self) -> None:
        owner = self.tree()[0]
        excluded = fixture_member("unit", name="kept", parent=owner.id)
        before = self.staff_state()
        result = self.agents("pause", "--production", owner.name, "--except", excluded.name,
                          "--except", "unknown-unit", "--why", "review the selected units", code=2)
        self.assertIn("StaffRefused", result.stderr)
        self.assertIn("unknown-unit", result.stderr)
        self.assertIn(owner.name, result.stderr)
        self.assertEqual(self.staff_state(), before)

    def test_production_pause_refuses_another_productions_unit_without_a_write(self) -> None:
        owner = self.tree()[0]
        other = fixture_member("showrunner", name="other")
        foreign = fixture_member("unit", name="foreign", parent=other.id)
        before = self.staff_state()
        for reference in (foreign.name, str(foreign.id)):
            with self.subTest(reference=reference):
                result = self.agents("pause", "--production", owner.name, "--except", reference,
                                  "--why", "review the selected units", code=2)
                self.assertIn("StaffRefused", result.stderr)
                self.assertIn(reference, result.stderr)
                self.assertIn(owner.name, result.stderr)
                self.assertEqual(self.staff_state(), before)

    def test_rename_and_move_preserve_the_pause_record(self) -> None:
        owner, unit, worker = self.tree()
        destination = fixture_member("showrunner", name="hana")
        _ = self.agents("pause", f"{owner.name}/{unit.name}", "--why", "review before moving")
        paused = staff.by_id(unit.id)
        assert paused is not None
        changed = staff.rename(unit.id, "registry")
        self.assertEqual(changed.to_json()["paused"], paused.to_json()["paused"])
        moved = staff.move(changed.id, staff.ReportsTo(destination.id))
        self.assertEqual(moved.to_json()["paused"], paused.to_json()["paused"])
        self.assertEqual(staff.by_id(worker.id), worker)

    def test_staff_fixture_keeps_registry_paths_under_its_private_folder(self) -> None:
        from scripts.lib.session_paths import sessions_directory
        from scripts.production import showrunners
        from scripts.agents import pane_record

        keys = ("SHOWRUNNER_STATE_DIR", "NOTIFIER_SESSIONS_DIR", "HERDR_PANE_RECORD_DIR", "XDG_CONFIG_HOME")
        root = self.root / "registry-fixture"
        environment: dict[str, str] = {}
        with (mock.patch.dict(os.environ, {key: "/fixture/live" for key in keys}),
              isolated_staff_file(root / "staff.json", environment)):
            for key in keys:
                with self.subTest(key=key):
                    self.assertTrue(Path(environment[key]).is_relative_to(root))
                    self.assertEqual(os.environ[key], environment[key])
            self.assertEqual(showrunners.SHOWRUNNER_STATE_DIR, Path(environment["SHOWRUNNER_STATE_DIR"]))
            self.assertEqual(sessions_directory(), Path(environment["NOTIFIER_SESSIONS_DIR"]))
            self.assertEqual(pane_record.record_directory(), Path(environment["HERDR_PANE_RECORD_DIR"]))

    def test_authority_snapshot_preserves_unknown_rows_as_incomplete(self) -> None:
        fields = {"schema": 2, "rows": [{"id": "10101010-1010-4010-8010-101010101010", "kind": "future"}]}
        local = staff.StaffSnapshot.decode(json.dumps(fields))
        with mock.patch.object(staff, "_load", return_value=local):
            self.assertIs(staff.authority_snapshot().completeness, staff.StaffCompleteness.INCOMPLETE)
        with (mock.patch.object(staff, "is_owner", return_value=False),
              mock.patch.object(staff, "_remote", return_value=json.loads(local.encode()))):
            self.assertIs(staff.authority_snapshot().completeness, staff.StaffCompleteness.INCOMPLETE)

    def private_publication_build_root(self) -> Path:
        configuration = self.root / "publication-config"
        environment = config_environment(configuration)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment)))
        write_private_build_roots(configuration / "build_folders.conf", self.root, remote.local_machine())
        return self.root / "build"

    def test_set_worktree_alias_contends_with_the_canonical_managed_name(self) -> None:
        build = self.private_publication_build_root()
        _, unit, _ = self.tree()
        checkout = build / "project/models/home"
        checkout.mkdir(parents=True)
        alias = self.root / "outside-alias"
        alias.symlink_to(checkout, target_is_directory=True)
        before = self.staff_state()
        with (build_folders.hold_checkout_publication(checkout),
              mock.patch.object(folder_publication, "probe_timing", return_value=build_folder_lock.NO_WAIT),
              self.assertRaises(build_folders.PublicationNameHeld)):
            _ = Context().run(staff.set_worktree, unit.id, staff.PresentWorktree(remote.local_machine(), alias),
                              expected=unit.worktree)
        self.assertEqual(self.staff_state(), before)

    def test_a_linux_gate_classifies_the_owner_name_without_using_the_peer(self) -> None:
        with (mock.patch.dict(os.environ, {"GATE_MODULE_TEMP_DIR": str(self.root)}),
              mock.patch.object(sys, "platform", "linux"), mock.patch.object(remote, "local_machine", return_value="guest")):
            self.assertTrue(staff.same_worktree_host("guest", "natedev"))
            self.assertFalse(staff.same_worktree_host("guest", "mac"))

    def test_peer_classifies_a_path_outside_the_owners_roots(self) -> None:
        _, unit, _ = self.tree()
        path = self.root / "peer-worktrees/project/models/home"
        before = self.staff_state()

        def check_peer(arguments: list[str], *, machine: str) -> object:
            self.assertEqual(machine, "mac")
            self.assertEqual(arguments[0], "publication-unmanaged")
            with mock.patch.object(remote, "local_machine", return_value=machine):
                _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "build_folders.conf",
                                         f"roots.workspace={self.root / 'peer-worktrees'}\n")
                result = self.cli(*arguments, code=2)
            self.assertIn("each checkout host", result.stderr)
            raise staff.StaffRefused("the peer requires a reservation")

        with (mock.patch.object(staff, "_remote", side_effect=check_peer),
              self.assertRaisesRegex(staff.StaffRefused, "the peer requires a reservation")):
            _ = staff.set_worktree(unit.id, staff.PresentWorktree("mac", path), expected=unit.worktree)
        self.assertEqual(self.staff_state(), before)

    def test_fake_ssh_classifies_private_publication_paths(self) -> None:
        settings = Path(os.environ["CONF_DIR"]) / "build_folders.conf"
        write_private_build_roots(settings, self.root, "mac")
        _, unit, _ = self.tree()
        path = self.root / "remote-checkout"
        location = staff.PresentWorktree("mac", path)
        published = staff.set_worktree(unit.id, location, expected=unit.worktree)
        self.assertEqual(published.worktree, location)

        managed = self.root / "build/project/models/managed"
        with self.assertRaisesRegex(staff.StaffRefused, "each checkout host"):
            _ = staff.set_worktree(unit.id, staff.PresentWorktree("mac", managed), expected=location)
        self.assertEqual(staff.by_id(unit.id), published)

    def test_transfer_producer_command_refuses_a_held_destination(self) -> None:
        root = build_folders.build_root()
        old = root / "project/producer/old"
        new = root / "project/producer/new"
        machine = remote.local_machine()
        producer = fixture_member("producer", name="transfer", worktree=staff.PresentWorktree(machine, old))
        before = self.staff_state()
        with build_folders.hold_publication_names((build_folders.PublicationName(root, new),)):
            result = Context().run(self.cli, "transfer-producer", producer.id, fixture_runtime_id("recipient"),
                              "--home", str(self.root / "account"), "--machine", machine, "--path", str(new),
                              code=2)
        self.assertIn("publication", result.stderr)
        self.assertEqual(self.staff_state(), before)

    def test_previous_reader_reads_the_managed_transfer_snapshot(self) -> None:
        root = self.private_publication_build_root()
        new = root / "project/transfer/next"
        new.mkdir(parents=True)
        producer = fixture_member("producer", name="transfer")
        session = staff.native_id(fixture_runtime_id("recipient"))
        changed = staff.transfer_producer(producer.id, session, staff.SessionHome(self.root / "account"),
                                          staff.PresentWorktree(remote.local_machine(), new))

        def read_receipts(value: object) -> dict[UUID, staff.StaffPublicationReceipt]:
            # The previous reader requires exactly two fields per receipt.
            if not isinstance(value, dict):
                raise staff.StaffUnreadable("invalid staff publication receipts")
            receipts: dict[UUID, staff.StaffPublicationReceipt] = {}
            for operation, receipt in cast(dict[str, object], value).items():
                match receipt:
                    case [str() as purpose, str() as outcome]:
                        receipts[UUID(operation)] = staff.StaffPublicationReceipt(purpose, staff.PublicationOutcome(outcome))
                    case _:
                        raise staff.StaffUnreadable("invalid staff publication receipt")
            return receipts

        with mock.patch.object(staff, "_decode_publication_receipts", side_effect=read_receipts):
            snapshot = staff.StaffSnapshot.decode(self.staff_file.read_text(encoding="utf-8"))
        self.assertIs(snapshot.completeness, staff.StaffCompleteness.COMPLETE)
        self.assertEqual(snapshot.by_id(producer.id), changed)
        self.assertEqual([receipt.outcome for receipt in snapshot.publication_receipts.values()],
                         [staff.PublicationOutcome.COMMITTED])

    def test_recorded_producer_recovers_a_managed_transfer_after_a_lost_reply(self) -> None:
        _ = self.enterContext(build_folders.independent_publications())
        root = self.private_publication_build_root()
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        old = root / "project" / prefix / "former"
        new = old.with_name("next")
        old.mkdir(parents=True)
        new.mkdir()
        machine = remote.local_machine()
        producer = fixture_member("test_producer", name=f"{prefix}-producer", worktree=staff.PresentWorktree(machine, old))
        started = datetime(2026, 12, 6, tzinfo=timezone.utc)
        source = staff.publish_owner(producer, producer.current_session, "claude", machine, started_at=started)
        prior_receipts = staff.authority_snapshot().publication_receipts
        session = staff.native_id(fixture_runtime_id(f"{prefix}-recipient"))
        home = staff.SessionHome(self.root / "account")
        destination = staff.PresentWorktree(machine, new)
        names = build_folders.publication_names((old, new))
        store = cast(Callable[..., None], getattr(staff, "_store"))

        def lose_reply(*args: object, **kwargs: object) -> None:
            store(*args, **kwargs)
            raise staff.StaffUnreadable("the owner reply was lost")

        start = staff.NativeOwnerStart("codex", machine, started + timedelta(minutes=1))
        with (mock.patch.object(staff, "_store", side_effect=lose_reply),
              self.assertRaisesRegex(staff.StaffUnreadable, "the owner reply was lost")):
            _ = staff.transfer_producer(producer.id, session, home, destination,
                                        producer_start=start, expected_owner=source)
        saved = staff.authority_snapshot()
        self.assertIn("remains unresolved", build_folders.publication_removal_use(names))
        self.assertEqual(len(saved.publication_receipts), len(prior_receipts) + 1)
        changed = staff.transfer_producer(producer.id, session, home, destination,
                                          producer_start=start, expected_owner=source)
        self.assertEqual(changed.ownership, staff.RecordedOwnership(2, "codex", machine))
        self.assertEqual(changed.owner_receipts[-1], staff.OwnerReceipt(producer.id, session, "codex", machine,
                                                                       start.started_at))
        self.assertEqual(changed.worktree, destination)
        self.assertEqual(staff.authority_snapshot(), saved)
        self.assertEqual(build_folders.publication_removal_use(names), "")

    def test_previous_peer_decodes_the_managed_transfer_proof(self) -> None:
        root = self.private_publication_build_root()
        old = root / "project/transfer/former"
        new = old.with_name("next")
        old.mkdir(parents=True)
        new.mkdir()
        machine = remote.local_machine()
        producer = fixture_member("producer", name="transfer", worktree=staff.PresentWorktree(machine, old))
        destination = staff.PresentWorktree(machine, new)
        session = staff.native_id(fixture_runtime_id("recipient"))
        proof = cast(Callable[[staff.PeerStaffPublication, str], staff.StaffPublication],
                     getattr(staff, "_staff_publication_proof"))

        def confirm(request: staff.PeerStaffPublication, purpose: str) -> staff.StaffPublication:
            # The previous peer requires exactly five fields.
            fields = cast(object, json.loads(request.encode()))
            match fields:
                case [str() as operation, str() as host, [str() as former, str() as target],
                      str() as build, str() as path]:
                    previous = (UUID(operation), host, (Path(former), Path(target)), Path(build), Path(path))
                case _:
                    self.fail("invalid peer publication proof")
            self.assertEqual(previous, (request.operation, machine, (old, new), root, new))
            return proof(request, purpose)

        with mock.patch.object(staff, "_staff_publication_proof", side_effect=confirm) as peer:
            changed = staff.transfer_producer(producer.id, session, staff.SessionHome(self.root / "account"), destination)
        peer.assert_called_once()
        self.assertEqual(changed.worktree, destination)

    def test_main_writer_cannot_accept_a_managed_publication(self) -> None:
        root = self.private_publication_build_root()
        folder = root / "project/transfer/next"
        folder.mkdir(parents=True)
        producer = fixture_member("producer", name="transfer")
        destination = staff.PresentWorktree(remote.local_machine(), folder)
        session = staff.native_id(fixture_runtime_id("recipient"))
        home = staff.SessionHome(self.root / "account")
        snapshot = staff.authority_snapshot()
        before = self.staff_state()

        def old_owner(arguments: list[str]) -> object:
            arguments = [*arguments, "--json"]
            reply = invoke_cli(staff, lambda: previous_main_show(arguments), arguments, dict(os.environ), CHECKOUT)
            self.assertEqual(reply.returncode, 2, reply.stderr)
            self.assertRegex(reply.stderr, "invalid choice|unrecognized arguments")
            raise staff.StaffUnreadable(reply.stderr)

        with (staff.supplied_snapshot(snapshot), mock.patch.object(staff, "is_owner", return_value=False),
              mock.patch.object(staff, "_remote", side_effect=old_owner) as send,
              self.assertRaisesRegex(staff.StaffRefused, "did not confirm publication support")):
            _ = staff.transfer_producer(producer.id, session, home, destination)
        send.assert_called_once_with(["--publication", "", "show", "--snapshot", "--gzip"])
        self.assertEqual(self.staff_state(), before)
        self.assertEqual(build_folders.publication_removal_use(build_folders.checkout_publication_names(folder)), "")

    def test_writer_preserves_receipts_after_the_upgrade(self) -> None:
        root = self.private_publication_build_root()
        _ = fixture_list_producer()
        folder = root / "project/transfer/next"
        folder.mkdir(parents=True)
        producer = fixture_member("producer", name="transfer")
        session = staff.native_id(fixture_runtime_id("recipient"))
        _ = staff.transfer_producer(producer.id, session, staff.SessionHome(self.root / "account"),
                                    staff.PresentWorktree(remote.local_machine(), folder))
        saved = self.staff_file.read_bytes()
        snapshot = staff.authority_snapshot()
        receipts = snapshot.publication_receipts
        self.assertTrue(receipts)

        old_file = self.root / "previous" / "staff.json"
        old_file.parent.mkdir()
        _ = old_file.write_bytes(saved)
        arguments = ["rename", producer.id, "--name", "renamed", "--json"]
        rows = [replace(row, name="renamed") if row.id == producer.id else row for row in snapshot.all_rows]
        previous_main_staff_store(old_file, rows, snapshot)
        rewritten = staff.StaffSnapshot.decode(old_file.read_text(encoding="utf-8"))
        self.assertFalse(rewritten.publication_receipts)
        self.assertEqual(rewritten.all_rows, tuple(rows))

        _ = self.cli(*arguments)
        record = staff.StaffSnapshot.decode(self.staff_file.read_text(encoding="utf-8"))
        row = record.by_id(producer.id)
        assert row is not None
        self.assertEqual(row.name, "renamed")
        self.assertEqual(record.publication_receipts, receipts)

    def test_peer_proof_requires_the_former_and_new_assignment(self) -> None:
        root = build_folders.build_root()
        old = root / "project/models/former"
        new = root / "project/models/next"
        dest = build_folders.PublicationName(root, new)
        names = build_folders.publication_names((old, new))
        proof = cast(Callable[[staff.PeerStaffPublication, str], staff.StaffPublication],
                     getattr(staff, "_staff_publication_proof"))
        with build_folders.hold_publication_names((dest,)):
            saved = build_folders.reserve_publication(uuid4(), "move", (dest,), dest)
            request = staff.PeerStaffPublication(saved.operation, remote.local_machine(), (old, new), root, new)
            with self.assertRaisesRegex(staff.StaffRefused, "every affected name"):
                _ = proof(request, "move")
            build_folders.settle_publication(saved)
        with build_folders.hold_publication_names(names):
            saved = build_folders.reserve_publication(uuid4(), "move", names, dest)
            request = replace(request, operation=saved.operation)
            self.assertEqual(proof(request, "move"), staff.StaffPublication(saved.operation, "move"))
            build_folders.settle_publication(saved)

    def test_peer_proof_refuses_the_former_assignment_as_destination(self) -> None:
        root = build_folders.build_root()
        old = root / "project/models/former"
        new = root / "project/models/next"
        machine = remote.local_machine()
        names = build_folders.publication_names((old, new))
        with build_folders.hold_publication_names(names):
            saved = build_folders.reserve_publication(uuid4(), "move", names, names[0])
            request = staff.PeerStaffPublication(saved.operation, machine, (old, new), root, old)
            reply = self.cli("publication-proof", request.encode(), "move", code=2)
            self.assertIn("does not name the new assignment", reply.stderr)
            build_folders.settle_publication(saved)

    def test_move_to_unmanaged_location_settles_the_former_assignment(self) -> None:
        root = build_folders.build_root()
        old = root / "project/models/former"
        new = self.root / "outside-managed-roots"
        new.mkdir()
        machine = remote.local_machine()
        _, unit, _ = self.tree()
        former = staff.PresentWorktree(machine, old)
        _ = staff.set_worktree(unit.id, former, expected=unit.worktree)
        destination = staff.PresentWorktree(machine, new)
        names = build_folders.checkout_publication_names(old)
        self.assertEqual(staff.set_worktree(unit.id, destination, expected=former).worktree, destination)
        self.assertEqual(build_folders.publication_removal_use(names), "")

    def test_move_names_the_unmanaged_destination_with_a_managed_target_link(self) -> None:
        machine = remote.local_machine()
        root = self.private_publication_build_root()
        self.assertEqual(build_folders.build_root(), root)
        old = root / "project/models/former"
        linked = root / "project/models/linked"
        linked.mkdir(parents=True)
        new = self.root / "outside-managed-roots"
        new.mkdir()
        (new / "target").symlink_to(linked, target_is_directory=True)
        _, unit, _ = self.tree()
        former = staff.PresentWorktree(machine, old)
        _ = staff.set_worktree(unit.id, former, expected=unit.worktree)
        destination = staff.PresentWorktree(machine, new)
        names = build_folders.publication_names((old, linked))
        with mock.patch.object(build_folders, "reserve_publication", wraps=build_folders.reserve_publication) as reserve:
            self.assertEqual(staff.set_worktree(unit.id, destination, expected=former).worktree, destination)
        reserve.assert_called_once_with(mock.ANY, mock.ANY, names, build_folders.PublicationName(new.parent, new),
                                        destination_is_managed=False)
        self.assertEqual(build_folders.publication_removal_use(names), "")

    def test_move_to_an_unmanaged_mount_holds_the_former_managed_names(self) -> None:
        machine = remote.local_machine()
        build = self.private_publication_build_root()
        old = build / "project/models/former"
        new = self.root / "mounted-location"
        new.mkdir()
        _, unit, _ = self.tree()
        former = staff.PresentWorktree(machine, old)
        _ = staff.set_worktree(unit.id, former, expected=unit.worktree)
        target = staff.PresentWorktree(machine, new)
        names = build_folders.checkout_publication_names(old)
        target_stat = new.stat()
        mount = folder_publication.removal_mount
        write = cast(Callable[..., None], getattr(staff, "_store"))

        def separate_mount(descriptor: int) -> str:
            if os.path.samestat(os.fstat(descriptor), target_stat):
                return "fixture mount"
            return mount(descriptor)

        def take_former_names() -> None:
            with build_folders.hold_publication_names(names):
                self.fail("the former location must stay held")

        def observe_write(*args: object, **kwargs: object) -> None:
            self.assertIn("remains unresolved", build_folders.publication_removal_use(names))
            with self.assertRaises(build_folders.PublicationNameHeld):
                Context().run(take_former_names)
            write(*args, **kwargs)

        with (mock.patch.object(folder_publication, "removal_mount", side_effect=separate_mount),
              mock.patch.object(staff, "_store", side_effect=observe_write) as stored):
            self.assertEqual(staff.set_worktree(unit.id, target, expected=former).worktree, target)
        stored.assert_called_once()
        self.assertEqual(build_folders.publication_removal_use(names), "")

    def test_clone_retries_settle_a_committed_publication_after_a_lost_reply(self) -> None:
        source = fixture_member("producer", name="morty")
        home = staff.SessionHome(self.root / "account")
        store = cast(Callable[..., None], getattr(staff, "_store"))

        def lose_reply(*args: object, **kwargs: object) -> None:
            store(*args, **kwargs)
            raise staff.StaffUnreadable("the owner reply was lost")

        for kind in ("session", "producer"):
            with self.subTest(kind=kind):
                identity = fixture_runtime_id(f"lost-{kind}")
                path = build_folders.build_root() / "project" / "unit" / kind

                def admit() -> staff.StaffRow:
                    if kind == "session":
                        return staff.create_session("copy-session", identity,
                            staff.SessionLaunchFolder(remote.local_machine(), path), home)
                    return producer_creation.admit_clone("copy-producer", identity, staff.ProducerClone(source.id),
                        staff.PresentWorktree(remote.local_machine(), path), home)

                names = build_folders.checkout_publication_names(path)
                with (mock.patch.object(staff, "_store", side_effect=lose_reply),
                      self.assertRaisesRegex(staff.StaffUnreadable, "the owner reply was lost")):
                    _ = admit()
                row = staff.by_id(staff.native_id(identity))
                self.assertIsNotNone(row)
                self.assertIn("remains unresolved", build_folders.publication_removal_use(names))
                self.assertEqual(admit(), row)
                self.assertEqual(build_folders.publication_removal_use(names), "")

    def test_new_location_settles_only_the_finished_publications_of_other_changes(self) -> None:
        machine = remote.local_machine()
        store = cast(Callable[..., None], getattr(staff, "_store"))
        cancel = cast(Callable[[staff.StaffPublication], None], getattr(staff, "_cancel_publication"))

        for outcome in ("committed", "cancelled", "absent", "different"):
            with self.subTest(outcome=outcome):
                path = build_folders.build_root() / "project" / "unit" / outcome
                names = build_folders.checkout_publication_names(path)

                def lose_reply(*args: object, **kwargs: object) -> None:
                    if outcome == "committed":
                        store(*args, **kwargs)
                    raise staff.StaffUnreadable("the owner reply was lost")

                with (mock.patch.object(staff, "_store", side_effect=lose_reply),
                      self.assertRaisesRegex(staff.StaffUnreadable, "the owner reply was lost")):
                    _ = staff.create_session(f"first-{outcome}", fixture_runtime_id(f"first-{outcome}"),
                                             staff.SessionLaunchFolder(machine, path), staff.SessionHome(self.root / "account"))
                self.assertIn("remains unresolved", build_folders.publication_removal_use(names))
                with build_folders.hold_publication_names(names):
                    [pending] = build_folders.held_publications()
                if outcome in ("cancelled", "different"):
                    cancel(staff.StaffPublication(pending.operation, pending.purpose if outcome == "cancelled" else "other"))

                def admit() -> staff.StaffRow:
                    return staff.create_session(f"next-{outcome}", fixture_runtime_id(f"next-{outcome}"),
                                                staff.SessionLaunchFolder(machine, path), staff.SessionHome(self.root / "account"))

                if outcome in ("absent", "different"):
                    with self.assertRaisesRegex(ValueError, "remains unresolved"):
                        _ = admit()
                    self.assertIn("remains unresolved", build_folders.publication_removal_use(names))
                    continue
                with ThreadPoolExecutor(1) as pool:
                    free = copy_context()
                    with build_folders.hold_publication_names(names):
                        second = pool.submit(free.run, admit)
                        with self.assertRaises(TimeoutError):
                            _ = second.result(0.2)
                        self.assertEqual(build_folders.held_publications(), (pending,))
                    self.assertEqual(second.result(TEST_HANG_GUARD_SECS).name, f"next-{outcome}")
                self.assertEqual(build_folders.publication_removal_use(names), "")

    def test_native_id_migration_refuses_location_bearing_additions(self) -> None:
        _ = self.write_document({"schema": 2, "rows": []})
        before = staff.authority_snapshot()
        identity = staff.native_id(fixture_runtime_id("migration-with-folder"))
        path = build_folders.build_root() / "project/models/home"
        row = staff.StaffRow(identity, "session", "migration", staff.STAFF_ROOT, current_session=identity,
                             launch_folder=staff.SessionLaunchFolder(remote.local_machine(), path))
        producer = replace(row, kind="producer", worktree=staff.PresentWorktree(remote.local_machine(), path),
                           launch_folder=staff.NoSessionLaunchFolder())
        for added in (row, producer):
            with self.subTest(kind=added.kind), self.assertRaisesRegex(staff.StaffRefused, "protected location"):
                _ = staff.publish_native_ids(before, {}, (added,))
            self.assertEqual(staff.authority_snapshot(), before)

    def test_complete_authority_reports_a_named_missing_publication_receipt(self) -> None:
        _ = self.write_document({"schema": 2, "rows": []})
        publication = staff.StaffPublication(uuid4(), "unit location change")
        read = cast(Callable[[staff.StaffPublication], tuple[staff.StaffSnapshot,
                    staff.StaffPublicationReceipt | staff.MissingPublicationReceipt]],
                    getattr(staff, "_publication_receipt"))
        snapshot, receipt = read(publication)
        self.assertIs(snapshot.completeness, staff.StaffCompleteness.COMPLETE)
        self.assertIs(receipt, staff.MissingPublicationReceipt.ABSENT)

    def test_confirmed_publication_cancellation_refuses_a_late_commit(self) -> None:
        publication = staff.StaffPublication(uuid4(), "unit location change")
        cancel = cast(Callable[[staff.StaffPublication], None], getattr(staff, "_cancel_publication"))
        write = cast(Callable[..., staff.StaffRow], getattr(staff, "_transaction"))
        cancel(publication)
        snapshot = staff.authority_snapshot()
        self.assertEqual(snapshot.publication_receipts[publication.operation], staff.StaffPublicationReceipt(
            publication.purpose, staff.PublicationOutcome.CANCELLED))

        def late_commit(rows: list[staff.StaffRow]) -> staff.StaffRow:
            self.fail(f"a cancelled operation cannot edit {len(rows)} rows")

        with self.assertRaisesRegex(staff.StaffRefused, "publication was cancelled"):
            _ = write(late_commit, publication=publication)
        self.assertEqual(staff.authority_snapshot(), snapshot)

    def test_snapshots_keep_their_production_record_source(self) -> None:
        value: dict[str, object] = {"schema": 2, "rows": []}
        _ = self.write_document(value)
        self.assertFalse(staff.snapshot().production)
        self.assertFalse(staff.local_snapshot().production)
        self.assertFalse(staff.initial_snapshot().production)
        production_file = self.root / "production-staff.json"
        _ = production_file.write_text(json.dumps(value), encoding="utf-8")
        with (mock.patch.dict(os.environ),
              mock.patch.object(staff, "_default_file", return_value=production_file)):
            del os.environ["STAFF_FILE"]
            self.assertTrue(staff.snapshot().production)
            self.assertFalse(staff.local_snapshot().production)
            self.assertFalse(staff.initial_snapshot().production)
            self.assertEqual(staff.snapshot().inputs, (str(production_file.absolute()),))
            with (mock.patch.object(staff, "is_owner", return_value=False),
                  mock.patch.object(staff, "_remote", return_value=value)):
                self.assertTrue(staff.snapshot().production)

        supplied = staff.StaffSnapshot.decode(staff.snapshot().encode())
        with (staff.supplied_snapshot(supplied),
              mock.patch.object(staff, "is_owner", return_value=False),
              mock.patch.object(staff, "_remote", side_effect=AssertionError("supplied staff reached ssh"))):
            self.assertIs(staff.snapshot(), supplied)
            self.assertIs(staff.initial_snapshot(), supplied)
        self.assertFalse(staff.snapshot().production)

    def test_gate_module_writes_keep_the_inherited_staff_and_launch_folders_unchanged(self) -> None:
        from scripts.herdr import launch_records, pane_launch
        from scripts.production import gate

        inherited_state = self.root / "inherited-state"
        inherited_staff = inherited_state / "staff"
        inherited_launches = inherited_state / "herdr-panes"
        inherited_staff.mkdir(parents=True)
        inherited_launches.mkdir(parents=True)
        _ = (inherited_staff / "staff.json").write_text('{"rows": []}\n', encoding="utf-8")
        _ = (inherited_launches / "agents.json").write_text('{}\n', encoding="utf-8")

        def folder_bytes(folder: Path) -> dict[Path, bytes]:
            return {path.relative_to(folder): path.read_bytes()
                    for path in folder.rglob("*") if path.is_file()}

        before = folder_bytes(inherited_staff), folder_bytes(inherited_launches)
        module_root = self.root / "gate-module"
        module_root.mkdir()
        environment = gate.test_module_environment(module_root, {
            **os.environ,
            "STAFF_FILE": str(inherited_staff / "staff.json"),
            "HERDR_PANE_RECORD_DIR": str(inherited_launches),
        })
        self.assertEqual(environment["STAFF_FILE"], str(module_root / "staff.json"))
        self.assertEqual(environment["HERDR_PANE_RECORD_DIR"], str(module_root / "herdr-panes"))
        with mock.patch.dict(os.environ, environment):
            owner = fixture_member("showrunner", name="gate-private")
            launch = pane_launch.launch("w1:p1", owner.id, str(module_root), {}, ["claude"])
            path = launch_records.record_directory() / "agents.json"
            pane_launch.write(path, launch)
            self.assertEqual(staff.snapshot().by_id(owner.id), replace(owner,
                home=staff.SessionHome(Path.home() / ".claude")))
            self.assertEqual(launch_records.read_strict(path)["w1:p1"].get("staff_id"), owner.id)
        self.assertTrue((module_root / "staff.json").is_file())
        self.assertEqual((folder_bytes(inherited_staff), folder_bytes(inherited_launches)), before)

    def test_stopped_test_owner_removal_is_unchanged_on_a_second_run(self) -> None:
        row = fixture_member("showrunner", name="fixture",
            doc=staff.LiveDoc("natedev", self.root / "merge-gate-fixture/production.md"))
        with mock.patch.object(session_records, "session_liveness", return_value=sessions.SessionNotLive()):
            self.assertEqual(staff._remove_test_fixture(row.id), staff.FixtureRemoved(row))  # pyright: ignore[reportPrivateUsage]
            self.assertIsNone(staff.snapshot().by_id(row.id))
            before = self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns
            self.assertEqual(staff._remove_test_fixture(row.id), staff.FixtureAlreadyAbsent())  # pyright: ignore[reportPrivateUsage]
        self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), before)

    def test_primary_staff_write_refuses_test_root_documents_and_worktrees(self) -> None:
        runner, unit, _ = self.tree()
        before = self.staff_file.read_bytes()
        primary_home = self.root / "primary-home"
        primary_file = primary_home / ".local/state/staff/staff.json"
        primary_file.parent.mkdir(parents=True)
        _ = primary_file.write_bytes(before)
        for field in ("doc", "worktree"):
            path = Path("/build/claude/verify/1/target/test-runs/g-abcdefgh") / field
            with (self.subTest(field=field),
                  mock.patch.dict(os.environ, {"STAFF_FILE": "", "HOME": str(primary_home)}),
                  mock.patch.object(staff, "_file", return_value=primary_file)):
                with self.assertRaises(staff.StaffRefused) as refusal:
                    if field == "doc":
                        _ = staff.set_doc(runner.id, staff.LiveDoc("natedev", path))
                    else:
                        _ = staff.set_worktree(unit.id, staff.PresentWorktree("natedev", path), expected=unit.worktree)
                self.assertIn(str(path), str(refusal.exception))
            self.assertEqual(primary_file.read_bytes(), before)

    def test_primary_staff_write_refuses_generic_linux_and_mac_temporary_roots(self) -> None:
        runner, unit, _ = self.tree()
        before = self.staff_file.read_bytes()
        primary_home = self.root / "primary-home"
        primary_file = primary_home / ".local/state/staff/staff.json"
        primary_file.parent.mkdir(parents=True)
        _ = primary_file.write_bytes(before)
        mac_temp = "/var/folders/fixture/T"
        for root in (Path("/tmp/lint-scope-test-case/case"), Path(mac_temp) / "tmp-fixture"):
            for field in ("doc", "worktree"):
                path = root / field
                with (self.subTest(path=path),
                      mock.patch.dict(os.environ, {"STAFF_FILE": "", "HOME": str(primary_home)}),
                      mock.patch.object(staff, "_file", return_value=primary_file),
                      mock.patch("tempfile.gettempdir", return_value=mac_temp),
                      self.assertRaises(staff.StaffRefused) as refusal):
                    if field == "doc":
                        _ = staff.set_doc(runner.id, staff.LiveDoc("natedev", path))
                    else:
                        _ = staff.set_worktree(unit.id, staff.PresentWorktree("natedev", path), expected=unit.worktree)
                self.assertIn(str(path), str(refusal.exception))
                self.assertEqual(primary_file.read_bytes(), before)

    def test_primary_staff_write_refuses_fixture_ids_and_accepts_native_ids(self) -> None:
        primary_home = self.root / "guard-home"
        primary_file = primary_home / ".local/state/staff/staff.json"
        with mock.patch.dict(os.environ, {"STAFF_FILE": "", "HOME": str(primary_home)}):
            with self.assertRaisesRegex(staff.StaffRefused, "fixture runtime id cannot enter the real staff record"):
                _ = fixture_member("showrunner", name="fixture")
            self.assertFalse(primary_file.exists())

            native = staff.ensure("showrunner", name="native",
                                  runtime_id="019b3a40-4250-7000-8000-000000000101")
            before = primary_file.read_bytes()
            with self.assertRaisesRegex(staff.StaffRefused, "fixture runtime id cannot enter the real staff record"):
                _ = staff.update_current_session(native.current_session, staff.StaffId(fixture_runtime_id("restarted")))
            self.assertEqual(primary_file.read_bytes(), before)
            self.assertEqual(staff.snapshot().rows, (native,))

    def test_primary_staff_write_preserves_unchanged_fixture_rows_and_allows_cleanup(self) -> None:
        fixture = fixture_member("showrunner", name="fixture",
                                 doc=staff.LiveDoc("natedev", self.root / "fixture/production.md"))
        native = staff.ensure("showrunner", name="native",
                              runtime_id="019b3a40-4250-7000-8000-000000000101")
        primary_home = self.root / "guard-home"
        primary_file = primary_home / ".local/state/staff/staff.json"
        primary_file.parent.mkdir(parents=True)
        _ = primary_file.write_bytes(self.staff_file.read_bytes())
        with mock.patch.dict(os.environ, {"STAFF_FILE": "", "HOME": str(primary_home)}):
            changed = staff.rename(native.id, "renamed")
            self.assertEqual(changed.name, "renamed")
            self.assertEqual(staff.snapshot().by_id(fixture.id), fixture)
            before = primary_file.read_bytes()

            with self.assertRaisesRegex(staff.StaffRefused, "fixture runtime id cannot enter the real staff record"):
                _ = fixture_member("showrunner", name="new-fixture")
            self.assertEqual(primary_file.read_bytes(), before)
            with self.assertRaisesRegex(staff.StaffRefused, "fixture runtime id cannot enter the real staff record"):
                _ = staff.set_doc(fixture.id, staff.LiveDoc("natedev", Path("/srv/staff-guard/production.md")))
            self.assertEqual(primary_file.read_bytes(), before)

            with mock.patch.object(session_records, "session_liveness", return_value=sessions.SessionNotLive()):
                self.assertEqual(staff._remove_test_fixture(fixture.id), staff.FixtureRemoved(fixture))  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(staff.snapshot().rows, (changed,))

    def test_primary_staff_update_keeps_unchanged_test_root_rows(self) -> None:
        runner = fixture_member("showrunner", name="stray",
            doc=staff.LiveDoc("natedev", Path("/build/claude/verify/2/target/test-runs/g-abcdefgh/production.md")))
        unrelated = fixture_member("showrunner", name="other", runtime_id="019b3a40-4250-7000-8000-000000000102")
        primary_home = self.root / "primary-home"
        primary_file = primary_home / ".local/state/staff/staff.json"
        primary_file.parent.mkdir(parents=True)
        _ = primary_file.write_bytes(self.staff_file.read_bytes())
        with (mock.patch.dict(os.environ, {"STAFF_FILE": "", "HOME": str(primary_home)}),
              mock.patch.object(staff, "_file", return_value=primary_file)):
            changed = staff.rename(unrelated.id, "renamed")
            self.assertEqual(changed.name, "renamed")
            self.assertEqual(staff.snapshot().by_id(runner.id), runner)
        self.assertIn("/build/claude/verify/2/target/test-runs/g-abcdefgh/production.md", primary_file.read_text())

    def test_worktree_guard_changes_only_the_recorded_expected_location(self) -> None:
        _, unit, _ = self.tree()
        initial = staff.PresentWorktree("natedev", self.root / "initial")
        settled = staff.RemovedWorktree("natedev", initial.path)
        filled = staff.set_worktree(unit.id, initial, expected=unit.worktree)
        changed = staff.set_worktree(unit.id, settled, expected=filled.worktree)
        self.assertEqual(changed.worktree, settled)
        before = self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns
        self.assertEqual(staff.set_worktree(unit.id, settled, expected=initial), changed)
        self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), before)
        for expected in (initial, staff.WorktreeUnfilled(),
                         staff.RemovedWorktree("mac", initial.path),
                         staff.RemovedWorktree("natedev", self.root / "different")):
            with self.subTest(expected=expected), self.assertRaises(staff.StaffRefused):
                _ = staff.set_worktree(unit.id, staff.PresentWorktree("natedev", self.root / "third"), expected=expected)
            self.assertEqual(staff.by_id(unit.id), changed)
            self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), before)

    def test_remote_worktree_guard_transports_the_full_expected_location(self) -> None:
        runner, _, _ = self.tree()
        initial = staff.PresentWorktree("natedev", self.root / "initial")
        unit = fixture_member("unit", name="remote-guard", parent=runner.id, worktree=initial)
        settled = staff.PresentWorktree("mac", self.root / "settled")
        with self.machine("mac"):
            changed = staff.set_worktree(unit.id, settled, expected=initial)
            self.assertEqual(changed.worktree, settled)
            self.assert_refused(lambda: staff.set_worktree(unit.id,
                staff.RemovedWorktree("mac", settled.path), expected=initial))
        self.assertEqual(staff.by_id(unit.id), changed)
        command = self.ssh_commands()[0]
        for flag, value in (("--expected-state", "present"), ("--expected-machine", "natedev"),
                            ("--expected-path", str(initial.path))):
            self.assertEqual(command[command.index(flag) + 1], value)

    def test_remote_worktree_probe_reports_locks_on_the_staff_owner(self) -> None:
        self.staff_file.parent.mkdir(parents=True, exist_ok=True)
        locks = (self.staff_file.with_suffix(".json.lock"), self.staff_file.with_name("operation.lock"))
        with self.machine("mac"):
            self.assertEqual(staff.worktree_write_lock_status(), staff.StaffWorktreeWriteAvailable())
            self.assertTrue(all(not lock.exists() for lock in locks))
            for path in locks:
                with self.subTest(path=path), path.open("wb") as lock:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.assertEqual(staff.worktree_write_lock_status(), staff.StaffWorktreeWriteLockHeld(path))
            self.assertEqual(staff.worktree_write_lock_status(), staff.StaffWorktreeWriteAvailable())

    def test_promote_and_demote_preserve_the_unit_identity(self) -> None:
        parent = fixture_member("showrunner", name="sdlc")
        location = staff.PresentWorktree("natedev", self.root / "models")
        unit = fixture_member("unit", name="models", parent=parent.id, worktree=location)
        document = staff.LiveDoc("natedev", self.root / "child-production.md")
        for machine in ("natedev", "mac"):
            with self.subTest(machine=machine), self.machine(machine):
                promoted = staff.promote_unit(unit.id, name=unit.name, parent=parent.id, doc=document)
                self.assertEqual(promoted, replace(unit, kind="showrunner", unit_type=staff.NotUnit(),
                                                   worktree=staff.WORKTREE_UNFILLED, doc=document))
                child = fixture_member("unit", name="child-" + machine, parent=promoted.id)
                retained = fixture_member("worker", name="worker-" + machine, parent=promoted.id)
                destination = staff.UnitRole(unit.name, parent.id, location)
                demoted = staff.change_director(unit.id, destination)
                self.assertEqual(demoted, unit)
                self.assertEqual(staff.by_id(child.id), replace(child, parent=staff.ReportsTo(parent.id)))
                self.assertEqual(staff.by_id(retained.id), retained)
                unchanged = self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns
                self.assertEqual(staff.change_director(unit.id, destination), unit)
                self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), unchanged)
                self.assert_refused(lambda: staff.change_director(retained.id, destination))
                self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), unchanged)

    def test_promotion_keeps_the_staff_id_profile_over_the_name_profile(self) -> None:
        from scripts.lib import models_registry, registry_rows
        from scripts.lib.test_models_registry import write_registry

        parent = fixture_member("test_showrunner", name="fixture-parent")
        location = staff.PresentWorktree("natedev", self.root / "models")
        unit = fixture_member("test_unit", name="models", parent=parent.id, worktree=location)
        owner = models_registry.resolve_profile_owner("unit", unit.id, staff.snapshot())
        named = "unit.models.model"
        compact = "unit.models.compact_window"
        registry = write_registry(self.root / "promotion-models.conf", {
            "roles": {owner.key.removesuffix(".model"): "codex:astra:xhigh", "unit.models": "claude:opus:high"},
            "compact_windows": {"unit.models": "120k"},
        })
        document = staff.LiveDoc("natedev", self.root / "child-production.md")
        with mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}):
            promoted = staff.promote_unit(unit.id, name=unit.name, parent=parent.id, doc=document)

        self.assertEqual((promoted.id, promoted.kind), (unit.id, "test_showrunner"))
        saved = registry_rows.role_values(registry.read_text())
        self.assertEqual(saved[("roles", "showrunner.models.model")], "codex:astra:xhigh")
        self.assertEqual(saved[("roles", "showrunner.models.compact_window")], "120k")
        self.assertTrue(all(("roles", key) not in saved for key in (owner.key, named, compact)))

    def test_admission_publishes_identity_and_location_once_without_a_setter_window(self) -> None:
        runner = fixture_member("showrunner", name="sdlc")
        location = staff.PresentWorktree("natedev", self.root / "models")
        original = os.replace
        publications: list[dict[str, object]] = []

        def observe(temporary: Path, destination: Path) -> None:
            original(temporary, destination)
            if destination == self.staff_file:
                publications.append(cast(dict[str, object], json.loads(self.staff_file.read_text())))

        with (mock.patch.object(os, "replace", side_effect=observe),
              mock.patch.object(staff, "set_worktree", side_effect=AssertionError("second write"))):
            unit = fixture_member("unit", name="models", parent=runner.id, worktree=location)
        self.assertEqual(len(publications), 1)
        published = cast(list[dict[str, object]], publications[0]["rows"])
        self.assertEqual(next(row for row in published if row["id"] == unit.id), unit.to_json())
        self.assertEqual(unit.worktree, location)
        before = self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns
        self.assertEqual(fixture_member("unit", name="models", parent=runner.id, worktree=location), unit)
        self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), before)

    def test_admission_fills_unfilled_locations_but_refuses_wrong_kind_duplicates_and_resurrection(self) -> None:
        runner = fixture_member("showrunner", name="sdlc", doc=staff.LiveDoc("natedev", self.root / "doc.md"))
        blank = fixture_member("unit", name="models", parent=runner.id)
        location = staff.PresentWorktree("natedev", self.root / "models")
        filled = fixture_member("unit", name="models", parent=runner.id, worktree=location)
        self.assertEqual(filled, replace(blank, worktree=location))
        self.assert_refused(lambda: fixture_member("showrunner", name="wrong", worktree=location))
        self.assert_refused(lambda: fixture_member("unit", name="wrong", parent=runner.id, doc=runner.doc))
        self.assert_refused(lambda: fixture_member("unit", name="duplicate", parent=runner.id, worktree=location))
        self.assert_refused(lambda: fixture_member("unit", name="models", parent=runner.id,
                                               worktree=staff.PresentWorktree("natedev", self.root / "other")))
        removed = staff.set_worktree(filled.id, staff.RemovedWorktree(location.machine, location.path), expected=filled.worktree)
        self.assert_refused(lambda: fixture_member("unit", name="models", parent=runner.id, worktree=location))
        self.assertEqual(staff.by_id(removed.id), removed)

    def test_remote_admission_sends_the_location_in_the_owner_transaction(self) -> None:
        runner = fixture_member("showrunner", name="sdlc")
        with self.machine("mac"):
            location = staff.PresentWorktree("mac", self.root / "mac-models")
            unit = fixture_member("unit", name="models", parent=runner.id, worktree=location)
            self.assertEqual(unit.worktree, location)
            self.assertEqual(staff.by_id(unit.id), unit)
            self.assertFalse(self.mac_file.exists())
        self.assertEqual(staff.by_id(unit.id), unit)

    def test_legacy_producer_recovery_uses_the_base_peer_admission_command(self) -> None:
        _ = fixture_list_producer()
        row = fixture_member("producer", name="legacy-recovery")
        row = staff.rename(row.id, "i1716-live-recovery")
        successor = fixture_runtime_id("legacy-peer-recovery-successor")
        location = staff.PresentWorktree("mac", self.root / "producer-checkout")
        document = staff.LiveDoc("mac", self.root / "producer.md")
        with self.machine("mac"):
            admitted = staff.ensure("producer", name=row.name, worktree=location, doc=document,
                                    runtime_id=successor, recover_committed=True)
        self.assertEqual(admitted, replace(row, current_session=staff.native_id(successor),
                                          worktree=location, doc=document))
        self.assertEqual(self.ssh_commands(), [
            ["show", "--snapshot", "--gzip", "--json"],
            ["ensure", "producer", f"--name={row.name}", f"--runtime-id={successor}",
             "--worktree", "mac", str(location.path), "present", "--doc", "mac", str(document.path), "live", "--json"],
        ])

    def test_generic_mac_producer_admission_probes_only_for_the_test_kind(self) -> None:
        _ = fixture_list_producer()
        live = staff.rename(fixture_member("producer", name="fixture-live").id, "i1716-fixture-live")
        test = fixture_member("test_producer", name="unprefixed-test-producer")
        for name, kind in (("i1716-fixture-new", "test_producer"), (test.name, "test_producer"), (live.name, "producer")):
            with self.subTest(kind=kind):
                runtime = staff.native_id(fixture_runtime_id(name))
                with (self.machine("mac"), mock.patch.dict(os.environ, {"CODEX_THREAD_ID": runtime}),
                      mock.patch.object(launch_records, "newest_publication",
                                        wraps=launch_records.newest_publication) as probe):
                    launch_directory = launch_records.record_directory()
                    admitted = staff.ensure("producer", name=name, runtime_id=runtime)
                self.assertEqual((admitted.kind, admitted.current_session), (kind, runtime))
                if kind == "test_producer":
                    probe.assert_called_once_with(launch_directory, (runtime,))
                    [receipt] = admitted.owner_receipts
                    self.assertEqual((receipt.native_session, receipt.family, receipt.host), (runtime, "codex", "mac"))
                else:
                    probe.assert_not_called()
                    self.assertEqual(admitted.id, live.id)
                    self.assertEqual(admitted.owner_receipts, ())
        commands = self.ssh_commands()
        self.assertEqual([command[:2] for command in commands], [["show", "--snapshot"], ["ensure", "producer"]] * 3)
        self.assertFalse(any(argument.startswith("--producer-start=") for argument in commands[-1]))

    def test_peer_admission_sends_the_recovery_flag_only_with_the_source_owner(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        name = f"{prefix}-producer"
        runtime = fixture_runtime_id(f"{prefix}-native")
        with self.machine("mac"):
            row = staff.ensure("test_producer", name=name, runtime_id=runtime,
                               producer_start=staff.UNPROVED_NATIVE_START, recover_committed=True)
            admitted = staff.ensure("test_producer", name=name, runtime_id=runtime,
                                    producer_start=staff.UNPROVED_NATIVE_START,
                                    expected_owner=row, recover_committed=True)
        self.assertEqual(admitted, row)
        first, recovered = self.ssh_commands()
        self.assertNotIn("--recover-committed", first)
        self.assertNotIn("--expected-owner-stdin", first)
        self.assertIn("--recover-committed", recovered)
        self.assertIn("--expected-owner-stdin", recovered)

    def test_active_filters_removed_and_wrapped_rows_but_raw_identity_keeps_every_state(self) -> None:
        runners = [fixture_member("showrunner", name=name, doc=doc) for name, doc in (
            ("unfilled", staff.DocUnfilled()),
            ("live", staff.LiveDoc("natedev", self.root / "live.md")),
            ("wrapped", staff.WrappedDoc("natedev", self.root / "archive.md")))]
        units = [fixture_member("unit", name=name, parent=runners[0].id, worktree=worktree)
                 for name, worktree in (("unfilled", staff.WorktreeUnfilled()),
                     ("present", staff.PresentWorktree("natedev", self.root / "present")),
                     ("removed", staff.RemovedWorktree("natedev", self.root / "removed")))]
        record = staff.snapshot()
        self.assertCountEqual(staff.active(record, "unit"), units[:2])
        self.assertCountEqual(staff.active(record, "showrunner"), runners[:2])
        for row in (*runners, *units):
            self.assertEqual(record.by_id(row.id), row)
        self.assertEqual(record.by_path("unfilled/removed"), units[2])
        self.assertCountEqual(record.find(), [*runners, *units])

    def test_local_and_remote_retire_keep_owners_and_remove_selected_workers_and_producers(self) -> None:
        runner, unit, worker = self.tree()
        for machine in ("natedev", "mac"):
            with self.subTest(machine=machine), self.machine(machine):
                for row in (runner, unit):
                    self.assert_refused(lambda: staff.retire(row.id))
        for machine in ("natedev", "mac"):
            with self.subTest(machine=machine), self.machine(machine):
                agent = fixture_member("producer", name="test-agent-" + machine)
                self.assertEqual(staff.retire(agent.id), agent)
                self.assertIsNone(staff.by_id(agent.id))
        self.assertEqual(staff.retire(worker.id), worker)
        self.assertEqual(staff.by_id(unit.id), unit)
        self.assertEqual(staff.by_id(runner.id), runner)

    def test_local_and_remote_test_producer_retirement_preserves_live_producers(self) -> None:
        live = fixture_member("producer", name="live-producer")
        for machine in ("natedev", "mac"):
            with self.subTest(machine=machine), self.machine(machine):
                test = fixture_member("test_producer", name="test-agent-" + machine)
                self.assertEqual(staff.retire(test.id), test)
                self.assertIsNone(staff.by_id(test.id))
                self.assertEqual(staff.by_id(live.id), live)

    def test_unit_retirement_checks_liveness_under_the_record_and_row_locks(self) -> None:
        _, unit, worker = self.tree()
        before = self.staff_file.read_bytes()
        locked = False
        acquire = worker_lifecycle.acquire_flock

        def acquire_record(handle: int | worker_lifecycle.LockFileDescriptor, *, mode: int = fcntl.LOCK_EX,
                           deadline: float = worker_lifecycle.NO_LOCK_DEADLINE) -> None:
            nonlocal locked
            acquire(handle, mode=mode, deadline=deadline)
            locked = True

        def liveness(identity: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
            if locked and identity == worker.current_session:
                for member in (unit, worker):
                    with self.assertRaisesRegex(staff.StaffRefused, "another operation holds this row"):
                        with staff.slot_operation(member.id, member.name, join=False):
                            self.fail("retirement must hold the resume lock")
                return sessions.LiveSessionProcess(os.getpid())
            return sessions.SessionNotLive()

        with (mock.patch.object(worker_lifecycle, "acquire_flock", side_effect=acquire_record),
              mock.patch.object(session_records, "session_liveness", side_effect=liveness),
              self.assertRaisesRegex(staff.StaffRefused, "native session is live")):
            staff.retire_unit(unit)
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_remote_retirement_removes_members_and_records_cleanup_in_one_write(self) -> None:
        parent, unit, worker = self.tree()
        token = "a" * 32
        before = self.staff_file.read_bytes()
        with self.machine("mac"):
            with self.assertRaisesRegex(staff.StaffRefused, "workers changed"):
                staff.remove_unit_for_retirement(unit, parent, [], token)
            self.assertEqual(self.staff_file.read_bytes(), before)
            staff.remove_unit_for_retirement(unit, parent, [worker], token)
            current = staff.authority_snapshot()
            self.assertIsNone(current.by_id(unit.id))
            self.assertIsNone(current.by_id(worker.id))
            self.assertEqual(current.by_id(parent.id), parent)
            self.assertEqual(current.retirement_cleanup, {unit.id: token})
            staff.finish_unit_retirement(unit.id, token)
            self.assertEqual(staff.authority_snapshot().retirement_cleanup, {})
        self.assertFalse(self.mac_file.exists())

    def test_remove_retired_unit_reserves_members_and_checks_the_receipt_token(self) -> None:
        parent, unit, worker = self.tree()
        unit = staff.rename(unit.id, "alpha: cleanup")
        native = staff.native_id(fixture_runtime_id("replacement-session"))
        worker = staff.update_current_session(worker.current_session, native)
        location = staff.RemovedWorktree("natedev", self.root / "old", staff.ParkedBranch("models"))
        unit = staff.set_worktree(unit.id, location, expected=unit.worktree)
        seed = ImmutableGitSeed.create(self.root / "retired", "main", "Staff Test",
                                       "staff@example.invalid", {"work.txt": "merged\n"})
        origin = staff.RetiredUnitOrigin("natedev", seed.checkout, staff.OriginBranchAbsent())
        with self.subTest(publication="live owner on the other workstation"):
            mirror = remote_copy_records.RemoteMirror(unit.id, copies.SelectedRepository("models"), "mac", "models/peer", "fixture")
            with mock.patch.object(remote, "local_machine", return_value="mac"):
                copies.precheck_copy_owner(unit.id)
                copies.register_remote(mirror)
            self.assertEqual(remote_copy_records.read_remote_mirror(remote_copy_records.remote_record_path(mirror)), mirror)
            copies.unregister_remote(mirror.host, mirror.path)

        with self.subTest(publication="authority does not respond"):
            mirror = remote_copy_records.RemoteMirror(unit.id, copies.SelectedRepository("models"), "mac", "models/offline", "fixture")
            failure = staff.StaffUnreadable("natedev not reached\nfixture detail")
            with (mock.patch.object(staff, "authority_snapshot", side_effect=failure) as read,
                  redirect_stderr(io.StringIO()) as errors):
                copies.precheck_copy_owner(unit.id)
                copies.register_remote(mirror)
            self.assertEqual(read.call_count, 2)
            self.assertEqual(len(errors.getvalue().splitlines()), 1)
            self.assertIn("natedev not reached fixture detail", errors.getvalue())
            self.assertEqual(remote_copy_records.read_remote_mirror(remote_copy_records.remote_record_path(mirror)), mirror)
            copies.unregister_remote(mirror.host, mirror.path)

        for releases in (False, True):
            with self.subTest(publication="busy slot", releases=releases):
                mirror = remote_copy_records.RemoteMirror(unit.id, copies.SelectedRepository("models"), "mac",
                                             f"models/busy-{releases}", "fixture")
                lock_path = self.staff_file.parent / "rows" / f"{unit.id}.lock"
                lock_path.parent.mkdir(exist_ok=True)
                acquire = worker_lifecycle.acquire_flock
                read_owner = staff.authority_snapshot
                with (lock_path.open("a+b") as holder,
                      worker_lifecycle.operation_deadline(timeout=2 if releases else 0.1) as limit):
                    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)

                    def wait_for_slot(handle: int | worker_lifecycle.LockFileDescriptor, *,
                                      deadline: float) -> None:
                        self.assertEqual(deadline, limit)
                        if releases:
                            fcntl.flock(holder, fcntl.LOCK_UN)
                        acquire(handle, deadline=deadline)

                    def write_mirror(path: Path, text: str) -> None:
                        if releases:
                            with self.assertRaises(staff.StaffSlotBusy):
                                with staff.slot_operation(unit.id, unit.name, join=False):
                                    self.fail("publication released the staff slot")
                        else:
                            self.assertNotIn(f"STAFF_ROW_FD_{unit.id}", os.environ)
                        atomic_file.write_text_atomic(path, text)

                    def read_after_wait() -> staff.StaffSnapshot:
                        wait.assert_called_once()
                        return read_owner()

                    with (mock.patch.object(worker_lifecycle, "acquire_flock", side_effect=wait_for_slot) as wait,
                          mock.patch.object(staff, "authority_snapshot", side_effect=read_after_wait) as read,
                          mock.patch.object(copies, "write_text_atomic", side_effect=write_mirror)):
                        copies.register_remote(mirror)
                    read.assert_called_once()
                self.assertEqual(remote_copy_records.read_remote_mirror(remote_copy_records.remote_record_path(mirror)), mirror)
                copies.unregister_remote(mirror.host, mirror.path)

        with self.subTest(publication="retirement unregisters another mirror during the slot wait"):
            publishing = remote_copy_records.RemoteMirror(unit.id, copies.SelectedRepository("models"), "mac",
                                             "models/publishing", "fixture")
            retiring = replace(publishing, path="models/retiring")
            with copies.remote_lease(retiring):
                copies.register_remote(retiring)
            slot_path = self.staff_file.parent / "rows" / f"{unit.id}.lock"
            acquire = worker_lifecycle.acquire_flock

            def unregister() -> None:
                with copies.remote_lease(retiring):
                    copies.unregister_remote(retiring.host, retiring.path)

            with (ThreadPoolExecutor(max_workers=1) as retirement,
                  slot_path.open("a+b") as slot,
                  worker_lifecycle.operation_deadline(timeout=10)):
                fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)

                def wait_for_slot(handle: int | worker_lifecycle.LockFileDescriptor, *, deadline: float) -> None:
                    try:
                        retirement.submit(unregister).result(timeout=5)
                    except TimeoutError:
                        self.fail("retirement could not unregister its mirror before releasing the staff slot")
                    self.assertFalse(remote_copy_records.remote_record_path(retiring).exists())
                    fcntl.flock(slot, fcntl.LOCK_UN)
                    acquire(handle, deadline=deadline)

                with (copies.remote_lease(publishing),
                      mock.patch.object(worker_lifecycle, "acquire_flock", side_effect=wait_for_slot) as wait):
                    copies.register_remote(publishing)
                wait.assert_called_once()
            self.assertEqual(remote_copy_records.read_remote_mirror(remote_copy_records.remote_record_path(publishing)), publishing)
            copies.unregister_remote(publishing.host, publishing.path)

        before = self.staff_file.read_bytes()
        with self.subTest(scenario="unit name contains a colon"), staff.slot_operation(unit.id, unit.name), self.machine("mac"):
            busy = staff.remove_retired_unit(unit, origin)
            self.assertEqual(self.staff_file.read_bytes(), before)
            self.assertIsInstance(busy, staff.RetiredUnitRemovalRefused)
            assert isinstance(busy, staff.RetiredUnitRemovalRefused)
            self.assertEqual(busy.reason, staff.RetiredUnitRemovalFailure.MEMBER_BUSY)
            self.assertIn(unit.name, busy.detail)

        with self.machine("mac"):
            removed = staff.remove_retired_unit(unit, origin)
            record = staff.authority_snapshot()
            self.assertIsNone(record.by_id(unit.id), removed)
            self.assertIsNone(record.by_id(worker.id))
            self.assertIn(unit.id, record.retirement_cleanup)
            self.assertIsInstance(removed, staff.RetiredUnitRemoved)
            assert isinstance(removed, staff.RetiredUnitRemoved)
            receipt = removed.cleanup
            self.assertEqual(record.retirement_cleanup[unit.id], receipt)
            self.assertEqual(receipt.machine, "natedev")
            self.assertCountEqual(receipt.members, (unit.id, worker.id))
            self.assertCountEqual(receipt.sessions, (unit.current_session, worker.current_session))
            self.assertEqual(receipt.parent, parent.id)
            self.assertEqual(staff.remove_retired_unit(unit, origin), removed)
            for identity in (unit.id, worker.id, worker.current_session):
                with self.subTest(identity=identity):
                    with self.assertRaisesRegex(staff.StaffRefused, "copy cleanup is pending"):
                        _ = staff.ensure("unit", name="replacement", parent=staff.ReportsTo(parent.id), runtime_id=identity)
                    with self.assertRaisesRegex(staff.StaffRefused, "copy cleanup is pending"):
                        _ = staff.update_current_session(parent.current_session, identity)
            staff.finish_unit_retirement(unit.id, "0" * 32)
            self.assertEqual(staff.authority_snapshot().retirement_cleanup[unit.id], receipt)

        mirror = remote_copy_records.RemoteMirror(unit.id, copies.SelectedRepository("models"), "mac", "models/mirror", "fixture")
        with self.assertRaisesRegex(copies.CopyError, "copy cleanup pending"):
            copies.register_remote(mirror)
        self.assertEqual(copies.owned_remote_mirrors(unit.id), [])
        dashless = replace(mirror, owner=unit.id.replace("-", ""))
        with self.subTest(owner="the same reserved UUID without dashes"):
            with self.assertRaisesRegex(copies.CopyError, "copy cleanup pending"):
                copies.register_remote(dashless)
            self.assertEqual(copies.owned_remote_mirrors(unit.id), [])
        staff.finish_unit_retirement(unit.id, receipt.token)
        self.assertNotIn(unit.id, staff.authority_snapshot().retirement_cleanup)
        with self.assertRaisesRegex(copies.CopyError, "copy owner is absent"):
            copies.register_remote(mirror)
        replacement = staff.ensure("unit", name="replacement", parent=staff.ReportsTo(parent.id), runtime_id=unit.id)
        self.assertEqual(replacement.id, unit.id)
        with self.subTest(owner="selection uses both spellings of the UUID"):
            copies.register_remote(dashless)
            self.assertEqual(copies.owned_remote_mirrors(unit.id), copies.owned_remote_mirrors(dashless.owner))
            self.assertEqual([saved.path for saved in copies.owned_remote_mirrors(unit.id)], [mirror.path])
        self.assertEqual(staff.update_current_session(parent.current_session, worker.current_session).current_session,
                         worker.current_session)

    def test_pending_retirement_keeps_ids_and_edges_and_waits_for_workers_and_known_locations(self) -> None:
        runner = self.retirement_document(fixture_member("showrunner", name="sdlc"), "doc.md")
        child = fixture_member("showrunner", name="child", parent=runner.id)
        unit = fixture_member("unit", name="models", parent=runner.id,
                            worktree=staff.PresentWorktree("natedev", self.root / "models"))
        self.save_retirement_branch(unit)
        worker = fixture_worker("impl1", unit.id)
        staff.defer_retire((runner.id, unit.id, child.id))
        self.assertCountEqual(staff.retire_pending(), (runner.id, unit.id, child.id))
        self.assertEqual(staff.by_id(worker.id), worker)
        _ = staff.retire(worker.id)
        self.assertEqual(staff.retire_pending(), (child.id,))
        self.assertIsNone(staff.by_id(unit.id))
        self.assertEqual(staff.by_id(runner.id), replace(
            runner, doc=staff.WrappedDoc("natedev", self.root / "retirement/checkout/doc.md")))
        self.assertEqual(staff.by_id(child.id), child)
        before = self.staff_file.read_bytes()
        self.assertEqual(staff.retire_pending(), (child.id,))
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_seed_retirement_removes_the_row_and_refuses_stale_membership(self) -> None:
        runner = self.retirement_document(fixture_member("showrunner", name="sdlc"), "doc.md")
        unit = fixture_member("unit", name="models", parent=runner.id,
                            worktree=staff.PresentWorktree("natedev", self.root / "models"))
        self.save_retirement_branch(unit)
        retirement = staff.SeedInput((), (staff.SeedRetirement(unit.id, runner.id),))
        record = staff.apply_seed(retirement)
        self.assertIsNone(record.by_id(unit.id))
        self.assertEqual(record.by_id(runner.id), runner)
        before = self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns
        self.assertIsNone(staff.apply_seed(retirement).by_id(unit.id))
        self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), before)
        stale = staff.SeedInput((staff.SeedMember("unit", "unit", unit.name, unit.id, staff.KeepSeedParent()),))
        with self.assertRaises(staff.StaffNotFound):
            _ = staff.apply_seed(stale)
        self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), before)

    def test_seed_and_pending_retirement_keep_a_unit_with_a_worktree(self) -> None:
        _ = self.enterContext(mock.patch.object(production_lifecycle, "local_machine", return_value=remote.local_machine()))
        runner = self.retirement_document(fixture_member("showrunner", name="sdlc"), "doc.md")
        checkout = self.root / "retirement/checkout"
        tree = self.root / "models"
        tree.mkdir()
        unit = fixture_member("unit", name="models", parent=runner.id,
                            worktree=staff.PresentWorktree("natedev", tree))
        seed = staff.SeedInput((), (staff.SeedRetirement(unit.id, runner.id),))
        self.assertEqual(staff.apply_seed(seed).by_id(unit.id), unit)
        self.assertEqual(staff.retire_pending(), (unit.id,))
        tree.rmdir()
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(staff.retire_pending(), (unit.id,))
        self.assertIn("models", errors.getvalue())
        self.assertEqual(staff.by_id(unit.id), unit)

        unit = staff.set_worktree(unit.id, staff.RemovedWorktree("natedev", tree, staff.ParkedBranch("models")),
                                  expected=unit.worktree)
        self.save_retirement_branch(unit, "other-absent")

        def git(*args: str) -> None:
            _ = subprocess.run(["git", *args], cwd=checkout, check=True, capture_output=True,
                               timeout=TEST_HANG_GUARD_SECS)

        git("switch", "-c", "models")
        _ = (checkout / "file").write_text("unmerged\n")
        git("add", "file")
        git("commit", "-m", "Add work from the unit")
        git("branch", "journal-only")
        git("switch", "main")
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(staff.apply_seed(seed).by_id(unit.id), unit)
        self.assertIn("unmerged commits on models", errors.getvalue())
        for remote_only in (False, True):
            with self.subTest(remote_only=remote_only):
                if remote_only:
                    git("push", "origin", "models")
                    git("branch", "-D", "models")
                with redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(staff.retire_pending(), (unit.id,))
                self.assertIn("unmerged commits on models", errors.getvalue())
                self.assertEqual(staff.by_id(unit.id), unit)
        journal = unit_retirement.retirement_journal(unit)
        journal.parent.mkdir(parents=True, exist_ok=True)
        _ = journal.write_text(json.dumps({
            "session": unit.current_session, "worktree": str(tree), "checkout": str(checkout),
            "branch": "journal-only", "pane_id": "", "pane_session": "",
        }))
        git("push", "origin", "--delete", "models")
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(staff.retire_pending(), (unit.id,))
        self.assertIn("unmerged commits on journal-only", errors.getvalue())
        self.assertEqual(staff.by_id(unit.id), unit)
        git("push", "origin", "journal-only:models")
        git("merge", "--ff-only", "origin/models")
        self.assertEqual(staff.retire_pending(), ())
        self.assertIsNone(staff.by_id(unit.id))

        git("switch", "-c", "published-work")
        _ = (checkout / "file").write_text("published work\n")
        git("add", "file")
        git("commit", "-m", "Add the published unit work")
        git("push", "origin", "published-work:main")
        for local_merge in ("behind", "absent"):
            if local_merge == "absent":
                git("branch", "-D", "main")
            for operation in ("seed", "pending"):
                with self.subTest(local_merge=local_merge, operation=operation):
                    name = f"{operation}-{local_merge}"
                    candidate = fixture_member("unit", name=name, parent=runner.id, worktree=staff.RemovedWorktree(
                        "natedev", self.root / name, staff.ParkedBranch("published-work")))
                    if operation == "seed":
                        record = staff.apply_seed(staff.SeedInput((), (staff.SeedRetirement(candidate.id, runner.id),)))
                    else:
                        staff.defer_retire((candidate.id,))
                        _ = staff.retire_pending()
                        record = staff.authority_snapshot()
                    self.assertIsNone(record.by_id(candidate.id))
                    self.assertEqual(record.by_id(runner.id), runner)

    def test_staff_accessors_list_the_current_shutdown_writes(self) -> None:
        document = (CHECKOUT / "docs/as-built/staff-accessors.md").read_text(encoding="utf-8")
        row = next(line for line in document.splitlines() if line.startswith("| `scripts/agents/shutdown.py`"))
        self.assertIn("remove_unit_for_retirement", row)
        self.assertNotIn("restore_unit", row)

    def test_director_role_changes_keep_identity_workers_and_repeat_safety(self) -> None:
        parent = fixture_member("showrunner", name="sdlc")
        location = staff.PresentWorktree("natedev", self.root / "models")
        unit = fixture_member("unit", name="models", parent=parent.id, worktree=location)
        document = staff.LiveDoc("natedev", self.root / "child-production.md")
        for machine in ("natedev", "mac"):
            with self.subTest(machine=machine), self.machine(machine):
                promoted = staff.promote_unit(unit.id, name=unit.name, parent=parent.id, doc=document)
                self.assertEqual(promoted, replace(unit, kind="showrunner", unit_type=staff.NotUnit(),
                                                   worktree=staff.WORKTREE_UNFILLED, doc=document))
                child = fixture_member("unit", name="child-" + machine, parent=promoted.id)
                retained = fixture_member("worker", name="worker-" + machine, parent=promoted.id)
                destination = staff.UnitRole(unit.name, parent.id, location)
                self.assertEqual(staff.change_director(unit.id, destination), unit)
                self.assertEqual(staff.by_id(child.id), replace(child, parent=staff.ReportsTo(parent.id)))
                self.assertEqual(staff.by_id(retained.id), retained)
                unchanged = self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns
                self.assertEqual(staff.change_director(unit.id, destination), unit)
                self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), unchanged)
                self.assert_refused(lambda: staff.change_director(retained.id, destination))
                self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), unchanged)

    def test_schema_one_rewrites_as_three_without_inventing_worktrees_or_docs(self) -> None:
        runner, unit, worker = self.tree()
        _ = self.write_document({"schema": 1, "rows": [row.to_json() for row in (runner, unit, worker)]})
        record = staff.snapshot()
        read_unit, read_runner = record.by_id(unit.id), record.by_id(runner.id)
        assert read_unit is not None and read_runner is not None
        self.assertIsInstance(read_unit.worktree, staff.WorktreeUnfilled)
        self.assertIsInstance(read_runner.doc, staff.DocUnfilled)
        _ = staff.rename(unit.id, "renamed")
        document = cast(dict[str, object], json.loads(self.staff_file.read_text()))
        self.assertEqual(document["schema"], 2)
        rows = cast(list[dict[str, object]], document["rows"])
        self.assertEqual({row["id"] for row in rows}, {runner.id, unit.id, worker.id})
        self.assertTrue(all("worktree" not in row and "doc" not in row for row in rows))

    def test_staff_writes_keep_unknown_row_location_and_pause_fields(self) -> None:
        runner, unit, worker = self.tree()
        for row, other, key, state in ((unit, runner, "worktree", "parked"),
                                       (unit, runner, "worktree", "present"),
                                       (unit, runner, "worktree", "removed"),
                                       (runner, unit, "doc", "live"),
                                       (runner, unit, "doc", "wrapped")):
            with self.subTest(key=key, state=state), redirect_stderr(io.StringIO()) as errors:
                value = {**row.to_json(), "future_row": {"items": [False, None, 3]},
                         key: {"machine": "natedev", "path": str(self.root / state), "state": state,
                               "future_location": ["retained", {"revision": 2}]},
                         "paused": {"since": "2026-11-06T16:54:00-05:00", "by": "owner", "why": "review",
                                    "future_pause": {"enabled": True}}}
                if state == "parked":
                    value[key] = {**cast(dict[str, object], value[key]), "state": "removed", "branch": "feature/parked"}
                _ = self.write_document({"schema": 2, "rows": [value, other.to_json(), worker.to_json()]})
                current = staff.snapshot().by_id(row.id)
                assert current is not None
                self.assertEqual(current.unknown_fields, {"future_row": value["future_row"]})
                location = current.worktree if key == "worktree" else current.doc
                assert isinstance(location, (staff.PresentWorktree, staff.RemovedWorktree, staff.LiveDoc, staff.WrappedDoc))
                self.assertEqual(location.unknown_fields, {"future_location": ["retained", {"revision": 2}]})
                if state == "parked":
                    assert isinstance(location, staff.RemovedWorktree)
                    self.assertEqual(location.branch, staff.ParkedBranch("feature/parked"))
                assert isinstance(current.paused, staff.Paused)
                self.assertEqual(current.paused.unknown_fields, {"future_pause": {"enabled": True}})
                _ = staff.rename(other.id, "other-" + state)
                stored = cast(list[dict[str, object]], json.loads(self.staff_file.read_text())["rows"])
                self.assertEqual(next(item for item in stored if item["id"] == row.id), value)
                changed = staff.rename(row.id, "changed-" + state)
                expected = {**value, "name": changed.name}
                if row.kind in staff.FORMER_NAME_KINDS:
                    expected["former_names"] = [row.name]
                stored = cast(list[dict[str, object]], json.loads(self.staff_file.read_text())["rows"])
                self.assertEqual(next(item for item in stored if item["id"] == row.id), expected)
                self.assertEqual(errors.getvalue(), "")

    def test_owner_location_changes_keep_unknown_fields(self) -> None:
        runner, unit = self.tree()[:2]
        runner = self.retirement_document(runner, "doc.md")
        doc = runner.doc
        assert isinstance(doc, staff.LiveDoc)
        kept = {"future_location": {"items": [False, None, 3]}}
        for action in ("set_worktree", "set_doc", "retire_unit", "retire_showrunner"):
            with self.subTest(action=action):
                worktree = (staff.RemovedWorktree("natedev", self.root / "unit")
                            if action == "retire_showrunner" else
                            staff.PresentWorktree("natedev", self.root / "unit"))
                unit_value = replace(unit, worktree=worktree).to_json()
                runner_value = runner.to_json()
                unit_value["worktree"] = {**cast(dict[str, object], unit_value["worktree"]), **kept}
                runner_value["doc"] = {**cast(dict[str, object], runner_value["doc"]), **kept}
                _ = self.write_document({"schema": 2, "rows": [runner_value, unit_value]})
                target, key, path, state = unit, "worktree", worktree.path, "present"
                if action == "set_worktree":
                    path = self.root / "new-unit"
                    _ = staff.set_worktree(unit.id, staff.PresentWorktree("natedev", path), expected=worktree)
                elif action == "set_doc":
                    target, key, path, state = runner, "doc", self.root / "new-doc.md", "live"
                    _ = staff.set_doc(runner.id, staff.LiveDoc("natedev", path))
                elif action == "retire_unit":
                    self.save_retirement_branch(staff.StaffRow.from_json(unit_value))
                    staff.defer_retire((unit.id,))
                    self.assertEqual(staff.retire_pending(), ())
                    stored = cast(list[dict[str, object]], json.loads(self.staff_file.read_text())["rows"])
                    self.assertEqual(stored, [runner_value])
                    continue
                else:
                    target, key, path, state = runner, "doc", doc.path, "wrapped"
                    staff.defer_retire((runner.id,))
                    self.assertEqual(staff.retire_pending(), ())
                stored = cast(list[dict[str, object]], json.loads(self.staff_file.read_text())["rows"])
                location = next(item for item in stored if item["id"] == target.id)[key]
                self.assertEqual(location, {"machine": "natedev", "path": str(path), "state": state, **kept})

    def test_staff_read_requires_known_row_location_and_pause_fields(self) -> None:
        runner, unit, worker = self.tree()
        for key in ("kind", "id", "name", "parent"):
            with self.subTest(row_field=key):
                value = unit.to_json()
                del value[key]
                _ = self.write_document({"schema": 2, "rows": [runner.to_json(), value, worker.to_json()]})
                with self.assertRaisesRegex(staff.StaffUnreadable, "staff row must contain id, kind, name and parent"):
                    _ = staff.snapshot()
        for key, required in (("worktree", {"machine": "natedev", "path": str(self.root), "state": "present"}),
                              ("paused", {"since": "today", "by": "owner", "why": "review"})):
            for missing in required:
                with self.subTest(record=key, missing=missing):
                    value = {**unit.to_json(), key: {name: item for name, item in required.items() if name != missing}}
                    _ = self.write_document({"schema": 2, "rows": [runner.to_json(), value, worker.to_json()]})
                    with self.assertRaises(staff.StaffUnreadable):
                        _ = staff.snapshot()
        for key in ("since", "by", "why"):
            with self.subTest(pause_string=key):
                pause: dict[str, object] = {"since": "today", "by": "owner", "why": "review", key: False}
                _ = self.write_document({"schema": 2, "rows": [runner.to_json(),
                    {**unit.to_json(), "paused": pause}, worker.to_json()]})
                with self.assertRaisesRegex(staff.StaffUnreadable, "paused must contain since, by and why as strings"):
                    _ = staff.snapshot()

    def test_partial_fill_survives_an_ordinary_staff_write(self) -> None:
        runner, unit, _ = self.tree()
        other = fixture_member("unit", name="unfilled", parent=runner.id)
        location = staff.PresentWorktree("natedev", self.root / "filled")
        _ = staff.set_worktree(unit.id, location, expected=unit.worktree)
        worker = fixture_worker("test", other.id)
        record = staff.snapshot()
        filled = record.by_id(unit.id)
        assert filled is not None
        self.assertEqual(filled.worktree, location)
        for row_id in (runner.id, other.id, worker.id):
            row = record.by_id(row_id)
            assert row is not None
            self.assertNotIn("worktree", row.to_json())
            self.assertNotIn("doc", row.to_json())
        self.assertEqual(json.loads(self.staff_file.read_text())["schema"], 2)

    def test_worktree_and_doc_fields_are_admitted_only_on_their_row_kinds(self) -> None:
        runner, unit, worker = self.tree()
        for row, key, state in ((runner, "worktree", "present"), (worker, "worktree", "removed"),
                                (unit, "doc", "live"), (worker, "doc", "wrapped")):
            with self.subTest(kind=row.kind, key=key), self.assertRaises(staff.StaffUnreadable):
                _ = staff.StaffRow.from_json({**row.to_json(), key: {
                    "machine": "natedev", "path": str(self.root / "location"), "state": state,
                }})
        for row, key, state in ((unit, "worktree", "present"), (runner, "doc", "live")):
            for location in ({"machine": "natedev", "path": "relative", "state": state},
                             {"machine": "natedev", "path": str(self.root), "state": "guessed"}):
                with self.subTest(key=key, location=location), self.assertRaises(staff.StaffUnreadable):
                    _ = staff.StaffRow.from_json({**row.to_json(), key: location})

    def test_worktree_and_doc_setters_are_idempotent_and_refuse_duplicate_live_locations(self) -> None:
        runner, unit, worker = self.tree()
        other = fixture_member("unit", name="other", parent=runner.id)
        path, doc = self.root / "worktree", self.root / "production.md"
        _ = self.assert_rerun("set-worktree", unit.id, "--machine", "natedev", "--path", str(path), "--state", "present",
                              "--expected-state", "unfilled")
        _ = self.assert_rerun("set-doc", runner.id, "--machine", "natedev", "--path", str(doc), "--state", "live")
        before = self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns
        _ = staff.set_worktree(unit.id, staff.PresentWorktree("natedev", path), expected=unit.worktree)
        _ = staff.set_doc(runner.id, staff.LiveDoc("natedev", doc))
        self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), before)
        self.assert_refused(lambda: staff.set_worktree(other.id, staff.PresentWorktree("natedev", path), expected=other.worktree))
        for wrong in (runner, worker):
            self.assert_refused(lambda: staff.set_worktree(wrong.id, staff.PresentWorktree("natedev", path), expected=wrong.worktree))
        for wrong in (unit, worker):
            self.assert_refused(lambda: staff.set_doc(wrong.id, staff.LiveDoc("natedev", doc)))
        _ = staff.set_worktree(unit.id, staff.RemovedWorktree("natedev", path), expected=staff.PresentWorktree("natedev", path))
        claimed = staff.set_worktree(other.id, staff.PresentWorktree("natedev", path), expected=other.worktree)
        self.assertEqual(staff.snapshot().by_worktree("natedev", path), claimed)
        wrapped = staff.set_doc(runner.id, staff.WrappedDoc("natedev", doc))
        self.assertEqual(staff.StaffRow.from_json(wrapped.to_json()), wrapped)
        _ = doc.write_text("- **Merge checkout:** /fixture/main\n")
        alias = self.root / "alias.md"
        alias.symlink_to(doc)
        another = fixture_member("showrunner", name="another")
        for scenario in ("local alias", "missing local alias", "missing Mac live", "missing Mac wrapped"):
            if scenario == "missing local alias":
                doc.unlink()
            if scenario.startswith("missing Mac"):
                self.assertFalse(doc.exists())
                location = staff.LiveDoc("mac", doc) if scenario == "missing Mac live" else staff.WrappedDoc("mac", doc)
                _ = staff.set_doc(runner.id, location)
                binding = staff.LiveDoc("mac", doc)
            else:
                binding = staff.LiveDoc("natedev", alias)
            before = self.staff_file.read_bytes()
            for action, claim in (
                ("set", lambda: staff.set_doc(another.id, binding)),
                ("ensure", lambda: staff.ensure("showrunner", name="new", doc=binding,
                                                runtime_id=fixture_runtime_id("duplicate-doc"))),
                ("promote", lambda: staff.promote_unit(other.id, name="other", parent=runner.id, doc=binding)),
            ):
                with (self.subTest(action=action, scenario=scenario),
                      self.assertRaisesRegex(staff.StaffRefused, "already owns this document")):
                    _ = claim()
            self.assertEqual(self.staff_file.read_bytes(), before)


    def test_snapshot_finds_present_worktrees_by_machine_and_containing_path(self) -> None:
        runner, unit, _ = self.tree()
        path = self.root / "checkout"
        _ = staff.set_worktree(unit.id, staff.PresentWorktree("natedev", path), expected=unit.worktree)
        _ = staff.set_doc(runner.id, staff.LiveDoc("natedev", path / "production.md"))
        record = staff.snapshot()
        self.assertEqual(record.by_worktree("natedev", path), record.by_id(unit.id))
        self.assertEqual(record.by_worktree("natedev", path / "src/file.py"), record.by_id(unit.id))
        self.assertIsNone(record.by_worktree("mac", path))
        self.assertIsNone(record.by_worktree("natedev", self.root / "checkout-other"))
        self.assertEqual(record.by_doc("natedev", path / "production.md"), record.by_id(runner.id))
        self.assertIsNone(record.by_doc("mac", path / "production.md"))
        self.assertIsNone(record.by_doc("natedev", path / "other.md"))
        _ = staff.set_worktree(unit.id, staff.RemovedWorktree("natedev", path), expected=staff.PresentWorktree("natedev", path))
        self.assertIsNone(staff.snapshot().by_worktree("natedev", path))

    def test_producer_session_changes_save_the_previous_claude_sessions_for_release(self) -> None:
        _ = self.private_publication_build_root()
        _ = self.enterContext(mock.patch.object(review_hold, "message_state_directory", return_value=self.root / "message"))
        inbox = review_hold.release_inbox()
        home = staff.SessionHome(self.root / ".claude5")
        folder = staff.PresentWorktree("natedev", self.root / "launch")
        at = datetime.now(timezone.utc)
        with (inbox / "owner").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            producer = fixture_member("producer", name="reader", doc=staff.LiveDoc("natedev", self.root / "plan.md"))
            alternate = fixture_member("test_producer", name="i1716-reader-1")
            first = staff.publish_owner(alternate, alternate.current_session, "claude", "natedev", started_at=at)
            with self.assertRaises(staff.StaffRefused):
                _ = staff.transfer_producer(producer.id, alternate.current_session, home, folder)
            self.assertEqual(list(inbox.glob("*.json")), [])

            moved = staff.transfer_producer(producer.id, staff.native_id(fixture_runtime_id("transfer")), home, folder)
            _ = staff.ensure("producer", name=producer.name, runtime_id=fixture_runtime_id("admission"))
            second = staff.publish_owner(first, staff.native_id(fixture_runtime_id("next")), "claude", "natedev",
                                         started_at=at + timedelta(seconds=1))
            proof = staff.NativeOwnerStart("codex", "natedev", at + timedelta(seconds=2))
            switched = staff.publish_switch_owner(staff.fence_switch_owner(second),
                                                   staff.native_id(fixture_runtime_id("switch")), proof,
                                                   home=staff.SessionHome(self.root / ".codex2"))
            _ = staff.publish_owner(switched, staff.native_id(fixture_runtime_id("return")), "claude", "natedev",
                                    started_at=at + timedelta(seconds=3))
            legacy = fixture_member("producer", name="legacy", doc=staff.LiveDoc("natedev", self.root / "legacy.md"))
            _ = staff.set_home(legacy.id, staff.SessionHome(self.root / ".codex2"))
            claude = staff.update_current_session(
                legacy.current_session, staff.native_id(fixture_runtime_id("legacy-next")),
                owner_start=staff.NativeOwnerStart("claude", "natedev", at),
            )
            _ = staff.update_current_session(claude.current_session, staff.native_id(fixture_runtime_id("legacy-last")))
            self.assertCountEqual([cast(object, json.loads(path.read_text())) for path in inbox.glob("*.json")],
                                  [["deliver-kept", row.id, "--unread", row.current_session]
                                   for row in (producer, moved, first, second, legacy, claude)])

    def test_a_fixture_session_change_saves_the_unread_request_and_starts_no_worker(self) -> None:
        _ = self.private_publication_build_root()
        _ = self.enterContext(mock.patch.object(review_hold, "message_state_directory", return_value=self.root / "message"))
        producer = fixture_member("producer", name="reader", doc=staff.LiveDoc("natedev", self.root / "plan.md"))
        with mock.patch.object(review_hold, "_start_release") as launch:
            _ = staff.update_current_session(producer.current_session, staff.native_id(fixture_runtime_id("next")))
        launch.assert_not_called()
        self.assertEqual([json.loads(path.read_text()) for path in review_hold.release_inbox().glob("*.json")],
                         [["deliver-kept", producer.id, "--unread", producer.current_session]])

    def test_a_live_switch_requests_the_unread_messages_of_its_claude_source_once(self) -> None:
        _ = self.enterContext(mock.patch.object(review_hold, "message_state_directory", return_value=self.root / "message"))
        at = datetime.now(timezone.utc)
        producer = fixture_member("producer", name="reader", doc=staff.LiveDoc("natedev", self.root / "plan.md"))
        fenced = staff.fence_switch_owner(staff.record_switch_source(producer, "claude", "natedev", started_at=at))
        published = staff.publish_switch_owner(fenced, staff.native_id(fixture_runtime_id("switch")),
                                               staff.NativeOwnerStart("codex", "natedev", at),
                                               home=staff.SessionHome(self.root / ".codex2"))
        _ = staff.end_live_switch(published)
        self.assertEqual([json.loads(path.read_text()) for path in review_hold.release_inbox().glob("*.json")],
                         [["deliver-kept", producer.id, "--unread", producer.current_session]])

    def test_a_producer_transfer_sets_the_session_home_and_launch_folder_in_one_write(self) -> None:
        _ = self.private_publication_build_root()

        def fence_fixture(row: staff.StaffRow) -> staff.StaffRow:
            assert isinstance(row.ownership, staff.RecordedOwnership)
            snapshot = staff.snapshot()
            fenced = replace(row, ownership=replace(row.ownership, fenced=True))
            atomic_file.write_text_atomic(self.staff_file, replace(
                snapshot, rows=tuple(fenced if member.id == row.id else member for member in snapshot.rows)).encode())
            return fenced

        _, unit, _ = self.tree()
        morty = fixture_member("producer", name="morty", doc=staff.LiveDoc("natedev", self.root / "morty/current.md"))
        brain = fixture_member("producer", name="brain")
        session = staff.native_id(fixture_runtime_id("morty-claude"))
        home, folder = staff.SessionHome(self.root / ".claude5"), staff.PresentWorktree("natedev", self.root / "launch")
        moved = staff.transfer_producer(morty.id, session, home, folder)
        self.assertEqual(moved, replace(morty, current_session=session, home=home, worktree=folder))
        self.assertEqual(staff.by_id(morty.id), moved)
        payload = self.assert_rerun("transfer-producer", morty.id, session, "--home", str(home.path),
                                    "--machine", "natedev", "--path", str(folder.path))
        self.assertEqual(staff.StaffRow.from_json(payload), moved)
        for wrong in (brain.id, brain.current_session, unit.id):
            self.assert_refused(lambda: staff.transfer_producer(morty.id, wrong, home, folder))
        self.assert_refused(lambda: staff.transfer_producer(unit.id, session, home, folder))
        with self.assertRaises(staff.StaffNotFound):
            _ = staff.transfer_producer(staff.native_id(fixture_runtime_id("absent")), session, home, folder)
        back = staff.transfer_producer(morty.id, morty.id, staff.SessionHome(self.root / ".codex2"), folder)
        self.assertEqual(back, replace(morty, home=staff.SessionHome(self.root / ".codex2"), worktree=folder))

        prefix = f"i1716-{uuid4().hex[:8]}-1"
        producer = fixture_member("test_producer", name=f"{prefix}-producer")
        started = datetime(2026, 12, 6, tzinfo=timezone.utc)
        original = staff.publish_owner(producer, producer.current_session, "claude", "natedev", started_at=started)
        owner = staff.resolve_owner(staff.snapshot(), producer.id)
        assert isinstance(owner, staff.StaffOwner)
        successor = staff.native_id(fixture_runtime_id(f"{prefix}-successor"))
        destination = staff.PresentWorktree("mac", self.root / prefix)
        mac_start = staff.NativeOwnerStart("codex", "mac", started + timedelta(minutes=1))
        with self.machine("mac"), self.assertRaisesRegex(staff.StaffRefused, "fence the current owner"):
            _ = staff.transfer_producer(producer.id, successor, home, destination, producer_start=mac_start,
                                        expected_owner=original)
        self.assertEqual(staff.by_id(producer.id), original)
        fenced = fence_fixture(original)
        with self.machine("mac"):
            with self.assertRaisesRegex(staff.StaffRefused, "owner changed"):
                _ = staff.transfer_producer(producer.id, successor, home, destination, producer_start=mac_start,
                                            expected_owner=original)
            self.assertEqual(staff.authority_snapshot().by_id(producer.id), fenced)
            transferred = staff.transfer_producer(producer.id, successor, home, destination, producer_start=mac_start,
                                                  expected_owner=fenced)
        self.assertEqual(transferred, replace(original, current_session=successor, home=home, worktree=destination,
            ownership=staff.RecordedOwnership(owner.generation + 1, "codex", "mac"),
            owner_receipts=(*original.owner_receipts,
                            staff.OwnerReceipt(producer.id, successor, "codex", "mac", mac_start.started_at))))

        newer = staff.native_id(fixture_runtime_id(f"{prefix}-newer"))
        mac_resume = staff.NativeOwnerStart("claude", "mac", started + timedelta(minutes=2))
        for write in (
                lambda: staff.update_current_session(successor, newer, owner_start=mac_resume),
                lambda: staff.ensure("test_producer", name=producer.name, runtime_id=newer, producer_start=mac_resume)):
            with self.assertRaisesRegex(staff.StaffRefused, "owner observation"):
                _ = write()
            self.assertEqual(staff.by_id(producer.id), transferred)
        with self.machine("mac"), self.assertRaisesRegex(staff.StaffRefused, "owner changed"):
            _ = staff.update_current_session(successor, newer, expected_owner=fenced, owner_start=mac_resume)
        self.assertEqual(staff.by_id(producer.id), transferred)
        with self.machine("mac"):
            resumed = staff.update_current_session(successor, newer, expected_owner=transferred,
                                                   owner_start=mac_resume)
        self.assertEqual(resumed, replace(transferred, current_session=newer,
            ownership=staff.RecordedOwnership(owner.generation + 2, "claude", "mac"),
            owner_receipts=(*transferred.owner_receipts,
                            staff.OwnerReceipt(producer.id, newer, "claude", "mac", mac_resume.started_at))))
        retried = staff.native_id(fixture_runtime_id(f"{prefix}-retry"))
        codex_retry = replace(mac_start, started_at=started + timedelta(minutes=3))
        with self.machine("mac"):
            fenced = fence_fixture(resumed)
            with self.assertRaisesRegex(staff.StaffRefused, "owner changed"):
                _ = staff.ensure("test_producer", name=producer.name, runtime_id=retried, producer_start=codex_retry,
                                 expected_owner=resumed)
            admitted = staff.ensure("test_producer", name=producer.name, runtime_id=retried, producer_start=codex_retry,
                                    expected_owner=fenced)
        self.assertEqual(admitted, replace(resumed, current_session=retried,
            ownership=staff.RecordedOwnership(owner.generation + 3, "codex", "mac"),
            owner_receipts=(*resumed.owner_receipts,
                            staff.OwnerReceipt(producer.id, retried, "codex", "mac", codex_retry.started_at))))
        incomplete = {key: value for key, value in admitted.to_json().items() if key != "family"}
        _ = self.write_document({"schema": 2, "rows": [incomplete]})
        before = self.staff_file.read_bytes()
        for write in (
                lambda: staff.update_current_session(retried, newer, owner_start=mac_resume),
                lambda: staff.ensure("test_producer", name=producer.name, runtime_id=newer, producer_start=mac_resume)):
            with self.assertRaisesRegex(staff.StaffRefused, "incomplete owner proof"):
                _ = write()
            self.assertEqual(self.staff_file.read_bytes(), before)

    def test_test_producer_transfer_records_a_proved_start_even_on_retry(self) -> None:
        _ = self.private_publication_build_root()
        for host in ("natedev", "mac"):
            for retry in (False, True):
                with self.subTest(host=host, retry=retry):
                    prefix = f"i1716-{uuid4().hex[:8]}-1"
                    producer = fixture_member("test_producer", name=f"{prefix}-producer")
                    started = datetime(2026, 12, 6, tzinfo=timezone.utc)
                    folder = staff.PresentWorktree(host, self.root / prefix)
                    home = staff.SessionHome(self.root / ".codex4")
                    native = staff.native_id(fixture_runtime_id(f"{prefix}-destination"))
                    with self.machine(host), staff.row_operation(producer.id):
                        if retry:
                            _ = staff.transfer_producer(producer.id, native, home, folder,
                                                        producer_start=staff.UNPROVED_NATIVE_START)
                            proof = staff.NativeOwnerStart("codex", host, started)
                        else:
                            launch = pane_record.launch("w1:p1", native, str(folder.path), {}, ["codex"], kind="codex")
                            launch["written_at"] = started.isoformat()
                            pane_record.write("agents", launch)
                            proof = "probe"
                        moved = staff.transfer_producer(producer.id, native, home, folder, producer_start=proof)
                        self.assertEqual(moved.owner_receipts, (staff.OwnerReceipt(producer.id, native, "codex", host, started),))
                        later_proof = staff.NativeOwnerStart("codex", host, started + timedelta(minutes=1))
                        self.assertEqual(staff.transfer_producer(producer.id, native, home, folder,
                                                                producer_start=later_proof), moved)

    def test_document_job_plan_claim_spans_hosts_until_reply(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}"
        source = fixture_member("test_producer", name=f"{prefix}-first")
        peer = fixture_member("test_producer", name=f"{prefix}-second")
        source_job, peer_job, reviewer_job, other_job = (uuid4().hex * 2 for _ in range(4))
        digest = "a" * 64
        plan = str(self.root / "plan.md")
        other = str(self.root / "other.md")
        self.assertEqual(staff.reserve_document_job_host(source, source_job, digest, "natedev", plan_paths=(plan,)), "natedev")
        with self.machine("mac"):
            self.assertEqual(staff.reserve_document_job_host(source, source_job, digest, "mac", plan_paths=(plan,)), "natedev")
            with self.assertRaisesRegex(staff.StaffRefused, "An open designer job already owns"):
                _ = staff.reserve_document_job_host(peer, peer_job, digest, "mac", plan_paths=(plan,))
            self.assertEqual(staff.reserve_document_job_host(peer, reviewer_job, digest, "mac"), "mac")
            self.assertEqual(staff.reserve_document_job_host(peer, other_job, digest, "mac", plan_paths=(other,)), "mac")
        self.assertTrue(staff.publish_document_job_reply(source.id, staff.DocumentJobStartupExit("natedev", digest),
            source_job, staff.DocumentJobReply("interrupted", "The private pane closed.")))
        with self.machine("mac"):
            self.assertEqual(staff.reserve_document_job_host(peer, peer_job, digest, "mac", plan_paths=(plan,)), "mac")

    def test_live_document_job_publication_uses_its_reservation(self) -> None:
        caller = fixture_member("producer", name="live-document-caller")
        name = "live-document-worker"
        native = staff.native_id(fixture_runtime_id(name))
        home = staff.SessionHome(self.root)
        proof = staff.NativeOwnerStart("codex", "natedev", datetime.now(timezone.utc))
        job_id, digest = "a" * 64, "b" * 64
        with self.assertRaisesRegex(staff.StaffRefused, "no document job reservation"):
            _ = staff.publish_document_job(caller, native, name, home, proof, job_id, "reviewer")
        self.assertEqual(staff.reserve_document_job_host(caller, job_id, digest, "natedev"), "natedev")

        self.assertEqual(staff.reserve_document_job_host(caller, job_id, digest, "natedev"), "natedev")
        with self.assertRaisesRegex(staff.StaffRefused, "launch host does not match"):
            _ = staff.publish_document_job(caller, native, name, home, replace(proof, host="mac"), job_id, "reviewer")
        row = staff.publish_document_job(caller, native, name, home, proof, job_id, "reviewer")
        self.assertTrue(row.is_live_document_worker)
        self.assertEqual(staff.publish_document_job(caller, native, name, home, proof, job_id, "reviewer"), row)

    def test_live_document_job_handoff_advances_binding_and_allows_retirement(self) -> None:
        caller = fixture_member("producer", name="document-handoff-caller")
        native = staff.native_id(fixture_runtime_id("document-handoff-worker"))
        next_native = staff.native_id(fixture_runtime_id("document-handoff-replacement"))
        home = staff.SessionHome(self.root)
        proof = staff.NativeOwnerStart("codex", "natedev", datetime.now(timezone.utc))
        job_id = "a" * 64
        _ = staff.reserve_document_job_host(caller, job_id, "b" * 64, proof.host)
        row = staff.publish_document_job(caller, native, "document-handoff-worker", home, proof, job_id, "reviewer")
        moved = staff.update_current_session(native, next_native, expected_owner=row, owner_start=proof)
        self.assertEqual(moved.job_binding, staff.DocumentJobBinding(job_id, "reviewer", 2, live_worker=True))
        record = staff.snapshot()
        self.assertEqual(staff.resolve_document_job(record, native), staff.NoDocumentJob())
        active = staff.resolve_document_job(record, next_native)
        assert isinstance(active, staff.ActiveDocumentJob)
        self.assertEqual((active.owner.generation, active.owner.row), (2, moved))
        self.assertFalse(staff.retire_document_job(native, job_id))
        reply = staff.DocumentJobReply("completed", "The new native owner completed the job.")
        self.assertTrue(staff.publish_document_job_reply(caller.id, next_native, job_id, reply))
        self.assertTrue(staff.retire_document_job(next_native, job_id))
        self.assertIsNone(staff.snapshot().by_id(row.id))
        self.assertEqual(staff.document_job_reply(caller.id, job_id), reply)

    def test_one_live_document_job_reservation_binds_one_worker(self) -> None:
        caller = fixture_member("producer", name="document-reservation-caller")
        name = "document-reservation-worker"
        native = staff.native_id(fixture_runtime_id(name))
        other_native = staff.native_id(fixture_runtime_id("document-reservation-other"))
        home = staff.SessionHome(self.root)
        proof = staff.NativeOwnerStart("codex", "natedev", datetime.now(timezone.utc))
        job_id = "a" * 64
        _ = staff.reserve_document_job_host(caller, job_id, "b" * 64, proof.host)
        row = staff.publish_document_job(caller, native, name, home, proof, job_id, "reviewer")
        self.assertEqual(staff.publish_document_job(caller, native, name, home, proof, job_id, "reviewer"), row)
        for second_native, second_name in ((native, "other-name"), (other_native, name), (other_native, "other-name")):
            with self.subTest(native=second_native, name=second_name), self.assertRaises(staff.StaffRefused):
                _ = staff.publish_document_job(caller, second_native, second_name, home, proof, job_id, "reviewer")
        self.assertIsNone(staff.snapshot().by_current_session(other_native))
        reply = staff.DocumentJobReply("completed", "Done.")
        self.assertTrue(staff.publish_document_job_reply(caller.id, native, job_id, reply))
        self.assertTrue(staff.retire_document_job(native, job_id))
        with self.assertRaisesRegex(staff.StaffRefused, "already has a reply"):
            _ = staff.publish_document_job(caller, other_native, "other-name", home, proof, job_id, "reviewer")

    def test_document_job_binding_requires_the_current_test_worker(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}"
        started = datetime.now(timezone.utc)
        producer = fixture_member("test_producer", name=f"{prefix}-producer")
        showrunner = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        director = fixture_member("test_unit", name=f"{prefix}-director", parent=showrunner.id)
        placements: tuple[tuple[staff.NativeFamily, str], ...] = (("claude", "natedev"), ("codex", "mac"))
        for caller in (producer, showrunner, director):
            for family, host in placements:
                for role in ("designer", "reviewer"):
                    with self.subTest(caller=caller.kind, family=family, role=role):
                        name = f"{prefix}-{caller.kind}-{family}-{role}"
                        job_id = f"{name}-job"
                        native = staff.native_id(fixture_runtime_id(name))
                        next_native = staff.native_id(fixture_runtime_id(f"{name}-next"))
                        home = staff.SessionHome(self.root / name)
                        proof = staff.NativeOwnerStart(family, host, started)
                        row = staff.publish_document_job(caller, native, name, home, proof, job_id, role)
                        self.assertEqual(staff.publish_document_job(caller, native, name, home, proof, job_id, role), row)
                        binding = staff.resolve_document_job(staff.snapshot(), native)
                        assert isinstance(binding, staff.ActiveDocumentJob)
                        self.assertEqual(binding.binding, staff.DocumentJobBinding(job_id, role, 1))
                        self.assertEqual((binding.owner.row, binding.owner.family, binding.owner.host), (row, family, host))
                        self.assertTrue(row.reports_to(caller.id))
                        self.assertFalse(staff.retire_document_job(native, "another-job"))
                        if role == "designer":
                            _ = staff.publish_owner(row, next_native, family, host, started_at=started)
                            self.assertEqual(staff.resolve_document_job(staff.snapshot(), native), staff.NoDocumentJob())
                            self.assertIsInstance(staff.resolve_document_job(staff.snapshot(), next_native), staff.OwnerUnproved)
                            with self.assertRaises(staff.StaffRefused):
                                _ = staff.bind_document_job(binding.owner, job_id, role)
                            self.assertFalse(staff.retire_document_job(native, job_id))
                        else:
                            self.assertTrue(staff.retire_document_job(native, job_id))
                            self.assertTrue(staff.retire_document_job(native, job_id))
                            self.assertEqual(staff.resolve_document_job(staff.snapshot(), native), staff.NoDocumentJob())

        live_parent = fixture_member("showrunner", name="fixture-live-showrunner")
        live = fixture_member("worker", name=f"live-{prefix}", parent=live_parent.id)
        historical = replace(live, ownership=staff.RecordedOwnership(1, "codex", "natedev"),
                             job_binding=staff.DocumentJobBinding("old-job", "reviewer", 1))
        snapshot = staff.snapshot()
        snapshot = replace(snapshot, rows=tuple(historical if item.id == live.id else item for item in snapshot.rows))
        self.assertEqual(staff.resolve_document_job(snapshot, live.current_session), staff.NoDocumentJob())
        self.assertEqual(staff.resolve_native_owner(snapshot, live.current_session), staff.LegacyOwner(historical))

    def test_delivery_receipts_keep_unexpired_ids_after_reload(self) -> None:
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "staff.conf",
                                 "# range: 1..\ndelivery_receipt_days=3\n")
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        producer = fixture_member("test_producer", name=f"{prefix}-producer")
        now = datetime(2026, 12, 6, tzinfo=timezone.utc)
        expired_at = now - timedelta(days=4)
        recent_at = now - timedelta(days=2)
        _ = staff.publish_owner(producer, producer.current_session, "codex", "natedev", started_at=expired_at)
        owner = staff.resolve_owner(staff.snapshot(), producer.id)
        assert isinstance(owner, staff.StaffOwner)
        expired, recent = f"{prefix}-expired", f"{prefix}-recent"
        delayed, expired_delayed = f"{prefix}-delayed", f"{prefix}-expired-delayed"
        later_ids = [f"{prefix}-{index}" for index in range(300)]
        class ReceiptClock(datetime):
            current: datetime = expired_at

            @classmethod
            @override
            def now(cls, tz: tzinfo | None = None) -> datetime:
                return cls.current.astimezone(tz) if tz is not None else cls.current.replace(tzinfo=None)

        def accept(delivery_id: str) -> None:
            reservation = staff.reserve_delivery(owner, delivery_id)
            assert isinstance(reservation, staff.DeliveryReservation)
            self.assertTrue(staff.start_delivery(reservation))
            self.assertTrue(staff.mark_delivery_proof(reservation, "accepted"))
            self.assertTrue(staff.confirm_delivery(reservation))

        with mock.patch.object(staff, "datetime", ReceiptClock):
            accept(expired)
            old_attempt = staff.reserve_delivery(owner, expired_delayed)
            assert isinstance(old_attempt, staff.DeliveryReservation)
            self.assertTrue(staff.start_delivery(old_attempt))
            self.assertTrue(staff.mark_delivery_proof(old_attempt, "accepted"))
            ReceiptClock.current = recent_at
            accept(recent)
            attempt = staff.reserve_delivery(owner, delayed)
            assert isinstance(attempt, staff.DeliveryReservation)
            self.assertTrue(staff.start_delivery(attempt))
            self.assertTrue(staff.mark_delivery_proof(attempt, "accepted"))
            ReceiptClock.current = now
            self.assertTrue(staff.mark_delivery_proof(attempt, "accepted"))
            self.assertTrue(staff.confirm_delivery(old_attempt))
            self.assertTrue(staff.delivery_recorded(producer.id, expired_delayed))
            self.assertIsInstance(staff.reserve_delivery(owner, expired_delayed), staff.DeliveryRecorded)
            self.assertTrue(staff.confirm_delivery(attempt))
            for delivery_id in later_ids:
                accept(delivery_id)
            saved = staff.by_id(producer.id)
            assert saved is not None
            self.assertEqual(saved.delivery_receipts, {recent: recent_at, delayed: recent_at,
                expired_delayed: expired_at, **dict.fromkeys(later_ids, now)})
            self.assertEqual(saved.delivery_settlements[expired_delayed], now)
            self.assertFalse(staff.delivery_recorded(producer.id, expired))
            self.assertTrue(staff.delivery_recorded(producer.id, recent))
            peer = fixture_member("test_showrunner", name=f"i1716-{uuid4().hex[:8]}-peer")
            _ = staff.publish_owner(peer, peer.current_session, "codex", "mac", started_at=recent_at)
            peer_owner = staff.resolve_owner(staff.snapshot(), peer.id)
            assert isinstance(peer_owner, staff.StaffOwner)
            exported = staff.assignment_delivery_evidence(producer.id, expired_delayed)
            self.assertEqual(exported, staff.DeliveryReceiptEvidence(expired_at, now))
            imported = staff.read_delivery_evidence(staff.delivery_evidence_json(exported))
            self.assertEqual(staff.import_assignment_delivery(peer.id, expired_delayed, imported), exported)
            self.assertTrue(staff.delivery_recorded(peer.id, expired_delayed))
            self.assertIsInstance(staff.reserve_delivery(peer_owner, expired_delayed), staff.DeliveryRecorded)

    def test_assignment_delivery_import_preserves_newer_proof_and_skips_live_rows(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-3"
        showrunner = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        unit = fixture_member("test_unit", name=f"{prefix}-director", parent=showrunner.id)
        member = fixture_member("test_worker", name=f"{prefix}-review", parent=unit.id)
        now = datetime.now(timezone.utc)
        prepared = staff.PendingDelivery("prepared", 1, staff.DeliveryPhase.PREPARED)
        started = staff.PendingDelivery("started", 1, staff.DeliveryPhase.STARTED, started_at=now)
        rejected = replace(started, proof="rejected", proof_at=now + timedelta(seconds=1))
        accepted = staff.DeliveryReceiptEvidence(now + timedelta(seconds=1))
        for key, evidence in (("prepared", prepared), ("started", started), ("rejected", rejected), ("accepted", accepted)):
            with self.subTest(key=key):
                self.assertEqual(staff.import_assignment_delivery(member.id, key, evidence), evidence)
                self.assertEqual(staff.import_assignment_delivery(member.id, key, evidence), evidence)
                self.assertEqual(staff.assignment_delivery_evidence(member.id, key), evidence)
        self.assertEqual(staff.import_assignment_delivery(member.id, "rejected", started), rejected)
        self.assertEqual(staff.import_assignment_delivery(member.id, "accepted", started), accepted)
        renamed = staff.rename(member.id, f"renamed-{prefix}")
        self.assertEqual(staff.import_assignment_delivery(renamed.id, "accepted", accepted), accepted)
        live_parent = fixture_member("showrunner", name="fixture-live-parent")
        live = fixture_worker(f"live-{prefix}", live_parent.id)
        self.assertEqual(staff.import_assignment_delivery(live.id, "accepted", accepted), staff.DeliveryEvidenceUnavailable.ROLE_CHANGED)
        self.assertEqual(staff.authority_snapshot().by_id(live.id), live)

    def test_remote_producer_clone_records_the_source_and_launch_in_one_write(self) -> None:
        started = datetime(2026, 12, 6, tzinfo=timezone.utc)
        self.ssh_log.touch()
        for proved in (False, True):
            with self.subTest(proved=proved):
                prefix = f"i1716-{uuid4().hex[:8]}-1"
                source = fixture_member("test_producer", name=f"{prefix}-producer")
                name = f"fixture-clone-{prefix.removeprefix('i1716-')}"
                identity = staff.native_id(fixture_runtime_id(name))
                home = staff.SessionHome(self.root / name / ".codex4")
                folder = staff.PresentWorktree("mac", self.root / name / "launch")
                clone_of = staff.ProducerClone(source.id)
                with self.machine("mac"):
                    if proved:
                        launch = pane_record.launch("w1:p1", identity, str(folder.path), {}, ["codex"], kind="codex")
                        launch["written_at"] = started.isoformat()
                        pane_record.write("agents", launch)
                    before = len(self.ssh_commands())
                    clone = producer_creation.admit_clone(name, identity, clone_of, folder, home)
                self.assertEqual([command[0] for command in self.ssh_commands()[before:]], ["create-producer-clone"])
                expected = staff.StaffRow(identity, "test_producer", name, staff.StaffRoot(), worktree=folder,
                    current_session=identity, home=home, clone_of=clone_of,
                    owner_receipts=(staff.OwnerReceipt(identity, identity, "codex", "mac", started),) if proved else ())
                self.assertEqual(clone, expected)
                self.assertEqual(staff.by_id(identity), expected)
                self.assertEqual(clone.to_json()["clone_of"], source.id)
                self.assertEqual(staff.StaffRow.from_json(clone.to_json()), expected)
                legacy = source.to_json()
                self.assertNotIn("clone_of", legacy)
                self.assertEqual(staff.StaffRow.from_json(legacy).clone_of, staff.NotAClone())

    def test_producer_clone_refuses_a_name_claimed_before_admission(self) -> None:
        source = fixture_member("producer", name="morty")
        _ = fixture_member("producer", name="MORTY-COPY")
        folder = staff.PresentWorktree("natedev", self.root / "launch")
        home = staff.SessionHome(self.root / ".claude4")
        before = self.staff_state()
        with self.assertRaisesRegex(staff.StaffRefused, "another staff row has this name"):
            _ = producer_creation.admit_clone("morty-copy", fixture_runtime_id("fork"), staff.ProducerClone(source.id),
                                           folder, home)
        self.assertEqual(self.staff_state(), before)

    def test_producer_clone_retries_after_a_staff_write_failure(self) -> None:
        source = fixture_member("producer", name="morty")
        identity = staff.native_id(fixture_runtime_id("fork"))

        def admit() -> staff.StaffRow:
            return producer_creation.admit_clone("morty-copy", identity, staff.ProducerClone(source.id),
                staff.PresentWorktree("natedev", self.root / "launch"), staff.SessionHome(self.root / ".claude4"))

        with (mock.patch("scripts.production.staff._store", side_effect=OSError("staff write failed")),
              self.assertRaisesRegex((staff.StaffUnreadable, staff.StaffRefused), "staff write failed")):
            _ = admit()
        self.assertIsNone(staff.by_id(identity))
        clone = admit()
        self.assertEqual(staff.by_id(identity), clone)

    def test_mac_keeps_the_request_for_its_previous_session_after_a_remote_write(self) -> None:
        authority = review_hold.release_inbox()

        def forward_to_mac() -> None:
            for request in authority.glob("*.json"):
                args = cast(list[str], json.loads(request.read_text()))
                if args[-1] == "mac":
                    self.assertEqual(staff.main(["request-unread", args[1], args[3], "--json"]), 0)
                    request.unlink()

        producer = fixture_member("producer", name="planner", doc=staff.LiveDoc("mac", self.root / "plan.md"))
        session = staff.native_id(fixture_runtime_id("planner-successor"))
        with (self.machine("mac"),
              mock.patch.object(review_hold, "message_state_directory", return_value=self.root / "mac-message"),
              (review_hold.release_inbox() / "owner").open("a") as lock):
            fcntl.flock(lock, fcntl.LOCK_EX)
            changed = staff.update_current_session(producer.current_session, session)
            forward_to_mac()
            request, payload = review_hold.release_request(
                [*review_hold.kept_command(producer.id), "--unread", producer.current_session])
            self.assertEqual(request.read_text(), payload)
        self.assertEqual(changed.current_session, session)
        self.assertEqual(staff.by_id(producer.id), changed)

        runner = fixture_member("showrunner", name="worker-runner")
        errors = io.StringIO()
        with redirect_stderr(errors):
            _ = staff.update_current_session(runner.current_session, staff.native_id(fixture_runtime_id("unknown-host")))
        self.assertIn("previous host is unknown", errors.getvalue())
        unit = fixture_member("unit", name="models", parent=runner.id,
                              worktree=staff.PresentWorktree("mac", self.root / "models"))
        worker = fixture_member("worker", name="impl", parent=unit.id)
        with (self.machine("mac"),
              mock.patch.object(review_hold, "message_state_directory", return_value=self.root / "mac-message"),
              (review_hold.release_inbox() / "owner").open("a") as lock):
            fcntl.flock(lock, fcntl.LOCK_EX)
            _ = staff.update_current_session(worker.current_session, staff.native_id(fixture_runtime_id("next-worker")))
            forward_to_mac()
            request, payload = review_hold.release_request(
                [*review_hold.kept_command(worker.id), "--unread", worker.current_session])
            self.assertEqual(request.read_text(), payload)

            write_private_build_roots(Path(os.environ["CONF_DIR"]) / "build_folders.conf", self.root, "mac")
            destination = self.root / "build/project/planner/next"
            destination.mkdir(parents=True)
            successor = staff.native_id(fixture_runtime_id("managed-transfer"))
            moved = staff.transfer_producer(producer.id, successor, staff.SessionHome(self.root / "account"),
                                            staff.PresentWorktree("mac", destination))
            self.assertEqual(moved.current_session, successor)
            self.assertTrue(any(command[0] == "--publication" and command[2] == "transfer-producer"
                                for command in self.ssh_commands()))
            forward_to_mac()
            request, payload = review_hold.release_request(
                [*review_hold.kept_command(producer.id), "--unread", session])
            self.assertEqual(request.read_text(), payload)

        with (mock.patch.object(review_hold, "message_state_directory", return_value=self.root / "message"),
              (review_hold.release_inbox() / "owner").open("a") as lock):
            fcntl.flock(lock, fcntl.LOCK_EX)
            inbox = review_hold.release_inbox()
            _ = staff.update_current_session(successor, staff.native_id(fixture_runtime_id("in-process")))
            self.assertEqual([json.loads(path.read_text()) for path in inbox.glob("*.json")],
                             [["deliver-kept", producer.id, "--unread", successor, "mac"]])

    def test_a_remote_producer_transfer_uses_one_owner_write(self) -> None:
        morty = fixture_member("producer", name="morty")
        session = staff.native_id(fixture_runtime_id("morty-claude"))
        home, folder = staff.SessionHome(self.root / "mac/.claude5"), staff.PresentWorktree("mac", self.root / "mac/launch")
        with self.machine("mac"):
            moved = staff.transfer_producer(morty.id, session, home, folder)
        self.assertEqual([command[0] for command in self.ssh_commands()], ["show", "transfer-producer"])
        self.assertEqual(moved, replace(morty, current_session=session, home=home, worktree=folder))
        self.assertEqual(staff.by_id(morty.id), moved)

        with self.subTest(operation="producer creation"):
            registry = Path(os.environ["CONF_DIR"]) / "models.conf"
            marker = f"mac:{'1' * 32}"
            with (self.machine("mac"),
                  mock.patch.dict(os.environ, {"MODELS_CONFIG_PUBLISH": "0"})):
                _ = staff.producer_creation_registry("claim", "dwight", marker)
                self.assertEqual(staff.producer_creation_registry("read", "Dwight"),
                                 staff.RecordedProducerCreation("dwight", marker))
                with self.assertRaisesRegex(staff.StaffRefused, "the creation record is on mac"):
                    _ = staff.producer_creation_registry("claim", "Dwight", f"natedev:{'1' * 32}")
                with self.assertRaisesRegex(staff.StaffRefused, "the creation record is on mac"):
                    _ = staff.producer_creation_registry("finish", "dwight", f"natedev:{'1' * 32}")
                self.assertEqual(staff.producer_creation_registry("read", "dwight"),
                                 staff.RecordedProducerCreation("dwight", marker))
                _ = staff.producer_creation_registry("finish", "Dwight", marker)
                self.assertEqual(staff.producer_creation_registry("read", "dwight"),
                                 staff.ProducerCreationRegistryStatus.ABSENT)
            self.assertNotIn("dwight", registry.read_text())
            self.assertEqual([command[:2] for command in self.ssh_commands()[2:]],
                             [["producer-creation", action] for action in
                              ("claim", "read-named", "claim", "finish", "read-named", "finish", "read-named")])

    def test_old_caller_reads_a_marker_from_the_new_owner(self) -> None:
        registry = Path(os.environ["CONF_DIR"]) / "models.conf"
        marker = f"mac:{'1' * 32}"
        _ = registry.write_text(f"[producer_creations]\ndwight={marker}\n")
        with (self.machine("mac"),
              mock.patch.dict(os.environ, {"MODELS_CONFIG_PUBLISH": "0"})):
            result = subprocess.run(["ssh", "-o", "BatchMode=yes", "natedev",
                "~/.claude/scripts/lib/py ~/.claude/scripts/production/staff.py "
                + "producer-creation read --name=Dwight --marker= --json"],
                # The old caller also gave ssh no input. An open stdin keeps the fake ssh read from its end.
                stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, json.dumps(marker) + "\n")

    def test_new_caller_reads_a_marker_from_the_old_owner(self) -> None:
        marker = f"mac:{'1' * 32}"
        actions: list[str] = []

        def old_owner(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            remote = shlex.split(command[-1])
            self.assertEqual(remote[2], "producer-creation")
            self.assertIn("--name=Dwight", remote)
            action = remote[3]
            actions.append(action)
            if action == "read-named":
                return subprocess.CompletedProcess(command, 2, "", "usage: staff.py producer-creation ...\n"
                    + "staff.py producer-creation: error: argument creation_action: invalid choice: 'read-named' "
                    + "(choose from 'read', 'claim', 'finish')\n")
            self.assertEqual(action, "read")
            return subprocess.CompletedProcess(command, 0, json.dumps(marker), "")

        with self.machine("mac"), mock.patch.object(subprocess, "run", side_effect=old_owner):
            self.assertEqual(staff.producer_creation_registry("read", "Dwight"),
                             staff.RecordedProducerCreation("Dwight", marker))
        self.assertEqual(actions, ["read-named", "read"])

    def test_a_producer_launch_folder_owns_no_path_and_two_producers_share_it(self) -> None:
        _, unit, _ = self.tree()
        folder = staff.PresentWorktree("natedev", self.root)
        morty = fixture_member("producer", name="morty", worktree=folder)
        brain = fixture_member("producer", name="brain", worktree=folder)
        checkout = self.root / "checkout"
        unit = staff.set_worktree(unit.id, staff.PresentWorktree("natedev", checkout), expected=unit.worktree)
        record = staff.snapshot()
        self.assertEqual((morty.worktree, brain.worktree), (folder, folder))
        self.assertIsNone(record.by_worktree("natedev", self.root / "unowned"))
        self.assertEqual(record.by_worktree("natedev", checkout / "src"), unit)

    def test_remote_setters_use_one_owner_write_and_preserve_the_other_field(self) -> None:
        runner, unit, _ = self.tree()
        path = self.root / "mac" / "worktree"
        with self.machine("mac"):
            self.assertNotIn("STAFF_FILE", os.environ)
            changed = staff.set_worktree(unit.id, staff.PresentWorktree("mac", path), expected=unit.worktree)
            self.assertEqual(changed.worktree, staff.PresentWorktree("mac", path))
            changed_doc = staff.set_doc(runner.id, staff.LiveDoc("mac", path / "production.md"))
        commands = self.ssh_commands()
        self.assertEqual([command[0] for command in commands], ["set-worktree", "set-doc"])
        self.assertEqual(staff.by_id(unit.id), changed)
        self.assertEqual(staff.by_id(runner.id), changed_doc)
        self.assertFalse(self.mac_file.exists())

    def test_launcher_names_are_accepted_without_a_fixed_role_suffix(self) -> None:
        runner = fixture_member("showrunner", name="sdlc")
        unit = fixture_member("unit", name="models", parent=runner.id)
        for prefix, slot in (("bevy_brp", "impl"), ("hana_catalyst-lfo", "review"),
                             ("cargo-liner", "berth-hook"), ("cargo-liner-style", "modules-judge"),
                             ("claude-build-followups-two-accounts", "writer"),
                             ("cargo-liner-tile", "review_m73"), ("3D.Project", "audit")):
            with self.subTest(prefix=prefix, slot=slot):
                result = subprocess.run(["bash", str(CHECKOUT / "scripts/direct/worker_name.sh"),
                                         str(self.root), slot, "impl", prefix],
                                        capture_output=True, text=True, check=True, timeout=TEST_HANG_GUARD_SECS)
                name = result.stdout.strip()
                _ = staff.WorkerName.parse(name)
                row = fixture_worker(name, unit.id)
                self.assertEqual(row.name, name)
                self.assertEqual(staff.by_id(row.id), row)

    def test_pending_showrunner_retirement_waits_for_direct_workers_without_rolling_back_other_rows(self) -> None:
        runner = fixture_member("showrunner", name="sdlc", doc=staff.LiveDoc("natedev", self.root / "sdlc.md"))
        worker = fixture_worker("sdlc-handler-astra-reviewer", runner.id)
        other = fixture_member("showrunner", name="unheld", doc=staff.LiveDoc("natedev", self.root / "unheld.md"))
        staff.defer_retire((runner.id, other.id))
        self.assertEqual(staff.retire_pending(), (runner.id,))
        self.assertEqual(staff.by_id(other.id), replace(other, doc=staff.WrappedDoc("natedev", self.root / "unheld.md")))
        self.assertEqual(staff.by_id(worker.id), worker)
        self.assert_refused(lambda: staff.retire(runner.id))
        _ = staff.retire(worker.id)
        self.assertEqual(staff.retire_pending(), ())
        self.assertEqual(staff.by_id(runner.id), replace(runner, doc=staff.WrappedDoc("natedev", self.root / "sdlc.md")))

    def test_row_write_transport_refuses_unit_and_showrunner_retirement(self) -> None:
        runner = fixture_member("showrunner", name="sdlc")
        unit = fixture_member("unit", name="models", parent=runner.id)
        before = self.staff_file.read_bytes()
        refused = self.cli("retire", unit.id, "--row-write", "--json", code=2)
        self.assertIn("worker", refused.stderr)
        self.assertEqual(self.staff_file.read_bytes(), before)
        empty = fixture_member("showrunner", name="empty")
        before = self.staff_file.read_bytes()
        refused = self.cli("retire", empty.id, "--row-write", "--json", code=2)
        self.assertIn("worker", refused.stderr)
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_showrunner_worker_paths_printed_by_show_round_trip_through_get(self) -> None:
        runner = fixture_member("showrunner", name="sdlc")
        worker = fixture_worker("sdlc-handler-astra-reviewer", runner.id)
        line = next(line for line in self.cli("show").stdout.splitlines() if line.startswith(worker.id))
        path = line.split()[2]
        self.assertEqual(staff.by_path(path), worker)
        self.assertEqual(staff.snapshot().by_path(path), worker)
        self.assertEqual(cast(object, json.loads(self.cli("get", path, "--json").stdout)), worker.to_json())

    def assert_refused(self, action: Callable[[], object]) -> None:
        before = self.staff_file.read_bytes()
        with self.assertRaises(staff.StaffRefused):
            _ = action()
        self.assertEqual(self.staff_file.read_bytes(), before)

    def assert_rerun(self, *arguments: str) -> object:
        first = self.cli(*arguments, "--json")
        before = self.staff_file.read_bytes()
        second = self.cli(*arguments, "--json")
        self.assertEqual(self.staff_file.read_bytes(), before)
        self.assertIn("unchanged", second.stderr)
        initial = cast(object, json.loads(first.stdout))
        repeated = cast(object, json.loads(second.stdout))
        if arguments[0] == "retire":
            self.assertIsNone(repeated)
        else:
            self.assertEqual(repeated, initial)
        return initial

    def run_writers(self, kind: staff.Kind, names: tuple[str, str], parent: staff.StaffId | None) -> list[str]:
        context = multiprocessing.get_context("fork")
        ready = context.Barrier(3)
        processes: list[BaseProcess] = []
        results: list[Connection] = []
        try:
            for name in names:
                receive, send = context.Pipe(duplex=False)
                # fork runs on Unix, where Pipe returns Connection; typeshed also
                # includes the Windows-only PipeConnection alternative here.
                results.append(cast(Connection, cast(object, receive)))
                process = context.Process(target=concurrent_ensure, args=(ready, send, kind, name, parent))
                processes.append(process)
                process.start()
                send.close()
            _ = ready.wait(timeout=TEST_HANG_GUARD_SECS)
            for process in processes:
                process.join(timeout=TEST_HANG_GUARD_SECS)
                self.assertFalse(process.is_alive(), "concurrent staff writer did not finish")
                self.assertEqual(process.exitcode, 0)
            ids: list[str] = []
            for result in results:
                success, value = cast(tuple[bool, str], result.recv())
                self.assertTrue(success, value)
                ids.append(value)
            return ids
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                process.join(timeout=TEST_HANG_GUARD_SECS)
                process.close()
            for result in results:
                result.close()

    def test_worker_names_accept_numbered_and_custom_slots_and_refuse_invalid_shapes(self) -> None:
        for role in ("impl", "test", "fix", "review", "designer", "reviewer"):
            for number in (1, 12):
                with self.subTest(role=role, number=number):
                    name = staff.WorkerName.parse(f"{role}{number}")
                    self.assertEqual(name.value, f"{role}{number}")
        for text in ("impl0", "bob1", "impl-1", "impl1x"):
            with self.subTest(name=text):
                self.assertEqual(staff.WorkerName.parse(text).value, text)
        for invalid in ("", " impl1", "impl1 ", "impl 1", "impl/1", "impl1\n", "impl\t1", "impl\x001"):
            with self.subTest(invalid=invalid), self.assertRaises(staff.StaffRefused):
                _ = staff.WorkerName.parse(invalid)

    def test_live_worker_names_preserve_their_full_identity(self) -> None:
        names = (
            "impl", "impl2", "test", "review2", "fix3", "code1", "ui2",
            "widget-impl", "widget-test2", "sdlc-handler-astra-designer",
            "sdlc-handler-astra-reviewer",
        )
        for text in names:
            with self.subTest(name=text):
                parsed = staff.WorkerName.parse(text)
                self.assertEqual(parsed.value, text)

    def test_ensure_worker_reuses_its_row_after_unit_move_and_rename(self) -> None:
        runner = fixture_member("showrunner", name="sdlc")
        unit = fixture_member("unit", name="models", parent=runner.id)
        runtime_id = fixture_runtime_id("moved-worker-backend")
        worker = fixture_worker("impl", unit.id, runtime_id=runtime_id)
        before = self.staff_file.read_bytes()
        self.assertEqual(fixture_worker("impl", unit.id), worker)
        self.assertEqual(self.staff_file.read_bytes(), before)
        self.assertEqual(worker.id, runtime_id)
        self.assertNotIn(worker.id, (runner.id, unit.id))
        destination = fixture_member("showrunner", name="tools")
        _ = staff.move(unit.id, staff.ReportsTo(destination.id))
        _ = staff.rename(unit.id, "registry")
        self.assertEqual(fixture_worker("impl", unit.id), worker)
        self.assertEqual(staff.by_path("tools/registry/impl"), worker)
        self.assertEqual(set(worker.to_json()), {"id", "kind", "name", "parent", "current_session"})
        _ = staff.retire(worker.id)
        self.assertIsNone(staff.by_id(worker.id))

    def test_workers_accept_unit_and_showrunner_parents_and_refuse_invalid_parents(self) -> None:
        runner, unit, ordinary = self.tree()
        designer = fixture_worker("sdlc-handler-astra-designer", runner.id)
        reviewer = fixture_worker("sdlc-handler-astra-reviewer", runner.id)
        self.assertEqual((designer.parent, reviewer.parent), (staff.ReportsTo(runner.id), staff.ReportsTo(runner.id)))
        self.assertEqual(fixture_worker(designer.name, runner.id), designer)
        direct_test = fixture_worker("test", runner.id)
        self.assertEqual(staff.by_path("sdlc/test"), direct_test)
        for parent, name in ((ordinary.id, "fix"), (MISSING_ID, "impl")):
            with self.subTest(parent=parent, name=name):
                self.assert_refused(lambda: fixture_worker(name, parent))
        self.assert_refused(lambda: fixture_member("worker", name="impl"))
        unit_reviewer = fixture_worker("review", unit.id)
        self.assertEqual(unit_reviewer.parent, staff.ReportsTo(unit.id))

    def test_row_round_trip_is_frozen_and_stores_only_membership(self) -> None:
        _, _, worker = self.tree()
        self.assertEqual(set(worker.to_json()), {"id", "kind", "name", "parent", "current_session"})
        self.assertEqual(staff.StaffRow.from_json(worker.to_json()), worker)
        with self.assertRaises(FrozenInstanceError):
            setattr(worker, "name", "test1")

    def test_write_verbs_are_rerun_safe_and_cli_reports_unchanged(self) -> None:
        _ = self.assert_rerun("ensure", "showrunner", "--name", "sdlc",
                              "--runtime-id", fixture_runtime_id("cli-sdlc"))
        showrunner = staff.by_path("sdlc")
        assert showrunner is not None
        _ = staff.set_code_mode(showrunner.id)
        self.assertEqual(self.assert_rerun("clear-code-mode", showrunner.id), showrunner.to_json())
        _ = self.assert_rerun("ensure", "unit", "--name", "models", "--parent", showrunner.id,
                              "--runtime-id", fixture_runtime_id("cli-models"))
        unit = staff.by_path("sdlc/models")
        assert unit is not None
        _ = self.assert_rerun("ensure-worker", fixture_runtime_id("cli-impl1"), "--name", "impl1",
                              "--parent", unit.id)
        self.assertEqual(len(staff.find(kind="worker", parent=unit.id)), 1)
        _ = self.assert_rerun("rename", unit.id, "--name=registry")
        other = fixture_member("showrunner", name="natedev")
        _ = self.assert_rerun("move", unit.id, f"--parent={other.id}")
        _ = self.assert_rerun("move", other.id, f"--parent={showrunner.id}")
        _ = self.assert_rerun("move", other.id, "--parent=none")
        worker = staff.find(kind="worker", parent=unit.id)[0]
        _ = self.assert_rerun("retire", worker.id)
        before = self.staff_file.read_bytes()
        with redirect_stderr(io.StringIO()) as errors:
            self.assertIsNone(staff.retire(worker.id))
        self.assertIn("unchanged", errors.getvalue())
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_api_noops_return_the_existing_row_and_preserve_bytes(self) -> None:
        showrunner, unit, worker = self.tree()
        for row in (showrunner, unit, worker):
            before = self.staff_file.read_bytes()
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(fixture_member(row.kind, name=row.name, parent=row.parent), row)
            self.assertIn("unchanged", errors.getvalue())
            self.assertEqual(self.staff_file.read_bytes(), before)
        for action in (lambda: staff.rename(unit.id, unit.name), lambda: staff.move(unit.id, unit.parent)):
            before = self.staff_file.read_bytes()
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(action(), unit)
            self.assertIn("unchanged", errors.getvalue())
            self.assertEqual(self.staff_file.read_bytes(), before)

    def test_profile_rename_requires_the_registry_before_changing_staff(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}"
        owner = fixture_member("test_showrunner", name=f"{prefix}-original")
        destination = f"{prefix}-renamed"
        registry = self.root / "rename" / "models.conf"
        before = self.staff_state()
        with mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}):
            with self.assertRaises(staff.StaffUnreadable) as error:
                _ = staff.rename(owner.id, destination)
            self.assertIsInstance(error.exception.__cause__, FileNotFoundError)
            self.assertEqual(self.staff_state(), before)
            _ = write_config_fixture(registry)
            self.assertEqual(staff.rename(owner.id, destination).name, destination)

    def test_rename_leaves_the_live_qualified_profile_in_place(self) -> None:
        from scripts.lib.test_models_registry import write_registry

        parent = fixture_member("test_showrunner", name="shared-parent")
        unit = fixture_member("test_unit", name="desk", parent=parent.id)
        root = fixture_member("showrunner", name="live-root")
        live = fixture_member("showrunner", name=parent.name, parent=root.id)
        director = fixture_member("unit", name=unit.name, parent=live.id)
        self.assertEqual((parent.kind, live.kind, unit.kind, director.kind),
                         ("test_showrunner", "showrunner", "test_unit", "unit"))
        registry = write_registry(self.root / "rename.conf", {"roles": {
            "unit.shared-parent/desk": "claude:haiku:high",
            staff.test_unit_profile_key(unit.id).removesuffix(".model"): "claude:opus:high",
        }})
        before = registry.read_bytes()
        with mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}):
            _ = staff.rename(unit.id, "studio")
        self.assertEqual(registry.read_bytes(), before)

    def test_promotion_separates_the_live_showrunner_profile(self) -> None:
        from scripts.lib import models_registry, registry_rows
        from scripts.lib.test_models_registry import write_registry

        parent = fixture_member("test_showrunner", name="parent")
        unit = fixture_member("test_unit", name="desk", parent=parent.id,
                              worktree=staff.PresentWorktree("natedev", self.root / "desk"))
        live = fixture_member("showrunner", name="studio")
        registry = write_registry(self.root / "promotion.conf", {"roles": {
            "showrunner.studio": "claude:haiku:high", "unit.desk": "claude:sonnet:high",
        }})
        with mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}):
            promoted = staff.promote_unit(unit.id, name=live.name, parent=parent.id,
                                          doc=staff.LiveDoc("natedev", self.root / "studio.md"))
            for member, value in ((promoted, "claude:sonnet:high"), (live, "claude:haiku:high")):
                owner = models_registry.resolve_profile_owner("showrunner", member.id, staff.snapshot())
                profile = models_registry.resolve_owned_profile(owner, models_registry.preview_snapshot())
                self.assertEqual(profile.triple.value(), value)

            promoted_key = models_registry.resolve_profile_owner("showrunner", promoted.id, staff.snapshot()).key
            _ = staff.rename(live.id, "another-studio")
            owner = models_registry.resolve_profile_owner("showrunner", promoted.id, staff.snapshot())
            profile = models_registry.resolve_owned_profile(owner, models_registry.preview_snapshot())
            self.assertEqual((profile.key, profile.triple.value()), (promoted_key, "claude:sonnet:high"))
            direct = models_registry.resolve_profile("showrunner", promoted.name, "", promoted.id, "",
                                                     models_registry.preview_snapshot(), kind=promoted.kind)
            self.assertEqual(direct.key, promoted_key)
            fallback_file = write_registry(self.root / "fallback.conf", {"roles": {"showrunner.studio": "claude:haiku:high"}})
            with mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(fallback_file)}):
                fallback = models_registry.resolve_owned_profile(owner, models_registry.preview_snapshot())
                self.assertEqual(fallback.key, "showrunner.studio.model")

            settings = [registry_rows.RowChange("roles", "showrunner.studio", "showrunner.studio=claude:haiku:high"),
                        registry_rows.RowChange("compact_windows", "showrunner.studio", "showrunner.studio=120k")]
            _ = registry.write_text(registry_rows.replay(registry.read_text(), settings, False))
            renamed = staff.rename(promoted.id, "new-studio")
            owner = models_registry.resolve_profile_owner("showrunner", renamed.id, staff.snapshot())
            self.assertEqual(models_registry.resolve_owned_profile(owner, models_registry.preview_snapshot()).triple.value(),
                             "claude:sonnet:high")
            destination = staff.UnitRole(renamed.name, parent.id, staff.PresentWorktree("natedev", self.root / "desk"))
            demoted = staff.change_director(renamed.id, destination)
            owner = models_registry.resolve_profile_owner("unit", demoted.id, staff.snapshot())
            profile = models_registry.resolve_owned_profile(owner, models_registry.preview_snapshot())
            self.assertEqual(profile.triple.value(), "claude:sonnet:high")
        saved = registry_rows.role_values(registry.read_text())
        self.assertNotIn(("roles", promoted_key), saved)
        self.assertNotIn(("roles", "showrunner.new-studio.model"), saved)
        self.assertEqual(saved["roles", "unit.new-studio.compact_window"], "120k")
        self.assertEqual(saved["roles", "showrunner.another-studio.model"], "claude:haiku:high")

    def test_rename_preserves_the_only_staff_id_destination(self) -> None:
        from scripts.lib import registry_rows
        from scripts.lib.test_models_registry import write_registry

        parent = fixture_member("test_showrunner", name="parent")
        unit = fixture_member("test_unit", name="desk", parent=parent.id)
        root = fixture_member("showrunner", name="live-root")
        live = fixture_member("showrunner", name=parent.name, parent=root.id)
        _ = fixture_member("unit", name="studio", parent=live.id)
        key = staff.test_unit_profile_key(unit.id).removesuffix(".model")
        registry = write_registry(self.root / "shared.conf", {"roles": {
            key: "codex:astra:xhigh", "unit.studio": "claude:haiku:high",
            "unit.parent/studio": "claude:sonnet:high", "unit.parent/desk": "claude:opus:high",
            "unit.desk": "claude:sonnet:high",
        }, "compact_windows": {"unit.parent/desk": "120k"}})
        with mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}):
            _ = staff.rename(unit.id, "studio")
        saved = registry_rows.role_values(registry.read_text())
        self.assertEqual(saved["roles", key + ".model"], "codex:astra:xhigh")
        self.assertEqual(saved["roles", key + ".compact_window"], "120k")
        self.assertEqual(saved["roles", "unit.studio.model"], "claude:haiku:high")
        self.assertEqual(saved["roles", "unit.parent/studio.model"], "claude:sonnet:high")
        self.assertNotIn(("roles", "unit.parent/desk.model"), saved)
        self.assertNotIn(("roles", "unit.desk.model"), saved)

    def test_rename_preserves_an_existing_staff_id_override(self) -> None:
        from scripts.lib import models_registry, registry_rows
        from scripts.lib.test_models_registry import write_registry

        parent = fixture_member("test_showrunner", name="parent")
        unit = fixture_member("test_unit", name="desk", parent=parent.id)
        live = fixture_member("showrunner", name="live")
        _ = fixture_member("unit", name="studio", parent=live.id)
        key = staff.test_unit_profile_key(unit.id)
        registry = write_registry(self.root / "existing.conf", {"roles": {
            key.removesuffix(".model"): "codex:astra:xhigh", "unit.studio": "claude:haiku:high",
            "unit.parent/desk": "claude:opus:high", "unit.desk": "claude:sonnet:high",
        }, "compact_windows": {"unit.desk": "120k"}})
        with mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}):
            _ = staff.rename(unit.id, "studio")
            owner = models_registry.resolve_profile_owner("unit", unit.id, staff.snapshot())
            profile = models_registry.resolve_owned_profile(owner, models_registry.preview_snapshot())
        self.assertEqual((profile.key, profile.triple.value()), (key, "codex:astra:xhigh"))
        saved = registry_rows.role_values(registry.read_text())
        self.assertEqual(saved["roles", "unit.studio.model"], "claude:haiku:high")
        self.assertEqual(saved["roles", "unit.parent/studio.model"], "claude:opus:high")
        self.assertEqual(saved["roles", "unit.parent/studio.compact_window"], "120k")
        self.assertNotIn(("roles", "unit.parent/desk.model"), saved)
        self.assertNotIn(("roles", "unit.desk.model"), saved)

    def test_rename_keeps_the_qualified_override_when_keys_converge(self) -> None:
        from scripts.lib import models_registry, registry_rows
        from scripts.lib.test_models_registry import write_registry

        parent = fixture_member("test_showrunner", name="parent")
        unit = fixture_member("test_unit", name="desk", parent=parent.id)
        live = fixture_member("showrunner", name="live")
        _ = fixture_member("unit", name="studio", parent=live.id)
        registry = write_registry(self.root / "converge.conf", {"roles": {
            "unit.studio": "claude:haiku:high", "unit.desk": "claude:sonnet:high",
            "unit.parent/desk": "claude:opus:high",
        }})
        with mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}):
            _ = staff.rename(unit.id, "studio")
            owner = models_registry.resolve_profile_owner("unit", unit.id, staff.snapshot())
            profile = models_registry.resolve_owned_profile(owner, models_registry.preview_snapshot())
        self.assertEqual((profile.key, profile.triple.value()), (staff.test_unit_profile_key(unit.id), "claude:opus:high"))
        saved = registry_rows.role_values(registry.read_text())
        self.assertEqual(saved["roles", "unit.studio.model"], "claude:haiku:high")
        self.assertEqual(saved["roles", "unit.parent/studio.model"], "claude:sonnet:high")

    def test_pending_destination_survives_a_live_parent_namesake(self) -> None:
        from scripts.lib import models_registry
        from scripts.lib.test_models_registry import write_registry

        parent = fixture_member("test_showrunner", name="source")
        child = fixture_member("test_unit", name="desk", parent=parent.id)
        live = fixture_member("showrunner", name="destination")
        registry = write_registry(self.root / "pending.conf", {"roles": {"unit.source/desk": "claude:opus:high"}})
        with (mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}),
              mock.patch.object(staff, "record_profile_stage", side_effect=OSError("interrupted")),
              self.assertRaisesRegex(OSError, "interrupted")):
            _ = staff.rename(parent.id, live.name)
        record = staff.snapshot()
        self.assertEqual(record.by_id(parent.id), parent)
        with self.assertRaisesRegex(models_registry.ProfileChangePending, child.id):
            _ = models_registry.resolve_profile_owner("unit", "destination/desk", record)

    def test_test_unit_rename_to_a_live_name_preserves_the_live_profile(self) -> None:
        from scripts.lib import models_registry, registry_rows
        from scripts.lib.test_models_registry import write_registry

        live_parent = fixture_member("showrunner", name="fixture-live-parent")
        test_parent = fixture_member("test_showrunner", name="fixture-test-parent")
        live = fixture_member("unit", name="alpha", parent=live_parent.id)
        test = fixture_member("test_unit", name="fixture-alpha", parent=test_parent.id)
        bare = f"unit.{live.name}.model"
        source = f"unit.{test.name}.model"
        registry = write_registry(self.root / "rename-models.conf", {"roles": {
            bare.removesuffix(".model"): "claude:haiku:high",
            source.removesuffix(".model"): "claude:opus:high",
        }})
        target = live.name
        target_key = f"unit.{test_parent.name}/{target}.model"
        with mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}):
            renamed = staff.rename(test.id, target)
            record = staff.snapshot()
            owner = models_registry.resolve_profile_owner("unit", live.id, record)
            profile = models_registry.resolve_owned_profile(owner, models_registry.preview_snapshot())
        self.assertEqual((profile.key, profile.triple.value()), (bare, "claude:haiku:high"))
        self.assertEqual(record.by_id(live.id), live)
        self.assertEqual(renamed, replace(test, name=target, former_names=(test.name,)))
        saved = registry_rows.role_values(registry.read_text())
        self.assertNotIn(("roles", source), saved)
        self.assertEqual(saved[("roles", target_key)], "claude:opus:high")

    def test_pending_test_unit_receipt_holds_only_its_exact_destination(self) -> None:
        from scripts.lib import models_registry
        from scripts.lib.test_models_registry import write_registry

        parent = fixture_member("test_showrunner", name="fixture-source-parent")
        child = fixture_member("test_unit", name="alpha", parent=parent.id)
        new_parent = "fixture-destination-parent"
        source, destination = f"{parent.name}/{child.name}", f"{new_parent}/{child.name}"
        old_key, new_key = f"unit.{source}.model", f"unit.{destination}.model"
        registry = write_registry(self.root / "destination-models.conf", {"roles": {old_key.removesuffix(".model"): "claude:opus:high"}})
        record_stage = staff.record_profile_stage

        def interrupt(operation: str, stage: staff.ProfilePublished | staff.ProfileComplete | staff.ProfileRejected) -> None:
            if isinstance(stage, staff.ProfileComplete):
                raise OSError("fixture stopped after the staff write")
            record_stage(operation, stage)

        with (mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}),
              mock.patch.object(staff, "record_profile_stage", side_effect=interrupt),
              self.assertRaisesRegex(OSError, "fixture stopped after the staff write")):
            _ = staff.rename(parent.id, new_parent)
        record = staff.snapshot()
        saved_parent = record.parent_of(child)
        assert saved_parent is not None
        self.assertEqual(saved_parent.name, new_parent)
        for machine in ("natedev", "mac"):
            with self.subTest(machine=machine), self.machine(machine):
                self.assertEqual(staff.pending_profile_owner((old_key,), staff.StaffId(""), test_destination_only=True), ())
                self.assertEqual(staff.pending_profile_owner((new_key,), staff.StaffId(""), test_destination_only=True),
                                 (child.id,))
                with self.assertRaisesRegex(ValueError, "^no unit owns "):
                    _ = models_registry.resolve_profile_owner("unit", source, record)
                with self.assertRaisesRegex(models_registry.ProfileChangePending, str(child.id)):
                    _ = models_registry.resolve_profile_owner("unit", destination, record)

    def test_unit_rename_records_former_names_in_order(self) -> None:
        _, unit, _ = self.tree()
        self.assertNotIn("former_names", unit.to_json())
        changed = staff.rename(unit.id, "registry")
        self.assertEqual(changed.to_json().get("former_names"), [unit.name])
        changed_again = staff.rename(unit.id, "catalog")
        self.assertEqual(changed_again.former_names, (unit.name, "registry"))
        self.assertEqual(staff.by_id(unit.id), changed_again)
        self.assertEqual(staff.rename(unit.id, "catalog"), changed_again)

    def test_producer_and_showrunner_renames_record_former_names(self) -> None:
        _ = fixture_list_producer()
        showrunner, _, worker = self.tree()
        producer = fixture_member("producer", name="natedev-producer")
        for row in (producer, showrunner):
            with self.subTest(kind=row.kind):
                changed = staff.rename(row.id, f"{row.name}-new")
                self.assertEqual(changed.former_names, (row.name,))
        self.assertEqual(staff.rename(worker.id, "impl9").former_names, ())
        _ = self.assert_rerun("add-former-name", producer.id, "--name=bobby")
        self.assertEqual(cast(staff.StaffRow, staff.by_id(producer.id)).former_names, ("bobby", producer.name))
        refused = self.cli("add-former-name", worker.id, "--name=older", code=2)
        self.assertIn("unit, producer or showrunner", refused.stderr)

    def test_new_unit_and_rename_refuse_reserved_unit_names(self) -> None:
        _, unit, _ = self.tree()
        _ = staff.rename(unit.id, "registry")
        runner = fixture_member("showrunner", name="natedev")
        other = fixture_member("unit", name="other", parent=runner.id)
        self.assert_refused(lambda: fixture_member("unit", name=unit.name.upper(), parent=runner.id))
        self.assert_refused(lambda: staff.rename(other.id, unit.name.upper()))
        same_name = fixture_member("unit", name="registry", parent=runner.id)
        self.assertEqual(same_name.name, "registry")
        self.assertEqual(staff.rename(other.id, "catalog").name, "catalog")
        self.assertEqual(staff.rename(unit.id, "catalog").name, "catalog")

    def test_promote_unit_refuses_a_reserved_former_name(self) -> None:
        runner, unit, _ = self.tree()
        _ = staff.rename(unit.id, "registry")
        candidate = fixture_member("unit", name="tools", parent=runner.id)
        name = unit.name.upper()
        before = self.staff_state()
        result = self.cli("promote-unit", candidate.id, "--parent", runner.id, "--machine", "natedev",
                          "--path", str(self.root / "tools-production.md"), "--name", name, code=2)
        self.assertEqual(result.stderr, f"StaffRefused: {name}: another staff row has this name\n")
        self.assertEqual(self.staff_state(), before)

    def test_same_name_producer_rename_refuses_a_reserved_former_name(self) -> None:
        _ = fixture_list_producer()
        _, unit, _ = self.tree()
        producer = fixture_member("producer", name=unit.name)
        _ = staff.rename(unit.id, "registry")
        before = self.staff_state()
        with self.assertRaisesRegex(staff.StaffRefused, f"{producer.name}: another staff row has this name"):
            _ = staff.rename(producer.id, producer.name)
        self.assertEqual(self.staff_state(), before)

    def test_backfill_former_name_records_once_and_refuses_conflicts(self) -> None:
        showrunner, unit, _ = self.tree()
        other = fixture_member("unit", name="other", parent=showrunner.id)
        renamed = staff.rename(unit.id, "registry")
        arguments = ("add-former-name", unit.id, "--name=aws-unit")
        _ = self.assert_rerun(*arguments)
        changed = staff.by_id(unit.id)
        assert changed is not None
        self.assertEqual(changed, replace(renamed, former_names=("aws-unit", unit.name)))
        with self.machine("mac"):
            saved = self.cli("add-former-name", unit.id, "--name=aws-older", "--json")
            self.assertFalse(self.mac_file.parent.exists())
        older = replace(changed, former_names=("aws-older", *changed.former_names))
        self.assertEqual(staff.StaffRow.from_json(cast(object, json.loads(saved.stdout))), older)
        self.assertEqual(staff.by_id(unit.id), older)
        before = self.staff_file.read_bytes()
        for target, name in ((unit.id, other.name.upper()), (other.id, "AWS-UNIT")):
            with self.subTest(target=target, name=name):
                refused = self.cli("add-former-name", target, f"--name={name}", code=2)
                self.assertIn("another staff row", refused.stderr)
                self.assertEqual(self.staff_file.read_bytes(), before)

    def test_rename_records_a_name_still_used_by_a_legacy_row(self) -> None:
        _, unit, _ = self.tree()
        runner = fixture_member("showrunner", name="natedev")
        other = fixture_member("unit", name="legacy", parent=runner.id)
        document = cast(dict[str, object], json.loads(self.staff_file.read_text()))
        fields = next(row for row in cast(list[dict[str, object]], document["rows"]) if row["id"] == other.id)
        fields["name"] = unit.name
        self.write_json(self.staff_file, document)

        changed = staff.rename(unit.id, "registry")
        self.assertEqual(changed.former_names, (unit.name,))
        self.assertEqual(staff.by_id(unit.id), changed)
        self.assertEqual(staff.by_id(other.id), replace(other, name=unit.name))
        changed_other = staff.rename(other.id, "catalog")
        self.assertEqual(changed_other.former_names, (unit.name,))
        self.assertEqual(staff.by_id(other.id), changed_other)

    def test_names_are_unique_within_kind_and_parent(self) -> None:
        showrunner, unit, first = self.tree()
        other = fixture_member("unit", name="other", parent=showrunner.id)
        second = fixture_member("worker", name="impl1", parent=other.id)
        self.assertNotEqual(first.id, second.id)
        self.assert_refused(lambda: staff.rename(other.id, unit.name))
        another_showrunner = fixture_member("showrunner", name="natedev")
        conflict = fixture_member("unit", name=unit.name, parent=another_showrunner.id)
        self.assert_refused(lambda: staff.move(conflict.id, staff.ReportsTo(showrunner.id)))
        self.assert_refused(lambda: staff.rename(another_showrunner.id, showrunner.name))
        # Promotion needs both kinds to coexist briefly under the same short name.
        promoted = fixture_member("showrunner", name=unit.name)
        self.assertNotEqual(promoted.id, unit.id)

    def test_valid_worker_shapes_and_holders_coexist_with_refused_graph_and_worker_mutations(self) -> None:
        showrunner, unit, worker = self.tree()
        child = fixture_member("showrunner", name="child", parent=showrunner.id)
        direct_worker = fixture_member("worker", name="test1", parent=showrunner.id)
        custom_worker = fixture_member("worker", name="impl0", parent=unit.id)
        self.assertEqual(staff.by_path("sdlc/test1"), direct_worker)
        self.assertEqual(staff.by_path("sdlc/models/impl0"), custom_worker)
        before = self.staff_file.read_bytes()
        self.assertEqual(staff.move(worker.id, staff.ReportsTo(unit.id)), worker)
        self.assertEqual(self.staff_file.read_bytes(), before)
        rejected: tuple[Callable[[], object], ...] = (
            lambda: fixture_member("worker", name="test1"),
            lambda: fixture_member("unit", name="bad", parent=unit.id),
            lambda: fixture_member("unit", name="bad", parent=MISSING_ID),
            lambda: fixture_member("unit", name="bad"),
            lambda: fixture_member("showrunner", name="bad", parent=unit.id),
            lambda: staff.move(showrunner.id, staff.ReportsTo(child.id)),
            lambda: staff.move(showrunner.id, staff.ReportsTo(showrunner.id)),
            lambda: staff.move(unit.id, staff.ReportsTo(worker.id)),
            lambda: staff.move(unit.id, staff.ReportsTo(MISSING_ID)),
            lambda: staff.rename(worker.id, "impl0"),
            lambda: staff.retire(showrunner.id),
        )
        for index, action in enumerate(rejected):
            with self.subTest(case=index):
                self.assert_refused(action)

    def test_short_names_cannot_alias_staff_ids(self) -> None:
        showrunner, unit, worker = self.tree()
        actions: tuple[Callable[[], object], ...] = (
            lambda: fixture_member("showrunner", name=unit.id),
            lambda: fixture_member("unit", name=worker.id, parent=showrunner.id),
            lambda: staff.rename(showrunner.id, worker.id),
            lambda: staff.rename(unit.id, showrunner.id),
        )
        for action in actions:
            with self.subTest(action=action):
                self.assert_refused(action)

    def test_unit_name_writers_refuse_the_reserved_suffix(self) -> None:
        runner, unit, _ = self.tree()
        child = fixture_member("showrunner", name="child", parent=runner.id)
        location = ("--machine", "natedev", "--path", str(self.root / "child"))
        cases = (
            ("ensure-unit", ("ensure", "unit", "--parent", runner.id, "--runtime-id", fixture_runtime_id("new-x"))),
            ("rename-unit", ("rename", unit.id)),
            ("promote-unit", ("promote-unit", unit.id, "--parent", runner.id, *location)),
            ("demote-unit", ("demote-showrunner", child.id, "--parent", runner.id, *location)),
        )
        before = self.staff_state()
        for name, arguments in cases:
            with self.subTest(command=arguments[0]):
                result = self.cli(*arguments, "--name", name, code=2)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, f"StaffRefused: unit name {name!r} must not end in -unit\n")
                self.assertEqual(self.staff_state(), before)

    def test_a_legacy_unit_name_loads_and_survives_an_unrelated_write(self) -> None:
        runner, unit, _ = self.tree()
        legacy = fixture_unit_saved_name(unit, "x-unit")
        self.assertEqual(staff.snapshot().by_path(f"{runner.name}/x-unit"), legacy)
        _ = staff.rename(runner.id, "tools")
        self.assertEqual(staff.snapshot().by_path("tools/x-unit"), legacy)

    def test_role_change_commands_refuse_the_reserved_suffix_before_changing_staff(self) -> None:
        runner, unit, _ = self.tree()
        _ = fixture_member("showrunner", name="x-unit", parent=runner.id)
        cases = (
            (promote_showrunner, promote_showrunner.main, [unit.name, "y-unit"], "y-unit"),
            (demote_showrunner, demote_showrunner.main, ["x-unit"], "x-unit"),
        )
        before = self.staff_state()
        for command, main, arguments, name in cases:
            with (self.subTest(command=command.__name__),
                  mock.patch.object(herdr, "reboot_lock_path", return_value=self.root / "reboot.lock")):
                result = invoke_cli(command, lambda: main(arguments), arguments, dict(os.environ), CHECKOUT)
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (2, "", f"StaffRefused: unit name '{name}' must not end in -unit\n"))
                self.assertEqual(self.staff_state(), before)

    def test_promoted_showrunner_and_original_unit_have_distinct_paths(self) -> None:
        showrunner, unit, worker = self.tree()
        promoted = fixture_member("showrunner", name=unit.name, parent=showrunner.id)
        promoted_unit = fixture_member("unit", name="registry", parent=promoted.id)
        promoted_worker = fixture_member("worker", name="impl1", parent=promoted_unit.id)
        expected = {
            showrunner.id: "sdlc", unit.id: "sdlc/models", worker.id: "sdlc/models/impl1",
            promoted.id: "models", promoted_unit.id: "models/registry",
            promoted_worker.id: "models/registry/impl1",
        }
        rows = staff.find()
        for row in rows:
            with self.subTest(row=row):
                path = expected[row.id]
                self.assertEqual(staff.by_path(path), row)
                self.assertEqual(cast(object, json.loads(self.cli("get", path, "--json").stdout)), row.to_json())
        self.assertEqual({line.split()[0]: line.split()[2] for line in self.cli("show").stdout.splitlines()}, expected)
        for invalid in ("sdlc/models/registry", "sdlc/models/registry/impl1", "sdlc//models", "/sdlc", "sdlc/"):
            with self.subTest(path=invalid):
                self.assertIsNone(staff.by_path(invalid))

    def test_lookup_filters_and_unit_retirement_follow_membership(self) -> None:
        showrunner, unit, worker = self.tree()
        other_unit = fixture_member("unit", name="other", parent=showrunner.id)
        other_worker = fixture_member("worker", name="test1", parent=other_unit.id)
        self.assertEqual(staff.by_id(worker.id), worker)
        self.assertEqual(staff.by_path("sdlc"), showrunner)
        self.assertEqual(staff.by_path("sdlc/models"), unit)
        self.assertEqual(staff.by_path("sdlc/models/impl1"), worker)
        self.assertCountEqual(staff.find(), [showrunner, unit, worker, other_unit, other_worker])
        self.assertCountEqual(staff.find(kind="unit"), [unit, other_unit])
        self.assertCountEqual(staff.find(parent=showrunner.id), [unit, other_unit])
        self.assertEqual(staff.find(kind="worker", parent=unit.id), [worker])
        self.assertEqual(staff.find(kind="showrunner", parent=unit.id), [])
        self.assertIsNone(staff.by_id(MISSING_ID))
        self.assertIsNone(staff.by_path("sdlc/missing/impl1"))
        self.assert_refused(lambda: staff.retire(unit.id))
        location = staff.PresentWorktree("natedev", self.root / "models")
        _ = self.retirement_document(showrunner, "doc.md")
        self.save_retirement_branch(staff.set_worktree(unit.id, location, expected=unit.worktree))
        staff.defer_retire((unit.id,))
        self.assertEqual(staff.retire_pending(), (unit.id,))
        self.assertEqual(staff.retire(worker.id), worker)
        self.assertEqual(staff.retire_pending(), ())
        self.assertIsNone(staff.by_id(unit.id))
        self.assertIsNone(staff.by_id(worker.id))
        self.assertIsNone(staff.by_path("sdlc/models/impl1"))
        self.assertEqual(staff.by_id(other_worker.id), other_worker)

    def test_rename_and_move_keep_identity_and_descendant_paths(self) -> None:
        showrunner, unit, worker = self.tree()
        renamed = staff.rename(unit.id, "registry")
        self.assertEqual(renamed, replace(unit, name="registry", former_names=(unit.name,)))
        showrunner_renamed = staff.rename(showrunner.id, "tools")
        self.assertEqual(showrunner_renamed, replace(showrunner, former_names=(*showrunner.former_names, showrunner.name), name="tools"))
        self.assertIsNone(staff.by_path("sdlc/models/impl1"))
        self.assertEqual(staff.by_path("tools/registry/impl1"), worker)
        other = fixture_member("showrunner", name="natedev")
        moved = staff.move(unit.id, staff.ReportsTo(other.id))
        self.assertEqual(moved, replace(renamed, parent=staff.ReportsTo(other.id)))
        self.assertEqual(staff.by_id(worker.id), worker)
        self.assertIsNone(staff.by_path("tools/registry/impl1"))
        self.assertEqual(staff.by_path("natedev/registry/impl1"), worker)
        attached = staff.move(other.id, staff.ReportsTo(showrunner.id))
        self.assertEqual(attached, replace(other, parent=staff.ReportsTo(showrunner.id)))
        self.assertIsNone(staff.by_path("tools/natedev/registry/impl1"))
        self.assertEqual(staff.by_path("natedev/registry/impl1"), worker)
        self.assertEqual(staff.move(other.id, staff.StaffRoot()), other)
        self.assertEqual(staff.by_path("natedev/registry/impl1"), worker)

    def test_retire_showrunner_detaches_child_showrunners(self) -> None:
        parent = fixture_member("showrunner", name="parent", doc=staff.LiveDoc("natedev", self.root / "parent.md"))
        child = fixture_member("showrunner", name="child", parent=parent.id)
        unit = fixture_member("unit", name="models", parent=child.id)
        self.assert_refused(lambda: staff.retire(parent.id))
        staff.defer_retire((parent.id,))
        self.assertEqual(staff.retire_pending(), ())
        self.assertEqual(staff.by_id(parent.id), replace(parent, doc=staff.WrappedDoc("natedev", self.root / "parent.md")))
        self.assertEqual(staff.by_id(child.id), child)
        self.assertEqual(staff.by_path("child/models"), unit)

    def test_retired_ids_are_not_reused_and_all_ids_fit_herdr(self) -> None:
        showrunner, unit, worker = self.tree()
        self.assertEqual(staff.retire(worker.id), worker)
        replacement_id = fixture_runtime_id("replacement-native-thread")
        replacement = fixture_member("worker", name=worker.name, parent=unit.id, runtime_id=replacement_id)
        self.assertEqual(replacement.id, replacement_id)
        self.assertNotEqual(replacement.id, worker.id)
        rows = [showrunner, unit, worker, replacement]
        for role in ("test", "fix", "review", "designer", "reviewer"):
            rows.append(fixture_member("worker", name=f"{role}1", parent=unit.id))
        self.assertEqual(len({row.id for row in rows}), len(rows))
        for row in rows:
            self.assertEqual(staff.native_id(row.id), row.id)
            self.assertRegex(row.name, r"^[a-z][a-z0-9_-]{0,31}$")

    def test_file_uses_canonical_sorted_rows_and_no_cached_path(self) -> None:
        _ = self.tree()
        rows = staff.find()
        expected = {"schema": 2, "rows": [row.to_json() for row in sorted(rows, key=lambda row: row.id)]}
        self.assertEqual(self.staff_file.read_text(), json.dumps(expected, indent=2, sort_keys=True) + "\n")
        original = self.staff_file.read_bytes()
        elsewhere = self.root / "elsewhere" / "staff.json"
        with mock.patch.dict(os.environ, {"STAFF_FILE": str(elsewhere)}):
            row = fixture_member("showrunner", name="separate")
            self.assertEqual(staff.find(), [row])
        self.assertEqual(self.staff_file.read_bytes(), original)
        self.assertCountEqual(staff.find(), rows)

    def test_missing_file_reads_as_empty_and_bootstraps_on_write(self) -> None:
        record = staff.initial_snapshot()
        self.assertIsNone(record.by_id(MISSING_ID))
        self.assertIsNone(record.by_path("sdlc"))
        self.assertEqual(record.find(), [])
        self.assertFalse(self.staff_file.exists())
        created = fixture_member("showrunner", name="sdlc")
        self.assertEqual(staff.by_id(created.id), created)

    def test_malformed_or_unsupported_records_cannot_be_read_or_overwritten(self) -> None:
        showrunner, unit, worker = self.tree()
        valid = showrunner.to_json()
        malformed: list[object] = [
            [], {"schema": 999, "rows": []}, {"schema": 1, "rows": {}},
            {"schema": 1, "rows": [{**valid, "kind": "visitor"}]},
            {"schema": 1, "rows": [{**valid, "id": 4}]},
            {"schema": 1, "rows": [{**valid, "name": False}]},
            {"schema": 1, "rows": [{**valid, "parent": []}]},
            {"schema": 1, "rows": [valid, valid]},
            {"schema": 1, "rows": [valid, {**valid, "id": "s11111111111"}]},
            {"schema": 1, "rows": [unit.to_json(), worker.to_json()]},
        ]
        receipt = staff.OwnerReceipt(showrunner.id, showrunner.current_session, "codex", "mac",
                                     datetime(2026, 12, 6, tzinfo=timezone.utc)).to_json()
        test_name = f"i1716-{uuid4().hex[:8]}-1-showrunner"
        for field, value in (("family", "other"), ("host", 8), ("started_at", "yesterday")):
            malformed.append({"schema": 2, "rows": [
                {**valid, "kind": "test_showrunner", "name": test_name, "owner_receipts": [{**receipt, field: value}]},
            ]})
        operations: tuple[Callable[[], object], ...] = (
            lambda: staff.by_id(showrunner.id), lambda: staff.by_path("sdlc"), staff.find,
            lambda: fixture_member("showrunner", name="new"),
            lambda: staff.rename(showrunner.id, "new"),
            lambda: staff.move(showrunner.id, staff.StaffRoot()), lambda: staff.retire(showrunner.id),
        )
        for index, document in enumerate([*malformed, "unparseable"]):
            before = self.write_document(document)
            if index == 3:
                child = replace(worker, parent=staff.ReportsTo(showrunner.id))
                unknown = {**valid, "kind": "visitor", "current_session": fixture_runtime_id("unknown-session")}
                _ = self.write_document({"schema": 2, "rows": [unknown, child.to_json()]})
                with redirect_stderr(io.StringIO()) as output:
                    self.assertEqual(staff.snapshot().rows, (child,))
                    created = staff.ensure("showrunner", name="new", runtime_id=fixture_runtime_id("new"))
                    self.assertCountEqual(staff.snapshot().rows, (child, created))
                self.assertEqual(output.getvalue(), f"staff anomaly: row {showrunner.id}: unknown kind visitor; skipped\n" * 3)
                self.assertEqual(cast(dict[str, object], json.loads(self.staff_file.read_text()))["rows"],
                    [row.to_json() for row in sorted((child, created), key=lambda row: row.id)] + [unknown])
                before = self.staff_file.read_bytes()
                for runtime_id, reason in ((str(showrunner.id), "staff id"), (unknown["current_session"], "current session")):
                    with redirect_stderr(io.StringIO()), self.assertRaisesRegex(staff.StaffRefused, "duplicate " + reason):
                        _ = staff.ensure("showrunner", name="duplicate", runtime_id=str(runtime_id))
                    self.assertEqual(self.staff_file.read_bytes(), before)
                continue
            if document == "unparseable":
                before = b"{truncated"
                _ = self.staff_file.write_bytes(before)
            for operation_index, operation in enumerate(operations):
                with self.subTest(document=index, operation=operation_index):
                    with self.assertRaises(staff.StaffUnreadable):
                        _ = operation()
                    self.assertEqual(self.staff_file.read_bytes(), before)

    def test_missing_mutation_targets_raise_not_found_without_a_write(self) -> None:
        _ = self.tree()
        for action in (lambda: staff.rename(MISSING_ID, "new"), lambda: staff.move(MISSING_ID, staff.StaffRoot())):
            before = self.staff_file.read_bytes()
            with self.assertRaises(staff.StaffNotFound):
                _ = action()
            self.assertEqual(self.staff_file.read_bytes(), before)

    def test_concurrent_ensures_of_same_member_return_one_id(self) -> None:
        ids = self.run_writers("showrunner", ("sdlc", "sdlc"), None)
        self.assertEqual(ids[0], ids[1])
        self.assertEqual([row.id for row in staff.find()], [ids[0]])

    def test_concurrent_different_writes_both_land(self) -> None:
        _, unit, existing = self.tree()
        ids = self.run_writers("worker", ("test1", "fix1"), unit.id)
        workers = staff.find(kind="worker", parent=unit.id)
        self.assertEqual({row.id for row in workers}, {existing.id, *ids})
        self.assertEqual({row.name for row in workers}, {"impl1", "test1", "fix1"})

    def test_exception_before_replace_preserves_the_readable_old_file(self) -> None:
        _ = self.tree()
        before = self.staff_file.read_bytes()
        with mock.patch("os.replace", side_effect=RuntimeError("injected before replace")):
            with self.assertRaisesRegex(RuntimeError, "injected before replace"):
                _ = fixture_member("showrunner", name="interrupted")
        self.assertEqual(self.staff_file.read_bytes(), before)
        self.assertIsNone(staff.by_path("interrupted"))
        self.assertIsNotNone(staff.by_path("sdlc/models/impl1"))
        self.assertEqual(list(self.staff_file.parent.glob(".staff.json.*")), [])

    def test_unchanged_rerun_syncs_folder_after_replace_sync_failure(self) -> None:
        _ = self.tree()
        before = self.staff_file.read_bytes()
        sync = os.fsync
        synced_versions: list[bytes] = []

        def fail_first_folder_sync(descriptor: int) -> None:
            if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                synced_versions.append(self.staff_file.read_bytes())
                if len(synced_versions) == 1:
                    raise OSError("injected folder sync failure")
            sync(descriptor)

        with mock.patch("scripts.lib.atomic_file.os.fsync", side_effect=fail_first_folder_sync):
            with self.assertRaisesRegex(staff.StaffUnreadable, "injected folder sync failure"):
                _ = fixture_member("showrunner", name="recovered")
            after = self.staff_file.read_bytes()
            self.assertNotEqual(after, before)
            created = staff.by_path("recovered")
            self.assertIsNotNone(created)
            self.assertEqual(synced_versions, [after])
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(fixture_member("showrunner", name="recovered"), created)
            self.assertIn("unchanged", errors.getvalue())
            self.assertEqual(synced_versions, [after, after])
        self.assertEqual(self.staff_file.read_bytes(), after)
        self.assertEqual(list(self.staff_file.parent.glob(".staff.json.*")), [])

    def test_next_write_removes_temp_left_by_a_killed_writer(self) -> None:
        _ = self.tree()
        before = self.staff_file.read_bytes()
        killed = subprocess.run(
            [str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", KILLED_WRITER], cwd=CHECKOUT,
            capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(killed.returncode, 73, killed.stderr)
        self.assertEqual(self.staff_file.read_bytes(), before)
        orphans = list(self.staff_file.parent.glob(".staff.json.*"))
        self.assertTrue(orphans, "writer did not leave a temp file before os.replace")
        unrelated = self.staff_file.parent / "keep.tmp"
        _ = unrelated.write_text("unrelated")
        created = fixture_member("showrunner", name="recovered")
        self.assertTrue(all(not path.exists() for path in orphans))
        self.assertEqual(unrelated.read_text(), "unrelated")
        self.assertEqual(staff.by_id(created.id), created)

    def test_cli_show_and_get_sort_paths_and_apply_filters(self) -> None:
        showrunner, unit, worker = self.tree()
        other = fixture_member("showrunner", name="aaa")
        rendered = self.cli("show").stdout.splitlines()
        expected = [(other, "aaa"), (showrunner, "sdlc"), (unit, "sdlc/models"), (worker, "sdlc/models/impl1")]
        self.assertEqual([line.split() for line in rendered], [[row.id, row.kind, path] for row, path in expected])
        starts = [[line.index(field) for field in line.split()] for line in rendered]
        self.assertTrue(all(start == starts[0] for start in starts), rendered)
        shown = self.cli("show", "--kind", "worker", "--under", "sdlc/models", "--json")
        self.assertEqual(cast(object, json.loads(shown.stdout)), [worker.to_json()])
        shown_by_id = self.cli("show", "--under", unit.id, "--json")
        self.assertEqual(cast(object, json.loads(shown_by_id.stdout)), [worker.to_json()])
        for identifier in (worker.id, "sdlc/models/impl1"):
            found = self.cli("get", identifier, "--json")
            self.assertEqual(cast(object, json.loads(found.stdout)), worker.to_json())
        missing = self.cli("get", "sdlc/missing", "--json", code=1)
        self.assertTrue(missing.stderr.strip())

    def test_get_finds_a_member_by_its_worktree_root(self) -> None:
        _, unit, _ = self.tree()
        path = self.root / "checkout"
        unit = staff.set_worktree(unit.id, staff.PresentWorktree("natedev", path), expected=unit.worktree)
        found = self.cli("get", str(path), "--json")
        self.assertEqual(json.loads(found.stdout), unit.to_json())

    def test_get_finds_the_longest_worktree_for_an_inside_folder(self) -> None:
        runner, unit, _ = self.tree()
        path = self.root / "checkout"
        _ = staff.set_worktree(unit.id, staff.PresentWorktree("natedev", path), expected=unit.worktree)
        nested = fixture_member("unit", name="nested", parent=runner.id)
        nested = staff.set_worktree(nested.id, staff.PresentWorktree("natedev", path / "nested"), expected=nested.worktree)
        found = self.cli("get", str(path / "nested/src"), "--json")
        self.assertEqual(json.loads(found.stdout), nested.to_json())

    def test_get_reports_an_unknown_worktree_path_as_not_found(self) -> None:
        _, unit, _ = self.tree()
        path = self.root / "checkout"
        _ = staff.set_worktree(unit.id, staff.PresentWorktree("natedev", path), expected=unit.worktree)
        missing = self.cli("get", str(self.root / "checkout-other"), code=1)
        self.assertIn("staff member not found", missing.stderr)
        self.assertEqual(missing.stdout, "")

    def test_get_finds_a_member_by_its_current_session(self) -> None:
        _, unit, _ = self.tree()
        current = staff.native_id(fixture_runtime_id("get-after-clear"))
        unit = staff.update_current_session(unit.id, current)
        found = self.cli("get", current, "--json")
        self.assertEqual(json.loads(found.stdout), unit.to_json())

    def test_cli_maps_refused_unreadable_and_missing_mutations(self) -> None:
        _, unit, worker = self.tree()
        before = self.staff_file.read_bytes()
        refused = self.cli("rename", worker.id, f"--name={worker.id}", "--json", code=2)
        self.assertTrue(refused.stderr.strip())
        self.assertEqual(self.staff_file.read_bytes(), before)
        missing = self.cli("move", MISSING_ID, f"--parent={unit.parent.id if isinstance(unit.parent, staff.ReportsTo) else 'none'}", "--json", code=1)
        self.assertTrue(missing.stderr.strip())
        self.assertEqual(self.staff_file.read_bytes(), before)
        _ = self.staff_file.write_text("{truncated")
        unreadable = self.cli("show", "--json", code=2)
        self.assertTrue(unreadable.stderr.strip())
        self.assertEqual(self.staff_file.read_text(), "{truncated")

    def test_move_cli_requires_the_explicit_parent_option(self) -> None:
        showrunner, unit, _ = self.tree()
        other = fixture_member("showrunner", name="other")
        before = self.staff_file.read_bytes()
        _ = self.cli("move", unit.id, other.id, "--json", code=2)
        _ = self.cli("move", showrunner.id, "--json", code=2)
        self.assertEqual(self.staff_file.read_bytes(), before)
        attached = self.cli("move", other.id, f"--parent={showrunner.id}", "--json")
        self.assertEqual(cast(object, json.loads(attached.stdout)), replace(other, parent=staff.ReportsTo(showrunner.id)).to_json())
        detached = self.cli("move", other.id, "--parent=none", "--json")
        self.assertEqual(cast(object, json.loads(detached.stdout)), other.to_json())

    def test_mac_reads_and_writes_use_owner_via_fake_ssh_without_a_local_copy(self) -> None:
        showrunner, unit, worker = self.tree()
        owner_show = self.script(STAFF_SCRIPT, "show", "--json")
        owner_display = self.script(STAFF_SCRIPT, "show").stdout
        reads: tuple[Callable[[], object], ...] = (
            lambda: staff.by_id(worker.id),
            lambda: staff.by_path("sdlc/models/impl1"),
            lambda: staff.find(kind="worker", parent=unit.id),
            staff.find,
            lambda: staff.by_path(worker.id),
            lambda: staff.by_id(staff.StaffId(showrunner.name)),
            lambda: staff.find(parent=MISSING_ID),
            lambda: staff.by_id(MISSING_ID),
            lambda: staff.by_path("sdlc/missing"),
        )
        owner_results = [read() for read in reads]
        self.assertCountEqual(staff.find(), [staff.StaffRow.from_json(row) for row in cast(list[object], json.loads(owner_show.stdout))])
        local_file = self.mac_file
        with self.machine("mac"):
            for read, expected in zip(reads, owner_results):
                with self.subTest(read=read):
                    self.assertEqual(read(), expected)
            self.assertEqual(self.script(STAFF_SCRIPT, "show").stdout, owner_display)
            created = staff.ensure_worker(staff.native_id(fixture_runtime_id("mac-native-worker")),
                                          "test1", unit.id)
            moved_name = staff.rename(unit.id, "registry")
            self.assertEqual(moved_name, replace(unit, name="registry", former_names=(unit.name,)))
            self.assertEqual(staff.move(showrunner.id, staff.StaffRoot()), showrunner)
            self.assertEqual(staff.retire(created.id), created)
            self.assertIsNone(staff.by_id(created.id))
        self.assertFalse(local_file.parent.exists())
        self.assertEqual(staff.by_path("sdlc/registry/impl1"), worker)
        commands = self.ssh_commands()
        self.assertEqual(commands[:len(reads) + 1],
                         [["show", "--snapshot", "--gzip", "--json"]] * len(reads) + [["show", "--json"]])
        self.assertEqual([command[0] for command in commands[len(reads) + 1:]], ["ensure-worker", "rename", "move", "retire", "show"])

    def test_mac_preserves_names_that_begin_with_a_dash(self) -> None:
        expected = fixture_member("showrunner", name="-scratch")
        local_file = self.mac_file
        with self.machine("mac"):
            self.assertEqual(staff.ensure("showrunner", name="-scratch", runtime_id=expected.id), expected)
            renamed = staff.rename(expected.id, "-renamed")
        self.assertEqual(renamed, staff.rename(expected.id, "-renamed"))
        self.assertEqual(staff.by_path("-renamed"), renamed)
        self.assertFalse(local_file.parent.exists())
        self.assertIn("--name=-scratch", self.ssh_commands()[0])
        self.assertIn("--name=-renamed", self.ssh_commands()[1])

    def test_owner_selection_uses_the_shared_remote_module(self) -> None:
        showrunner, _, _ = self.tree()
        local_file = self.mac_file
        with self.machine("mac"):
            self.assertEqual(staff.by_id(showrunner.id), showrunner)
        self.assertFalse(local_file.parent.exists())
        self.assertEqual(self.ssh_commands(), [["show", "--snapshot", "--gzip", "--json"]])

    def test_explicit_staff_file_is_local_even_on_a_mac(self) -> None:
        with mock.patch.dict(os.environ, {"STAFF_FILE": str(self.mac_file)}), mock.patch(
            "scripts.agents.remote.other_machine", return_value="natedev",
        ):
            row = fixture_member("showrunner", name="private")
            self.assertEqual(staff.snapshot().rows, (row,))
            self.assertTrue(self.mac_file.is_file())
            worker = fixture_worker("review", row.id)
            self.assertEqual(staff.retire(worker.id), worker)
            self.assertEqual(staff.snapshot().rows, (row,))
        self.assertFalse(self.staff_file.exists())
        self.assertEqual(self.ssh_log.read_text() if self.ssh_log.exists() else "", "")

    def test_remote_errors_keep_application_reasons_and_identify_ssh_failures(self) -> None:
        _ = self.tree()
        before = self.staff_file.read_bytes()
        local_file = self.mac_file
        cases = (
            (2, "usage: staff.py: invalid option", "usage: staff.py: invalid option"),
            (1, "remote interpreter failed", "remote interpreter failed"),
            (17, "remote command interrupted", "remote command interrupted"),
            (255, "ssh: connection refused", "natedev not reached"),
            (2, "", "natedev not reached"),
            (2, "StaffUnreachable: mac not reached", "mac not reached"),
        )
        with self.machine("mac"):
            for code, reason, expected in cases:
                with self.subTest(code=code, reason=reason), mock.patch.dict(os.environ, {
                    "STAFF_TEST_SSH_FAIL": "1",
                    "STAFF_TEST_SSH_EXIT": str(code), "STAFF_TEST_SSH_REASON": reason,
                }):
                    with self.assertRaises(staff.StaffUnreadable) as raised:
                        _ = staff.find()
                    error = raised.exception
                    self.assertEqual(str(error), expected)
                    unreachable = isinstance(error, staff.StaffUnreachable)
                    self.assertEqual(unreachable, expected.endswith(" not reached"))
                    if isinstance(error, staff.StaffUnreachable):
                        self.assertEqual(error.machine, expected.removesuffix(" not reached"))
        self.assertFalse(local_file.parent.exists())
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_unreachable_owner_raises_unreadable_and_writes_nothing_locally(self) -> None:
        _ = self.tree()
        before = self.staff_file.read_bytes()
        local_file = self.mac_file
        with self.machine("mac"), mock.patch.dict(os.environ, {"STAFF_TEST_SSH_FAIL": "1"}):
            actions: tuple[Callable[[], object], ...] = (
                lambda: staff.by_id(MISSING_ID), lambda: staff.by_path("sdlc"), staff.find,
                lambda: staff.ensure("showrunner", name="blocked", runtime_id=fixture_runtime_id("showrunner::blocked")),
            )
            for action in actions:
                with self.subTest(action=action), self.assertRaisesRegex(staff.StaffUnreadable, "^natedev not reached$"):
                    _ = action()
        self.assertFalse(local_file.parent.exists())
        self.assertEqual(self.staff_file.read_bytes(), before)
        self.assertEqual([command[0] for command in self.ssh_commands()], ["show", "show", "show", "ensure"])

    def test_mac_snapshot_reads_once_and_all_lookups_use_its_rows(self) -> None:
        showrunner, unit, worker = self.tree()
        expected = (staff.by_id(worker.id), staff.by_path("sdlc/models/impl1"), staff.find(kind="unit", parent=showrunner.id))
        with self.machine("mac"):
            record = staff.snapshot()
            self.assertEqual(record.by_id(worker.id), expected[0])
            self.assertEqual(record.by_path("sdlc/models/impl1"), expected[1])
            self.assertEqual(record.find(kind="unit", parent=showrunner.id), expected[2])
            self.assertIsNone(record.by_id(MISSING_ID))
            self.assertIsNone(record.by_path("sdlc/missing"))
            self.assertEqual(record.find(kind="worker", parent=unit.id), [worker])
            self.assertEqual(self.ssh_commands(), [["show", "--snapshot", "--gzip", "--json"]])
            self.assertFalse(self.mac_file.exists())
        _ = staff.rename(unit.id, "panes")
        self.assertEqual(record.by_path("sdlc/models"), unit)
        self.assertIsNone(record.by_path("sdlc/panes"))
        self.assertIsNotNone(staff.snapshot().by_path("sdlc/panes"))
        with self.assertRaises(FrozenInstanceError):
            setattr(record, "rows", ())

        roles = role_map.RoleMap({"units": "claude2"}, "codex1")
        owner_roles = role_map.RoleMap({"units": "claude3"}, "codex2")
        authority = status_entry.PeerStatusAuthority(record, roles)
        anomalous_roles = json.dumps({
            "groups": {"units": {"label": "claude2", "move_id": [], "cause": "by hand", "window": "weekly"}},
            "workers": "codex1",
        })
        with self.machine("mac"):
            for case, payload, expected_name, supplied_roles in (
                ("valid", authority.encode(), "models", True),
                ("empty", "", "panes", False),
                ("invalid map", json.dumps({"staff": record.encode(), "role_map": "[]"}), "panes", False),
                ("map anomaly", json.dumps({"staff": record.encode(), "role_map": anomalous_roles}), "panes", False),
                ("closed stdin", None, "panes", False),
            ):
                with self.subTest(case=case):
                    _ = self.ssh_log.write_text("")
                    role_reads: list[tuple[str, ...]] = []

                    def read_owner_roles(arguments: tuple[str, ...]) -> str:
                        role_reads.append(arguments)
                        return role_map.encode_role_map(owner_roles)

                    def observed_inventory(login: str) -> Inventory:
                        self.assertEqual(role_map.read_role_map(), roles if supplied_roles else owner_roles)
                        supplied = staff.snapshot()
                        self.assertTrue(supplied.production)
                        self.assertEqual(supplied.by_path(f"sdlc/{expected_name}/impl1"), worker)
                        return {"machine": "mac", "login": login, "label": "claude2",
                                "sessions": [], "unattributed": []}

                    stdin = io.StringIO(payload) if payload is not None else None
                    with (mock.patch.dict(os.environ, {remote.STATUS_STAFF_STDIN: "1"}),
                          mock.patch.object(sys, "stdin", stdin),
                          mock.patch.object(role_map, "is_role_map_host", return_value=False),
                          mock.patch.object(role_map, "ssh_role_map", read_owner_roles),
                          mock.patch.object(status_entry, "inventory", side_effect=observed_inventory),
                          redirect_stdout(io.StringIO())):
                        self.assertEqual(shutdown.main(["status", "owner@example.com", "--here", "--json"]), 0)
                    self.assertEqual(self.ssh_commands(), [] if supplied_roles else [["show", "--snapshot", "--gzip", "--json"]])
                    self.assertEqual(role_reads, [] if supplied_roles else [("role-map-read",)])

    def test_local_snapshot_reads_retained_membership_without_contacting_the_owner(self) -> None:
        _, unit, _ = self.tree()
        retained = self.staff_file.read_bytes()
        _ = staff.rename(unit.id, "renamed-on-owner")
        with self.machine("mac"):
            self.mac_file.parent.mkdir(parents=True, exist_ok=True)
            _ = self.mac_file.write_bytes(retained)
            _ = self.ssh_log.write_text("")
            with mock.patch.object(subprocess, "run", side_effect=AssertionError("no remote owner read")):
                record = staff.local_snapshot()
            self.assertEqual(record.by_id(unit.id), unit)
            self.assertEqual(record.inputs, (str(self.mac_file),))
            self.assertEqual(self.ssh_commands(), [])

    def test_mac_snapshot_refuses_an_unreachable_owner(self) -> None:
        _ = self.tree()
        before = self.staff_file.read_bytes()
        with self.machine("mac"), mock.patch.dict(os.environ, {"STAFF_TEST_SSH_FAIL": "1"}):
            with self.assertRaisesRegex(staff.StaffUnreadable, "^natedev not reached$"):
                _ = staff.snapshot()
        self.assertEqual(self.ssh_commands(), [["show", "--snapshot", "--gzip", "--json"]])
        self.assertFalse(self.mac_file.exists())
        self.assertEqual(self.staff_file.read_bytes(), before)

    def test_get_renders_the_same_complete_path_and_columns_as_show(self) -> None:
        showrunner, unit, worker = self.tree()
        attached = fixture_member("showrunner", name="style", parent=showrunner.id)
        lines = {line.split()[0]: line for line in self.cli("show").stdout.splitlines()}
        for row, path in ((unit, "sdlc/models"), (worker, "sdlc/models/impl1"), (attached, "style")):
            with self.subTest(path=path):
                self.assertEqual(self.cli("get", path).stdout.rstrip("\n"), lines[row.id])
                self.assertEqual(lines[row.id].split()[2], path)

    def test_mac_write_waits_for_owner_operation_lock(self) -> None:
        _, unit, _ = self.tree()
        destination = fixture_member("showrunner", name="other")
        lock = self.staff_file.parent / "operation.lock"
        with self.lock_notice(lock) as listener:
            with staff.operation():
                with self.machine("mac"):
                    pending = self.start_script(STAFF_SCRIPT, "move", unit.id, f"--parent={destination.id}", "--json")
                    self.assert_operation_blocks(pending, listener)
                self.assertEqual(staff.by_id(unit.id), unit)
            output, errors = pending.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(pending.returncode, 0, errors)
        self.assertEqual(cast(object, json.loads(output)), replace(unit, parent=staff.ReportsTo(destination.id)).to_json())
        self.assertEqual(staff.by_id(unit.id), replace(unit, parent=staff.ReportsTo(destination.id)))
        self.assertFalse(self.mac_file.exists())

    def test_operation_preserves_body_errors_and_releases_the_lock(self) -> None:
        failure = OSError("source update failed")
        with self.assertRaises(OSError) as raised:
            with staff.operation():
                raise failure
        self.assertIs(raised.exception, failure)
        with staff.operation():
            row = fixture_member("showrunner", name="after-failure")
        self.assertEqual(staff.by_id(row.id), row)

    def test_operation_releases_the_lock_while_a_duplicate_is_open(self) -> None:
        path = self.staff_file.parent / "operation.lock"
        with ExitStack() as descriptors:
            with staff.operation():
                descriptor = int(os.environ["STAFF_OPERATION_FD"])
                _ = descriptors.enter_context(os.fdopen(os.dup(descriptor), "rb"))
            with path.open("rb") as probe:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(probe, fcntl.LOCK_UN)

    def test_exported_staff_locks_survive_owner_exit_until_the_child_finishes(self) -> None:
        root = self.staff_file.parent
        paths = (root / "operation.lock", root / "rows" / "borrowed.lock")
        program = """import socket, sys
from scripts.production import staff
with socket.socket(fileno=int(sys.argv[1])) as ready:
    with staff.operation(), staff.slot_operation("borrowed", "borrowed"):
        ready.sendall(b"1")
        ready.recv(1)
"""
        with ExitStack() as cleanup:
            parent, child = socket.socketpair()
            _ = cleanup.enter_context(parent)
            _ = cleanup.enter_context(child)
            parent.settimeout(TEST_HANG_GUARD_SECS)
            with staff.operation(), staff.slot_operation("borrowed", "borrowed"):
                exported = staff.operation_fds()
                self.assertEqual(len(exported), len(paths))
                process = cleanup.enter_context(subprocess.Popen(
                    [sys.executable, "-c", program, str(child.fileno())], cwd=CHECKOUT,
                    pass_fds=(*exported, child.fileno())))
                _ = cleanup.callback(process.kill)
                child.close()
                self.assertEqual(parent.recv(1), b"1")
            for path in paths:
                with path.open("rb") as probe, self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            parent.sendall(b"1")
            self.assertEqual(process.wait(timeout=TEST_HANG_GUARD_SECS), 0)
            for path in paths:
                with path.open("rb") as probe:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_operation_acquires_its_own_lock_after_the_holder_releases(self) -> None:
        path = self.staff_file.parent / "operation.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        flock = fcntl.flock
        with path.open("a") as owner, path.open("a") as unlocked:
            flock(owner, fcntl.LOCK_EX)

            def release_after_contention(lock: int | IO[bytes], flags: int) -> None:
                try:
                    flock(lock, flags)
                except BlockingIOError:
                    flock(owner, fcntl.LOCK_UN)
                    raise

            with (mock.patch.dict(os.environ, {"STAFF_OPERATION_FD": str(unlocked.fileno())}),
                  mock.patch.object(fcntl, "flock", side_effect=release_after_contention),
                  staff.operation()):
                with path.open("rb") as probe, self.assertRaises(BlockingIOError):
                    flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with path.open("rb") as probe:
                flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_staff_locks_release_after_an_interruption_during_acquisition(self) -> None:
        flock = fcntl.flock
        root = self.staff_file.parent
        cases: tuple[tuple[Path, Callable[[], object]], ...] = (
            (root / "operation.lock", lambda: hold(staff.operation())),
            (root / "rows" / "interrupted.lock", lambda: hold(staff.slot_operation("interrupted", "interrupted"))),
            (self.staff_file.with_name(self.staff_file.name + ".lock"),
             lambda: fixture_member("showrunner", name="interrupted")),
        )

        def hold(scope: AbstractContextManager[None]) -> None:
            with scope:
                self.fail("entered the interrupted lock scope")

        for path, acquire in cases:
            with self.subTest(path=path), ExitStack() as descriptors:
                def interrupt_after_acquisition(lock: int | IO[bytes], flags: int) -> None:
                    flock(lock, flags)
                    if flags & fcntl.LOCK_EX:
                        descriptor = lock if isinstance(lock, int) else lock.fileno()
                        _ = descriptors.enter_context(os.fdopen(os.dup(descriptor), "rb"))
                        raise KeyboardInterrupt

                with (mock.patch.object(fcntl, "flock", side_effect=interrupt_after_acquisition),
                      self.assertRaises(KeyboardInterrupt)):
                    _ = acquire()
                with path.open("rb") as probe:
                    flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_operation_lock_errors_have_the_staff_unreadable_type(self) -> None:
        with mock.patch.object(fcntl, "flock", side_effect=OSError("lock failed")):
            with self.assertRaisesRegex(staff.StaffUnreadable, "staff operation: lock failed"):
                with staff.operation():
                    self.fail("entered an operation without acquiring its lock")

    def test_absent_records_are_empty_on_owner_and_mac(self) -> None:
        for machine in ("natedev", "mac"):
            with self.subTest(machine=machine), self.machine(machine):
                self.assertEqual(staff.initial_snapshot(), staff.StaffSnapshot(()))
        self.assertEqual(self.ssh_commands(), [["show", "--snapshot", "--gzip", "--json"]])
        self.assertFalse(self.staff_file.exists())
        self.assertFalse(self.mac_file.exists())

    def test_operation_joins_inherited_descriptor_and_keeps_the_outer_lock(self) -> None:
        with staff.operation():
            with staff.operation():
                _ = fixture_member("showrunner", name="outer")
            child = subprocess.run([str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c",
                "from scripts.production import staff; " +
                "exec(\"with staff.operation():\\n staff.ensure('showrunner', name='child', runtime_id='02fc3c9a-b345-56a6-ac99-fdd5685739a6')\")"],
                cwd=CHECKOUT, pass_fds=staff.operation_fds(), capture_output=True,
                text=True, timeout=TEST_HANG_GUARD_SECS, check=False)
            self.assertEqual(child.returncode, 0, child.stderr)
            with self.lock_notice(self.staff_file.parent / "operation.lock") as listener:
                seed = self.start_script(STAFF_SCRIPT, "ensure", "showrunner", "--name=after",
                                         "--runtime-id", fixture_runtime_id("cli-after"))
                self.assert_operation_blocks(seed, listener)
        output, errors = seed.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(seed.returncode, 0, output + errors)
        self.assertEqual({row.name for row in staff.snapshot().rows}, {"outer", "child", "after"})

    def test_slot_operation_reopens_a_lock_removed_after_open(self) -> None:
        key = "producer-first-dwight"
        path = self.staff_file.parent / "rows" / f"{key}.lock"
        flock = fcntl.flock
        removed: list[os.stat_result] = []
        # An unlocked handle keeps the removed file alive, so the new lock file cannot reuse its inode number.
        kept = ExitStack()

        def remove_before_acquire(lock: int | IO[bytes], flags: int) -> None:
            descriptor = lock if isinstance(lock, int) else lock.fileno()
            if not removed and os.path.samestat(path.stat(), os.fstat(descriptor)):
                _ = kept.enter_context(path.open("rb"))
                with path.open("rb") as retiring:
                    flock(retiring.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    removed.append(os.fstat(retiring.fileno()))
                    path.unlink()
            flock(descriptor, flags)

        with kept, mock.patch.object(fcntl, "flock", side_effect=remove_before_acquire), staff.slot_operation(key, "dwight"):
            descriptor, = staff.operation_fds()
            self.assertTrue(os.path.samestat(path.stat(), os.fstat(descriptor)))
            self.assertFalse(os.path.samestat(path.stat(), removed[0]))

    def test_producer_cleanup_keeps_the_lock_held_by_an_inherited_descriptor(self) -> None:
        row = fixture_member("producer", name="dwight")
        key = f"producer-first-{row.name}"
        path = self.staff_file.parent / "rows" / f"{key}.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("ab") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with os.fdopen(os.dup(holder.fileno()), "rb") as inherited:
                holder.close()
                with mock.patch.dict(os.environ, {f"STAFF_ROW_FD_{key}": str(inherited.fileno())}):
                    staff.forget_retired_producer_state(row)
                self.assertTrue(path.is_file())
                self.assertTrue(os.path.samestat(path.stat(), os.fstat(inherited.fileno())))
                with path.open("rb") as probe, self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        staff.forget_retired_producer_state(row)
        self.assertFalse(path.exists())

    def test_operation_joins_a_valid_inherited_lock_after_its_owner_exits(self) -> None:
        path = self.staff_file.parent / "operation.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as inherited:
            exited = subprocess.Popen([sys.executable, "-c",
                "import fcntl, sys; fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX)", str(inherited.fileno())],
                pass_fds=(inherited.fileno(),))
            self.assertEqual(exited.wait(timeout=TEST_HANG_GUARD_SECS), 0)
            environment = {**os.environ, "STAFF_OPERATION_FD": str(inherited.fileno())}
            child = subprocess.run([str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c",
                "from scripts.production import staff; " +
                "exec(\"with staff.operation():\\n staff.ensure('showrunner', name='orphan', runtime_id='bace30cb-17a4-5156-a98f-c0d41e973849')\")"],
                cwd=CHECKOUT, env=environment, pass_fds=(inherited.fileno(),), capture_output=True,
                text=True, timeout=TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual([row.name for row in staff.find()], ["orphan"])

    def test_seed_result_preserves_pending_retirement_on_owner_and_mac(self) -> None:
        runner, unit, _worker = self.tree()
        staff.defer_retire((runner.id, unit.id))
        before = self.staff_file.read_bytes()
        for machine in ("natedev", "mac"):
            with self.subTest(machine=machine), self.machine(machine):
                result = staff.apply_seed(staff.SeedInput(()))
                self.assertEqual(result.pending_retire, tuple(sorted((runner.id, unit.id))))
                self.assertEqual(result, staff.snapshot())
        self.assertEqual(self.staff_file.read_bytes(), before)

    def assert_invalid_operation_descriptor_blocks(self, wrong_file: bool) -> None:
        with staff.operation():
            path = self.root / "wrong-lock" if wrong_file else self.staff_file.parent / "operation.lock"
            with path.open("a") as unlocked, self.lock_notice(self.staff_file.parent / "operation.lock") as listener:
                environment = {**os.environ, "STAFF_OPERATION_FD": str(unlocked.fileno())}
                program = (
                    "from scripts.production.staff_test_support import observe_operation_lock; "
                    "observe_operation_lock(); from scripts.production import staff; "
                    "exec(\"with staff.operation():\\n staff.ensure('showrunner', name='fallback', runtime_id='e49bd66f-2aaa-5521-b99d-225ca97f55f8')\")")
                child = subprocess.Popen([str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", program], cwd=CHECKOUT,
                    env=environment, pass_fds=(unlocked.fileno(),), stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True)
                self.assert_operation_blocks(child, listener)
        output, errors = child.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(child.returncode, 0, output + errors)
        self.assertEqual(len(staff.find(kind="showrunner")), 1)

    def test_operation_rejects_an_inherited_descriptor_for_another_file(self) -> None:
        self.assert_invalid_operation_descriptor_blocks(True)

    def test_operation_rejects_an_unlocked_inherited_descriptor(self) -> None:
        self.assert_invalid_operation_descriptor_blocks(False)

    def test_pending_retirement_waits_for_workers_then_retires_units_before_showrunners(self) -> None:
        runner, unit, worker = self.tree()
        runner = self.retirement_document(runner, "sdlc.md")
        unit = staff.set_worktree(unit.id, staff.PresentWorktree("natedev", self.root / "models"), expected=unit.worktree)
        self.save_retirement_branch(unit)
        child = fixture_member("showrunner", name="child", parent=runner.id)
        staff.defer_retire((runner.id, unit.id))
        original = self.staff_file.read_bytes()
        staff.defer_retire((unit.id, runner.id))
        self.assertEqual(self.staff_file.read_bytes(), original)
        self.assertEqual(staff.retire_pending(), tuple(sorted((runner.id, unit.id))))
        self.assertEqual(self.staff_file.read_bytes(), original)
        unit = staff.rename(unit.id, "panes")
        self.assertEqual(staff.snapshot().pending_retire, tuple(sorted((runner.id, unit.id))))
        _ = staff.retire(worker.id)
        self.assertEqual(staff.retire_pending(), ())
        self.assertIsNone(staff.by_id(unit.id))
        self.assertEqual(staff.by_id(runner.id), replace(
            runner, doc=staff.WrappedDoc("natedev", self.root / "retirement/checkout/sdlc.md")))
        self.assertEqual(staff.by_id(child.id), child)
        completed = self.staff_file.read_bytes()
        self.assertEqual(staff.retire_pending(), ())
        self.assertEqual(self.staff_file.read_bytes(), completed)

    def test_pending_retirement_round_trips_over_mac_transport(self) -> None:
        runner, unit, worker = self.tree()
        runner = self.retirement_document(runner, "sdlc.md")
        unit = staff.set_worktree(unit.id, staff.PresentWorktree("natedev", self.root / "models"), expected=unit.worktree)
        self.save_retirement_branch(unit)
        with (foreign_hostname(), mock.patch.dict(os.environ, {"GATE_TEST_HOST": "natedev"}),
              self.machine("mac")):
            staff.defer_retire((runner.id, unit.id))
            self.assertEqual(staff.snapshot().pending_retire, tuple(sorted((runner.id, unit.id))))
            self.assertEqual(staff.retire_pending(), tuple(sorted((runner.id, unit.id))))
            _ = staff.retire(worker.id)
            with redirect_stderr(io.StringIO()) as diagnostics:
                remaining = staff.retire_pending()
            self.assertEqual(remaining, (), diagnostics.getvalue())
        self.assertFalse(self.mac_file.exists())
        self.assertCountEqual(staff.snapshot().rows, (
            replace(runner, doc=staff.WrappedDoc("natedev", self.root / "retirement/checkout/sdlc.md")),
        ))
        mac_unit = fixture_member("unit", name="remote", parent=runner.id,
                                  worktree=staff.RemovedWorktree("mac", self.root / "mac-models", staff.ParkedBranch("models")))
        staff.defer_retire((mac_unit.id,))
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(staff.retire_pending(), (mac_unit.id,))
        self.assertEqual(errors.getvalue().count(f"keeping {mac_unit.id}: waiting on worktree host mac"), 1)
        self.assertEqual(staff.by_id(mac_unit.id), mac_unit)

    def test_pending_retirement_drops_ids_already_retired(self) -> None:
        runner = fixture_member("showrunner", name="gone", doc=staff.WrappedDoc("natedev", self.root / "gone.md"))
        staff.defer_retire((runner.id,))
        self.assertEqual(staff.retire_pending(), ())
        self.assertEqual(staff.snapshot().pending_retire, ())
        self.assertEqual(staff.by_id(runner.id), runner)

    def test_pending_retirement_keeps_unfilled_locations_until_their_facts_are_known(self) -> None:
        runner, unit, worker = self.tree()
        _ = staff.retire(worker.id)
        staff.defer_retire((runner.id, unit.id))
        before = self.staff_file.read_bytes()
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(staff.retire_pending(), tuple(sorted((runner.id, unit.id))))
        self.assertIn(f"keeping {unit.id}: worktree is unfilled", errors.getvalue())
        self.assertEqual(self.staff_file.read_bytes(), before)
        self.assertEqual(staff.by_id(unit.id), unit)
        self.assertEqual(staff.by_id(runner.id), runner)




class PageNameTests(unittest.TestCase):
    def test_a_staff_id_without_a_row_shows_a_name_and_never_the_id(self) -> None:
        known = staff.StaffId("536997b5-4415-4cb1-b683-d777e02e9a22")
        missing = "2a76ffd9-a266-5aa4-a017-1c375582ec0e"
        members = staff.StaffSnapshot((staff.StaffRow(known, "producer", "morty", staff.StaffRoot(), current_session=known),))
        self.assertEqual(members.page_name(known), "morty")
        self.assertEqual(members.page_name(missing), staff.NAME_UNAVAILABLE)
        self.assertEqual(members.page_name(missing, "Owner unavailable"), "Owner unavailable")
        # A name that is not a staff id, such as a service or nate, shows as it is.
        self.assertEqual(members.page_name("nate"), "nate")


if __name__ == "__main__":
    _ = unittest.main()
