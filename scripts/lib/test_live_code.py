"""Test checkout moves and re-exec in separate processes."""
from collections.abc import Mapping
import fcntl
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
from typing import cast
import unittest

from scripts.lib import live_code


def git(checkout: Path, *arguments: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(checkout), "-c", "user.name=Fixture",
         "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", *arguments],
        text=True, timeout=10,
    ).strip()


class CheckoutMove:
    """Prepare two commits for a service test."""

    def __init__(self, checkout: Path, *, before: Mapping[str, str] | None = None,
                 after: Mapping[str, str | None] | None = None) -> None:
        self.checkout: Path = checkout
        checkout.mkdir()
        _ = git(checkout, "init", "-q")
        for relative, text in (before or {}).items():
            path = checkout / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text(text)
        _ = git(checkout, "add", "-A")
        _ = git(checkout, "commit", "-q", "--allow-empty", "-m", "Before")
        self.before: str = git(checkout, "rev-parse", "HEAD")
        for relative, text in (after or {}).items():
            path = checkout / relative
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                _ = path.write_text(text)
        _ = git(checkout, "add", "-A")
        _ = git(checkout, "commit", "-q", "--allow-empty", "-m", "After")
        self.after: str = git(checkout, "rev-parse", "HEAD")
        _ = git(checkout, "reset", "-q", "--hard", self.before)
        self.code: live_code.CheckoutCode = live_code.CheckoutCode(checkout)

    def move(self) -> None:
        _ = git(self.checkout, "reset", "-q", "--hard", self.after)


