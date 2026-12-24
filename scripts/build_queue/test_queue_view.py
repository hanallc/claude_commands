"""The fixed queue stays one row per step and explains waits once."""
from __future__ import annotations

from scripts.build_queue import admission_state
from scripts.build_queue import execution_identity
from scripts.build_queue import admission_records

from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, UNREACHABLE_WAIT_FIXTURE_SECONDS
from scripts.lint.memory_test_support import write_config_fixture, write_pressure_reading

from dataclasses import replace
import json
import os
import shlex
import struct
import subprocess
import time
import unittest
from typing import cast, override
from unittest import mock

from scripts.build_queue import placement, queue_view, queue_evidence
from scripts.build_queue.queue_wait import recorded_step
from scripts.build_queue import admission_service as service
from scripts.build_queue import admission_protocol as wire, cloud_progress, progress_profile
from scripts.build_queue.admission_wire import CloudGroup
from scripts.build_queue.admission_test_support import AdmissionFixture, only_admitted
from scripts.build_queue.placement_test_support import ManualEvidenceWorker, PlacementFixture, authorize_mac
from scripts.build_queue.placement_test_support import aws_gate_request, mac_outage_report, placement_request, read_aws_gate_evidence
from scripts.build_queue.queue_fixture import NOW, QueueFixture, head_reading
from scripts.build_queue.remote_use import BoxCpu, CpuNotReported
from scripts.lint import memory_admit as gate
from scripts.lib import conf
from scripts.lib.build_steps import StepNames
from scripts.message.unit_labels import UnitLabels
from scripts.message import unit_labels
from scripts.build_queue.queue_fixture import write_memory_config


def queue_model(fixture: QueueFixture) -> queue_view.QueueModel:
    """Read step labels from the queue fixture."""
    _ = (fixture.root / "build_steps.conf").write_text(
        "names.test-affected=test affected\n"
        + "names.gate=gate\n"
        + "prose.gate=the gate\n",
        encoding="utf-8",
    )
    with mock.patch.dict(os.environ, {"CONF_DIR": str(fixture.root)}):
        return fixture.model()


class RecordedOwnerQueueTests(unittest.TestCase):
    def test_gate_uses_the_configured_queue_name(self) -> None:
        for label, expected in (("  fixture   gate  ", "fixture gate"), ("$private", "gate")):
            with self.subTest(label=label):
                names = StepNames({"names.gate": label})
                self.assertEqual(recorded_step("gate", names), expected)

    def test_detached_and_systemd_rows_resolve_the_recorded_staff_owner(self) -> None:
        from scripts.build_queue import admission_client
        from scripts.production import staff
        from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, isolated_staff_file

        with QueueFixture() as fixture, isolated_staff_file(fixture.root / "staff.json", {}):
            runner = fixture_member("showrunner", name="hana")
            unit = fixture_member("unit", name="demo", parent=runner.id)
            worker = fixture_member("worker", name="impl", parent=unit.id)
            current = fixture_runtime_id("owner-after-session-restart")
            worker = staff.update_current_session(worker.current_session, staff.native_id(current))
            model = queue_model(fixture)
            for source, owner, ran_by in (("detached", worker, unit_labels.Runner.WORKER),
                                          ("systemd", unit, unit_labels.Runner.UNIT_DIRECTOR)):
                with self.subTest(source=source), mock.patch.dict(os.environ, {
                    "CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": "", "CLAUDE_SESSION_NAME": "",
                    "BUILDLOG_UNIT": "", "BUILDLOG_OWNER_STAFF_ID": str(owner.id),
                }), mock.patch.object(unit_labels, "newest_sessions", return_value=[]):
                    identity = admission_client.step_identity("test-affected", "/private/tree")
                    self.assertEqual(identity.session_id, owner.current_session)
                    labels = unit_labels.unit_labels_for([identity.session_id], os.environ)
                    waiter = replace(model.reading.view.waiting[0], session_id=identity.session_id,
                                     session_name=identity.name, unit=identity.unit)
                    running = replace(model.reading.view.running[0], session_id=identity.session_id,
                                      session_name=identity.name, unit=identity.unit)
                    for step in (waiter, running):
                        expected = UnitLabels(owner.name, "hana", "demo", unit_labels.OwnerRole.UNIT, ran_by)
                        self.assertEqual(queue_evidence.step_labels(step, labels), expected)

    def test_live_session_identity_takes_priority_over_the_recorded_staff_owner(self) -> None:
        from scripts.build_queue import admission_client

        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "live-session", "CLAUDE_CODE_SESSION_ID": "",
                                         "BUILDLOG_OWNER_STAFF_ID": "other-owner"}):
            self.assertEqual(admission_client.step_identity("nextest", "").session_id, "live-session")

    def test_missing_owner_records_have_explicit_labels_in_queue_evidence(self) -> None:
        from scripts.build_queue import admission_client
        from scripts.production.staff_test_support import isolated_staff_file

        with QueueFixture() as fixture, isolated_staff_file(fixture.root / "staff.json", {}):
            model = queue_model(fixture)
            for reference in ("", "missing-staff-row"):
                with self.subTest(reference=reference), mock.patch.dict(os.environ, {
                    "CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": "", "CLAUDE_SESSION_NAME": "",
                    "BUILDLOG_UNIT": "", "BUILDLOG_OWNER_STAFF_ID": reference,
                }):
                    identity = admission_client.step_identity("test-affected", "")
                    self.assertEqual(identity.session_id, "")
                    for step in (model.reading.view.waiting[0], model.reading.view.running[0]):
                        label = queue_evidence.step_labels(replace(step, session_id="", session_name="", unit=""), {})
                        self.assertEqual((label.showrunner, label.unit), ("owner not recorded", "owner not recorded"))


def with_converted_executions(reading: admission_records.QueueRead) -> admission_records.QueueRead:
    """Keep a local charge beside host-scoped executions with equal process values."""
    local = reading.view.running[0]
    local = replace(local, execution=execution_identity.ObservedExecution(
        execution_identity.ProcessExecution("local-host", "local-generation", 900, "equal-start")), assignment_host="local-host")
    remote = tuple(replace(local, session_id=f"remote-{host}", session_name=f"remote-{host}",
        promise=0, measured=admission_records.RemoteMemoryUnavailable("remote memory is unavailable"), pid=900,
        execution=execution_identity.ObservedExecution(execution_identity.ProcessExecution(host, "remote-generation", 900, "equal-start")),
        assignment_host=host) for host in ("fixture-mac", "fixture-ssh"))
    uncertain = replace(remote[0], session_id="remote-uncertain", session_name="remote-uncertain",
        pid=admission_records.PidNotRecorded(), execution=execution_identity.ExecutionEvidenceUnavailable("transport unavailable", NOW),
        assignment_host="uncertain-mac")
    explained = tuple(admission_records.ExplainedRunningStep(step, admission_records.AdmissionTimeNotRecorded(),
        0, 0, 0, owner=f"remote-{index}") for index, step in enumerate((*remote, uncertain)))
    running = (local, *reading.view.running[1:], *remote, uncertain)
    existing = tuple(replace(row, step=local) if row.step == reading.view.running[0] else row
                     for row in reading.explanation.running)
    return replace(reading, view=replace(reading.view, running=running),
                   explanation=replace(reading.explanation, running=(*existing, *explained)))


