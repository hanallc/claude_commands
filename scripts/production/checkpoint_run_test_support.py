"""Shared fixtures for checkpoint run tests."""
from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout, suppress
from contextvars import Context, ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import ClassVar, NamedTuple, NoReturn, TextIO, cast, final, override
from unittest import mock
from unittest.mock import Mock, patch
import argparse
import fcntl
import gettext
import importlib
import json
import linecache
import locale
import multiprocessing
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
import zoneinfo

from scripts.agents import pane_record, remote
from scripts.agents.remote import local_machine
from scripts.build_queue import admission_records, first_step, queue_place, step_estimator
from scripts.copies import copies
from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.herdr import pane_launch
from scripts.lib import (
    build_folders, code_pin, conf, conf_reads, copy_record, file_lock, folder_publication, main_push_lock,
    names as runtime_names,
    build_steps, process_group, process_supervisor, step_report, unit_runs,
)
from scripts.lib.checkout_test_support import copy_test_runner, write_stdlib_tool
from scripts.lib.fork_test_support import ForkLeader, GroupStreams, forked_main
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.process_supervisor import run as managed_run
from scripts.lib.testing_marker import TEST_RUN_FOLDER_ENV
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.message import process_table, session_records, session_send, sessions
from scripts.production import (
    after_merge_gate, change_review, change_routing, checkpoint_gate, checkpoint_merge_test_support, fast_track, gate, land_queue,
    delivery_store, item_changes, land_runs, list_records, merge_bisect, merge_checkpoint, merge_group_record, merge_records,
    production_doc, record_store, showrunners, staff, the_list, unit_lookup,
)
from scripts.review_links import image_store
from scripts.production.change_review_test_support import fixture_list_items, registered_fixture_image
from scripts.production.cli_fixture import invoke_cli, process_boundary_for_case, production_paths
from scripts.production.gate_test_support import MergeGateFixture
from scripts.production.merge_checkpoint_test_support import (
    DELIVERS, MergeCheckpointFixture, STARTED, STUB, TRIAL, configure_test_environment,
)
from scripts.production.staff_test_support import (
    build_fixture_sessions, fixture_member, fixture_unit_location, isolated_source_readers, isolated_staff_file,
    source_environment,
)


_PUBLISHER = [sys.executable, "-I", "-B", merge_checkpoint.__file__, "--publish-review"]
_REAL_RUN = subprocess.run
_REAL_POPEN = subprocess.Popen
_REAL_FSYNC = os.fsync
_REAL_EXECV = os.execv
_REAL_FLOCK = fcntl.flock
# Save the publisher bindings before the CLI and the cases install their patches.
_PUBLISHER_BINDINGS = tuple((module, cast(dict[str, object], vars(module).copy())) for module in (
    merge_checkpoint, change_review, change_routing, merge_records, checkpoint_gate, step_report,
    staff, production_doc, showrunners, unit_lookup, process_group, list_records, record_store,
    delivery_store, image_store, conf, conf_reads, file_lock, main_push_lock, build_folders, the_list, process_table,
    folder_publication, runtime_names, land_queue, pane_record,
))
_AFTER_MERGE_GATE = [merge_checkpoint.PYTHON, str(Path(after_merge_gate.__file__).resolve()), "--record"]
_GATE_BINDINGS = tuple((module, cast(dict[str, object], vars(module).copy())) for module in (
    after_merge_gate, copies, copy_record, gate, first_step, admission_records, queue_place, step_estimator,
    merge_bisect, land_runs, sessions, session_records, session_send,
))
# Both functools.cache and functools.lru_cache use this wrapper.
_CACHE_TYPE = type(change_review.git_step_timeout)


def _reset_publisher_runtime() -> None:
    """Read time, locale and import settings again in the child."""
    tempfile.tempdir = None
    sys.path_importer_cache.clear()
    importlib.invalidate_caches()
    linecache.clearcache()
    re.purge()
    # Python starts in the C locale and selects LC_CTYPE from the environment.
    _ = locale.setlocale(locale.LC_ALL, "C")
    try:
        _ = locale.setlocale(locale.LC_CTYPE, "")
    except locale.Error:
        pass  # An unavailable locale leaves LC_CTYPE at C.
    # argparse uses gettext for its messages.
    _ = gettext.textdomain("messages")
    for name in ("_translations", "_localedirs"):
        cast(dict[object, object], vars(gettext)[name]).clear()
    time.tzset()
    _ = sys.modules.pop("_strptime", None)
    # A missing zone file can cause a search in the optional tzdata package.
    for name in tuple(sys.modules):
        if name == "tzdata" or name.startswith("tzdata."):
            del sys.modules[name]
    zoneinfo.reset_tzpath()
    zoneinfo.ZoneInfo.clear_cache()


def _restore_bindings(saved: Iterable[tuple[ModuleType, dict[str, object]]]) -> None:
    for module, bindings in saved:
        vars(module).update(bindings)
        for value in bindings.values():
            if isinstance(value, _CACHE_TYPE):
                value.cache_clear()


def _reset_publisher() -> None:
    """Restore the production functions and discard the parent process's cached reads and lock records."""
    _reset_publisher_runtime()
    _restore_bindings(_PUBLISHER_BINDINGS)
    os.fsync = _REAL_FSYNC
    os.execv = _REAL_EXECV
    fcntl.flock = _REAL_FLOCK
    subprocess.run = _REAL_RUN
    subprocess.Popen = _REAL_POPEN
    for module, names in (
        (change_review, ("_COMMON_DIRS", "_MAIN_TIPS", "_MAIN_COMMITS")),
        (conf, ("_repository_fixtures", "_reported_bad_edits")),
        (record_store, ("_history_cache", "_question_encoding")),
        (list_records, ("_decoded_items", "_kept_items")),
        (item_changes, ("_kept_changes",)),
        (the_list, ("feedback_claims", "_projection_rejections", "_decoded_projections", "_after_indexes")),
        (staff, ("_PARSED", "_staff_lock_exports")),
        (main_push_lock, ("_HELD_LOCKS",)),
        (file_lock, ("_held",)),
        (build_folders, ("_locks", "_lock_owners", "_unit_lock_claims", "_publication_indexes")),
    ):
        for name in names:
            cast(dict[object, object] | set[object], vars(module)[name]).clear()
    file_lock._inherited = None  # pyright: ignore[reportPrivateUsage]
    conf_reads._read_log = None  # pyright: ignore[reportPrivateUsage]
    _ = conf_reads.set_shift_read_log(os.environ.get(conf_reads.CONF_SHIFT_READ_LOG, ""))
    folder_publication._publication_inherited_run = (  # pyright: ignore[reportPrivateUsage]
        os.environ.get(folder_publication.GATE_MODULE_TEMP_DIR) or os.environ.get(TEST_RUN_FOLDER_ENV))
    process_table.PS = shlex.split(os.environ.get("PROCESS_TABLE_PS") or "ps -eo pid=,ppid=,comm=,args=")
    pane_record.PROC = Path(os.environ.get("HERDR_PROC", "/proc"))
    pane_record.RECORD_DIR = pane_launch.record_directory()
    unit_runs.RUN_ROOT = Path(os.environ.get("SCRATCH_ROOT") or "/tmp/claude/scratch").parent / "unit"
    unit_runs.FORMER_RUN_ROOT = unit_runs.RUN_ROOT.parent / "delegate"
    unit_runs.ASTRA_RUN_ROOT = Path(os.environ.get("ASTRA_REVIEW_DIR") or "/tmp/claude/astra")
    showrunners.SCRATCH_ROOT = Path(os.environ.get("SHOWRUNNER_SCRATCH_ROOT") or "/tmp")


type PublisherFixture = Callable[[], AbstractContextManager[object]]
_publisher_fixture = ContextVar[PublisherFixture]("publisher_fixture", default=nullcontext)


def _publisher_child() -> int:
    sys.argv = sys.argv[3:]
    sys.dont_write_bytecode = True
    _ = signal.signal(signal.SIGINT, signal.default_int_handler)
    for sig in (signal.SIGHUP, signal.SIGALRM, signal.SIGQUIT):
        _ = signal.signal(sig, signal.SIG_DFL)
    _reset_publisher()
    fixture = _publisher_fixture.get()
    with production_paths(os.environ), fixture():
        return Context().run(merge_checkpoint._publish_review_command, sys.argv[2:])  # pyright: ignore[reportPrivateUsage]


_fork_gate = ContextVar("fork_gate", default=False)


@contextmanager
def forked_after_merge_gate() -> Generator[None]:
    token = _fork_gate.set(True)
    try:
        yield
    finally:
        _fork_gate.reset(token)


def _run_as_program(main: Callable[[], int]) -> int:
    """Start from the production functions, with no saved reads of the parent process."""
    _reset_publisher()
    _restore_bindings(_GATE_BINDINGS)
    for module, name in (
        (copy_record, "_ROOTS"), (gate, "_reported_foreign_gate_refusals"),
        (admission_records, "_warned_configuration_diagnostics"), (queue_place, "_held_grants"),
        (step_estimator, "_GIT_IDENTITIES"),
    ):
        cast(dict[object, object] | set[object], vars(module)[name]).clear()
    with production_paths(os.environ):
        # The parent can hold a lock. A fresh context makes the program take its own lock.
        return Context().run(main)


def _after_merge_gate_child() -> int:
    return _run_as_program(after_merge_gate.main)


def _checkpoint_child() -> int:
    return _run_as_program(merge_checkpoint.main)


def _reloading_checkpoint() -> int:
    """Keep the process of a group reload, with its locks and arguments, but not a second import of its modules."""
    def replace_image(executable: str, arguments: Sequence[str]) -> NoReturn:
        program = [sys.executable, "-I", "-B", merge_checkpoint.__file__]
        assert [executable, *arguments[1:len(program)]] == program, arguments
        status = 1
        try:
            sys.argv = [*arguments[len(program) - 1:]]
            status = _run_as_program(_reloading_checkpoint)
        except BaseException:
            traceback.print_exc()
        finally:
            _ = sys.stdout.flush()
            _ = sys.stderr.flush()
            # The replaced program never continues, so none of its cleanup can run.
            os._exit(status)

    with patch.object(os, "execv", replace_image), \
            patch.object(merge_checkpoint, "subprocess", _CheckpointProcesses()):
        return merge_checkpoint.main()


def _reloading_checkpoint_child() -> int:
    return _run_as_program(_reloading_checkpoint)


def fork_checkpoint(arguments: Sequence[str], environment: Mapping[str, str],
                    folder: Path, *, fork_programs: bool = False) -> subprocess.CompletedProcess[str]:
    """Run the checkpoint in its own process that a signal can end, without a second import of its modules.

    With fork_programs, a group reload and the publisher also run without a second import."""
    return forked_main(_reloading_checkpoint_child if fork_programs else _checkpoint_child,
                       [merge_checkpoint.__file__, *arguments], environment, folder, timeout=TEST_HANG_GUARD_SECS)


def fork_after_merge_gate(record: Path, environment: Mapping[str, str], folder: Path, output: TextIO) -> ForkedCheck:
    with open(os.devnull) as empty:
        streams = GroupStreams(empty, output, output, (), start_new_session=True)
        leader = forked_main(_after_merge_gate_child, [*_AFTER_MERGE_GATE[1:], str(record)], environment, folder, group=streams)
    return ForkedCheck(leader.pid, leader.args)


