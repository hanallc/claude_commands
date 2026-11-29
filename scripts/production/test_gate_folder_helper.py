"""Exercise the Linux suite folder helper in a private process namespace."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile
from typing import Literal, TextIO, cast
import unittest

from scripts.lib.build_folders import lease_path, temporary_allocation_entries
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import config_environment, write_config_fixture


_FIXTURE_ROOT = "GATE_FOLDER_HELPER_TEST_ROOT"
_RUN_TEST = """import sys, unittest
sys.path.insert(0, sys.argv.pop(1))
unittest.main(module=None)
"""
_RUN_GATE = r"""import os, sys
from pathlib import Path
from scripts.lib.process_start import Started, process_start
from scripts.production import gate, gate_folder_helper

root = Path(sys.argv[1])
if sys.argv[2]:
    marker = sys.argv[2]
    hook = (
        "from scripts.production import gate_folder_helper as helper\n"
        "wait_for_user = helper._wait_for_user\n"
        "def report_wait(user):\n"
        f"    with open({marker!r}, 'w') as writer:\n"
        "        print(user.pid, file=writer)\n"
        "    wait_for_user(user)\n"
        "helper._wait_for_user = report_wait\n"
        "serve_parent(*sys.argv[1:])"
    )
    gate_folder_helper._CHILD = gate_folder_helper._CHILD.replace("serve_parent(*sys.argv[1:])", "\n" + hook)

start = gate_folder_helper.start
def report_start(path):
    child = start(path)
    assert not isinstance(child, gate_folder_helper.NoGateFolderHelper)
    assert os.getsid(child.pid) == child.pid
    print(str(path), child.pid, sep="\n", flush=True)
    return child

gate_folder_helper.start = report_start
identity = process_start(os.getpid())
assert isinstance(identity, Started)
recovery = gate.GateRecovery(root / "recovery.json", str(root), os.getpid(), identity.start)
with gate.gate_temporary(recovery, "g", root / "gate"):
    sys.stdin.read(1)
"""
_USE_FILE = """import sys
from pathlib import Path

held = Path(sys.argv[1]).open("rb")
"""
_MAP_FILE = """import ctypes, mmap

