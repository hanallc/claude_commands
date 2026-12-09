from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path, PurePath
from unittest import mock

from scripts.disks import measure

FIXTURES = Path(__file__).with_name("fixtures")


class MountTests(unittest.TestCase):
    def test_read_mounts_keeps_the_device_root_and_mount_point(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            table = Path(directory) / "mountinfo"
            _ = table.write_text("\n".join((
                "1 0 259:2 / / rw - ext4 /dev/root rw",
                "2 1 254:0 / /build rw - ext4 /dev/mapper/build rw",
                "3 1 254:0 /session /session rw - ext4 /dev/mapper/build rw",
                "4 1 254:0 /my\\040disk /space\\040here rw - ext4 /dev/mapper/build rw",
                "short line")) + "\n")
            mounts = measure.read_mounts(table)
            self.assertEqual(measure.read_mounts(Path(directory) / "absent"), ())
        self.assertEqual(mounts, (
            measure.Mount("259:2", PurePath("/"), PurePath("/")),
            measure.Mount("254:0", PurePath("/"), PurePath("/build")),
            measure.Mount("254:0", PurePath("/session"), PurePath("/session")),
            measure.Mount("254:0", PurePath("/my disk"), PurePath("/space here")),
        ))


class MeasureTests(unittest.TestCase):
    def test_the_report_keeps_samples_from_the_previous_walk(self) -> None:
        first, ready, rewalk, completed = (
            measure.read_report(FIXTURES / f"{name}.json") for name in ("first-walk", "ready", "rewalk", "completed")
        )
        self.assertEqual((first["roots"][0]["state"], first["roots"][0]["walked_at"]), ("walking", None))
        self.assertEqual(rewalk["roots"][0]["state"], "walking")
        self.assertEqual(rewalk["roots"][0]["folders"], ready["roots"][0]["folders"])
        root, session, error = completed["roots"]
        self.assertEqual(root["state"], "ready")
        self.assertNotIn("/build/removed", root["folders"])
        self.assertEqual(root["folders"]["/build/awaiting"], {"bytes": 0, "measured_at": None})
        self.assertEqual(root["folders"]["/build/empty"]["bytes"], 0)
        self.assertIsNotNone(root["folders"]["/build/empty"]["measured_at"])
        self.assertIn("/session/report", session["folders"])
        self.assertEqual((error["state"], error["error"]), ("error", "The filesystem does not support file handles."))

    def test_an_invalid_report_does_not_provide_roots(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sizes.json"
            invalid: tuple[dict[str, object], ...] = (
                {"version": 1, "roots": [], "updated_at": 10}, {"version": 2, "roots": [{}], "updated_at": 20},
            )
            for value in invalid:
                with self.subTest(value=value):
                    _ = path.write_text(json.dumps(value))
                    with self.assertRaises(ValueError):
                        _ = measure.read_report(path)

    def test_rewalk_uses_each_reported_root_and_keeps_the_previous_walk_times(self) -> None:
        report = measure.read_report(FIXTURES / "completed.json")
        commands = [mock.call(["cargo-tonnage", "rewalk", "--root", root], capture_output=True,
                             text=True, errors="replace", timeout=30, check=False)
                    for root in ("/build", "/session", "/archive")]
        with mock.patch("scripts.disks.measure.subprocess.run", side_effect=[
            subprocess.CompletedProcess([], 0),
            subprocess.CompletedProcess([], 1, stderr="Could not open the socket.\nMore details."),
            subprocess.CompletedProcess([], 0),
        ]) as run:
            request = measure.rewalk(report, 30)
        self.assertEqual(run.call_args_list, commands)
        self.assertEqual(request["updated_at"], report["updated_at"])
        self.assertEqual(request["roots"], [
            {"path": "/build", "state": "ready", "walked_at": report["roots"][0]["walked_at"], "error": None},
            {"path": "/archive", "state": "error", "walked_at": None,
             "error": "The filesystem does not support file handles."},
        ])
        self.assertEqual(request["failures"], ["/session: Could not open the socket."])

    def test_rewalk_joins_a_walk_in_progress(self) -> None:
        report = measure.read_report(FIXTURES / "first-walk.json")
        with mock.patch("scripts.disks.measure.subprocess.run") as run:
            request = measure.rewalk(report, 30)
        run.assert_not_called()
        self.assertEqual(request["roots"], [{"path": "/build", "state": "walking", "walked_at": None, "error": None}])


if __name__ == "__main__":
    _ = unittest.main()