class _CheckpointProcesses:
    """Fork the ordinary publisher and the after-merge gates that the case selects."""

    def __getattr__(self, name: str) -> object:
        return cast(object, getattr(subprocess, name))

    @staticmethod
    def Popen(command: list[str], **options: object) -> object:
        if _fork_gate.get() and len(command) == 4 and command[:3] == _AFTER_MERGE_GATE:
            assert options["start_new_session"] is True
            assert options["stdin"] == subprocess.DEVNULL and options["stderr"] == subprocess.STDOUT
            return fork_after_merge_gate(Path(command[3]), cast(Mapping[str, str], options["env"]),
                                  cast(Path, options["cwd"]), cast(TextIO, options["stdout"]))
        if command[:len(_PUBLISHER)] != _PUBLISHER:
            return cast(Callable[..., object], subprocess.Popen)(command, **options)
        assert options["start_new_session"] is True and options["text"] is True
        streams = GroupStreams(cast(TextIO, options["stdin"]), cast(TextIO, options["stdout"]),
                               cast(TextIO, options["stderr"]), cast(tuple[int, ...], options["pass_fds"]))
        return forked_main(_publisher_child, command, dict(os.environ), Path.cwd(), group=streams)


def forked_publisher() -> AbstractContextManager[object]:
    """Run the publisher in a fork that keeps the test's machine name."""
    return patch.object(merge_checkpoint, "subprocess", _CheckpointProcesses())


def use_forked_publisher() -> None:
    _ = unittest.enterModuleContext(forked_publisher())


def setUpModule() -> None:
    configure_test_environment()
    use_forked_publisher()


def set_up_checkpoint_merge() -> None:
    checkpoint_merge_test_support.setUpModule()
    use_forked_publisher()


def is_checkpoint_merge(arguments: tuple[str, ...]) -> bool:
    return arguments[:1] == ("merge",) and "--no-ff" in arguments


VALIDATION_STUB = STUB.split("\n", 1)[1]


def seed_legacy_batch(fixture: MergeCheckpointFixture, lines: Iterable[str]) -> None:
    """Save the exact pending batch before a subprocess resumes it."""
    path = Path(fixture.git("rev-parse", "--path-format=absolute", "--git-path", "checkpoint-batches/production"))
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = "".join(f"{shlex.split(line)[2]}\t{line}\n" for line in lines)
    _ = path.write_text(rows + "in-flight\t-\n", encoding="utf-8")


@final
class LegacyBatchFinished(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


class MergeCheckpointBatchFixture(MergeCheckpointFixture):
    @override
    def setUp(self) -> None:
        _ = self.enterContext(fsync_skipped())
        super().setUp()

    def batch_cases[T](self, cases: Iterable[T]) -> Generator[T]:
        """Use the fresh fixture for the first case and restore it for each later case.

        A failed restore fails its own subtest and skips only that case, so the later cases still run.
        """
        for index, case in enumerate(cases):
            if index and not self.restored_fixture(index):
                continue
            yield case

    def restored_fixture(self, index: int) -> bool:
        restored = False
        # subTest records a restore error and resumes after the block, so restored stays False.
        with self.subTest(restore=index):
            _ = subprocess.run(["rm", "-rf", "--", str(self.root)], check=True, timeout=TEST_HANG_GUARD_SECS)
            _ = subprocess.run(["cp", "-a", "--", str(self.fixture_snapshot), str(self.root)],
                               check=True, timeout=TEST_HANG_GUARD_SECS)
            self.bind_fixture(self.root)
            restored = True
        return restored

    def batch_line(self, unit: str, phase: str, checkpoint: str, *flags: str) -> str:
        code_flags = [] if "--shrink" in flags or "--as-built" in flags else ["--delivers", DELIVERS]
        return shlex.join([unit, phase, checkpoint, "--started", STARTED,
                           "--review-trial", TRIAL, *code_flags, "--scratch", str(self.state), *flags])

    def beta_checkpoint(self, relative: str, content: str, *, visible: bool = False) -> str:
        self.write(self.other, relative, content)
        _ = self.git("add", relative, cwd=self.other)
        review = "Beta changes | Open beta | The beta change appears | image 012345abcdef" if visible else "none — fixture code only"
        _ = self.git("commit", "-m", "checkpoint(beta): batch change\n\nChange-Review: " + review, cwd=self.other)
        checkpoint = self.git("rev-parse", "HEAD", cwd=self.other)
        _ = self.git("push", "origin", "beta-branch", cwd=self.other)
        return checkpoint

    def land_batch(self, lines: list[str], *arguments: str) -> subprocess.CompletedProcess[str]:
        batch = self.root / "batch.txt"
        _ = batch.write_text("\n".join(lines) + "\n", encoding="utf-8")
        _ = self.env.setdefault("GATE_STATE_DIR", str(self.root / "gate-state"))
        pushed = shlex.quote(str(self.state / "pushed-refs"))
        self.executable(self.origin / "hooks/post-receive", f"#!/bin/sh\nexec cat >> {pushed}\n")
        run_batch = merge_checkpoint.run_batch

        def resume(batch: merge_checkpoint._GroupBatch) -> None:  # pyright: ignore[reportPrivateUsage]
            production = batch.production
            requests = tuple(batch.requests.values())
            upstream = self.git("rev-parse", f"refs/remotes/origin/{production.merge_branch}", cwd=production.checkout)
            with merge_checkpoint.batch_resume_record(production, requests, upstream) as record:
                try:
                    dropped = record.legacy_exclusion
                    if isinstance(dropped, merge_checkpoint.DroppedBatchCheckpoint) and dropped.detail:
                        owner = next(item for item in requests if item.commit == dropped.commit)
                        saved_owner = merge_checkpoint.SavedDropOwner(owner.unit.name, owner.phase)
                        if error := merge_checkpoint.saved_drop_result_error(production.name, saved_owner, dropped):
                            raise LegacyBatchFinished(merge_checkpoint.hold_for_drop_result(record, owner, error))
                    remaining, resumed = merge_checkpoint.resume_merged_items(record)
                    status = (merge_checkpoint.run_pending_batch(remaining, record) or resumed) if remaining else resumed
                    if status == 0:
                        record.keep_dropped_for_retry = False
                except merge_checkpoint.BatchStopped:
                    status = merge_checkpoint.finish_interrupted_batch(record, requests)
            raise LegacyBatchFinished(status)

        def run_legacy(requests: tuple[merge_checkpoint.MergeRequest, ...]) -> int:
            with patch.object(merge_checkpoint, "_matching_group", side_effect=resume):
                try:
                    return run_batch(requests)
                except LegacyBatchFinished as result:
                    return result.status

        with patch.object(merge_checkpoint, "run_batch", side_effect=run_legacy):
            return self.invoke(["--production", "example", "--batch", str(batch), *arguments])

    def at_publisher_start(self, action: Callable[[subprocess.Popen[str]], subprocess.Popen[str]]) -> AbstractContextManager[object]:
        watch = process_group.watch_group_leader_exit
        observed: set[int] = set()

        def watch_publisher(child: subprocess.Popen[str]) -> AbstractContextManager[Callable[[float], None]]:
            if child.pid in observed or not isinstance(child.args, list) or "--publish-review" not in child.args:
                return watch(child)
            observed.add(child.pid)
            return watch(action(child))

        return patch.object(process_group, "watch_group_leader_exit", side_effect=watch_publisher)

    def assert_landed(self, start: str, checkpoints: list[str]) -> list[str]:
        tip = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), tip)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)
        merges = self.git("rev-list", "--reverse", "--first-parent", "--merges", start + ".." + tip).splitlines()
        self.assertEqual([self.git("rev-parse", merge + "^2") for merge in merges], checkpoints)
        self.assertEqual([line.split()[2] for line in (self.state / "pushed-refs").read_text().splitlines()],
                         ["refs/heads/production", "refs/heads/main"])
        receipts = self.receipts()
        self.assertEqual([(row["merge_commit"], row["source_checkpoint"]) for row in receipts],
                         list(zip(merges, checkpoints)))
        self.assertEqual(len(self.events("style_sync.py")), 1)
        return merges

    def stub_checkout_messages(self) -> None:
        common = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
        lock_path = common / "main-push.lock"
        lock_probe = f'''
import fcntl
from pathlib import Path
with Path({str(lock_path)!r}).open("a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
'''
        registry = self.bin / "showrunners.py"
        self.executable(registry, "#!/usr/bin/env python3\nimport sys\n"
                        + lock_probe
                        + "assert sys.argv[1:] == ['address', 'example']\n"
                        + "print('session:fake-showrunner')\n")
        self.env["MERGE_CHECKPOINT_SHOWRUNNERS"] = str(registry)
        self.executable(self.bin / "send.py", STUB + lock_probe)
        self.env["MERGE_CHECKPOINT_SEND"] = str(self.bin / "send.py")

    def merged_rows_with_failed_promotion(self) -> list[str]:
        """Two rows that are merged and pushed, with the main promotion refused once."""
        self.promotions: str = str(self.promote) + " — live checkout"
        self.production_doc()
        marker = self.root / "reject-main"
        _ = marker.touch()
        self.executable(self.origin / "hooks/pre-receive", "#!/bin/sh\nwhile read old new ref; do\n"
                        + f'  if [ "$ref" = "refs/heads/main" ] && [ -e "{marker}" ]; then exit 1; fi\n'
                        + "done\nexit 0\n")
        first = self.checkpoint(content="alpha batch change\n")
        second = self.beta_checkpoint("src/beta.txt", "beta batch change\n")
        lines = [self.batch_line("alpha", "2", first), self.batch_line("beta", "2", second)]
        failed = self.land_batch(lines)
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertIn("promote: failed", failed.stdout)
        marker.unlink()
        return lines

    def assert_shared_publication_once(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count(f"into: {self.promote} (main)"), 1, result.stdout)
        tip = self.git("rev-parse", "production", cwd=self.origin)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), tip)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)
        for unit in ("alpha", "beta"):
            self.assertEqual(result.stdout.count(f"send {unit}: phase 2 on main {tip};"), 1, result.stdout)

    def batch_record(self) -> Path:
        return Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "checkpoint-batches/production"))

    def assert_restarted(self, result: subprocess.CompletedProcess[str], untested: str, checkpoints: list[str]) -> None:
        """The rerun merged and tested every row again, because no test run ended green on the old tip."""
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"batch: restart — no test run ended green on {untested}", result.stdout)
        self.assertNotIn("is already merged", result.stdout)
        tip = self.git("rev-parse", "production", cwd=self.origin)
        merges = self.git("rev-list", "--first-parent", "--merges", f"{tip}~{len(checkpoints)}..{tip}").splitlines()
        self.assertEqual([self.git("rev-parse", f"{merge}^2") for merge in reversed(merges)], checkpoints)
        self.assertFalse(self.batch_record().exists())

    def interrupt_batch(self, *lines: str) -> str:
        self.executable(self.bin / "checkpoint-test", STUB + "raise KeyboardInterrupt\n")
        with self.assertRaises(KeyboardInterrupt):
            _ = self.land_batch(list(lines))
        self.executable(self.bin / "checkpoint-test", STUB)
        return self.git("rev-parse", "HEAD", cwd=self.gate_checkout)

    def interrupt_batch_before_row(self, rows: list[str], commit: str) -> str:
        merge_row = merge_checkpoint.merge_checked_checkpoint

        def merge_until_row(
            request: merge_checkpoint.MergeRequest, *, batch_checkout: merge_checkpoint.BatchGateRun,
        ) -> merge_checkpoint.CheckedCheckpointMerge:
            if request.commit == commit:
                raise KeyboardInterrupt
            return merge_row(request, batch_checkout=batch_checkout)

        with (patch.object(merge_checkpoint, "merge_checked_checkpoint", merge_until_row),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.land_batch(rows)
        return self.git("rev-parse", "HEAD", cwd=self.gate_checkout)

    def assert_rolled_back(self, start: str) -> None:
        self.assertEqual(self.git("rev-parse", "HEAD"), start)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertFalse((self.checkout / ".git/MERGE_HEAD").exists())
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), start)
        self.assertFalse(self.batch_record().exists())
        self.assertEqual(self.receipts(), [])

    def interrupted_batch(self) -> tuple[str, str, str, list[str]]:
        """Two rows whose batch stops after the merges, before any test run."""
        self.promotions = str(self.promote)
        self.production_doc()
        start = self.git("rev-parse", "HEAD")
        alpha = self.checkpoint("src/alpha.txt", "alpha change\n")
        beta = self.beta_checkpoint("src/beta.txt", "beta change\n")
        rows = [self.batch_line("alpha", "2", alpha), self.batch_line("beta", "2", beta)]
        return start, alpha, beta, rows


