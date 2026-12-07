"""Check Bash reads of process file descriptors.

The refusal covers the Bash tool only: hook_dispatch.py runs the guard for
PreToolUse calls that match "Bash". The Grep and Read tools are not covered,
because settings.json does not send them to hook_dispatch.py (List 1189).
"""
from __future__ import annotations

from collections.abc import Callable
from importlib import import_module
import json
from pathlib import Path
import subprocess
import sys
from typing import TypedDict, cast
import unittest

from scripts.lib.in_process_test_support import call_main
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production.cli_fixture import process_boundary, process_boundary_for_case


HOOK = Path(__file__).with_name("pre-tool-use-procfd-guard.py")
hook_main = cast(Callable[[], None], import_module(f"scripts.hooks.{HOOK.stem}").main)


class HookDecision(TypedDict):
    hookEventName: str
    permissionDecision: str
    permissionDecisionReason: str


class HookResponse(TypedDict):
    hookSpecificOutput: HookDecision


class ProcFdGuardTests(unittest.TestCase):
    def run_hook(self, command: str, tool: str = "Bash") -> str:
        payload = json.dumps({"tool_name": tool, "tool_input": {"command": command}})
        if process_boundary_for_case(self):
            result = subprocess.run([sys.executable, str(HOOK)], input=payload, capture_output=True,
                                    text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        else:
            result = call_main(hook_main, [HOOK], input=payload)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        return result.stdout

    def assert_refused(self, command: str, program: str, path: str) -> None:
        output = self.run_hook(command)
        self.assertTrue(output, command)
        decision = cast(HookResponse, json.loads(output))["hookSpecificOutput"]
        self.assertEqual(decision["hookEventName"], "PreToolUse")
        self.assertEqual(decision["permissionDecision"], "deny")
        reason = decision["permissionDecisionReason"]
        self.assertIn(f"Refused {program} on {path}.", reason)
        self.assertIn("A read there takes data from the process that owns the pipe or socket.", reason)
        self.assertIn(r"ls -l /proc/*/fd/ 2>/dev/null | grep 'pipe:\[N\]'", reason)
        self.assertIn(r"find /proc/[0-9]*/fd -lname 'pipe:\[N\]'", reason)

    @process_boundary
    def test_refuses_the_pipe_search_from_the_incident(self) -> None:
        self.assert_refused(r'grep -l "pipe:\[41425030\]" /proc/*/fd/*', "grep", "/proc/*/fd/*")

    def test_refuses_cat(self) -> None:
        self.assert_refused("cat /proc/123/fd/4", "cat", "/proc/123/fd/4")

    def test_refuses_reads_with_repeated_slashes(self) -> None:
        for path in ("//proc/123/fd/4", "/proc//123/fd/4", "/proc/123//fd/4", "/proc/123/fd//4",
                     "//proc//123//fd//4", "//proc//123//fd//"):
            with self.subTest(path=path):
                self.assert_refused(f"cat {path}", "cat", path)
        self.assertEqual(self.run_hook("ls -l //proc//123//fd//"), "")

    def test_refuses_reads_with_dot_directory_components(self) -> None:
        for path in ("/proc/./123/fd/4", "/proc/123/./fd/4", "/proc/123/task/../fd/4",
                     "//proc//123//task//..//fd//4", "/proc/123/fd/4/../../data"):
            with self.subTest(path=path):
                self.assert_refused(f"cat {path}", "cat", path)
        self.assert_refused("ls < /proc/./123/fd/4", "ls", "/proc/./123/fd/4")
        self.assertEqual(self.run_hook("cat /proc/123/./fdinfo/4"), "")

    def test_refuses_directory_changes_into_another_process(self) -> None:
        for program in ("cd", "pushd"):
            for path, reader in (("/proc/123", "cat fd/4"), ("/proc/123/fd", "grep x *"),
                                 ("/proc/./123/task/..", "cat fd/4"), ("/proc/*/./fd", "grep x *")):
                with self.subTest(program=program, path=path):
                    self.assert_refused(f"{program} {path} && {reader}", "cd", path)
        self.assert_refused('cd "/proc/${pid}" && cat fd/4', "cd", "/proc/${pid}")
        self.assert_refused("cd -- /proc/123", "cd", "/proc/123")
        self.assertEqual(self.run_hook("cd /proc/self/fd && ls"), "")

    def test_checks_grep_files_but_allows_fd_paths_as_patterns(self) -> None:
        path = "/proc/123/fd/4"
        for program in ("grep", "egrep", "fgrep", "ugrep", "rg"):
            for option in ("-e ", "-e", "--regexp ", "--regexp="):
                with self.subTest(program=program, option=option):
                    self.assertEqual(self.run_hook(f"ls -l {path} | {program} -F {option}'{path}'"), "")
                    self.assertEqual(self.run_hook(f"{program} -F {option}'{path}'"), "")
            with self.subTest(program=program):
                self.assert_refused(f"{program} -e '{path}' {path}", program, path)
                self.assert_refused(f"{program} -F -f {path}", program, path)
                self.assert_refused(f"{program} -F --file {path}", program, path)
                self.assert_refused(f"{program} -F --file={path}", program, path)
                self.assert_refused(f"{program} x -- -e {path}", program, path)
                self.assert_refused(f"{program} -e '{path}' < {path}", program, path)
        self.assert_refused(f"grep x --label -e {path}", "grep", path)

    def test_checks_values_in_grep_short_option_clusters(self) -> None:
        path = "/proc/123/fd/4"
        for command in (f"grep -rn -e {path} .", f"grep -rne{path} .",
                        f"grep -nm 1 -e {path} .", f"grep -nm1 -e {path} .",
                        f"rg -nrformat -e {path} .", f"ugrep -ng '*.txt' -e {path} ."):
            with self.subTest(command=command):
                self.assertEqual(self.run_hook(command), "")
        for program in ("grep", "ugrep", "rg"):
            with self.subTest(program=program):
                self.assert_refused(f"{program} -Ff{path} x", program, path)
                self.assert_refused(f"{program} -Ff {path} x", program, path)
        self.assert_refused(f"grep -rn -e pat {path}", "grep", path)
        self.assert_refused(f"rg -e pat -nr '-e' {path}", "rg", path)

    def test_refuses_head(self) -> None:
        self.assert_refused("head -c 10 /proc/*/fd/7", "head", "/proc/*/fd/7")

    def test_refuses_tail(self) -> None:
        self.assert_refused("tail -f /proc/1/fd/1", "tail", "/proc/1/fd/1")

    def test_refuses_recursive_grep_of_the_fd_directory(self) -> None:
        self.assert_refused("grep -r x /proc/5/fd", "grep", "/proc/5/fd")

    def test_refuses_ugrep_under_timeout(self) -> None:
        self.assert_refused("timeout 5 ugrep x /proc/*/fd/*", "ugrep", "/proc/*/fd/*")

    def test_refuses_an_input_redirect(self) -> None:
        self.assert_refused("cat < /proc/9/fd/0", "cat", "/proc/9/fd/0")

    def test_refuses_find_exec(self) -> None:
        self.assert_refused(r"find /proc/*/fd -exec cat {} \;", "find", "/proc/*/fd")

    def test_refuses_find_reading_starting_points_from_an_fd(self) -> None:
        self.assert_refused("find -files0-from /proc/123/fd/4", "find", "/proc/123/fd/4")
        self.assert_refused("true; find -files0-from /proc/123/fd/4", "find", "/proc/123/fd/4")
        self.assertEqual(self.run_hook("find -files0-from paths -lname /proc/123/fd/4"), "")

    @process_boundary
    def test_allows_ls(self) -> None:
        self.assertEqual(self.run_hook("ls -l /proc/*/fd"), "")

    def test_allows_grep_of_ls_output(self) -> None:
        self.assertEqual(self.run_hook(r"ls -l /proc/*/fd/ | grep 'pipe:\[5\]'"), "")

    def test_allows_find_lname(self) -> None:
        self.assertEqual(self.run_hook(r"find /proc/[0-9]*/fd -lname 'pipe:\[5\]'"), "")

    def test_allows_readlink(self) -> None:
        self.assertEqual(self.run_hook("readlink /proc/123/fd/4"), "")

    def test_allows_stat(self) -> None:
        self.assertEqual(self.run_hook("stat /proc/1/fd/0"), "")

    def test_checks_the_program_after_bash_keywords(self) -> None:
        for prefix in ("time", "time -p", "!", "! time -p"):
            with self.subTest(prefix=prefix):
                self.assertEqual(self.run_hook(f"{prefix} stat /proc/123/fd/4"), "")
                self.assertEqual(self.run_hook(f"true; {prefix} ls -l /proc/123/fd/4"), "")
                self.assert_refused(f"{prefix} cat /proc/123/fd/4", "cat", "/proc/123/fd/4")
                self.assert_refused(f"true; {prefix} cat /proc/123/fd/4", "cat", "/proc/123/fd/4")
        self.assert_refused("'time' ls /proc/123/fd/4", "time", "/proc/123/fd/4")

    def test_checks_the_program_after_end_of_prefix_options(self) -> None:
        for before in ("", "true; "):
            with self.subTest(before=before):
                self.assertEqual(self.run_hook(f"{before}time -p -- stat /proc/123/fd/4"), "")
                self.assertEqual(self.run_hook(f"{before}! time -- env -- ls /proc/123/fd/4"), "")
                self.assert_refused(f"{before}time -p -- cat /proc/123/fd/4", "cat", "/proc/123/fd/4")
        self.assert_refused("time -p '--' stat /proc/123/fd/4", "--", "/proc/123/fd/4")
        self.assert_refused("true; time -p '--' stat /proc/123/fd/4", "--", "/proc/123/fd/4")

    def test_checks_the_program_after_env_clears_the_environment(self) -> None:
        for option in ("-", "-i", "--ignore-environment"):
            with self.subTest(option=option):
                self.assertEqual(self.run_hook(f"env {option} ls -l /proc/123/fd"), "")
                self.assert_refused(f"env {option} cat /proc/123/fd/4", "cat", "/proc/123/fd/4")

    def test_checks_the_words_from_env_split_string(self) -> None:
        for option in ("-S ", "-S", "-iS ", "--split-string ", "--split-string="):
            with self.subTest(option=option):
                self.assert_refused(f"env {option}'cat /proc/123/fd/4'", "cat", "/proc/123/fd/4")
                self.assertEqual(self.run_hook(f"env {option}'ls -l' /proc/123/fd/4"), "")
        self.assert_refused("true; env -S 'VAR=value cat' /proc/123/fd/4", "cat", "/proc/123/fd/4")
        self.assertEqual(self.run_hook("true; env -S '-- ls -l' /proc/123/fd/4"), "")

    def test_allows_fdinfo(self) -> None:
        self.assertEqual(self.run_hook("cat /proc/1/fdinfo/4"), "")

    def test_allows_self(self) -> None:
        self.assertEqual(self.run_hook("cat /proc/self/fd/0"), "")

    def test_allows_grep_of_a_regular_file(self) -> None:
        self.assertEqual(self.run_hook("grep x file.txt"), "")

    def test_allows_non_bash_input(self) -> None:
        self.assertEqual(self.run_hook("cat /proc/123/fd/4", "Read"), "")

    def test_allows_other_link_inspection(self) -> None:
        for command in ("realpath /proc/123/fd/4", "cat /proc/thread-self/fd/0", "cat /dev/fd/0",
                        r"ls -l /proc/*/fd/ 2>/dev/null | grep 'pipe:\[5\]'"):
            with self.subTest(command=command):
                self.assertEqual(self.run_hook(command), "")

    def test_refuses_redirects_with_an_allowed_program_or_no_program(self) -> None:
        self.assert_refused("ls 3</proc/9/fd/0", "ls", "/proc/9/fd/0")
        self.assert_refused("</proc/9/fd/0", "shell", "/proc/9/fd/0")

    def test_refuses_other_find_actions(self) -> None:
        for action in ("-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls"):
            with self.subTest(action=action):
                self.assert_refused(f"find /proc/*/fd {action} target", "find", "/proc/*/fd")

    def test_checks_programs_after_wrappers_and_assignments(self) -> None:
        prefixes = (
            "VAR=value env -u PATH VAR=val sudo -u user",
            "timeout --kill-after 1 5 nice -n 10 nohup",
            "command -p exec -a name stdbuf -o L",
            "systemd-run --user --scope -p MemoryMax=2G",
        )
        for prefix in prefixes:
            with self.subTest(prefix=prefix):
                self.assert_refused(f"{prefix} /bin/cat /proc/9/fd/0", "cat", "/proc/9/fd/0")
                self.assertEqual(self.run_hook(f"{prefix} /bin/ls /proc/9/fd/0"), "")

    def test_refuses_reads_with_a_pid_variable(self) -> None:
        self.assert_refused('cat "/proc/${pid}/fd/4"', "cat", "/proc/${pid}/fd/4")

    def test_refuses_reads_in_substitutions(self) -> None:
        for command in ('echo "$(cat /proc/9/fd/0)"', "echo $(cat /proc/9/fd/0)", "echo `cat /proc/9/fd/0`"):
            with self.subTest(command=command):
                self.assert_refused(command, "cat", "/proc/9/fd/0")

    def test_allows_link_inspection_in_substitutions(self) -> None:
        self.assertEqual(self.run_hook('echo "$(readlink /proc/9/fd/0)"'), "")
        self.assertEqual(self.run_hook("printf '%s' '$(cat /proc/9/fd/0)'"), "")

    def test_checks_the_program_in_each_simple_command(self) -> None:
        self.assert_refused("ls /proc/123/fd && true; head /proc/9/fd/0", "head", "/proc/9/fd/0")
        self.assert_refused("true\ncat /proc/9/fd/0", "cat", "/proc/9/fd/0")

    def test_refuses_an_unlisted_program_and_a_named_file_operand(self) -> None:
        self.assert_refused("custom-reader /proc/9/fd/0", "custom-reader", "/proc/9/fd/0")
        self.assert_refused("dd if=/proc/9/fd/0", "dd", "/proc/9/fd/0")

    def test_refuses_a_known_reader_when_splitting_fails(self) -> None:
        self.assert_refused("/bin/cat '/proc/9/fd/0", "cat", "/proc/9/fd/0")
        self.assertEqual(self.run_hook("ls '/proc/9/fd/0"), "")
