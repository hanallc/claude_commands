"""Cargo routing checks use a temporary PATH, hold state, user bus and queue place."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import unittest
from typing import override
from unittest import mock

from scripts.lib import build_folder_lock, build_folders, test_hang_guard
from scripts.lib.build_copies_test_support import record_legacy_worktree
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.lib.py_floor_test_support import seed_interpreter_cache
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.socket_test_support import shared_socket_directory
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.worktree import worktree_records, worktrees

from scripts.build_hold import cargo_folder
from scripts.build_hold.override_guard import require_checkout

require_checkout(Path(__file__))


SCRIPTS = Path(__file__).resolve().parent
CARGO_STUB = """import fcntl, json, os, sys
from pathlib import Path
if 'EXPECTED_MOLD_JOBS' in os.environ:
    assert os.environ.get('MOLD_JOBS', 'absent') == os.environ['EXPECTED_MOLD_JOBS'], os.environ.get('MOLD_JOBS')
if lock := os.environ.get('CHECK_CARGO_OUTPUT_LOCK'):
    with open(lock, 'rb') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise SystemExit('Cargo started without the output lock')
Path(os.environ['CARGO_LOG']).write_text(json.dumps({
    'argv': sys.argv[1:], 'cwd': os.getcwd(),
    'env': os.environ['CARGO_TEST_VALUE'], 'stdin': sys.stdin.read(),
}))
print('cargo stdout')
print('cargo stderr', file=sys.stderr)
sys.exit(int(os.environ.get('CARGO_EXIT', '0')))
"""
SCOPE_STUB = """import json, os, sys
from pathlib import Path
Path(os.environ['SCOPE_LOG']).write_text(json.dumps(sys.argv[1:]))
command = sys.argv[sys.argv.index('--') + 1:]
os.execv(command[0], command)
"""
SYSTEMCTL_STUB = """import os, sys
from pathlib import Path
with Path(os.environ['SYSTEMCTL_LOG']).open('a') as log:
    _ = log.write(' '.join(sys.argv[1:]) + '\\n')
if 'show' in sys.argv:
    print(os.environ['SCCACHE_STATE'].replace(',', '\\n'))
"""
QUEUE_STUB = """import json, os, sys
from pathlib import Path
Path(os.environ['QUEUE_LOG']).write_text(json.dumps(sys.argv[1:]))
command = sys.argv[sys.argv.index('--') + 1:]
os.execv(command[0], command)
"""
PYTHON_STUB = """import os, sys
from pathlib import Path
Path(os.environ['PYTHON_LOG']).write_text('started')
os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
"""
HOLD_STUB = """import os, sys
from pathlib import Path
Path(os.environ['HOLD_LOG']).write_text('checked')
status = int(os.environ.get('HOLD_EXIT', '0'))
if status == 0:
    print('natedev builds are held by another session')
elif status == 2:
    print('hold state cannot be read', file=sys.stderr)
sys.exit(status)
"""
FOLDER_STUB = """import os, sys
from pathlib import Path
with Path(os.environ['FOLDER_LOG']).open('a') as stream:
    stream.write('checked\\n')
status = int(os.environ.get('FOLDER_EXIT', '0'))
if not status and sys.argv[1:2] == ['--exec-checked']:
    route, program, *arguments = sys.argv[2:]
    if route == 'queue':
        queue = Path(__file__).parent.parent / 'build_queue/queue_place.py'
        os.execv(sys.executable, [sys.executable, str(queue), '--', program, *arguments])
    os.execv(program, [program, *arguments])