GROUP_X = "production/test_x.py"


GROUP_Y = "production/test_y.py"


GROUP_MAIN = "production/test_main.py"


GROUP_GATE = "python3 scripts/production/gate.py --tests-only"


class GroupRow(NamedTuple):
    unit: str
    commit: str
    item: str
    path: str
    names_item: bool = True


class GroupGateCall(NamedTuple):
    command: tuple[str, ...]
    commit: str
    tree: str
    present: frozenset[str]
    main: str
    promoted: str


class AdmittedVerifyStep:
    """A held first verify step that the queue admits at once, for fixtures with no build queue."""

    def wait(self, leave: Callable[[], bool]) -> None:
        del leave

    def handoff(self) -> dict[str, str]:
        return {}

    def adopted(self) -> None:
        pass

    def returned(self) -> None:
        pass


@contextmanager
def admitted_verify_step(command: Sequence[str], source: Path,
                         environment: Mapping[str, str]) -> Generator[AdmittedVerifyStep]:
    del command, source, environment
    yield AdmittedVerifyStep()


class GroupBatchFixture(MergeCheckpointFixture):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.review: Path = Path()
        self.start: str = ""
        self.group_rows: dict[str, GroupRow] = {}
        self.queued_commits: set[str] = set()
        self.extra_markers: set[str] = set()
        self.gates: list[GroupGateCall] = []
        self.last_batch_output: str = ""
        self.reload_part: Mock = Mock()
        self.exec_next_group_part: Callable[[str], None] = merge_checkpoint._exec_next_group_part  # pyright: ignore[reportPrivateUsage]

    @override
    def setUp(self) -> None:
        _ = self.enterContext(fsync_skipped())
        super().setUp()
        self.reload_part = self.enterContext(patch.object(merge_checkpoint, "_exec_next_group_part"))
        # A search run with a verify command first waits for the build queue, which the fixture does not run.
        _ = self.enterContext(patch.object(first_step, "held_verify_step", side_effect=admitted_verify_step))
        self.review = Path(self.env["HOME"]) / "rust/hanadocs/change-review/change-review - example.md"
        self.env.update(GATE_STATE_DIR=str(self.root / "group-state"), BUILDLOG_DIR=str(self.root / "buildlog"))
        self.promotions: str = str(self.promote)
        self.start = self.git("rev-parse", "HEAD")
        self.group_rows.clear()
        self.extra_markers.clear()
        self.gates.clear()
        self.production_doc(merge_tests_line=f"- **Merge tests:** `{GROUP_GATE}`", change_review=self.review)

    def row(self, unit: str, number: int, *, path: str = "", content: str = "Change\n",
            ancestor: GroupRow | None = None, additional_item: int | None = None, names_item: bool = True,
            review_line: bool = True, subject: str = "", review_text: str = "") -> GroupRow:
        path = path or f"src/{unit}-part.txt"
        fixture_list_items(self.env, number)
        image = registered_fixture_image(Path(self.env["REVIEW_LINKS_ROOT"]), "012345abcdef")
        trees = {"alpha": (self.unit, "alpha-branch"), "beta": (self.other, "beta-branch")}
        if unit in trees:
            folder, branch = trees[unit]
        else:
            folder, branch = self.root / unit, f"{unit}-branch"
            _ = self.git("worktree", "add", "-b", branch, str(folder), self.start)
            owner = staff.showrunner_owner("example", staff.snapshot())
            _ = fixture_member("unit", name=unit, parent=owner.id,
                               worktree=staff.PresentWorktree(local_machine(), folder))
            self.write(folder, ".unit.toml", f'plan = "docs/plans/{unit}.md"\nresponsibilities = []\n')
        if ancestor is not None:
            _ = self.git("merge", "--ff-only", ancestor.commit, cwd=folder)
        self.write(folder, path, content)
        _ = self.git("add", "--", path, cwd=folder)
        item = f"L{number}"
        trailer = f"Change-Review-Item: {item}\n" if names_item else ""
        review = review_text.replace("{image}", image) or (
            f"Change-Review: Change {unit} | Open the change | The change appears | image {image}")
        message = f"{subject or f'Change {unit}'}\n\n{trailer}{review if review_line else ''}".rstrip()
        _ = self.git("commit", "-m", message, cwd=folder, fixture_trailer=False)
        if additional_item is not None:
            fixture_list_items(self.env, additional_item)
            self.write(folder, path, content + "Second change.\n")
            _ = self.git("add", "--", path, cwd=folder)
            message = f"Change {unit} again\n\nChange-Review-Item: L{additional_item}\nChange-Review: none — fixture"
            _ = self.git("commit", "-m", message, cwd=folder, fixture_trailer=False)
        commit = self.git("rev-parse", "HEAD", cwd=folder)
        _ = self.git("push", "origin", branch, cwd=folder)
        row = GroupRow(unit, commit, item, path, names_item)
        self.group_rows[unit] = row
        return row

    def batch(self, *rows: GroupRow, scratch: Path | None = None,
              approve: bool = True, phase: str = "2") -> subprocess.CompletedProcess[str]:
        if approve:
            self.queue_rows(*(row for row in rows if row.commit not in self.queued_commits), phase=phase)
        path = self.root / "group-batch.txt"
        lines = [shlex.join((row.unit, phase, row.commit, "--started", STARTED, "--review-trial", TRIAL,
                             "--list-item", row.item, "--delivers", f"Delivers List {row.item[1:]}." if row.names_item else "Change code.",
                             "--scratch", str(scratch or self.state))) for row in rows]
        _ = path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result = self.invoke(["--production", "example", "--batch", str(path)])
        self.last_batch_output = result.stdout + result.stderr
        return result

    def queue_rows(self, *rows: GroupRow, approved_by: str | None = "fixture-producer",
                   delivers: str | None = None, phase: str = "2") -> None:
        # The queued line matches the line that batch() sends, so a resend changes no input (List 2467 rule D).
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            for row in rows:
                words = delivers or f"Delivers List {row.item[1:]}."
                invocation = shlex.join((row.unit, phase, row.commit, "--started", STARTED, "--review-trial", TRIAL,
                                         "--list-item", row.item, "--delivers", words if row.names_item else "Change code.",
                                         "--scratch", str(self.state)))
                land_queue.add(f"{row.unit} {phase}", invocation=invocation, destination="example", branch="production",
                               policy="all", approved_by=approved_by)
                self.queued_commits.add(row.commit)

    def origin_tip(self, branch: str = "main") -> str:
        return self.git("rev-parse", branch, cwd=self.origin)

    def gate(self, verdict: Callable[[GroupGateCall], tuple[int, str]]) -> AbstractContextManager[object]:
        def run(command: list[str], folder: Path, *, merge_head: str = "",
                raise_start_errors: bool = False) -> subprocess.CompletedProcess[str]:
            del raise_start_errors
            commit = self.git("rev-parse", "HEAD", cwd=folder)
            if merge_head:
                self.assertEqual(commit, merge_head)
            tree = self.git("rev-parse", "HEAD^{tree}", cwd=folder)
            checkout = Path(self.git("rev-parse", "--show-toplevel", cwd=folder))
            present = {unit for unit, row in self.group_rows.items() if (checkout / row.path).is_file()}
            present.update(path for path in self.extra_markers if (checkout / path).is_file())
            call = GroupGateCall(tuple(command), commit, tree, frozenset(present), self.origin_tip(),
                                 self.git("rev-parse", "HEAD", cwd=self.promote))
            self.gates.append(call)
            status, output = verdict(call)
            return subprocess.CompletedProcess(command, status, output, "")

        return patch.object(checkpoint_gate, "run_test_command", side_effect=run)

    def group(self) -> merge_group_record.GroupRecord:
        folder = Path(self.env["GATE_STATE_DIR"]) / "groups"
        records = (*folder.glob("g-*.json"), *(folder / "done").glob("g-*.json"))
        self.assertEqual(len(records), 1, self.last_batch_output)
        record, = records
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            return merge_group_record.load(record.stem)

    def entries(self) -> set[tuple[str, str]]:
        return change_review.entry_keys((self.review,)) if self.review.is_file() else set()

    def blocking_items(self) -> tuple[list_records.ScannedListRow, ...]:
        with patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": self.env["SHOWRUNNER_STATE_DIR"]}):
            return tuple(row for row in list_records.scan_list_records() if list_records.Tag("merge blocking") in row.item.tags)

    def outcomes(self, **expected: merge_bisect.Outcome) -> None:
        record = self.group()
        self.assertEqual({member.row.unit: member.outcome for member in record.members}, expected,
                         self.last_batch_output)
        for member in record.members:
            if member.outcome is merge_bisect.Outcome.MERGED:
                self.assertTrue(member.entry_receipts, member)
                self.assertTrue(member.completion_receipt, member)
                self.assertEqual(self.git("merge-base", member.row.commit, member.published_tip), member.row.commit)

    def assert_group_entries(self, *rows: GroupRow) -> None:
        self.assertCountEqual([item for item, _ in self.entries()], [row.item for row in rows])
        history = self.receipts()
        self.assertCountEqual([receipt["source_checkpoint"] for receipt in history], [row.commit for row in rows])
        self.assertEqual(len(change_review.review_snapshot(self.review).pending), len(rows))

    @staticmethod
    def red(*names: str) -> tuple[int, str]:
        return (1, "".join(f"--- {name} exit=1 ---\nTest failed.\n" for name in names)) if names else (0, "")


