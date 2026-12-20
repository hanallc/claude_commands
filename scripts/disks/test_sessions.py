from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.disks import measure, sessions
from scripts.disks.test_measure import FIXTURES
from scripts.disks.sessions import State
from scripts.lib import scratch, session_folder
from scripts.message import session_records

GIB = 1 << 30


class ReadSessionsTests(unittest.TestCase):
    def test_sessions_show_largest_first_with_held_folders_and_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(os.path.realpath(directory)) / "session"
            for name, session_id in (("fps", "a1"), ("lfo", "b2"), ("demo-impl", ""), ("bare", None)):
                (root / name).mkdir(parents=True)
                if session_id is not None:
                    session_folder.write_record(root / name, {"owner": name, "session_id": session_id})
            (root / ".id").mkdir()
            (root / "link").symlink_to(root / "fps")
            _ = (root / "notes.txt").write_text("")
            data = measure.read_report(FIXTURES / "completed.json")
            sample = data["roots"][1]["folders"]["/session/report"]
            data["roots"][1]["path"] = str(root)
            data["roots"][1]["folders"] = {
                str(root / "fps"): sample,
                str(root / "lfo"): {"bytes": 0, "measured_at": sample["measured_at"]},
                str(root / "demo-impl"): {"bytes": 0, "measured_at": None},
            }
            data["roots"][0]["folders"]["/build/session/bare"] = sample
            holds: dict[str, scratch.Hold] = {
                str(root / "fps" / "run"): {"task": "phase:fps/3", "maker": "x", "reason": "", "made": 1.0, "ended": 0.0},
                str(root / "fps" / "center-shot"): {"task": "phase:fps/3", "maker": "x", "reason": "", "made": 1.0, "ended": 5.0},
                str(root / "fps"): {"task": "phase:fps/3", "maker": "x", "reason": "", "made": 1.0, "ended": 0.0},
                str(root / "other" / "run"): {"task": "phase:x/1", "maker": "x", "reason": "", "made": 1.0, "ended": 0.0}}

            states: dict[str, State] = {"a1": "running", "b2": "ended"}

            def state(session_id: str) -> State:
                return states.get(session_id, "unknown")

            report = sessions.read_sessions(root, session_folder.session_folders(root), data, holds, state)
        self.assertEqual(report["root"], str(root))
        self.assertEqual([(row["name"], row["size"], row["state"]) for row in report["sessions"]],
                         [("fps", 25 * GIB, "running"), ("bare", None, "unknown"), ("demo-impl", 0, "unknown"),
                          ("lfo", 0, "ended")])
        self.assertEqual([row["measured_at"] for row in report["sessions"]],
                         [sample["measured_at"], None, None, sample["measured_at"]])
        self.assertEqual(report["sessions"][0]["held"], [{"name": "center-shot", "task": "phase:fps/3", "ended": True},
                                                         {"name": "run", "task": "phase:fps/3", "ended": False}])
        self.assertEqual([row["held"] for row in report["sessions"][1:]], [[], [], []])

    def test_a_report_reads_the_session_registry_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("fps", "lfo"):
                (root / name).mkdir()
                session_folder.write_record(root / name, {"owner": name, "session_id": name + "-id"})
            with (mock.patch.object(scratch, "holds", return_value={}),
                  mock.patch.object(session_records, "read_registry",
                                    return_value=session_records.RegistryRead((), ())) as registry):
                report = sessions.session_report(root, session_folder.session_folders(root), measure.read_report(FIXTURES / "first-walk.json"))
        self.assertEqual(registry.call_count, 1)
        self.assertEqual([(row["name"], row["state"]) for row in report["sessions"]],
                         [("fps", "ended"), ("lfo", "ended")])

if __name__ == "__main__":
    _ = unittest.main()
