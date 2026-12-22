"""Check that tests isolate access to machine state."""

from __future__ import annotations

import ast
from pathlib import Path
import tempfile
from typing import final
import unittest
from unittest.mock import patch

from scripts.lib import live_state_tests as check


def scans_live_state(path: Path) -> bool:
    return path.match("test_*.py") or path.match("*_test.py") or path.match("test_*.sh")


def live_state_findings(relative: str, source: str, tree: ast.Module | None) -> tuple[check.Finding, ...]:
    if relative.endswith(".sh"):
        return tuple(check.shell_findings(relative, source))
    if not check.CANDIDATE.search(source):
        return ()
    if tree is None:
        return tuple(check.TestSource(relative, source).scan())
    # TestSource parses in its constructor. Supply this file's tree only for that call.
    def parsed(text: str, *, filename: str) -> ast.Module:
        if text != source or filename != relative:
            raise ValueError(f"Unexpected source for {filename}")
        return tree

    with patch.object(ast, "parse", new=parsed):
        module = check.TestSource(relative, source)
    return tuple(module.scan())


def live_state_violations(repository: Path, findings: list[check.Finding]) -> list[check.Finding]:
    # Keep the production sort, duplicate removal and one-use KEPT_PLACES accounting.
    with patch.object(check, "findings", return_value=iter(findings)):
        return check.violations(repository)