system = ctypes.CDLL(None)
system.mmap.restype = ctypes.c_void_p
size = held.seek(0, 2)
memory = system.mmap(None, ctypes.c_size_t(size), mmap.PROT_READ, mmap.MAP_PRIVATE, held.fileno(), ctypes.c_long(0))
assert memory not in (None, ctypes.c_void_p(-1).value)
held.close()
"""
_BORROWER_READY = "import sys; print('ready', flush=True); sys.stdin.read(1)"


@dataclass(frozen=True)
class RunningFixtureGate:
    process: subprocess.Popen[str]
    folder: Path
    helper_fd: int

    def finish(self, *, sigkill: bool) -> None:
        if sigkill:
            self.process.kill()
        assert self.process.communicate(timeout=TEST_HANG_GUARD_SECS) == ("", None)
        assert self.process.returncode == (-signal.SIGKILL if sigkill else 0)

    def helper_ended(self) -> bool:
        return bool(select.select([self.helper_fd], [], [], TEST_HANG_GUARD_SECS)[0])


@unittest.skipUnless(sys.platform == "linux", "the helper uses Linux pidfds")
class GateFolderHelperTests(unittest.TestCase):
    def namespace_root(self) -> Path | None:
        if saved := os.environ.get(_FIXTURE_ROOT):
            return Path(saved)
        bwrap = shutil.which("bwrap")
        if bwrap is None:
            self.skipTest("bwrap is required for the private process table")
        with tempfile.TemporaryDirectory(prefix="gate-folder-helper-", dir="/tmp") as temporary:
            root = Path(temporary).resolve()
            config = root / "config"
            config.mkdir()
            for name in ("gate", "build", "home"):
                (root / name).mkdir()
            settings = "\n".join(f"roots.{key}={root / folder}" for key, folder in (
                ("gate", "gate"), ("build", "build"), ("build.natedev", "build")))
            _ = write_config_fixture(config / "build_folders.conf", settings)
            checkout = str(Path(__file__).resolve().parents[2])
            env = {**os.environ, **config_environment(config), _FIXTURE_ROOT: str(root),
                   "HOME": str(root / "home"), "BUILDLOG_DIR": str(root / "buildlog"), "TMPDIR": str(root)}
            _ = env.pop("VERIFY_PROC_ROOT", None)
            result = subprocess.run(
                [bwrap, "--unshare-pid", "--as-pid-1", "--die-with-parent",
                 "--ro-bind", "/", "/", "--bind", str(root), str(root), "--dev", "/dev", "--proc", "/proc",
                 sys.executable, "-I", "-S", "-B", "-c", _RUN_TEST, checkout, self.id()],
                env=env, cwd=root, capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return None

    @contextmanager
    def gate(self, root: Path, *, wait_marker: str = "") -> Generator[RunningFixtureGate]:
        checkout = str(Path(__file__).resolve().parents[2])
        source = f"import sys; sys.path.insert(0, {checkout!r})\n" + _RUN_GATE
        process: subprocess.Popen[str] = subprocess.Popen(
            [sys.executable, "-I", "-S", "-B", "-c", source, str(root), wait_marker],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=root, text=True,
        )
        try:
            assert process.stdout is not None
            output = cast(TextIO, process.stdout)
            name = output.readline().strip()
            self.assertTrue(name, "the fixture gate did not publish its helper")
            folder = Path(name)
            self.assertEqual(folder.parent, root / "gate")
            descriptor = os.pidfd_open(int(output.readline()))
            try:
                yield RunningFixtureGate(process, folder, descriptor)
            finally:
                os.close(descriptor)
        finally:
            process.kill()
            _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)

    def outcome(self, root: Path, path: Path, expected: str) -> dict[str, object]:
        lines = [line for journal in (root / "buildlog").glob("*/*.jsonl")
                 for line in journal.read_text().splitlines()]
        self.assertEqual(len(lines), 1)
        row = cast(dict[str, object], json.loads(lines[0]))
        self.assertEqual(row["kind"], "gate_folder_cleanup")
        self.assertEqual(row["path"], str(path))
        self.assertEqual(row["outcome"], expected)
        return row

    def test_sigkill_releases_only_the_exact_folder_and_lease(self) -> None:
        if (root := self.namespace_root()) is None:
            return
        neighbour = root / "gate" / "g-neighbour"
        neighbour.mkdir()
        _ = (neighbour / "proof").write_text("other run")
        _ = lease_path(neighbour).write_text("other lease")
        with self.gate(root) as gate:
            self.assertGreater(len(temporary_allocation_entries(gate.folder)), 1)
            gate.finish(sigkill=True)
            self.assertTrue(gate.helper_ended())
            self.assertEqual(temporary_allocation_entries(gate.folder), ())
            _ = self.outcome(root, gate.folder, "removed")
        self.assertEqual((neighbour / "proof").read_text(), "other run")
        self.assertEqual(lease_path(neighbour).read_text(), "other lease")

    def test_normal_end_reports_the_folder_absent(self) -> None:
        if (root := self.namespace_root()) is None:
            return
        with self.gate(root) as gate:
            gate.finish(sigkill=False)
            self.assertTrue(gate.helper_ended())
            self.assertEqual(temporary_allocation_entries(gate.folder), ())
            _ = self.outcome(root, gate.folder, "absent")

    def test_replaced_directory_is_kept(self) -> None:
        if (root := self.namespace_root()) is None:
            return
        with self.gate(root) as gate:
            moved = gate.folder.rename(gate.folder.with_name("saved-original"))
            gate.folder.mkdir()
            _ = (gate.folder / "proof").write_text("replacement")
            gate.finish(sigkill=True)
            self.assertTrue(gate.helper_ended())
            self.assertEqual((gate.folder / "proof").read_text(), "replacement")
            self.assertTrue(moved.is_dir())
            self.assertTrue(lease_path(gate.folder).is_file())
            self.assertEqual(self.outcome(root, gate.folder, "kept")["reason"], "the suite folder identity changed")

    def test_live_cwd_delays_release_until_its_process_ends(self) -> None:
        if (root := self.namespace_root()) is not None:
            self.check_live_use(root, "cwd")

    def test_an_open_file_delays_release_until_its_process_ends(self) -> None:
        if (root := self.namespace_root()) is not None:
            self.check_live_use(root, "fd")

    def test_a_mapping_via_a_hard_link_delays_release_until_its_process_ends(self) -> None:
        if (root := self.namespace_root()) is not None:
            self.check_live_use(root, "map")

    def check_live_use(self, root: Path, use: Literal["cwd", "fd", "map"]) -> None:
        marker = root / "waits-for"
        os.mkfifo(marker)
        descriptor = os.open(marker, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, descriptor)
        with self.gate(root, wait_marker=str(marker)) as gate:
            path = gate.folder / "held"
            _ = path.write_text("fixture file")
            code = _BORROWER_READY
            if use == "fd":
                code = _USE_FILE + code
            elif use == "map":
                alias = root / "held-alias"
                os.link(path, alias)
                path = alias
                code = _USE_FILE + _MAP_FILE + code
            borrower: subprocess.Popen[str] = subprocess.Popen(
                [sys.executable, "-I", "-S", "-B", "-c", code, str(path)],
                cwd=gate.folder if use == "cwd" else root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            )
            try:
                assert borrower.stdout is not None
                self.assertEqual(borrower.stdout.readline(), "ready\n")
                gate.finish(sigkill=True)
                self.assertTrue(select.select([descriptor, gate.helper_fd], [], [], TEST_HANG_GUARD_SECS)[0])
                self.assertEqual(os.read(descriptor, len(str(borrower.pid)) + 1), f"{borrower.pid}\n".encode())
                self.assertTrue(gate.folder.is_dir())
                self.assertTrue(lease_path(gate.folder).is_file())
            finally:
                _ = borrower.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertTrue(gate.helper_ended())
            self.assertEqual(temporary_allocation_entries(gate.folder), ())
            _ = self.outcome(root, gate.folder, "removed")

    def test_unreadable_process_keeps_the_folder(self) -> None:
        if (root := self.namespace_root()) is None:
            return
        with self.gate(root) as gate:
            source = """import ctypes, sys