class MergeGroupBatchFixture(GroupBatchFixture):
    def invoke_group_reload_image(self, script: str) -> subprocess.CompletedProcess[str]:
        installed = self.root / "installed"
        source = str(code_pin.CODE_ROOT)
        bootstrap = f"""\
import os
import sys
from pathlib import Path
sys.path.insert(0, {source!r})
from scripts.lib import code_pin, main_push_lock
from scripts.production import merge_checkpoint
code_pin.CODE_ROOT = Path({str(installed)!r})
os.environ['FIXTURE_RUNNER_PID'] = str(os.getpid())
sys.argv = ['land_queue.py', 'run-group', 'g-fixture']
with main_push_lock.merge_lock(Path.cwd(), 'example'):
    merge_checkpoint._exec_next_group_part('g-fixture')
"""
        self.write(installed, "scripts/production/merge_checkpoint.py", f"""\
import sys
sys.path.insert(0, {source!r})
{script}
""")
        return subprocess.run([sys.executable, "-I", "-B", "-c", bootstrap], cwd=self.checkout,
                              env=self.env, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)

    def assert_input_refusal_returns_only_beta(self, alpha: GroupRow, beta: GroupRow, delta: GroupRow) -> None:
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK,
                      delta=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha, delta)
        group = self.group()
        self.assertIs(group.step, merge_group_record.Step.DONE)
        self.assertIsNone(group.hold)
        returned, = group.returns
        reason = merge_records.refusal(merge_records.DeliveryKind.MERGE, beta.commit)
        self.assertEqual((returned.row.commit, returned.detail, returned.receipt), (beta.commit, reason, beta.commit))
        self.assertIn(f"send beta: phase 2 ({beta.commit[:12]}). List item {beta.item}. {reason}", self.last_batch_output)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            results = land_runs.last_results()
            self.assertEqual(results[beta.commit]["state"], "returned")
            self.assertIn(reason, results[beta.commit]["detail"])
            self.assertEqual(land_queue.read_items(), [])
        self.assertTrue(self.gates)
        self.assertTrue(all(call.present == frozenset({"alpha", "delta"}) for call in self.gates))
        self.assertNotIn(beta.path, group.scope)

    def fail_validation_while(self, marker: str, *, span: str) -> None:
        """Fail the push validation with a cargo-mend warning while the tested tree holds the marker file."""
        self.push: str = "validate_and_push"
        self.production_doc(merge_tests_line=f"- **Merge tests:** `{GROUP_GATE}`", change_review=self.review)
        write_stdlib_tool(self.bin / "validate_and_push.sh", VALIDATION_STUB + f"""
if Path({marker!r}).is_file() and not (state / "validation-green").exists():
    print("=== STEP: cargo-mend (in-repo build) ===", flush=True)
    print("warning: `pub` is broader than this nested module boundary", flush=True)
    print(" --> {span}:5:1", flush=True)
    print("summary: 1 mend warning", flush=True)
    print("!!! VALIDATION FAILED at step: cargo-mend (in-repo build) !!!", flush=True)
    raise SystemExit(1)
""")

    def wait_in_validation_while(self, marker: str) -> None:
        """Keep the push validation in its wait while the tested tree holds the marker file."""
        self.push = "validate_and_push"
        self.production_doc(merge_tests_line=f"- **Merge tests:** `{GROUP_GATE}`", change_review=self.review)
        write_stdlib_tool(self.bin / "validate_and_push.sh", VALIDATION_STUB + f"""
if Path({marker!r}).is_file():
    import time
    time.sleep(30)
    _ = (state / "validation-waited").write_text("", encoding="utf-8")
""")

    def legacy_refusal(self, *rows: GroupRow) -> AbstractContextManager[object]:
        """Refuse the merge record of each row whose commit names no item, at the gate merge.

        Add and the claim save the items of a row now, so only a row saved before that reaches this refusal.
        """
        delivery_items = merge_records.delivery_items
        unnamed = {row.commit for row in rows if not row.names_item}

        def old_refusal(repo: Path, kind: merge_records.DeliveryKind, source: str, base: str, *, phase: str = "",
                        subject: str = "", list_item: str | None = None) -> tuple[str, ...]:
            # The old code raised the plain MergeRecordRefused for a row whose commit names no item.
            # The --list-item fallback now names one, so the fixture makes the old refusal itself.
            if source in unnamed:
                raise merge_records.MergeRecordRefused(merge_records.refusal(kind, source))
            return delivery_items(repo, kind, source, base, phase=phase, subject=subject, list_item=list_item)

        # The old claim and group start saved no items, so the refusal came at the gate merge of the row.
        def no_items(_batch: object, members: tuple[merge_group_record.Member, ...], *_: object
                     ) -> tuple[merge_group_record.Member, ...]:
            return members

        @contextmanager
        def patched() -> Generator[None]:
            with (patch.object(merge_records, "delivery_items", side_effect=old_refusal),
                  patch.object(merge_checkpoint, "validate_queued_checkpoint", return_value=()),
                  patch.object(merge_checkpoint, "_resolve_member_items", side_effect=no_items)):
                yield

        return patched()

    def save_legacy_merge_record_hold(self, *rows: GroupRow) -> merge_group_record.GroupRecord:
        # The old code had no row refusal class, so the refused record held the whole group.
        with self.legacy_refusal(*rows), patch.object(merge_checkpoint, "_row_refusal", return_value=False):
            result = self.batch(*rows)
        self.assertEqual(result.returncode, 1, self.last_batch_output)
        held = self.group()
        self.assertEqual(held.hold, merge_group_record.Hold(merge_group_record.HoldReason.NO_VERDICT, (),
                                                          merge_group_record.Release.RESEND))
        self.assertFalse(held.returns)
        self.assertFalse(self.gates)
        return held

    def assert_carried_entry(self, gamma: GroupRow) -> None:
        alpha = self.row("alpha", 1, ancestor=gamma, subject="checkpoint(alpha): phase l1")
        with self.gate(lambda _: self.red()):
            result = self.batch(alpha, phase="l1")
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        self.assertEqual(sorted(item for item, _ in self.entries()), ["L1", "L3"], self.last_batch_output)


REPOSITORY = Path(__file__).resolve().parents[2]


COMMAND = REPOSITORY / "scripts/production/fast_track.py"


FAST_TRACK_LIMITS = {
    "max_changed_lines": "# whole: 1..\n",
    "max_files": "# whole: 1..\n",
    "check_time_limit_seconds": "# range: 5e-324..\n",
    "max_push_attempts": "# whole: 1..\n",
    "fetch_lock_attempts": "# whole: 1..\n",
    "fetch_lock_wait_seconds": "# range: 0..\n",
    "refused_paths": "",
}


MODULE = '''import json
import os
from pathlib import Path
import sys

if sys.argv[0] == "-c" and os.environ.get("FAST_TRACK_TEST_EVENTS"):
    from scripts.sample import check_probe

VALUE = "before"
if os.environ.get("FAST_TRACK_TEST_EVENTS"):
    with Path(os.environ["FAST_TRACK_TEST_EVENTS"]).open("a") as output:
        output.write(json.dumps({"kind": "import", "cwd": str(Path.cwd()),
                                 "value": VALUE}) + "\\n")
'''


DIRECT_TEST = '''import json
import os
from pathlib import Path
import subprocess
import unittest
from scripts.sample import item

class ChangedValueTests(unittest.TestCase):
    def test_changed_value(self):
        self.assertEqual(item.VALUE, "after")
        self.assertEqual(os.environ["HERDR_BIN"], ''' + repr(MISSING_HERDR_BIN) + ''')
        for name in ("PYTHONUNBUFFERED", "REFUSAL_WATCH_INVENTORY", "STAFF_OPERATION_FD"):
            self.assertNotIn(name, os.environ)
        self.assertIn("BUILDLOG_DIR", os.environ)
        cwd = Path.cwd()
        row = {"kind": "test", "module": __name__.rsplit(".", 1)[-1], "package_module": __name__,
               "cwd": str(cwd), "slot_git": (cwd / ".git").is_file()}
        if os.environ.get("FAST_TRACK_TEST_RECORD_GIT"):
            row["branch"] = subprocess.check_output(
                ["git", "branch", "--show-current"], text=True, timeout=__HANG_GUARD__).strip()
            row["common"] = subprocess.check_output(
                ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                text=True, timeout=__HANG_GUARD__).strip()
        with Path(os.environ["FAST_TRACK_TEST_EVENTS"]).open("a") as output:
            output.write(json.dumps(row) + "\\n")
'''.replace("__HANG_GUARD__", str(TEST_HANG_GUARD_SECS))


FIXTURE_GATE_RUNNER = '''import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from unittest.mock import patch

from scripts.aws_target import cloud_gate, cloud_gate_run
from scripts.build_queue import admission_client, admission_wire, placement
from scripts.production import gate
from scripts.production.gate_modules import FAST_TRACK_IMPORTS, read_import_paths
from scripts.test_times.gate_record import NoGateTimeLimit

def placement_status(episode, attempt):
    assignment = admission_wire.read_assignment(Path(os.environ["BUILDLOG_PLACEMENT_FILE"])).assignment
    assert (episode, attempt) == (assignment.episode, assignment.attempt)
    return admission_wire.PlacementStatusReply(admission_wire.KnownPlacementStatus(
        assignment, placement.CurrentAssignment(), placement.NoProviderClaim()))

def run_guest(repo, *, assignment, selected, mode, module_time_limit_s, **options):
    destination = assignment.destination
    assert destination.target == "claude-aws"
    control = Path(os.environ["FAST_TRACK_TEST_CONTROL"])
    request = cloud_gate_run.prepare_request(repo, control / "aws-request",
                                         mode, module_time_limit_s, selected=selected)
    assert request.get("imports", []) == json.loads(os.environ.get(FAST_TRACK_IMPORTS, "[]"))
    with Path(os.environ["FAST_TRACK_TEST_EVENTS"]).open("a") as output:
        output.write(json.dumps({"kind": "gate", "cwd": str(repo),
                                 "modules": [name.removeprefix("scripts/") for name in request["modules"]],
                                 "imports": request.get("imports", []), "commit": request["commit"],
                                 "target": destination.target, "provider": destination.provider}) + "\\n")
    if (control / "stall-gate").exists():
        return stall_gate(repo, control)
    run = gate.run_suites(repo, mode=mode, machine=gate.WholeMachine(),
                          selected=gate.SelectedModules(tuple(request["modules"])),
                          imports=read_import_paths(request.get("imports", [])),
                          module_time_limit_s=request["module_time_limit_s"],
                          time_limit=NoGateTimeLimit("the fixture has no gate history"))
    cloud_gate.validate_run_modules(run, request)
    return run

def stall_gate(repo, control):
    def record_term(number, frame):
        (control / "gate-received-term").touch()

    signal.signal(signal.SIGTERM, record_term)
    worker = (
        "import ctypes, os, signal, sys; from pathlib import Path; "
        "ctypes.CDLL(None).prctl(1, 0, 0, 0, 0); "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "signal.alarm(int(os.environ['FAST_TRACK_FIXTURE_ALARM_SECS'])); "
        "Path(sys.argv[1]).write_text(str(os.getpid())); signal.pause()"
    )
    subprocess.Popen([sys.executable, "-c", worker, str(control / "gate-group.pid")],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    job = gate.start_gate_job("sample", repo / "scripts/sample/test_item.py",
                              [sys.executable, "-c", worker, str(control / "module-group.pid")],
                              repo, dict(os.environ), control / "stalled-module.log")
    job.process.wait()
    raise AssertionError("The gate outlasted its cleanup limit")

cloud_gate_run.route = run_guest
with patch.object(admission_client, "placement_status", side_effect=placement_status):
    raise SystemExit(gate.main())
'''