def cloud_reading(reading: admission_records.QueueRead) -> wire.CloudQueueRead:
    """Add running and waiting cloud work to a private queue reading."""
    now = reading.explanation.now
    rows = (
        wire.CloudRow(wire.Owner(700001, "100"),
            wire.Identity("cloud-session", "route-one", "gate", "/private/cloud", "cloud-unit"),
            wire.CloudPlace("aws"), now - 245, now - 240,
            cloud_progress.CloudProgress("running", 32, 1, now - 120),
            progress_profile.ProgressCounter("modules", 7, 12), admission_records.ReadyForAdmission()),
        wire.CloudRow(wire.Owner(700002, "200"),
            wire.Identity("cloud-waiter", "route-two", "test-affected", "/private/waiting", "waiting-unit"),
            wire.CloudPlace("aws"), now - 60, 0,
            cloud_progress.NoCloudProgress(), progress_profile.NoCounter(), wire.CloudSlotWait(1, 1)),
    )
    return wire.CloudQueueRead(reading.view, reading.explanation, reading.ordered,
        reading.diagnostics, rows, 1, cloud_gate_stale_pushes=3)


def cloud_wait_record(row: wire.CloudRow) -> admission_records.RankedWaiter:
    return admission_records.RankedWaiter(pid=row.owner.pid, start_time=row.owner.start_time,
        since=row.since, need=0)


def empty_mac_reading(fixture: QueueFixture) -> None:
    """Keep existing renderer tests on a fresh private Mac reading."""
    path = fixture.root / "mac-builds.json"
    _ = path.write_text(json.dumps({"read_at": NOW, "builds": [], "error": ""}))
    _ = (fixture.root / "memory_feed.conf").write_text("# whole: 1..\nmac_activity_refresh_seconds=30\n")
    _ = fixture.enter_context(mock.patch.object(queue_view, "mac_reading_path", return_value=path))
    _ = fixture.enter_context(mock.patch.object(unit_labels, "unit_labels_for", return_value={}))


