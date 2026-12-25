"""Keep one complete file of rows when two processes save it."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.lib import stamped_rows
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

HEAD = {"version": 1}
CHILD = """
import sys
from pathlib import Path
from scripts.lib import stamped_rows

saved, folder = map(Path, sys.argv[1:])
print("ready", flush=True)
_ = sys.stdin.readline()
for turn in range(20):
    rows = {f"L{number}.md": stamped_rows.StampedRow((number,) * 6, [folder.name, turn]) for number in range(200)}
    stamped_rows.save(saved, {"version": 1}, {folder: rows})
"""


class StampedRowsTests(unittest.TestCase):
    def test_two_processes_that_save_leave_one_complete_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            saved = root / "counts/rows.json"
            folders = root / "first", root / "second"
            children: list[subprocess.Popen[str]] = []
            try:
                for folder in folders:
                    folder.mkdir()
                    children.append(subprocess.Popen([sys.executable, "-c", CHILD, str(saved), str(folder)], text=True,
                                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=Path(__file__).parents[2]))
                for child in children:
                    assert child.stdout
                    self.assertEqual(child.stdout.readline(), "ready\n")
                for child in children:
                    assert child.stdin
                    child.stdin.close()
                self.assertEqual([child.wait(TEST_HANG_GUARD_SECS) for child in children], [0, 0])
            finally:
                for child in children:
                    if child.poll() is None:
                        child.kill()
                    _ = child.wait()
                    for stream in (child.stdin, child.stdout):
                        if stream:
                            stream.close()
            found = [stamped_rows.read_folder(saved, HEAD, folder) for folder in folders]
            # A process that finds the lock busy does not save its rows in that turn.
            self.assertTrue(any(found))
            for folder, rows in zip(folders, found, strict=True):
                if rows:
                    self.assertEqual(len(rows), 200)
                    values = [row.value for row in rows.values()]
                    self.assertEqual(values, values[:1] * 200, f"The rows of {folder.name} come from one save.")
            self.assertEqual({path.name for path in saved.parent.iterdir()}, {"rows.json", "rows.json.lock"})


if __name__ == "__main__":
    _ = unittest.main()
