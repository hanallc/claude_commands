"""The Verify placement release wait keeps to the wait memory limit (List 2710)."""
from __future__ import annotations

from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.waiter_memory_test_support import assert_waiter_memory, sampled

VERIFY = Path(__file__).resolve().with_name("verify.sh")


def release_functions() -> str:
    """The shell functions that wait_for_verify_placement_release gives its waiter, read from verify.sh."""
    text = VERIFY.read_text()
    found = re.search(r"release=\$\(declare -f ([\w ]+)\)", text)
    assert found is not None, "verify.sh no longer builds the release waiter with declare -f"
    bodies: list[str] = []
    for name in found.group(1).split():
        body = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.MULTILINE | re.DOTALL)
        assert body is not None, f"verify.sh has no function {name}"
        bodies.append(body.group(0))
    return "".join(bodies)


@unittest.skipUnless(sys.platform == "linux", "requires Linux memory accounting")
class PlacementWaitMemoryTests(unittest.TestCase):
    def test_the_placement_release_wait_keeps_to_the_wait_memory_limit(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            watched = root / "watched"
            _ = watched.write_text("")
            check = root / "check.sh"
            # Status 3 with the file stamp asks the waiter to watch the file until it changes or the poll time ends.
            _ = check.write_text(f'printf "watch %s\\n" "{watched}"\n'
                                 + f"stat -L -c 'stamp %n %.9Y %i' -- \"{watched}\"\nexit 3\n")
            release = (release_functions()
                       + f"HOLD_WAIT_DIR={root} PY=/bin/sh LOCAL_RELEASE_WAIT_SCRIPT={check}\n"
                       + "BUILDLOG_CALL_ID=fixture PLACEMENT_EPISODE=fixture BUILD_TARGETS_POLL_S=1\n"
                       + 'VERIFY_EXIT_STDERR_FD=""\nwait_for_placement resource hold\n')
            with subprocess.Popen(["bash", "-c", release, "placement-release"], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) as waiter:
                with sampled(waiter.pid) as peak:
                    output, errors = waiter.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(waiter.returncode, 0, output + errors)
            assert_waiter_memory(self, peak, "Verify placement release wait")
