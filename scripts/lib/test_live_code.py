"""Test checkout moves and re-exec in separate processes."""
from pathlib import Path
import subprocess
import sys
import tempfile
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

    def __init__(self, checkout: Path) -> None:
        self.checkout: Path = checkout
        checkout.mkdir()
        _ = git(checkout, "init", "-q")
        _ = git(checkout, "commit", "-q", "--allow-empty", "-m", "Before")
        self.before: str = git(checkout, "rev-parse", "HEAD")
        _ = git(checkout, "commit", "-q", "--allow-empty", "-m", "After")
        self.after: str = git(checkout, "rev-parse", "HEAD")
        _ = git(checkout, "reset", "-q", "--hard", self.before)
        self.code: live_code.CheckoutCode = live_code.CheckoutCode(checkout)

    def move(self) -> None:
        _ = git(self.checkout, "reset", "-q", "--hard", self.after)


class LiveCodeTests(unittest.TestCase):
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
