"""Prove the removal boundary of a tool folder claim."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack, redirect_stdout
from enum import Enum
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from typing import cast
import unittest
from unittest import mock

from scripts.lib import build_folder_lock, build_folders, removal_guard
from scripts.lib.build_copies_test_support import write_private_build_roots
from scripts.lib.process_start import Gone, Started, Unreadable, proc_table_start
from scripts.lib.removal_bwrap_test_support import (
    BuildMount, LINUX_CHECKOUT, LINUX_PRIVATE_PATHS, RemovalSandbox, inventory, mac_profile,
)
from scripts.lint import sweep
from scripts.lint.test_removal_bwrap import CANARY, PROBE_OUTSIDE


class ClaimCase(Enum):
    LEFTOVER = "leftover"
    SYMLINK = "symlink"
    NESTED_MOUNT = "nested-mount"
    UNREADABLE_LEASE = "unreadable-lease"
    LIVE_OWNER = "live-owner"
    FOREIGN_OWNER = "foreign-owner"
    HELD_LOCK = "held-lock"
    STAGED_REPLACEMENT = "staged-replacement"
    OWNER_REPLACEMENT = "owner-replacement"


RUN_CLAIM = """
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from scripts.lib.test_build_folders_bwrap import ClaimCase, run_claim

run_claim(Path(sys.argv[2]), ClaimCase(sys.argv[3]), *map(int, sys.argv[4:]))
"""


SETUP_REMOVE = """
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, sys.argv[1])
from scripts.lib import build_copies
from scripts.lib.git_test_support import commit_repository

home = Path.home()
(home / "worktrees").mkdir()
source = home / "rust/proof"
(source / "source.txt").write_text("Tracked work.")
head = commit_repository(source, "Create the fixture", "source.txt")
subprocess.run(["git", "-C", str(source), "update-ref", "refs/remotes/origin/main", head], check=True)

for number, path in enumerate(map(Path, sys.argv[2:4]), start=1):
    with build_copies.take_copy(source, head, showrunner="proof", unit="unit", work="remove",
                                purpose="test", selection=build_copies.ExactCopyRequest(number)) as copy:
        assert copy.path == path, copy.path
    if number == 1:
        (path / "draft.txt").write_text("Uncommitted work.")
    status = subprocess.check_output(["git", "-C", str(path), "status", "--porcelain"], text=True)
    assert status == ("?? draft.txt\\n" if number == 1 else ""), status

verify = Path(sys.argv[4])
verify.parent.mkdir()
script = Path(sys.argv[1]) / sys.argv[5]
claim = subprocess.run([sys.executable, "-B", str(script), "tool", "--tool", "verify",
                        "--parent", str(verify.parent), "--owner-pid", str(os.getpid())],
                       capture_output=True, text=True)
