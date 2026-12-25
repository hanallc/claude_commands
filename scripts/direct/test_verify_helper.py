"""Check request isolation and recovery through real helper processes."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import tempfile
from typing import IO, BinaryIO, cast, override
import unittest

from scripts.lib.helper_tree_test_support import verify_test_environment
from scripts.agents.detached_runs import RunRecord
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib import process_start
from scripts.lint.memory_test_support import write_config_fixture


DIRECT = Path(__file__).resolve().parent
BUILD_FOLDERS = DIRECT.parent / "lib" / "build_folders.py"


class VerifyHelperTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root: Path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.program: Path = self.root / "fixture.py"

    @override
    def setUp(self) -> None:
        _ = self.program.write_text('''import json, os, signal, sys
from pathlib import Path
with Path(__file__).with_suffix('.imports').open('a') as target:
    target.write('imported\\n')
def main():
    if sys.argv[1:2] == ['trap']:
        os.kill(int(sys.argv[2]), signal.SIGUSR1)
        print(os.getpid())
        return 0
    if sys.argv[1:] == ['pid']:
        print(os.getpid())
        return 0
    if sys.argv[1:] == ['child-term']:
        import subprocess
        command = 'import signal; print(signal.getsignal(signal.SIGTERM) == signal.SIG_DFL)'
        print(subprocess.run([sys.executable, '-c', command], capture_output=True, text=True).stdout.strip())
        return 0
    print(json.dumps(dict(value=os.environ.get('VALUE'), leak=os.environ.get('LEAK'),
                          stdin=sys.stdin.read(), cwd=os.getcwd(), args=sys.argv[1:], pid=os.getpid())))
    print('fixture diagnostic', file=sys.stderr)
    os.environ['LEAK'] = 'first request'
    os.chdir('/')
    if sys.argv[1:] == ['exit']:
        raise SystemExit(7)
    return 0
if __name__ == "__main__":
    raise SystemExit(main())
''')

    def start_helper(self, directory: Path | None = None) -> subprocess.Popen[bytes]:
        process = subprocess.Popen([sys.executable, str(DIRECT / "verify_helper.py")],
                                   env=verify_test_environment(), cwd=directory,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.stop_helper, process)
        return process

    def stop_helper(self, process: subprocess.Popen[bytes]) -> None:
        if process.poll() is None:
            process.kill()
        _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)

    def encode(self, value: str, text: str, *arguments: str, directory: Path | None = None,
               program: Path | None = None, temporary: Path | None = None) -> bytes:
        environment = {**verify_test_environment(), "VALUE": value}
        if temporary is not None:
            # A build_folders call reads its settings from an empty folder, not from the live home.
            environment["TMPDIR"] = str(temporary)
            environment["CONF_DIR"] = str(temporary)
        fields = ["", "verify-request-2", str(program or self.program), str(directory or self.root),
                  str(len(arguments)), *arguments, text, "", *(f"{name}={value}" for name, value in environment.items()),
                  "", "=verify-request-end 0"]
        return b"\0".join(os.fsencode(value) for value in fields) + b"\0"

    def request(self, process: subprocess.Popen[bytes], value: str, text: str,
                *arguments: str, directory: Path | None = None) -> tuple[int, dict[str, object], str]:
        assert process.stdin is not None
        _ = process.stdin.write(self.encode(value, text, *arguments, directory=directory))
        process.stdin.flush()
        return self.reply(process)

    def reply(self, process: subprocess.Popen[bytes]) -> tuple[int, dict[str, object], str]:
        status, output, errors = self.text_reply(process)
        if not output:
            self.fail(errors)
        return status, cast(dict[str, object], json.loads(output)), errors

    def text_reply(self, process: subprocess.Popen[bytes]) -> tuple[int, str, str]:
        assert process.stdout is not None
        status, output, errors = map(self.read_field, (cast(BinaryIO, process.stdout),) * 3)
        return int(status), output, errors

    def build_folders_request(self, process: subprocess.Popen[bytes], temporary: Path,
                              *arguments: str) -> tuple[int, str, str]:
        assert process.stdin is not None
        _ = process.stdin.write(self.encode("", "", *arguments, program=BUILD_FOLDERS, temporary=temporary))
        process.stdin.flush()
        return self.text_reply(process)

    def read_field(self, source: BinaryIO) -> str:
        value = bytearray()
        while byte := source.read(1):
            if byte == b"\0":
                return os.fsdecode(bytes(value))
            value.extend(byte)
        self.fail("the helper closed its reply before the field ended")

    def test_calls_keep_their_environment_stdin_directory_and_arguments(self) -> None:
        process = self.start_helper()
        second = self.root / "second"
        second.mkdir()
        for value, text, directory, arguments in (("first", "one\n\n", self.root, ["one"]),
                                                   ("second", "two", second, ["two", ""])):
            with self.subTest(value=value):
                status, output, errors = self.request(process, value, text, *arguments, directory=directory)
                self.assertEqual(status, 0)
                self.assertEqual(output, dict(value=value, leak=None, stdin=text, cwd=str(directory),
                                              args=arguments, pid=process.pid))
                self.assertEqual(errors, "fixture diagnostic\n")
        self.assertEqual(self.program.with_suffix(".imports").read_text(), "imported\n")

    def test_a_tree_update_loads_the_new_tree_whole_in_the_next_call(self) -> None:
        # A call loads base; an update then adds a name to base and a module that imports it.
        # The update lands between two calls, or during the call that loaded base.
        for during_call in (False, True):
            with self.subTest(during_call=during_call):
                tree = self.root / f"tree-{during_call}"
                package = tree / "fixturepkg"
                package.mkdir(parents=True)
                _ = (package / "__init__.py").write_text("")
                _ = (package / "base.py").write_text("OLD = 'old'\n")
                self.program = tree / "lazy_program.py"
                _ = self.program.write_text('''import json, os, sys
from pathlib import Path
def update():
    package = Path(__file__).parent / "fixturepkg"
    (package / "base.py.new").write_text("OLD = 'old'\\nNEW = 'new'\\n")
    os.replace(package / "base.py.new", package / "base.py")
    (package / "newer.py").write_text("from fixturepkg.base import NEW as VALUE\\n")
def main():
    if sys.argv[1:] == ["newer"]:
        from fixturepkg.newer import VALUE
    else:
        from fixturepkg.base import OLD as VALUE
    if sys.argv[1:] == ["update"]:
        update()
    print(json.dumps(dict(value=VALUE)))
    return 0
''')
                process = self.start_helper()
                status, output, errors = self.request(process, "first", "", "update" if during_call else "base")
                self.assertEqual((status, output, errors), (0, dict(value="old"), ""))
                if not during_call:
                    _ = self.request(process, "update", "", "update")
                status, output, errors = self.request(process, "second", "", "newer")
                self.assertEqual((status, output, errors), (0, dict(value="new"), ""))

    def test_a_tool_folder_from_an_unloaded_tree_can_be_removed(self) -> None:
        # verify.sh creates its tree-watch folder through the helper and removes it after the run.
        # A changed source between the two calls drops the module that created the folder.
        temporary = self.root / "tmp"
        temporary.mkdir()
        process = self.start_helper()
        status, output, errors = self.build_folders_request(
            process, temporary, "tool", "--tool", "verify-tree", "--owner-pid", str(os.getpid()))
        self.assertEqual((status, errors), (0, ""))
        folder = Path(output.strip())
        self.assertTrue(folder.is_dir())
        status, _, _ = self.request(process, "load", "", "pid")
        self.assertEqual(status, 0)
        replacement = self.program.with_suffix(".new")
        _ = replacement.write_text(self.program.read_text() + "# changed\n")
        os.replace(replacement, self.program)
        status, output, errors = self.build_folders_request(process, temporary, "remove", str(folder))
        self.assertEqual((status, output, errors), (0, "", ""))
        for path in (folder, folder.with_name(folder.name + ".lock"), folder.with_name(folder.name + ".lease.json")):
            with self.subTest(path=path.name):
                self.assertFalse(path.exists())

    def test_a_tree_update_rebinds_a_namespace_package_member(self) -> None:
        # A namespace package has no source file, so it stays loaded across a tree update.
        package = self.root / "fixturens"
        package.mkdir()
        _ = (package / "base.py").write_text("OLD = 'old'\n")
        self.program = self.root / "namespace_program.py"
        _ = self.program.write_text('''import json, os, sys
from pathlib import Path
def main():
    from fixturens import base
    if sys.argv[1:] == ["update"]:
        package = Path(__file__).parent / "fixturens"
        (package / "base.py.new").write_text("OLD = 'old'\\nNEW = 'new'\\n")
        os.replace(package / "base.py.new", package / "base.py")
    print(json.dumps(dict(value=getattr(base, "NEW", base.OLD))))
    return 0
''')
        process = self.start_helper()
        self.assertEqual(self.request(process, "first", "", "update"), (0, dict(value="old"), ""))
        self.assertEqual(self.request(process, "second", "", "read"), (0, dict(value="new"), ""))

    def test_a_call_that_removes_the_start_folder_keeps_the_helper_ready(self) -> None:
        # Verify can start the helper inside a lint copy, and return-copy removes that copy.
        start = self.root / "lint-copy"
        start.mkdir()
        remover = self.root / "remove_folder.py"
        _ = remover.write_text("import json, shutil, sys\ndef main():\n    shutil.rmtree(sys.argv[1])\n"
                               + "    print(json.dumps(dict(removed=sys.argv[1])))\n    return 0\n")
        process = self.start_helper(start)
        assert process.stdin is not None
        _ = process.stdin.write(self.encode("remove", "", str(start), directory=start, program=remover))
        process.stdin.flush()
        self.assertEqual(self.reply(process)[:2], (0, dict(removed=str(start))))
        self.assertFalse(start.exists())
        status, output, _ = self.request(process, "after", "")
        self.assertEqual((status, output["value"], output["pid"]), (0, "after", process.pid))

    def test_a_helper_that_stops_during_a_call_names_it_and_does_not_run_it_again(self) -> None:
        # A second run of a call that changed state fails, and its error hides the first error.
        _ = self.program.write_text('''import os, signal, sys
def main():
    with open(__file__ + ".calls", "a") as calls:
        calls.write(sys.argv[1] + "\\n")
    if sys.argv[1] == "die":
        os.kill(os.getpid(), signal.SIGKILL)
    if sys.argv[1] == "raise":
        def first_failure():
            raise RuntimeError("the first failure")
        sys.modules["__main__"].keep_for_cleanup = first_failure
    return 0
if __name__ == "__main__":
    raise SystemExit(main())
''')
        script = shell_functions(DIRECT / "verify.sh", "verify_helper") + r'''
VERIFY_START_DIR=$1; PY=$2
verify_helper --start
verify_helper "$3" "$4" && exit 9
status=$?
verify_helper "$3" after || exit 8
exit "$status"
'''
        calls = self.program.with_suffix(".py.calls")
        for mode, first_error in (("die", ""), ("raise", "RuntimeError: the first failure")):
            with self.subTest(mode=mode):
                calls.unlink(missing_ok=True)
                result = subprocess.run(["bash", "-c", script, "helper-test", str(DIRECT), sys.executable,
                                         str(self.program), mode], env=verify_test_environment(),
                                        capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(f"verify.sh: the Python helper stopped during fixture.py {mode}; "
                              + "the call was not run again\n", result.stderr)
                self.assertIn(first_error, result.stderr)
                # The helper is gone, so it never got the next call, and that call runs in its own process.
                self.assertEqual(calls.read_text(), f"{mode}\nafter\n")

    def test_two_requests_in_one_write_each_get_a_reply(self) -> None:
        process = self.start_helper()
        assert process.stdin is not None
        _ = process.stdin.write(self.encode("first", "one", "one") + self.encode("second", "two", "two"))
        process.stdin.flush()
        for value, text in (("first", "one"), ("second", "two")):
            with self.subTest(value=value):
                status, output, _ = self.reply(process)
                self.assertEqual(status, 0)
                self.assertEqual((output["value"], output["stdin"], output["args"]), (value, text, [text]))

        assert process.stdout is not None
        interrupted = self.root / "interrupted.py"
        _ = interrupted.write_text(self.program.read_text())
        first = self.encode("first", "first-input", "first-arg", "last-arg", program=interrupted)
        cuts = {
            "after count": first.index(b"first-arg"),
            "inside arguments": first.index(b"last-arg") + 2,
            "before stdin": first.index(b"first-input"),
            "after stdin": first.index(b"first-input") + len(b"first-input\0"),
            "inside environment": first.index(b"VALUE=first") + len(b"VALUE=f"),
        }
        for cut, end in cuts.items():
            with self.subTest(cut=cut):
                second = self.encode("second", "second-input", "second-arg")
                _ = process.stdin.write(first[:end] + second)
                process.stdin.flush()
                status, output, _ = self.reply(process)
                self.assertEqual((status, output["pid"]), (0, process.pid))
                self.assertEqual((output["value"], output["stdin"], output["args"]),
                                 ("second", "second-input", ["second-arg"]))
                self.assertFalse(interrupted.with_suffix(".imports").exists())

        for count in (b"bad", b"99"):
            with self.subTest(count=count):
                damaged = first.replace(b"\x002\x00first-arg", b"\0" + count + b"\0first-arg")
                _ = process.stdin.write(damaged)
                process.stdin.flush()
                self.assertEqual([self.read_field(cast(BinaryIO, process.stdout)) for _ in range(3)], ["fallback", "", ""])
                self.assertEqual(self.request(process, "after", "")[1]["pid"], process.pid)

        # The old form starts with the program and has no end marker.
        _ = process.stdin.write(os.fsencode(interrupted) + b"\0/\x000\0VALUE=old\0\0\0\0")
        process.stdin.flush()
        self.assertEqual(process.wait(timeout=TEST_HANG_GUARD_SECS), 0)
        self.assertEqual(process.stdout.read(), b"fallback\0\0\0")
        self.assertFalse(interrupted.with_suffix(".imports").exists())

    def test_an_exit_at_import_returns_the_fallback_and_keeps_the_helper_ready(self) -> None:
        exiting = self.root / "exit_at_import.py"
        imports = self.root / "imports"
        _ = exiting.write_text(f"with open({str(imports)!r}, 'a') as imports:\n    imports.write('import\\n')\n"
                               + "raise SystemExit(3)\ndef main():\n    return 0\n")
        process = self.start_helper()
        assert process.stdin is not None and process.stdout is not None
        for attempt in ("first", "second"):
            with self.subTest(attempt=attempt):
                _ = process.stdin.write(self.encode("exit", "", program=exiting))
                process.stdin.flush()
                self.assertEqual(self.read_field(cast(BinaryIO, process.stdout)), "fallback")
                _ = [self.read_field(cast(BinaryIO, process.stdout)) for _ in range(2)]
        # The second call uses the recorded fallback and does not import the module again.
        self.assertEqual(imports.read_text(), "import\n")
        status, output, _ = self.request(process, "after", "")
        self.assertEqual((status, output["value"]), (0, "after"))

    def test_each_call_starts_with_the_default_context_value(self) -> None:
        self.program = self.root / "context_program.py"
        _ = self.program.write_text('''import json
from contextvars import ContextVar
calls: ContextVar[int] = ContextVar("calls", default=0)
def main():
    print(json.dumps(dict(calls=calls.get())))
    calls.set(calls.get() + 1)
    return 0
''')
        process = self.start_helper()
        for value in ("first", "second"):
            with self.subTest(value=value):
                self.assertEqual(self.request(process, value, ""), (0, dict(calls=0), ""))

    def test_nonzero_exit_keeps_its_status_and_output(self) -> None:
        process = self.start_helper()
        status, output, errors = self.request(process, "failure", "input", "exit")
        self.assertEqual(status, 7)
        self.assertEqual(output["stdin"], "input")
        self.assertEqual(errors, "fixture diagnostic\n")
        status, output, errors = self.request(process, "next", "next input", "next")
        self.assertEqual((status, output["value"], output["leak"]), (0, "next", None))

    def test_shell_environment_matches_env_for_exported_values(self) -> None:
        _ = self.program.write_text('''import json, os
def main():
    with open(__file__ + ".calls", "a") as calls:
        calls.write(os.environ.get("FIXTURE_EXECUTION", "helper") + "\\n")
    print(json.dumps(dict(os.environ)))
    return 0
if __name__ == "__main__":
    os.environ["FIXTURE_EXECUTION"] = "local"
    raise SystemExit(main())
''')
        script = shell_functions(DIRECT / "verify.sh", "verify_helper") + r'''
VERIFY_START_DIR=$1; PY=$2
verify_helper --start
export FIXTURE_SPACE='one two' FIXTURE_EQUALS='one=two=three'
export FIXTURE_NEWLINES=$'one\ntwo\n' FIXTURE_EMPTY=''
export complete='caller complete' exported='caller exported' input='caller input' entry='caller entry'
export FIXTURE_UNSET
declare -ax FIXTURE_ARRAY=(one two)
declare -Ax FIXTURE_MAPPING=([one]=two)
fixture_function() { :; }
export -f fixture_function
env -0 > "$4/environment"
env() { return 91; }
verify_helper "$3"
verify_helper_environment='caller array name' verify_helper "$3" > "$4/shadowed-environment"
(unset VERIFY_HELPER_INPUT input entry; verify_helper "$3") > "$4/fallback-environment"
FIXTURE_EXECUTION=next verify_helper "$3" > "$4/next-environment"
'''
        result = subprocess.run(["bash", "-c", script, "helper-test", str(DIRECT), sys.executable,
                                 str(self.program), str(self.root)],
                                 env={**verify_test_environment(), "inherited-key": "caller"}, capture_output=True, text=True,
                                timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = dict(entry.split("=", 1) for entry in
                        (self.root / "environment").read_text().split("\0") if entry)
        self.assertIn("BASH_FUNC_fixture_function%%", expected)
        self.assertEqual(expected["inherited-key"], "caller")
        actual = cast(dict[str, str], json.loads(result.stdout))
        # Bash sets this entry to each external command's path.
        _ = expected.pop("_", None)
        helper_expected = {name: value for name, value in expected.items()
                           if name not in ("BASH_FUNC_fixture_function%%", "inherited-key")}
        self.assertEqual(actual, helper_expected)
        shadowed = cast(dict[str, str], json.loads((self.root / "shadowed-environment").read_text()))
        self.assertEqual(shadowed, {**helper_expected, "verify_helper_environment": "caller array name"})
        fallback = cast(dict[str, str], json.loads((self.root / "fallback-environment").read_text()))
        self.assertEqual(fallback.pop("FIXTURE_EXECUTION"), "local")
        _ = fallback.pop("_", None)
        self.assertEqual(fallback, {name: value for name, value in expected.items() if name not in ("input", "entry")})
        following = cast(dict[str, str], json.loads((self.root / "next-environment").read_text()))
        self.assertEqual(following.pop("FIXTURE_EXECUTION"), "next")
        self.assertEqual(following, helper_expected)
        self.assertEqual(self.program.with_suffix(".py.calls").read_text(), "helper\nhelper\nlocal\nnext\n")

    @unittest.skipUnless(sys.platform == "linux", "The live stderr path uses /proc.")
    def test_queue_diagnostic_reaches_stderr_during_the_request_write(self) -> None:
        fifo = self.root / "written"
        os.mkfifo(fifo)
        env = self.root / "env"
        # Finish the request here. Keep the write group open until the helper sends the diagnostic.
        _ = env.write_text(r'''#!/bin/bash
set -eu
exec 3<> "$WRITTEN"
printf 'VERIFY_HELPER_STDERR_PATH=%s\0\0=verify-request-end 0\0' "$VERIFY_HELPER_STDERR_PATH"
read -r -t "$GUARD" <&3
''')
        env.chmod(0o755)
        _ = self.program.write_text('''import os, sys
def main():
    print("queue diagnostic", file=sys.stderr, flush=True)
    with os.fdopen(os.open(sys.argv[1], os.O_WRONLY | os.O_NONBLOCK), "w") as written:
        print("done", file=written)
    return 0
''')
        script = shell_functions(DIRECT / "verify.sh", "verify_helper") + r'''
set -eu
VERIFY_START_DIR=$1 PY=$2 BUILDLOG_MEM_ADMIT_SCRIPT=$3
verify_helper --start
PATH="$4:$PATH" verify_helper --require-helper "$3" "$WRITTEN"
'''
        result = subprocess.run(["bash", "-c", script, "helper-test", DIRECT, sys.executable, self.program, self.root],
                                env={**verify_test_environment(), "WRITTEN": str(fifo), "GUARD": str(TEST_HANG_GUARD_SECS)},
                                capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "queue diagnostic\n")

    @unittest.skipUnless(sys.platform == "linux", "The live stderr path uses /proc.")
    def test_the_wait_for_a_held_build_folder_shows_before_the_release(self) -> None:
        build = self.root.resolve() / "build"
        output = build / "repo/unit/held"
        output.mkdir(parents=True)
        config = self.root / "config"
        host = socket.gethostname().partition(".")[0]
        _ = write_config_fixture(config / "build_folders.conf", f"roots.build.{host}={build}\n")
        script = shell_functions(DIRECT / "verify.sh", "verify_helper") + r'''
VERIFY_START_DIR=$1; PY=$2
verify_helper --start
folders="$(verify_helper "$VERIFY_START_DIR/verify_target.py" "$3" "$$")" || exit 2
printf '%s\n' "$folders"
'''
        with output.with_name("held.lock").open("w") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            process = self.enterContext(subprocess.Popen(
                ["bash", "-c", script, "helper-test", DIRECT, sys.executable, self.root], cwd=self.root,
                env={**verify_test_environment(), "CONF_DIR": str(config), "CARGO_TARGET_DIR": str(output)},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0))
            assert process.stderr is not None
            # The lock stays held here, so the line can come only from a live stream.
            self.assertTrue(select.select([process.stderr], [], [], TEST_HANG_GUARD_SECS)[0], "no line before the release")
            line = cast(IO[bytes], process.stderr).readline().decode()
        stdout, stderr = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(line, f"verify.sh: waiting for the lock of the build folder {output}\n")
        self.assertEqual((process.returncode, stdout.decode(), stderr), (0, f"{output}\n{output}\n", b""))

    def test_failed_or_truncated_environment_leaves_the_helper_ready(self) -> None:
        env = self.root / "env"
        _ = env.write_text(r'''#!/bin/sh
if [ "$FIXTURE_STREAM_EXIT" = empty ]; then exit 1; fi
printf 'VALUE=wrong\000'
if [ "$FIXTURE_STREAM_EXIT" = complete ]; then exit 1; fi
printf partial
exit "$FIXTURE_STREAM_EXIT"
''')
        env.chmod(0o755)
        helper = shell_functions(DIRECT / "verify.sh", "verify_helper")
        script = helper + r'''
set -e
VERIFY_START_DIR=$1; PY=$2
verify_helper --start
verify_helper "$3" pid
for status in 1 0 complete empty; do
    PATH="$4:$PATH" VALUE=caller FIXTURE_STREAM_EXIT="$status" verify_helper --stdin "$3" "$status" <<< 'fixture input'
done
verify_helper "$3" pid
'''
        # Send a call without the form name. The helper closes its pipe before the next call.
        older_helper = helper.replace("verify_helper_form=verify-request-2", "verify_helper_form=")
        script += older_helper + 'verify_helper "$3" pid\n'
        script += helper + 'verify_helper "$3" pid\n'
        result = subprocess.run(["bash", "-c", script, "helper-test", str(DIRECT), sys.executable,
                                 str(self.program), str(self.root)], env=verify_test_environment(),
                                capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        before, failed, truncated, complete, empty, after, older, later = result.stdout.splitlines()
        self.assertEqual(before, after)
        self.assertNotEqual(older, before)
        self.assertNotEqual(later, before)
        self.assertNotEqual(older, later)
        for status, reply in (("1", failed), ("0", truncated), ("complete", complete), ("empty", empty)):
            with self.subTest(status=status):
                decoded = cast(dict[str, object], json.loads(reply))
                self.assertNotEqual(decoded["pid"], int(before))
                self.assertEqual(decoded["value"], "caller")
                self.assertEqual(decoded["stdin"], "fixture input\n")
                self.assertEqual(decoded["args"], [status])

    def test_shell_recovers_after_helper_death_and_keeps_shell_fixtures(self) -> None:
        shell = self.root / "shell-fixture"
        _ = shell.write_text('#!/bin/sh\ncase "$1" in TERM|INT|HUP) kill -s "$1" "$$" ;; esac\n'
                             + 'printf "shell:%s\\n" "$1"\nexit 9\n')
        runner = self.root / "runner"
        _ = runner.write_text(f'''#!/bin/bash
if [[ "$1" == "{shell}" ]]; then exec bash "$@"; fi
if [[ "$2" == recovered && -r /proc/self/status ]]; then
    while read -r field mask; do
        if [[ "$field" == SigIgn: ]]; then echo "$mask" > "$0.ignored"; break; fi
    done < /proc/self/status
fi
exec "{sys.executable}" "$@"
''')
        runner.chmod(0o755)
        record = self.root / "detached.json"
        started = process_start.process_start(os.getpid())
        self.assertIsInstance(started, process_start.Started)
        assert isinstance(started, process_start.Started)
        detached: RunRecord = {
            "run_id": record.stem, "status": "running", "session_dir": str(self.root),
            "worker": "helper-test", "staff_id": "", "label": "verify helper",
            "command": [str(shell)], "log": str(record.with_suffix(".log")), "started_at": 1.0,
            "pid": os.getpid(), "director_dir": "", "done_message_file": "",
            "command_pid": os.getpid(), "command_started": started.start,
        }
        _ = record.write_text(json.dumps(detached))
        for mode in ("death", "shell", "TERM", "INT", "HUP", "parent-exit", "forwarded-empty", "trap", "record-exit"):
            with self.subTest(mode=mode):
                if mode == "parent-exit" and sys.platform != "linux":
                    continue
                script = shell_functions(DIRECT / "verify.sh", "verify_helper") + '''
VERIFY_START_DIR=$1; PY=$2
verify_helper --start
if [[ "$3" == death ]]; then
    helper_pid=$(verify_helper "$4" pid)
    kill -KILL "$helper_pid"
    verify_helper --stdin "$4" recovered <<< 'restored input'
elif [[ "$3" == parent-exit ]]; then
    helper_pid=$(verify_helper "$4" pid)
    sleep "$6" <&"$VERIFY_HELPER_OUTPUT" >&"$VERIFY_HELPER_INPUT" 2>/dev/null &
    printf '%s\\n' "$helper_pid" "$!"
elif [[ "$3" == forwarded-empty ]]; then
    exec 3< <(printf '%s\\0' "" VALUE=forwarded "")
    VERIFY_RESULT_ENVIRONMENT_FD=3 verify_helper "$4" pid
    verify_helper "$4" pid
elif [[ "$3" == trap ]]; then
    program=$4
    trap 'verify_helper "$program" pid' USR1
    exec 3< <(printf '\\0')
    VERIFY_RESULT_ENVIRONMENT_FD=3 verify_helper "$4" trap $$
elif [[ "$3" == record-exit ]]; then
    verify_helper "$1/../agents/detached_runs.py" record-exit "$8" 23 --pid "$7"
    verify_helper "$1/../agents/detached_runs.py" record-exit "$8" 31 --pid "$7"
    cat "$8"
elif [[ "$3" == shell ]]; then
    verify_helper "$5" argument
else
    verify_helper "$5" "$3"
fi
'''
                result = subprocess.run(["bash", "-c", script, "helper-test", str(DIRECT), str(runner),
                                         mode, str(self.program), str(shell), str(TEST_HANG_GUARD_SECS),
                                         str(os.getpid()), str(record)],
                                         env=verify_test_environment(), capture_output=True,
                                        text=True, timeout=TEST_HANG_GUARD_SECS)
                if mode == "death":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    if sys.platform == "linux":
                        ignored = int(runner.with_suffix(".ignored").read_text(), 16)
                        self.assertEqual(ignored & (1 << (signal.SIGPIPE - 1)), 0, "fallback ignores SIGPIPE")
                    output = cast(dict[str, object], json.loads(result.stdout))
                    self.assertEqual((output["args"], output["stdin"]), (["recovered"], "restored input\n"))
                elif mode == "parent-exit":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    helper_pid, holder_pid = map(int, result.stdout.splitlines())
                    try:
                        os.kill(holder_pid, 0)
                        try:
                            descriptor = os.pidfd_open(helper_pid)
                        except ProcessLookupError:
                            pass
                        else:
                            try:
                                exited, _, _ = select.select([descriptor], [], [], TEST_HANG_GUARD_SECS)
                                self.assertTrue(exited, "the helper survived its parent with an open input pipe")
                            finally:
                                os.close(descriptor)
                    finally:
                        try:
                            os.kill(holder_pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                elif mode in ("forwarded-empty", "trap"):
                    self.assertEqual(result.returncode, 0, result.stderr)
                    first, second = map(int, result.stdout.splitlines())
                    self.assertEqual(first, second, "the second call started another Python process")
                elif mode == "record-exit":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    saved = cast(dict[str, object], json.loads(result.stdout))
                    self.assertEqual(saved["exit_code"], 31)
                    self.assertEqual(saved["command_pid"], os.getpid())
                elif mode == "shell":
                    self.assertEqual((result.returncode, result.stdout), (9, "shell:argument\n"))
                else:
                    self.assertEqual((result.returncode, result.stdout), (128 + int(signal.Signals["SIG" + mode]), ""))

    def test_restart_closes_the_killed_helpers_terminal_status(self) -> None:
        script = shell_functions(DIRECT / "verify.sh", "stop_verify_helper", "restart_verify_helper") + r'''
set -eu
verify_helper() { [[ "$1" == --start ]]; }
unset VERIFY_EXIT_STDERR_FD
coproc STATUS_HELPER {
    if [[ -t 2 ]]; then
        printf 'waiting for mac: busy' >&2
    else
        printf 'waiting for mac: busy\n' >&2
    fi
    printf 'ready\n'
    read -r unused
}
VERIFY_HELPER_PID=$STATUS_HELPER_PID
read -r ready <&"${STATUS_HELPER[0]}"
[[ "$ready" == ready ]]
if [[ "$1" == replay ]]; then
    exec 74>&2 2>"$2"
    VERIFY_EXIT_STDERR_FD=74
fi
restart_verify_helper
printf 'next diagnostic\n' >&2
if [[ "$1" == replay ]]; then cat -- "$2" >&74; fi
'''
        for mode in ("pipe", "terminal", "replay"):
            with self.subTest(mode=mode):
                command = ["bash", "-c", script, "helper-test", mode, str(self.root / "diagnostics")]
                if mode == "pipe":
                    result = subprocess.run(command, env=verify_test_environment(), stderr=subprocess.PIPE,
                                            check=False, timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, b"waiting for mac: busy\nnext diagnostic\n")
                    continue
                master, slave = os.openpty()
                with os.fdopen(master, "rb") as terminal, os.fdopen(slave, "wb") as stderr:
                    result = subprocess.run(command, env=verify_test_environment(), stderr=stderr,
                                            check=False, timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(result.returncode, 0)
                    self.assertEqual(terminal.readline(), b"waiting for mac: busy\r\n")
                    self.assertEqual(terminal.readline(), b"next diagnostic\r\n")

    def test_a_group_signal_leaves_the_helper_running(self) -> None:
        script = shell_functions(DIRECT / "verify.sh", "verify_helper") + '''
VERIFY_START_DIR=$1; PY=$2
verify_helper --start
verify_helper "$3" pid
for signal_name in TERM INT HUP; do kill -s "$signal_name" "$VERIFY_HELPER_PID"; done
verify_helper "$3" pid
verify_helper "$3" child-term
'''
        result = subprocess.run(["bash", "-c", script, "helper-test", str(DIRECT), sys.executable,
                                 str(self.program)], env=verify_test_environment(),
                                capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        before, after, child_term = result.stdout.splitlines()
        self.assertEqual(after, before, "the helper must keep running after the signals")
        self.assertEqual(child_term, "True", "a child of a helper call must keep the default TERM action")

    def test_stdin_end_closes_the_helper_and_the_callers_output(self) -> None:
        process = self.start_helper()
        _ = self.request(process, "end", "payload", "done")
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual((process.returncode, output, errors), (0, b"", b""))
        script = shell_functions(DIRECT / "verify.sh", "verify_helper") + '''
VERIFY_START_DIR=$1; PY=$2
verify_helper --start
verify_helper "$3" pid
'''
        caller = subprocess.run(["bash", "-c", script, "helper-test", str(DIRECT), sys.executable,
                                 str(self.program)], env=verify_test_environment(), capture_output=True, text=True,
                                timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(caller.returncode, 0, caller.stderr)
        self.assertGreater(int(caller.stdout), 0)


if __name__ == "__main__":
    _ = unittest.main()
