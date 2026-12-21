"""Test registry evidence through the shared reader."""

from collections.abc import Iterator
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from typing import cast, final, override
from unittest.mock import patch

from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import session_records


@final
class TranscriptScanTests(unittest.TestCase):
    def test_failed_projects_scan_does_not_hide_transcripts_in_other_roots(self) -> None:
        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        unreadable, readable = home / ".claude", home / ".claude2"
        project = readable / "projects" / "fixture"
        project.mkdir(parents=True)
        (project / "found.jsonl").touch()
        glob = Path.glob

        def scan(root: Path, pattern: str) -> Iterator[Path]:
            if root == unreadable / "projects":
                raise PermissionError("fixture cannot scan projects")
            yield from glob(root, pattern)

        with (patch.object(session_records, "config_dirs", return_value=[unreadable, readable]),
              patch.object(Path, "glob", autospec=True, side_effect=scan)):
            self.assertEqual(session_records.transcript_session_ids({"found", "missing"}), {"found"})


@final
class SessionRegistryFolderTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.retry_config = Path()

    @override
    def setUp(self) -> None:
        config = Path(self.enterContext(TemporaryDirectory()))
        self.retry_config = config / "session_retries.conf"
        _ = write_config_fixture(self.retry_config, "registry_reads=4\nregistry_delay_seconds=0.1\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(config)})))

    def test_retry_policy_reads_the_current_fixture_values(self) -> None:
        self.assertEqual(session_records.retry_policy(), session_records.SessionRetryPolicy(4, 0.1))
        committed = self.retry_config.read_text()
        for setting, expected in (("0.25", 0.25), ("typo", 0.1)):
            with (self.subTest(setting=setting),
                  patch.object(conf, "_committed_files", return_value=iter((committed,)))):
                _ = write_config_fixture(self.retry_config, f"registry_reads=1\nregistry_delay_seconds={setting}\n")
                self.assertEqual(session_records.retry_policy(), session_records.SessionRetryPolicy(1, expected))

    def test_retry_policy_refuses_values_outside_the_limits(self) -> None:
        for key, value in (("registry_reads", "0"), ("registry_reads", "2.5"),
                           ("registry_delay_seconds", "0"), ("registry_delay_seconds", "-0.1"),
                           ("registry_delay_seconds", "inf")):
            with self.subTest(key=key, value=value):
                _ = write_config_fixture(self.retry_config, "registry_reads=4\nregistry_delay_seconds=0.1\n")
                _ = write_config_fixture(self.retry_config, f"{key}={value}\n")
                with self.assertRaisesRegex(conf.Unusable, key):
                    _ = session_records.retry_policy()

    def test_missing_registry_preserves_unknown_evidence(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory())) / "sessions"
        with patch.object(session_records, "sessions_dir", return_value=directory):
            registry = session_records.read_registry()
            self.assertEqual(registry, session_records.RegistryRead((), (directory,)))
            self.assertEqual(session_records.enumerate_running_sessions(registry=registry),
                             session_records.RunningSessionEnumeration((), (directory,)))
            unknown = session_records.SessionLivenessUnknown(f"session registry unreadable: {directory}")
            self.assertEqual(session_records.session_liveness("absent", registry), unknown)
            self.assertEqual(session_records.session_processes("absent"), unknown)

    def test_running_enumeration_returns_a_retry_policy_read_error(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        with (patch.object(session_records, "sessions_dir", return_value=directory),
              patch.object(session_records, "retry_policy", side_effect=PermissionError("retry policy denied"))):
            self.assertEqual(session_records.enumerate_running_sessions(),
                             session_records.RunningSessionDiscoveryFailed(
                                 "session registry discovery failed: retry policy denied"))

    def test_registry_uses_start_time_when_update_time_is_absent(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        path = directory / "session.json"
        record = {"pid": 123, "sessionId": "known", "name": "fixture",
                  "messagingSocketPath": "", "procStart": "77"}
        for timestamps, expected in (
            ({"startedAt": 1}, 1),
            ({"startedAt": 1, "updatedAt": 2}, 2),
            ({}, None),
            ({"startedAt": True}, None),
            ({"startedAt": 1, "updatedAt": False}, None),
            ({"startedAt": 1, "updatedAt": None}, None),
        ):
            with self.subTest(timestamps=timestamps):
                _ = path.write_text(json.dumps({**record, **timestamps}))
                reading = session_records.read_registry(directory=directory, single_scan=True)
                if expected is None:
                    self.assertEqual(reading, session_records.RegistryRead((), (path,)))
                else:
                    self.assertEqual(reading.unreadable, ())
                    entry, = reading.entries
                    self.assertEqual(entry.record["updatedAt"], expected)
                    self.assertEqual(entry.record.get("procStart"), "77")

    def test_unreadable_record_prevents_proof_of_absence_or_a_complete_pid_list(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        unreadable = directory / "unfinished.json"
        _ = unreadable.write_text("{")
        _ = (directory / "good.json").write_text(json.dumps({
            "pid": 123, "sessionId": "known", "name": "fixture", "messagingSocketPath": "", "updatedAt": 1,
        }))
        with (patch.object(session_records, "sessions_dir", return_value=directory),
              patch.object(session_records, "running_session", return_value=True)):
            registry = session_records.read_registry()
            unknown = session_records.SessionLivenessUnknown(f"session registry unreadable: {unreadable}")
            self.assertEqual(session_records.session_liveness("absent", registry), unknown)
            self.assertEqual(session_records.session_liveness("known", registry), session_records.LiveSessionProcess(123))
            for identity in ("absent", "known"):
                with self.subTest(identity=identity):
                    self.assertEqual(session_records.session_processes(identity), unknown)

    def test_a_starting_record_of_another_conversation_leaves_liveness_known(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        other = "0b7f5bc1-0fd4-4c0a-9c38-6f0f4a5c3d21"
        # A Claude process writes its name and socket after its first record.
        _ = (directory / "4242.json").write_text(json.dumps({"pid": 4242, "sessionId": other, "procStart": "77"}))
        _ = (directory / "123.json").write_text(json.dumps({
            "pid": 123, "sessionId": "known", "name": "fixture", "messagingSocketPath": "", "updatedAt": 1,
        }))
        with (patch.object(session_records, "sessions_dir", return_value=directory),
              patch.object(session_records, "retry_policy", return_value=session_records.SessionRetryPolicy(2, 0)),
              patch.object(session_records, "process_start", return_value="77"),
              patch.object(os, "kill"),
              patch.object(session_records, "running_session", return_value=True)):
            self.assertEqual(session_records.session_liveness("known"), session_records.LiveSessionProcess(123))
            self.assertEqual(session_records.session_liveness("absent"), session_records.SessionNotLive())
            self.assertEqual(session_records.session_processes("known"), session_records.SessionProcesses((123,)))
            unknown = session_records.session_liveness(other)
        self.assertIsInstance(unknown, session_records.SessionLivenessUnknown)

    def test_unreadable_registry_preserves_unknown_evidence(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        with (patch.object(session_records, "sessions_dir", return_value=directory),
              patch.object(Path, "iterdir", side_effect=PermissionError("registry denied"))):
            registry = session_records.read_registry()
            self.assertEqual(registry, session_records.RegistryRead((), (directory,)))
            self.assertEqual(session_records.session_liveness("absent", registry),
                             session_records.SessionLivenessUnknown(f"session registry unreadable: {directory}"))

    def test_liveness_keeps_the_target_record_when_a_later_retry_cannot_start(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        target, unreadable = directory / "123.json", directory / "other.json"
        _ = target.write_text(json.dumps({
            "pid": 123, "sessionId": "known", "name": "fixture", "messagingSocketPath": "", "updatedAt": 1,
        }))
        _ = unreadable.write_text("{")
        with (patch.object(session_records, "sessions_dir", return_value=directory),
              patch.object(Path, "iterdir", return_value=iter((target, unreadable))),
              patch.object(session_records, "retry_policy", return_value=session_records.SessionRetryPolicy(2, 0.5)),
              patch.object(session_records, "running_session", return_value=True),
              patch.object(time, "monotonic", return_value=0.5),
              patch.object(time, "sleep") as sleep):
            self.assertEqual(session_records.session_liveness("known", deadline=0.75),
                             session_records.LiveSessionProcess(123))
            sleep.assert_not_called()

    def test_liveness_reports_the_unreadable_path_when_the_last_read_finishes_late(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        unreadable = directory / "unfinished.json"
        now = 0.25

        def read() -> str:
            nonlocal now
            now = 0.5
            return "{"

        with (patch.object(session_records, "sessions_dir", return_value=directory),
              patch.object(Path, "iterdir", return_value=iter((unreadable,))),
              patch.object(Path, "read_text", side_effect=read) as read_text,
              patch.object(session_records, "retry_policy", return_value=session_records.SessionRetryPolicy(1, 0.125)),
              patch.object(time, "monotonic", lambda: now)):
            result = session_records.session_liveness("known", deadline=0.375)
        self.assertIsInstance(result, session_records.SessionLivenessUnknown)
        assert isinstance(result, session_records.SessionLivenessUnknown)
        self.assertEqual(result.reason, f"session registry unreadable: {unreadable}")
        self.assertEqual(result.unreadable_registry, (unreadable,))
        read_text.assert_called_once_with()

    def test_process_lookup_reads_its_record_once_after_the_deadline(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        path = directory / "123.json"
        record = {"pid": 123, "sessionId": "known", "name": "fixture", "messagingSocketPath": "",
                  "procStart": "77", "updatedAt": 1}
        _ = path.write_text(json.dumps(record))
        process = session_records.LiveSessionProcess(123, "77")
        read_text = Path.read_text
        for now, expected in ((0.30, process), (0.40, session_records.SessionLivenessUnknown(
                "process identity read deadline passed for pid 123"))):
            reads = 0

            def read(candidate: Path, encoding: str | None = None, errors: str | None = None) -> str:
                nonlocal reads
                if candidate == path:
                    reads += 1
                return read_text(candidate, encoding=encoding, errors=errors)

            with (self.subTest(now=now),
                  patch.object(session_records, "sessions_dir", return_value=directory),
                  patch.object(session_records, "process_start", return_value="77"),
                  patch.object(os, "kill"),
                  patch.object(Path, "read_text", read),
                  patch.object(time, "monotonic", return_value=now)):
                observed = session_records.session_liveness_at_process("known", process, deadline=0.25)
                self.assertEqual(observed, expected)
                self.assertEqual(reads, 1)

    def test_process_lookup_explains_why_the_record_cannot_confirm_its_session(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        path = directory / "123.json"
        record = {"pid": 123, "sessionId": "known", "name": "fixture", "messagingSocketPath": "",
                  "procStart": "77", "updatedAt": 1}
        for contents, reason in (
                ("{", f"session registry unreadable: {path}"),
                (json.dumps({**record, "pid": 456}), f"session registry PID does not match pid 123: {path}"),
                (json.dumps({**record, "procStart": "88"}), f"session registry process start does not match pid 123: {path}"),
                (json.dumps({**record, "sessionId": "other"}), f"session registry identifies another session: {path}"),
                (None, f"session registry file is missing: {path}")):
            with (self.subTest(contents=contents),
                  patch.object(session_records, "sessions_dir", return_value=directory),
                  patch.object(session_records, "process_start", return_value="77"),
                  patch.object(os, "kill")):
                if contents is None:
                    path.unlink()
                else:
                    _ = path.write_text(contents)
                self.assertEqual(session_records.session_liveness_at_process(
                    "known", session_records.LiveSessionProcess(123, "77"), deadline=float("inf")),
                    session_records.SessionLivenessUnknown(reason))