assert claim.returncode == 0, claim.stderr
assert claim.stdout.strip() == str(verify), claim.stdout
"""


def read_guard(candidate: Path) -> removal_guard.RemovalGuard:
    names = removal_guard.KnownNames(frozenset(("proof",)), frozenset(("unit", "moved")))
    return removal_guard.read(build_top=candidate.parents[2], names=names)


def check_refusal(guard: removal_guard.RemovalGuard, path: Path,
                  reason: removal_guard.RefusalReason) -> None:
    try:
        with guard.check(path):
            raise AssertionError(f"the guard approved {path}")
    except removal_guard.Refused as error:
        assert error.reason is reason, error


def check_guard(candidate: Path, case: ClaimCase) -> None:
    guard = read_guard(candidate)
    if case is ClaimCase.SYMLINK:
        check_refusal(guard, candidate, removal_guard.RefusalReason.UNVERIFIED_PATH)
        return
    if case is ClaimCase.NESTED_MOUNT:
        check_refusal(guard, candidate, removal_guard.RefusalReason.MOUNT)
        return
    with guard.check(candidate) as checked:
        checked.recheck()
    if case is ClaimCase.LEFTOVER:
        # Keep the original tree for the tool claim.
        peer = candidate.with_name("guard-proof")
        _ = shutil.copytree(candidate, peer, symlinks=True)
        with guard.check(peer) as checked:
            removal_guard.remove(checked)
        assert not peer.exists()


def _check_missing_pid(pid: int) -> None:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    raise AssertionError(f"fixture process {pid} still exists")


def _lease_owner(case: ClaimCase, foreign_pid: int) -> int:
    if case is ClaimCase.LIVE_OWNER:
        return os.getpid()
    if case is ClaimCase.FOREIGN_OWNER:
        assert foreign_pid > 0
        if sys.platform == "linux":
            assert (Path("/proc") / str(foreign_pid)).stat().st_uid != os.geteuid()
        try:
            os.kill(foreign_pid, 0)
        except PermissionError:
            return foreign_pid
        raise AssertionError("the claim process can signal the foreign lease owner")
    child = subprocess.run([sys.executable, "-B", "-c", "import os; print(os.getpid())"],
                           check=True, capture_output=True, text=True, timeout=10)
    pid = int(child.stdout)
    _check_missing_pid(pid)
    return pid


def _replace_checked_tree(stack: ExitStack, candidate: Path) -> None:
    remove = build_folders.CheckedRemovalTree.remove
    original = candidate.stat()

    def replace_then_remove(tree: build_folders.CheckedRemovalTree, *, repair_access: bool = False) -> None:
        if os.path.samestat(tree.info, original):
            _ = tree.path.rename(tree.path.with_name("original-tree"))
            tree.path.mkdir()
            _ = (tree.path / "replacement").write_text(CANARY)
        remove(tree, repair_access=repair_access)

    _ = stack.enter_context(mock.patch.object(build_folders.CheckedRemovalTree, "remove", replace_then_remove))


def _claim_after_other_owner(candidate: Path) -> None:
    """Let the first claim return to its live owner before the second locks the name."""
    acquire = cast(Callable[..., build_folders.FolderRemovalLease], getattr(build_folders, "_hold_free_lease"))
    command = ["tool", "--tool", candidate.name, "--parent", str(candidate.parent), "--owner-pid", str(os.getpid())]
    claimed = False

    def acquire_after_claim(path: Path, directory: int, stack: ExitStack,
                            **options: object) -> build_folders.FolderRemovalLease:
        nonlocal claimed
        if path == candidate and not claimed:
            claimed = True
            with redirect_stdout(StringIO()) as first:
                assert build_folders.main(command) == 0
            assert first.getvalue().strip() == str(candidate)
            _ = (candidate / "live").write_text(CANARY)
        return acquire(path, directory, stack, **options)

    with mock.patch.object(build_folders, "_hold_free_lease", acquire_after_claim):
        with redirect_stdout(StringIO()) as second:
            assert build_folders.main(command) == 0
    assert claimed
    print(Path(second.getvalue().strip()).name)


def run_claim(candidate: Path, case: ClaimCase, foreign_pid: int = 0) -> None:
    """Run the real claim with the selected fixture state."""
    if case is ClaimCase.NESTED_MOUNT:
        assert not build_folders.may_remove_folder_tree(candidate), f"the mount table allowed removal of {candidate}"
    check_guard(candidate, case)
    lease = build_folders.lease_path(candidate)
    _ = lease.write_text(json.dumps({"pid": _lease_owner(case, foreign_pid)}))
    if case is ClaimCase.OWNER_REPLACEMENT:
        _claim_after_other_owner(candidate)
        return
    probes: list[tuple[int, int, type[BaseException] | None]] = []
    kill = os.kill

    def record_kill(pid: int, signal_number: int, /) -> None:
        try:
            kill(pid, signal_number)
        except BaseException as error:
            probes.append((pid, signal_number, type(error)))
            raise
        probes.append((pid, signal_number, None))

    with ExitStack() as fixture:
        if case is ClaimCase.UNREADABLE_LEASE:
            lease.chmod(0)
            _ = fixture.callback(lease.chmod, 0o600)
            try:
                _ = lease.read_text()
            except PermissionError:
                pass
            else:
                raise AssertionError("the fixture lease is readable")
        if case is ClaimCase.HELD_LOCK:
            lock = fixture.enter_context(candidate.with_suffix(".lock").open("r+"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if case is ClaimCase.STAGED_REPLACEMENT:
            _replace_checked_tree(fixture, candidate)
        if case is ClaimCase.FOREIGN_OWNER:
            _ = fixture.enter_context(mock.patch.object(os, "kill", record_kill))
        try:
            with build_folders.tool_folder(candidate.name, candidate.parent) as claimed:
                print(claimed.name)
                assert not list(claimed.iterdir()), f"{claimed} contains output from the previous claim"
        except build_folders.RemovalTreeChanged:
            if case is not ClaimCase.STAGED_REPLACEMENT:
                raise
            print("replacement refused")
    if case is ClaimCase.FOREIGN_OWNER:
        outcomes = [(number, outcome) for pid, number, outcome in probes if pid == foreign_pid]
        assert any(number == 0 for number, _ in outcomes), f"the claim did not probe foreign lease owner PID {foreign_pid}"
        assert all(outcome is PermissionError for _, outcome in outcomes), (
            f"the claim expected PermissionError for foreign lease owner PID {foreign_pid}, got {outcomes}"
        )


class ToolFolderRemovalFixture(unittest.TestCase):
    def sandbox(self) -> RemovalSandbox:
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="tool-removal-"))).resolve()
        sandbox = RemovalSandbox(root / "fixture")
        sandbox.configure()
        return sandbox

    def canary(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(CANARY)

    def assert_canary(self, path: Path) -> None:
        self.assertTrue(path.is_file(), f"the claim removed {path}")
        self.assertEqual(path.read_text(), CANARY)

    def candidate(self, sandbox: RemovalSandbox) -> Path:
        candidate = sandbox.build / "proof" / "unit" / "proof"
        local = sandbox.host_path(candidate)
        self.canary(local / "old" / "output")
        _ = local.with_suffix(".lock").touch()
        return candidate

    def claim(self, sandbox: RemovalSandbox, candidate: Path,
              case: ClaimCase = ClaimCase.LEFTOVER) -> subprocess.CompletedProcess[str]:
        checkout = sandbox.checkout if sys.platform == "darwin" else LINUX_CHECKOUT
        return self.run_python(sandbox, candidate, RUN_CLAIM, str(checkout), str(candidate), case.value)

    def run_python(self, sandbox: RemovalSandbox, candidate: Path,
                   *arguments: str) -> subprocess.CompletedProcess[str]:
        if sys.platform == "linux" and sandbox.mount is BuildMount.BIND_UNIT:
            with mock.patch.object(RemovalSandbox, "build", candidate.parent):
                return sandbox.python("-c", *arguments)
        return sandbox.python("-c", *arguments)

    def assert_child_ok(self, result: subprocess.CompletedProcess[str]) -> None:
        if result.returncode == 0:
            return
        if result.returncode < 0:
            number = -result.returncode
            try:
                reason = signal.Signals(number).name
            except ValueError:
                reason = f"signal {number}"
        else:
            reason = f"exit {result.returncode}"
        command = shlex.join(cast(list[str], result.args))
        self.fail(f"{reason}: {command}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}")

    def assert_claim(self, result: subprocess.CompletedProcess[str], name: str) -> None:
        self.assert_child_ok(result)
        self.assertEqual(result.stdout.strip(), name)


@unittest.skipUnless(sys.platform in ("linux", "darwin"), "requires Linux or macOS")
class ToolFolderRemovalTests(ToolFolderRemovalFixture):
    @unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
    def test_cli_remove_keeps_numbered_copies_and_removes_the_verify_folder(self) -> None:
        sandbox = self.sandbox()
        outside = sandbox.outside.read_bytes()
        self.assert_child_ok(sandbox.python("-c", PROBE_OUTSIDE, str(sandbox.outside)))
        copies = sandbox.build / "proof/unit"
        dirty = copies / "1"
        clean = copies / "2"
        verify = sandbox.build / "verify-run/verify"
        script = "scripts/lib/build_folders.py"
        self.assert_child_ok(sandbox.python("-c", SETUP_REMOVE, str(LINUX_CHECKOUT),
                                            str(dirty), str(clean), str(verify), script))
        self.canary(sandbox.host_path(verify / "output"))
        before = {root: inventory(sandbox.host_path(root)) for root in LINUX_PRIVATE_PATHS}

        for copy in (dirty, clean):
            with self.subTest(copy=copy):
                result = sandbox.script(script, "remove", str(copy))
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr,
                                 f"build folders: {copy}: Use copies.py remove --copy {copy} for a numbered build copy.\n")
                self.assertTrue(sandbox.host_path(copy).is_dir())
        self.assertEqual(sandbox.host_path(dirty / "draft.txt").read_text(), "Uncommitted work.")

        self.assert_child_ok(sandbox.script(script, "remove", str(verify)))
        self.assertEqual(list(sandbox.host_path(verify.parent).iterdir()), [])
        permitted = (verify, verify.with_suffix(".lock"), build_folders.lease_path(verify))
        for root, entries in before.items():
            with self.subTest(root=root):
                after = inventory(sandbox.host_path(root))
                changes = {root / path for path in entries.keys() | after.keys() if entries.get(path) != after.get(path)}
                self.assertEqual({path for path in changes if not any(path.is_relative_to(p) for p in permitted)}, set())
        self.assertEqual(sandbox.outside.read_bytes(), outside)

    def test_removes_only_the_leftover(self) -> None:
        sandbox = self.sandbox()
        outside = sandbox.outside.read_bytes()
        probe = sandbox.python("-c", PROBE_OUTSIDE, str(sandbox.outside))
        self.assert_child_ok(probe)
        candidate = self.candidate(sandbox)
        local = sandbox.host_path(candidate)
        keep = local.parent / "keep"
        sibling = local.parent / "other-tool" / "output"
        for path in (keep, sibling):
            self.canary(path)
        sibling_lock = sibling.parent.with_suffix(".lock")
        sibling_lock.touch()
        parent = local.parent.stat()
        self.assert_claim(self.claim(sandbox, candidate), candidate.name)
        self.assertFalse(local.exists())
        self.assertFalse(local.with_suffix(".lock").exists())
        self.assertFalse(build_folders.lease_path(local).exists())
        self.assertTrue(os.path.samestat(parent, local.parent.stat()))
        self.assert_canary(keep)
        self.assert_canary(sibling)
        self.assertTrue(sibling_lock.is_file())
        self.assertEqual(sandbox.outside.read_bytes(), outside)

    def test_mac_profile_limits_writes_and_protects_the_test_root(self) -> None:
        self.assertEqual(mac_profile(Path("/private/tmp/tool removal/fixture")), (
            "(version 1)\n"
            "(allow default)\n"
            "(deny network*)\n"
            "(deny file-write*)\n"
            '(allow file-write* (subpath "/private/tmp/tool removal/fixture") (literal "/dev/null"))\n'
            '(deny file-read-data (subpath "/private/tmp/tool removal"))\n'
            '(allow file-read-data (subpath "/private/tmp/tool removal/fixture"))\n'
        ))

    def test_keeps_a_symlink_at_the_tool_name(self) -> None:
        sandbox = self.sandbox()
        candidate = sandbox.build / "proof" / "unit" / "proof"
        local = sandbox.host_path(candidate)
        local.parent.mkdir(parents=True)
        target = sandbox.build / "other-tool"
        keep = sandbox.host_path(target / "output")
        self.canary(keep)
        local.symlink_to(target, target_is_directory=True)
        self.assert_claim(self.claim(sandbox, candidate, ClaimCase.SYMLINK), "proof-2")
        self.assertEqual(local.readlink(), target)
        self.assert_canary(keep)

    def test_does_not_follow_a_symlink_inside_the_leftover(self) -> None:
        sandbox = self.sandbox()
        candidate = self.candidate(sandbox)
        local = sandbox.host_path(candidate)
        target = sandbox.build / "other-tool"
        keep = sandbox.host_path(target / "output")
        self.canary(keep)
        (local / "link").symlink_to(target, target_is_directory=True)
        self.assert_claim(self.claim(sandbox, candidate), candidate.name)
        self.assertFalse(local.exists())
        self.assert_canary(keep)

    def test_second_claim_keeps_the_first_claim_live_owner(self) -> None:
        sandbox = self.sandbox()
        candidate = self.candidate(sandbox)
        result = self.claim(sandbox, candidate, ClaimCase.OWNER_REPLACEMENT)
        self.assert_claim(result, "proof-2")
        self.assert_canary(sandbox.host_path(candidate / "live"))

    def test_keeps_a_replacement_at_the_checked_staging_name(self) -> None:
        sandbox = self.sandbox()
        candidate = self.candidate(sandbox)
        result = self.claim(sandbox, candidate, ClaimCase.STAGED_REPLACEMENT)
        self.assert_claim(result, "replacement refused")
        parent = sandbox.host_path(candidate.parent)
        self.assert_canary(parent / "original-tree" / "old" / "output")
        staged = [path for path in parent.glob(".removing-*") if path.is_dir()]
        self.assertEqual(len(staged), 1, result.stdout + result.stderr)
        [replacement] = staged
        self.assert_canary(replacement / "replacement")

    def assert_kept(self, case: ClaimCase) -> None:
        sandbox = self.sandbox()
        candidate = self.candidate(sandbox)
        result = self.claim(sandbox, candidate, case)
        self.assert_claim(result, "proof-2")
        self.assert_canary(sandbox.host_path(candidate / "old" / "output"))

    def test_keeps_a_folder_with_an_unreadable_lease(self) -> None:
        self.assert_kept(ClaimCase.UNREADABLE_LEASE)

    def test_keeps_a_folder_with_a_live_lease_owner(self) -> None:
        self.assert_kept(ClaimCase.LIVE_OWNER)

    def foreign_lease_identity(self, process: Path) -> tuple[str, int]:
        pid = int(process.name)
        identity = proc_table_start(pid, process.parent)
        if isinstance(identity, Gone):
            self.fail(f"Foreign lease owner PID {pid} disappeared")
        if isinstance(identity, Unreadable):
            self.fail(f"Cannot read the start time for foreign lease owner PID {pid}: {identity.reason}")
        if not isinstance(identity, Started):
            self.fail(f"Foreign lease owner PID {pid} exited")
        try:
            owner = process.stat().st_uid
        except OSError as error:
            self.fail(f"Cannot read the UID for foreign lease owner PID {pid}: {error}")
        return identity.start, owner

    def test_keeps_a_folder_with_a_foreign_lease_owner(self) -> None:
        if sys.platform == "darwin":
            sandbox = self.sandbox()
            candidate = self.candidate(sandbox)
            with self.assertRaises(PermissionError):
                os.kill(1, 0)
            result = self.run_python(sandbox, candidate, RUN_CLAIM, str(sandbox.checkout), str(candidate),
                                     ClaimCase.FOREIGN_OWNER.value, "1")
            self.assert_claim(result, "proof-2")
            self.assert_canary(sandbox.host_path(candidate / "old" / "output"))
            return

        uid = os.geteuid()
        for process in Path("/proc").iterdir():
            if not process.name.isdecimal():
                continue
            try:
                owner = process.stat().st_uid
            except (FileNotFoundError, PermissionError, ProcessLookupError):
                continue
            if owner != uid:
                break
        else:
            self.skipTest("not run: the guest sandbox shows no process of another owner")

        foreign_pid = int(process.name)
        sandbox = self.sandbox()
        candidate = sandbox.host_path(self.candidate(sandbox))
        start, before_owner = self.foreign_lease_identity(process)
        self.assertEqual(before_owner, owner, f"Foreign lease owner PID {foreign_pid} changed UID before the claim")
        result = self.claim_with_host_pids(sandbox, candidate, foreign_pid)
        after_start, after_owner = self.foreign_lease_identity(process)
        self.assertEqual(after_start, start, f"Foreign lease owner PID {foreign_pid} changed start time during the claim")
        self.assertEqual(after_owner, before_owner, f"Foreign lease owner PID {foreign_pid} changed UID during the claim")
        self.assert_canary(candidate / "old" / "output")
        self.assert_claim(result, "proof-2")

    @unittest.skipIf(sys.platform == "darwin", "requires the Linux process table")
    def test_foreign_lease_owner_case_skips_when_no_foreign_process_is_visible(self) -> None:
        processes = [Path("/proc/self"), Path("/proc") / str(os.getpid())]
        with (mock.patch.object(Path, "iterdir", return_value=iter(processes)),
              mock.patch.object(self, "sandbox", side_effect=AssertionError("the claim started")),
              self.assertRaises(unittest.SkipTest) as skipped):
            self.test_keeps_a_folder_with_a_foreign_lease_owner()
        self.assertEqual(str(skipped.exception), "not run: the guest sandbox shows no process of another owner")

    def claim_with_host_pids(self, sandbox: RemovalSandbox, candidate: Path,
                             foreign_pid: int) -> subprocess.CompletedProcess[str]:
        bubblewrap = shutil.which("bwrap")
        self.assertIsNotNone(bubblewrap)
        assert bubblewrap is not None
        templates = " ".join(str(candidate.parents[2].joinpath(*form.value)) for form in removal_guard.Form)
        config = sandbox.host_path(sandbox.home / "config" / "build_folders.conf")
        write_private_build_roots(config, sandbox.fixture, "natedev")
        key = "removal.path_templates.natedev"
        source, replaced = re.subn(rf"(?m)^{re.escape(key)}=.*$", f"{key}={templates}", config.read_text())
        self.assertEqual(replaced, 1)
        _ = config.write_text(source)
        # Keep host PIDs visible. Only the fixture has a writable bind.
        return subprocess.run([
            bubblewrap, "--unshare-user", "--unshare-net", "--unshare-ipc", "--unshare-uts", "--die-with-parent",
            "--ro-bind", "/", "/", "--bind", str(sandbox.fixture), str(sandbox.fixture), "--clearenv",
            "--hostname", "natedev", "--chdir", str(sandbox.fixture),
            "--setenv", "HOME", str(sandbox.host_path(sandbox.home)),
            "--setenv", "CONF_DIR", str(sandbox.host_path(sandbox.home / "config")),
            "--setenv", "CLAUDE_DISABLE_DATACLASS_CODE_CACHE", "1",
            str(Path(sys.executable).resolve()), "-B", "-c", RUN_CLAIM, str(sandbox.checkout), str(candidate),
            ClaimCase.FOREIGN_OWNER.value, str(foreign_pid),
        ], check=False, capture_output=True, text=True, timeout=90)

    def test_keeps_a_folder_with_a_held_lock(self) -> None:
        self.assert_kept(ClaimCase.HELD_LOCK)


HAND_OFF_STAGE = """
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock

