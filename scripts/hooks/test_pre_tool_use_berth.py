"""Test Claude edit attribution against a fixture cargo-berth."""
from __future__ import annotations

import json
import os
import runpy
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol, cast, final, override
from unittest import mock

from scripts.berth import work_name
from scripts.direct import phase_reservation
from scripts.direct.test_phase_reservation import isolate_fixture_git
from scripts.production import staff


class _Decide(Protocol):
    def __call__(self, raw: str, *, claude: bool) -> int: ...


@final
class ClaudeBerthTests(unittest.TestCase):
    folder: Path = Path()
    repo: Path = Path()
    session_dir: Path = Path()
    calls: list[tuple[list[str], str, object]] = []
    head = ""
    record = staff.StaffSnapshot(())

    @override
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        isolate_fixture_git(self, self.folder)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.folder)})))
        self.repo = self.folder / "repo"
        self.session_dir = self.folder / "run"
        self.session_dir.mkdir()
        _ = subprocess.run(["git", "init", "-qb", "main", str(self.repo)], check=True, capture_output=True)
        _ = subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Fixture",
                            "-c", "user.email=fixture@example.test", "commit", "--allow-empty", "-qm", "Base"],
                           check=True, capture_output=True)
        self.head = phase_reservation.commit_id(self.repo, "HEAD")
        owner = staff.StaffRow(staff.StaffId("owner"), "unit", "fixture.unit with space", staff.StaffRoot(),
                               current_session=staff.StaffId("fixture-session"), run=staff.OpenRun(self.session_dir),
                               worktree=staff.PresentWorktree("natedev", self.repo))
        self.record = staff.StaffSnapshot(rows=(owner,))
        _ = self.enterContext(mock.patch.object(staff, "local_snapshot", return_value=self.record))
        _ = self.enterContext(mock.patch.object(staff, "snapshot", return_value=self.record))
        _ = self.enterContext(mock.patch.object(staff, "record_path", return_value=self.folder / "staff.json"))
        self.calls = []
        original = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[0] != "cargo-berth":
                return original(command, **options)
            environment = cast(dict[str, str], options.get("env", os.environ))
            self.calls.append((command[1:], environment.get(work_name.SESSION_ENVIRONMENT, ""), options.get("input")))
            acquired = {"reservation_id": "r1", "coordination_run_id": "c1", "phase_start_head": self.head,
                        "session_mapping_publication": {"status": "published"}}
            if command[1] == "claim":
                status, data = "claimed", acquired
            else:
                status, data = "clear", {"acquisition": acquired}
            result = {"status": status, "payload": {"kind": command[1], "data": data}}
            return subprocess.CompletedProcess(command, 0, json.dumps(result), "")

        _ = self.enterContext(mock.patch.object(subprocess, "run", side_effect=run))

    def decide(self, raw: str, *, claude: bool) -> int:
        hook = Path(__file__).with_name("pre-tool-use-berth.py")
        decide = cast(_Decide, runpy.run_path(str(hook))["decide"])
        return decide(raw, claude=claude)

    def payload(self, session: str = "fixture-session", *, cwd: Path | None = None, path: Path | None = None) -> str:
        return json.dumps({"session_id": session, "cwd": str(cwd or self.repo), "tool_name": "Edit",
                           "tool_input": {"file_path": str(path or self.repo / "example.txt")}})

    def test_the_edit_uses_the_open_work_in_its_folder(self) -> None:
        other = self.folder / "other"
        _ = subprocess.run(["git", "init", "-qb", "main", str(other)], check=True, capture_output=True)
        for phase, root in (("1", other), ("2", self.repo)):
            directory = phase_reservation.phase_directory(self.session_dir, phase)
            _ = phase_reservation.enroll(directory, phase, "board_ready")
            _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(root) + "\n")
            _ = (directory / phase_reservation.BASELINE_FILE).write_text(self.head + "\n")
            start = datetime(2026, 12, 5, 12, 13, int(phase), tzinfo=timezone.utc)
            _ = (directory / work_name.WORK_NAME_FILE).write_text(work_name.make_work_name(self.record.rows[0].name, start, ()))
        self.assertEqual(self.decide(self.payload(cwd=other), claude=True), 0)
        self.assertEqual(self.calls,
                         [
                             (["claim", "--head", self.head, "--path", "file:example.txt", "--json"],
                              "fixture.unit with space.2026-12-05.12:13:02", None),
                             (["check", "--path", "file:example.txt", "--json"],
                              "fixture.unit with space.2026-12-05.12:13:02", None),
                         ])
        self.assertEqual(phase_reservation.read_state(phase_reservation.phase_directory(self.session_dir, "2"))["kind"],
                         phase_reservation.ACTIVE)

    def test_a_first_edit_in_a_folder_starts_adhoc_work(self) -> None:
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        phase, = phase_reservation.open_phases(self.session_dir)
        name = work_name.read_work_name(phase.directory)
        self.assertEqual(phase.worktree.root, self.repo)
        self.assertTrue(work_name.has_start_time(name))
        self.assertEqual([call[0][0] for call in self.calls], ["claim", "check"])
        self.assertEqual([call[1] for call in self.calls], [name, name])
        self.assertEqual(phase_reservation.read_state(phase.directory)["kind"], phase_reservation.ACTIVE)
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        self.assertEqual([call[0][0] for call in self.calls], ["claim", "check", "check"])

    def test_a_non_unit_session_passes_its_native_session_to_the_engine_hook(self) -> None:
        payload = self.payload("producer-session")
        self.assertEqual(self.decide(payload, claude=True), 0)
        self.assertEqual(self.calls, [(["hook", "pre-tool-use"], "", payload)])

    def test_an_edit_in_a_nested_checkout_uses_that_checkouts_phase(self) -> None:
        nested = self.repo / "nested"
        _ = subprocess.run(["git", "init", "-qb", "nested", str(nested)], check=True, capture_output=True)
        names = [work_name.legacy_work_name("fixture-session", phase) for phase in ("1", "2")]
        for phase, root, name in zip(("1", "2"), (self.repo, nested), names, strict=True):
            directory = phase_reservation.phase_directory(self.session_dir, phase)
            _ = phase_reservation.enroll(directory, phase, "board_ready")
            _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(root) + "\n")
            _ = (directory / work_name.WORK_NAME_FILE).write_text(name)
        self.assertEqual(self.decide(self.payload(path=nested / "new.txt"), claude=True), 0)
        self.assertEqual(self.calls, [(["check", "--path", "file:new.txt", "--json"], names[1], None)])

    def test_a_bound_director_starts_named_adhoc_work(self) -> None:
        native = staff.native_id("00000000-0000-4000-8000-000000000010")
        owner = replace(self.record.rows[0], name="i1716-fixture", current_session=native,
                        ownership=staff.RecordedOwnership(2, "claude", "natedev"))
        record = staff.StaffSnapshot(rows=(owner,))
        paths = self.session_dir / phase_reservation.PHASE_BINDINGS
        paths.mkdir()
        _ = (paths / f"{native}.2.json").write_text(json.dumps({
            "member": owner.id, "native_session": owner.current_session, "generation": 2,
            "work": {"run": str(self.session_dir), "home": str(self.repo), "base_key": "old-session", "phases": {}},
        }))
        with (mock.patch.object(staff, "local_snapshot", return_value=record),
              mock.patch.dict(os.environ, {phase_reservation.BOUND_PHASE_ENVIRONMENT: "1"})):
            self.assertEqual(self.decide(self.payload(native), claude=True), 0)
        phase, = phase_reservation.open_phases(self.session_dir)
        name = work_name.read_work_name(phase.directory)
        self.assertTrue(work_name.has_start_time(name))
        self.assertEqual(phase_reservation.read_state(phase.directory)["kind"], phase_reservation.ACTIVE)
        self.assertEqual([call[0][0] for call in self.calls], ["claim", "check"])
        self.assertEqual([call[1] for call in self.calls], [name, name])

    def test_relative_claude_edit_checks_the_bound_phase_from_the_payload_cwd(self) -> None:
        native = staff.native_id("00000000-0000-4000-8000-000000000011")
        owner = replace(self.record.rows[0], name="i1716-fixture", current_session=native,
                        ownership=staff.RecordedOwnership(2, "claude", "natedev"))
        directory = phase_reservation.phase_directory(self.session_dir, "3")
        _ = phase_reservation.enroll(directory, "3", "board_ready")
        name = work_name.legacy_work_name("former-session", "3")
        _ = (directory / work_name.WORK_NAME_FILE).write_text(name)
        bindings = self.session_dir / phase_reservation.PHASE_BINDINGS
        bindings.mkdir()
        _ = (bindings / f"{native}.2.json").write_text(json.dumps({
            "member": owner.id, "native_session": native, "generation": 2,
            "work": {"run": str(self.session_dir), "home": str(self.repo), "base_key": "former-session",
                     "phases": {"instance-3": {"directory": "3", "key": name}}},
        }))
        subfolder = self.repo / "subfolder"
        subfolder.mkdir()
        with (mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((owner,))),
              mock.patch.dict(os.environ, {phase_reservation.BOUND_PHASE_ENVIRONMENT: "1"})):
            self.assertEqual(self.decide(self.payload(native, cwd=subfolder, path=Path("new.txt")), claude=True), 0)
        self.assertEqual(self.calls, [(["check", "subfolder/new.txt", "--json"], name, None)])

    def test_claude_worker_uses_its_dispatch_run_after_the_director_changes_runs(self) -> None:
        owner = self.record.rows[0]
        worker = staff.StaffRow(staff.StaffId("worker"), "worker", "impl", staff.ReportsTo(owner.id),
                                current_session=staff.StaffId("worker-session"))
        earlier = self.folder / "dispatch-run"
        names = [work_name.legacy_work_name(session, "7") for session in ("dispatch-session", "current-session")]
        for run, name in zip((earlier, self.session_dir), names, strict=True):
            directory = phase_reservation.phase_directory(run, "7")
            _ = phase_reservation.enroll(directory, "7", "board_ready")
            _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.repo) + "\n")
            _ = (directory / work_name.WORK_NAME_FILE).write_text(name)
        with (mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((owner, worker))),
              mock.patch.dict(os.environ, {"UNIT_RUN_DIR": str(earlier), "CLAUDE_CODE_SESSION_ID": "worker-session"})):
            self.assertEqual(self.decide(self.payload("worker-session"), claude=True), 0)
        self.assertEqual(self.calls, [(["check", "--path", "file:example.txt", "--json"], names[0], None)])

    def test_unbound_codex_unit_starts_named_adhoc_work(self) -> None:
        payload = json.dumps({"session_id": "fixture-session", "cwd": str(self.repo), "tool_name": "apply_patch",
                              "tool_input": {"command": "*** Add File: example.txt\n+example\n"}})
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-session", "UNIT_RUN_DIR": str(self.session_dir),
                                         phase_reservation.BOUND_PHASE_ENVIRONMENT: "0"}):
            self.assertEqual(self.decide(payload, claude=False), 0)
        phase, = phase_reservation.open_phases(self.session_dir)
        key = work_name.read_work_name(phase.directory)
        self.assertTrue(work_name.has_start_time(key))
        self.assertEqual([(call[0][0], call[1]) for call in self.calls], [("claim", key), ("check", key)])

    def test_open_legacy_work_uses_its_saved_name(self) -> None:
        directory = phase_reservation.phase_directory(self.session_dir, "3")
        _ = phase_reservation.enroll(directory, "3", "board_ready")
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.repo) + "\n")
        name = work_name.legacy_work_name("former-session", "3")
        _ = (directory / work_name.WORK_NAME_FILE).write_text(name)
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        self.assertEqual(self.calls, [(["check", "--path", "file:example.txt", "--json"], name, None)])