GATE_FIXTURE = f'''import os
import sys

checkout = os.getcwd()
os.chdir({str(REPOSITORY)!r})
shim = {str(REPOSITORY / "scripts/lib/py")!r}
os.execv(shim, [shim, "-c", {FIXTURE_GATE_RUNNER!r}, "--repo", checkout, *sys.argv[1:]])
'''


def fixture_cli(*arguments: str, real_gate: bool = False) -> list[str]:
    launcher = f"""import sys
sys.path.insert(0, {str(REPOSITORY)!r})
from scripts.production import fast_track
"""
    if real_gate:
        launcher += "raise SystemExit(fast_track.main())"
    else:
        # The concurrent restore case starts its second CLI outside FastTrackFixture.command.
        launcher += """
from scripts.production.checkpoint_run_test_support import fork_fast_checks
with fork_fast_checks():
    raise SystemExit(fast_track.main())
"""
    return [sys.executable, "-IB", "-c", launcher, *arguments]


CHECK_FIXTURE_STARTUP = '''import os
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

if Path(sys.argv[0]).name == "fast_track.py" and sys.argv[1:2] == ["check-gate"]:
    from scripts.build_queue import first_step
    from scripts.production.fast_track_check_test_support import fixture_gate_recovery, fixture_queue

    fixture = ExitStack()
    fixture.enter_context(fixture_queue())
    fixture.enter_context(fixture_gate_recovery())
    reason = Path(os.environ["FAST_TRACK_TEST_CONTROL"]) / "refuse-placement"
    if reason.exists():
        fixture.enter_context(patch.object(first_step, "gate_targets", side_effect=first_step.FirstStepRefused(reason.read_text())))
'''


class ForkedCheck(ForkLeader):
    """Keep the leader until the fixture can stop the rest of its group."""

    @contextmanager
    def exit_watch(self) -> Generator[Callable[[float], None]]:
        if self.returncode is None:
            with process_group.watch_process_exit(self.pid, self.args) as watch:
                yield watch
        else:
            yield lambda timeout: None

    @override
    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            with self.exit_watch() as watch:
                watch(float("inf") if timeout is None else timeout)
            self.send_group_signal(signal.SIGKILL)
            return super().wait(float("inf"))
        return self.returncode

    def poll(self) -> int | None:
        with suppress(subprocess.TimeoutExpired):
            return self.wait(0)
        return None

    def send_signal(self, signum: int) -> None:
        if self.returncode is None:
            with suppress(ProcessLookupError):
                os.kill(self.pid, signum)

    def send_group_signal(self, signum: int) -> None:
        if self.returncode is None:
            with suppress(ProcessLookupError):
                process_group.send_process_group(self.pid, signum)

    def terminate(self) -> None:
        self.send_signal(signal.SIGTERM)

    def kill(self) -> None:
        self.send_signal(signal.SIGKILL)

    def stop(self, grace: float) -> None:
        self.send_group_signal(signal.SIGTERM)
        with suppress(subprocess.TimeoutExpired):
            _ = self.wait(grace)
        self.close()

    def close(self) -> None:
        if self.returncode is None:
            self.send_group_signal(signal.SIGKILL)
            _ = self.wait(TEST_HANG_GUARD_SECS)


def run_fixture_gate() -> None:
    os.chdir(REPOSITORY)
    exec(FIXTURE_GATE_RUNNER, {"__name__": "__main__"})


def run_fixture_check() -> int:
    # A fork leaves the test command in procfs. Supply the actual check arguments for this PID only.
    owner = os.getpid()
    argv = sys.argv.copy()
    read = build_steps.process_arguments

    def arguments(process: Path) -> list[str]:
        return argv if process.name == str(owner) else read(process)

    with patch.object(build_steps, "process_arguments", arguments):
        startup: dict[str, object] = {"__name__": "sitecustomize"}
        exec(CHECK_FIXTURE_STARTUP, startup)
        with cast(ExitStack, startup["fixture"]):
            return fast_track.main()


def fork_check(main: Callable[[], int | None], argv: Sequence[str], folder: Path,
               environment: Mapping[str, str], descriptors: tuple[int, ...]) -> ForkedCheck:
    def child() -> int | None:
        _reset_publisher()
        _restore_bindings(_GATE_BINDINGS)
        with production_paths(os.environ):
            return Context().run(main)

    # invoke_cli captures Python output in memory. The real commands inherit descriptors 0, 1 and 2.
    with (open(0, closefd=False) as stdin, open(1, "w", closefd=False) as stdout,
          open(2, "w", closefd=False) as stderr):
        streams = GroupStreams(stdin, stdout, stderr, descriptors)
        leader = forked_main(child, argv, environment, folder, group=streams)
    return ForkedCheck(leader.pid, leader.args)


@contextmanager
def fork_fast_checks() -> Generator[None]:
    for name in ("aws_target.cloud_gate", "aws_target.cloud_gate_run", "build_queue.admission_client",
                 "build_queue.admission_wire", "build_queue.placement", "production.gate_modules", "test_times.gate_record"):
        _ = importlib.import_module("scripts." + name)
    launch = process_supervisor.launch

    def start(command: Sequence[str], **options: object) -> object:
        words = list(command)
        if words[:3] == [str(REPOSITORY / "scripts/lib/py"), str(COMMAND), "check-gate"]:
            main, argv, folder = run_fixture_check, words[1:], Path.cwd()
        elif words[:3] == ["./scripts/lib/py", "scripts/production/gate.py", "--tests-only"] and (
                copies.PREPARED_GATE_FD in cast(Mapping[str, str], options.get("env", {}))):
            folder = cast(Path, options["cwd"])
            main, argv = run_fixture_gate, ["-c", "--repo", str(folder), *words[2:]]
        else:
            return cast(Callable[..., object], launch)(command, **options)
        return fork_check(main, argv, folder, cast(Mapping[str, str], options["env"]),
                          cast(tuple[int, ...], options["pass_fds"]))

    with patch.object(process_supervisor, "launch", start):
        yield


CHECK_PROBE = '''import fcntl
import json
import os
from pathlib import Path
import subprocess

with Path(os.environ["FAST_TRACK_TEST_LOCK"]).open("a") as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held = False
    except BlockingIOError:
        held = True
with Path(os.environ["FAST_TRACK_TEST_EVENTS"]).open("a") as output:
    output.write(json.dumps({"kind": "check",
                             "cwd": str(Path.cwd()), "cache": str(Path("target").resolve()), "lock_held": held}) + "\\n")
control = Path(os.environ["FAST_TRACK_TEST_CONTROL"])
move = control / "move-origin"
if move.exists():
    move.unlink()
    subprocess.run(["git", "-C", str(control / "writer"), "push", "origin", "HEAD:main"], check=True, timeout=__HANG_GUARD__)
edit = control / "index-edit.json"
if edit.exists():
    change = json.loads(edit.read_text())
    edit.unlink()
    checkout = Path(change["repo"])
    target = checkout / change["path"]
    published = target.read_bytes()
    target.write_text(change["content"])
    subprocess.run(["git", "-C", str(checkout), "add", "--", change["path"]], check=True, timeout=__HANG_GUARD__)
    target.write_bytes(published)
    subprocess.run(["git", "-C", str(checkout), "gc", "--prune=now"], check=True, timeout=__HANG_GUARD__)
'''.replace("__HANG_GUARD__", str(TEST_HANG_GUARD_SECS))


TYPE_TOOL = '''#!/usr/bin/env python3
import os
from pathlib import Path

with Path(os.environ["FAST_TRACK_TEST_EVENTS"]).open("a") as output:
    output.write('{"kind":"types"}\\n')
print("1 error, 0 warnings, 0 notes")
raise SystemExit(1)
'''


GIT_ARGUMENTS = '''operation=
destination=
checkout=
previous=
for argument do
    if [ -z "$operation" ]; then
        case "$previous" in
            -C) checkout=$argument; previous=; continue ;;
            -c) previous=; continue ;;
        esac
        case "$argument" in
            -C|-c) previous=$argument ;;
            -*) ;;
            *) operation=$argument ;;
        esac
    else
        case "$argument" in
            HEAD:main|*:refs/heads/main) destination=main ;;
        esac
    fi
done
'''


INTERRUPTED_GIT = '''#!/bin/sh
# Use the real Git process unless this command needs an interruption event.
''' + GIT_ARGUMENTS + '''
point=
marker="$FAST_TRACK_TEST_CONTROL/stop-git"
if [ -f "$marker" ]; then IFS= read -r point < "$marker" || :; fi
stop=
case "$point:$operation:$destination" in
    *-push:push:main|*-restore:restore:*) stop=yes ;;
esac
if [ -n "$stop" ]; then
    rm "$marker"
    printf '%s' "$checkout" > "$FAST_TRACK_TEST_CONTROL/stopped-copy"
    case "$point" in
        before-*) kill -KILL "$PPID"; exit 0 ;;
    esac
fi
ready=${FAST_TRACK_PAUSE_COMMIT:-}
pause=
if [ "$operation" = commit ] && [ -n "$ready" ] && [ ! -f "$ready" ]; then pause=yes; fi
set -- "$FAST_TRACK_REAL_GIT" "$@"
if [ -z "$stop$pause" ]; then
    exec "$@"
fi
"$@" || exit
if [ -n "$pause" ]; then
    : > "$ready"
    cat "$FAST_TRACK_COMMIT_RELEASE" > /dev/null
fi
if [ -n "$stop" ]; then kill -KILL "$PPID"; fi
'''


FETCH_RACE_GIT = '''#!/bin/sh
''' + GIT_ARGUMENTS + '''
if { [ "$checkout" = "$FAST_TRACK_FETCH_DIRECTOR" ] && [ "$operation" = fetch ] && [ "$#" -eq 5 ] && [ "$4" = origin ] && [ "$5" = main ]; } ||
   { [ "$operation" = push ] && [ "$destination" = main ]; }; then
    exec "$FAST_TRACK_FETCH_LOGIC" "$@"
fi
exec "$FAST_TRACK_REAL_GIT" "$@"
'''


FETCH_RACE_LOGIC = '''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import subprocess
import sys

args = sys.argv[1:]
git = [os.environ["FAST_TRACK_REAL_GIT"]]
control = Path(os.environ["FAST_TRACK_TEST_CONTROL"])
director = Path(os.environ["FAST_TRACK_FETCH_DIRECTOR"])
lock = Path(os.environ["FAST_TRACK_FETCH_LOCK"])
plan = json.loads((control / "fetch-plan.json").read_text())
armed = control / "fetch-armed"
events = control / "fetch-events.jsonl"
in_director = args[:2] == ["-C", str(director)]
is_fetch = in_director and args[2:] == ["fetch", "origin", "main"]
if is_fetch and (armed.exists() or plan["point"] == "before-push"):
    rows = events.read_text().splitlines() if events.exists() else []
    failure = plan["failures"][len(rows)] if len(rows) < len(plan["failures"]) else ""
    if failure == "lock":
        if not rows:
            subprocess.run([*git, "-C", str(director),
                            "update-ref", "refs/remotes/origin/main", "HEAD^"],
                           check=True, timeout=__HANG_GUARD__)
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.touch()
    if failure == "other":
        result = subprocess.CompletedProcess(args, 128, "", "fatal: fixture fetch transport failed\\n")
    else:
        result = subprocess.run([*git, *args],
                                capture_output=True, text=True, check=False, timeout=__HANG_GUARD__)
    with events.open("a") as output:
        output.write(json.dumps({"returncode": result.returncode, "stderr": result.stderr}) + "\\n")
    if failure == "lock" and not plan["persistent"]:
        lock.unlink()
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    sys.exit(result.returncode)
result = subprocess.run([*git, *args], check=False, timeout=__HANG_GUARD__)
if "push" in args and any(arg == "HEAD:main" or arg.endswith(":refs/heads/main") for arg in args) and result.returncode == 0:
    armed.touch()
sys.exit(result.returncode)
'''.replace("__HANG_GUARD__", str(TEST_HANG_GUARD_SECS))