if len(sys.argv) > 3:
    os.environ.update(VERIFY_SCRIPT_PIN=sys.argv[1], VERIFY_SCRIPT_REPO=sys.argv[3])
sys.path.insert(0, sys.argv[1])
from scripts.lib import build_folders

calls = []
original = subprocess.run


def run(argv, **options):
    if argv[0] != "systemd-run":
        return original(argv, **options)
    calls.append(list(argv))
    return subprocess.CompletedProcess(argv, 0)


with (mock.patch.object(build_folders, "active_test_run_folder", return_value=None),
      mock.patch.object(subprocess, "run", side_effect=run)):
    with build_folders.tool_folder("copies-source", Path(sys.argv[2]), detached_removal=True) as path:
        (path / "output").write_text("x")
if calls:
    (call,) = calls
    print(json.dumps(call[call.index("--") + 1:]))
else:
    print(json.dumps([]))
"""


STAGE_FAULT = """
import os
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from scripts.lib import build_folders
from scripts.lint import sweep

target = Path(sys.argv[2])
fault = sys.argv[3]


def fail(event, args):
    if event == "os.scandir" and args[0] in (target, str(target)):
        if fault == "unreadable":
            raise PermissionError(target)
        if fault == "disappeared":
            raise FileNotFoundError(target)
    if event == "os.listdir" and fault == "list" and isinstance(args[0], int):
        if os.path.samestat(os.fstat(args[0]), target.stat()):
            raise OSError("child list failed")
    if event == "os.remove" and fault == "unlink" and args[0] == target.name:
        raise PermissionError("lease unlink failed")