@final
class LiveStateTests(unittest.TestCase):
    def findings(self, source: str, *, name: str = "test_sample.py") -> list[check.Finding]:
        with tempfile.TemporaryDirectory() as folder:
            repository = Path(folder)
            scripts = repository / "scripts"
            scripts.mkdir()
            _ = (scripts / name).write_text(source, encoding="utf-8")
            return check.violations(repository)

    def test_shared_scan_matches_the_live_state_check(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            repository = Path(folder)
            scripts = repository / "scripts"
            scripts.mkdir()
            for name, source in (("test_task.py", "import os\ndef test_task(): os.getppid()"),
                                 ("task_test.py", "import os\ndef test_task(): os.getppid()"),
                                 ("test_task.sh", "test_task() {\n rm /build/claim\n}\n"),
                                 ("task_test_support.py", "import os\ndef test_task(): os.getppid()")):
                path = scripts / name
                _ = path.write_text(source, encoding="utf-8")
                tree = ast.parse(source) if path.suffix == ".py" else None
                findings = list(live_state_findings(f"scripts/{name}", source, tree)) if scans_live_state(path) else []
                self.assertEqual(live_state_violations(repository, findings), check.violations(repository))
                path.unlink()

    def test_detached_launch_requires_a_staff_fixture(self) -> None:
        source = (
            "from unittest.mock import patch\n"
            "from scripts.agents import detached_runs as runs\n"
            "from scripts.production import staff\n"
            "def launch_record():\n"
            "    runs.command_start(arguments)\n"
            "def test_kill_detached_run():\n"
            "    launch_record()\n"
        )
        finding, = self.findings(source)
        self.assertEqual((finding.line, finding.access), (5, check.Access.STAFF))
        self.assertEqual(finding.message(), (
            "scripts/test_sample.py:5: test_kill_detached_run reads the live staff file. "
            + "Isolate it with a fixture or add it to KEPT_PLACES with a reason."
        ))
        isolated = source.replace(
            "    launch_record()\n",
            "    with patch.object(staff, 'local_snapshot', return_value=staff.StaffSnapshot(())):\n" +
            "        launch_record()\n",
        )
        self.assertEqual(self.findings(isolated), [])

    def test_staff_file_override_can_use_a_fixture_root(self) -> None:
        source = (
            "import os\n"
            "from pathlib import Path\n"
            "from unittest.mock import patch\n"
            "from scripts.production import staff\n"
            "from scripts.production.gate_test_support import MergeGateFixture\n"
            "from scripts.production.staff_test_support import StaffTestCase\n"
            "class TestStaff(Fixture):\n"
            "    def test_staff(self):\n"
            "        environment = {**self.environment, 'STAFF_FILE': str(self.root / 'staff.json')}\n"
            "        with patch.dict(os.environ, environment):\n"
            "            staff.local_snapshot()\n"
            "        with patch.dict(os.environ, {'STAFF_FILE': str(self.root / 'nested' / 'staff.json')}):\n"
            "            Path(os.environ['STAFF_FILE']).read_bytes()\n"
        )
        for fixture in ("MergeGateFixture", "StaffTestCase"):
            with self.subTest(fixture=fixture):
                isolated = source.replace("(Fixture)", f"({fixture})")
                self.assertEqual(self.findings(isolated), [])
                live = isolated.replace("self.root /", "Path('/home/operator') /")
                self.assertEqual([(item.line, item.access) for item in self.findings(live)],
                                 [(11, check.Access.STAFF), (13, check.Access.STAFF)])

    def test_cgroup_write_requires_a_private_scope(self) -> None:
        source = (
            "from pathlib import Path\n" +
            "from tempfile import TemporaryDirectory\n" +
            "from unittest.mock import patch\n" +
            "from scripts.lib import process_stop\n" +
            "def test_kill_scope():\n" +
            "    scope = process_stop.CGROUP_ROOT / 'test.scope'\n" +
            "    (scope / 'cgroup.kill').write_text('1')\n"
        )
        finding, = self.findings(source)
        self.assertEqual((finding.line, finding.access), (7, check.Access.CGROUP_WRITE))
        isolated = source.replace(
            "    scope = process_stop.CGROUP_ROOT / 'test.scope'\n" +
            "    (scope / 'cgroup.kill').write_text('1')\n",
            "    with TemporaryDirectory() as folder:\n" +
            "        with patch.object(process_stop, 'CGROUP_ROOT', Path(folder)):\n" +
            "            scope = process_stop.CGROUP_ROOT / 'test.scope'\n" +
            "            (scope / 'cgroup.kill').write_text('1')\n",
        )
        self.assertEqual(self.findings(isolated), [])
        self.assertEqual(self.findings(
            "from pathlib import Path\n" +
            "from tempfile import TemporaryDirectory\n" +
            "from scripts.build_queue.program_start_test_support import PrivateScopeGuard\n" +
            "def test_owned_scope():\n" +
            "    with TemporaryDirectory() as folder:\n" +
            "        guard = PrivateScopeGuard(Path(folder), private_slice)\n" +
            "        guard.guarded_write(Path('/sys/fs/cgroup') / private_slice / scope / 'cgroup.kill', '1')\n"
        ), [])

    def test_signal_requires_a_fixture_child(self) -> None:
        source = (
            "import os\n"
            "import signal\n"
            "import subprocess\n"
            "def test_signal():\n"
            "    target = 1\n"
            "    os.kill(target, signal.SIGKILL)\n"
        )
        finding, = self.findings(source)
        self.assertEqual((finding.line, finding.access), (6, check.Access.SIGNAL))
        self.assertEqual(self.findings(source.replace(
            "    target = 1", "    child = subprocess.Popen(command)\n    target = child.pid"
        )), [])

    def test_raw_signals_refuse_reaped_children_closed_pidfds_and_inherited_pids(self) -> None:
        source = (
            "import os, signal, subprocess\n"
            "from unittest import TestCase\n"
            "class Example(TestCase):\n"
            "    def test_signal(self):\n"
            "        child = subprocess.Popen(command)\n"
            "        pid = child.pid\n"
            "        descriptor = os.pidfd_open(pid)\n"
            "        self.addCleanup(os.kill, int(os.environ['PID']), signal.SIGKILL)\n"
            "        child.wait()\n"
            "        os.kill(child.pid, signal.SIGKILL)\n"
            "        os.kill(pid, signal.SIGKILL)\n"
            "        signal.pidfd_send_signal(descriptor, signal.SIGKILL)\n"
            "        os.close(descriptor)\n"
            "        signal.pidfd_send_signal(descriptor, signal.SIGKILL)\n"
        )
        self.assertEqual([(item.line, item.access) for item in self.findings(source)],
                         [(8, check.Access.SIGNAL), (10, check.Access.SIGNAL), (11, check.Access.SIGNAL),
                          (14, check.Access.SIGNAL)])

    def test_finally_flags_a_numeric_signal_after_a_wait(self) -> None:
        source = (
            "import os, signal, subprocess\n"
            "def test_cleanup():\n"
            "    child = subprocess.Popen(command)\n"
            "    pid = child.pid\n"
            "    try:\n"
            "        child.wait(timeout=5)\n"
            "    finally:\n"
            "        os.kill(child.pid, signal.SIGKILL)\n"
            "        os.kill(pid, signal.SIGKILL)\n"
            "        if child.poll() is None:\n"
            "            child.kill()\n"
        )
        self.assertEqual([(item.line, item.access) for item in self.findings(source)],
                         [(8, check.Access.SIGNAL), (9, check.Access.SIGNAL)])
        for condition in ("child.poll() is None", "child.returncode is None"):
            with self.subTest(condition=condition):
                guarded = source[:source.index("        os.kill")] + (
                    f"        if {condition}:\n"
                    + "            os.kill(child.pid, signal.SIGKILL)\n"
                )
                self.assertEqual(self.findings(guarded), [])

    def test_saved_group_number_cannot_be_a_cleanup_argument(self) -> None:
        source = """\
import os, signal, subprocess
from unittest import TestCase
from scripts.lib.process_group import send_process_group
def kill_group(group):
    send_process_group(group, signal.SIGKILL)
class Tests(TestCase):
    def test_group(self):
        leader = subprocess.Popen(command, start_new_session=True)
        group = os.getpgid(leader.pid)
        self.addCleanup(kill_group, group)
        leader.wait()
        self.assertFalse(group_running(group))
"""
        finding, = self.findings(source)
        self.assertEqual((finding.line, finding.access), (5, check.Access.SIGNAL))
        retained = source.replace(
            "from scripts.lib.process_group import send_process_group",
            "from scripts.lib.process_group import open_descendant_pidfd",
        ).replace("send_process_group(group, signal.SIGKILL)", "signal.pidfd_send_signal(group, signal.SIGKILL)")
        retained = retained.replace("group = os.getpgid(leader.pid)", "group = open_descendant_pidfd(leader.pid)")
        self.assertEqual(self.findings(retained), [])

    def test_signal_descendant_checks_a_reported_pid(self) -> None:
        source = (
            "import os\n"
            "import signal\n"
            "from scripts.lib import process_group\n"
            "def test_signal():\n"
            "    reported_pid = int(stream.readline())\n"
            "    os.kill(reported_pid, signal.SIGTERM)\n"
        )
        finding, = self.findings(source)
        self.assertEqual((finding.line, finding.access), (6, check.Access.SIGNAL))
        fixed = source.replace("os.kill(", "process_group.signal_descendant(")
        self.assertEqual(self.findings(fixed), [])
        finding, = self.findings(fixed.replace("from scripts.lib", "from another_module"))
        self.assertEqual((finding.line, finding.access), (6, check.Access.SIGNAL))

    def test_descendant_pidfd_preserves_the_proof_until_close(self) -> None:
        source = (
            "import os\n"
            "import signal\n"
            "from scripts.lib.process_group import open_descendant_pidfd\n"
            "def test_signal():\n"
            "    fd = open_descendant_pidfd(reported_pid)\n"
            "    signal.pidfd_send_signal(fd, signal.SIGTERM)\n"
            "    os.close(fd)\n"
        )
        self.assertEqual(self.findings(source), [])
        finding, = self.findings(source.replace("open_descendant_pidfd(reported_pid)", "os.pidfd_open(reported_pid)"))
        self.assertEqual((finding.line, finding.access), (6, check.Access.SIGNAL))

    def test_linux_claim_requires_a_private_target_state_root(self) -> None:
        source = (
            "import os\n"
            "from pathlib import Path\n"
            "from tempfile import TemporaryDirectory\n"
            "from unittest.mock import patch\n"
            "from scripts.mac_test import mac_test\n"
            "def test_claim():\n"
            "    with TemporaryDirectory() as temporary:\n"
            "        root = Path(temporary)\n"
            "        with patch.dict(os.environ, {'HOME': str(root)}):\n"
            "            def claim():\n"
            "                paths = mac_test.state_paths('linux')\n"
            "                mac_test.command_claim(arguments, paths)\n"
            "            with patch.object(controller, 'claim', side_effect=claim):\n"
            "                controller.claim()\n"
        )
        finding, = self.findings(source)
        self.assertEqual((finding.line, finding.access), (12, check.Access.TARGET_CLAIM))
        self.assertEqual(self.findings(source.replace(
            "'HOME': str(root)", "'HOME': str(root), 'BUILD_TARGETS_STATE_DIR': str(root / 'targets')"
        )), [])

    def test_fork_signal_requires_the_positive_parent_result(self) -> None:
        source = (
            "import os\n"
            "import signal\n"
            "def test_fork():\n"
            "    child = os.fork()\n"
            "    if child == 0:\n"
            "        os.kill(child, signal.SIGKILL)\n"
            "        os._exit(0)\n"
            "    os.kill(child, signal.SIGKILL)\n"
        )
        finding, = self.findings(source)
        self.assertEqual((finding.line, finding.access), (6, check.Access.SIGNAL))
        self.assertEqual(self.findings(source.replace("        os.kill(child, signal.SIGKILL)\n", "")), [])

    def test_signal_loop_requires_ownership_of_each_pid(self) -> None:
        source = (
            "import os\n"
            "import signal\n"
            "import subprocess\n"
            "def test_loop():\n"
            "    child = subprocess.Popen(command)\n"
            "    for pid in (child.pid, other_pid):\n"
            "        os.kill(pid, signal.SIGKILL)\n"
        )
        finding, = self.findings(source)
        self.assertEqual((finding.line, finding.access), (7, check.Access.SIGNAL))
        self.assertEqual(self.findings(source.replace("other_pid", "child.pid")), [])

    def test_waitpid_proves_a_positive_direct_child(self) -> None:
        source = (
            "import os\n"
            "import signal\n"
            "def stop(pid):\n"
            "    if pid <= 0:\n"
            "        return\n"
            "    try:\n"
            "        waited, _ = os.waitpid(pid, os.WNOHANG)\n"
            "    except ChildProcessError:\n"
            "        return\n"
            "    if waited == 0:\n"
            "        os.kill(pid, signal.SIGKILL)\n"
            "def test_waitpid():\n"
            "    stop(reported)\n"
        )
        self.assertEqual(self.findings(source), [])
        unproven = source.replace("    if pid <= 0:\n        return\n", "")
        finding, = self.findings(unproven)
        self.assertEqual((finding.line, finding.access), (9, check.Access.SIGNAL))

    def test_pidfd_cleanup_requires_a_fixture_pid(self) -> None:
        source = (
            "import json\n"
            "import os\n"
            "import signal\n"
            "import subprocess\n"
            "def test_pidfd():\n"
            "    child = subprocess.Popen(command, stdout=subprocess.PIPE)\n"
            "    report = json.loads(child.stdout.readline())\n"
            "    descriptor = os.pidfd_open(other_pid)\n"
            "    try:\n"
            "        signal.pidfd_send_signal(descriptor, signal.SIGKILL)\n"
            "    finally:\n"
            "        os.close(descriptor)\n"
        )
        finding, = self.findings(source)
        self.assertEqual((finding.line, finding.access), (10, check.Access.SIGNAL))
        self.assertEqual(self.findings(source.replace("other_pid", "report['pid']")), [])
        closed_first = source.replace("    try:\n", "    os.close(descriptor)\n    try:\n")
        finding, = self.findings(closed_first.replace("other_pid", "report['pid']"))
        self.assertEqual((finding.line, finding.access), (11, check.Access.SIGNAL))

    def test_systemctl_stop_requires_each_target_to_be_private(self) -> None:
        source = (
            "import subprocess\n"
            "from pathlib import Path\n"
            "from tempfile import TemporaryDirectory\n"
            "from scripts.build_queue.program_start_test_support import PrivateScopeGuard\n"
            "def test_scope():\n"
            "    fixture.use_private_scope()\n"
            "    with TemporaryDirectory() as temporary:\n"
            "        guard = PrivateScopeGuard(Path(temporary), private_slice)\n"
            "        path = Path('/sys/fs/cgroup/live.scope')\n"
            "        unit = guard.owned_unit(fixture.scope)\n"
            "        subprocess.run(['systemctl', '--user', 'stop', unit, path.name])\n"
        )
        finding, = self.findings(source)
        self.assertEqual((finding.line, finding.access), (11, check.Access.SERVICE))
        self.assertEqual(self.findings(source.replace(", path.name", "")), [])
        finding, = self.findings(source.replace("'stop', unit, path.name", "'restart', unit"))
        self.assertEqual((finding.line, finding.access), (11, check.Access.SERVICE))

    def test_keyword_write_operands_require_private_paths(self) -> None:
        source = (
            "import os\n"
            "from pathlib import Path\n"
            "from tempfile import TemporaryDirectory\n"
            "def test_writes():\n"
            "    with TemporaryDirectory() as temporary:\n"
            "        root = Path(temporary)\n"
            "        os.open(path=Path('/sys/fs/cgroup/test.scope/cgroup.kill'), flags=os.O_WRONLY)\n"
            "        os.unlink(path=Path('/build/claim.lock'))\n"
        )
        self.assertEqual([(item.line, item.access) for item in self.findings(source)],
                         [(7, check.Access.CGROUP_WRITE), (8, check.Access.BUILD_WRITE)])
        private = source.replace("Path('/sys/fs/cgroup/test.scope/cgroup.kill')", "root / 'cgroup.kill'")
        self.assertEqual(self.findings(private.replace("Path('/build/claim.lock')", "root / 'claim.lock'")), [])

    def test_shell_write_after_and_requires_a_private_root(self) -> None:
        source = 'test_lock() {\n true && root=/build && rm "$root/claim.lock"\n}\n'
        finding, = self.findings(source, name="test_lock.sh")
        self.assertEqual((finding.line, finding.access), (2, check.Access.BUILD_WRITE))
        self.assertEqual(self.findings(source.replace("root=/build", "root=$(mktemp -d)"), name="test_lock.sh"), [])

    def test_shell_then_reports_live_removal_and_live_slice_stop(self) -> None:
        source = 'test_cleanup() {\n if true; then rm /build/claim; systemctl --user stop builds.slice; fi;\n}\n'
        self.assertEqual({(item.line, item.access) for item in self.findings(source, name="test_cleanup.sh")},
                         {(2, check.Access.BUILD_WRITE), (2, check.Access.SERVICE)})

    def test_scope_guard_reports_an_explicit_live_slice(self) -> None:
        source = (
            "from pathlib import Path\n"
            "from scripts.build_queue.program_start_test_support import PrivateScopeGuard\n"
            "def test_control():\n"
            "    guard = PrivateScopeGuard(folder, unit)\n"
            "    guard.guarded_write(Path('/sys/fs/cgroup/builds.slice/cgroup.freeze'), '1')\n"
        )
        finding, = self.findings(source)
        self.assertEqual((finding.line, finding.access), (5, check.Access.CGROUP_WRITE))

    def test_overridden_setup_must_activate_the_base_fixture(self) -> None:
        source = (
            "from pathlib import Path\n"
            "from scripts.lib.nix_env_test_support import NixFixture\n"
            "class Example(NixFixture):\n"
            "    def setUp(self):\n"
            "        pass\n"
            "    def test_home(self):\n"
            "        Path.home().iterdir()\n"
        )
        finding, = self.findings(source)
        self.assertEqual((finding.line, finding.access), (7, check.Access.HOME))
        self.assertEqual(self.findings(source.replace("pass", "super().setUp()")), [])

    def test_only_the_move_test_world_home_isolates_a_setup(self) -> None:
        source = (
            "from unittest import TestCase\n"
            "from scripts.accounts.move_test_support import world_home\n"
            "from scripts.lib import conf\n"
            "class Example(TestCase):\n"
            "    def setUp(self):\n"
            "        self.home = self.enterContext(world_home('Asia/Ho_Chi_Minh', 'home@example.invalid'))\n"
            "    def test_config(self):\n"
            "        conf.read('production')\n"
        )
        self.assertEqual(self.findings(source), [])
        other = source.replace("from scripts.accounts.move_test_support import world_home",
                               "from scripts.lib.other_support import world_home")
        finding, = self.findings(other)
        self.assertEqual((finding.line, finding.access), (8, check.Access.CONFIG))

    def test_setup_environment_isolates_only_its_private_roots(self) -> None:
        source = (
            "import os\n"
            "from pathlib import Path\n"
            "from tempfile import TemporaryDirectory\n"
            "from unittest import TestCase\n"
            "from unittest.mock import patch\n"
            "from scripts.production import record_store, showrunner_state\n"
            "from scripts.lib import conf\n"
            "class Example(TestCase):\n"
            "    def restore(self):\n"
            "        if use_snapshot:\n"
            "            self.root = Path(self.enterContext(TemporaryDirectory())) / 'snapshot'\n"
            "        else:\n"
            "            self.root = Path(self.enterContext(TemporaryDirectory())) / 'new'\n"
            "    def setUp(self):\n"
            "        self.restore()\n"
            "        self.enterContext(patch.dict(os.environ, {'CONF_DIR': str(self.root / 'config')}))\n"
            "        os.environ['SHOWRUNNER_STATE_DIR'] = str(self.root / 'roles')\n"
            "    def test_roots(self):\n"
            "        conf.read('production')\n"
            "        (showrunner_state.state_root() / 'role.json').read_bytes()\n"
            "        (record_store.state_root() / 'role.json').read_bytes()\n"
        )
        self.assertEqual(self.findings(source), [])
        live = source.replace("Path(self.enterContext(TemporaryDirectory())) / 'new'", "Path('/home/operator')")
        self.assertEqual([(item.line, item.access) for item in self.findings(live)],
                         [(19, check.Access.CONFIG), (20, check.Access.STATE), (21, check.Access.STATE)])
        replaced = source.replace(
            "        conf.read('production')",
            "        os.environ['CONF_DIR'] = '/etc'\n"
            + "        os.environ['SHOWRUNNER_STATE_DIR'] = '/home/operator/roles'\n"
            + "        conf.read('production')",
        )
        self.assertEqual([(item.line, item.access) for item in self.findings(replaced)],
                         [(21, check.Access.CONFIG), (22, check.Access.STATE), (23, check.Access.STATE)])

    def test_config_overrides_and_state_roots_follow_the_read_api(self) -> None:
        source = (
            "import os\n"
            "from pathlib import Path\n"
            "from tempfile import TemporaryDirectory\n"
            "from unittest.mock import patch\n"
            "from scripts.accounts import refusal_watch\n"
            "from scripts.production import record_store\n"
            "from scripts.lib import conf\n"
            "def test_roots():\n"
            "    with TemporaryDirectory() as temporary:\n"
            "        root = Path(temporary)\n"
            "        with patch.dict(os.environ, CONF_DIR=str(root), XDG_STATE_HOME=str(root), "
                    "REFUSAL_WATCH_STATE_DIR=str(root)):\n"
            "            conf.read(Path('/etc/production.conf'))\n"
            "            refusal_watch.state_root().iterdir()\n"
            "            record_store.state_root().iterdir()\n"
            "            os.environ.update(CHANGED='fixture', CONF_DIR='/etc')\n"
            "            conf.read('production')\n"
        )
        self.assertEqual([(item.line, item.access) for item in self.findings(source)],
                         [(12, check.Access.CONFIG), (13, check.Access.STATE),
                          (14, check.Access.STATE), (16, check.Access.CONFIG)])

    def test_copy_configuration_must_be_installed(self) -> None:
        source = (
            "import os\n"
            "from pathlib import Path\n"
            "from tempfile import TemporaryDirectory\n"
            "from unittest.mock import patch\n"
            "from scripts.lib import build_folders\n"
            "from scripts.lib.build_copies_test_support import private_copy_config\n"
            "def test_build():\n"
            "    with TemporaryDirectory() as temporary:\n"
            "        private = private_copy_config(Path(temporary))\n"
            "        build_folders.build_root().mkdir()\n"
        )
        finding, = self.findings(source)
        self.assertEqual((finding.line, finding.access), (10, check.Access.BUILD_WRITE))
        self.assertEqual(self.findings(source.replace(
            "        build_folders", "        with patch.dict(os.environ, private.environment):\n            build_folders"
        )), [])

    def test_conditional_live_config_override_reaches_a_later_read(self) -> None:
        source = (
            "import os, sys\n"
            "from tempfile import TemporaryDirectory\n"
            "from scripts.lib import conf\n"
            "def test_config():\n"
            "    with TemporaryDirectory() as folder:\n"
            "        os.environ['CONF_DIR'] = folder\n"
            "        if sys.platform == 'linux':\n"
            "            os.environ['CONF_DIR'] = '/etc'\n"
            "        conf.read('build_folders')\n"
        )
        finding, = self.findings(source)
        self.assertEqual((finding.line, finding.access), (9, check.Access.CONFIG))
        self.assertEqual(self.findings(source.replace("'/etc'", "folder")), [])
        self.assertEqual(self.findings(source.replace("        conf.read", "            return\n        conf.read")), [])

    def test_config_environment_requires_a_private_build_root(self) -> None:
        source = (
            "import os\n"
            "from pathlib import Path\n"
            "from tempfile import TemporaryDirectory\n"
            "from unittest.mock import patch\n"
            "from scripts.lib import build_folders\n"
            "from scripts.lint.memory_test_support import config_environment\n"
            "def test_build():\n"
            "    with TemporaryDirectory() as temporary:\n"
            "        root = Path(temporary)\n"
            "        with patch.dict(os.environ, config_environment(root)):\n"
            "            build_folders.build_root().mkdir()\n"
        )
        self.assertEqual(self.findings(source), [])
        repaired = source.replace(
            "        with patch.dict",
            "        config = root / 'build_folders.conf'\n"
            + "        config.write_bytes(b'roots.build=/build\\nroots.build.natedev=/build\\n')\n"
            + "        with patch.dict",
        )
        self.assertEqual(self.findings(repaired), [])
        overwritten = source.replace(
            "            build_folders",
            "            (root / 'build_folders.conf').write_bytes(b'roots.build=/build\\n')\n"
            + "            build_folders",
        )
        finding, = self.findings(overwritten)
        self.assertEqual((finding.line, finding.access), (12, check.Access.BUILD_WRITE))
        replaced = source.replace(
            "        with patch.dict(os.environ, config_environment(root)):\n",
            "        environment = config_environment(root)\n"
            + "        (root / 'build_folders.conf').write_bytes(b'roots.build=/build\\n')\n"
            + "        with patch.dict(os.environ, environment):\n",
        )
        finding, = self.findings(replaced)
        self.assertEqual((finding.line, finding.access), (13, check.Access.BUILD_WRITE))

    def test_kept_place_matches_only_its_recorded_site(self) -> None:
        source = (
            "import os\n"
            "def test_kept():\n"
            "    os.getppid()\n"
            "    os.getppid()\n"
        )
        kept = check.KeptPlace("scripts/test_sample.py", "test_kept", check.Access.PROCESS,
                               "Read the parent PID.", check.Effect.READ, "os.getppid()")
        with patch.object(check, "KEPT_PLACES", (kept,)):
            finding, = self.findings(source)
        self.assertEqual((finding.line, finding.access), (4, check.Access.PROCESS))

    def test_kept_place_follows_its_site_when_an_edit_moves_the_line(self) -> None:
        source = (
            "import os\n"
            "def test_other():\n"
            "    pass\n"
            "def test_kept():\n"
            "    os.getppid()\n"
            "def test_new():\n"
            "    os.getppid()\n"
        )
        kept = check.KeptPlace("scripts/test_sample.py", "test_kept", check.Access.PROCESS,
                               "Read the parent PID.", check.Effect.READ, "os.getppid()")
        with patch.object(check, "KEPT_PLACES", (kept,)):
            finding, = self.findings(source)
        self.assertEqual((finding.line, finding.test, finding.access), (7, "test_new", check.Access.PROCESS))

    def test_build_create_and_remove_require_a_fixture_root(self) -> None:
        source = (
            "from pathlib import Path\n"
            "from tempfile import TemporaryDirectory\n"
            "def test_build_lock():\n"
            "    root = Path('/build')\n"
            "    lock = root / '.build-claim-locks/claude.lock'\n"
            "    lock.parent.mkdir()\n"
            "    lock.unlink()\n"
        )
        self.assertEqual(
            [(finding.line, finding.access) for finding in self.findings(source)],
            [(6, check.Access.BUILD_WRITE), (7, check.Access.BUILD_WRITE)],
        )
        isolated = source.replace(
            "    root = Path('/build')\n",
            "    with TemporaryDirectory() as folder:\n        root = Path(folder)\n",
        ).replace("    lock", "        lock")
        self.assertEqual(self.findings(isolated), [])
        found = self.findings("test_lock() {\n root=/build\n rm \"$root/claim.lock\"\n}\n", name="test_lock.sh")
        self.assertEqual([(item.line, item.access) for item in found], [(3, check.Access.BUILD_WRITE)])

    def test_finds_direct_reads_of_machine_state(self) -> None:
        cases = (
            ("from pathlib import Path", "Path.home().iterdir()", check.Access.HOME),
            ("from pathlib import Path", "Path('/etc/settings.conf').read_text()", check.Access.CONFIG),
            ("from pathlib import Path", "Path('~/.local/state/result').read_text()", check.Access.STATE),
            ("from tempfile import gettempdir", "gettempdir()", check.Access.TEMPORARY),
            ("import subprocess", "subprocess.run(['ssh', 'fixture-host'])", check.Access.SERVICE),
            ("from pathlib import Path", "Path('/proc/1/stat').read_text()", check.Access.PROCESS),
            ("import os; from pathlib import Path", "Path(os.environ['CONF_DIR']).iterdir()", check.Access.CONFIG),
            ("import os; from pathlib import Path", "Path(os.getenv('STAFF_FILE')).read_text()", check.Access.STAFF),
            ("import os; from pathlib import Path", "Path(os.environ['XDG_STATE_HOME']).iterdir()", check.Access.STATE),
            ("from pathlib import Path; from scripts.build_targets import mac_linux",
             "next(mac_linux.unowned(folder=Path('/etc')), None)", check.Access.CONFIG),
        )
        for imported, operation, expected in cases:
            with self.subTest(operation=operation):
                finding, = self.findings(f"{imported}\ndef test_access():\n    {operation}\n")
                self.assertEqual((finding.line, finding.access), (3, expected))

    def test_process_mount_probe_and_fixture_pid_reads(self) -> None:
        source = """\
import os
from pathlib import Path
import subprocess
def test_proc():
    Path('/proc').is_dir()
    child = subprocess.Popen(['sleep', '60'])
    for pid in (os.getpid(), child.pid):
        (Path('/proc') / str(pid) / 'stat').read_text()
    Path('/proc').iterdir()
    Path('/proc/1').is_dir()
"""
        self.assertEqual([(finding.line, finding.access) for finding in self.findings(source)],
                         [(9, check.Access.PROCESS), (10, check.Access.PROCESS)])
        finding, = self.findings(source.replace("os.getpid(), child.pid", "1, child.pid")
                                 .replace("    Path('/proc').iterdir()\n    Path('/proc/1').is_dir()\n", ""))
        self.assertEqual(finding.access, check.Access.PROCESS)

    def test_saved_environment_resolves_config_at_assignment(self) -> None:
        source = """\
import os, tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from scripts.lib import conf
class Tests(TestCase):
    def environment(self):
        return {"CONF_DIR": str(self.config)}
    def test_config(self):
        self.config = Path("/etc")
        environment = self.environment()
        self.config = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.dict(os.environ, environment, clear=True):
            conf.read("lint")
"""
        for assignment in ('environment = self.environment()', 'environment = {"CONF_DIR": str(self.config)}'):
            with self.subTest(assignment=assignment):
                fixture = source.replace('environment = self.environment()', assignment)
                finding, = self.findings(fixture)
                self.assertEqual(finding.access, check.Access.CONFIG)
                private = fixture.replace('self.config = Path("/etc")',
                                          'self.config = Path(self.enterContext(tempfile.TemporaryDirectory()))')
                self.assertEqual(self.findings(private), [])
                updated = private.replace('        with patch.dict',
                                          '        alias = environment\n'
                                          + '        alias["CONF_DIR"] = "/etc"\n'
                                          + '        with patch.dict')
                finding, = self.findings(updated)
                self.assertEqual(finding.access, check.Access.CONFIG)

    def test_temp_parent_probe_requires_private_candidates_and_a_reset_cache(self) -> None:
        source = """\
from pathlib import Path
import tempfile
from unittest.mock import patch
def test_temp():
    with tempfile.TemporaryDirectory() as root:
        missing = str(Path(root) / 'missing')
        with (patch.object(tempfile, 'tempdir', None),
              patch.object(tempfile, '_candidate_tempdir_list', return_value=[missing])):
            tempfile.gettempdir()
"""
        self.assertEqual(self.findings(source), [])
        for changed in (source.replace("[missing]", "[missing, '/tmp']"),
                        source.replace("'tempdir'", "'unrelated'"),
                        source.replace("'tempdir', None", "'tempdir', '/tmp'"),
                        source.replace("Path(root) / 'missing'", "Path(root).parent"),
                        source.replace("Path(root) / 'missing'", "Path(root).parents[0]"),
                        source.replace("Path(root) / 'missing'", "Path(root) / '..'"),
                        source.replace("Path(root) / 'missing'", "Path(root) / '/tmp'"),
                        source.replace("Path(root) / 'missing'", "Path(root).joinpath('/tmp')"),
                        source.replace("Path(root) / 'missing'", "Path(root).joinpath('child', '/tmp', 'folder')")):
            finding, = self.findings(changed)
            self.assertEqual(finding.access, check.Access.TEMPORARY)
        self.assertEqual(self.findings(source.replace("Path(root) / 'missing'", "(Path(root) / 'child').parent")), [])

    def test_repository_config_read_under_a_cast_context(self) -> None:
        source = """\
import os
from pathlib import Path
from typing import cast
from unittest import TestCase
from unittest.mock import patch
from scripts.lib import build_folders, conf
class Tests(TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "config"
        self.enterContext(cast(object, patch.dict(os.environ, {"CONF_DIR": str(root)})))
    def test_config(self):
        conf.read_or_repository("console")
        build_folders.copy_path("repo", "owner", 1).mkdir()
"""
        finding, = self.findings(source)
        self.assertEqual(finding.access, check.Access.BUILD_WRITE)
        self.assertEqual([finding.access for finding in self.findings(source.replace("parents[1]", "parents[2]"))],
                         [check.Access.CONFIG, check.Access.BUILD_WRITE])

    def test_fixture_context_entry_alias_installs_the_config(self) -> None:
        source = """\
from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch
from scripts.lib import conf
class Tests(TestCase):
    def test_config(self):
        with ExitStack() as stack:
            enter = self.enterContext if use_test_context else stack.enter_context
            configuration = Path(enter(tempfile.TemporaryDirectory()))
            enter(patch.dict(os.environ, {"CONF_DIR": str(configuration)}))
            conf.read("lint")
"""
        self.assertEqual(self.findings(source), [])
        finding, = self.findings(source.replace('str(configuration)', "'/etc'"))
        self.assertEqual(finding.access, check.Access.CONFIG)

    def test_placement_fixture_claim_uses_the_private_provider_path(self) -> None:
        source = """\
import os
from unittest.mock import patch
from scripts.build_queue.placement_test_support import PlacementFixture
from scripts.mac_test import mac_test
def test_claim():
    with PlacementFixture() as fixture:
        fixture.enter_context(patch.dict(os.environ, {"MAC_TEST_STATE_DIR": str(fixture.root / "provider")}))
        paths = mac_test.state_paths("mac")
        mac_test.command_claim(arguments, paths)
        mac_test.command_release(arguments, paths)
"""
        self.assertEqual(self.findings(source), [])
        self.assertEqual([finding.access for finding in self.findings(source.replace(
            'str(fixture.root / "provider")', '"/tmp"'))], [check.Access.TARGET_CLAIM] * 2)

    def test_seeded_quota_fixture_activates_its_private_config(self) -> None:
        source = """\
from scripts.whoami import quota_alert_test_support as support
from scripts.lib import conf
class Tests(support.SeededQuotaReminderFixture):
    def setUp(self):
        super().setUp()
    def test_quota(self):
        conf.read("accounts")
"""
        self.assertEqual(self.findings(source), [])
        finding, = self.findings(source.replace("super().setUp()", "pass"))
        self.assertEqual(finding.access, check.Access.CONFIG)

    def test_class_fixture_environment_retains_its_private_build_root(self) -> None:
        source = """\
import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch
from scripts.lib import build_folders
from scripts.lint.memory_test_support import config_environment, write_config_fixture
class Tests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture_base = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
    def setUp(self):
        self.root = self.fixture_base / "root"
        self.environment = self.fixture_environment()
    def fixture_environment(self):
        return {**config_environment(self.root / "settings"), "HOME": str(self.root / "home")}
    def test_build(self):
        config = Path(self.environment["CONF_DIR"])
        write_config_fixture(config / "build_folders.conf", f"roots.build={self.root / 'build'}\\n")
        with patch.dict(os.environ, self.environment, clear=True):
            copy = build_folders.copy_path("repo", "owner", 1)
        copy.parent.mkdir()
        copy.is_symlink()
"""
        self.assertEqual(self.findings(source), [])
        self.assertEqual([finding.access for finding in self.findings(source.replace(
            "{self.root / 'build'}", "/build"))], [check.Access.BUILD_WRITE, check.Access.HOME])

    def test_review_fixture_setup_proves_private_config_and_staff(self) -> None:
        source = """\
import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from scripts.lib import conf
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.production import staff
from scripts.review_links import test_review_submissions
class Tests(TestCase):
    def test_nested(self):
        case = set_up_fixture(self.addCleanup, test_review_submissions.ReviewSubmissionTests())
        self.enterContext(patch.dict(os.environ, {"STAFF_FILE": str(case.root / "staff.json")}))
        staff.local_snapshot()
        conf.path("machines").read_text()
    def test_direct_setup(self):
        case = test_review_submissions.ReviewSubmissionTests()
        case.setUp()
        conf.path("machines").read_text()
        Path(os.environ["HOME"]).iterdir()
"""
        self.assertEqual(self.findings(source), [])
        findings = self.findings(source.replace("test_review_submissions.ReviewSubmissionTests()", "OtherFixture()"))
        self.assertEqual([(finding.test, finding.access) for finding in findings], [
            ("test_nested", check.Access.STAFF),
            ("test_nested", check.Access.CONFIG),
            ("test_direct_setup", check.Access.CONFIG),
            ("test_direct_setup", check.Access.HOME),
        ])

    def test_path_home_patch_does_not_isolate_the_home_environment(self) -> None:
        source = """\
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
def test_home():
    with TemporaryDirectory() as root, patch.object(Path, "home", return_value=Path(root)):
        Path.home().iterdir()
        Path(os.environ["HOME"]).iterdir()
"""
        finding, = self.findings(source)
        self.assertEqual((finding.line, finding.access), (8, check.Access.HOME))
        isolated = source.replace('        Path(os.environ["HOME"]).iterdir()',
                                  '        with patch.dict(os.environ, {"HOME": root}):\n'
                                  + '            Path(os.environ["HOME"]).iterdir()')
        self.assertEqual(self.findings(isolated), [])

    def test_quota_fixture_inherits_private_staff_file(self) -> None:
        source = """\
from scripts.production import staff
from scripts.whoami import quota_alert_test_support as support
class Tests(support.CodexZeroEpisodeFixture):
    def test_staff(self):
        staff.local_snapshot()
"""
        self.assertEqual(self.findings(source), [])
        finding, = self.findings(source.replace("from scripts.whoami", "from scripts.unrelated"))
        self.assertEqual((finding.line, finding.access), (5, check.Access.STAFF))


if __name__ == "__main__":
    _ = unittest.main()
