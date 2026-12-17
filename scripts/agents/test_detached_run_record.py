"""Check the reader for saved detached runs."""

import json
import tempfile
import unittest
from pathlib import Path

from scripts.agents import detached_run_record


class DetachedRunRecordTests(unittest.TestCase):
    def test_reader_ignores_old_worker_notice_fields(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "run.json"
            record: dict[str, object] = {
                "run_id": "run", "status": "finished", "session_dir": folder,
                "worker": "worker", "staff_id": "member", "label": "check",
                "command": ["true"], "log": str(path.with_suffix(".log")),
                "started_at": 1, "pid": 42, "director_dir": folder, "done_message_file": "",
                "delivery": "sent: worker", "exit_code": 0,
            }
            for accepted, waits in ((True, 2), (False, "unused")):
                with self.subTest(accepted=accepted, waits=waits):
                    record.update(blocked_notice_accepted=accepted, input_box_waits=waits,
                                  input_box_notice_accepted=accepted)
                    _ = path.write_text(json.dumps(record))
                    saved = detached_run_record.read_detached_record(path)
                    self.assertEqual(saved.get("delivery"), "sent: worker")


if __name__ == "__main__":
    _ = unittest.main()
