"""Check scripts/lib/wait.sh: its results, its stop and its memory during a wait."""
from pathlib import Path
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from scripts.lib import waits

# The longest time a test waits for the shell. A stop test uses a 3 second interval: a stop that does not end
# the pause takes two intervals, which is more than this limit.
SETTLE_LIMIT_S = 5.0


def memory_kb(pid: int) -> int:
    """Read Pss plus swap in kB from smaps_rollup."""
    total = 0
    for line in Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines():
        name, _, rest = line.partition(":")
        if name in ("Pss", "Swap"):
            total += int(rest.split()[0])
    return total


def children(pid: int) -> list[int]:
    found: list[int] = []
    for task in Path(f"/proc/{pid}/task").iterdir():
        found += [int(child) for child in (task / "children").read_text().split()]
    return found


# The signals that wait.sh traps. A signal sent before its trap is set ends the shell.
STOP_SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)


def traps_set(pid: int) -> bool:
    """Return True when the shell catches each stop signal (SigCgt in /proc status)."""
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        name, _, value = line.partition(":")
        if name == "SigCgt":
            caught = int(value, 16)
            return all(caught >> (number - 1) & 1 for number in STOP_SIGNALS)
    return False


def paused(pid: int) -> bool:
    """Return True when the shell has its traps and sleeps in its read with no child process."""
    status = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return status[0] == "S" and not children(pid) and traps_set(pid)