def git_operation(command: Sequence[str]) -> str:
    """Name the Git operation as GIT_ARGUMENTS does: the first word after the global options."""
    skip = False
    for argument in command[1:]:
        if skip:
            skip = False
        elif argument in ("-C", "-c"):
            skip = True
        elif not argument.startswith("-"):
            return argument
    return ""


@dataclass(frozen=True)
class GitShim:
    """A shell shim and the Git operations it can change. Every other Git call starts Git directly."""
    path: Path
    operations: frozenset[str]

    @contextmanager
    def routed(self) -> Generator[None]:
        original = cast(Callable[..., object], subprocess.Popen)

        def launch(command: object, *arguments: object, **options: object) -> object:
            words = [str(word) for word in cast(list[object], command)] if isinstance(command, list) else []
            if words[:1] == ["git"] and git_operation(words) in self.operations:
                command = [str(self.path), *words[1:]]
            return original(command, *arguments, **options)

        with patch.object(subprocess, "Popen", side_effect=launch):
            yield


class FastTrackFixture(MergeCheckpointFixture):
    production_name: str = "example"
    fixture_common_directory: ClassVar[Path]
    fixture_initial_main: ClassVar[str]

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.config: Path = Path()
        self.records_dir: Path = Path()
        self.events_path: Path = Path()
        self.control: Path = Path()
        self.settings: dict[str, object] = {}
        self.common_directory: Path = Path()
        self.initial: str = ""
        self.git_shim: GitShim | None = None

    @override
    def build_fixture(self) -> None:
        super().build_fixture()
        for path, content in {
            "scripts/__init__.py": "", "scripts/sample/__init__.py": "",
            "scripts/lib/py": (REPOSITORY / "scripts/lib/py").read_text(),
            "scripts/sample/item.py": MODULE,
            "scripts/sample/check_probe.py": CHECK_PROBE,
            "scripts/sample/note.txt": "before\n",
            "scripts/production/add_unit.py": "VALUE = 'staff writer'\n",
            "scripts/production/staff.py": "VALUE = 'staff'\n",
            "scripts/sample/bridge.py": "from scripts.production.add_unit import VALUE\n",
            **{f"folder/file{number}.txt": "before\n" for number in range(6)},
            "scripts/sample/test_item.py": DIRECT_TEST,
            "scripts/sample/test_item_extra.py": DIRECT_TEST + '''
    def test_second_function(self) -> None:
        with Path(os.environ["FAST_TRACK_TEST_EVENTS"]).open("a") as output:
            output.write('{"kind":"second-test"}\\n')
''',
            "scripts/sample/test_unrelated.py": "raise AssertionError('full suite ran')\n",
            "scripts/sample/retired.py": "VALUE = 'unused'\n",
            "scripts/sample/test_retired.py": '''import os
from pathlib import Path
from threading import Event
import unittest

class RetiredTests(unittest.TestCase):
    def test_slow_check(self):
        Path(os.environ["FAST_TRACK_TEST_CONTROL"], "test-started").touch()
        Event().wait(60)
''',
            "scripts/production/gate.py": GATE_FIXTURE,
        }.items():
            self.write(self.checkout, path, content)
        from scripts.aws_target.cloud_gate_test_support import fixture_pack

        _ = fixture_pack(Path(self.env["HOME"]) / ".local/state/build-targets/aws", repo=self.checkout)
        copy_test_runner(self.checkout)
        (self.checkout / "scripts/lib/py").chmod(0o755)
        _ = self.git("add", ".")
        _ = self.git("commit", "-m", "fast-track fixture modules")
        _ = self.git("push", "origin", "HEAD:main", "HEAD:production")
        _ = self.git("reset", "--hard", "production", cwd=self.unit)
        _ = self.git("merge", "--ff-only", "production", cwd=self.promote)
        type(self).fixture_common_directory = Path(self.git(
            "rev-parse", "--path-format=absolute", "--git-common-dir", cwd=self.unit))
        type(self).fixture_initial_main = self.git("rev-parse", "refs/heads/main", cwd=self.origin)

    @override
    def setUp(self) -> None:
        super().setUp()
        self.common_directory = self.fixture_common_directory
        self.initial = self.fixture_initial_main
        # SIGKILL bypasses the child context, so the test owns its temporary parent.
        self.env["TMPDIR"] = self.enterContext(tempfile.TemporaryDirectory())
        self.env["GATE_STATE_DIR"] = str(self.root / "gate-state")
        (self.root / "gates").mkdir(exist_ok=True)
        self.config = self.root / "config/fast_track.conf"
        self.pin_configuration()
        self.records_dir = self.root / "fast-track-state"
        self.events_path = self.root / "fast-track-events.jsonl"
        self.control = self.root / "fast-track-control"
        self.control.mkdir()
        startup = self.control / "startup"
        startup.mkdir()
        self.write(startup, "sitecustomize.py", CHECK_FIXTURE_STARTUP)
        self.env.update({
            "GATE_BASEDPYRIGHT": "basedpyright", "UNIT_HISTORY_DIR": str(self.root / "history"),
            "FAST_TRACK_STATE_DIR": str(self.records_dir),
            "FAST_TRACK_TEST_EVENTS": str(self.events_path), "FAST_TRACK_TEST_CONTROL": str(self.control),
            "FAST_TRACK_TEST_LOCK": str(self.common_directory / "main-push.lock"),
            "GATE_BASEDPYRIGHT": str(self.bin / "basedpyright"),
            "PYTHONPATH": os.pathsep.join(filter(None, (str(startup), self.env.get("PYTHONPATH", "")))),
        })
        _ = self.env.pop("FAST_TRACK_TEST_RECORD_GIT", None)
        self.settings = {
            "max_changed_lines": 100, "max_files": 10,
            "check_time_limit_seconds": 120,
            "max_push_attempts": 2, "fetch_lock_attempts": 3, "fetch_lock_wait_seconds": 0,
            "refused_paths": ["scripts/production/add_unit.py", "scripts/production/gate.py",
                              "scripts/production/staff.py", "scripts/agents/*.py", "private-hooks/", "**/staff.json"],
        }
        self.save_config()
        self.executable(self.bin / "basedpyright", TYPE_TOOL)

    def enable_promotion(self) -> None:
        self.promotions: str = str(self.promote) + ", mac " + str(self.root / "mac-installed")
        self.production_doc()

    def pin_configuration(self) -> None:
        config = self.config.parent
        self.env.update(config_environment(config), USER_ZONE="UTC")
        _ = (config / "build_folders.conf").write_text(
            f"""# whole: 1..
names.suffix_length=8
# whole: 1..64
names.repository_key_length=8
names.suffix_characters=abcdefghijklmnopqrstuvwxyz0123456789_
roots.system={self.root / 'system'}
roots.build={self.root / 'build'}
roots.temporary=${{TMPDIR}}/builds
roots.scratch={self.root / 'scratch'}
roots.copies={self.root / 'copies'}
roots.workspace={self.root / 'workspaces'}
roots.session={self.root / 'session'}
patterns.tool={{purpose}}{{suffix}}
patterns.legacy-unique={{purpose}}{{suffix}}
patterns.named={{showrunner}}-{{unit}}/{{work}}-{{purpose}}
# range: 0.001..60
locks.probe_wait_seconds=0.25
# range: 0.001..1
locks.probe_retry_seconds=1
""",
        )
        _ = write_config_fixture(config / "copies.conf",
            f"""remote_registry={self.root / 'remote-mirrors'}
wait_seconds=0.01
git_timeout_seconds=10
guard_timeout_seconds=10
guard_choice_limit=32
owner.verify=verify
""",
        )
        _ = write_config_fixture(config / "build_targets.conf", """\
targets=claude-aws,mac-linux,natedev
enabled.claude-aws=on
lanes.claude-aws.claude_commands=1
enabled.natedev=off
lanes.natedev.claude_commands=0
enabled.mac-linux=off
""")
        _ = write_config_fixture(config / "build_steps.conf", "names.fast-track=fast track\n")
        _ = (config / "main_push_lock.conf").write_text("# whole: 1..\nrecord_days=14\n")

    def save_config(self) -> None:
        lines: list[str] = []
        for key, value in self.settings.items():
            rendered = (" ".join(cast(list[str], value))
                        if isinstance(value, list) else
                        str(value) if key == "refused_paths" else json.dumps(value))
            lines.append(f"{FAST_TRACK_LIMITS[key]}{key} = {rendered}\n")
        _ = self.config.write_text("".join(lines))

    def build_folder_state(self, path: Path) -> build_folders.BuildFolderState:
        with patch.dict(os.environ, {"CONF_DIR": self.env["CONF_DIR"]}):
            return build_folders.build_folder_state(path)

    def command(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        if process_boundary_for_case(self):
            return managed_run(fixture_cli(*arguments, real_gate=True), cwd=self.unit, env=self.env,
                               timeout=TEST_HANG_GUARD_SECS)
        if (self.control / "stop-git").exists():
            return self.interrupted_command(arguments)
        return self.invoke_command(arguments)

    def interrupted_command(self, arguments: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        """Keep the SIGKILL boundary while the child reuses loaded CLI imports."""
        with tempfile.TemporaryFile(mode="w+") as stdout, tempfile.TemporaryFile(mode="w+") as stderr:
            def execute() -> None:
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    result = self.invoke_command(arguments)
                    _ = stdout.write(result.stdout)
                    _ = stderr.write(result.stderr)
                    stdout.flush()
                    stderr.flush()
                    raise SystemExit(result.returncode)

            child = multiprocessing.get_context("fork").Process(target=execute)
            try:
                child.start()
                child.join(TEST_HANG_GUARD_SECS)
                status = child.exitcode
                if status is None:
                    raise subprocess.TimeoutExpired([str(COMMAND), *arguments], TEST_HANG_GUARD_SECS)
            finally:
                if child.pid is not None and child.is_alive():
                    child.kill()
                    child.join()
                child.close()
            _ = stdout.seek(0)
            _ = stderr.seek(0)
            return subprocess.CompletedProcess([sys.executable, str(COMMAND), *arguments],
                                               status, stdout.read(), stderr.read())

    def invoke_command(self, arguments: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        """Run the CLI with the fixture environment and real Git commands."""
        args = list(arguments)
        routed = self.git_shim.routed() if self.git_shim is not None else nullcontext()
        with LauncherHangGuard("fast-track CLI").protect(), routed, fork_fast_checks():
            return invoke_cli(fast_track, lambda: fast_track.main(args), args, self.env, self.unit)

    def fast_track(self, *paths: str) -> subprocess.CompletedProcess[str]:
        return self.command("--unit", "alpha", "--production", self.production_name,
                            "--why", "List 1: repair the sample", *(paths or ("scripts/sample/item.py",)))

    def change_module(self) -> None:
        self.write(self.unit, "scripts/sample/item.py", MODULE.replace('VALUE = "before"', 'VALUE = "after"'))

    def observations(self, kind: str) -> list[dict[str, object]]:
        if not self.events_path.exists():
            return []
        return [row for line in self.events_path.read_text().splitlines()
                if (row := cast(dict[str, object], json.loads(line)))["kind"] == kind]

    def records(self) -> list[dict[str, object]]:
        path = self.records_dir / "records.jsonl"
        return [cast(dict[str, object], json.loads(line)) for line in path.read_text().splitlines()] if path.exists() else []

    def assert_refused(self, result: subprocess.CompletedProcess[str], detail: str = "") -> None:
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(detail, result.stdout + result.stderr)
        self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=self.origin), self.initial)
        self.assertEqual(self.records(), [])

    def move_main_during_check(self) -> str:
        writer = self.control / "writer"
        _ = self.git("clone", "-b", "main", str(self.origin), str(writer), cwd=self.root)
        _ = self.git("config", "maintenance.auto", "false", cwd=writer)
        _ = self.git("config", "user.name", "Concurrent Writer", cwd=writer)
        _ = self.git("config", "user.email", "writer@example.invalid", cwd=writer)
        self.write(writer, "concurrent.txt", "another fix\n")
        _ = self.git("add", ".", cwd=writer)
        _ = self.git("commit", "-m", "concurrent fix", cwd=writer)
        _ = (self.control / "move-origin").touch()
        return self.git("rev-parse", "HEAD", cwd=writer)

    def interrupt_git(self, point: str) -> None:
        real_git = shutil.which("git", path=self.env["PATH"])
        self.assertIsNotNone(real_git)
        self.env["FAST_TRACK_REAL_GIT"] = str(real_git)
        shim = self.bin / "interrupted-git"
        self.executable(shim, INTERRUPTED_GIT)
        self.git_shim = GitShim(shim, frozenset({"push", "restore"}))
        _ = (self.control / "stop-git").write_text(point)

    def arrange_fetch_failures(self, point: str, failures: list[str], *, persistent: bool = False) -> Path:
        real_git = shutil.which("git", path=self.env["PATH"])
        self.assertIsNotNone(real_git)
        common = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=self.unit))
        lock = common / "refs/remotes/origin/main.lock"
        self.env.update(FAST_TRACK_REAL_GIT=str(real_git), FAST_TRACK_FETCH_DIRECTOR=str(self.unit),
                        FAST_TRACK_FETCH_LOCK=str(lock))
        _ = (self.control / "fetch-plan.json").write_text(json.dumps({
            "point": point, "failures": failures, "persistent": persistent,
        }))
        logic = self.bin / "fetch-race.py"
        self.executable(logic, FETCH_RACE_LOGIC)
        self.env["FAST_TRACK_FETCH_LOGIC"] = str(logic)
        shim = self.bin / "fetch-race-git"
        self.executable(shim, FETCH_RACE_GIT)
        self.git_shim = GitShim(shim, frozenset({"fetch", "push"}))
        return lock

    def director_fetches(self) -> list[dict[str, object]]:
        return [cast(dict[str, object], json.loads(line))
                for line in (self.control / "fetch-events.jsonl").read_text().splitlines()]

    def retry_interrupted_restore(self, point: str) -> None:
        self.enable_promotion()
        self.change_module()
        self.write(self.unit, "scripts/sample/note.txt", "after\n")
        self.interrupt_git(point)
        stopped = self.fast_track("scripts/sample/item.py", "scripts/sample/note.txt")
        self.assertEqual(stopped.returncode, -9, stopped.stdout + stopped.stderr)
        tip = self.git("rev-parse", "refs/heads/main", cwd=self.origin)
        self.assertNotEqual(tip, self.initial)
        self.assertEqual(len(self.records()), 1)
        self.assertEqual((self.unit / "scripts/sample/item.py").read_text(),
                         MODULE if point == "after-restore" else MODULE.replace('VALUE = "before"', 'VALUE = "after"'))
        self.assertEqual((self.unit / "scripts/sample/note.txt").read_text(), "after\n")
        retry = self.fast_track("scripts/sample/item.py", "scripts/sample/note.txt")
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertIn(f"already on main at {tip[:7]}", retry.stdout)
        self.assertEqual((self.unit / "scripts/sample/item.py").read_text(), MODULE)
        self.assertEqual((self.unit / "scripts/sample/note.txt").read_text(), "before\n")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), tip)
        self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=self.origin), tip)
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(len(self.observations("check")), 1)

    def interrupted_module_push(self) -> tuple[str, Path]:
        self.change_module()
        return self.interrupted_push("scripts/sample/item.py")

    def interrupted_push(self, *paths: str) -> tuple[str, Path]:
        self.interrupt_git("after-push")
        stopped = self.fast_track(*paths)
        self.assertEqual(stopped.returncode, -9, stopped.stdout + stopped.stderr)
        tip = self.git("rev-parse", "refs/heads/main", cwd=self.origin)
        attempt, = (self.records_dir / "attempts").glob("*.json")
        return tip, attempt

    def attempt_state(self, path: Path) -> dict[str, object]:
        return cast(dict[str, object], json.loads(path.read_text()))

    def integrate_interrupted_push(self) -> tuple[str, Path]:
        tip, attempt = self.interrupted_module_push()
        _ = self.git("restore", "--staged", "--worktree", "scripts/sample/item.py", cwd=self.unit)
        _ = self.git("fetch", "origin", "main", cwd=self.unit)
        _ = self.git("merge", "--ff-only", "origin/main", cwd=self.unit)
        return tip, attempt

    def assert_unrelated_attempt_does_not_block(self, *, missing_production: bool) -> None:
        tip, attempt = self.interrupted_module_push()
        if missing_production:
            valid_doc = self.doc.with_name("valid-production.md")
            with (self.common_directory / "info/exclude").open("a", encoding="utf-8") as excluded:
                _ = excluded.write(f"\n/{valid_doc.name}\n")
            _ = valid_doc.write_text(self.doc.read_text())
            self.doc.unlink()
            self.doc: Path = valid_doc
            self.production_name = "valid-production"
            from scripts.agents import remote
            from scripts.production import staff
            from scripts.production.staff_test_support import fixture_member, isolated_staff_file
            # The document is on this host, so its showrunner, and through it its change list, is found on any host.
            with isolated_staff_file(Path(self.env["STAFF_FILE"]), self.env):
                _ = fixture_member("showrunner", name=self.production_name,
                                   doc=staff.LiveDoc(remote.local_machine(), valid_doc))
        else:
            _ = self.git("restore", "--staged", "--worktree", "scripts/sample/item.py", cwd=self.unit)
            self.write(self.unit, "local.txt", "unrelated local commit\n")
            _ = self.git("add", "local.txt", cwd=self.unit)
            _ = self.git("commit", "-m", "advance without main", cwd=self.unit)
        self.write(self.unit, "scripts/sample/note.txt", "new note\n")
        result = self.fast_track("scripts/sample/note.txt")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn(attempt.stem, result.stderr)
        self.assertIn("No such file" if missing_production else "overlapping request", result.stderr)
        self.assertEqual(self.attempt_state(attempt)["promoted"], not missing_production)
        self.assertFalse(self.attempt_state(attempt)["restored"])
        self.assertEqual(self.git("show", "main:scripts/sample/note.txt", cwd=self.origin), "new note")
        self.assertEqual({str(row["commit"]) for row in self.records()},
                         {tip, self.git("rev-parse", "main", cwd=self.origin)})

    def close_restore(self, attempt: Path) -> subprocess.CompletedProcess[str]:
        return self.command("--unit", "alpha", "--close-restore", attempt.stem)

    def assert_stalled_gate_recovers(self, state: str) -> None:
        self.env["GATE_STATE_DIR"] = state
        self.env["FAST_TRACK_FIXTURE_ALARM_SECS"] = str(2 * TEST_HANG_GUARD_SECS)
        self.settings["check_time_limit_seconds"] = 20
        self.save_config()
        (self.control / "stall-gate").touch()
        self.change_module()
        result = self.fast_track()
        self.assert_refused(result, "over the fast-track time limit; use the normal path")
        self.assertTrue((self.control / "gate-received-term").exists())
        self.assert_check_process_exited(self.control / "gate-group.pid")
        self.assert_check_process_exited(self.control / "module-group.pid")
        recovery_root = self.unit / state / "active-runs"
        self.assertTrue(recovery_root.is_dir())
        self.assertEqual(list(recovery_root.glob("*/*.json")), [])
        run, = self.observations("gate")
        self.assertEqual((self.control / "copy-state-after-recovery").read_text(), "held")
        self.assertEqual(self.build_folder_state(Path(str(run["cwd"]))), "free")

    def assert_check_process_exited(self, pid_file: Path) -> None:
        self.assertTrue(pid_file.exists(), "the limit must stop a running check")
        pid = int(pid_file.read_text())

        def exited() -> bool:
            try:
                return Path(f"/proc/{pid}/stat").read_text().split(")", 1)[1].split()[0] == "Z"
            except (FileNotFoundError, ProcessLookupError):
                return True

        if not exited():
            try:
                descriptor = os.pidfd_open(pid)
            except ProcessLookupError:
                return
            try:
                readable, _, _ = select.select([descriptor], [], [], TEST_HANG_GUARD_SECS)
                self.assertTrue(readable, "the check descendant survived the limit")
            finally:
                os.close(descriptor)
        self.assertTrue(exited(), "the check descendant survived the limit")


