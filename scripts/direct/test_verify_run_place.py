"""Verify startup gives nested and detached steps one live run identity."""
from __future__ import annotations

from scripts.build_queue import admission_state
from scripts.lib.helper_tree_test_support import VERIFY_HELPERS, copy_helpers, verify_test_environment

from scripts.lib.checkout_test_support import copy_runtime, fixture_shim_source, python_tool_source

from dataclasses import replace
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import tempfile
from typing import ClassVar, TypedDict, cast, override
import unittest
from unittest import mock

from scripts.agents import detached_run_record, detached_runs
from scripts.build_queue import admission_protocol as wire, admission_records as records, admission_service as service
from scripts.build_queue.admission_test_support import AdmissionFixture, only_admitted
from scripts.lib.process_start import Started, process_start
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.process_group import send_process_group
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.production import staff

VERIFY = Path(__file__).with_name("verify.sh")


class RunProbe(TypedDict):
    pid: int
    run: str
    name: str
    first_step: dict[str, str]


class VerifyRunPlaceTests(unittest.TestCase):
    runtime_template: ClassVar[Path]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        """Build the copied runtime one time; each test copies it to its own root."""
        template = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="verify-run-place-")))
        scripts = template / "scripts"
        direct = scripts / "direct"
        direct.mkdir(parents=True)
        (direct / "file_lock.sh").symlink_to(VERIFY.with_name("file_lock.sh"))
        (direct / "step_record.py").symlink_to(VERIFY.with_name("step_record.py"))
        for directory in ("agents", "build_targets", "build_hold"):
            (scripts / directory).symlink_to(VERIFY.parent.parent / directory, target_is_directory=True)
        library = scripts / "lib"
        library.mkdir()
        _ = (library / "py").write_text(fixture_shim_source())
        (library / "py").chmod(0o755)
        (library / "package_root.py").symlink_to(VERIFY.parent.parent / "lib/package_root.py")
        (library / "conf_record.sh").symlink_to(VERIFY.parent.parent / "lib/conf_record.sh")
        (library / "build_folders.py").symlink_to(VERIFY.parent.parent / "lib/build_folders.py")
        lint = scripts / "lint"
        lint.mkdir()
        _ = (lint / "invoke.sh").write_text("return 0\n")
        _ = copy_helpers(template, *VERIFY_HELPERS)
        copy_runtime(template)
        cls.runtime_template = template

    def script(self, fixture: AdmissionFixture, *, verb_list: bool = False) -> Path:
        """Execute startup and detachment without the command guard."""
        _ = shutil.copytree(self.runtime_template, fixture.root, symlinks=True, dirs_exist_ok=True)
        direct = fixture.root / "scripts/direct"
        probe = direct / "probe.py"
        _ = probe.write_text('''import json, os, sys
print(json.dumps({"pid": int(sys.argv[1]), "run": os.environ.get("BUILDLOG_RUN", ""), "name": sys.argv[2],
                  "first_step": {key: value for key, value in os.environ.items()
                                 if key.startswith("BUILDLOG_FIRST_STEP_")}}), flush=True)
if "PROBE_VERB_TRAPS" not in os.environ and not sys.stdin.readline():
    raise SystemExit("probe lost its controller")
''')
        prefix, command_marker, dispatch = VERIFY.read_text().partition('\nCMD="${1:-}"\n')
        self.assertTrue(command_marker, 'verify.sh startup marker is missing: CMD="${1:-}"')
        _, detach_marker, after_detach_marker = dispatch.partition('\nDETACHED_RUNS_SCRIPT=')
        self.assertTrue(detach_marker, "verify.sh startup marker is missing: DETACHED_RUNS_SCRIPT=")
        detach_and_identity, shift_marker, after_shift = after_detach_marker.partition('\nshift\n')
        self.assertTrue(shift_marker, "verify.sh startup marker is missing: shift after the run identity")
        script = direct / "verify.sh"
        if verb_list:
            list_dispatch, next_command, _ = after_shift.partition('\nif [[ "$CMD" == example-test ]]')
            self.assertTrue(next_command, "verify.sh verb list dispatch is missing")
            source = prefix + command_marker + detach_marker + detach_and_identity + '''
wait() {
    trap -p INT TERM HUP > "$PROBE_VERB_TRAPS"
    builtin wait "$@"
}
''' + shift_marker + list_dispatch + '''
"$PY" "${BASH_SOURCE[0]%/*}/probe.py" "$$" "$CMD"
IFS= read -r status
finish_verify_run "$status"
exit "$status"
'''
        else:
            source = prefix + detach_marker + detach_and_identity + '''
"$PY" "${BASH_SOURCE[0]%/*}/probe.py" "$$" "$1"
if [[ "$1" == outer ]]; then
    bash "${BASH_SOURCE[0]}" inner
fi
:
'''
        _ = script.write_text(source)
        return script

    def start(self, script: Path, name: str, *words: str,
              **changes: str) -> ManagedProcess[str]:
        repository = script.parents[2] / "repository"
        repository.mkdir()
        _ = (repository / "Cargo.toml").write_text("[workspace]\n")
        environment = verify_test_environment()
        _ = subprocess.run(["git", "init", "--quiet"], cwd=repository, env=environment, check=True,
                           capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        environment.update({"IN_NIX_SHELL": "fixture", "HOME": str(script.parents[2]), **changes})
        process = self.enterContext(launch(["bash", str(script), name, *words], cwd=repository, env=environment,
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           text=True))
        self.addCleanup(self.stop, process)
        return process

    def stop(self, process: ManagedProcess[str]) -> None:
        process.send_group_signal(signal.SIGKILL)
        _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)

    def probe(self, process: ManagedProcess[str]) -> RunProbe:
        assert process.stdout is not None
        self.assertTrue(select.select([process.stdout], [], [], TEST_HANG_GUARD_SECS)[0],
                        "verify startup did not reach the probe")
        line = cast(str, process.stdout.readline())
        self.assertTrue(line, "verify startup exited before the probe")
        return cast(RunProbe, json.loads(line))

    def proceed(self, process: ManagedProcess[str]) -> None:
        assert process.stdin is not None
        _ = process.stdin.write("continue\n")
        process.stdin.flush()

    def verb_status(self, process: ManagedProcess[str], status: int) -> None:
        assert process.stdin is not None
        _ = process.stdin.write(f"{status}\n")
        process.stdin.flush()

    def test_detached_list_parent_saves_the_combined_exit_status(self) -> None:
        for statuses in ((0, 0), (41,)):
            with self.subTest(statuses=statuses), AdmissionFixture() as fixture:
                record_path = fixture.root / "run.json"
                script = self.script(fixture, verb_list=True)
                process = self.start(script, "test,lint", UNIT_DETACHED_RUN="1",
                                     UNIT_DETACHED_RECORD=str(record_path), PROBE_VERB_TRAPS=str(fixture.root / "traps"))
                started = process_start(process.pid)
                self.assertIsInstance(started, Started)
                assert isinstance(started, Started)
                record: detached_run_record.RunRecord = {
                    "run_id": "run", "status": "running", "session_dir": str(fixture.root),
                    "worker": "fixture", "staff_id": "", "label": "verify list",
                    "command": ["bash", str(script), "test,lint"],
                    "log": str(fixture.root / "run.log"), "started_at": 1.0, "pid": 0,
                    "director_dir": "", "done_message_file": "",
                    "command_pid": process.pid, "command_started": started.start,
                }
                _ = record_path.write_text(json.dumps(record))
                for verb, status in zip(("test", "lint"), statuses):
                    self.assertEqual(self.probe(process)["name"], verb)
                    self.verb_status(process, status)
                output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(process.returncode, statuses[-1], output + errors)
                saved = cast(detached_run_record.RunRecord, json.loads(record_path.read_text()))
                self.assertEqual(detached_runs.command_result(saved), detached_runs.CompletedCommand(statuses[-1]))

    def test_later_verbs_use_fresh_placement(self) -> None:
        with AdmissionFixture() as fixture:
            assignment = {
                "BUILDLOG_FIRST_STEP_ASSIGNMENT": str(fixture.root / "first.json"),
                "BUILDLOG_FIRST_STEP_ROUTE": "first-route",
                "BUILDLOG_FIRST_STEP_SINCE": "123",
                "BUILDLOG_FIRST_STEP_PID": "321",
                "BUILDLOG_FIRST_STEP_EPISODE": "first-episode",
            }
            process = self.start(self.script(fixture, verb_list=True), "test,lint",
                                 PROBE_VERB_TRAPS=str(fixture.root / "traps"), **assignment)
            first = self.probe(process)
            self.verb_status(process, 0)
            second = self.probe(process)
            self.verb_status(process, 0)
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, 0, output + errors)
            self.assertEqual(first["first_step"], assignment)
            self.assertEqual(second["first_step"], {})
            self.assertEqual(first["run"], second["run"])

    def test_a_handed_local_grant_keeps_its_reservation_grant_and_sidecar(self) -> None:
        # List 2714: a merge search hands a held local grant to its first verify step; no new request is sent.
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        harness = folder / "placement.sh"
        _ = harness.write_text(shell_functions(VERIFY, "placement_once") + """
verify_helper() {
    printf '%s\\n' "$*" >> "$HELPER_CALLS"
    case "$2" in
        source-key) echo key ;;
        assigned-info) printf 'settings\\tlinux\\tsession\\n' ;;
    esac
}
record_verify_step_plan() { :; }
placement_once || exit $?
printf '%s\\n' "$PLACEMENT_PROVIDER" "$PLACEMENT_EPISODE" "$PLACEMENT_ATTEMPT" \\
    "$PLACEMENT_GRANT_FILE" "$BUILDLOG_PEAK" "$PLACEMENT_ASSIGNMENT_FILE" \\
    "${BUILDLOG_FIRST_STEP_GRANT-unset}" "${BUILDLOG_FIRST_STEP_PEAK-unset}"
""")
        bash = shutil.which("bash")
        assert bash is not None
        environment = {"PATH": os.environ["PATH"], "HELPER_CALLS": str(folder / "calls"),
                       "HOLD_WAIT_DIR": str(folder), "BUILDLOG_CALL_ID": "call", "BUILDLOG_RUN": "41:900",
                       "BUILDLOG_PEAK": str(folder / "own.peak"), "PLACEMENT_EPISODE": "",
                       "BUILDLOG_FIRST_STEP_ASSIGNMENT": str(folder / "assignment.json"),
                       "BUILDLOG_FIRST_STEP_ROUTE": "local\tnatedev\thost\theld-episode\tattempt",
                       "BUILDLOG_FIRST_STEP_SINCE": "123",
                       "BUILDLOG_FIRST_STEP_GRANT": str(folder / "grant.sh"),
                       "BUILDLOG_FIRST_STEP_PEAK": str(folder / "held.peak")}
        # The second route has the extra field that a copies.py on older code sends.
        for route in (environment["BUILDLOG_FIRST_STEP_ROUTE"], "local\tnatedev\thost\t0\theld-episode\tattempt"):
            with self.subTest(route=route):
                result = subprocess.run([bash, str(harness)], cwd=folder,
                                        env={**environment, "BUILDLOG_FIRST_STEP_ROUTE": route}, capture_output=True,
                                        text=True, timeout=TEST_HANG_GUARD_SECS, check=False)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.splitlines(), [
                    "local", "held-episode", "attempt", str(folder / "grant.sh"), str(folder / "held.peak"),
                    str(folder / "assignment.json"), "unset", "unset"])
        self.assertNotIn("place-step", (folder / "calls").read_text())

        missing = {name: value for name, value in environment.items() if name != "BUILDLOG_FIRST_STEP_GRANT"}
        refused = subprocess.run([bash, str(harness)], cwd=folder, env=missing, capture_output=True, text=True,
                                 timeout=TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
        self.assertIn("no shell grant file", refused.stderr)

    def test_verb_list_stops_its_child_without_setting_signal_traps(self) -> None:
        with AdmissionFixture() as fixture:
            traps = fixture.root / "traps"
            process = self.start(self.script(fixture, verb_list=True), "test,lint", PROBE_VERB_TRAPS=str(traps))
            self.assertEqual(self.probe(process)["name"], "test")
            process.send_signal(signal.SIGTERM)
            # Keep the input open. The child must end even though it has no result.
            _ = process.wait(timeout=TEST_HANG_GUARD_SECS)
            assert process.stdout is not None and process.stderr is not None
            self.assertTrue(select.select([process.stdout], [], [], TEST_HANG_GUARD_SECS)[0],
                            "the active verb still holds the output pipe")
            self.assertEqual(process.stdout.readline(), "")
            self.assertIn(process.returncode, (-signal.SIGTERM, 128 + signal.SIGTERM), process.stderr.read())
            self.assertEqual(traps.read_text(), "")

    def identity(self, fixture: AdmissionFixture, probe: RunProbe) -> wire.RunIdentity:
        owner = fixture.proc.owner_start(probe["pid"])
        assert isinstance(owner, service.LiveOwnerIdentity)
        expected = wire.RunIdentity(probe["pid"], owner.start_time)
        self.assertEqual(probe["run"], f"{expected.pid}:{expected.start_time}")
        return expected

    def limit_runs_to_one(self, fixture: AdmissionFixture) -> None:
        """Write a run limit of one."""
        config = fixture.root / "build_targets.conf"
        _ = config.write_text(config.read_text() + "\nlanes.natedev.fixture=1\n")

    def finish_verify_step(self, fixture: AdmissionFixture, probe: RunProbe, run: wire.RunIdentity, *,
                           step: records.VerifyVerb = "check") -> wire.Owner:
        reading = fixture.proc.owner_start(probe["pid"])
        assert isinstance(reading, service.LiveOwnerIdentity)
        owner = wire.Owner(probe["pid"], reading.start_time)
        fixture.proc.register(owner)
        request = fixture.request(owner=owner, episode=probe["name"], run=run, step=step)
        request = replace(request,
            identity=replace(request.identity, verify=records.VerifyCall(step, f"verify {step}", 1, 1)))
        _ = fixture.finish_step(request)
        return owner

    def test_verify_local_grant_checks_an_inherited_run_before_using_it_as_slot_owner(self) -> None:
        with AdmissionFixture() as fixture:
            self.limit_runs_to_one(fixture)
            run = fixture.run_owner()
            memory_run = f"{run.pid}:{run.start_time}"
            process = self.start(self.script(fixture), "check", BUILDLOG_RUN=memory_run)
            probe = self.probe(process)
            self.assertEqual(probe["run"], memory_run)
            self.assertFalse(fixture.server.verify_run_slots)
            owner = self.finish_verify_step(fixture, probe, run)
            self.assertEqual(list(fixture.server.verify_run_slots.values()), [admission_state.VerifyRunSlot("fixture", owner)])
            self.proceed(process)
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, 0, output + errors)

    def test_nested_verify_uses_the_live_ancestor_slot_at_limit_one(self) -> None:
        with AdmissionFixture() as fixture:
            self.limit_runs_to_one(fixture)
            process = self.start(self.script(fixture), "outer")
            outer = self.probe(process)
            run = self.identity(fixture, outer)
            owner = self.finish_verify_step(fixture, outer, run)
            self.proceed(process)
            inner = self.probe(process)
            self.assertNotEqual(inner["pid"], outer["pid"])
            _ = self.finish_verify_step(fixture, inner, run)
            self.assertEqual(list(fixture.server.verify_run_slots.values()), [admission_state.VerifyRunSlot("fixture", owner)])
            self.proceed(process)
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, 0, output + errors)

    def test_nested_doc_step_uses_the_outer_slot_at_limit_one(self) -> None:
        with AdmissionFixture() as fixture:
            self.limit_runs_to_one(fixture)
            process = self.start(self.script(fixture), "outer")
            outer = self.probe(process)
            run = self.identity(fixture, outer)
            self.proceed(process)
            inner = self.probe(process)
            self.assertNotEqual(inner["pid"], outer["pid"])
            _ = self.finish_verify_step(fixture, inner, run, step="doc")
            owner = fixture.proc.owner_start(outer["pid"])
            assert isinstance(owner, service.LiveOwnerIdentity)
            self.assertEqual(list(fixture.server.verify_run_slots.values()),
                             [admission_state.VerifyRunSlot("fixture", wire.Owner(outer["pid"], owner.start_time))])
            self.proceed(process)
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, 0, output + errors)

    def test_startup_does_not_read_the_caller_bash_env(self) -> None:
        with AdmissionFixture() as fixture:
            startup = fixture.root / "caller-startup.sh"
            _ = startup.write_text(': > "${BASH_SOURCE[0]}.ran"\n')
            with mock.patch.dict(os.environ, {"BASH_ENV": str(startup)}):
                process = self.start(self.script(fixture), "startup")
            self.assertEqual(self.probe(process)["pid"], process.pid)
            self.proceed(process)
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, 0, output + errors)
            self.assertFalse(startup.with_suffix(".sh.ran").exists())

    def test_nested_verify_keeps_the_outer_identity_and_queue_order(self) -> None:
        with AdmissionFixture() as fixture:
            process = self.start(self.script(fixture), "outer")
            outer = self.probe(process)
            run = self.identity(fixture, outer)
            first = fixture.request(run=run)
            _ = fixture.finish_step(first)
            fixture.allow_next_start()
            # A live reservation keeps the oversized continuation in the queue.
            _ = only_admitted(fixture.server.handle_request(fixture.request(need=0)))
            fixture.free(0)
            fixture.clock.advance(1)
            peer = fixture.request()
            _ = fixture.server.handle_request(peer)
            self.proceed(process)
            inner = self.probe(process)
            self.assertNotEqual(inner["pid"], outer["pid"])
            self.assertEqual(inner["run"], outer["run"])
            fixture.clock.advance(1)
            second = fixture.request(run=run, need=9 * 1024 ** 3)
            _ = fixture.server.handle_request(second)
            self.assertEqual(fixture.queue_pids(), [second.owner.pid, peer.owner.pid])
            self.assertEqual(fixture.server.waiters[second.episode].row["since"], second.since)
            self.proceed(process)
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, 0, output + errors)

    def test_detached_run_keeps_its_place_after_the_launcher_exits(self) -> None:
        with AdmissionFixture() as fixture:
            script = self.script(fixture)
            launcher = script.with_name("detach.py")
            _ = launcher.write_text('''import os, subprocess, sys
from pathlib import Path
command = sys.argv[sys.argv.index("--") + 1:]
environment = {**os.environ, "UNIT_DETACHED_RUN": "1"}
with Path(os.environ["DETACHED_INPUT"]).open("r") as input_stream:
    with Path(os.environ["DETACHED_OUTPUT"]).open("w") as output:
        with Path(os.environ["DETACHED_ERROR"]).open("w") as errors:
            subprocess.Popen(command, env=environment, stdin=input_stream, stdout=output, stderr=errors,
                             start_new_session=True)
''')
            incoming = fixture.root / "detached.in"
            outgoing = fixture.root / "detached.out"
            os.mkfifo(incoming)
            os.mkfifo(outgoing)
            input_fd = os.open(incoming, os.O_RDWR | os.O_NONBLOCK)
            output_fd = os.open(outgoing, os.O_RDWR | os.O_NONBLOCK)
            self.addCleanup(os.close, input_fd)
            self.addCleanup(os.close, output_fd)
            process = self.start(script, "detached", CODEX_THREAD_ID=staff.caller_identity() or "fixture",
                                 VERIFY_DETACHED_RUNS_SCRIPT=str(launcher), DETACHED_INPUT=str(incoming),
                                 DETACHED_OUTPUT=str(outgoing), DETACHED_ERROR=str(fixture.root / "detached.err"))
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, 0, output + errors)
            self.assertTrue(select.select([output_fd], [], [], TEST_HANG_GUARD_SECS)[0],
                            "detached verify did not reach the probe")
            probe = cast(RunProbe, json.loads(os.read(output_fd, 65536)))
            run = self.identity(fixture, probe)
            self.addCleanup(self.end_detached, run.pid)
            self.assertNotEqual(run.pid, process.pid)
            self.assertIsInstance(fixture.proc.owner_start(process.pid), service.OwnerProcessGone)
            first = fixture.request(run=run)
            _ = fixture.finish_step(first)
            fixture.free(0)
            fixture.clock.advance(1)
            peer = fixture.request()
            _ = fixture.server.handle_request(peer)
            fixture.clock.advance(1)
            second = fixture.request(run=run)
            _ = fixture.server.handle_request(second)
            self.assertEqual(fixture.queue_pids(), [second.owner.pid, peer.owner.pid])
            _ = os.write(input_fd, b"continue\n")

    def test_a_claude_call_detaches_with_its_pid_and_runs_attached_on_exit_3(self) -> None:
        # List 1079: a Claude session's verify.sh call detaches too; detached_runs.py checks that the session typed it.
        for status in (0, 3):
            with self.subTest(status=status), AdmissionFixture() as fixture:
                script = self.script(fixture)
                launcher = script.with_name("detach.py")
                called = fixture.root / "detach-arguments"
                _ = launcher.write_text("import json, sys\nfrom pathlib import Path\n"
                                        + f"_ = Path({str(called)!r}).write_text(json.dumps(sys.argv[1:]))\n"
                                        + f"raise SystemExit({status})\n")
                process = self.start(script, "typed", CLAUDE_CODE_SESSION_ID="claude-session",
                                     VERIFY_DETACHED_RUNS_SCRIPT=str(launcher))
                if status == 3:
                    self.assertEqual(self.probe(process)["pid"], process.pid)
                    self.proceed(process)
                output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(process.returncode, 0, output + errors)
                arguments = cast(list[str], json.loads(called.read_text()))
                self.assertEqual(arguments[:3], ["start", "--session-call", str(process.pid)])
                if status == 0:
                    self.assertNotIn('"pid"', output, "a detached call also ran attached")

    def test_attached_build_stays_in_the_foreground_under_a_codex_worker(self) -> None:
        with AdmissionFixture() as fixture:
            script = self.script(fixture)
            launcher = script.with_name("detach.py")
            started = fixture.root / "detach-started"
            _ = launcher.write_text(f"from pathlib import Path\n_ = Path({str(started)!r}).write_text('started')\n")
            process = self.start(script, "build", "sample", "--release", "--attached",
                                 CODEX_THREAD_ID=staff.caller_identity() or "fixture",
                                 VERIFY_DETACHED_RUNS_SCRIPT=str(launcher))
            probe = self.probe(process)
            self.assertEqual(probe["pid"], process.pid)
            self.proceed(process)
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, 0, output + errors)
            self.assertFalse(started.exists(), "an --attached build started the detach launcher")

    def end_detached(self, pid: int) -> None:
        try:
            send_process_group(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def test_startup_keeps_an_inherited_run_identity(self) -> None:
        with AdmissionFixture() as fixture:
            inherited = "321:987654"
            process = self.start(self.script(fixture), "inherited", BUILDLOG_RUN=inherited)
            self.assertEqual(self.probe(process)["run"], inherited)
            self.proceed(process)
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, 0, output + errors)

    def test_non_linux_startup_reads_no_proc_and_creates_no_run_identity(self) -> None:
        for os_type in ("darwin23", "freebsd14"):
            with self.subTest(os_type=os_type), AdmissionFixture() as fixture:
                script = self.script(fixture)
                shim = fixture.root / "scripts/lib/py"
                shim.unlink()
                _ = shim.write_text(python_tool_source('''import os, sys
if sys.argv[2:3] == ["start"]:
    raise SystemExit("Non-Linux startup requested a process start time")
os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
'''))
                shim.chmod(0o755)
                process = self.start(script, "non-linux", OSTYPE=os_type)
                self.assertEqual(self.probe(process)["run"], "")
                self.proceed(process)
                output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(process.returncode, 0, output + errors)