class WaitShellTests(unittest.TestCase):
    def make_folder(self) -> Path:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return Path(folder.name)

    def start(self, *arguments: str) -> subprocess.Popen[str]:
        process = subprocess.Popen(["bash", str(waits.WAIT_SHELL), *arguments], stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True)
        self.addCleanup(process.kill)
        self.addCleanup(lambda: process.stdout.close() if process.stdout else None)
        return process

    def sleeper(self) -> int:
        """Start a sleep that is not a child of the test, so its end needs no wait by the test."""
        started = subprocess.run(["bash", "-c", "sleep 60 >/dev/null 2>&1 & echo $!"], capture_output=True, text=True,
                                 check=True)
        pid = int(started.stdout)
        self.addCleanup(lambda: subprocess.run(["kill", str(pid)], capture_output=True, check=False))
        return pid

    def end(self, pid: int) -> None:
        os.kill(pid, signal.SIGKILL)

    def settle(self, pid: int) -> None:
        deadline = time.monotonic() + SETTLE_LIMIT_S
        while not paused(pid):
            if time.monotonic() > deadline:
                self.fail("The wait shell did not reach its pause")
            time.sleep(0.05)

    def test_a_wait_stays_within_the_memory_limit_and_starts_no_python(self) -> None:
        folder = self.make_folder()
        target = self.sleeper()
        log = folder / "run.log"
        _ = log.write_text("first\n")
        wait = self.start("--interval", "0.2", "--pid", str(target), "--follow", str(log))
        self.settle(wait.pid)
        limit = waits.wait_memory_limit_kb()
        used = memory_kb(wait.pid)
        self.assertLessEqual(used, limit, f"wait.sh uses {used} kB; waits.conf wait_memory_limit_kb={limit}")
        self.assertNotIn("python", Path(f"/proc/{wait.pid}/cmdline").read_bytes().decode())
        self.assertEqual(children(wait.pid), [])
        self.end(target)
        out, _ = wait.communicate(timeout=SETTLE_LIMIT_S)
        self.assertEqual((wait.returncode, out), (0, "first\n"))

    def test_finish_replaces_the_shell_with_the_same_pid(self) -> None:
        folder = self.make_folder()
        target = self.sleeper()
        log = folder / "run.log"
        finish = f"{sys.executable} -c 'import os; print(os.getpid(), os.environ[\"WAIT_END\"])'"
        wait = self.start("--interval", "0.1", "--pid", str(target), "--follow", str(log), "--finish", finish)
        self.settle(wait.pid)
        with log.open("a") as stream:
            _ = stream.write("one\ntwo")
        self.end(target)
        out, _ = wait.communicate(timeout=SETTLE_LIMIT_S)
        self.assertEqual(out, f"one\ntwo\n{wait.pid} ended\n")

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process state")
    def test_a_zombie_pid_ends_the_wait(self) -> None:
        startup = self.make_folder() / "bash-env"
        # Keep the pause helper alive so its exit cannot make Bash reap the zombie.
        _ = startup.write_text("""
function : {
    if (( BASH_SUBSHELL )); then
        exec {fixture_write}>&-
        IFS= read -r -u "$fixture_read" _
    fi
}
""")
        fixture = """
import os
from pathlib import Path
import sys

child = os.fork()
if child == 0:
    os._exit(0)
os.waitid(os.P_PID, child, os.WEXITED | os.WNOWAIT)
state = Path(f"/proc/{child}/stat").read_text().rsplit(") ", 1)[1].split()[0]
assert state == "Z", state
print("child state Z", flush=True)
read_fd, write_fd = os.pipe()
os.set_inheritable(read_fd, True)
os.set_inheritable(write_fd, True)
os.environ.update(BASH_ENV=sys.argv[2], fixture_read=str(read_fd), fixture_write=str(write_fd))
os.execvp("bash", ["bash", sys.argv[1], "--pid", str(child), "--interval", "0.05",
                   "--finish", 'echo "$WAIT_END"'])
"""
        try:
            result = subprocess.run([sys.executable, "-c", fixture, str(waits.WAIT_SHELL), str(startup)],
                                    capture_output=True, text=True, timeout=SETTLE_LIMIT_S, check=False)
        except subprocess.TimeoutExpired as error:
            self.fail(f"wait.sh did not run --finish before the guard. Output: {error.stdout!r}")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "child state Z\nended\n", ""))

    def test_a_stop_runs_the_stop_command_and_waits_for_the_end(self) -> None:
        target = self.sleeper()
        wait = self.start("--interval", "3", "--pid", str(target), "--on-stop", f"kill {target}",
                          "--finish", "echo \"$WAIT_END\"")
        self.settle(wait.pid)
        wait.terminate()
        out, _ = wait.communicate(timeout=SETTLE_LIMIT_S)
        self.assertEqual((wait.returncode, out), (0, "stopped TERM\n"))
        self.assertFalse(Path(f"/proc/{target}").exists() and "sleep" in Path(f"/proc/{target}/comm").read_text())

    def test_a_stop_with_no_finish_exits_128_plus_the_signal(self) -> None:
        for number, status in zip(STOP_SIGNALS, (129, 130, 143), strict=True):
            with self.subTest(signal=number.name):
                target = self.sleeper()
                wait = self.start("--interval", "3", "--pid", str(target), "--on-stop", f"kill {target}")
                self.settle(wait.pid)
                wait.send_signal(number)
                _ = wait.communicate(timeout=SETTLE_LIMIT_S)
                self.assertEqual(wait.returncode, status)

    def test_a_stop_during_argument_parsing_runs_the_stop_command(self) -> None:
        startup = self.make_folder() / "stop-during-parse"
        for number in STOP_SIGNALS:
            with self.subTest(signal=number.name):
                name = number.name.removeprefix("SIG")
                # Send the signal at the first argument shift, before the pause pipe opens.
                hook = f'if [[ $BASH_COMMAND == "shift 2" ]]; then trap - DEBUG; kill -{name} "$BASHPID"; fi'
                _ = startup.write_text(f"trap {shlex.quote(hook)} DEBUG\n")
                result = subprocess.run(
                    ["bash", "-c", 'export BASH_ENV=$1; shift; exec bash "$@"', "bash", str(startup),
                     str(waits.WAIT_SHELL), "--interval", "3", "--step", "false",
                     "--on-stop", 'printf "%s\\n" "$WAIT_END"'],
                    capture_output=True, text=True, timeout=SETTLE_LIMIT_S, check=False,
                )
                self.assertEqual(result.returncode, 128 + number, result.stdout + result.stderr)
                self.assertEqual(result.stdout, f"stopped {name}\n")
                self.assertEqual(result.stderr, "")

    def test_a_step_status_ends_the_wait(self) -> None:
        marker = self.make_folder() / "done"
        step = f"test ! -e {marker}"
        wait = self.start("--interval", "0.1", "--step", step, "--finish", "echo \"$WAIT_END\"")
        time.sleep(0.3)
        self.assertIsNone(wait.poll())
        marker.touch()
        out, _ = wait.communicate(timeout=SETTLE_LIMIT_S)
        self.assertEqual(out, "step 1\n")

    def test_the_stop_command_gets_the_signal_and_a_later_step_keeps_it(self) -> None:
        for number, status in zip(STOP_SIGNALS, (129, 130, 143), strict=True):
            with self.subTest(signal=number.name):
                marker = self.make_folder() / "stopped"
                step = f"test ! -e {marker} || (exit 17)"
                on_stop = f"echo \"on-stop $WAIT_END\"; touch {marker}"
                wait = self.start("--interval", "3", "--step", step, "--on-stop", on_stop)
                self.settle(wait.pid)
                wait.send_signal(number)
                out, _ = wait.communicate(timeout=SETTLE_LIMIT_S)
                name = number.name.removeprefix("SIG")
                self.assertEqual((wait.returncode, out), (status, f"on-stop stopped {name}\n"))

    def test_bad_arguments_exit_2(self) -> None:
        for arguments in (("--interval", "1"), ("--pid", "1"), ("--interval", "1", "--pid", "1", "--other", "x")):
            with self.subTest(arguments=arguments):
                result = subprocess.run(["bash", str(waits.WAIT_SHELL), *arguments], capture_output=True, text=True,
                                        check=False)
                self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    _ = unittest.main()
