from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from collections.abc import Iterator
from pathlib import Path, PurePath
from typing import cast
from unittest import mock

from scripts.alerts import active, registry
from scripts.disks import measure, report_health
from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture

FIXTURES = Path(__file__).with_name("fixtures")


def successive_reports(directory: Path, names: tuple[str, ...]) -> Iterator[measure.SizeReport]:
    path = directory / "sizes.json"
    config = directory / "disks.conf"
    _ = write_config_fixture(config, f"tonnage_file={path}\n")
    settings = conf.read(config)
    samples = measure.ReportSamples()
    for name in names:
        _ = path.write_bytes((FIXTURES / f"{name}.json").read_bytes())
        yield samples.read(settings)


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
    def test_missing_report_opens_one_alert_immediately_and_only_a_fresh_valid_report_clears_it(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(folder / "state")})))
        path, config, cache = folder / "sizes.json", folder / "disks.conf", folder / "last.json"
        _ = write_config_fixture(config, f"tonnage_file.natedev={path}\n")
        settings = conf.read(config)
        saved = measure.read_report(FIXTURES / "ready.json")
        start = saved["updated_at"]
        samples = measure.ReportSamples(cache)
        watch = report_health.SizeReportWatch(samples)
        number = registry.DISKS_REPORT_ALERT
        state_root = folder / "services"
        record = state_root / folder.name / "service-turned-on"
        record.parent.mkdir(parents=True)
        absent = subprocess.CompletedProcess([], 0, b"not-found\n")
        _ = path.write_text(json.dumps(saved))
        with (mock.patch.object(conf, "local_host_key_name", return_value="natedev"),
              mock.patch.object(report_health, "STATE_ROOT", state_root),
              mock.patch.object(report_health, "run", return_value=absent) as systemctl,
              mock.patch.object(report_health, "time", return_value=start + 100.0) as clock):
            self.assertIsInstance(watch.read(settings), dict)
            path.unlink()
            fault = report_health.UnavailableSizeReport(404, "The size report is not available.", "fault")
            not_on = report_health.UnavailableSizeReport(404, "Folder sizes are not on yet.", "not_on_yet")
            with mock.patch.object(report_health, "STATE_ROOT", config):
                self.assertEqual(watch.read(settings), fault)
                self.assertIn(number, active.active())
                systemctl.assert_not_called()
            self.assertEqual(watch.read(settings), not_on)
            systemctl.assert_called_once_with(
                ["systemctl", "show", "-p", "LoadState", "--value", f"{folder.name}.service"],
                capture_output=True, timeout=2,
            )
            self.assertEqual(active.active(), {})
            for result in (subprocess.CompletedProcess([], 0, b"loaded\n"),
                           subprocess.CompletedProcess([], 1, b"not-found\n"),
                           subprocess.CompletedProcess([], 0, b"not-found\nloaded\n"),
                           subprocess.TimeoutExpired("systemctl", 2), FileNotFoundError()):
                with self.subTest(result=result):
                    systemctl.side_effect = [result, absent]
                    self.assertEqual(watch.read(settings), fault)
                    self.assertIn(number, active.active())
                    self.assertEqual(watch.read(settings), not_on)
                    self.assertEqual(active.active(), {})
            systemctl.reset_mock(side_effect=True)
            record.touch()
            self.assertEqual(watch.read(settings), fault)
            first_alert = active.active()[number]
            _ = path.write_text("{")
            self.assertEqual(watch.read(settings),
                             report_health.UnavailableSizeReport(503, "The size report could not be read.", "fault"))
            self.assertEqual(active.active(), {number: first_alert})
            clock.return_value = start + 101.0
            restarted_samples = measure.ReportSamples(cache)
            restarted = report_health.SizeReportWatch(restarted_samples)
            _ = path.write_text(json.dumps(saved))
            self.assertEqual(restarted.read(settings),
                             report_health.UnavailableSizeReport(503, "The size report has not been updated.", "fault"))
            systemctl.assert_not_called()
            self.assertEqual(active.active(), {number: first_alert})
            fallback = restarted_samples.last_complete(settings)
            assert isinstance(fallback, dict)
            self.assertEqual(fallback["roots"][0]["folders"], saved["roots"][0]["folders"])
            saved["updated_at"] = start + 101
            _ = path.write_text(json.dumps(saved))
            self.assertIsInstance(restarted.read(settings), dict)
            self.assertEqual(active.active(), {})

    def test_only_the_configured_host_reads_the_report_and_alerts_on_invalid_data(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(folder / "state")})))
        path, config = folder / "sizes.json", folder / "disks.conf"
        _ = write_config_fixture(config, f"tonnage_file.natedev={path}\n")
        _ = path.write_text("{")
        settings = conf.read(config)
        samples = measure.ReportSamples()
        watch = report_health.SizeReportWatch(samples)
        with mock.patch.object(conf, "local_host_key_name", return_value="natedev"):
            self.assertEqual(watch.read(settings),
                             report_health.UnavailableSizeReport(503, "The size report could not be read.", "fault"))
            self.assertIn(registry.DISKS_REPORT_ALERT, active.active())
        with (mock.patch.object(conf, "local_host_key_name", return_value="mac"),
              mock.patch.object(samples, "read") as read):
            self.assertEqual(watch.read(settings), report_health.UnavailableSizeReport(
                404, "This host has no size report setting.", "no_setting"))
            read.assert_not_called()
            self.assertEqual(active.active(), {})

    def test_the_report_keeps_samples_from_the_previous_walk(self) -> None:
        names = ("first-walk", "ready", "rewalk", "completed")
        with tempfile.TemporaryDirectory() as directory:
            first, ready, rewalk, completed = successive_reports(Path(directory), names)
        self.assertEqual((first["roots"][0]["state"], first["roots"][0]["walked_at"]), ("walking", None))
        self.assertEqual(rewalk["roots"][0]["state"], "walking")
        partial = measure.read_report(FIXTURES / "rewalk.json")["roots"][0]["folders"]
        original = ready["roots"][0]["folders"]
        self.assertNotEqual(partial["/build/cargo"]["bytes"], original["/build/cargo"]["bytes"])
        self.assertNotEqual(partial["/build/cargo"]["measured_at"], original["/build/cargo"]["measured_at"])
        self.assertIn("/build/new", partial)
        self.assertEqual(rewalk["roots"][0]["folders"], ready["roots"][0]["folders"])
        root, session, error = completed["roots"]
        self.assertEqual(root["state"], "ready")
        self.assertNotIn("/build/removed", root["folders"])
        self.assertEqual(root["folders"]["/build/awaiting"], {"bytes": 0, "measured_at": None})
        self.assertEqual(root["folders"]["/build/empty"]["bytes"], 0)
        self.assertIsNotNone(root["folders"]["/build/empty"]["measured_at"])
        self.assertIn("/session/report", session["folders"])
        self.assertEqual((error["state"], error["error"]), ("error", "The filesystem does not support file handles."))

    def test_a_first_walk_does_not_show_partial_samples_as_complete(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            (walking,) = successive_reports(Path(directory), ("rewalk",))
        self.assertEqual(walking["roots"][0]["folders"]["/build/cargo"], {"bytes": 0, "measured_at": None})
        self.assertEqual(walking["roots"][1]["folders"]["/session/report"]["bytes"], 25 * (1 << 30))

    def test_an_error_keeps_the_current_folder_list(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sizes.json"
            config = Path(directory) / "disks.conf"
            _ = write_config_fixture(config, f"tonnage_file={path}\n")
            settings = conf.read(config)
            ready = measure.read_report(FIXTURES / "ready.json")
            _ = path.write_text(json.dumps(ready))
            samples = measure.ReportSamples()
            _ = samples.read(settings)
            root = ready["roots"][0]
            root["state"] = "error"
            root["error"] = "The root could not be read."
            del root["folders"]["/build/removed"]
            _ = path.write_text(json.dumps(ready))
            self.assertEqual(samples.read(settings)["roots"][0]["folders"], root["folders"])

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

    def test_attempt_id_accepts_only_unsigned_64_bit_integers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sizes.json"
            source = (FIXTURES / "restart.json").read_text()
            for value in (0, 1, (1 << 64) - 1):
                with self.subTest(value=value):
                    _ = path.write_text(source.replace('"attempt_id": 1', f'"attempt_id": {value}'))
                    self.assertEqual(measure.read_report(path)["roots"][0].get("attempt_id"), value)
            for value in ("build-1", "1", True, False, -1, 1.0, None, 1 << 64):
                with self.subTest(value=value):
                    _ = path.write_text(source.replace('"attempt_id": 1', f'"attempt_id": {json.dumps(value)}'))
                    with self.assertRaisesRegex(ValueError, "invalid attempt ID"):
                        _ = measure.read_report(path)

    def test_the_report_uses_folders_when_additive_fields_are_present(self) -> None:
        report = measure.read_report(FIXTURES / "additive-fields.json")
        root = report["roots"][0]
        self.assertEqual(root.get("attempt_id"), 2)
        self.assertEqual(root["folders"], {"/build": {"bytes": 600 * (1 << 30), "measured_at": report["updated_at"]}})

    def test_a_walking_report_can_reuse_samples_from_a_cache_with_old_ids(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sizes.json"
            config = Path(directory) / "disks.conf"
            cache = Path(directory) / measure.COMPLETE_SAMPLES_FILE
            _ = write_config_fixture(config, f"tonnage_file={path}\n")
            ready = (FIXTURES / "ready.json").read_text().replace('"attempt_id": 1', '"attempt_id": "old-id"')
            _ = cache.write_text(ready.replace('"version": 2,', f'"version": 2, "source": {json.dumps(str(path))},'))
            _ = path.write_bytes((FIXTURES / "rewalk.json").read_bytes())
            root = measure.ReportSamples(cache).read(conf.read(config))["roots"][0]
        self.assertEqual(root.get("attempt_id"), 2)
        self.assertIn("/build/removed", root["folders"])

    def test_rewalk_uses_each_reported_root_and_keeps_the_previous_walk_times(self) -> None:
        report = measure.read_report(FIXTURES / "completed.json")
        report["publication_ns"] = "1796750020000000001"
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
        self.assertEqual(request.get("publication_ns"), report["publication_ns"])
        self.assertEqual(request["roots"], [
            {"path": "/build", "state": "ready", "walked_at": report["roots"][0]["walked_at"], "error": None,
             "attempt_id": 2},
            {"path": "/archive", "state": "error", "walked_at": None,
             "error": "The filesystem does not support file handles.", "attempt_id": 2},
        ])
        self.assertEqual(request["failures"], ["/session: Could not open the socket."])

    def test_rewalk_joins_a_walk_in_progress(self) -> None:
        report = measure.read_report(FIXTURES / "first-walk.json")
        with mock.patch("scripts.disks.measure.subprocess.run") as run:
            request = measure.rewalk(report, 30)
        run.assert_not_called()
        self.assertEqual(request["roots"], [
            {"path": "/build", "state": "walking", "walked_at": None, "error": None, "attempt_id": 1},
        ])


if __name__ == "__main__":
    _ = unittest.main()
