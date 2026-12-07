"""Check the sccache compile recorder and its cargo wrapper (List 661)."""
from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import override

from scripts.build_queue import rustc_cpu

WRAPPER = Path(rustc_cpu.__file__).with_name("sccache_cpu")


def write_program(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("#!/bin/sh\n" + text)
    path.chmod(0o755)
    return path


class RecordTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_a_step_scope_names_the_record_before_the_cargo_pid(self) -> None:
        for environment, expected in (
            ({rustc_cpu.STEP_SCOPE_ENV: "/sys/fs/cgroup/run-p7-i9.scope", rustc_cpu.CARGO_ENV: "42"}, "scope-run-p7-i9.scope"),
            ({rustc_cpu.CARGO_ENV: "42"}, "cargo-42"),
            ({rustc_cpu.CARGO_ENV: "x"}, None),
            ({}, None),
        ):
            with self.subTest(environment=environment):
                self.assertEqual(rustc_cpu.record_name(environment), expected)

    def test_recorded_seconds_add_each_whole_line(self) -> None:
        self.assertEqual(rustc_cpu.recorded_seconds(self.root, "cargo-1"), 0.0)
        _ = (self.root / "cargo-1.cpu").write_text("1.250000\n2.5\n3.")
        self.assertEqual(rustc_cpu.recorded_seconds(self.root, "cargo-1"), 6.75)
        _ = (self.root / "cargo-2.cpu").write_text("1.5\n.\n")
        self.assertEqual(rustc_cpu.recorded_seconds(self.root, "cargo-2"), 1.5)

    def test_the_wrapper_is_active_only_when_cargo_names_it(self) -> None:
        config = self.root / ".cargo/config.toml"
        self.assertFalse(rustc_cpu.wrapper_active(self.root))
        config.parent.mkdir()
        for text, expected in (('[build]\nrustc-wrapper = "sccache"\n', False),
                               (f'[build]\nrustc-wrapper = "{rustc_cpu.WRAPPER}"\n', True),
                               (f'rustc-wrapper = "{rustc_cpu.WRAPPER}"\n', False),
                               ("[build\n", False)):
            with self.subTest(text=text):
                _ = config.write_text(text)
                self.assertEqual(rustc_cpu.wrapper_active(self.root), expected)

    def test_the_first_compile_of_a_build_deletes_old_records(self) -> None:
        now = time.time()
        expired = now - rustc_cpu.RECORD_DAYS * 86_400 - 60
        old = self.root / "cargo-1.cpu"
        recent = self.root / "cargo-2.cpu"
        _ = old.write_text("1\n")
        _ = recent.write_text("1\n")
        os.utime(old, (expired, expired))
        rustc_cpu.add_record(self.root, "cargo-3", 0.5, now)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["cargo-2.cpu", "cargo-3.cpu"])
        os.utime(recent, (expired, expired))
        rustc_cpu.add_record(self.root, "cargo-3", 0.25, now)
        self.assertTrue(recent.exists())
        self.assertEqual(rustc_cpu.recorded_seconds(self.root, "cargo-3"), 0.75)

    def test_run_records_a_server_compile_and_returns_its_exit_code(self) -> None:
        home = self.root / "home"
        compiler = write_program(self.root / "rustc", 'i=0; while [ $i -lt 20000 ]; do i=$((i+1)); done; exit "$1"\n')
        self.assertEqual(rustc_cpu.run(["rustc_cpu.py", str(compiler), "3"], {rustc_cpu.CARGO_ENV: "42"}, home), 3)
        self.assertGreater(rustc_cpu.recorded_seconds(rustc_cpu.records_folder(home), "cargo-42"), 0.0)

    def test_only_a_parent_other_than_the_sccache_client_is_a_server(self) -> None:
        for environment, parent, expected in (({rustc_cpu.CLIENT_ENV: "7"}, 7, False),
                                              ({rustc_cpu.CLIENT_ENV: "7"}, 8, True),
                                              ({}, 7, True)):
            with self.subTest(environment=environment, parent=parent):
                self.assertEqual(rustc_cpu.runs_in_server(environment, parent), expected)

    def test_run_returns_the_shell_code_of_a_signal(self) -> None:
        compiler = write_program(self.root / "rustc", "kill -TERM $$\n")
        self.assertEqual(rustc_cpu.run(["rustc_cpu.py", str(compiler)], {}, self.root), 128 + 15)


class WrapperTests(unittest.TestCase):
    root: Path = Path()
    home: Path = Path()
    calls: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / "home"
        self.home.mkdir()
        self.calls = self.root / "calls"

    def wrap(self, compiler: Path, *, server: bool) -> list[str]:
        """Run sccache_cpu with a fake sccache; return the compiler path that sccache got."""
        # A server runs the compile outside the client; with no server the client runs it as its child.
        start = 'exec "$@"' if server else '"$@"'
        _ = write_program(self.root / "bin/sccache", f'echo "$1" >> {self.calls}\n{start}\n')
        environment = {key: value for key, value in os.environ.items() if key != rustc_cpu.STEP_SCOPE_ENV}
        environment |= {"HOME": str(self.home), "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}"}
        result = subprocess.run([str(WRAPPER), str(compiler), "--crate-name", "fixture"], env=environment,
                                capture_output=True, text=True, timeout=10, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.calls.read_text().split()

    def records(self) -> Path:
        return rustc_cpu.records_folder(self.home)

    def test_each_rustc_file_gets_its_own_compiler_copy(self) -> None:
        first = write_program(self.root / "a/rustc", "exit 0\n")
        second = write_program(self.root / "b/rustc", "exit 0\n")
        copies = [self.wrap(first, server=True)[-1], self.wrap(first, server=True)[-1], self.wrap(second, server=True)[-1]]
        self.assertEqual(copies[0], copies[1])
        self.assertNotEqual(copies[0], copies[2])
        for copy, compiler in ((copies[0], first), (copies[2], second)):
            self.assertTrue(copy.startswith(str(self.home / ".local/state/rustc-cpu/compilers/")))
            self.assertIn(f"'{compiler}'", Path(copy).read_text())
        _ = first.write_text("#!/bin/sh\nexit 0\n# a new rustc\n")
        self.assertNotEqual(self.wrap(first, server=True)[-1], copies[0])

    def test_a_rustup_proxy_uses_the_rustc_of_its_toolchain(self) -> None:
        toolchain = write_program(self.root / "toolchain/bin/rustc", "exit 0\n")
        proxy = write_program(self.root / "rustup/rustup", f'[ "$1" = --print ] && echo {toolchain.parent.parent}\nexit 0\n')
        link = self.root / "proxy/rustc"
        link.parent.mkdir()
        link.symlink_to(proxy)
        copy = self.wrap(link, server=True)[-1]
        self.assertIn(f"'{toolchain}'", Path(copy).read_text())

    def test_only_a_compile_in_the_server_is_recorded_for_the_cargo_pid(self) -> None:
        compiler = write_program(self.root / "rustc", "exit 0\n")
        name = rustc_cpu.cargo_record_name(os.getpid())
        _ = self.wrap(compiler, server=False)
        self.assertFalse((self.records() / f"{name}.cpu").exists())
        _ = self.wrap(compiler, server=True)
        self.assertEqual(len((self.records() / f"{name}.cpu").read_text().splitlines()), 1)


if __name__ == "__main__":
    _ = unittest.main()