class Killed(BaseException):
    """Leave disk state intact, as a process killed without exception cleanup would."""


class ReviewBaseline(NamedTuple):
    uninterrupted: subprocess.CompletedProcess[str]
    snapshot: Path
    checkpoint: str
    review: Path
    expected: bytes
    merge: str
    tests: list[list[str]]


class CheckpointRerunFixture(MergeCheckpointFixture):
    review_baseline: ClassVar[ReviewBaseline | None] = None

    def review_checkpoint(self, *changes: str, unit: str = "alpha") -> tuple[Path, str]:
        review = Path(self.env["HOME"]) / "rust/hanadocs/change-review/change-review - example.md"
        self.promotions: str = str(self.promote)
        self.production_doc(change_review=review)
        return review, self.dated_checkpoint(f"checkpoint({unit}): change\n\n" + "\n".join(
            f"Change-Review: {change} | image 012345abcdef" for change in changes))

    def save_case(self) -> Path:
        snapshot = self.root.with_name("rerun-seed")
        _ = shutil.copytree(self.root, snapshot)
        self.addCleanup(shutil.rmtree, snapshot)
        self.freeze_merge_date()
        return snapshot

    def freeze_merge_date(self) -> None:
        # Both executions must produce the same merge commit.
        self.env["GIT_COMMITTER_DATE"] = "2026-11-06T12:00:00-05:00"
        self.env["GIT_AUTHOR_DATE"] = self.env["GIT_COMMITTER_DATE"]

    @contextmanager
    def review_publisher(self, fixture: PublisherFixture) -> Generator[None]:
        """Select a fixture for the child to enter after it resets the parent patches."""
        token = _publisher_fixture.set(fixture)
        try:
            yield
        finally:
            _publisher_fixture.reset(token)

    def after_input(self, change: Callable[[Path], object]) -> AbstractContextManager[object]:
        """Change the staff file after the checkpoint reads its unit from that file."""
        staff_file = Path(self.env["STAFF_FILE"])
        read = merge_checkpoint.request_from

        def request_from(args: argparse.Namespace) -> merge_checkpoint.MergeRequest:
            request = read(args)
            _ = change(staff_file)
            return request

        return patch.object(merge_checkpoint, "request_from", side_effect=request_from)

    def restore_case(self, snapshot: Path) -> None:
        shutil.rmtree(self.root)
        _ = shutil.copytree(snapshot, self.root)

    def assert_review_recovered(self, stop: str) -> None:
        cls = type(self)
        self.promotions = str(self.promote)
        baseline = cls.review_baseline
        if baseline is None:
            review, checkpoint = self.review_checkpoint("First change | Open first | First result",
                                                        "Second change | Open second | Second result")
            snapshot = self.save_fixture("review")
        else:
            snapshot, checkpoint, review = baseline.snapshot, baseline.checkpoint, baseline.review
        self.freeze_merge_date()

        def publisher_clock() -> AbstractContextManager[object]:
            stamp = datetime.fromisoformat(os.environ["GIT_COMMITTER_DATE"])
            return patch.object(change_review, "now", return_value=stamp)

        # The parent adds rows before the push. The child resets that patch before it sets its clock.
        _ = self.enterContext(patch.object(change_review, "now",
                                           return_value=datetime.fromisoformat(self.env["GIT_COMMITTER_DATE"])))
        _ = self.enterContext(self.review_publisher(publisher_clock))
        if baseline is None:
            uninterrupted = self.run_checkpoint(checkpoint).process
        else:
            uninterrupted = baseline.uninterrupted
        self.assertEqual(uninterrupted.returncode, 0, uninterrupted.stdout + uninterrupted.stderr)
        if baseline is None:
            baseline = ReviewBaseline(uninterrupted, snapshot, checkpoint, review, review.read_bytes(),
                                      self.git("rev-parse", "HEAD"), self.events("checkpoint-test"))
            cls.review_baseline = baseline
            cls.addClassCleanup(setattr, cls, "review_baseline", None)
        expected, merge, expected_tests = baseline.expected, baseline.merge, baseline.tests
        self.restore_case(snapshot)
        showrunner = self.showrunner_state()
        with patch.object(merge_checkpoint, stop, side_effect=Killed), self.assertRaises(Killed):
            _ = self.run_checkpoint(checkpoint)
        if stop == "tests":
            self.assertFalse(review.exists())
        else:
            self.assert_entries_added(review, merge)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.gate_checkout), merge)
        if stop == "tests":
            self.assertEqual(self.showrunner_state(), showrunner)
            self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), showrunner.head)
        else:
            self.assertEqual(self.git("rev-parse", "HEAD"), merge)
        resumed = self.run_checkpoint(checkpoint).process
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertTrue(review.exists(), "rerun must restore the missing Change-Review rows")
        self.assertEqual(review.read_bytes(), expected)
        self.assertEqual(self.git("rev-parse", "HEAD"), merge)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), merge)
        self.assertEqual(self.events("checkpoint-test"), expected_tests)
        repeated = self.run_checkpoint(checkpoint).process
        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        self.assertNotIn("change review: failed", repeated.stdout)
        self.assertEqual(review.read_bytes(), expected)

    def assert_staff_refusal(self, refused: subprocess.CompletedProcess[str], review: Path,
                             baseline: str, origin: str) -> None:
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("change review: failed", refused.stdout)
        self.assertIn("the staff record is read before the push", refused.stdout)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), origin)
        self.assertEqual(self.git("rev-parse", "HEAD"), baseline)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertFalse(review.exists())
        self.assertEqual(self.events("checkpoint-test"), [])

    def assert_handoff_promotion_recovered(self, failed_promotion: bool) -> None:
        self.promotions = str(self.promote)
        self.production_doc()
        _ = self.child_production()
        checkpoint = self.checkpoint()
        snapshot = self.save_case()
        uninterrupted = self.run_handoff(checkpoint)
        self.assertEqual(uninterrupted.returncode, 0, uninterrupted.stdout + uninterrupted.stderr)
        merge = self.git("rev-parse", "HEAD")
        expected_tests = self.events("checkpoint-test")
        expected_notice = self.events("send.py")
        expected_log = self.log.read_text().split(": ", 1)[1]
        self.restore_case(snapshot)
        if failed_promotion:
            with patch.object(merge_checkpoint, "promote", side_effect=checkpoint_gate.Stop(
                    "promote", "failed", "injected failure", "retry promotion")):
                failed = self.run_handoff(checkpoint)
            self.assertNotEqual(failed.returncode, 0)
        else:
            with patch.object(merge_checkpoint, "promote", side_effect=Killed), self.assertRaises(Killed):
                _ = self.run_handoff(checkpoint)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), merge)
        self.assertNotEqual(self.git("rev-parse", "HEAD", cwd=self.promote), merge)
        self.assertEqual(self.events("send.py"), [])
        result = self.run_handoff(checkpoint)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.promote), merge)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), merge)
        self.assertEqual(self.git("rev-parse", "HEAD"), merge)
        self.assertEqual(self.events("checkpoint-test"), expected_tests)
        self.assertEqual(self.events("send.py"), expected_notice)
        self.assertEqual(self.log.read_text().split(": ", 1)[1], expected_log)
        self.assertEqual(self.events("style_sync.py"), [["notify", "--repo-dir", str(self.checkout),
                                                        "--branch", "production", "--tip", merge]])