class MacQueueViewTests(unittest.TestCase):
    def mac_source_build(self, ancestors: tuple[str, ...], *, agent: str = "", placement: str = "",
                         herdr: str = "", recorded_session: str = "") -> queue_view.MacBuild:
        with QueueFixture(captured=False) as fixture:
            folder = str(fixture.root)
            programs = ("/bin/cargo", *ancestors)
            processes = {100 - index: {
                "parent": 99 - index if index + 1 < len(programs) else 1,
                "command": executable + (" build" if index == 0 else ""),
                "executable": executable, "resident_bytes": 1234, "started_at": NOW,
            } for index, executable in enumerate(programs)}
            environment = {"CODEX_THREAD_ID": agent, "MAC_PLACEMENT": placement, "HERDR_ENV": herdr}
            data = struct.pack("i", 2) + b"/bin/cargo\0\0cargo\0build\0" + b"\0".join(
                os.fsencode(key + "=" + value) for key, value in environment.items()) + b"\0\0"
            script = queue_view.mac_build_script().replace("print(json.dumps(read_reading()))",
                f"read_processes = lambda: {processes!r}\n"
                + "read_captures = lambda processes: {}\n"
                + "read_gate_records = lambda: {}\n"
                + f"output = lambda arguments: 'p100\\nn{folder}\\n'\n"
                + "repository_name = lambda folder: 'hana'\n"
                + f"project_record = lambda folder: dict(recorded_unit='', session={recorded_session!r}, repository='')\n"
                + f"process_environment = lambda pid: cargo_environment({data!r}) if pid == 100 else {{}}\n"
                + "print(json.dumps(read_builds()))")
            result = subprocess.run(["sh", "-c", script], text=True, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            row, = cast(list[dict[str, object]], json.loads(result.stdout.removesuffix("rc=0\n")))
            row["counter"] = {}
            build = queue_view.mac_build_from_record(row)
            self.assertEqual(queue_view.mac_build_from_record(queue_view.mac_build_record(build)), build)
            return build

    def test_mac_cpu_sums_each_process_and_its_recorded_compiles(self) -> None:
        """List 661: own and reaped child time of each member, plus the sccache compiles that each cargo asked for."""
        with QueueFixture(captured=False) as fixture:
            folder = str(fixture.root)
            records = fixture.root / "rustc-cpu"
            records.mkdir()
            _ = (records / "cargo-100.cpu").write_text("2.5\n1.5\n")
            _ = (records / "cargo-777.cpu").write_text("9.0\n")
            processes = {
                100: {"parent": 1, "command": "/bin/cargo build", "executable": "/bin/cargo",
                      "resident_bytes": 1234, "started_at": NOW},
                101: {"parent": 100, "command": "rustc", "executable": "/bin/rustc",
                      "resident_bytes": 1234, "started_at": NOW},
            }
            for seconds, expected in (({100: 10.0, 101: 3.0}, 17.0), ({100: 10.0, 101: None}, -1.0)):
                with self.subTest(seconds=seconds):
                    script = queue_view.mac_build_script().replace("print(json.dumps(read_reading()))",
                        f"read_processes = lambda: {processes!r}\n"
                        + "read_captures = lambda processes: {}\n"
                        + "read_gate_records = lambda: {}\n"
                        + f"output = lambda arguments: 'p100\\nn{folder}\\n'\n"
                        + "repository_name = lambda folder: 'hana'\n"
                        + "project_record = lambda folder: dict(recorded_unit='', session='', repository='')\n"
                        + "process_environment = lambda pid: {}\n"
                        + f"process_cpu_seconds = {seconds!r}.get\n"
                        + f"drop_ended_records(Path({str(records)!r}), read_processes())\n"
                        + f"print(json.dumps(read_builds(cpu_records=Path({str(records)!r}))))")
                    result = subprocess.run(["sh", "-c", script], text=True, capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    row, = cast(list[dict[str, object]], json.loads(result.stdout.removesuffix("rc=0\n")))
                    self.assertEqual(row["cpu_seconds"], expected)
                    self.assertEqual(sorted(record.name for record in records.iterdir()), ["cargo-100.cpu"])
                    row["counter"] = {}
                    build = queue_view.mac_build_from_record(row)
                    self.assertEqual(build.cpu_seconds,
                                     expected if expected >= 0 else queue_view.MacCpuUnavailable())

    def test_mac_agent_id_takes_priority_over_the_app(self) -> None:
        build = self.mac_source_build(("/Applications/Zed.app/Contents/MacOS/zed",), agent="agent-id")
        self.assertEqual((build.session, build.source_name), ("agent-id", ""))

    def test_mac_app_ancestors_use_terminal(self) -> None:
        for executable in ("/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal",
                           "/Applications/Zed.app/Contents/MacOS/zed"):
            with self.subTest(executable=executable):
                build = self.mac_source_build(("/bin/zsh", executable))
                self.assertEqual(build.source_name, "terminal")

    def test_mac_launchd_scripts_use_the_program_under_launchd(self) -> None:
        build = self.mac_source_build(("/bin/zsh", "/usr/local/bin/build-nightly"))
        self.assertEqual(build.source_name, "script · build-nightly")
        assert build.script_source is not None
        self.assertEqual(build.script_source.program, "/usr/local/bin/build-nightly")

    def test_mac_multiplexer_under_launchd_is_a_script(self) -> None:
        build = self.mac_source_build(("/bin/zsh", "/opt/homebrew/bin/tmux"))
        self.assertEqual(build.source_name, "script · tmux")

    def test_mac_herdr_pane_without_an_agent_uses_terminal(self) -> None:
        for recorded_session in ("", "old-agent"):
            with self.subTest(recorded_session=recorded_session):
                build = self.mac_source_build(("/bin/zsh", "/opt/homebrew/bin/herdr"), herdr="1",
                                              recorded_session=recorded_session)
                self.assertEqual((build.source_name, build.session), ("terminal", ""))
                self.assertIsNone(build.script_source)

    def test_mac_ci_and_placement_keep_their_source(self) -> None:
        ci = self.mac_source_build(("/actions/Runner.Worker",))
        self.assertEqual((ci.origin, ci.source_name), (queue_view.MacBuildOrigin.CI, ""))
        placed = self.mac_source_build(("/usr/local/bin/mac_queue_run",), placement="episode/attempt")
        self.assertEqual((placed.gate_placement, placed.source_name), ("episode/attempt", ""))

    def test_only_a_command_that_compiles_is_a_build(self) -> None:
        for command, expected in (("/bin/cargo build -p hana", True), ("cargo +nightly --config a.toml clippy", True),
                                  ("cargo-nextest nextest run", True), ("cargo rustc -p hana", True),
                                  ("/bin/rustc source.rs", True), ("cargo test it's", True),
                                  ("cargo fmt", False), ("/bin/cargo fmt --all -- --check", False),
                                  ("cargo metadata", False), ("cargo", False), ("rustc --version", False),
                                  ("zsh", False)):
            with self.subTest(command=command):
                self.assertEqual(queue_view.compiles(command), expected)

    def test_gate_records_classify_process_trees_and_reject_reused_pids(self) -> None:
        with QueueFixture(captured=False) as fixture:
            records = fixture.root / ".local/state/mac-gate/records"
            records.mkdir(parents=True)
            stamp = "Mon Nov 9 12:00:00 2026"
            born = int(time.mktime(time.strptime(stamp, "%a %b %d %H:%M:%S %Y")))
            for pid, label in ((10, "placement episode/attempt"), (20, "user"), (100, "placement stale/attempt")):
                _ = (records / str(pid)).write_text(f"{pid}\t{stamp}\t{label}\n")
            processes = {pid: {"parent": parent, "uid": uid, "started_at": started,
                "resident_bytes": 1024, "command": command, "executable": "/bin/" + command.split()[0]}
                for pid, parent, uid, started, command in (
                    (10, 1, 501, born, "zsh"), (11, 10, 501, born + 1, "cargo build"),
                    (12, 11, 501, born + 2, "rustc --crate-name placed"),
                    (20, 1, 501, born, "zsh"), (21, 20, 501, born + 1, "cargo test"),
                    (100, 1, 501, born + 9, "cargo build"),
                    (40, 1, 502, born, "cargo-nextest run"),
                    (50, 1, 501, born, "rustc --version"),
                    (60, 1, 501, born, "sccache"), (61, 60, 501, born + 3, "rustc --crate-name served"),
                    (70, 1, 501, born, "cargo-tile build"), (71, 70, 501, born + 3, "rustc --crate-name captured"),
                    (80, 1, 501, born, "cargo build"), (81, 80, 501, born + 3, "rustc --crate-name environment"),
                    (90, 1, 501, born + 5, "cargo build"))}
            script = queue_view.mac_build_script().replace("print(json.dumps(read_reading()))",
                "from unittest.mock import patch\n"
                + f"read_processes = lambda: {processes!r}\n"
                + f"read_captures = lambda processes: {{70: dict(folder={str(fixture.root)!r}, command='cargo build', progress_tail='')}}\n"
                + "process_environment = lambda pid: {80: {'MAC_PLACEMENT': 'episode-2/attempt'}, 90: {'MAC_PLACEMENT': 'no placement'}}.get(pid, {})\n"
                + f"output = lambda arguments: 'p11\\nn{fixture.root}\\np21\\nn{fixture.root}\\np40\\nn{fixture.root}'\n"
                + "import types\n"
                + f"with patch.dict(os.environ, HOME={str(fixture.root)!r}), patch('pwd.getpwnam', return_value=types.SimpleNamespace(pw_uid=502)):\n"
                + "    print(json.dumps(read_reading()))")
            result = subprocess.run(["sh", "-c", script], text=True, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            data = cast(dict[str, list[dict[str, object]]], json.loads(result.stdout.removesuffix("rc=0\n")))
            self.assertEqual([row["pid"] for row in data["unplaced_runs"]], [50, 70, 90, 100])
            self.assertEqual({row["pid"]: row["gate_label"] for row in data["builds"]},
                {11: "placement episode/attempt", 21: "user", 40: "hana-ci", 70: "unplaced"})
            _ = (fixture.root / "mac_test.conf").write_text("host=fixture-mac\n# range: 5e-324..\nconnect_timeout_s=2\ndelete_build_output=on\n")
            path = fixture.root / "mac-builds.json"
            with (mock.patch.object(subprocess, "run", return_value=result),
                  mock.patch.object(queue_view, "mac_reading_path", return_value=path)):
                queue_view.refresh_mac_builds()
                reading = queue_view.read_mac_builds()
            # rustc --version compiles nothing. A program under launchd started pid 21 with no placement.
            self.assertEqual([run.pid for run in reading.unplaced_runs], [70, 21, 90, 100])
            self.assertEqual(reading.unplaced_runs[0].command, "cargo build")
            self.assertEqual([build.pid for build in reading.builds], [40, 70, 11, 21])

    @unittest.skipIf(os.geteuid() == 0, "Root can read a folder with mode 000.")
    def test_project_record_returns_empty_for_an_unreadable_folder(self) -> None:
        with QueueFixture(captured=False) as fixture:
            folder = fixture.root / "unreadable"
            folder.mkdir()
            folder.chmod(0)
            try:
                script = queue_view.mac_build_script().replace("print(json.dumps(read_reading()))",
                    f"print(json.dumps(project_record({str(folder)!r})))")
                result = subprocess.run(["sh", "-c", script], text=True, capture_output=True, timeout=5)
            finally:
                folder.chmod(0o700)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            self.assertEqual(json.loads(result.stdout.removesuffix("rc=0\n")),
                             {"recorded_unit": "", "session": "", "repository": ""})

    def test_project_record_catches_each_filesystem_error(self) -> None:
        with QueueFixture(captured=False) as fixture:
            for operation in ("resolve", "is_symlink", "stat", "exists", "read_text"):
                with self.subTest(operation=operation):
                    record = fixture.root / ".copy-record.json"
                    if operation == "read_text":
                        _ = record.write_text('{}')
                    script = queue_view.mac_build_script().replace("print(json.dumps(read_reading()))",
                        "from unittest.mock import patch\n"
                        + f"with patch.object(Path, {operation!r}, side_effect=PermissionError('unreadable')):\n"
                        + f"    print(json.dumps(project_record({str(fixture.root)!r})))")
                    result = subprocess.run(["sh", "-c", script], text=True, capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    self.assertEqual(json.loads(result.stdout.removesuffix("rc=0\n")),
                                     {"recorded_unit": "", "session": "", "repository": ""})

    def test_mac_reader_keeps_rows_when_one_row_field_fails(self) -> None:
        with QueueFixture(captured=False) as fixture:
            folders = {pid: str(fixture.root / str(pid)) for pid in (100, 200, 300)}
            processes = {pid: {"parent": 1, "command": "cargo build", "executable": "/bin/cargo",
                              "resident_bytes": pid, "started_at": NOW + pid} for pid in folders}
            captures = {pid: {"folder": folder, "command": "cargo build", "progress_tail": ""}
                        for pid, folder in folders.items()}
            for failed in ("project_record", "repository_name", "running_test_pid", "build_origin"):
                with self.subTest(failed=failed):
                    script = queue_view.mac_build_script().replace("print(json.dumps(read_reading()))",
                        f"read_processes = lambda: {processes!r}\n"
                        + f"read_captures = lambda processes: {captures!r}\n"
                        + "output = lambda arguments: ''\n"
                        + "def project_record(folder):\n"
                        + "    return dict(recorded_unit='unit', session='session', repository='')\n"
                        + "repository_name = lambda folder: 'repo'\n"
                        + "running_test_pid = lambda pid, *args: pid + 1\n"
                        + "build_origin = lambda pid, processes: 'ci'\n"
                        + f"original = {failed}\n"
                        + "def fail_one(value, *args):\n"
                        + f"    if value in (200, {folders[200]!r}):\n"
                        + "        raise PermissionError('unreadable row')\n"
                        + "    return original(value, *args)\n"
                        + f"{failed} = fail_one\nprint(json.dumps(read_builds()))")
                    result = subprocess.run(["sh", "-c", script], text=True, capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    rows = cast(list[dict[str, object]], json.loads(result.stdout.removesuffix("rc=0\n")))
                    self.assertEqual([row["pid"] for row in rows], [100, 200, 300])
                    for row in rows:
                        bad = row["pid"] == 200
                        self.assertEqual(row["recorded_unit"], "" if bad and failed == "project_record" else "unit")
                        self.assertEqual(row["session"], "" if bad and failed == "project_record" else "session")
                        self.assertEqual(row["repository"], "" if bad and failed == "repository_name" else "repo")
                        self.assertEqual(row["test_pid"], -1 if bad and failed == "running_test_pid" else int(cast(int, row["pid"])) + 1)
                        self.assertEqual(row["origin"], "unknown" if bad and failed == "build_origin" else "ci")

    def test_mac_build_origin_survives_a_record_round_trip_and_old_records_stay_unknown(self) -> None:
        for origin in queue_view.MacBuildOrigin:
            for wire, expected in (("user", queue_view.MacGateLabel.USER),
                    ("placement e/a", queue_view.MacGateLabel.PLACEMENT), ("hana-ci", queue_view.MacGateLabel.CI),
                    ("unplaced", queue_view.MacGateLabel.UNPLACED), ("", queue_view.MacGateLabel.UNAVAILABLE),
                    ("future label", queue_view.MacGateLabel.UNAVAILABLE)):
                with self.subTest(origin=origin, wire=wire):
                    build = queue_view.MacBuild(100, "/Users/nate/hana", NOW, origin=origin,
                                                ci_runner="hana-mac-1", ci_job="test-hana",
                                                github_run=admission_records.GitHubRun("hanallc/hana", 4242, 2))
                    row = queue_view.mac_build_record(build)
                    self.assertEqual(queue_view.mac_build_from_record(row), build)
                    del row["origin"]
                    self.assertIs(queue_view.mac_build_from_record(row).origin, queue_view.MacBuildOrigin.UNKNOWN)
                    del row["ci_runner"], row["ci_job"], row["github_run"]
                    self.assertEqual(queue_view.mac_build_from_record(row).ci_runner, "")
                    self.assertEqual(queue_view.mac_build_from_record(row).ci_job, "")
                    self.assertEqual(queue_view.mac_build_from_record(row).github_run,
                                     admission_records.GITHUB_RUN_NOT_RECORDED)
                    row["gate_label"] = wire
                    restored = queue_view.mac_build_from_record(row)
                    self.assertIs(restored.gate_label, expected)
                    if expected == queue_view.MacGateLabel.PLACEMENT:
                        self.assertEqual(queue_view.gate_label_text(restored), wire)
        build = queue_view.MacBuild(100, "/Users/nate/hana", NOW, session="current-session")
        for name, session_fields, session in (
                ("legacy session only", {"launcher_session": "legacy-session"}, "legacy-session"),
                ("empty shared session", {"session": "", "launcher_session": "legacy-session"}, "legacy-session"),
                ("current session", {"session": "current-session", "launcher_session": "legacy-session"},
                 "current-session")):
            with self.subTest(name=name):
                row = queue_view.mac_build_record(build)
                del row["session"]
                row.update(session_fields)
                self.assertEqual(queue_view.mac_build_from_record(row).session, session)

    def test_mac_reader_marks_runner_ancestors_and_stops_at_parent_cycles(self) -> None:
        with QueueFixture(captured=False) as fixture:
            folder = str(fixture.root)
            processes: dict[int, dict[str, object]] = {
                100: {"parent": 90, "command": "/bin/cargo build", "executable": "/bin/cargo",
                      "resident_bytes": 1234, "started_at": NOW},
                90: {"parent": 80, "command": "/bin/sh build.sh", "executable": "/bin/sh",
                     "resident_bytes": 0, "started_at": NOW},
                80: {"parent": 1, "command": "", "executable": "/runner", "resident_bytes": 0, "started_at": NOW},
            }
            data = struct.pack("i", 1) + (b"/bin/cargo\0\0cargo\0RUNNER_NAME=hana-mac-1\0GITHUB_JOB=test-hana\0"
                + b"GITHUB_REPOSITORY=hanallc/hana\0GITHUB_RUN_ID=4242\0GITHUB_RUN_ATTEMPT=2\0\0")
            for command, parent, expected in (
                ("/actions/Runner.Worker spawn", 1, "ci"),
                ('"/actions runner/Runner.Listener" run', 1, "ci"),
                ("/bin/echo Runner.Worker", 1, "non-ci"),
                ("/actions/Runner.Worker-helper", 1, "non-ci"),
                ("/bin/sh build.sh", 90, "non-ci"),
            ):
                with self.subTest(command=command, parent=parent):
                    processes[80]["command"] = command
                    processes[80]["parent"] = parent
                    script = queue_view.mac_build_script().replace("print(json.dumps(read_reading()))",
                        f"read_processes = lambda: {processes!r}\n" +
                        "read_captures = lambda processes: {}\n" +
                        f"output = lambda arguments: 'p100\\nn{folder}\\n'\n" +
                        "repository_name = lambda folder: 'hana'\n" +
                        f"process_environment = lambda pid: cargo_environment({data!r})\n" +
                        "print(json.dumps(read_builds()))")
                    result = subprocess.run(["sh", "-c", script], text=True, capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    rows = cast(list[dict[str, object]], json.loads(result.stdout.removesuffix("rc=0\n")))
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]["pid"], 100)
                    self.assertEqual(rows[0]["origin"], expected)
                    self.assertEqual(rows[0]["ci_runner"], "hana-mac-1" if expected == "ci" else "")
                    self.assertEqual(rows[0]["ci_job"], "test-hana" if expected == "ci" else "")
                    self.assertEqual(queue_view.mac_build_from_record({**rows[0], "counter": {}}).github_run,
                                     admission_records.GitHubRun("hanallc/hana", 4242, 2) if expected == "ci"
                                     else admission_records.GITHUB_RUN_NOT_RECORDED)

    def test_mac_reader_preserves_the_submitting_session_and_verify_call(self) -> None:
        with QueueFixture(captured=False) as fixture:
            folder = str(fixture.root)
            for name, marker, environment, session, call, placement in (
                ("Claude", "", {"CLAUDE_CODE_SESSION_ID": "session-a"}, "session-a", "", ""),
                ("copy record", "session-b", {}, "session-b", "", ""),
                ("live Claude", "session-b", {"CLAUDE_CODE_SESSION_ID": "other"}, "other", "", ""),
                ("live Codex", "session-b", {"CODEX_THREAD_ID": "codex-c"}, "codex-c", "", ""),
                ("Verify", "", {"CODEX_THREAD_ID": "session-c", "BUILDLOG_CALL_ID": "verify-id"}, "session-c", "verify-id", ""),
                ("no record", "", {}, "", "", ""),
                ("placed Verify", "", {"CODEX_THREAD_ID": "session-d", "BUILDLOG_CALL_ID": "placed-id",
                    "MAC_PLACEMENT": "episode/attempt"}, "session-d", "placed-id", "episode/attempt"),
            ):
                with self.subTest(name=name):
                    processes: dict[int, dict[str, object]] = {
                        100: {"parent": 90, "command": "cargo build -p hana", "executable": "/bin/cargo",
                              "resident_bytes": 1234, "started_at": NOW},
                        90: {"parent": 1, "command": "/bin/zsh -c cargo build -p hana", "executable": "/bin/zsh",
                             "resident_bytes": 0, "started_at": NOW},
                    }
                    script = queue_view.mac_build_script().replace("print(json.dumps(read_reading()))",
                        f"read_processes = lambda: {processes!r}\n"
                        + "read_captures = lambda processes: {}\n"
                        + f"output = lambda arguments: 'p100\\nn{folder}\\n'\n"
                        + "repository_name = lambda folder: 'hana'\n"
                        + f"project_record = lambda folder: dict(recorded_unit='', session={marker!r}, repository='')\n"
                        + "environment_reads = []\n"
                        + "def process_environment(pid):\n"
                        + "    environment_reads.append(pid)\n"
                        + f"    return {environment!r} if pid == 100 else {{}}\n"
                        + "reading = read_reading()\n"
                        + "print(json.dumps([reading['builds'], environment_reads]))")
                    result = subprocess.run(["sh", "-c", script], text=True, capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    rows, environment_reads = cast(tuple[list[dict[str, object]], list[int]],
                        json.loads(result.stdout.removesuffix("rc=0\n")))
                    row, = rows
                    _ = row.pop("progress_tail")
                    row["counter"] = {}
                    build = queue_view.mac_build_from_record(row)
                    self.assertEqual(build.session, session)
                    self.assertEqual(build.verify_call_id, call)
                    self.assertEqual(build.gate_placement, placement)
                    if placement:
                        self.assertEqual(environment_reads.count(build.pid), 1)
                    self.assertEqual(queue_view.mac_build_from_record(queue_view.mac_build_record(build)), build)

    def test_mac_command_step_reads_the_verb_and_the_package(self) -> None:
        for command, expected in (
            ("cargo build --release -p hana", ("build", "hana")),
            ("cargo build -phana", ("build", "hana")),
            ("cargo build --package=hana", ("build", "hana")),
            ("cargo check --package hana", ("check", "hana")),
            ("cargo nextest run", ("nextest", "")),
            ("cargo build", ("build", "")),
            ("", ("", "")),
        ):
            with self.subTest(command=command):
                self.assertEqual(queue_view.mac_command_step(queue_view.MacBuild(1, "/project", 0,
                    command, "other")), expected)

    def test_mac_command_jobs_reads_all_supported_positive_values(self) -> None:
        for argument in ("--test-threads 12", "--test-threads=12", "-j12", "-j 12", "--jobs 12", "--jobs=12"):
            with self.subTest(argument=argument):
                self.assertEqual(queue_view.mac_command_jobs("cargo nextest run " + argument), 12)
        for command in ("cargo build", "cargo build -j0", "cargo nextest run --test-threads 0"):
            self.assertIsInstance(queue_view.mac_command_jobs(command), queue_view.MacJobsUnavailable)

    def test_periodic_reader_preserves_folders_and_elapsed_days(self) -> None:
        with QueueFixture(captured=False) as fixture:
            _ = (fixture.root / "mac_test.conf").write_text(
                "host=fixture-mac\n# range: 5e-324..\nconnect_timeout_s=2\nmirror_root=~/.local/state/mac-test/mirror\ndelete_build_output=on\n")
            path = fixture.root / "mac-builds.json"
            now = NOW
            for elapsed, seconds, samples in (
                ("03:04", 184, (("", CpuNotReported()),)),
                ("02:03:04", 7384, (("", CpuNotReported()),)),
                ("1-02:03:04", 93784, (("", CpuNotReported()),)),
                ("03:05", 185, (
                    ("mac host cpu 30 10 60 0 -\n", CpuNotReported()),
                    ("mac host cpu 60 20 120 0 40\n", BoxCpu(40, 40)),
                    ("mac host cpu 120 40 140 0 80\n", BoxCpu(80, 60)))),
                ("03:06", 186, (
                    ("mac host cpu 30 10 60 0 -\n", CpuNotReported()),
                    ("mac host cpu 30 10 160 0 0\n", BoxCpu(0, 0)),
                    ("", CpuNotReported()),
                    ("", CpuNotReported()),
                    ("mac host cpu 60 20 220 0 -\n", CpuNotReported()),
                    ("mac host cpu 100 40 260 0 60\n", BoxCpu(60, 30)))),
            ):
                with self.subTest(elapsed=elapsed):
                    stdout = json.dumps({"builds": [{"pid": 710001, "folder": "/Users/nate/mac clone",
                        "started_at": now - seconds, "resident_bytes": 1048576, "test_pid": 710002,
                        "command": "cargo nextest run --jobs=4", "repository": "hana", "progress_tail": "",
                        "recorded_unit": "", "session": ""}]}) + "\nrc=0\n"
                    with (mock.patch.object(queue_view, "mac_reading_path", return_value=path),
                          mock.patch.object(time, "time", return_value=now)):
                        for stderr, expected in samples:
                            result = subprocess.CompletedProcess(["ssh"], 0, stdout=stdout, stderr=stderr)
                            with mock.patch.object(subprocess, "run", return_value=result):
                                queue_view.refresh_mac_builds()
                            self.assertEqual(queue_view.read_mac_builds().cpu.share_for(710001, now - seconds), expected)
                        reading = queue_view.read_mac_builds()
                    self.assertEqual(reading.error, "")
                    self.assertEqual(reading.read_at, now)
                    build, = reading.builds
                    self.assertEqual(build.pid, 710001)
                    self.assertEqual(build.folder, "/Users/nate/mac clone")
                    self.assertEqual(build.started_at, now - seconds)
                    self.assertEqual(build.stage, queue_view.MacTesting(710002))
                    self.assertEqual(build.resident_bytes, 1048576)
                    self.assertEqual(build.jobs, 4)
                    self.assertEqual(queue_view.mac_command_step(build), ("nextest", ""))


    def test_mac_reader_finds_all_three_tile_runs_and_their_counters(self) -> None:
        with QueueFixture(captured=False) as fixture:
            binary = fixture.root / "bin"
            binary.mkdir()
            born = int(time.mktime(time.strptime("Thu Nov 12 18:00:00 2026", "%a %b %d %H:%M:%S %Y")))
            stamp = "Thu Nov 12 18:00:00 2026"
            records = fixture.root / "captures" / "501"
            (records / "state/pids").mkdir(parents=True)
            folders = [fixture.root / "native" / "trunk-p172", fixture.root / "mirror" / "hana",
                       fixture.root / "mirror" / "cargo-liner"]
            for index, (pid, folder, done, total) in enumerate(zip((100, 200, 300), folders, (604, 647, 983), (1000,) * 3, strict=True)):
                folder.mkdir(parents=True)
                _ = (folder / ".copy-record.json").write_text(json.dumps({
                    "owner": "trunk" if index == 0 else "mirror-unit",
                    "repo": "cargo-liner" if index == 2 else "hana" if index == 1 else ""}))
                if index == 0:
                    _ = (folder / "Cargo.toml").write_text(
                        '[workspace.package]\nrepository = "https://github.com/hanallc/hana"\n')
                generation = f"fixture-{pid}"
                log = f"run-{generation}-{pid}.log"
                arguments = ["build", "--release", "-p", "hana"] if index == 0 else ["nextest", "run", "--test-threads", "12"]
                fields = ["cargo-tile-v3", generation, "fixture-boot", str(born), log, str(folder),
                          str(fixture.root), str(len(arguments)), *arguments]
                _ = (records / "state/pids" / f"{pid}.{generation}").write_bytes("\0".join([*fields, ""]).encode())
                _ = (records / log).write_text(f"\rBuilding [==> ] {done}/{total}: fixture\r")
            # The nested cargo and the compiler stay in their parent's row.
            process_rows = [f"{pid} 1 501 100 01:00 {stamp} /bin/cargo" for pid in (100, 200, 300)]
            process_rows += [f"201 200 501 200 00:59 {stamp} /bin/cargo",
                             f"202 201 501 300 00:58 {stamp} /bin/rustc"]
            scripts = {
                "sysctl": "printf 'fixture-boot\\n'",
                "git": "exit 1",
                "lsof": "exit 1",
                "ps": "case \"$*\" in *comm=*) cat <<'ROWS'\n" + "\n".join(process_rows) + "\nROWS\n;;\n*) cat <<'ROWS'\n" +
                      "\n".join(f"{pid} /bin/cargo nextest run" for pid in (100, 200, 201, 300)) + "\n202 /bin/rustc\nROWS\n;;\nesac",
            }
            for name, body in scripts.items():
                path = binary / name
                _ = path.write_text("#!/bin/sh\n" + body + "\n")
                path.chmod(0o755)
            script = queue_view.mac_build_script().replace('CAPTURE_ROOT = Path("/tmp/cargo-tile")',
                f"CAPTURE_ROOT = Path({str(records.parent)!r})")
            result = subprocess.run(["sh", "-c", script], text=True, capture_output=True,
                env={**os.environ, "PATH": str(binary) + os.pathsep + os.environ["PATH"]}, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            rows = cast(list[dict[str, object]], json.loads(result.stdout.removesuffix("rc=0\n"))["builds"])
            self.assertEqual([row["pid"] for row in rows], [100, 200, 300])
            self.assertEqual([row["resident_bytes"] for row in rows], [100 * 1024, 600 * 1024, 100 * 1024])
            self.assertEqual([row["recorded_unit"] for row in rows], ["trunk", "mirror-unit", "mirror-unit"])
            self.assertEqual([row["repository"] for row in rows], ["hana", "hana", "cargo-liner"])
            self.assertEqual(queue_view.mac_command_jobs(str(rows[1]["command"])), 12)
            percentages: list[float] = []
            for row in rows:
                counter = progress_profile.parse_progress(str(row["progress_tail"]))
                assert isinstance(counter, progress_profile.ProgressCounter)
                percentages.append(counter.percent)
            self.assertEqual(percentages, [60.4, 64.7, 98.3])
            # A reused PID cannot supply the old capture's folder or counter.
            stale = records / "state/pids/100.fixture-100"
            _ = stale.write_bytes(stale.read_bytes().replace(str(born).encode(), str(born - 1).encode()))
            result = subprocess.run(["sh", "-c", script], text=True, capture_output=True,
                env={**os.environ, "PATH": str(binary) + os.pathsep + os.environ["PATH"]}, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            rows = cast(list[dict[str, object]], json.loads(result.stdout.removesuffix("rc=0\n"))["builds"])
            self.assertEqual([row["pid"] for row in rows], [200, 300])

    def test_mac_reader_finds_tests_in_the_selected_target_directory(self) -> None:
        with QueueFixture(captured=False) as fixture:
            binary = fixture.root / "bin"
            binary.mkdir()
            folder = fixture.root / "project"
            (folder / ".cargo").mkdir(parents=True)
            _ = (folder / "Cargo.toml").write_text('[workspace]\n')
            config = folder / ".cargo/config.toml"
            (folder / "linked-output").symlink_to(folder / "out space", target_is_directory=True)
            cases: list[tuple[str, list[str], dict[str, str], str, str, bool, bool]] = [
                ("default", [], {}, "", "target/debug/deps/test_binary", False, True),
                ("argument", ["--target-dir", "out space"], {"CARGO_TARGET_DIR": "wrong"}, "", "out space/debug/deps/test_binary", False, True),
                ("equals", ["--target-dir=out space"], {}, "", "out space/debug/deps/test_binary", False, True),
                ("symlink", ["--target-dir", "linked-output"], {}, "", "out space/debug/deps/test_binary", False, True),
                ("environment", [], {"CARGO_TARGET_DIR": "out space"}, "", "out space/debug/deps/test_binary", False, True),
                ("build environment", [], {"CARGO_BUILD_TARGET_DIR": "out space"}, "", "out space/debug/deps/test_binary", False, True),
                ("configuration", [], {}, "out space", "out space/debug/deps/test_binary", False, True),
                ("CLI configuration", ["--config", 'build.target-dir="out space"'], {}, "", "out space/debug/deps/test_binary", False, True),
                ("compiler observation", [], {}, "", "out space/debug/deps/test_binary", True, True),
                ("unrelated directory", ["--target-dir", "out space"], {}, "", "other/debug/deps/test_binary", False, False),
                ("directory prefix", ["--target-dir", "out space"], {}, "", "out space-other/debug/deps/test_binary", False, False),
                ("build script", ["--target-dir", "out space"], {}, "", "out space/debug/deps/build-script-build", False, False),
            ]
            for name, arguments, environment, configured, executable, compiler, testing in cases:
                with self.subTest(source=name):
                    config.unlink(missing_ok=True)
                    if configured:
                        _ = config.write_text('[build]\ntarget-dir = ' + json.dumps(configured) + '\n')
                    stamp = "Thu Nov 12 18:00:00 2026"
                    process_rows = [f"100 1 501 100 01:00 {stamp} /bin/cargo",
                                    f"101 100 501 100 01:00 {stamp} {folder / executable}"]
                    commands = ["100 " + shlex.join(["cargo", "test", *arguments]), f"101 {folder / executable}"]
                    if compiler:
                        process_rows.append(f"102 100 501 100 01:00 {stamp} /bin/rustc")
                        commands.append("102 " + shlex.join(["rustc", "--crate-name", "hana_tests", "--out-dir",
                                                            str(folder / executable).rsplit("/", 1)[0]]))
                    scripts = {
                        "sysctl": "exit 1",
                        "git": "exit 1",
                        "lsof": "cat <<'ROWS'\np100\nn" + str(folder) + "\nROWS",
                        "ps": "case \"$*\" in *comm=*) cat <<'ROWS'\n" + "\n".join(process_rows) + "\nROWS\n;;\n*) cat <<'ROWS'\n" + "\n".join(commands) + "\nROWS\n;;\nesac",
                    }
                    for program, body in scripts.items():
                        path = binary / program
                        _ = path.write_text("#!/bin/sh\n" + body + "\n")
                        path.chmod(0o755)
                    environment = {"HOME": str(fixture.root), **environment}
                    # The kernel buffer contains argv, then environment fields.
                    data = struct.pack("i", 3) + b"/bin/cargo\0\0cargo\0test\0CARGO_TARGET_DIR=not-an-environment-field\0"
                    data += b"\0".join(os.fsencode(key + "=" + value) for key, value in environment.items())
                    data += b"\0TOKEN=not-public\0\0"
                    script = queue_view.mac_build_script().replace('CAPTURE_ROOT = Path("/tmp/cargo-tile")',
                        f"CAPTURE_ROOT = Path({str(fixture.root / 'captures')!r})")
                    script = script.replace("print(json.dumps(read_reading()))",
                        f"assert cargo_environment({data!r}) == {environment!r}\n"
                        + f"process_environment = lambda pid: cargo_environment({data!r})\nprint(json.dumps(read_builds()))")
                    result = subprocess.run(["sh", "-c", script], text=True, capture_output=True,
                        env={**os.environ, "PATH": str(binary) + os.pathsep + os.environ["PATH"]}, timeout=5)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    self.assertNotIn("not-public", result.stdout)
                    rows = cast(list[dict[str, object]], json.loads(result.stdout.removesuffix("rc=0\n")))
                    row, = rows
                    self.assertEqual(row["test_pid"], 101 if testing else 0)
                    row["counter"] = {}
                    build = queue_view.mac_build_from_record(row)
                    self.assertIsInstance(build.stage, queue_view.MacTesting if testing else queue_view.MacBuilding)

    def test_mac_command_jobs_requires_a_recorded_positive_value(self) -> None:
        for command in ("cargo nextest run -j8", "cargo build -j 8", "cargo test --jobs=8", "cargo check --jobs 8"):
            self.assertEqual(queue_view.mac_command_jobs(command), 8)
        for command in ("cargo test", "cargo build --jobs=0", "cargo test --jobs=-1"):
            self.assertIsInstance(queue_view.mac_command_jobs(command), queue_view.MacJobsUnavailable)

    def test_mac_reader_logs_raw_errors_without_publishing_them(self) -> None:
        with QueueFixture(captured=False) as fixture:
            _ = (fixture.root / "mac_test.conf").write_text("host=fixture\n# range: 5e-324..\nconnect_timeout_s=2\nmirror_root=~/.local/state/mac-test/mirror\ndelete_build_output=on\n")
            path = fixture.root / "mac-builds.json"
            _ = path.write_text('{"read_at":0,"builds":[],"error":""}')
            result = subprocess.CompletedProcess(["ssh"], 0, stdout="rc=0\n", stderr="awk: private raw error")
            with (mock.patch.object(queue_view, "mac_reading_path", return_value=path),
                  mock.patch.object(subprocess, "run", return_value=result) as run,
                  self.assertLogs(queue_view.__name__, level="WARNING") as logs):
                queue_view.refresh_mac_builds()
            self.assertEqual(run.call_count, 1)
            self.assertIn("private raw error", str(logs.output))
            self.assertNotIn("private raw error", path.read_text())


class CloudQueueViewTests(unittest.TestCase):
    def test_lost_mac_run_returns_ahead_of_a_waiting_direct_aws_request(self) -> None:
        with (PlacementFixture() as fixture, mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
            _ = write_config_fixture(conf.path("build_targets"), UNREACHABLE_WAIT_FIXTURE)
            fixture.configure_cloud_lanes(1)
            blocker = replace(fixture.request(step="gate"), place=wire.CloudPlace("aws"))
            _ = only_admitted(fixture.server.handle_request(blocker))
            mac = placement_request(fixture)
            authorized = authorize_mac(fixture, mac)
            report = mac_outage_report(authorized, fixture.clock.now())
            fixture.clock.advance(UNREACHABLE_WAIT_FIXTURE_SECONDS)
            direct = replace(fixture.request(step="gate"), place=wire.CloudPlace("aws"))
            self.assertIsInstance(fixture.server.handle_request(direct)[0], wire.Wait)

            before, = fixture.connect(wire.ViewRequest()).replies()
            assert isinstance(before, wire.ViewReply)
            before_model = queue_view.QueueModel(before.reading, {}, names=StepNames({}))
            self.assertEqual([row.owner for row in queue_view.waiting_builds(before_model)
                              if isinstance(row, wire.CloudRow)], [blocker.owner, direct.owner])

            closed, = fixture.server.handle_request(report)
            assert isinstance(closed, wire.DispatchStatus)
            self.assertEqual(closed.state, placement.ClosedAssignment("lost"))
            after, = fixture.connect(wire.ViewRequest()).replies()
            assert isinstance(after, wire.ViewReply)
            after_model = queue_view.QueueModel(after.reading, {}, names=StepNames({}))
            owners = [row.step.pid if isinstance(row, queue_view.WaitingBuild) else row.owner.pid
                      for row in queue_view.waiting_builds(after_model)
                      if not isinstance(row, wire.CloudRow) or row.owner != blocker.owner]
            self.assertEqual(owners, [mac.owner.pid, direct.owner.pid])

    def test_moved_scaler_and_direct_wait_follow_the_aws_grant_order(self) -> None:
        fixture = self.enterContext(PlacementFixture())
        fixture.configure_cloud_lanes(1)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ,
            {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})))
        blocker = replace(fixture.request(step="gate"), place=wire.CloudPlace("aws"))
        grant = only_admitted(fixture.server.handle_request(blocker))
        first = aws_gate_request(fixture)
        fixture.clock.advance(0.25)
        direct = replace(fixture.request(step="gate"), place=wire.CloudPlace("aws"))
        fixture.clock.advance(0.25)
        last = aws_gate_request(fixture)
        for request in (first, last):
            _ = read_aws_gate_evidence(fixture, request)
        self.assertIsInstance(fixture.server.handle_request(first)[0], wire.PlacementWait)
        self.assertIsInstance(fixture.server.handle_request(direct)[0], wire.Wait)
        self.assertIsInstance(fixture.server.handle_request(last)[0], wire.PlacementWait)

        def shown_order() -> tuple[list[int], admission_records.QueueMoveLine]:
            reply, = fixture.connect(wire.ViewRequest()).replies()
            assert isinstance(reply, wire.ViewReply)
            model = queue_view.QueueModel(reply.reading, {}, names=StepNames({}))
            rows = queue_view.waiting_builds(model)
            line = reply.reading.view.move_line
            assert isinstance(line, admission_records.QueueMoveLine)
            owners = [row.step.pid if isinstance(row, queue_view.WaitingBuild) else row.owner.pid
                      for row in rows if not isinstance(row, wire.CloudRow) or row.owner != blocker.owner]
            return owners, line

        before, line = shown_order()
        self.assertEqual(before, [first.owner.pid, direct.owner.pid, last.owner.pid])
        _, tail = line.members
        moved, = fixture.server.handle_request(wire.QueueMoveRequest(
            "move-scaler-to-head", tail.row_id, line.revision, wire.QueueHeadDrop()))
        self.assertIsInstance(moved, wire.QueueMoved)
        self.assertEqual(shown_order()[0], [last.owner.pid, first.owner.pid, direct.owner.pid])
        self.assertIsInstance(fixture.server.handle_request(wire.ExplainRequest())[0], wire.ExplainReply)
        self.assertEqual(shown_order()[0], [last.owner.pid, first.owner.pid, direct.owner.pid])

        fixture.release(grant)
        with mock.patch.object(fixture.server, "_aws_gate_spending", return_value=placement.AllowedHost()):
            _ = fixture.run_pass()
        self.assertIn(last.episode, fixture.server.current_assignments)
        self.assertNotIn(first.episode, fixture.server.current_assignments)
        self.assertIn(direct.episode, fixture.server.waiters)
        self.assertEqual(shown_order()[0], [first.owner.pid, direct.owner.pid])

    def test_ranked_cloud_waits_keep_the_service_order_beside_local_waits(self) -> None:
        model, _fixture = self.cloud_model()
        reading = model.reading
        assert isinstance(reading, wire.CloudQueueRead)
        local_reading = head_reading(since=reading.cloud[1].since)
        local, = local_reading.view.waiting
        (_, local_record), = local_reading.ordered
        waiting_cloud = reading.cloud[1]
        older = replace(waiting_cloud, since=local.since - 30)
        ranked = replace(waiting_cloud, owner=wire.Owner(700003, "300"), since=local.since + 30)
        order = (cloud_wait_record(ranked), local_record, cloud_wait_record(older))
        updated = replace(reading, cloud=(ranked, older), view=replace(reading.view, waiting=(local,)),
                          explanation=replace(reading.explanation, ordered=order))
        shown = queue_view.waiting_builds(replace(model, reading=updated))
        self.assertEqual(shown, [ranked, queue_view.WaitingBuild(1, local), older])

    def test_group_waits_follow_the_service_order_before_a_newer_single_request(self) -> None:
        model, _fixture = self.cloud_model()
        reading = model.reading
        assert isinstance(reading, wire.CloudQueueRead)
        single = reading.cloud[1]
        for trial_started in (single.since - 30, single.since):
            with self.subTest(trial_started=trial_started):
                grouped = replace(single, owner=wire.Owner(700003, "300"), since=single.since + 30,
                    place=wire.CloudPlace("aws", CloudGroup("older", 2, trial_started, wire.Owner(700004, "400"))))
                local_reading = head_reading(since=single.since + 15)
                local, = local_reading.view.waiting
                (_, local_record), = local_reading.ordered
                order = (cloud_wait_record(grouped), cloud_wait_record(single), local_record)
                updated = replace(reading, cloud=(grouped, single), view=replace(reading.view, waiting=(local,)),
                                  explanation=replace(reading.explanation, ordered=order))
                waiting = queue_view.waiting_builds(replace(model, reading=updated))
                self.assertEqual(waiting, [grouped, single, queue_view.WaitingBuild(1, local)])

    def test_step_name_and_prose_use_the_configured_labels(self) -> None:
        model = self.cloud_model()[0]
        self.assertEqual(model.names.shown("test-affected"), "test affected")
        self.assertEqual(model.names.prose("gate"), "the gate")

    def cloud_model(self) -> tuple[queue_view.QueueModel, QueueFixture]:
        fixture = self.enterContext(QueueFixture(captured=False))
        empty_mac_reading(fixture)
        write_memory_config(fixture.root / "build_admission.conf", cloud_gate_stale_pushes="3")
        _ = write_config_fixture(fixture.root / "build_targets.conf", "lanes.claude-aws.claude_commands=1\n")
        _ = (fixture.root / "cloud_gate.conf").write_text(
            "[cloud_gate]\n# range: 5e-324..\nlog_push_s=5\n")
        model = queue_model(fixture)
        return replace(model, reading=cloud_reading(model.reading)), fixture


class QueueViewFixtureTests(unittest.TestCase):
    fixture: QueueFixture = cast(QueueFixture, cast(object, None))
    @override
    def setUp(self) -> None:
        self.fixture = self.enterContext(QueueFixture())
        empty_mac_reading(self.fixture)
        _ = self.enterContext(mock.patch.object(os, "cpu_count", return_value=17))


class QueueViewTests(QueueViewFixtureTests):
    def test_service_queries_keep_repository_and_step_separate_after_admission(self) -> None:
        for repository in ("hana", "repository nextest"):
            with self.subTest(repository=repository), AdmissionFixture() as fixture:
                _ = write_config_fixture(fixture.root / "build_targets.conf",
                                         f"lanes.natedev.{repository}=99\n")
                fixture.free(0)
                fixture.hold_starts()
                original = fixture.request(step="nextest")
                assert isinstance(original.profile, admission_records.StepProfile)
                request = replace(original, profile=replace(original.profile, repo=repository,
                    repository=admission_records.RepositoryIdentity("https://example.org/project", repository)))
                _ = fixture.server.handle_request(request)
                waiter, = fixture.server.waiters.values()
                self.assertEqual((waiter.row.get("repository_name"), waiter.row.get("step")), (repository, "nextest"))
                fixture.restart()
                _ = fixture.server.handle_request(request)
                model = self.service_model(fixture)
                waiting, = model.reading.view.waiting
                self.assertEqual((waiting.project, waiting.step), (repository, "nextest"))
                shown, = queue_view.waiting_builds(model)
                assert isinstance(shown, queue_view.WaitingBuild)
                self.assertEqual((shown.step.project, shown.step.step), (repository, "nextest"))
                fixture.free(60 * admission_records.GIB)
                write_pressure_reading(fixture.root / "pressure")
                fixture.allow_next_start()
                _ = fixture.server.run_pass()
                _ = fixture.server.run_pass()
                model = self.service_model(fixture)
                running, = [step for step in model.reading.view.running if step.pid == request.owner.pid]
                self.assertEqual((running.project, running.step), (repository, "nextest"))
                saved = admission_state.read_state(fixture.state_dir).reservations[request.episode]
                self.assertEqual((saved.repo, saved.step), (repository, "nextest"))
                self.assertEqual((saved.queue_waiter.get("repository_name"), saved.queue_waiter.get("step")),
                                 (repository, "nextest"))


    def test_snapshot_without_project_fields_reads_with_empty_projects(self) -> None:
        reservation = cast(dict[str, object], json.loads(self.fixture.reservation.read_text()))
        reservation["repo"] = ""
        self.fixture.write_json(self.fixture.reservation, reservation)
        reading = queue_model(self.fixture).reading
        encoded = wire.encode_reply(wire.ViewReply(reading))
        # Remove only the new optional field from the complete service reply.
        def without_project(value: object) -> object:
            if isinstance(value, dict):
                return {key: without_project(item) for key, item in cast(dict[str, object], value).items()
                        if key != "project"}
            if isinstance(value, list):
                return [without_project(item) for item in cast(list[object], value)]
            return value
        reply = wire.parse_reply(json.dumps(without_project(cast(object, json.loads(encoded)))))
        self.assertIsInstance(reply, wire.ViewReply)
        if isinstance(reply, wire.ViewReply):
            self.assertEqual(reply.reading, reading)
            self.assertTrue(all(not step.project for step in reply.reading.view.waiting))
            self.assertTrue(all(not step.project for step in reply.reading.view.running))


    @override
    def setUp(self) -> None:
        super().setUp()
        config = self.fixture.root / "build_admission.conf"
        write_memory_config(config)
        _ = cast(object, self.enterContext(mock.patch.dict("os.environ", {"CONF_DIR": str(config.parent)})))


    def service_model(self, fixture: AdmissionFixture) -> queue_view.QueueModel:
        reply, = fixture.server.handle_request(wire.ViewRequest())
        assert isinstance(reply, wire.ViewReply)
        return replace(queue_model(self.fixture), reading=reply.reading)


    def test_unit_override_survives_restart_and_matches_the_move(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.free(0)
            fixture.hold_starts()
            first = fixture.request()
            later = fixture.request(since=first.since + 1)
            later = replace(later, identity=replace(later.identity, unit="queue-unit"),
                            sidecar=str(fixture.scope(later.owner)))
            _ = fixture.server.handle_request(first)
            _ = fixture.server.handle_request(later)
            fixture.restart()
            _ = fixture.server.handle_request(first)
            _ = fixture.server.handle_request(later)
            labels = {first.identity.session_id: UnitLabels("first", "builds", "other-unit"),
                      later.identity.session_id: UnitLabels("gate", "builds", "wrong-unit")}
            with mock.patch.object(gate, "session_units", return_value=labels):
                moves = fixture.approve_move(later.owner.pid, unit="queue-unit")
                self.assertEqual([move.unit for move in moves.moves.values()], ["queue-unit"])
                model = self.service_model(fixture)
                self.assertEqual([step.pid for step in model.reading.view.waiting], [later.owner.pid, first.owner.pid])
                self.assertEqual(model.reading.view.waiting[0].unit, "queue-unit")
                self.assertEqual(model.reading.view.waiting[1].unit, "")
                self.assertEqual(queue_evidence.step_labels(model.reading.view.waiting[1], labels).unit, "other-unit")
                self.assertEqual(queue_evidence.step_labels(model.reading.view.waiting[0], {}).unit, "queue-unit")
                fixture.free(60 * admission_records.GIB)
                write_pressure_reading(fixture.root / "pressure")
                _ = fixture.server.run_pass()
                _ = fixture.server.run_pass()
                model = self.service_model(fixture)
                running = next(step for step in model.reading.view.running if step.session_id == later.identity.session_id)
                self.assertEqual(queue_evidence.step_labels(running, labels).unit, "queue-unit")


if __name__ == "__main__":
    _ = unittest.main()


class DurationTextTests(unittest.TestCase):
    def test_duration_text_ranges(self) -> None:
        # The user, 11-30 (List 882): 30s, 16m, 1h 10m, 2d 3h; a zero second part is left out.
        for seconds, expected in ((0, "0s"), (30, "30s"), (59.4, "59s"), (59.6, "1m"), (45 * 60, "45m"),
                                  (70 * 60, "1h 10m"), (119 * 60, "1h 59m"), (120 * 60, "2h"), (19 * 3600, "19h"),
                                  (48 * 3600, "2d"), (51 * 3600, "2d 3h")):
            with self.subTest(seconds=seconds):
                self.assertEqual(queue_view.duration_text(seconds), expected)