if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0):
    raise OSError("PR_SET_DUMPABLE failed")
print("ready", flush=True)
sys.stdin.read(1)
"""
            other = subprocess.Popen([sys.executable, "-I", "-S", "-B", "-c", source], cwd=root,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            try:
                assert other.stdout is not None
                self.assertEqual(other.stdout.readline(), "ready\n")
                gate.finish(sigkill=True)
                self.assertTrue(gate.helper_ended())
                self.assertTrue(gate.folder.is_dir())
                self.assertTrue(lease_path(gate.folder).is_file())
                reason = self.outcome(root, gate.folder, "kept")["reason"]
                assert isinstance(reason, str)
                self.assertIn(f"cannot scan process {other.pid}", reason)
            finally:
                _ = other.communicate(timeout=TEST_HANG_GUARD_SECS)

    def test_another_lease_owner_keeps_the_folder(self) -> None:
        if (root := self.namespace_root()) is None:
            return
        with self.gate(root) as gate:
            lease = lease_path(gate.folder)
            data = cast(dict[str, object], json.loads(lease.read_text()))
            data["pid"] = os.getpid()
            _ = lease.write_text(json.dumps(data))
            gate.finish(sigkill=True)
            self.assertTrue(gate.helper_ended())
            self.assertTrue(gate.folder.is_dir())
            self.assertEqual(json.loads(lease.read_text()), data)
            self.assertEqual(self.outcome(root, gate.folder, "kept")["reason"], "the suite lease or parent changed")
