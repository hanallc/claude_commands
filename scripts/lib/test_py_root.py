"""Check package roots through copied interpreter shims."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from textwrap import indent
import unittest
from typing import cast
from unittest import mock

from scripts.build_queue.admission_client import RESERVED_STEP_ENV
from scripts.build_queue.admission_test_support import caller_admission
from scripts.lib.build_copies_test_support import private_copy_config
from scripts.lib.git_test_support import commit_repository
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture


COPY_IMPORT_AUDIT = '''import json, os, sys
from pathlib import Path

def audit():
    root = Path(os.environ['EXPECTED_CHECKOUT']).resolve()
    paths = {}
    for name, module in list(sys.modules.items()):
        if name == 'scripts' or name.startswith('scripts.'):
            filename = getattr(module, '__file__', None)
            locations = [filename] if filename else list(getattr(module, '__path__', ()))
            paths[name] = locations
    print('IMPORTS=' + json.dumps(paths, sort_keys=True), flush=True)
    outside = {name: locations for name, locations in paths.items()
               if any(not Path(path).resolve().is_relative_to(root) for path in locations)}
    assert paths, 'No scripts modules were loaded'
    assert not outside, outside
'''
COPY_IMPORT_TEST = COPY_IMPORT_AUDIT + '''
import unittest
from scripts.build_targets import test_targets
from scripts.mac_test import test_cargo_manifest

class CopyImportsTests(unittest.TestCase):
    def test_imports(self):
        audit()

def load_tests(loader, tests, pattern):
    tests.addTests(loader.loadTestsFromModule(test_cargo_manifest))
    return tests
'''
COPY_TARGETED_RUN = COPY_IMPORT_AUDIT + '''
try:
    raise SystemExit(main())
finally:
    audit()
'''
COPY_DETACHED_RUN = '''import json, os, sys, time
from pathlib import Path
from unittest import mock
from scripts.agents import detached_runs, detached_wait_test_support as waiter_fixture

root = Path(os.environ['EXPECTED_CHECKOUT'])
record_path = root / 'detached.json'
# The supervisor saves the record itself, so the probe keeps a real record file.
_ = record_path.write_text(json.dumps(dict(
    run_id='detached', status='running', session_dir=str(root), worker='fixture-test',
    staff_id='fixture-staff', label='copy imports', command=[sys.executable, *sys.argv[1:]],
    log=str(root / 'detached.log'), started_at=time.time(), pid=os.getpid(),
    director_dir=str(root), done_message_file=str(root / 'done.md'))))
# Simulate a supervisor that inherited the root from an older launcher.
os.environ['PYTHONPATH'] = str(Path(__file__).parent)

with mock.patch.object(detached_runs, '_send_result'):
    status = waiter_fixture.run_and_finish(record_path)
record = json.loads(record_path.read_text())
print(Path(record['log']).read_text())
assert status == 0 and record['exit_code'] == 0, record
'''


class PythonRootTests(unittest.TestCase):
    def checkout(self, root: Path, value: str) -> Path:
        library = root / "scripts/lib"
        library.mkdir(parents=True)
        _ = shutil.copy2(Path(__file__).with_name("py"), library / "py")
        _ = shutil.copytree(Path(__file__).with_name("python_startup"), library / "python_startup",
                            ignore=shutil.ignore_patterns("__pycache__"))
        package = root / "scripts/example"
        package.mkdir()
        _ = (package / "value.py").write_text(f"VALUE = {value!r}\n")
        _ = (package / "entry.py").write_text(
            "import json, os\nfrom scripts.example.value import VALUE\n"
            + "print(json.dumps([VALUE, os.getcwd()]))\n")
        return library / "py"

    def run_shim(self, shim: Path, arguments: list[str], cwd: Path,
                 environment: dict[str, str], source: str = "") -> str:
        result = subprocess.run([str(shim), *arguments], cwd=cwd, env=environment,
                                input=source, capture_output=True, text=True,
                                timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_startup_hook_loads_without_writing_to_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shim = self.checkout(root / "selected", "selected")
            environment = {**os.environ, "CLAUDE_PYTHON": sys.executable,
                           "PYTHONPATH": "", "XDG_CACHE_HOME": str(root / "cache")}
            warnings = "-Wdefault::DeprecationWarning"
            probe = "import sys; assert callable(sys.modules['_devtools_python_startup'].checkout_root)"
            package_probe = (
                "import sys; sys.path.insert(0, sys.argv[1]); "
                + "from scripts.lib.python_startup import sitecustomize; "
                + "assert callable(sitecustomize.checkout_root)"
            )
            commands = (
                [str(shim), warnings, "-c", probe],
                [str(shim), "--isolated", warnings, "-c", probe],
                [sys.executable, "-I", warnings, "-c", package_probe, str(root / "selected")],
            )
            for command in commands:
                with self.subTest(command=command[:3]):
                    result = subprocess.run(command, cwd=root, env=environment, capture_output=True,
                                            text=True, timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")

    def test_old_revision_uses_its_own_scripts_with_the_new_shim(self) -> None:
        repository = Path(__file__).resolve().parents[2]
        shim = Path("scripts/lib/py")
        module = Path("scripts/build_targets/execution_transport.py")
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory).resolve() / "old-checkout"
            for relative in (shim, module):
                destination = checkout / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                _ = shutil.copy2(repository / relative, destination)
            self.assertTrue((checkout / shim).is_file())
            self.assertFalse((checkout / "scripts/lib/python_startup").exists())
            for package in ("scripts", "scripts/lib", "scripts/build_targets"):
                self.assertFalse((checkout / package / "__init__.py").exists(), package)
            output = self.run_shim(repository / shim, ["-c",
                "from scripts.build_targets import execution_transport; print(execution_transport.__file__)"],
                checkout, dict(os.environ))
            self.assertEqual(Path(output).resolve(), checkout / module)

    def test_separator_preserves_a_filename_that_starts_with_a_dash(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            shim = self.checkout(folder / "copy", "selected")
            _ = (folder / "-probe.py").write_text("import sys; print(repr(sys.argv))\n")
            for options in ([], ["-I"]):
                with self.subTest(options=options):
                    output = self.run_shim(shim, [*options, "--", "-probe.py", "payload"],
                                           folder, dict(os.environ))
                    self.assertEqual(output, "['-probe.py', 'payload']")

    def test_script_selects_its_checkout_from_each_working_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shim = self.checkout(root / "selected checkout", "selected")
            other = self.checkout(root / "other", "other")
            spaced = root / "working folder"
            spaced.mkdir()
            environment = {**os.environ, "PYTHONPATH": str(other.parents[2]),
                           "XDG_CACHE_HOME": str(root / "cache")}
            script = shim.parents[1] / "example/entry.py"
            for cwd in (Path("/"), Path("/tmp"), shim.parents[2], spaced):
                with self.subTest(cwd=cwd):
                    output = self.run_shim(other, ["-W", "ignore", str(script)], cwd, environment)
                    self.assertEqual(json.loads(output), ["selected", str(cwd)])

    def test_module_command_stdin_and_no_script_select_the_shim_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shim = self.checkout(root / "selected", "selected")
            other = self.checkout(root / "other", "other")
            environment = {**os.environ, "PYTHONPATH": str(other.parents[2]),
                           "XDG_CACHE_HOME": str(root / "cache")}
            source = "from scripts.example.value import VALUE; print(VALUE)"
            for arguments, stdin in ((["-m", "scripts.example.entry"], ""),
                                     (["-mscripts.example.entry"], ""),
                                     (["-c" + source], ""),
                                     (["-c", source], ""), (["-"], source), ([], source)):
                with self.subTest(arguments=arguments):
                    output = self.run_shim(shim, arguments, Path("/"), environment, stdin)
                    if arguments and arguments[0].startswith("-m"):
                        self.assertEqual(json.loads(output), ["selected", "/"])
                    else:
                        self.assertEqual(output, "selected")

    def test_bare_environment_loads_the_root_with_cold_and_cached_interpreters(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shim = self.checkout(root / "selected", "selected")
            home = root / "home"
            home.mkdir()
            environment = {"PATH": os.environ["PATH"], "HOME": str(home)}
            for attempt in range(2):
                with self.subTest(attempt=attempt):
                    output = self.run_shim(shim, [str(shim.parents[1] / "example/entry.py")],
                                           Path("/tmp"), environment)
                    self.assertEqual(json.loads(output), ["selected", "/tmp"])

    def test_private_cache_loads_the_root_before_and_after_interpreter_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shim = self.checkout(root / "selected", "selected")
            environment = {**os.environ, "XDG_CACHE_HOME": str(root / "cache")}
            _ = environment.pop("CLAUDE_PYTHON", None)
            for attempt in range(2):
                with self.subTest(attempt=attempt):
                    output = self.run_shim(
                        shim, ["-c", "from scripts.example.value import VALUE; print(VALUE)"],
                        Path("/"), environment)
                    self.assertEqual(output, "selected")

    def test_inherited_startup_hook_remains_after_the_selected_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shim = self.checkout(root / "selected", "selected")
            other = self.checkout(root / "other", "other")
            hook = root / "hook"
            hook.mkdir()
            _ = (hook / "sitecustomize.py").write_text("import os; os.environ['ROOT_HOOK'] = 'loaded'\n")
            for paths in (str(hook), os.pathsep.join((str(other.parent / "python_startup"), str(hook)))):
                with self.subTest(inherited=paths):
                    environment = {**os.environ, "PYTHONPATH": paths, "XDG_CACHE_HOME": str(root / "cache")}
                    output = self.run_shim(shim, ["-c", "import os; print(os.environ['ROOT_HOOK'])"],
                                           Path("/"), environment)
                    self.assertEqual(output, "loaded")

    def test_chained_hook_and_callback_do_not_import_typing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            shim = self.checkout(base / "selected", "selected")
            hook = base / "hook"
            hook.mkdir()
            _ = (hook / "sitecustomize.py").write_text(
                "from sitecustomize import after_startup\n"
                + "after_startup(lambda: print('callback ran'))\n",
                encoding="utf-8",
            )
            startup = shim.parent / "python_startup"
            result = subprocess.run(
                [sys.executable, "-c", "import sys; print('typing' in sys.modules)"],
                cwd=shim.parents[2],
                env={"PYTHONPATH": os.pathsep.join((str(startup), str(hook))), "PYTHONNOUSERSITE": "1"},
                capture_output=True,
                text=True,
                timeout=TEST_HANG_GUARD_SECS,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout.splitlines(), ["callback ran", "False"])

    def test_isolated_script_loads_the_root_without_inherited_paths_or_user_site(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shim = self.checkout(root / "selected", "selected")
            inherited = root / "inherited"
            inherited.mkdir()
            _ = (inherited / "foreign.py").write_text("raise RuntimeError('inherited path loaded')\n")
            script = shim.parents[1] / "example/isolated.py"
            _ = script.write_text(
                "import importlib.util, json, sys\nfrom scripts.example.value import VALUE\n"
                + "print(json.dumps([VALUE, importlib.util.find_spec('foreign'), sys.flags.no_user_site]))\n")
            environment = {**os.environ, "PYTHONPATH": str(inherited), "XDG_CACHE_HOME": str(root / "cache")}
            output = self.run_shim(shim, ["--isolated", str(script)], Path("/"), environment)
            self.assertEqual(json.loads(output), ["selected", None, 1])

    def isolated_hook_globals(self, shim: Path, root: Path) -> dict[str, str]:
        """Run an isolated script and return the hook globals that the hook body saw, as repr strings."""
        script = shim.parents[1] / "example/hook_globals.py"
        _ = script.write_text(
            "import json, sys\nhook = sys.modules['_devtools_python_startup']\n"
            + "names = ('__name__', '__file__', '__cached__', '__loader__', '__package__', '__spec__', 'MARK')\n"
            + "values = {name: repr(hook.__dict__.get(name, 'missing')) for name in names}\n"
            + "values['temporary entry'] = repr('_shim_python_startup' in sys.modules)\n"
            + "print(json.dumps(values))\n")
        environment = {**os.environ, "XDG_CACHE_HOME": str(root / "cache")}
        output = self.run_shim(shim, ["--isolated", str(script)], Path("/"), environment)
        return cast(dict[str, str], json.loads(output))

    def test_isolated_hook_without_bytecode_gets_the_run_path_globals_and_writes_none(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shim = self.checkout(root / "selected", "selected")
            startup = shim.with_name("python_startup")
            values = self.isolated_hook_globals(shim, root)
            self.assertEqual(values, {
                "__name__": repr("_shim_python_startup"), "__file__": repr(str(startup / "sitecustomize.py")),
                "__cached__": "None", "__loader__": "None", "__package__": repr(""), "__spec__": "None",
                "MARK": repr("missing"), "temporary entry": "False"})
            self.assertFalse((startup / "__pycache__").exists())

    def test_isolated_hook_runs_a_changed_source_and_not_its_old_bytecode(self) -> None:
        import compileall
        import py_compile

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shim = self.checkout(root / "selected", "selected")
            hook = shim.with_name("python_startup") / "sitecustomize.py"
            # As in a gate: the bytecode checks the hash of its source.
            self.assertTrue(compileall.compile_file(hook, quiet=2,
                                                    invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH))
            self.assertEqual(self.isolated_hook_globals(shim, root)["MARK"], repr("missing"))
            stamp = hook.stat()
            _ = hook.write_text(hook.read_text() + "MARK = 'changed source'\n")
            os.utime(hook, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.assertEqual(self.isolated_hook_globals(shim, root)["MARK"], repr("changed source"))

    def test_startup_hook_sees_native_arguments_and_children_inherit_no_checkout_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            shim = self.checkout(base / "copy", "selected")
            hook = base / "hook"
            hook.mkdir()
            records = base / "startup.jsonl"
            _ = (hook / "sitecustomize.py").write_text(
                "import json, os, sys\n"
                + "with open(os.environ['STARTUP_RECORDS'], 'a') as output:\n"
                + "    output.write(json.dumps(sys.argv) + '\\n')\n")
            entry = shim.parents[1] / "example/child.py"
            _ = entry.write_text(
                "import os, subprocess, sys\n"
                + "subprocess.run([sys.executable, '-c', \"import os; print(os.environ['PYTHONPATH'])\"], check=True)\n")
            environment = {**os.environ, "PYTHONPATH": os.pathsep.join((str(shim.parents[2]), str(hook))),
                           "STARTUP_RECORDS": str(records), "XDG_CACHE_HOME": str(base / "cache")}
            output = self.run_shim(shim, [str(entry), "payload"], shim.parents[2], environment)
            self.assertEqual(output.split(os.pathsep), [str(shim.with_name("python_startup")), str(hook)])
            self.assertEqual([json.loads(line) for line in records.read_text().splitlines()],
                             [[str(entry), "payload"], ["-c"]])

    def test_all_startup_hooks_select_only_the_child_checkout(self) -> None:
        repository = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            parent, child = base / "A", base / "B"
            for checkout in (parent, child):
                _ = shutil.copytree(repository / "scripts", checkout / "scripts",
                                    ignore=shutil.ignore_patterns("__pycache__"))
                _ = shutil.copytree(repository / "config", checkout / "config")
            probe = "import json, scripts; print(json.dumps(list(scripts.__path__)))"
            _ = (child / "scripts/startup_probe.py").write_text(probe + "\n")
            repeat = (
                "import subprocess, sys, unittest; "
                "from scripts.message.repeat_guard_test_support import install_guard_test_budget; "
                "install_guard_test_budget(); "
                "subprocess.run([sys.argv[1] + '/scripts/lib/py', '-c', sys.argv[2]], cwd=sys.argv[1], check=True); "
                "unittest.doModuleCleanups()"
            )
            cargo = (
                "import subprocess, sys\n"
                "from scripts.lib.cargo_output_test_support import fake_cargo_output_roots\n"
                "with fake_cargo_output_roots(children=True):\n"
                "    subprocess.run([sys.executable, '-c', sys.argv[1]], cwd=sys.argv[2], check=True)\n"
            )
            cargo_probe = (
                "import gc; gc.collect()\n"
                + "from unittest.mock import Mock\n"
                + "from scripts.lib import cargo_output\n"
                + "assert isinstance(cargo_output.read_cargo_output_roots, Mock), 'Cargo hook released its mock'\n"
                + probe
            )
            environment = {**os.environ, "PYTHONPATH": "", "XDG_CACHE_HOME": str(base / "cache"),
                           "CONF_DIR": str(child / "config")}
            coverage = str(parent / "scripts/test_times/coverage_child")
            cases = (
                ("coverage command", ["-c", probe], coverage),
                ("coverage module", ["-m", "scripts.startup_probe"], coverage),
                ("repeat budget", ["-c", repeat, str(child), probe], ""),
                ("Cargo output", ["-c", cargo, cargo_probe, str(child)], ""),
            )
            for label, arguments, pythonpath in cases:
                with self.subTest(hook=label):
                    result = subprocess.run(
                        [str(parent / "scripts/lib/py"), *arguments],
                        cwd=child if label.startswith("coverage") else parent,
                        env={**environment, "PYTHONPATH": pythonpath}, capture_output=True,
                        text=True, timeout=TEST_HANG_GUARD_SECS,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(result.stderr, "")
                    self.assertEqual(json.loads(result.stdout), [str(child / "scripts")])

    def test_marked_startup_stops_before_writing_if_the_proof_import_fails(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shim = self.checkout(base / "selected", "selected")
        proof = shim.parent / "python_startup/runtime_test_proof.py"
        source = proof.read_text()
        _ = proof.write_text("raise RuntimeError('proof import failed')\n")
        target = base / "message"
        _ = target.write_text("original")
        result = subprocess.run([str(shim), "-c", "open('message', 'w').close()"], cwd=base,
                                env=dict(os.environ, DEVTOOLS_TEST_MESSAGE_GUARD="1", DEVTOOLS_TEST_MESSAGE_ROOT=str(target)),
                                capture_output=True, text=True)
        self.assertIn("proof import failed", result.stderr)
        self.assertEqual(target.read_text(), "original")
        self.assertNotEqual(result.returncode, 0)

        _ = proof.write_text(source + "\ndel GATE_PARENT_SOURCE_FD\n")
        result = subprocess.run([str(shim), "-c", "open('message', 'w').close()"], cwd=base,
                                env=dict(os.environ, DEVTOOLS_TEST_MESSAGE_GUARD="1", DEVTOOLS_TEST_MESSAGE_ROOT=str(target)),
                                capture_output=True, text=True)
        self.assertIn("GATE_PARENT_SOURCE_FD", result.stderr)
        self.assertEqual(target.read_text(), "original")
        self.assertNotEqual(result.returncode, 0)

    def test_failed_startup_hook_is_not_retained(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            shim = self.checkout(base / "selected", "selected")
            hook = base / "hook"
            hook.mkdir()
            _ = (hook / "sitecustomize.py").write_text("raise RuntimeError('failed startup hook')\n")
            environment = {"PATH": os.environ["PATH"], "HOME": str(base), "CLAUDE_PYTHON": sys.executable,
                           "PYTHONPATH": str(hook), "XDG_CACHE_HOME": str(base / "cache")}
            inherited = {**os.environ, "PYTHONPATH": str(hook), "XDG_CACHE_HOME": str(base / "cache")}
            for child in (environment, inherited):
                with self.subTest(marked=child.get("DEVTOOLS_TEST_MESSAGE_GUARD")):
                    result = subprocess.run(
                        [str(shim), "-c", "import sys; print(len(sys.modules['_devtools_checkout'].__dict__.get('startup_hooks', [])))"],
                        cwd=base, env=child, capture_output=True, text=True,
                        timeout=TEST_HANG_GUARD_SECS,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("RuntimeError: failed startup hook", result.stderr)
                    self.assertEqual(result.stdout.strip(), "0")

            startup = shim.parent / "python_startup/sitecustomize.py"
            with startup.open("a") as source:
                _ = source.write("\ndef start_process(arguments):\n    raise RuntimeError('checkout failed')\n")
            result = subprocess.run([str(shim), "--isolated", "-c", "open('executed', 'w').close()"],
                                    cwd=base, env=environment, capture_output=True, text=True,
                                    timeout=TEST_HANG_GUARD_SECS)
            self.assertIn("checkout failed", result.stderr)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((base / "executed").exists())

    def test_copy_imports_stay_in_the_copy(self) -> None:
        repository = Path(__file__).resolve().parents[2]
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        selected, other = base / "copy", base / "other"
        module = "build_targets/test_copy_imports.py"
        for checkout in (selected, other):
            # The copy keeps the bytecode, so each child loads a module and does not compile it. A checked-hash .pyc
            # stays valid because the source bytes are the same; a time-based .pyc stays valid because copytree keeps the times.
            # Python names each loaded module by its path in the copy, so the audit still sees only the copy.
            _ = shutil.copytree(repository / "scripts", checkout / "scripts")
            _ = (checkout / "scripts" / module).write_text(COPY_IMPORT_TEST)
        gate = selected / "scripts/production/gate.py"
        source = gate.read_text()
        entry = 'if __name__ == "__main__":\n'
        self.assertTrue(source.endswith(entry + "    raise SystemExit(main())\n"))
        _ = gate.write_text(source[:source.rindex(entry)] + entry + indent(COPY_TARGETED_RUN, "    "))
        detached = other / "detached_probe.py"
        _ = detached.write_text(COPY_DETACHED_RUN)
        queue = base / "queue"
        private = private_copy_config(queue, configuration=queue)
        _ = write_config_fixture(queue / "build_targets.conf", "targets=natedev\nlanes.natedev.claude_commands=1\n")
        environment = {
            **os.environ, **private.environment, "BUILDLOG_DIR": str(queue / "log"),
            "PYTHONPATH": os.pathsep.join((str(other), str(other), str(selected))),
            "EXPECTED_CHECKOUT": str(selected), "DETACHED_RUN_SLICE": "",
            "HOME": str(queue), "XDG_STATE_HOME": str(queue / "state"),
            "GATE_STATE_DIR": str(base / "gate-state"), "GATE_PASSED_DIR": str(base / "gate-passes"),
            "XDG_CACHE_HOME": str(base / "cache"), "BUILDLOG_SCOPE": "0", "TMPDIR": str(base),
        }
        for key in (RESERVED_STEP_ENV, "BUILDLOG_PLACEMENT_FILE", "BUILDLOG_PLACEMENT_EPISODE",
                    "BUILDLOG_PLACEMENT_SIDECAR", "GATE_PARENT_PID", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            _ = environment.pop(key, None)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment, clear=True)))
        _ = caller_admission(self, queue, environment)
        for command in (["init", "-q"], ["remote", "add", "origin", str(base / "claude.git")]):
            _ = subprocess.run(["git", *command], cwd=selected, env=environment, check=True,
                               capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        _ = (selected / ".gitignore").write_text("__pycache__/\n")
        _ = commit_repository(selected, "Add the import audit fixture", ".gitignore", f"scripts/{module}",
                              env=environment)
        # The other copy has regular packages, which import before any namespace portion.
        # A namespace copy caught no startup break that this copy misses.
        for package in ('build_targets', 'mac_test'):
            _ = (other / "scripts" / package / "__init__.py").write_text("")
        for through_gate in (False, True):
            for child in ("shim", "plain"):
                with self.subTest(through_gate=through_gate, child=child):
                    shim = str(selected / "scripts/lib/py")
                    interpreter = shim if child == "shim" else sys.executable
                    arguments = ["-m", "unittest", "scripts.build_targets.test_copy_imports"]
                    if through_gate:
                        arguments = [str(selected / "scripts/copies/copies.py"), "gate-step", "--repo", str(selected),
                                     "--", interpreter, str(gate), "--affected", "--repo", str(selected),
                                     "--module", module]
                    launch = (["-c", "import os, sys; os.execv(sys.argv[1], sys.argv[1:])",
                               shim, *arguments] if child == "shim" else
                              ["-c", "import os, sys; os.execv(sys.executable, [sys.executable, *sys.argv[1:]])",
                               *arguments])
                    result = subprocess.run(
                        [str(other / "scripts/lib/py"), *launch], cwd=selected,
                        env=environment, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("IMPORTS=", result.stdout)
        with self.subTest(child="detached"):
            result = subprocess.run(
                [str(other / "scripts/lib/py"), str(detached),
                 "-m", "unittest", "scripts.build_targets.test_copy_imports"], cwd=selected,
                env=environment, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
            )
            self.assertIn("IMPORTS=", result.stdout)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