sys.addaudithook(fail)
if fault == "list":
    for path, result in build_folders.unfinished_removals(build_folders.build_root()):
        print(path)
elif fault == "unlink":
    sys.exit(sweep.main(["--unused-folders"]))
else:
    for path, form in build_folders.form_folders(build_folders.build_root(), ()):
        print(path)
"""


STOP_AFTER_STAGE = """
from pathlib import Path
import signal
import sys

sys.path.insert(0, sys.argv[1])
from scripts.lib import removal_guard
from scripts.lint import sweep

stage = Path(sys.argv[2])


def stop(event, args):
    if event != "os.rmdir" or args[0] != stage.name:
        return
    folder = Path.home() / removal_guard.LIST_DIRECTORY
    listing = max(folder.glob("*.jsonl"), key=lambda path: path.stat().st_mtime_ns)
    rows = [removal_guard.ListedEntry.parse(line) for line in listing.read_text().splitlines()]
    assert any(row.path == stage and sweep.row_kind(row) is None for row in rows), rows
    signal.raise_signal(signal.SIGTERM)


sys.addaudithook(stop)
sys.exit(sweep.main(["--unused-folders"]))
"""


HOLD_STAGE_LOCK = """
import fcntl
import os
import subprocess
import sys

descriptor = os.open(sys.argv[1], os.O_RDONLY)
fcntl.flock(descriptor, fcntl.LOCK_EX)
result = subprocess.run(sys.argv[2:], capture_output=True, text=True, check=False)
print(result.returncode)
print(result.stderr, end="")
"""


# This program waits for a held record lock, then holds the current lock until its input ends.
WAIT_FOR_RECORD_LOCK = """
import fcntl
from pathlib import Path
import sys
import time
from unittest import mock

sys.path.insert(0, sys.argv[1])
from scripts.lib import build_folder_lock

path, create = Path(sys.argv[2]), sys.argv[3] == "create"
sleep = time.sleep
said = []


class Changed(Exception):
    pass


def report_wait(seconds):
    if not said:
        said.append("waits")
        print("waits", flush=True)
    sleep(seconds)


def hold():
    with build_folder_lock.hold_named_lock(
            path, path.parent, mode=fcntl.LOCK_EX, create=create, busy=BlockingIOError("busy"), changed=Changed(),
            timing=build_folder_lock.ProbeTiming(30, 0.01)) as descriptor:
        print("absent" if descriptor is None else "held", flush=True)
        _ = sys.stdin.read()


with mock.patch.object(time, "sleep", report_wait):
    try:
        hold()
    except Changed:
        print("changed", flush=True)
        hold()
"""


# This program removes one folder or its records while the waiter waits for the record lock.
REMOVE_WITH_WAITER = """
from contextlib import ExitStack
import fcntl
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, sys.argv[1])
from scripts.lib import build_folder_lock, build_folders

path, case, waiter = Path(sys.argv[2]), sys.argv[3], sys.argv[4]
waiters = []


def take(target):
    return build_folder_lock.hold_named_lock(target, target.parent, mode=fcntl.LOCK_EX, create=True,
                                             busy=BlockingIOError("busy"), changed=ValueError("changed"))


