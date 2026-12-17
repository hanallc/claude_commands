"""Name gate tests from a private process tree and land record."""
from pathlib import Path
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from scripts.lib import build_steps
from scripts.production import land_runs, staff

MERGE_ID = staff.StaffId("00000000-0000-4000-8000-0000000000e1")


class GateJobTests(unittest.TestCase):
    def test_only_a_live_natemerge_land_names_landing_tests(self) -> None:
        caller_pid = 101
        land_pid = 100
        landing = staff.StaffId("00000000-0000-4000-8000-000000000101")
        ordinary = staff.StaffId("00000000-0000-4000-8000-000000000102")
        natemerge = staff.StaffRow(MERGE_ID, "producer", "natemerge", staff.StaffRoot(),
                                 current_session=landing)
        unit = staff.StaffRow(staff.StaffId("00000000-0000-4000-8000-000000000103"),
                              "producer", "ordinary", staff.StaffRoot(), current_session=ordinary)
        cases = (
            ("first full run", (), "1000", landing, "pre-merge-test"),
            ("base check", ("--module", "lib/example"), "1000", landing, "pre-merge-test"),
            ("batch retry", (), "1000", landing, "pre-merge-test"),
            ("unit run", (), "", ordinary, "test-all"),
            ("dead land", (), "900", landing, "test-all"),
            ("non-natemerge land", (), "1000", ordinary, "test-all"),
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            proc = root / "proc"
            state = root / "state"
            records = state / "lands"
            records.mkdir(parents=True)
            land_record = records / f"{land_pid}.json"
            for pid, parent, start in ((caller_pid, land_pid, "1001"), (land_pid, 0, "1000")):
                process = proc / str(pid)
                process.mkdir(parents=True)
                fields = ["S", str(parent), *["0"] * 17, start]
                _ = (process / "stat").write_text(f"{pid} (fixture) " + " ".join(fields))
            caller = proc / str(caller_pid)
            with (patch.dict(os.environ, {"GATE_STATE_DIR": str(state)}),
                  patch.object(land_runs, "merge_staff_id", return_value=MERGE_ID),
                  patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((natemerge, unit)))):
                for name, args, recorded_start, session, expected in cases:
                    with self.subTest(name=name):
                        if recorded_start:
                            _ = land_record.write_text(json.dumps(
                                {"pid": land_pid, "start": recorded_start, "commits": ["abc123"]}))
                        else:
                            land_record.unlink(missing_ok=True)
                        _ = (proc / str(land_pid) / "environ").write_bytes(
                            f"CLAUDE_CODE_SESSION_ID={session}\0".encode())
                        command = ("python3", "gate.py", "--checkout", ".", "--tests-only", *args)
                        if name == "batch retry":
                            command = ("python3", "copies.py", "run", "--repo", str(root), "--", *command)
                        _ = (caller / "cmdline").write_bytes(("\0".join(command) + "\0").encode())
                        self.assertEqual(build_steps.gate_job_from_process(
                            "gate", caller, start_time="1001", include_landing=True), build_steps.StepJob(expected))