sys.exit(status)
"""


class CargoWrapperTest(unittest.TestCase):
    root: Path = Path()
    wrapper: Path = Path()
    installer: Path = Path()
    front: Path = Path()
    real_bin: Path = Path()
    tools: Path = Path()
    home: Path = Path()
    cwd: Path = Path()
    hold: Path = Path()
    runtime: Path = Path()
    real_cargo: Path = Path()
    cgroup: Path = Path()
    cargo_log: Path = Path()
    scope_log: Path = Path()
    hold_log: Path = Path()
    python_log: Path = Path()
    queue_log: Path = Path()
    folder_log: Path = Path()
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(shared_socket_directory()))
        self.wrapper = self.root / "scripts" / "build_hold" / "cargo"
        self.wrapper.parent.mkdir(parents=True)
        _ = shutil.copy2(SCRIPTS / "cargo", self.wrapper)
        library = self.wrapper.parent.parent / "lib"
        library.mkdir()
        for name in ("py", "conf.sh", "conf_record.sh"):
            _ = shutil.copy2(SCRIPTS.parent / "lib" / name, library / name)
        self.installer = self.wrapper.with_name("install_cargo_wrapper.sh")
        _ = shutil.copy2(SCRIPTS / self.installer.name, self.installer)
        _ = self.wrapper.with_name("hold_applies.py").write_text(HOLD_STUB)
        _ = self.wrapper.with_name("cargo_folder.py").write_text(FOLDER_STUB)
        queue = self.wrapper.parent.parent / "build_queue"
        queue.mkdir()
        _ = (queue / "queue_place.py").write_text(QUEUE_STUB)
        self.front = self.root / "front"
        self.real_bin = self.root / "real"
        self.tools = self.root / "tools"
        self.home = self.root / "home"
        self.cwd = self.root / "working directory"
        self.hold = self.root / "hold"
        self.runtime = self.root / "run"
        for directory in (
            self.front, self.real_bin, self.tools, self.home,
            self.cwd, self.hold, self.runtime,
        ):
            directory.mkdir()
        (self.front / "cargo").symlink_to(self.wrapper)
        self.real_cargo = self.real_bin / "cargo"
        self.write_program(self.real_cargo, CARGO_STUB)
        self.write_program(self.tools / "systemd-run", SCOPE_STUB)
        self.write_program(self.tools / "python3", PYTHON_STUB)
        bash = shutil.which("bash")
        readlink = shutil.which("readlink")
        assert bash is not None and readlink is not None
        (self.tools / "bash").symlink_to(bash)
        (self.tools / "readlink").symlink_to(readlink)
        seed_interpreter_cache(self.root / "cache", self.tools / "python3")
        self.cgroup = self.root / "cgroup"
        _ = self.cgroup.write_text("0::/user.slice/app.slice/session.scope\n")
        bus = self.enterContext(socket.socket(socket.AF_UNIX))
        bus.bind(str(self.runtime / "bus"))
        self.cargo_log = self.root / "cargo.json"
        self.scope_log = self.root / "scope.json"
        self.hold_log = self.root / "hold.log"
        self.python_log = self.root / "python.log"
        self.queue_log = self.root / "queue.json"
        self.folder_log = self.root / "folder.log"
        self.env = {
            "HOME": str(self.home),
            "PATH": os.pathsep.join(map(str, (self.front, self.real_bin, self.tools))),
            "OSTYPE": "linux-gnu",
            "XDG_RUNTIME_DIR": str(self.runtime),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "BUILD_HOLD_DIR": str(self.hold),
            "BUILD_HOLD_RELEASE_DIR": str(self.root / "release"),
            "CARGO_WRAPPER_CGROUP_FILE": str(self.cgroup),
            "CARGO_LOG": str(self.cargo_log),
            "SCOPE_LOG": str(self.scope_log),
            "HOLD_LOG": str(self.hold_log),
            "PYTHON_LOG": str(self.python_log),
            "QUEUE_LOG": str(self.queue_log),
            "FOLDER_LOG": str(self.folder_log),
            "CARGO_TEST_VALUE": "spaces and $variables ${HOME} $$",
        }

    @staticmethod
    def write_program(path: Path, source: str) -> None:
        _ = path.write_text(f"#!{sys.executable}\n{source}")
        path.chmod(0o755)

    def invoke(self, *args: str) -> subprocess.CompletedProcess[str]:
        for log in (self.cargo_log, self.scope_log, self.hold_log, self.python_log, self.queue_log, self.folder_log):
            log.unlink(missing_ok=True)
        return subprocess.run(
            [str(self.front / "cargo"), *args], env=self.env, cwd=self.cwd,
            input="cargo input\n", capture_output=True, text=True, timeout=test_hang_guard.TEST_HANG_GUARD_SECS,
            check=False,
        )

    def assert_cargo(self, args: list[str]) -> None:
        self.assertEqual(self.cargo_log.read_text(), json.dumps({
            "argv": args, "cwd": str(self.cwd),
            "env": self.env["CARGO_TEST_VALUE"], "stdin": "cargo input\n",
        }))

    def assert_queue(self, args: list[str]) -> None:
        self.assertEqual(self.queue_log.read_text(), json.dumps(["--", str(self.real_cargo), *args]))
        self.assertTrue(self.python_log.exists())
        self.assertFalse(self.scope_log.exists())

    def test_detached_worktree_build_uses_recorded_output(self) -> None:
        build = self.root / "build"
        checkout = self.root / "detached"
        output = build / "proof/unit/legacy"
        with (mock.patch.dict(os.environ, {"WORKTREES_STATE_DIR": str(self.root / "assignments")}),
              mock.patch.object(build_folders, "build_root", return_value=build)):
            record = record_legacy_worktree(self.root, checkout, output)
            worktree_records.git(checkout, "checkout", "--detach", record.base).check_returncode()
            self.assertEqual(cargo_folder.assigned_output(checkout), cargo_folder.LinkedOutput(output))
            other = build / "other/unit/legacy"
            worktrees.write_record(replace(
                record, layout=worktree_records.RecordedWorktreeOutput("unit", "legacy", other),
            ))
            self.assertRaisesRegex(ValueError, "recorded output", cargo_folder.assigned_output, checkout)

    def test_recorded_output_refuses_another_worktrees_git_directory(self) -> None:
        build = self.root / "build"
        checkout = self.root / "first"
        other = self.root / "second"
        output = build / "proof/unit/legacy"
        with (mock.patch.dict(os.environ, {"WORKTREES_STATE_DIR": str(self.root / "assignments")}),
              mock.patch.object(build_folders, "build_root", return_value=build)):
            record = record_legacy_worktree(self.root, checkout, output)
            repo = Path(record.repo)
            worktree_records.git(repo, "worktree", "add", "--detach", str(other), record.base).check_returncode()
            self.assertEqual(cargo_folder.assigned_output(checkout), cargo_folder.LinkedOutput(output))
            _ = (checkout / ".git").write_bytes((other / ".git").read_bytes())
            listed = worktree_records.git(repo, "worktree", "list", "--porcelain").stdout
            self.assertIn(f"worktree {checkout}\n", listed)
            self.assertIn(f"worktree {other}\n", listed)
            self.assertRaisesRegex(ValueError, "back-pointer names a different checkout",
                                   cargo_folder.assigned_output, checkout)

    def test_cargo_retries_when_the_output_parent_moves_after_lock_open(self) -> None:
        parent = self.root / "output-root" / "unit"
        parent.mkdir(parents=True)
        output = parent / "target"
        former = parent.with_name("former-unit")
        workspace = cargo_folder.CargoWorkspace(self.cwd, str(self.home), self.cwd, self.cwd)
        open_lock = build_folder_lock.open_lock
        module = cargo_folder.__name__

        def move_parent(path: Path, directory: int, *, create: bool) -> int:
            descriptor = open_lock(path, directory, create=create)
            if path == output and not former.exists():
                _ = parent.rename(former)
            return descriptor

        with (ExitStack() as locks,
              mock.patch.dict(os.environ, config_environment(self.root / "publication-config")),
              mock.patch.object(build_folders, "build_root", return_value=parent.parent),
              mock.patch.object(build_folder_lock, "open_lock", side_effect=move_parent),
              mock.patch(f"{module}._workspace", return_value=workspace),
              mock.patch.object(cargo_folder, "assigned_output", return_value=cargo_folder.LinkedOutput(output)),
              mock.patch(f"{module}._check_paths"), mock.patch(f"{module}._stamp_assignment"),
              mock.patch("scripts.worktree.worktrees.git_exclude.ensure_excluded")):
            checked = cargo_folder.check_step(["check"], self.cwd, locks, self.env, enforce=True)
            self.assertIsInstance(checked, cargo_folder.CheckedOutputLock)
            assert isinstance(checked, cargo_folder.CheckedOutputLock)
            self.assertTrue(former.is_dir())
            self.assertTrue(os.path.samestat(os.fstat(checked.descriptor), output.with_suffix(".lock").stat()))
            self.assertEqual(build_folders.build_folder_state(output), "held")

    def test_non_building_commands_start_with_no_python_and_no_queue_request(self) -> None:
        _ = (self.hold / "holder").write_text("held")
        for args in (
            [], ["metadata"], ["tree"], ["--version"], ["--help"],
            ["custom-command"], ["+nightly", "metadata"],
            ["--config", "test", "metadata"], ["--color", "build", "tree"],
            ["nextest", "--version"], ["clippy", "-V"], ["mend", "--build-info"],
            ["build", "--help"], ["test", "-h"], ["install", "--help"],
            ["+nightly", "--color", "auto", "nextest", "--version"],
        ):
            with self.subTest(args=args):
                done = self.invoke(*args)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assert_cargo(args)
                self.assertFalse(self.scope_log.exists())
                self.assertFalse(self.hold_log.exists())
                self.assertFalse(self.python_log.exists())
                self.assertFalse(self.queue_log.exists())

    def test_fmt_uses_the_nightly_toolchain_unless_the_caller_selects_one(self) -> None:
        manifest = str(self.cwd / "Cargo.toml")
        for args, toolchain, started in (
            (["fmt"], None, ["+nightly", "fmt"]),
            (["fmt", "--all", "--check"], None, ["+nightly", "fmt", "--all", "--check"]),
            (["--manifest-path", manifest, "fmt"], None, ["+nightly", "--manifest-path", manifest, "fmt"]),
            (["+stable", "fmt"], None, ["+stable", "fmt"]),
            (["+nightly", "fmt"], None, ["+nightly", "fmt"]),
            (["fmt"], "stable", ["fmt"]),
        ):
            with self.subTest(args=args, toolchain=toolchain):
                _ = self.env.pop("RUSTUP_TOOLCHAIN", None)
                if toolchain is not None:
                    self.env["RUSTUP_TOOLCHAIN"] = toolchain
                done = self.invoke(*args)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "cargo stdout\n", "cargo stderr\n"))
                self.assert_cargo(started)
                self.assertFalse(self.python_log.exists())
                self.assertFalse(self.queue_log.exists())

    def test_worktrees_give_sccache_the_same_cargo_variables(self) -> None:
        shared = self.wrapper.with_name("shared_keys")
        _ = shutil.copytree(SCRIPTS / shared.name, shared)
        self.write_program(self.real_cargo, """import os, sys
wrapper = os.environ.get('RUSTC_WRAPPER', 'none')
if not wrapper.endswith('/shared_keys/sccache'):
    sys.exit(print('wrapper', wrapper))
os.execv(wrapper, [wrapper, 'rustc', '--crate-name', 'a b'])
""")
        self.write_program(self.tools / "sccache", """import os, sys
print(sys.argv[1:], sorted((name, value) for name, value in os.environ.items()
                           if name.startswith('CARGO_') and name not in ('CARGO_LOG', 'CARGO_WRAPPER_CGROUP_FILE')))