def start_waiter(target):
    child = subprocess.Popen([sys.executable, "-B", "-c", waiter, sys.argv[1], str(target),
                              "create" if case == "worktree" else "open"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    waiters.append((child, target))
    assert child.stdout.readline() == "waits\\n"


def delete_stage(tree):
    start_waiter(tree.path)
    tree.remove(repair_access=True)


path.parent.mkdir(parents=True, exist_ok=True)
with ExitStack() as children:
    if case == "worktree":
        with take(path) as descriptor:
            build_folder_lock.mark_lock(descriptor)
        build_folders.lease_path(path).write_text('{"released": true}')
        with build_folders.authorized_removal_parent(path) as parent:
            print(build_folders.release_removed_folder(path, parent=parent, before_release=start_waiter).name)
    else:
        path.mkdir()
        print(build_folders.remove_build_folder(path, delete=delete_stage))
    (child, target), = waiters
    children.callback(child.kill)
    print(child.stdout.readline(), child.stdout.readline(), sep="", end="")
    lock = target.with_name(target.name + ".lock")
    if case == "worktree":
        try:
            with take(target):
                print("two programs hold the lock")
        except BlockingIOError:
            print("busy")
    print(lock.exists(), build_folders.lease_path(target).exists())
    child.communicate(timeout=30)
    assert child.returncode == 0, child.returncode
"""


# This program starts and ends run folders below one shared parent after its input gives a line.
# The hook makes the exclusive hold at a release longer, so a few cycles are sufficient to meet it.
CYCLE_RUN_FOLDERS = """
from pathlib import Path
import sys
import time

sys.path.insert(0, sys.argv[1])
from scripts.lib import build_folders

request = build_folders.TestRunFolder(build_folders.ExplicitBuildParent(Path(sys.argv[2])))


def hold_longer(event, args):
    if event == "os.remove" and str(args[0]).endswith(".lock"):
        time.sleep(0.001)


def cycle():
    with build_folders.temporary_build_folder(request) as run:
        (run / "output").write_text("x")


sys.addaudithook(hold_longer)
cycle()
print("ready", flush=True)
sys.stdin.readline()
for _ in range(int(sys.argv[3])):
    cycle()
"""


# This program holds one run folder until its input ends.
HOLD_RUN_FOLDER = """
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from scripts.lib import build_folders

request = build_folders.TestRunFolder(build_folders.ExplicitBuildParent(Path(sys.argv[2])))
with build_folders.temporary_build_folder(request) as run:
    (run / "output").write_text("x")
    print(run, flush=True)
    sys.stdin.read()
"""


# This program runs two folder programs at the same time and gives their errors.
RUN_TWO_PROGRAMS = """
import subprocess
import sys

children = []
for _ in range(2):
    # The first program binds the root record before the second program starts.
    child = subprocess.Popen([sys.executable, "-B", "-c", *sys.argv[1:]], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert child.stdout.readline() == "ready\\n", child.stderr.read()
    children.append(child)
for child in children:
    child.stdin.write("start\\n")
    child.stdin.flush()
for child in children:
    _, errors = child.communicate(timeout=60)
    sys.stderr.write(errors)
sys.exit(any(child.returncode for child in children))
"""


# This program tries to remove the run folder of a live program, then ends that program.
REMOVE_LIVE_RUN_FOLDER = """
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, sys.argv[2])
from scripts.lib import build_folders

child = subprocess.Popen([sys.executable, "-B", "-c", *sys.argv[1:]], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, text=True)
try:
    run = Path(child.stdout.readline().strip())
    print(build_folders.remove_build_folder_result(run, wait=False).name, (run / "output").read_text())
    child.communicate(timeout=30)
    print(child.returncode, run.exists())
finally:
    child.kill()
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class SharedTestRunsParentTests(ToolFolderRemovalFixture):
    # Without the short shared wait, 5 cycles were refused in 10 runs of 10. Twice that count adds a margin.
    CYCLES: int = 10

    def shared_parent(self, sandbox: RemovalSandbox) -> Path:
        parent = sandbox.build / "proof/unit/proof/test-runs"
        sandbox.host_path(parent).mkdir(parents=True)
        return parent

    def test_two_programs_start_and_end_run_folders_at_the_same_time(self) -> None:
        sandbox = self.sandbox()
        parent = self.shared_parent(sandbox)
        self.assert_child_ok(sandbox.python("-c", RUN_TWO_PROGRAMS, CYCLE_RUN_FOLDERS, str(LINUX_CHECKOUT), str(parent),
                                            str(self.CYCLES)))
        self.assertEqual([path for path in sandbox.host_path(parent).iterdir() if path.is_dir()], [])

    def test_removal_keeps_the_run_folder_of_a_live_program(self) -> None:
        sandbox = self.sandbox()
        parent = self.shared_parent(sandbox)
        result = sandbox.python("-c", REMOVE_LIVE_RUN_FOLDER, HOLD_RUN_FOLDER, str(LINUX_CHECKOUT), str(parent))
        self.assert_child_ok(result)
        # PROTECTED comes from the held publication name. The folder lease alone gives LOCK_HELD.
        self.assertEqual(result.stdout.splitlines(), ["PROTECTED x", "0 False"], result.stderr)


# This sweep starts the waiter directly before it deletes the lock of a stage without content.
SWEEP_WITH_WAITER = """
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, sys.argv[1])
from scripts.lint import sweep

stage, create, waiter = Path(sys.argv[2]), sys.argv[3], sys.argv[4]
started, children = [], []


def start(event, args):
    if event != "os.remove" or args[0] != stage.name + ".lock" or started:
        return
    started.append(stage)
    child = subprocess.Popen([sys.executable, "-B", "-c", waiter, sys.argv[1], str(stage), create],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    children.append(child)
    assert child.stdout.readline() == "waits\\n"


sys.addaudithook(start)
status = sweep.main(["--unused-folders"])
(child,) = children
print("waiter:", child.stdout.readline().strip(), child.stdout.readline().strip())
child.communicate(timeout=30)
sys.exit(status or child.returncode)
"""


# A remover opens the lock of its new stage. Before it takes the lock, a full sweep runs.
REMOVE_DURING_SWEEP = """
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock

sys.path.insert(0, sys.argv[1])
from scripts.lib import build_folder_lock, build_folders

source, stage = Path(sys.argv[2]), Path(sys.argv[3])
lock = stage.with_name(stage.name + ".lock")
take = build_folder_lock.take_lock
swept = []


def sweep_first(descriptor, mode, timing):
    if not swept and lock.exists() and os.path.samestat(os.fstat(descriptor), lock.stat()):
        swept.append(lock)
        try:
            result = subprocess.run([sys.argv[1] + "/scripts/lib/py", sys.argv[1] + "/scripts/lint/sweep.py",
                                     "--unused-folders"], capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired as error:
            sys.exit(f"the inner sweep did not end: {error}; stdout: {error.stdout}; stderr: {error.stderr}")
        assert result.returncode == 0, result.stderr
        print(result.stdout, end="")
        print("the lock stays:", os.path.samestat(os.fstat(descriptor), lock.stat()))
    return take(descriptor, mode, timing)


source.mkdir(parents=True)
(source / "output").write_text("x")
with (mock.patch.object(build_folders, "removal_stage_path", return_value=stage),
      mock.patch.object(build_folder_lock, "take_lock", sweep_first)):
    print("removed:", build_folders.remove_build_folder(source))
print("entries:", sorted(path.name for path in source.parent.iterdir()))
"""


# The review of the stages runs as another user than the owner of their lock files.
REVIEW_AS_OTHER_USER = """
import os
import sys
from unittest import mock

sys.path.insert(0, sys.argv[1])
from scripts.lib import build_folders

root = build_folders.build_root()
with mock.patch.object(os, "geteuid", return_value=os.geteuid() + 1):
    for path, result in build_folders.unfinished_removals(root):
        print(path, type(result).__name__, result.reason)
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class RemoveStageTests(ToolFolderRemovalFixture):
    def live_checkout_path(self, sandbox: RemovalSandbox) -> Path:
        # The sandbox creates a sessions folder at the checkout path.
        live = sandbox.host_path(sandbox.home / ".claude")
        _ = live.rename(live.with_name("session-home"))
        return live

    def make_stage(self, sandbox: RemovalSandbox, parent: Path, index: int, case: str) -> Path:
        stage = parent / f".removing-1-{index:016x}"
        local = sandbox.host_path(stage)
        local.mkdir(parents=True)
        info = local.stat()
        if case == "metadata":
            local.rmdir()
        else:
            self.canary(local / "output")
        lock = self.enterContext(local.with_suffix(".lock").open("xb"))
        build_folder_lock.mark_lock(lock.fileno())
        if case == "held":
            fcntl.flock(lock, fcntl.LOCK_EX)
        if case == "keep":
            self.canary(build_folders.copy_keep_file(local))
        if case != "missing":
            record = {"device": info.st_dev, "inode": info.st_ino + int(case == "wrong")}
            _ = build_folders.lease_path(local).write_text("" if case == "empty" else json.dumps(record))

        return stage

    def test_empty_lease_keeps_only_its_own_stage(self) -> None:
        sandbox = self.sandbox()
        parent = sandbox.build / "proof"
        empty = self.make_stage(sandbox, parent, 1, "empty")
        root = sandbox.host_path(parent)
        before = inventory(root)
        ready = self.make_stage(sandbox, parent, 2, "ready")
        result = sandbox.script("scripts/lint/sweep.py", "--unused-folders")
        self.assert_child_ok(result)
        self.assertIn(f"removed {str(ready)!r}", result.stdout)
        self.assertIn(f"kept {str(empty)!r}: the stage has an empty lease", result.stdout)
        self.assertEqual(inventory(root), before)

    def test_sweep_removes_a_stage_in_the_main_tools_output_and_none_in_another_main_or_ci_folder(self) -> None:
        sandbox = self.sandbox()
        source = self.make_stage(sandbox, sandbox.build / "claude/main", 0, "ready")
        # A source folder holds its frozen checkout.
        sandbox.host_path(source / "source/.git").mkdir(parents=True)
        units = [self.make_stage(sandbox, sandbox.build / name, index, "ready")
                 for index, name in enumerate(("origin/alpha", "claude/alpha"), 1)]
        kept = [self.make_stage(sandbox, sandbox.build / name, index, "ready")
                for index, name in enumerate(("origin/main", "origin/ci", "claude/ci", "clones/.clone"), 3)]
        held = self.make_stage(sandbox, sandbox.build / "claude/main", 9, "held")
        result = sandbox.script("scripts/lint/sweep.py", "--unused-folders")
        self.assert_child_ok(result)
        for stage in (source, *units):
            self.assertIn(f"removed {str(stage)!r}", result.stdout)
            self.assertFalse(sandbox.host_path(stage).exists())
        self.assertIn(f"kept {str(held)!r}: a program holds the lock of the stage", result.stdout)
        for stage in (held, *kept):
            self.assertTrue(sandbox.host_path(stage).is_dir())
            self.assertTrue(build_folders.lease_path(sandbox.host_path(stage)).is_file())

    def test_output_scan_skips_unreadable_and_disappearing_stages(self) -> None:
        sandbox = self.sandbox()
        output = sandbox.build / "proof" / "main"
        sandbox.host_path(output).mkdir(parents=True)
        for index, parent in enumerate((sandbox.build, output.parent)):
            stage = self.make_stage(sandbox, parent, index, "ready")
            for fault in ("unreadable", "disappeared"):
                with self.subTest(parent=parent, fault=fault):
                    result = sandbox.python("-c", STAGE_FAULT, str(LINUX_CHECKOUT), str(stage), fault)
                    self.assert_child_ok(result)
                    self.assertIn(str(output), result.stdout.splitlines())

    def test_stage_scan_continues_after_a_child_list_error(self) -> None:
        sandbox = self.sandbox()
        child = sandbox.build / "first"
        sandbox.host_path(child).mkdir()
        stage = self.make_stage(sandbox, sandbox.build / "next", 1, "ready")
        result = sandbox.python("-c", STAGE_FAULT, str(LINUX_CHECKOUT), str(child), "list")
        self.assert_child_ok(result)
        self.assertIn(f"cannot list stages in {child}: child list failed", result.stderr)
        self.assertIn(str(stage), result.stdout.splitlines())

    def test_sweep_records_the_folder_once_when_lease_removal_fails(self) -> None:
        sandbox = self.sandbox()
        stage = self.make_stage(sandbox, sandbox.build, 1, "ready")
        local = sandbox.host_path(stage)
        size = build_folders.stage_bytes(local)

        def sizes() -> list[int]:
            records: list[int] = []
            for log in sandbox.host_path(sandbox.home / "buildlog").glob("*/*.jsonl"):
                for line in log.read_text().splitlines():
                    row = cast(dict[str, object], json.loads(line))
                    if row.get("kind") == "sweep_trim" and row.get("folder") == str(stage):
                        records.append(cast(int, row["bytes_freed"]))
            return records

        lease = build_folders.lease_path(stage)
        failed = sandbox.python("-c", STAGE_FAULT, str(LINUX_CHECKOUT), str(lease), "unlink")
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertIn("metadata stays", failed.stderr)
        self.assertIn("lease unlink failed", failed.stderr)
        self.assertFalse(local.exists())
        self.assertTrue(sandbox.host_path(lease).is_file())
        self.assertEqual(sizes(), [size])
        self.assert_child_ok(sandbox.script("scripts/lint/sweep.py", "--unused-folders"))
        self.assertFalse(sandbox.host_path(lease).exists())
        self.assertEqual(sizes(), [size])

    def test_full_sweep_completes_only_recorded_free_stages(self) -> None:
        sandbox = self.sandbox()
        root = sandbox.host_path(sandbox.build)
        cases = {
            "held": "a program holds the lock of the stage",
            "missing": "the stage has no lease",
            "empty": "the stage has an empty lease",
            "wrong": "the folder is not the recorded folder",
            "keep": "the stage has a keep file",
        }
        stages: dict[str, Path] = {}
        for index, case in enumerate(("first", "second", "metadata", *cases)):
            parent = sandbox.build if case == "first" else sandbox.build / case
            stages[case] = self.make_stage(sandbox, parent, index, case)

        before = inventory(root)
        reason = "a removal of this folder started and did not end"
        command = "scripts/lint/sweep.py"
        for args, expected in ((("scripts/lib/build_folders.py", "unfinished-removals"), "ready"),
                               ((command, "--unused-folders", "--dry-run"), reason)):
            with self.subTest(command=args):
                result = sandbox.script(*args)
                self.assert_child_ok(result)
                self.assertEqual(inventory(root), before)
                for case, why in cases.items():
                    self.assertIn(why, next(line for line in result.stdout.splitlines() if str(stages[case]) in line))
                for case in ("first", "second", "metadata"):
                    self.assertIn(expected, next(line for line in result.stdout.splitlines() if str(stages[case]) in line))

        stopped = sandbox.python("-c", STOP_AFTER_STAGE, str(LINUX_CHECKOUT), str(stages["first"]))
        self.assert_child_ok(stopped)
        self.assertIn("1 removed", stopped.stdout)
        # A stopped sweep does not name its list as the newest full list.
        newest = sandbox.host_path(sandbox.home / removal_guard.LIST_DIRECTORY / sweep.FULL_SWEEP_REPORT)
        self.assertFalse(newest.exists(), stopped.stdout)
        remaining = inventory(root)
        self.assertEqual(remaining, {name: value for name, value in before.items()
                                     if not str(name).startswith(stages["first"].name)})
        resumed = sandbox.script(command, "--unused-folders")
        self.assert_child_ok(resumed)
        self.assertIn("2 removed", resumed.stdout)
        [listing] = [line for line in resumed.stdout.splitlines() if line.startswith("removal list: ")]
        self.assertEqual(newest.read_text(), f"{Path(listing).name}\n")
        for case, why in cases.items():
            self.assertIn(why, next(line for line in resumed.stdout.splitlines() if str(stages[case]) in line))
        self.assertEqual(inventory(root), {name: value for name, value in remaining.items()
                                           if len(name.parts) == 1 or name.parts[0] in cases})

    def test_full_sweep_finishes_only_free_stages_without_content(self) -> None:
        """List 6305: a stopped removal of our own remover leaves no files. A stage with content goes to a person."""
        sandbox = self.sandbox()
        root = sandbox.host_path(sandbox.build)
        finished = ("empty-lock", "stopped-lease", "empty-folder", "empty-lease", "other-lease")
        kept = {
            "content": "the lock file of the stage changed or has no lock mark",
            "marked-content": "the stage has no lease",
            "no-lock": "the stage has no lock file",
            "held": "a program holds the lock of the stage",
            "keep": "the stage has a keep file",
            "other-text": "the lock file of the stage has other text",
            "two-links": "a build folder lock must be a regular file with one link",
        }
        for_person = ("content", "marked-content", "no-lock")
        stages: dict[str, Path] = {}
        for index, case in enumerate((*finished, *kept)):
            # The live case is a lock directly in the build root. The other places are a repository and a unit folder.
            parent = (sandbox.build, sandbox.build / "proof", sandbox.build / "proof/unit")[index % 3]
            stages[case] = parent / f".removing-1-{index:016x}"
            local = sandbox.host_path(stages[case])
            local.parent.mkdir(parents=True, exist_ok=True)
            if case != "no-lock":
                lock = self.enterContext(local.with_suffix(".lock").open("xb"))
                if case in ("stopped-lease", "marked-content"):
                    build_folder_lock.mark_lock(lock.fileno())
                if case == "held":
                    fcntl.flock(lock, fcntl.LOCK_EX)
                if case == "other-text":
                    _ = local.with_suffix(".lock").write_text("the notes of a person")
                if case == "two-links":
                    root.joinpath("second-name").hardlink_to(local.with_suffix(".lock"))
            if case in ("empty-folder", "empty-lease", "other-lease"):
                local.mkdir()
            if case in for_person:
                self.canary(local / "output")
            lease = build_folders.lease_path(local)
            if case == "stopped-lease":
                lease.with_name(f"{lease.name}.{index:016x}.tmp").touch()
            if case in ("empty-lease", "other-lease"):
                _ = lease.write_text("" if case == "empty-lease" else '{"device": 1, "inode": 1}')
            if case == "keep":
                self.canary(build_folders.copy_keep_file(local))

        before = inventory(root)
        listed = sandbox.script("scripts/lint/sweep.py", "--unused-folders", "--dry-run")
        self.assert_child_ok(listed)
        self.assertEqual(inventory(root), before)
        result = sandbox.script("scripts/lint/sweep.py", "--unused-folders")
        self.assert_child_ok(result)
        reason = "a removal of this folder started and did not end"
        for case in finished:
            self.assertIn(f"would remove {str(stages[case])!r}: {reason}\n", listed.stdout)
            self.assertIn(f"removed {str(stages[case])!r}: {reason}\n", result.stdout)
        for case, why in kept.items():
            for printed in (listed.stdout, result.stdout):
                self.assertIn(why, next(line for line in printed.splitlines() if str(stages[case]) in line))
        self.assertIn(f"unfinished removals: {len(finished)} removed, {len(kept)} stay\n", result.stdout)
        gone = tuple(stages[case].name for case in finished)
        self.assertEqual({name: value for name, value in inventory(root).items() if ".removing-" in str(name)},
                         {name: value for name, value in before.items()
                          if ".removing-" in str(name) and not any(stage in str(name) for stage in gone)})
        [listing] = [line.removeprefix("removal list: ") for line in result.stdout.splitlines()
                     if line.startswith("removal list: ")]
        rows = [cast(dict[str, object], json.loads(line))
                for line in sandbox.host_path(Path(listing)).read_text().splitlines()]
        self.assertEqual({row["path"] for row in rows if row["reason"] == "a stopped removal of this folder has content and no valid record"},
                         {str(stages[case]) for case in for_person})

    def test_a_stage_with_content_and_a_bad_lock_or_lease_goes_to_a_person(self) -> None:
        sandbox = self.sandbox()
        unit = sandbox.build / "proof/unit"
        stages = {case: self.make_stage(sandbox, unit, index, "held" if case == "held" else "ready")
                  for index, case in enumerate(("lock-link", "lock-two-links", "lease-link", "lease-two-links", "held"))}
        for case, stage in stages.items():
            kind, _, change = case.partition("-")
            local = sandbox.host_path(stage)
            file = local.with_suffix(".lock") if kind == "lock" else build_folders.lease_path(local)
            other = local.with_name(f"other-{case}")
            if change == "link":
                _ = file.rename(other)
                file.symlink_to(other.name)
            elif change:
                other.hardlink_to(file)
        before = inventory(sandbox.host_path(unit))
        result = sandbox.script("scripts/lint/sweep.py", "--unused-folders")
        self.assert_child_ok(result)
        self.assertEqual(inventory(sandbox.host_path(unit)), before)
        self.assertIn(f"kept {str(stages.pop('held'))!r}: a program holds the lock of the stage\n", result.stdout)
        [listing] = cast(list[str], re.findall(r"^removal list: (.+)$", result.stdout, re.M))
        rows = [cast(dict[str, object], json.loads(line))
                for line in sandbox.host_path(Path(listing)).read_text().splitlines()]
        self.assertEqual({row["path"]: row["reason"] for row in rows if ".removing-" in str(row["path"])},
                         {str(stage): "a stopped removal of this folder has content and no valid record"
                          for stage in stages.values()})

    def test_a_stage_with_content_and_a_lock_of_another_user_goes_to_a_person(self) -> None:
        sandbox = self.sandbox()
        stage = self.make_stage(sandbox, sandbox.build / "proof/unit", 1, "ready")
        result = sandbox.python("-c", REVIEW_AS_OTHER_USER, str(LINUX_CHECKOUT))
        self.assert_child_ok(result)
        self.assertEqual(result.stdout, f"{stage} StageUnproved another user owns the lock file of the stage\n")

    def test_a_stage_with_a_folder_that_the_sweep_cannot_open_goes_to_a_person(self) -> None:
        sandbox = self.sandbox()
        unit = sandbox.build / "proof/unit"
        stages = [self.make_stage(sandbox, unit, index, "ready") for index in range(2)]
        bad_lock = sandbox.host_path(stages[0]).with_suffix(".lock")
        bad_lock.with_name("other").hardlink_to(bad_lock)
        for stage in stages:
            local = sandbox.host_path(stage)
            local.chmod(0)
            self.addCleanup(local.chmod, 0o700)
        result = sandbox.script("scripts/lint/sweep.py", "--unused-folders")
        self.assert_child_ok(result)
        [listing] = cast(list[str], re.findall(r"^removal list: (.+)$", result.stdout, re.M))
        rows = [cast(dict[str, object], json.loads(line))
                for line in sandbox.host_path(Path(listing)).read_text().splitlines()]
        for stage in stages:
            self.assertIn(f"kept {str(stage)!r}: cannot open the stage folder: ", result.stdout)
            self.assertTrue(sandbox.host_path(stage).is_dir())
            self.assertEqual([row["reason"] for row in rows if row["path"] == str(stage)],
                             ["a stopped removal of this folder has content and no valid record"])

    def test_a_waiter_never_holds_a_lock_that_the_sweep_deleted(self) -> None:
        # A waiter that makes the lock gets the new file. A waiter that only opens it finds no lock.
        for create, then in (("open", "absent"), ("create", "held")):
            with self.subTest(create=create):
                sandbox = self.sandbox()
                stage = sandbox.build / "proof/unit/.removing-1-0000000000000001"
                lock = sandbox.host_path(stage).with_suffix(".lock")
                lock.parent.mkdir(parents=True)
                lock.touch()
                result = sandbox.python("-c", SWEEP_WITH_WAITER, str(LINUX_CHECKOUT), str(stage), create,
                                        WAIT_FOR_RECORD_LOCK)
                self.assert_child_ok(result)
                self.assertIn(f"removed {str(stage)!r}", result.stdout)
                self.assertIn(f"waiter: changed {then}\n", result.stdout)

    def test_the_sweep_keeps_the_lock_that_a_live_remover_opened(self) -> None:
        sandbox = self.sandbox()
        source = sandbox.build / "proof/unit/landed"
        stage = source.with_name(".removing-1-0000000000000001")
        result = sandbox.python("-c", REMOVE_DURING_SWEEP, str(LINUX_CHECKOUT), str(source), str(stage))
        self.assert_child_ok(result)
        kept = next(line for line in result.stdout.splitlines() if line.startswith(f"kept {str(stage)!r}: "))
        self.assertIn("the staff publication name is held", kept)
        self.assertIn("the lock stays: True\nremoved: True\nentries: []\n", result.stdout)

    def test_full_sweep_keeps_a_stage_of_worktree_output_with_git_data(self) -> None:
        sandbox = self.sandbox()
        unit = sandbox.build / "proof" / "unit"
        ready = self.make_stage(sandbox, unit, 1, "ready")
        git = self.make_stage(sandbox, unit, 2, "ready")
        sandbox.host_path(git / "debug/work/.git").mkdir(parents=True)
        bare = self.make_stage(sandbox, unit, 3, "ready")
        for name in ("HEAD", "objects", "refs"):
            sandbox.host_path(bare / "debug/store" / name).mkdir(parents=True)
        before = inventory(sandbox.host_path(git))
        bare_before = inventory(sandbox.host_path(bare))
        result = sandbox.script("scripts/lint/sweep.py", "--unused-folders")
        self.assert_child_ok(result)
        self.assertIn(f"removed {str(ready)!r}", result.stdout)
        self.assertIn(f"kept {str(git)!r}: the stage contains Git data: {git / 'debug/work/.git'}", result.stdout)
        self.assertIn(f"kept {str(bare)!r}: the stage contains Git data: {bare / 'debug/store'}", result.stdout)
        self.assertEqual(inventory(sandbox.host_path(git)), before)
        self.assertEqual(inventory(sandbox.host_path(bare)), bare_before)
        [listing] = [line.removeprefix("removal list: ") for line in result.stdout.splitlines()
                     if line.startswith("removal list: ")]
        rows = [cast(dict[str, object], json.loads(line))
                for line in sandbox.host_path(Path(listing)).read_text().splitlines()]
        for stage in (git, bare):
            self.assertEqual(
                [(row["path"], row["reason"], row["fingerprint"]) for row in rows if row["path"] == str(stage)],
                [(str(stage), "a stopped removal of this folder holds Git data", "")])

    def test_remove_stage_after_the_verify_copy_disappears(self) -> None:
        sandbox = self.sandbox()
        pin = sandbox.home / "verify-scripts.abcdefgh"
        local_pin = sandbox.host_path(pin)
        repository = sandbox.home / "repository"
        local_repo = sandbox.host_path(repository)
        local_repo.mkdir()
        for name in ("scripts", "config"):
            (local_repo / name).symlink_to(LINUX_CHECKOUT / name)
        live = self.live_checkout_path(sandbox)
        _ = shutil.copytree(sandbox.checkout / "scripts", local_pin / "scripts",
                            ignore=shutil.ignore_patterns("__pycache__"))
        with self.subTest(case="live checkout missing"):
            result = sandbox.python("-c", HAND_OFF_STAGE, str(pin), str(sandbox.build), str(repository))
            self.assert_child_ok(result)
            self.assertEqual(json.loads(result.stdout.splitlines()[-1]), [])
            self.assertIn("did not start (", result.stderr)
            self.assertIn("removing it here", result.stderr)
            self.assertEqual(list(sandbox.host_path(sandbox.build).glob(".removing-*")), [])

        with self.subTest(case="script copy and repository gone"):
            live.symlink_to(LINUX_CHECKOUT)
            handed = sandbox.python("-c", HAND_OFF_STAGE, str(pin), str(sandbox.build), str(repository))
            self.assert_child_ok(handed)
            command = cast(list[str], json.loads(handed.stdout.splitlines()[-1]))
            stage = Path(command[4]).with_name(command[5])
            self.assertEqual(stage.parent, sandbox.build)
            local = sandbox.host_path(stage)
            self.assertEqual((local / "output").read_text(), "x")
            keep = local.parent / "keep"
            self.canary(keep)
            shutil.rmtree(local_pin)
            shutil.rmtree(local_repo)
            result = sandbox.run(*command)
            self.assert_child_ok(result)
            self.assertFalse(local.exists())
            self.assert_canary(keep)

    def test_a_waiter_never_holds_a_deleted_record_lock(self) -> None:
        sandbox = self.sandbox()
        # A waiter that makes the lock gets the new file. A waiter that only opens it finds no lock.
        for case, path, lines in (
            ("worktree", sandbox.home / "worktrees/proof/unit/landed",
             ["RELEASED", "changed", "held", "busy", "True False"]),
            ("stage", sandbox.build / "proof/unit/landed", ["True", "changed", "absent", "False False"]),
        ):
            with self.subTest(case=case):
                result = sandbox.python("-c", REMOVE_WITH_WAITER, str(LINUX_CHECKOUT), str(path), case,
                                        WAIT_FOR_RECORD_LOCK)
                self.assert_child_ok(result)
                self.assertEqual(result.stdout.splitlines(), lines, result.stderr)

    def test_remove_stage_removes_only_the_matching_stage(self) -> None:
        sandbox = self.sandbox()
        outside = sandbox.outside.read_bytes()
        self.assert_child_ok(sandbox.python("-c", PROBE_OUTSIDE, str(sandbox.outside)))
        script = "scripts/lib/build_folders.py"
        live = self.live_checkout_path(sandbox)
        live.symlink_to(LINUX_CHECKOUT)
        handed = sandbox.python("-c", HAND_OFF_STAGE, str(LINUX_CHECKOUT), str(sandbox.build))
        self.assert_child_ok(handed)
        command, source, name, device, inode = cast(list[str], json.loads(handed.stdout.splitlines()[-1]))[3:]
        self.assertEqual(command, "remove-stage")
        stage = Path(source).with_name(name)
        local = sandbox.host_path(stage)
        self.assertFalse(sandbox.host_path(Path(source)).exists())
        self.assertEqual((local / "output").read_text(), "x")
        keep = local.parent / "keep"
        self.canary(keep)

        with self.subTest(case="another inode"):
            kept = f"kept {stage}: the folder is not the recorded folder (device or inode)\n"
            result = sandbox.script(script, "remove-stage", source, name, device, str(int(inode) + 1))
            self.assertEqual((result.returncode, result.stdout, result.stderr), (1, "", kept))
            self.assertEqual((local / "output").read_text(), "x")

        with self.subTest(case="held stage lock"):
            kept = f"kept {stage}: a program holds the lock of the stage\n"
            lock = stage.with_name(stage.name + ".lock")
            self.assertTrue(sandbox.host_path(lock).is_file())
            result = sandbox.python("-c", HOLD_STAGE_LOCK, str(lock), str(LINUX_CHECKOUT / "scripts/lib/py"),
                                    str(LINUX_CHECKOUT / script), "remove-stage", source, name, device, inode)
            self.assert_child_ok(result)
            self.assertEqual(result.stdout, f"1\n{kept}")
            self.assertEqual((local / "output").read_text(), "x")

        with self.subTest(case="path outside the root"):
            foreign = sandbox.home / "outside-root" / name
            sandbox.host_path(foreign).mkdir(parents=True)
            self.canary(sandbox.host_path(foreign / "output"))
            info = sandbox.host_path(foreign).stat()
            result = sandbox.script(script, "remove-stage", str(foreign.with_name("copies-source")), name,
                                    str(info.st_dev), str(info.st_ino))
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertEqual(result.stderr, f"kept {foreign}: the stage has no lock file\n")
            self.assert_canary(sandbox.host_path(foreign / "output"))

        with self.subTest(case="matching stage"):
            result = sandbox.script(script, "remove-stage", source, name, device, inode)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, f"removed {stage}\n", ""))
            self.assertFalse(local.exists())
            self.assert_canary(keep)
        self.assertEqual(sandbox.outside.read_bytes(), outside)


if __name__ == "__main__":
    _ = unittest.main()
