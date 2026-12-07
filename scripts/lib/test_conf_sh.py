"""The sourced shell reader uses builtins and delegates faults to the Python reader."""
from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
from typing import override
import unittest

from scripts.lib import conf
from scripts.lib.py_floor_test_support import seed_interpreter_cache
from scripts.lib.shell_test_support import fixture_zsh_environment
from scripts.lib.test_conf import AGENT_LIMIT_CASES, write_agent_limit_codex_cache
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

SHELL_READER = Path(__file__).with_name("conf.sh")


class ShellConfTests(unittest.TestCase):
    shell: tuple[str, ...] = ("/bin/bash", "--noprofile", "--norc")
    root: Path = Path()
    config: Path = Path()
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.root / "config"
        self.config.mkdir()
        programs = self.root / "bin"
        programs.mkdir()
        (programs / "bash").symlink_to("/bin/bash")
        python = programs / "python3"
        _ = python.write_text(
            '#!/bin/bash\nprintf "python\\n" >> "$FORK_LOG"\n'
            + f"exec {shlex.quote(sys.executable)} \"$@\"\n",
        )
        python.chmod(0o755)
        cache = self.root / "cache"
        seed_interpreter_cache(cache, interpreter=python)
        self.env = {
            **fixture_zsh_environment(),
            "PATH": str(programs), "HOME": str(self.root / "home"),
            "XDG_CACHE_HOME": str(cache),
            "CONF_DIR": str(self.config), "HOSTNAME": socket.gethostname(),
            "FORK_LOG": str(self.root / "python.log"),
            "SUBSHELL_LOG": str(self.root / "subshell.log"),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        }

    def write(self, contents: str) -> None:
        _ = (self.config / "example.conf").write_text(contents)

    def run_reader(self, key: str, *, trace: bool = False, reader: Path = SHELL_READER) -> subprocess.CompletedProcess[str]:
        script = 'PATH="$CONF_TEST_PATH"\n'
        if trace:
            script += (
                'if [[ -n "${ZSH_VERSION:-}" ]]; then\n'
                "trap 'if (( ZSH_SUBSHELL > 0 )); then printf child >> \"$SUBSHELL_LOG\"; fi' DEBUG\n"
                "else\nset -T\n"
                "trap 'if (( BASH_SUBSHELL > 0 )); then printf child >> \"$SUBSHELL_LOG\"; fi' DEBUG\nfi\n"
            )
        script += 'source "$1"\nconf_value example "$2"\n'
        return subprocess.run(
            [*self.shell, "-c", script, "conf-test", str(reader), key],
            env={**self.env, "CONF_TEST_PATH": self.env["PATH"]},
            capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
        )

    def test_config_reads_append_with_builtins(self) -> None:
        self.write("count=4\nmode=fast\n")
        log = self.root / "reads"
        self.env["CONF_READ_LOG"] = str(log)
        for key in ("count", "mode", "count"):
            result = self.run_reader(key, trace=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(log.is_file(), "The shell reader must record its config reads")
        self.assertEqual(log.read_text().splitlines(), ["example"] * 3)
        self.assertFalse((self.root / "python.log").exists())
        self.assertFalse((self.root / "subshell.log").exists())
        with self.subTest(read_log="empty"):
            log.unlink()
            self.env["CONF_READ_LOG"] = ""
            result = self.run_reader("count", trace=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "4\n")
            self.assertEqual(result.stderr, "")
            self.assertFalse(log.exists())
        _ = log.write_text("")
        for destination in (str(log), "", None):
            with self.subTest(conf_record=destination):
                environment = {**self.env}
                if destination is None:
                    _ = environment.pop("CONF_READ_LOG", None)
                else:
                    environment["CONF_READ_LOG"] = destination
                before = log.read_text().splitlines()
                result = subprocess.run(
                    [*self.shell, "-c", 'source "$1"; conf_record raw_reader; printf done',
                     "record-test", str(SHELL_READER)], env=environment,
                    capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
                )
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "done", ""))
                self.assertEqual(log.read_text().splitlines(), before + (["raw_reader"] if destination else []))

    def test_builtin_reads_mark_unverified_bytes_for_module_keys(self) -> None:
        self.write("count=4\n")
        log = self.root / "reads"
        self.env.update(CONF_READ_LOG=str(log), CONF_INPUT_SCOPE="enabled")
        result = self.run_reader("count", trace=True)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "4\n", ""))
        self.assertEqual(log.read_text().splitlines(), ["example", "@unknown"])
        self.assertFalse((self.root / "python.log").exists())

    def test_comments_preserve_hex_values_and_fragments_without_python(self) -> None:
        self.write("# color=red\n  # color=blue\n"
                   + "color=#a0522d # comment\nname=brown\t# comment\nfragment=path#part\n")
        for key, expected in (("color", "#a0522d"), ("name", "brown"), ("fragment", "path#part")):
            with self.subTest(key=key):
                result = self.run_reader(key, trace=True)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, expected + "\n", ""))
        self.assertFalse((self.root / "python.log").exists())
        self.assertFalse((self.root / "subshell.log").exists())

    def test_normal_integer_enum_and_text_reads_use_no_child_process(self) -> None:
        self.write("# whole: -2..4\ncount=4\n# one of: fast, slow\nmode=fast\npath=a=b\n")
        for key, expected in (("count", "4"), ("mode", "fast"), ("path", "a=b")):
            with self.subTest(key=key):
                result = self.run_reader(key, trace=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected + "\n")
                self.assertEqual(result.stderr, "")
        self.assertFalse((self.root / "python.log").exists())
        self.assertFalse((self.root / "subshell.log").exists())

    def test_sections_comments_first_value_and_short_host_match_the_python_format(self) -> None:
        host = conf.local_host_key_name()
        self.write(f"[section]\ncount=1\ncount=2\ncount.{host}=7 # here\ncount.{host}=8\n")
        result = self.run_reader("count", trace=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "7\n")
        self.assertFalse((self.root / "python.log").exists())
        self.assertFalse((self.root / "subshell.log").exists())

    def test_host_override_ignores_inherited_host_names(self) -> None:
        host = conf.local_host_key_name()
        self.write(f"count=1\ncount.{host}=7\n")
        self.env.update(HOSTNAME=host + "-other", HOST=host + "-other")
        result = self.run_reader("count", trace=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "7\n")
        self.assertFalse((self.root / "python.log").exists())
        self.assertFalse((self.root / "subshell.log").exists())

    def reader_with_hostname_file(self, hostname_file: Path) -> Path:
        reader = self.root / "conf.sh"
        _ = reader.write_text(SHELL_READER.read_text().replace("/proc/sys/kernel/hostname", shlex.quote(str(hostname_file))))
        (reader.parent / "conf_record.sh").symlink_to(SHELL_READER.with_name("conf_record.sh"))
        return reader

    def test_mixed_case_proc_hostname_uses_no_child_process(self) -> None:
        supports_lower_case = subprocess.run(
            [*self.shell, "-c", '[[ -n "${ZSH_VERSION:-}" ]] || (( BASH_VERSINFO[0] >= 4 ))'],
            env=self.env, check=False, timeout=TEST_HANG_GUARD_SECS,
        )
        if supports_lower_case.returncode:
            self.skipTest("Bash 3 uses tr to convert the host name")
        hostname_file = self.root / "proc-hostname"
        _ = hostname_file.write_text("Mixed-Host.Example\n")
        self.write("count.mixed-host=7\n")
        result = self.run_reader("count", trace=True, reader=self.reader_with_hostname_file(hostname_file))
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "7\n", ""))
        self.assertFalse((self.root / "python.log").exists())
        self.assertFalse((self.root / "subshell.log").exists())

    def test_mixed_case_hostname_without_proc_uses_the_lower_case_override(self) -> None:
        reader = self.reader_with_hostname_file(self.root / "no-proc-hostname")
        programs = self.root / "bin"
        uname = programs / "uname"
        _ = uname.write_text('#!/bin/bash\nprintf "%s\\n" "Mixed-Host.Example"\n')
        uname.chmod(0o755)
        tr = shutil.which("tr")
        assert tr is not None
        (programs / "tr").symlink_to(tr)
        self.write("count=1\ncount.mixed-host=7\n")
        result = self.run_reader("count", reader=reader)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "7\n", ""))
        self.assertFalse((self.root / "python.log").exists())

    def test_cr_only_lines_delegate_to_the_python_reader(self) -> None:
        self.write("count=7\rother=9\r")
        expected = subprocess.run(
            [sys.executable, str(SHELL_READER.with_suffix(".py")), "get", "example", "count"],
            env=self.env, capture_output=True, text=True, check=False,
            timeout=TEST_HANG_GUARD_SECS,
        )
        result = self.run_reader("count")
        self.assertEqual(result.returncode, expected.returncode, result.stderr)
        self.assertEqual(result.stdout, expected.stdout)
        self.assertEqual((self.root / "python.log").read_text(), "python\n")

    def test_crlf_lines_use_no_child_process(self) -> None:
        self.write("# whole: 1..9\r\ncount=7\r\nother=9\r\n")
        result = self.run_reader("count", trace=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "7\n")
        self.assertFalse((self.root / "python.log").exists())
        self.assertFalse((self.root / "subshell.log").exists())

    def test_open_whole_number_ranges_are_checked_without_delegation(self) -> None:
        for limits, value in (("..-2", "-3"), ("2..", "9"), ("..", "0")):
            with self.subTest(limits=limits):
                self.write(f"# whole: {limits}\ncount={value}\n")
                result = self.run_reader("count", trace=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, value + "\n")
        self.assertFalse((self.root / "python.log").exists())
        self.assertFalse((self.root / "subshell.log").exists())

    def test_missing_key_bad_enum_and_bad_integer_delegate_and_refuse_without_history(self) -> None:
        for contents in ("other=2\n", "count=   \n", "# one of: fast, slow\ncount=unknown\n",
                         "# whole: 1..4\ncount=9\n", "# whole: 1..4\ncount=bad\n"):
            with self.subTest(contents=contents):
                self.write(contents)
                (self.root / "python.log").unlink(missing_ok=True)
                result = self.run_reader("count")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual((self.root / "python.log").read_text(), "python\n")
                self.assertIn("example.conf", result.stderr)
                self.assertIn("count", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_decimal_range_delegates_even_when_the_value_is_valid(self) -> None:
        for bounds in ("1.5..2.5", "1..4"):
            with self.subTest(bounds=bounds):
                self.write(f"# range: {bounds}\ncount=2\n")
                (self.root / "python.log").unlink(missing_ok=True)
                result = self.run_reader("count")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "2\n")
                self.assertEqual((self.root / "python.log").read_text(), "python\n")

    def test_agent_limits_use_the_selected_catalog_and_report_the_bad_part(self) -> None:
        self.env["PATH"] += os.pathsep + os.environ.get("PATH", os.defpath)
        self.env["CODEX_MODELS_CACHE_FILE"] = str(write_agent_limit_codex_cache(self.root))
        for case in AGENT_LIMIT_CASES:
            with self.subTest(case=case):
                case.write_config(self.config)
                result = self.run_reader("profile")
                if case.refusal:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")
                    self.assertIn(case.refusal, result.stderr)
                else:
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (0, case.value + "\n", ""))

    def test_fault_delegation_recovers_the_committed_value(self) -> None:
        self.write("# whole: 1..4\ncount=3\n")
        available_programs = os.environ.get("PATH", os.defpath)
        environment = {**self.env, "PATH": available_programs}
        for arguments in (("init", "-q"), ("config", "user.name", "Shell test"),
                          ("config", "user.email", "shell@example.invalid"),
                          ("add", "config/example.conf"), ("commit", "-q", "-m", "good value")):
            _ = subprocess.run(["git", *arguments], cwd=self.root, env=environment, check=True,
                               capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.write("# whole: 1..4\ncount=8\n")
        self.env["PATH"] += os.pathsep + available_programs
        result = self.run_reader("count")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "3\n")
        self.assertEqual((self.root / "python.log").read_text(), "python\n")
        self.assertEqual(len(result.stderr.splitlines()), 1)

    def test_sourcing_a_bare_filename_resolves_the_fault_reader(self) -> None:
        self.write("# whole: 1..4\ncount=1.5\n")
        result = subprocess.run(
            [*self.shell, "-c",
             'source conf.sh; conf_value example count'],
            cwd=SHELL_READER.parent, env=self.env,
            capture_output=True, text=True,
            check=False, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("expected a whole number", result.stderr)
        self.assertIn("example.conf", result.stderr)
        self.assertNotIn("Not a directory", result.stderr)
        self.assertEqual((self.root / "python.log").read_text(), "python\n")

    def test_next_read_observes_changed_file_in_the_same_shell(self) -> None:
        self.write("count=2\n")
        result = subprocess.run(
            [*self.shell, "-c", 'source "$1"; conf_value example count; '
             + 'printf "count=7\\n" > "$CONF_DIR/example.conf"; conf_value example count',
             "conf-test", str(SHELL_READER)],
            env=self.env,
            capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "2\n7\n")
        self.assertFalse((self.root / "python.log").exists())

    def test_default_folder_uses_the_private_home(self) -> None:
        folder = Path(self.env["HOME"]) / ".claude/config"
        folder.mkdir(parents=True)
        _ = (folder / "example.conf").write_text("count=7\n")
        del self.env["CONF_DIR"]
        result = self.run_reader("count", trace=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "7\n")
        self.assertFalse((self.root / "python.log").exists())


class ZshShellConfTests(ShellConfTests):
    shell: tuple[str, ...] = (shutil.which("zsh") or "/bin/zsh", "-f")

    def test_host_override_uses_the_zsh_host_without_hostname(self) -> None:
        host = conf.local_host_key_name()
        self.write(f"count=1\ncount.{host}=7\n")
        del self.env["HOSTNAME"]
        self.env["HOST"] = socket.gethostname()
        result = self.run_reader("count", trace=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "7\n")
        self.assertFalse((self.root / "python.log").exists())


if __name__ == "__main__":
    _ = unittest.main()