class MergeGroupRerunFixture(GroupBatchFixture):
    def _resume_batch(self, *rows: GroupRow) -> subprocess.CompletedProcess[str]:
        commits = {row.commit for row in rows}
        path = self.root / "resumed-batch.txt"
        lines = [member.line for member in self.group().members if not commits or member.row.commit in commits]
        _ = path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result = self.invoke(["--production", "example", "--batch", str(path)])
        self.last_batch_output: str = result.stdout + result.stderr
        return result

    def _three_rows(self) -> tuple[GroupRow, GroupRow, GroupRow]:
        return self.row("alpha", 1), self.row("beta", 2), self.row("delta", 3)

    def _verdict(self, call: GroupGateCall) -> tuple[int, str]:
        return self.red(GROUP_X) if "beta" in call.present else self.red()

    def _check_completed(self, rows: tuple[GroupRow, GroupRow, GroupRow]) -> None:
        alpha, beta, delta = rows
        self.outcomes(alpha=merge_bisect.Outcome.MERGED, beta=merge_bisect.Outcome.SENT_BACK,
                      delta=merge_bisect.Outcome.MERGED)
        self.assert_group_entries(alpha, delta)
        group = self.group()
        self.assertIs(group.step, merge_group_record.Step.DONE)
        returned, = group.returns
        self.assertEqual((returned.row.commit, returned.item), (beta.commit, beta.item))
        with patch.dict("os.environ", {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            results = land_runs.last_results()
        self.assertTrue(results[alpha.commit]["landed"])
        self.assertTrue(results[delta.commit]["landed"])
        self.assertEqual(results[beta.commit]["state"], "returned")

    @staticmethod
    def _stop_at(operation: Callable[..., object], *, after: bool) -> Callable[..., object]:
        def run(*args: object, **kwargs: object) -> None:
            if after:
                _ = operation(*args, **kwargs)
            raise Killed()

        return run

    def _advance_production(self, path: str) -> str:
        folder = self.root / "production-writer"
        _ = self.git("worktree", "add", "--detach", str(folder), self.start)
        self.write(folder, path, "Production change.\n")
        _ = self.git("add", "--", path, cwd=folder)
        _ = self.git("commit", "-m", "Advance production", cwd=folder)
        _ = self.git("push", "origin", "HEAD:production", cwd=folder)
        return self.git("rev-parse", "HEAD", cwd=folder)


class MergeGateCheckpointFixture(MergeGateFixture):
    @override
    def bind_fixture(self, root: Path) -> None:
        super().bind_fixture(root)
        self.environment: dict[str, str] = {
            **fixture_git_environment(root.parent),
            **{key: value for key, value in self.environment.items() if not key.startswith("GIT_")},
            "GIT_CONFIG_SYSTEM": os.devnull,
            "SHOWRUNNER_STATE_DIR": str(Path(self.environment["HOME"]) / ".local/state/showrunner"),
        }

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", self.environment))
        _ = fixture_member("showrunner", name="unrelated")
        _ = fixture_member("showrunner", name="quiet", doc=staff.LiveDoc(remote.local_machine(), self.quiet_production))
        environment = source_environment(self.root / "staff-sources")
        environment["NOTIFIER_STATE_DIR"] = self.environment["NOTIFIER_STATE_DIR"]
        self.environment.update(environment)
        _ = self.enterContext(cast(AbstractContextManager[object], mock.patch.dict(os.environ, environment)))
        _ = self.enterContext(isolated_source_readers())
        # List 2607: the fixture changes go on List items L1 and L2 of this test's List.
        fixture_list_items(self.environment, 1, 2, 3, 4)

    def review_producer(self, doc: Path) -> staff.StaffId:
        """Give the checkpoint unit a private staff record and a `.unit.toml` whose plan names its checkpoints."""
        self.write(self.unit / ".unit.toml", 'plan = "docs/plans/fixture.md"\nresponsibilities = []\n')
        exclude = Path(self.git(self.unit, "rev-parse", "--git-path", "info/exclude"))
        exclude = exclude if exclude.is_absolute() else self.unit / exclude
        self.write(exclude, (exclude.read_text() if exclude.exists() else "") + ".unit.toml\n")
        runner = fixture_member("showrunner", name="fixture-showrunner", runtime_id=staff.caller_identity(),
                                doc=staff.LiveDoc(remote.local_machine(), doc))
        self.environment.update(build_fixture_sessions(runner.current_session))
        self.environment["CLAUDE_CODE_SESSION_ID"] = runner.current_session
        unit = fixture_unit_location(runner, "fixture", self.unit)
        return unit.id

    def install_rollback_prepare_hook(self, body: str) -> Path:
        hook = self.checkout / ".git/hooks/reference-transaction"
        marker = self.checkout / ".git/rollback-prepare"
        # Git runs the hook for each phase of each ref update; sh skips the phases the check ignores.
        program = hook.with_name("reference-transaction.py")
        self.write(hook, f'#!/bin/sh\n[ "$1" = prepared ] || exit 0\nexec {shlex.quote(sys.executable)} '
                   + f'{shlex.quote(str(program))} "$@"\n')
        self.write(program, f'''import sys
from pathlib import Path

rows = [line.split() for line in sys.stdin]
merge = next((old for old, new, ref in rows
              if new == {self.base!r} and ref in ("HEAD", "refs/heads/integration")), "")
if sys.argv[1] != "prepared" or not merge:
    raise SystemExit(0)
Path({str(marker)!r}).write_text(merge)
{body}
''')
        hook.chmod(0o755)
        return marker