""")
        config = self.home / ".cargo/config.toml"
        config.parent.mkdir()
        _ = config.write_text('# rustc-wrapper = "other"\n[build]\nrustc-wrapper = "sccache"\n')
        plain = self.env.copy()
        expected = f"{['rustc', '--crate-name', 'a b']} {[('CARGO_PKG_NAME', 'a'), ('CARGO_TEST_VALUE', plain['CARGO_TEST_VALUE'])]}\n"
        for scope in ("app.slice/session.scope", "builds.slice/run-42.scope"):
            _ = self.cgroup.write_text(f"0::/user.slice/{scope}\n")
            for folder in ("one", "two"):
                with self.subTest(scope=scope, folder=folder):
                    self.env = plain | {
                        "CARGO_PKG_NAME": "a", **dict.fromkeys((
                            "CARGO_TARGET_DIR", "CARGO_BUILD_TARGET_DIR", "CARGO_BUILD_BUILD_DIR",
                            "CARGO_TERM_PROGRESS_WHEN", "CARGO_TERM_PROGRESS_WIDTH", "CARGO_FOLDER_CHECKED",
                            "CARGO_OUTPUT_LOCK_FD", "CARGO_BERTH_SESSION_ID", "CARGO_BERTH_RUN", "CARGO_BERTH_BYPASS",
                        ), folder)}
                    done = self.invoke("build")
                    self.assertEqual((done.returncode, done.stdout), (0, expected), done.stderr)
        nearer = self.cwd / ".cargo/config.toml"
        nearer.parent.mkdir()
        for name, chosen, text, args, wrapper in (
            ("an empty wrapper of the caller", {"RUSTC_WRAPPER": ""}, "", (), ""),
            ("a build wrapper of the caller", {"CARGO_BUILD_RUSTC_WRAPPER": "x"}, "", (), "none"),
            ("a config word", {}, "", ("--config", "build.rustc-wrapper='x'"), "none"),
            ("a nearer config", {}, 'rustc-wrapper = "x"\n', (), "none"),
            ("a nearer dotted key", {}, 'build.rustc-wrapper = ""\n', (), "none"),
            ("a nearer inline table", {}, 'build = { jobs = 1, rustc-wrapper = "x" }\n', (), "none"),
        ):
            with self.subTest(name=name):
                _ = nearer.write_text(text)
                self.env = plain | chosen
                done = self.invoke("build", *args)
                self.assertEqual((done.returncode, done.stdout), (0, f"wrapper {wrapper}\n"), done.stderr)
        with self.subTest(name="no sccache on PATH"):
            (self.tools / "sccache").unlink()
            self.write_program(self.tools / "rustc", "import sys\nprint('plain', sys.argv[1:])\n")
            nearer.unlink()
            self.env = plain.copy()
            done = self.invoke("build")
            self.assertEqual((done.returncode, done.stdout), (0, "plain ['--crate-name', 'a b']\n"), done.stderr)

    def test_worktrees_give_sccache_the_same_generated_files_folder(self) -> None:
        copies = self.runtime / "sccache-out-dirs"
        log = self.root / "out_dirs"
        crate = self.home / ".cargo/registry/src/index/demo-1.0.0"
        source = crate / "src/lib.rs"
        source.parent.mkdir(parents=True)
        includes = 'include!(concat!(env!("OUT_DIR"), "/made.rs"));\n'
        # The crate name selects what the compile does. A write into the copy fails.
        self.write_program(self.tools / "sccache", """import os, signal, sys, time
from pathlib import Path
folder, name, seen = os.environ['OUT_DIR'], os.environ['CARGO_PKG_NAME'], Path(os.environ['OUT_DIR_LOG'])
with seen.open('a') as log:
    _ = log.write(folder + '\\n')
if name == 'waits':
    signal.pause()
while name == 'pair' and len(seen.read_text().splitlines()) < 2:
    time.sleep(0.01)
if name == 'writes':
    (Path(folder) / 'new').touch()
made = Path(folder, 'made.rs')
target = Path(sys.argv[sys.argv.index('--out-dir') + 1])
_ = (target / 'demo-1a.d').write_text(f'{target}/demo-1a.d: {made}\\n{made.read_text()}# env-dep:OUT_DIR={folder}\\n')
print('warning', file=sys.stderr)
""")
        notes = self.root / "notes"
        self.write_program(self.tools / "logger", f"import sys\nopen({str(notes)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n")

        def start(worktree: str, name: str = "demo", kind: str = "lib", manifest: Path = crate) -> ManagedProcess[str]:
            target = self.root / worktree / "deps"
            target.mkdir(parents=True, exist_ok=True)
            return launch(
                [str(SCRIPTS / "shared_keys/sccache"), "rustc", "--crate-name", "demo", str(source), "--crate-type", kind,
                 "-C", "extra-filename=-1a", "--out-dir", str(target)],
                env=self.env | {
                    "PATH": f"{self.tools}{os.pathsep}{os.environ['PATH']}", "OUT_DIR": str(self.root / worktree / "build/demo/out"),
                    "OUT_DIR_LOG": str(log), "CARGO_MANIFEST_DIR": str(manifest), "CARGO_PKG_NAME": name,
                }, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )

        def finish(worktree: str, compiler: ManagedProcess[str]) -> None:
            with compiler:
                _, error = compiler.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
            self.assertEqual((compiler.returncode, error), (0, "warning\n"))
            out_dir, target = self.root / worktree / "build/demo/out", self.root / worktree / "deps"
            made = out_dir / "made.rs"
            self.assertEqual((target / "demo-1a.d").read_text(),
                             f"{target}/demo-1a.d: {made}\n{made.read_text()}# env-dep:OUT_DIR={out_dir}\n")

        def compile_crate(worktree: str, name: str = "demo", kind: str = "lib", manifest: Path = crate) -> list[str]:
            log.unlink(missing_ok=True)
            finish(worktree, start(worktree, name, kind, manifest))
            return log.read_text().splitlines()

        for worktree, text in (("one", "a"), ("two", "a"), ("other", "b")):
            out_dir = self.root / worktree / "build/demo/out"
            out_dir.mkdir(parents=True)
            _ = (out_dir / "made.rs").write_text(f"// {text}\n")
        own = str(self.root / "one/build/demo/out")
        _ = source.write_text(includes)
        shared, = compile_crate("one")
        self.assertEqual(Path(shared).parent, copies)
        self.assertEqual(compile_crate("two"), [shared])
        self.assertNotIn(shared, compile_crate("other"))
        self.assertEqual(list(copies.iterdir()), [])
        with self.subTest(name="two compiles at the same time"):
            log.unlink()
            pair = [(worktree, start(worktree, "pair")) for worktree in ("one", "two")]
            for worktree, compiler in pair:
                finish(worktree, compiler)
            self.assertEqual(log.read_text().splitlines(), [shared, shared])
            self.assertEqual(list(copies.iterdir()), [])
        with self.subTest(name="Ctrl-C starts no second compile"):
            log.unlink()
            with start("one", "waits") as compiler:
                while not (log.exists() and log.read_text().endswith("\n")):
                    self.assertIsNone(compiler.poll())
                    time.sleep(0.01)
                compiler.send_group_signal(signal.SIGINT)
                _ = compiler.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
            self.assertEqual((compiler.returncode, log.read_text().splitlines()), (-signal.SIGINT, [shared]))
            self.assertEqual(list(copies.iterdir()), [])
        self.assertFalse(notes.exists())
        with self.subTest(name="a copy stays while a compile holds it"):
            for path in (Path(shared), copies / "new.stopped"):
                path.mkdir()
                _ = (path / "made.rs").write_text("// a\n")
            holder = os.open(shared, os.O_RDONLY)
            try:
                fcntl.flock(holder, fcntl.LOCK_SH)
                self.assertEqual(compile_crate("two"), [shared])
                self.assertEqual(list(copies.iterdir()), [Path(shared)])
            finally:
                os.close(holder)
            _ = compile_crate("other")
            self.assertEqual(list(copies.iterdir()), [])
        with self.subTest(name="a new copy at the path of a removed copy stays"):
            left, new = copies / "left", copies / "left/new"
            left.mkdir()
            flock = shutil.which("flock")
            assert flock is not None
            # The path gets the new copy after the cleanup opened the old one and before it has the lock.
            self.write_program(self.tools / "flock", f"""import os, sys
if os.readlink('/proc/self/fd/' + sys.argv[2]) == {str(left)!r} and not os.path.exists({str(new)!r}):
    os.rmdir({str(left)!r})
    os.makedirs({str(new)!r})