class LiveCodeTests(unittest.TestCase):
    def test_start_reexecs_once_after_a_move_during_import(self) -> None:
        probe = """
import os
from pathlib import Path
import sys
from scripts.lib import live_code

checkout = Path(sys.argv[1])
mode = sys.argv[2]
sys.path.insert(0, str(checkout))
first = 'FIXTURE_STARTED' not in os.environ
if first:
    os.environ['FIXTURE_STARTED'] = str(os.getpid())
    print('ready', flush=True)
    input()
from scripts.start_fixture import early
print('first' if first else 'reexec', early.VALUE, flush=True)
if first:
    input()
assert os.getpid() == int(os.environ['FIXTURE_STARTED'])
code = live_code.start(checkout)
from scripts.start_fixture import late
if mode.startswith('left marker'):
    assert not code.moved()
print(code.start_revision, early.VALUE, late.VALUE, flush=True)
if mode.startswith('left marker'):
    input()
    from scripts.start_fixture import after_recovery
    print(code.moved(), after_recovery.VALUE, flush=True)
"""
        before = {"scripts/start_fixture/early.py": "VALUE = 'old'\n",
                  "scripts/start_fixture/late.py": "VALUE = 'old'\n",
                  "scripts/start_fixture/after_recovery.py": "VALUE = 'old'\n"}
        after = {path: "VALUE = 'new code'\n" for path in before}
        for mode in ("published ref", "packed ref", "detached HEAD", "marker present",
                     "left marker removed", "left marker with new HEAD"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                checkout = Path(folder) / "checkout"
                move = CheckoutMove(checkout, before=before, after=after)
                if mode == "detached HEAD":
                    _ = git(checkout, "checkout", "--detach", move.before)
                error_log = Path(folder) / "error"
                state = Path(folder) / "state"
                lock_path = state / "live-settings" / "waiting.lock"
                lock_path.parent.mkdir(parents=True)
                with lock_path.open("a") as lock, error_log.open("w") as stderr, subprocess.Popen(
                        [sys.executable, "-B", "-c", probe, str(checkout), mode],
                        cwd=Path(__file__).resolve().parents[2],
                        env={**os.environ, "XDG_STATE_HOME": str(state)},
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, text=True) as child:
                    assert child.stdin is not None and child.stdout is not None
                    output = child.stdout

                    def read_line() -> str:
                        self.assertEqual(select.select([output], [], [], 10)[0], [output], error_log.read_text())
                        line = cast(str, output.readline())
                        self.assertNotEqual(line, "", error_log.read_text())
                        return line.strip()

                    def advance() -> None:
                        assert child.stdin is not None
                        _ = child.stdin.write("\n")
                        child.stdin.flush()

                    marker = checkout / ".git" / "waiting-rows.move"
                    left_marker = mode.startswith("left marker")
                    try:
                        self.assertEqual(read_line(), "ready")
                        if mode == "marker present" or left_marker:
                            if not left_marker:
                                fcntl.flock(lock, fcntl.LOCK_EX)
                            _ = marker.write_text("{}")
                            _ = git(checkout, "read-tree", "-m", "-u", move.before, move.after)
                        advance()
                        self.assertEqual(read_line(), "first new code" if marker.exists() else "first old")
                        if mode == "marker present":
                            advance()
                            self.assertEqual(select.select([output], [], [], 0.2)[0], [])
                            _ = git(checkout, "update-ref", "HEAD", move.after, move.before)
                            marker.unlink()
                            fcntl.flock(lock, fcntl.LOCK_UN)
                        elif left_marker:
                            advance()
                            self.assertEqual(read_line(), f"{move.before} new code old")
                            if mode == "left marker removed":
                                marker.unlink()
                            else:
                                _ = git(checkout, "update-ref", "HEAD", move.after, move.before)
                            advance()
                        else:
                            move.move()
                            if mode == "packed ref":
                                _ = git(checkout, "pack-refs", "--all")
                            advance()
                        remaining, _ = child.communicate(timeout=10)
                        self.assertEqual(child.returncode, 0, error_log.read_text())
                        if left_marker:
                            self.assertEqual(remaining.splitlines(), ["True old"])
                            self.assertEqual(error_log.read_text().splitlines(),
                                             [f"live_code: {marker}: the move did not finish"])
                        else:
                            self.assertEqual(remaining.splitlines(),
                                             ["reexec new code", f"{move.after} new code new code"])
                            self.assertEqual(error_log.read_text(), "")
                    finally:
                        if child.poll() is None:
                            child.kill()

    def test_a_late_import_uses_the_start_commit_after_a_move(self) -> None:
        checkout = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = git(checkout, "init", "-q")
        fixture = checkout / "scripts" / "move_fixture"
        fixture.mkdir(parents=True)
        _ = (fixture / "m1.py").write_text("VALUE = 'old'\n")
        _ = (fixture / "m2.py").write_text("from .m1 import VALUE\n")
        _ = (fixture / "during.py").write_text("from .m1 import VALUE\n")
        _ = (fixture / "removed.py").write_text("VALUE = 'old file'\n")
        _ = git(checkout, "add", ".")
        _ = git(checkout, "commit", "-qm", "Old source")
        start = git(checkout, "rev-parse", "HEAD")
        _ = (fixture / "m1.py").write_text("NEW_VALUE = 'new'\n")
        _ = (fixture / "m2.py").write_text("from .m1 import NEW_VALUE as VALUE\n")
        _ = (fixture / "during.py").write_text("from .m1 import NEW_VALUE as VALUE\n")
        (fixture / "removed.py").unlink()
        _ = git(checkout, "commit", "-qam", "New source")
        target = git(checkout, "rev-parse", "HEAD")
        _ = git(checkout, "reset", "-q", "--hard", start)
        _ = git(checkout, "pack-refs", "--all")
        probe = """
import subprocess
import sys
from pathlib import Path
from scripts.lib import live_code

checkout = Path(sys.argv[1])
sys.path.insert(0, str(checkout))
code = live_code.start(checkout)
from scripts.move_fixture import m1
assert m1.VALUE == 'old'
assert not code.moved()
marker = checkout / '.git' / 'waiting-rows.move'
marker.write_text('{}')
subprocess.run(['git', '-C', str(checkout), 'read-tree', '-m', '-u', sys.argv[2], sys.argv[3]], check=True)
from scripts.move_fixture import during
assert during.VALUE == 'old'
subprocess.run(['git', '-C', str(checkout), 'update-ref', 'HEAD', sys.argv[3], sys.argv[2]], check=True)
marker.unlink()
from scripts.move_fixture import m2, removed
print(code.moved(), m2.VALUE, removed.VALUE)
"""
        result = subprocess.run([sys.executable, "-B", "-c", probe, str(checkout), start, target],
            cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "True old old file\n")

    def test_restart_keeps_the_named_descriptor_and_process(self) -> None:
        probe = """
import os
from scripts.lib import live_code

if 'LIVE_CODE_FIXTURE_FD' not in os.environ:
    reader, writer = os.pipe()
    os.write(writer, b'from the first interpreter')
    os.close(writer)
    assert not os.get_inheritable(reader)
    live_code.restart(keep_fds=(reader,), extra_env={
        'LIVE_CODE_FIXTURE_FD': str(reader), 'LIVE_CODE_FIXTURE_PID': str(os.getpid())})
assert os.getpid() == int(os.environ['LIVE_CODE_FIXTURE_PID'])
print(os.read(int(os.environ['LIVE_CODE_FIXTURE_FD']), 128).decode())
"""
        result = subprocess.run([sys.executable, "-c", probe], cwd=Path(__file__).resolve().parents[2],
            capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "from the first interpreter\n")