os.execv({flock!r}, sys.argv)
""")
            try:
                _ = compile_crate("other")
                self.assertTrue(new.is_dir())
            finally:
                (self.tools / "flock").unlink()
            _ = compile_crate("other")
            self.assertEqual(list(copies.iterdir()), [])
        with self.subTest(name="a crate that writes into the folder"):
            self.assertEqual(compile_crate("one", name="writes"), [shared, own])
            self.assertEqual(notes.read_text(), "-t sccache-out-dirs -- demo: copy compile failed\n")
        with self.subTest(name="a proc macro"):
            self.assertEqual(compile_crate("one", kind="proc-macro"), [own])
        with self.subTest(name="a crate of the workspace"):
            self.assertEqual(compile_crate("one", manifest=self.cwd), [own])
        with self.subTest(name="a library that keeps the path"):
            _ = source.write_text(includes + 'pub const PLACE: &str = env!("OUT_DIR");\n')
            self.assertEqual(compile_crate("one"), [own])
        self.assertEqual(list(copies.iterdir()), [])

    def test_a_build_links_with_no_run_path_into_the_worktree(self) -> None:
        self.write_program(self.real_cargo, "import os\nprint(os.environ.get('NIX_LDFLAGS', 'absent').split())\n")
        for given, expected in (
            (None, ["absent"]), ("-L/a -rpath /nix/store/x/lib", ["-L/a", "-rpath", "/nix/store/x/lib"]),
            ("-rpath /tree/one/outputs/out/lib  -L/a -rpath /tree/one/outputs/out/lib", ["-L/a"]),
        ):
            with self.subTest(given=given):
                _ = self.env.pop("NIX_LDFLAGS", None)
                if given is not None:
                    self.env["NIX_LDFLAGS"] = given
                done = self.invoke("build")
                self.assertEqual((done.returncode, done.stdout), (0, f"{expected}\n"), done.stderr)

    def test_a_build_starts_sccache_service_when_it_is_loaded_and_not_active(self) -> None:
        self.write_program(self.tools / "systemctl", SYSTEMCTL_STUB)
        log = self.root / "systemctl.log"
        self.env["SYSTEMCTL_LOG"] = str(log)
        self.env["FOLDER_EXIT"] = "1"
        show = "--user show --property=LoadState,ActiveState --value sccache.service"
        for state, calls in (("loaded,inactive", [show, "--user start sccache.service"]), ("loaded,failed", [show, "--user start sccache.service"]),
                             ("loaded,active", [show]), ("not-found,inactive", [show])):
            with self.subTest(state=state):
                log.unlink(missing_ok=True)
                self.env["SCCACHE_STATE"] = state
                _ = self.invoke("check")
                self.assertEqual(log.read_text().splitlines(), calls)
        log.unlink(missing_ok=True)
        _ = self.invoke("metadata")
        self.assertFalse(log.exists())

    def test_only_a_build_in_a_fifo_pool_links_one_program_at_a_time(self) -> None:
        fifo = f"-j --jobserver-auth=fifo:{self.root}/pool"
        base = dict(self.env)
        for route in ("scope", "queue", "direct"):
            group = "builds.slice" if route == "scope" else "app.slice"
            _ = self.cgroup.write_text(f"0::/user.slice/{group}/run.scope\n")
            for flags, inherited, expected in (
                (fifo, "", "1"), (fifo, "4", "1"), ("--jobserver-auth=3,4", "", "absent"),
                ("", "", "absent"), ("", "4", "4"),
            ):
                with self.subTest(route=route, flags=flags, inherited=inherited):
                    self.env = {**base, "EXPECTED_MOLD_JOBS": expected}
                    if route == "direct":
                        self.env["XDG_RUNTIME_DIR"] = str(self.root / "no-bus")
                    if flags:
                        self.env["CARGO_MAKEFLAGS"] = flags
                    if inherited:
                        self.env["MOLD_JOBS"] = inherited
                    done = self.invoke("nextest", "run", "--workspace")
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertEqual(self.queue_log.exists(), route == "queue")
                    self.assertEqual(self.folder_log.exists(), route != "scope")

    def test_building_commands_request_a_queue_place(self) -> None:
        calls = [[command, "--", "$HOME", "${HOME}", "$$", "two words", ""] for command in (
            "build", "b", "check", "c", "clippy", "test", "t", "nextest",
            "run", "r", "bench", "doc", "d", "rustc", "rustdoc", "fix",
            "install", "miri", "mend",
        )]
        calls.extend((
            ["install", "--version", "1.0", "x"], ["nextest", "run", "--", "--help"],
            ["clippy", "--build-info"], ["mend", "--", "--build-info"],
        ))
        for args in calls:
            with self.subTest(args=args):
                done = self.invoke(*args)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assert_cargo(args)
                self.assert_queue(args)
                self.assertFalse(self.hold_log.exists())
                self.assertEqual(done.stdout, "cargo stdout\n")
                self.assertEqual(done.stderr, "cargo stderr\n")

    def test_full_clean_runs_the_folder_helper_before_cargo(self) -> None:
        _ = self.cgroup.write_text("0::/user.slice/builds.slice/run-42.scope\n")
        self.env["CARGO_FOLDER_CHECKED"] = "1"
        args = ["clean"]
        for status in ("0", "1", "3"):
            with self.subTest(status=status):
                self.env["FOLDER_EXIT"] = status
                done = self.invoke(*args)
                self.assertEqual(done.returncode, 1 if status == "1" else 0, done.stderr)
                self.assertTrue(self.folder_log.exists())
                self.assertFalse(self.queue_log.exists())
                if status == "3":
                    self.assert_cargo(args)
                else:
                    self.assertFalse(self.cargo_log.exists())

    def test_narrowed_clean_goes_directly_to_cargo(self) -> None:
        self.env["FOLDER_EXIT"] = "1"
        for options in (["-Z", "unstable-options"], ["--manifest-path", "Cargo.toml"], ["-p", "crate"], ["-pcrate"], ["--package=crate"], ["--doc"], ["--release"],
                        ["--profile", "dev"], ["--target=aarch64-unknown-linux-gnu"],
                        ["--target-dir", "somewhere"], ["--dry-run"], ["--help"]):
            with self.subTest(options=options):
                args = ["clean", *options]
                done = self.invoke(*args)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertFalse(self.folder_log.exists())
                self.assertFalse(self.queue_log.exists())
                self.assert_cargo(args)

    def seed_fast_path_tools(self) -> None:
        for name in ("uname", "flock", "stat", "touch", "mkdir"):
            executable = shutil.which(name)
            if executable is None:
                self.skipTest(f"{name} is unavailable")
            (self.tools / name).symlink_to(executable)

    def seed_fast_path_checkout(self) -> tuple[Path, Path]:
        self.seed_fast_path_tools()
        workspace = self.root / "workspace"
        build = self.root / "build"
        self.cwd = workspace / "origin/demo/director"
        self.cwd.mkdir(parents=True)
        common_git = self.root / "checkout.git"
        git_dir = common_git / "worktrees/director"
        git_dir.mkdir(parents=True)
        _ = (self.cwd / ".git").write_text(f"gitdir: {git_dir}\n")
        _ = (git_dir / "commondir").write_text("../..\n")
        git_config = common_git / "config"
        _ = git_config.write_text("[remote \"origin\"]\nurl = /repos/origin.git\n")
        _ = (self.cwd / "Cargo.toml").write_text("[workspace]\nmembers = []\n")
        output = build / "origin/demo/director"
        output.mkdir(parents=True)
        output.with_suffix(".lock").touch()
        (self.cwd / "target").symlink_to(output, target_is_directory=True)
        config = self.root / "fixture-config"
        host = socket.gethostname().partition(".")[0]
        _ = write_config_fixture(config / "build_folders.conf",
                                 f"roots.workspace={workspace}\nroots.build.{host}={build}\n")
        self.env["CONF_DIR"] = str(config)
        return output, git_config

    def test_fast_path_keeps_the_output_lock_through_cargo_exec(self) -> None:
        output, git_config = self.seed_fast_path_checkout()
        manifest = self.cwd / "Cargo.toml"
        usual_manifest = manifest.read_text()
        stamp = output / build_folders.COPY_USE_STAMP
        self.env["FOLDER_EXIT"] = "1"
        workspace = self.cwd.parents[2]
        for evidence in (None, "", f"{workspace}/other\n", f"{self.cwd}\nextra\n",
                         f"{self.cwd}\0\n", f"{self.cwd}\n\0", str(self.cwd)):
            with self.subTest(evidence=evidence):
                if evidence is not None:
                    _ = stamp.write_text(evidence)
                result = self.invoke("build")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertTrue(self.folder_log.is_file())
                self.assertFalse(self.cargo_log.exists())
        _ = stamp.write_text(f"{self.cwd}\n")
        before = stamp.stat()
        os.utime(git_config, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
        result = self.invoke("build")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(self.folder_log.is_file())
        self.assertFalse(self.cargo_log.exists())
        os.utime(git_config, ns=(before.st_atime_ns, before.st_mtime_ns - 1_000_000_000))
        for setting in ('package = { workspace = "../.." }\n', 'package."workspace" = "../.."\n'):
            with self.subTest(setting=setting):
                _ = manifest.write_text(setting)
                result = self.invoke("build")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertTrue(self.folder_log.is_file())
                self.assertFalse(self.cargo_log.exists())
        _ = manifest.write_text(usual_manifest)
        self.env["CHECK_CARGO_OUTPUT_LOCK"] = str(output.with_suffix(".lock"))
        for runtime in (self.runtime, self.root / "no-bus"):
            self.env["XDG_RUNTIME_DIR"] = str(runtime)
            result = self.invoke("build")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(self.folder_log.exists())
            self.assertTrue((output / ".lint-sweep-used").is_file())
            self.assert_cargo(["build"])

    def test_build_scope_refreshes_the_stamp_and_keeps_the_output_lock(self) -> None:
        output, git_config = self.seed_fast_path_checkout()
        stamp = output / build_folders.COPY_USE_STAMP
        self.env.update({"CHECK_CARGO_OUTPUT_LOCK": str(output.with_suffix(".lock")),
                         "CARGO_TARGET_DIR": str(output), "CARGO_BUILD_BUILD_DIR": str(output)})
        _ = self.cgroup.write_text("0::/user.slice/builds.slice/run-42.scope\n")
        proof = f"{self.cwd}\n"
        # A Git config that is newer than the stamp makes the proof old. The build is a use, but it proves nothing.
        for assignment, config_time, kept in ((proof, 1, proof), ("", 1, ""), (proof, 2, "")):
            with self.subTest(assignment=assignment, config_time=config_time):
                _ = stamp.write_text(assignment)
                for path in (self.cwd / ".git", git_config.parent / "worktrees/director/commondir", stamp):
                    os.utime(path, (1, 1))
                os.utime(git_config, (config_time, config_time))

                result = self.invoke("build")

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_cargo(["build"])
                self.assertFalse(self.python_log.exists())
                self.assertFalse(self.queue_log.exists())
                self.assertGreater(stamp.stat().st_mtime, 2)
                self.assertEqual(stamp.read_text(), kept)

    def test_a_proof_that_another_call_empties_during_the_check_counts_only_as_a_use(self) -> None:
        checkout = self.root / "checkout"
        config = checkout / ".git/config"
        config.parent.mkdir(parents=True)
        config.touch()
        stamp = self.root / "stamp"
        # Another call, in a build scope, looks at the same stamp just before the Git config check of this call.
        script = shell_functions(SCRIPTS / "cargo", "cargo_git_config_current", "cargo_stamp_accepted") + r'''
eval "real_$(declare -f cargo_git_config_current)"
cargo_git_config_current() {
    (( other_call )) || ( other_call=1 in_build_scope=1; cargo_stamp_accepted "$@" ) || exit 9
    real_cargo_git_config_current "$@"
}
other_call=0 in_build_scope=$3
cargo_stamp_accepted "$1" "$2"
'''
        proof = f"{checkout}\n"
        # Without proof, a call outside a scope needs the folder check. A call in a scope keeps its folder lock.
        for name, config_time, scoped, status, kept in (("current proof", 1, 0, 0, proof), ("old proof", 3, 0, 1, ""),
                                                        ("old proof in a scope", 3, 1, 0, "")):
            with self.subTest(name=name):
                _ = stamp.write_text(proof)
                os.utime(stamp, (2, 2))
                os.utime(config, (config_time, config_time))
                result = subprocess.run(["bash", "-c", script, "stamp-test", checkout, stamp, str(scoped)],
                                        capture_output=True, text=True, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                self.assertEqual((result.returncode, stamp.read_text()), (status, kept), result.stderr)

    def test_build_scope_makes_a_missing_stamp_only_for_the_assigned_output(self) -> None:
        output, _ = self.seed_fast_path_checkout()
        other = output.with_name("other")
        other.mkdir()
        other.with_suffix(".lock").touch()
        target = self.cwd / "target"
        _ = self.cgroup.write_text("0::/user.slice/builds.slice/run-42.scope\n")
        # The assigned output comes last: its stamp stays.
        for case, link, selected, source, stamped in (
                ("target link to another output", other, None, None, False),
                ("another CARGO_TARGET_DIR", output, other, None, False),
                ("output is a source checkout", output, None, output, False),
                ("output in a source checkout", output, None, output.parent, False),
                ("assigned output", output, None, None, True)):
            with self.subTest(case=case):
                if source is not None:
                    (source / ".git").mkdir()
                target.unlink()
                target.symlink_to(link, target_is_directory=True)
                _ = self.env.pop("CARGO_TARGET_DIR", None)
                if selected is not None:
                    self.env["CARGO_TARGET_DIR"] = str(selected)

                result = self.invoke("build")

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_cargo(["build"])
                self.assertFalse(self.python_log.exists())
                self.assertFalse(self.queue_log.exists())
                self.assertFalse((other / build_folders.COPY_USE_STAMP).exists())
                self.assertEqual((output / build_folders.COPY_USE_STAMP).exists(), stamped)
                if source is not None:
                    (source / ".git").rmdir()
        self.assertEqual((output / build_folders.COPY_USE_STAMP).read_text(), "")

    def test_build_scope_makes_the_missing_assigned_output_again(self) -> None:
        """A removal takes the folder and its lock file. A call of rust-analyzer then makes them again."""
        output, _ = self.seed_fast_path_checkout()
        lock, target = output.with_suffix(".lock"), self.cwd / "target"
        other = output.with_name("other")
        # The user Cargo config and the manifest option make the fast path miss, as on the live machine.
        cargo_config = self.home / ".cargo/config.toml"
        cargo_config.parent.mkdir()
        _ = cargo_config.write_text("[build]\n")
        arguments = ["check", "--manifest-path", str(self.cwd / "Cargo.toml")]
        scoped = "0::/user.slice/builds.slice/run-42.scope\n"
        output.rmdir()
        lock.unlink()
        for case, scope, link, selected, made in (
                ("outside a build scope", "0::/user.slice/app.slice/session.scope\n", output, None, False),
                ("target link to another output", scoped, other, None, False),
                ("another CARGO_TARGET_DIR", scoped, output, other, False),
                ("a link in place of the folder", scoped, output, None, False),
                ("output in a source checkout", scoped, output, None, False),
                ("a removal holds the lock", scoped, output, None, False),
                ("no unit folder", scoped, output, None, False),
                ("lock file present", scoped, output, None, True),
                ("lock file missing", scoped, output, None, True)):
            with self.subTest(case=case), ExitStack() as cleanup:
                _ = self.cgroup.write_text(scope)
                target.unlink()
                target.symlink_to(link, target_is_directory=True)
                _ = self.env.pop("CARGO_TARGET_DIR", None)
                if selected is not None:
                    self.env["CARGO_TARGET_DIR"] = str(selected)
                if case == "a link in place of the folder":
                    output.symlink_to(other, target_is_directory=True)
                    _ = cleanup.callback(output.unlink)
                if case == "output in a source checkout":
                    (output.parent / ".git").mkdir()
                    _ = cleanup.callback((output.parent / ".git").rmdir)
                if case == "no unit folder":
                    moved = output.parent.rename(output.parent.with_name("moved"))
                    _ = cleanup.callback(moved.rename, output.parent)
                if case in ("a removal holds the lock", "lock file present"):
                    lock.touch(mode=0o600)
                    _ = cleanup.callback(lock.unlink)
                if case == "a removal holds the lock":
                    fcntl.flock(cleanup.enter_context(lock.open("rb")), fcntl.LOCK_EX)

                result = self.invoke(*arguments)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_cargo(arguments)
                self.assertEqual(output.is_dir(), made)
                self.assertFalse(other.exists())
                self.assertFalse(other.with_suffix(".lock").exists())
                if scope == scoped:
                    self.assertEqual(result.stderr, "cargo stderr\n")
                    self.assertFalse(self.python_log.exists())
                    self.assertFalse(self.queue_log.exists())
                if made:
                    self.assertEqual((output / build_folders.COPY_USE_STAMP).read_text(), "")
                    self.assertEqual(lock.stat().st_mode & 0o777, 0o600)
                    self.assertIn(lock.read_text(), ("", "build-folder-lock\n"))
                    shutil.rmtree(output)

    def test_build_scope_refreshes_the_stamp_with_a_home_cargo_config(self) -> None:
        """On a machine with a user Cargo config, a call in a build scope still records its use of the output."""
        output, git_config = self.seed_fast_path_checkout()
        stamp, lock = output / build_folders.COPY_USE_STAMP, output.with_suffix(".lock")
        cargo_config = self.home / ".cargo/config.toml"
        cargo_config.parent.mkdir()
        _ = cargo_config.write_text("[build]\n")
        _ = self.cgroup.write_text("0::/user.slice/builds.slice/run-42.scope\n")
        arguments = ["check", "--manifest-path", str(self.cwd / "Cargo.toml")]
        other = str(output.with_name("other"))
        proof = f"{self.cwd}\n"
        for case, before, config_time, variable, after in (
                ("old empty mark", "", 1, None, ""), ("current proof", proof, 1, None, proof),
                ("outdated proof", proof, 3, None, ""), ("missing mark", None, 1, None, ""),
                ("missing lock file", "", 1, None, ""),
                ("another CARGO_TARGET_DIR", proof, 3, "CARGO_TARGET_DIR", proof),
                ("another CARGO_BUILD_TARGET_DIR", proof, 3, "CARGO_BUILD_TARGET_DIR", proof),
                ("a removal holds the lock", proof, 3, None, ""),
                ("a removal holds the lock of a current proof", proof, 1, None, proof),
                ("a removal holds the lock of a missing mark", None, 1, None, None),
                ("a removal holds the lock of a linked mark", "", 1, None, ""),
                ("lock file with no write permission", "", 1, None, ""),
                ("proof of another checkout", f"{other}\n", 1, None, "")):
            with self.subTest(case=case), ExitStack() as cleanup:
                for name in ("CARGO_TARGET_DIR", "CARGO_BUILD_TARGET_DIR"):
                    _ = self.env.pop(name, None)
                if variable is not None:
                    self.env[variable] = other
                stamp.unlink(missing_ok=True)
                if before is not None:
                    _ = stamp.write_text(before)
                    os.utime(stamp, (2, 2))
                for path in (self.cwd / ".git", git_config.parent / "worktrees/director/commondir"):
                    os.utime(path, (1, 1))
                os.utime(git_config, (config_time, config_time))
                refreshed = variable is None and case not in (
                    "a removal holds the lock of a missing mark", "a removal holds the lock of a linked mark",
                    "lock file with no write permission")
                _ = self.env.pop("CHECK_CARGO_OUTPUT_LOCK", None)
                if refreshed:
                    self.env["CHECK_CARGO_OUTPUT_LOCK"] = str(lock)
                if case == "missing lock file":
                    lock.unlink()
                if case.startswith("a removal holds the lock"):
                    fcntl.flock(cleanup.enter_context(lock.open("rb")), fcntl.LOCK_EX)
                if case == "a removal holds the lock of a linked mark":
                    stamp.symlink_to(stamp.replace(output / "old-mark"))
                if case == "lock file with no write permission":
                    lock.chmod(0o400)
                    _ = cleanup.callback(lock.chmod, 0o600)

                result = self.invoke(*arguments)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "cargo stderr\n")
                self.assert_cargo(arguments)
                self.assertFalse(self.python_log.exists())
                self.assertFalse(self.queue_log.exists())
                if after is None:
                    self.assertEqual(list(output.iterdir()), [])
                    continue
                self.assertEqual(stamp.read_text(), after)
                self.assertEqual(stamp.stat().st_mtime > 3, refreshed)
                (output / "old-mark").unlink(missing_ok=True)

    def test_fast_path_finds_the_claude_commands_build_folder(self) -> None:
        self.seed_fast_path_tools()
        self.cwd = self.home / ".claude"
        git = self.cwd / ".git"
        git.mkdir(parents=True)
        (git / "config").touch()
        _ = (self.cwd / "Cargo.toml").write_text("[workspace]\nmembers = []\n")
        build = self.root / "build"
        output = build / "commands-fixture/main"
        output.mkdir(parents=True)
        lock = output.with_suffix(".lock")
        lock.touch()
        _ = (output / ".lint-sweep-used").write_text(f"{self.cwd}\n")
        (self.cwd / "target").symlink_to(output, target_is_directory=True)
        config = self.root / "fixture-config"
        config.mkdir()
        read_log = self.root / "config-reads"
        self.env.update({"CONF_DIR": str(config), "XDG_RUNTIME_DIR": str(self.root / "no-bus"),
                         "FOLDER_EXIT": "1", "CHECK_CARGO_OUTPUT_LOCK": str(lock),
                         "CONF_READ_LOG": str(read_log)})
        host = socket.gethostname().partition(".")[0]
        live = config / "build_folders.conf"
        _ = write_config_fixture(live, f"roots.workspace={self.root}\nroots.build.{host}={build}\n"
                                 + "repo_word.claude_commands=commands-fixture\n")
        for source in ("fixture", "repository"):
            with self.subTest(source=source):
                if source == "repository":
                    fallback = self.root / "config" / live.name
                    fallback.parent.mkdir()
                    _ = live.rename(fallback)
                read_log.unlink(missing_ok=True)
                result = self.invoke("build")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(self.folder_log.exists())
                self.assert_cargo(["build"])
                self.assertIn("build_folders", read_log.read_text().splitlines())

    def test_clean_with_toolchain_or_global_option_goes_to_cargo(self) -> None:
        self.env["FOLDER_EXIT"] = "1"
        for args in (["+missing", "clean"], ["-Zinvalid", "clean"], ["-C", ".", "clean"]):
            with self.subTest(args=args):
                result = self.invoke(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(self.folder_log.exists())
                self.assert_cargo(args)

    def test_toolchain_and_options_before_subcommand(self) -> None:
        for args in (
            ["+nightly", "build"], ["-C", "dir", "test"],
            ["--config", "build", "--color", "auto", "check"],
            ["-Z", "unstable-options", "--manifest-path", "Cargo.toml", "clippy"],
            ["--config=build", "-Cdir", "-Zunstable-options", "test"],
            ["--target-dir", "metadata", "--profile", "dev", "build"],
        ):
            with self.subTest(args=args):
                done = self.invoke(*args)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assert_cargo(args)
                self.assert_queue(args)

    def test_existing_build_scope_skips_hold_and_queue(self) -> None:
        _ = (self.hold / "holder").write_text("held")
        detached_step = "/user.slice/builds.slice/builds-detached.slice/builds-detached-7.slice/run-42.scope"
        base = dict(self.env)
        for cgroup, variables in (
            ("/user.slice/builds.slice/run-42.scope", {}),
            (detached_step, {"BUILDLOG_STEP_SCOPE": f"/sys/fs/cgroup{detached_step}"}),
        ):
            with self.subTest(cgroup=cgroup):
                _ = self.cgroup.write_text(f"0::{cgroup}\n")
                self.env = {**base, **variables}
                done = self.invoke("test")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assert_cargo(["test"])
                self.assertFalse(self.scope_log.exists())
                self.assertFalse(self.hold_log.exists())
                self.assertFalse(self.python_log.exists())
                self.assertFalse(self.queue_log.exists())
                self.assertFalse(self.folder_log.exists())

    def invoke_as(self, parent: str, *command: str) -> subprocess.CompletedProcess[str]:
        """Run a command below a shell whose process name is the parent, as a Claude or Codex tool call is."""
        shell = self.tools / parent
        if not shell.exists():
            shell.symlink_to(self.tools / "bash")
        for log in (self.cargo_log, self.scope_log, self.hold_log, self.python_log, self.queue_log, self.folder_log):
            log.unlink(missing_ok=True)
        return subprocess.run(
            [str(shell), "-c", '"$@"; exit $?', parent, *command], env=self.env, cwd=self.cwd,
            input="cargo input\n", capture_output=True, text=True, timeout=test_hang_guard.TEST_HANG_GUARD_SECS,
            check=False,
        )

    def agent_script(self, relative: str, source: str) -> Path:
        script = self.root / "scripts" / relative
        script.parent.mkdir(parents=True, exist_ok=True)
        _ = script.write_text(source)
        return script

    def test_an_agent_build_command_is_refused_with_its_verify_command(self) -> None:
        # Old code: cargo line 268 sent each of these calls to queue_place.py, a job only natedev could take.
        # d7e660b40 passed the last three variable sets; this check reads no variable.
        _ = (self.hold / "holder").write_text("held")
        _ = self.cgroup.write_text("0::/user.slice/app-agents.slice/session.scope\n")
        base = dict(self.env)
        verify = "~/.claude/scripts/direct/verify.sh"
        for parent, variables in (
            ("claude", {}), ("codex", {}),
            ("claude", {"BUILD_QUEUE_LOCAL_REASON": "a reason set by hand"}),
            ("codex", {"OSTYPE": "darwin"}),
            ("claude", {"CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": ""}),
        ):
            for args, command in (
                (["clippy", "-p", "hana", "--all-targets"], f"{verify} lint hana"),
                (["check"], f"{verify} check"),
                (["+nightly", "c", "--package=hana_core"], f"{verify} check hana_core"),
                (["test", "-phana", "--features", "x", "saved_layout"], f"{verify} test hana --filter saved_layout"),
                (["nextest", "run", "--package", "hana", "-E", "kind(lib)", "drag"], f"{verify} test hana --filter drag"),
                (["t", "--", "--nocapture"], f"{verify} test"),
                (["build", "-p", "hana", "--release"], f"{verify} build hana"),
                (["doc", "-p", "hana"], f"{verify} doc hana"),
                (["fix", "-p", "hana"], f"{verify} lint hana"),
            ):
                with self.subTest(parent=parent, variables=variables, args=args):
                    self.env = {**base, **variables}
                    done = self.invoke_as(parent, str(self.front / "cargo"), *args)
                    self.assertEqual(done.returncode, 2, done.stderr)
                    self.assertEqual(done.stderr.splitlines()[-1], f"Run: {command}")
                    for log in (self.cargo_log, self.queue_log, self.python_log, self.hold_log, self.folder_log):
                        self.assertFalse(log.exists(), log)

    def test_only_this_checkouts_agent_scripts_pass_an_agent_build_command(self) -> None:
        # d7e660b40 passed any caller that set BUILD_QUEUE_LOCAL_REASON; old main code line 268 queued every caller.
        _ = self.cgroup.write_text("0::/user.slice/app-agents.slice/session.scope\n")
        source = "#!/usr/bin/env bash\ncargo check -p hana\n"
        relatives = ("production/smoke_launch.sh", "release/update_workspace_deps.sh",
                     "new_rust_project/rust_generate.sh", "validate_and_push/validate_ci.sh")
        for relative in relatives:
            script = self.agent_script(relative, source)
            with self.subTest(script=relative):
                done = self.invoke_as("claude", "bash", str(script))
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assert_queue(["check", "-p", "hana"])
        script = self.root / "scripts" / relatives[1]
        other = self.root / "elsewhere" / "scripts" / relatives[1]
        other.parent.mkdir(parents=True)
        _ = other.write_text(source)
        with self.subTest(script="an equal copy at another path"):
            done = self.invoke_as("codex", "bash", str(other))
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assert_queue(["check", "-p", "hana"])
        _ = other.write_text(source.replace("\n", "\n# A changed line.\n", 1))
        startup = self.root / "startup.sh"
        _ = startup.write_text(":\n")
        refused: tuple[tuple[str, list[str], dict[str, str]], ...] = (
            ("a changed copy", ["bash", str(other)], {}),
            ("a command string", ["bash", "-c", "cargo check -p hana", str(script)], {}),
            ("a startup file", ["bash", str(script)], {"BASH_ENV": str(startup)}),
            ("a script name in a variable", [str(self.front / "cargo"), "check", "-p", "hana"],
             {"BUILD_QUEUE_LOCAL_REASON": "the release dependency check waits on crates.io"}),
        )
        base = dict(self.env)
        for name, command, variables in refused:
            with self.subTest(refused=name):
                self.env = {**base, **variables}
                done = self.invoke_as("claude", *command)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertEqual(done.stderr.splitlines()[-1], "Run: ~/.claude/scripts/direct/verify.sh check hana")
                self.assertFalse(self.queue_log.exists())
                self.assertFalse(self.cargo_log.exists())

    def test_an_agent_keeps_the_queue_route_for_non_verify_commands(self) -> None:
        # Old code had no agent check. The new check must not refuse these calls.
        _ = self.cgroup.write_text("0::/user.slice/app-agents.slice/session.scope\n")
        for args in (["run", "--example", "box"], ["install", "crate"], ["mend"], ["bench"]):
            with self.subTest(args=args):
                done = self.invoke_as("claude", str(self.front / "cargo"), *args)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assert_cargo(args)
                self.assert_queue(args)
        done = self.invoke_as("codex", str(self.front / "cargo"), "metadata")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_cargo(["metadata"])
        self.assertFalse(self.queue_log.exists())

    def test_a_build_command_outside_an_agent_keeps_its_route(self) -> None:
        # A verify step, a hand_made program or an editor runs cargo in a build scope; old code line 93 starts it.
        _ = self.cgroup.write_text("0::/user.slice/builds.slice/run-42.scope\n")
        done = self.invoke_as("claude", str(self.front / "cargo"), "clippy", "-p", "hana")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_cargo(["clippy", "-p", "hana"])
        self.assertFalse(self.queue_log.exists())
        # A shell in the agents slice with no Claude or Codex process above it is not an agent.
        _ = self.cgroup.write_text("0::/user.slice/app-agents.slice/session.scope\n")
        done = self.invoke_as("zsh", str(self.front / "cargo"), "build")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_cargo(["build"])
        self.assert_queue(["build"])

    def test_layout_refusal_stops_before_queue_admission(self) -> None:
        self.env["FOLDER_EXIT"] = "1"
        result = self.invoke("test")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.folder_log.read_text(), "checked\n")
        self.assertFalse(self.queue_log.exists())
        self.assertFalse(self.cargo_log.exists())

    def test_install_and_nested_cargo_skip_the_folder_check(self) -> None:
        self.env["FOLDER_EXIT"] = "1"
        self.assertEqual(self.invoke("install", "crate").returncode, 0)
        self.assertFalse(self.folder_log.exists())
        self.env["CARGO_FOLDER_CHECKED"] = "1"
        self.assertEqual(self.invoke("test").returncode, 0)
        self.assertFalse(self.folder_log.exists())

    def test_the_folder_step_rule_of_cargo_folder_matches_the_wrapper(self) -> None:
        calls = [[word] for word in sorted(cargo_folder.wrapper_words("build_subcommands"))]
        calls.extend((
            [], ["metadata"], ["clean", "-p", "x"], ["--version"], ["+nightly", "build"], ["--color", "build", "tree"],
            ["--config", "x", "-Zy", "check"], ["-C", "dir", "test"], ["install", "--version", "1.0", "x"],
            ["build", "--help"], ["test", "-h"], ["clippy", "-V"], ["nextest", "--version"],
            ["clippy", "--build-info"], ["mend", "--build-info"], ["mend", "--", "--build-info"],
            ["nextest", "run", "--", "--help"],
        ))
        cases: list[tuple[list[str], dict[str, str]]] = [(args, {}) for args in calls]
        # The value of the own scope starts cargo at once; a value from another scope is stale.
        own_scope = "/sys/fs/cgroup" + self.cgroup.read_text().strip().removeprefix("0::")
        cases.extend((["build"], variables) for variables in (
            {"CARGO_FOLDER_CHECKED": "1"}, {"CARGO_FOLDER_CHECKED": "0"}, {"BUILDLOG_STEP_SCOPE": "/step.scope"},
            {"BUILDLOG_STEP_SCOPE": own_scope}, {"BUILDLOG_STEP_SCOPE": ""}))
        base = dict(self.env)
        for args, variables in cases:
            with self.subTest(args=args, variables=variables):
                self.env = {**base, **variables}
                done = self.invoke(*args)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(self.folder_log.exists(), cargo_folder.folder_step_due(args, self.env))

    def test_the_wrapper_sets_each_word_list_only_on_the_line_that_cargo_folder_reads(self) -> None:
        wrapper = SCRIPTS / "cargo"
        lines = wrapper.read_text().splitlines()
        names = ("value_options", "build_subcommands")
        for name in names:
            with self.subTest(name=name):
                named = [line for line in lines if name in line]
                defined = [line for line in named if re.fullmatch(rf"{name}=\([^)]*\)", line)]
                self.assertEqual(len(defined), 1, named)
                # Each other line only reads the whole list.
                self.assertEqual([line for line in named if line not in defined
                                  and name in line.replace(f'"${{{name}[@]}}"', "")], [])
        # The lists that bash holds when the wrapper decides on a word that is not a build subcommand.
        script = ('exec() { printf "%s\\n" "${value_options[*]}" "${build_subcommands[*]}"; builtin exit 0; }; '
                  + 'source "$0" metadata')
        done = subprocess.run(["bash", "-c", script, str(wrapper)], env=self.env, capture_output=True, text=True,
                              check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([frozenset(line.split()) for line in done.stdout.splitlines()],
                         [cargo_folder.wrapper_words(name) for name in names])

    def test_hold_refuses_build(self) -> None:
        _ = (self.hold / "holder").write_text("held")
        for command in ("build", "mend"):
            with self.subTest(command=command):
                done = self.invoke(command)
                self.assertEqual(done.returncode, 1)
                self.assertEqual(done.stdout, "")
                self.assertEqual(done.stderr, "natedev builds are held by another session\n")
                self.assertTrue(self.hold_log.exists())
                self.assertTrue(self.python_log.exists())
                self.assertFalse(self.cargo_log.exists())
                self.assertFalse(self.queue_log.exists())

    def test_hold_allows_build(self) -> None:
        # A hidden entry must also cause a hold check.
        _ = (self.hold / ".holder").write_text("held")
        self.env["HOLD_EXIT"] = "1"
        detached_run = "/user.slice/builds.slice/builds-detached.slice/run-42.scope"
        other_step = "/sys/fs/cgroup/user.slice/builds.slice/builds-detached.slice/run-43.scope"
        # A parent folder is not the step scope: only an equal folder starts cargo at once.
        parent_slice = "/sys/fs/cgroup/user.slice/builds.slice/builds-detached.slice"
        base = dict(self.env)
        for cgroup, variables in (
            ("/user.slice/app.slice/session.scope", {}),
            (detached_run, {}),
            (detached_run, {"BUILDLOG_STEP_SCOPE": other_step}),
            (detached_run, {"BUILDLOG_STEP_SCOPE": parent_slice}),
        ):
            with self.subTest(cgroup=cgroup, variables=variables):
                _ = self.cgroup.write_text(f"0::{cgroup}\n")
                self.env = {**base, **variables}
                done = self.invoke("test")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(done.stderr, "cargo stderr\n")
                self.assertTrue(self.hold_log.exists())
                # A stale value from another scope does not skip the folder step.
                self.assertTrue(self.folder_log.exists())
                self.assert_cargo(["test"])
                self.assert_queue(["test"])

    def test_unreadable_hold_prints_one_note_and_builds(self) -> None:
        _ = (self.hold / "holder").write_text("held")
        self.env["HOLD_EXIT"] = "2"
        done = self.invoke("build")
        self.assertEqual(done.returncode, 0)
        self.assertEqual(done.stderr, "cargo: note: hold state cannot be read\ncargo stderr\n")
        self.assertTrue(self.hold_log.exists())
        self.assert_cargo(["build"])
        self.assert_queue(["build"])

    def test_empty_or_absent_hold_directory_skips_the_hold_check(self) -> None:
        for hold_exists in (True, False):
            with self.subTest(hold_exists=hold_exists):
                if not hold_exists:
                    self.hold.rmdir()
                done = self.invoke("build")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assert_cargo(["build"])
                self.assert_queue(["build"])
                self.assertFalse(self.hold_log.exists())

    def test_exit_status_passes_through(self) -> None:
        self.env["CARGO_EXIT"] = "37"
        for command in ("test", "metadata"):
            with self.subTest(command=command):
                done = self.invoke(command)
                self.assertEqual(done.returncode, 37, done.stderr)
                self.assertEqual(done.stdout, "cargo stdout\n")
                self.assertEqual(done.stderr, "cargo stderr\n")

    def test_missing_bus_runs_cargo_directly(self) -> None:
        (self.runtime / "bus").unlink()
        done = self.invoke("build")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_cargo(["build"])
        self.assertFalse(self.queue_log.exists())

    def test_missing_systemd_run_runs_cargo_directly(self) -> None:
        (self.tools / "systemd-run").unlink()
        done = self.invoke("build")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_cargo(["build"])
        self.assertFalse(self.queue_log.exists())

    def test_macos_skips_hold_and_scope(self) -> None:
        self.env["OSTYPE"] = "darwin"
        _ = (self.hold / "holder").write_text("held")
        done = self.invoke("build")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_cargo(["build"])
        self.assertFalse(self.queue_log.exists())
        self.assertTrue(self.folder_log.exists())
        self.assertFalse(self.hold_log.exists())

    def test_skips_all_paths_that_resolve_to_wrapper(self) -> None:
        alias = self.root / "alias"
        alias.mkdir()
        (alias / "cargo").symlink_to(self.front / "cargo")
        self.env["PATH"] = os.pathsep.join(map(str, (
            self.front, self.wrapper.parent, alias, self.real_bin, self.tools,
        )))
        done = self.invoke("metadata")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_cargo(["metadata"])

    def test_missing_real_cargo_exits_127(self) -> None:
        self.real_cargo.unlink()
        done = self.invoke("metadata")
        self.assertEqual(done.returncode, 127)
        self.assertEqual(done.stdout, "")
        self.assertEqual(done.stderr, "cargo: no other cargo executable on PATH\n")
        self.assertFalse(self.cargo_log.exists())

    def test_empty_path_entry_uses_current_directory(self) -> None:
        _ = self.real_cargo.rename(self.cwd / "cargo")
        self.env["PATH"] = os.pathsep.join(map(str, (self.front, self.tools))) + os.pathsep
        done = self.invoke("metadata")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_cargo(["metadata"])

    def install(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.installer)], env={**os.environ, "HOME": str(self.home),
                                       "OSTYPE": self.env["OSTYPE"]},
            capture_output=True, text=True, timeout=test_hang_guard.TEST_HANG_GUARD_SECS, check=False,
        )

    def test_installer_creates_link_and_accepts_repeat(self) -> None:
        target = self.home / ".local" / "bin" / "cargo"
        for _ in range(2):
            done = self.install()
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertTrue(target.is_symlink())
            self.assertEqual(target.readlink(), self.wrapper)

    def test_installer_refuses_existing_paths(self) -> None:
        target = self.home / ".local" / "bin" / "cargo"
        target.parent.mkdir(parents=True)
        for kind in ("file", "symlink", "directory"):
            with self.subTest(kind=kind):
                if kind == "file":
                    _ = target.write_text("keep this cargo")
                elif kind == "symlink":
                    target.symlink_to(self.root / "absent")
                else:
                    target.mkdir()
                done = self.install()
                self.assertEqual(done.returncode, 1)
                self.assertEqual(done.stderr, f"cargo wrapper: refusing to replace {target}\n")
                if kind == "file":
                    self.assertEqual(target.read_text(), "keep this cargo")
                elif kind == "symlink":
                    self.assertEqual(target.readlink(), self.root / "absent")
                if kind == "directory":
                    target.rmdir()
                else:
                    target.unlink()

    def test_installer_macos_does_not_create_link(self) -> None:
        self.env["OSTYPE"] = "darwin"
        done = self.install()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, "cargo wrapper is natedev only\n")
        self.assertFalse((self.home / ".local").exists())


if __name__ == "__main__":
    _ = unittest.main()
