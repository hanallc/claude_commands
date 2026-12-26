"""Test memory feed render."""
from __future__ import annotations
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
import ctypes
from dataclasses import dataclass
import functools
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from typing import IO, ClassVar, cast, override
import unittest
from unittest import mock

from scripts.lib import build_folders, test_hang_guard
from scripts.lib.process_group import run_process_group
from scripts.lib.socket_test_support import browser_socket_environment
from scripts.lib.testing_folders import prepare_test_runs_parent, test_run_folder
from scripts.message.session_send_test_support import forbid_real_sender


def setUpModule() -> None:
    forbid_real_sender()


FIXTURE_MACHINE = "fixture"
# The text of memory_page_proof.mjs when Chrome closes its debugger.
LOST_DEBUGGER = "Chrome debugger connection closed"


@functools.cache
def node_executable() -> str:
    """Find node once for the module. Each glob of /nix/store costs about 15 ms of CPU."""
    return shutil.which("node") or str(next(Path("/nix/store").glob("*nodejs*/bin/node")))


def end_with_this_thread() -> Callable[[], None]:
    """Return a fork hook that ends the child with SIGKILL when the thread that starts it ends.

    PR_SET_PDEATHSIG follows the starting thread, so the caller starts the child from the main thread.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    parent = os.getpid()

    def set_death_signal() -> None:
        # A parent that died before prctl already gave the child to another process; the child ends at once.
        if cast(int, libc.prctl(1, signal.SIGKILL, 0, 0, 0)) != 0 or os.getppid() != parent:
            os._exit(1)

    return set_death_signal


@dataclass(frozen=True)
class HeldChrome:
    """A Chrome that chrome_debugger holds, with the messages that it wrote."""
    address: str
    process: subprocess.Popen[str]
    messages: list[str]
    drain: threading.Thread

    def report(self, proof: str) -> str:
        """Add the state and the messages of Chrome to the output of a failed proof.

        A Chrome that closes its debugger is about to end, so wait for its exit status and its last messages.
        """
        if LOST_DEBUGGER in proof:
            with suppress(subprocess.TimeoutExpired):
                _ = self.process.wait(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                self.drain.join(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        status = self.process.poll()
        state = "still runs" if status is None else f"ended with status {status}"
        return f"{proof}\nThe shared Chrome {state}. Its messages:\n{''.join(self.messages)}"


@contextmanager
def chrome_debugger() -> Generator[HeldChrome]:
    """Hold one headless Chrome and give its debugger address.

    Chrome lives no longer than the process that starts it: it stays in that process's group, so a group stop
    reaches it, and its parent death signal ends it when that process dies. Its folders stay under
    TMPDIR, so a stopped run leaves nothing outside its own folder. Only its sockets use the
    short browser socket folder, which the next sweep removes after a stopped run.
    """
    names = ("google-chrome-stable", "google-chrome", "chromium")
    executable = os.environ.get("CHROME") or next((found for name in names if (found := shutil.which(name))), "")
    if not executable:
        raise AssertionError("No Chrome browser found. Set CHROME or put google-chrome-stable, google-chrome, or chromium on PATH.")
    with (tempfile.TemporaryDirectory(prefix="builds-page-chrome-") as profile,
          browser_socket_environment() as environment,
          subprocess.Popen([executable, "--headless", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                            "--no-first-run", "--disable-extensions", "--disable-background-networking",
                            "--remote-debugging-port=0", f"--user-data-dir={Path(profile) / 'profile'}", "about:blank"],
                           env=environment, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace",
                           preexec_fn=end_with_this_thread() if sys.platform == "linux" else None) as chrome):
        errors: IO[str] | None = chrome.stderr
        assert errors is not None
        output: list[str] = []
        # Read the rest of stderr until Chrome exits, so a full pipe never blocks Chrome.
        drain = threading.Thread(target=output.extend, args=(errors,), daemon=True)
        # A Chrome that gives no address ends after this time, so the read below also ends.
        start_limit = threading.Timer(test_hang_guard.TEST_HANG_GUARD_SECS, chrome.kill)
        start_limit.start()
        try:
            for line in errors:
                output.append(line)
                if match := re.search(r"DevTools listening on (ws://\S+)", line):
                    break
            else:
                raise AssertionError("Chrome closed before its debugger started.\n" + "".join(output))
            start_limit.cancel()
            drain.start()
            yield HeldChrome(match[1], chrome, output, drain)
        finally:
            start_limit.cancel()
            chrome.terminate()
            try:
                _ = chrome.wait(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
            except subprocess.TimeoutExpired:
                chrome.kill()
                raise
            if drain.is_alive():
                drain.join(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)


def shared_chrome_debugger(case: type[unittest.TestCase]) -> HeldChrome:
    """Start one headless Chrome for the class. Each proof opens its own tab."""
    return case.enterClassContext(chrome_debugger())


def hold_proof_chrome() -> None:
    """Hold the run folder and the Chrome of a proof that starts by hand, until the proof ends.

    Report the exit status and messages of Chrome if the proof loses the debugger connection.
    The proof keeps the other end of stdin, so a killed proof also ends Chrome and removes the folders.
    The next run removes the folders if this process itself is killed.
    Node does not pass the hold of a copy run to this process, so the run folder is never inside a numbered copy.
    """
    parent = prepare_test_runs_parent(Path(__file__).resolve().parents[2], inside_copy=False)
    with test_run_folder(parent) as folder, chrome_debugger() as chrome:
        print(json.dumps([str(folder), chrome.address]), flush=True)
        proof = sys.stdin.read()
        if LOST_DEBUGGER in proof:
            print(chrome.report(proof), file=sys.stderr, flush=True)


class BuildsPageProofFixture(unittest.TestCase):
    chrome: ClassVar[HeldChrome]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.chrome = shared_chrome_debugger(cls)

    def run_page_proof(self, *, gate: bool, mode: str | None = None,
                       kill_cell: str = "") -> tuple[Path, dict[str, object]]:
        from scripts.lib.build_copies_test_support import write_private_build_roots
        from scripts.lint.memory_test_support import write_config_fixture

        source = Path(__file__).resolve()
        executable = node_executable()
        proof = source.with_name("memory_page_proof.mjs")
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="builds-page-proof-")))
        command = [executable, str(proof), *(["--gate"] if gate else []), str(directory)]
        if mode is not None:
            command.append(mode)
        if kill_cell:
            command.append(kill_cell)
        environment = {**os.environ, "PYTHON": sys.executable, "PAGE_PROOF_FIXTURE": str(page_proof_fixture()),
                       "CHROME_DEBUGGER": self.chrome.address}
        for setting in ("MEMORY_PAGE_SHOT", "SWAP_BEFORE_PAGE", "STEADY_BASELINE"):
            _ = environment.pop(setting, None)
        write_private_build_roots(directory / "build_folders.conf", directory, FIXTURE_MACHINE)
        _ = write_config_fixture(directory / "review_links.conf")
        _ = write_config_fixture(directory / "user_zone.conf")
        try:
            result = run_process_group(command,
                env={**environment, "CONF_DIR": str(directory), "TMPDIR": str(directory)},
                timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        except subprocess.TimeoutExpired as stopped:
            # The proof names its open DevTools requests on the guard's stop; the failure keeps that text.
            self.fail(self.chrome.report(f"{stopped}\n{stopped.stdout or ''}{stopped.stderr or ''}"))
        if result.returncode != 0:
            self.fail(self.chrome.report(f"exit status {result.returncode}\n{result.stdout}{result.stderr}"))
        verdict = cast(dict[str, object], json.loads(result.stdout.splitlines()[-1]))
        self.assertIs(verdict.get("pass"), True)
        return directory, verdict


_page_proof_fixture: list[Path] = []


def page_proof_fixture() -> Path:
    """Build the browser proof fixture once for this module; each proof run copies it."""
    from scripts.lib.build_copies_test_support import write_private_build_roots
    from scripts.lint.memory_test_support import write_config_fixture

    if not _page_proof_fixture:
        folder = Path(tempfile.mkdtemp(prefix="builds-page-fixture-"))
        unittest.addModuleCleanup(shutil.rmtree, folder, ignore_errors=True)
        write_private_build_roots(folder / "build_folders.conf", folder, FIXTURE_MACHINE)
        _ = write_config_fixture(folder / "review_links.conf")
        builder = ("import sys; from pathlib import Path; "
                   "from scripts.build_queue.test_memory_hover import write_page_proof_fixture; "
                   "write_page_proof_fixture(Path(sys.argv[1]))")
        result = subprocess.run([sys.executable, "-c", builder, str(folder)], cwd=Path(__file__).resolve().parents[2],
            env={**os.environ, "HOME": str(folder), "CONF_DIR": str(folder), "HERDR_BIN": "/nonexistent/herdr"},
            capture_output=True, text=True, check=False, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        if result.returncode:
            raise AssertionError("The browser proof fixture failed:\n" + result.stdout + result.stderr)
        unittest.addModuleCleanup(_page_proof_fixture.clear)
        _page_proof_fixture.append(folder)
    return _page_proof_fixture[0]


def needs_all_page_proof_views(repo: Path) -> bool:
    """Use all views when the checkout lease shows nightly work."""
    try:
        lease = cast(object, json.loads(build_folders.lease_path(repo).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return False
    return isinstance(lease, dict) and cast(dict[str, object], lease).get("work") == "test-nightly"


class HeldChromeTests(unittest.TestCase):
    def test_a_chrome_that_ends_reports_its_status_and_its_messages(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            chrome = Path(directory) / "chrome"
            _ = chrome.write_text("""#!/bin/sh
echo 'DevTools listening on ws://127.0.0.1:1/browser' >&2
echo 'fixture crash' >&2
printf 'invalid \\377 byte\\n' >&2
sleep 1
echo 'last message' >&2
kill -KILL $$
""", encoding="utf-8")
            chrome.chmod(0o755)
            with mock.patch.dict(os.environ, {"CHROME": str(chrome)}), chrome_debugger() as held:
                self.assertEqual(held.address, "ws://127.0.0.1:1/browser")
                report = held.report(LOST_DEBUGGER)
            self.assertIn(f"The shared Chrome ended with status -{signal.SIGKILL.value}.", report)
            self.assertIn("fixture crash\n", report)
            self.assertIn("last message\n", report)


class BuildsPageProofTests(BuildsPageProofFixture):
    def test_only_a_nightly_lease_selects_all_page_proof_views(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory) / "checkout"
            checkout.mkdir()
            lease = build_folders.lease_path(checkout)
            self.assertFalse(needs_all_page_proof_views(checkout))
            _ = lease.write_text(json.dumps({"work": "test-all"}), encoding="utf-8")
            self.assertFalse(needs_all_page_proof_views(checkout))
            _ = lease.write_text(json.dumps({"work": "test-nightly"}), encoding="utf-8")
            self.assertTrue(needs_all_page_proof_views(checkout))

    def test_builds_page_renders_the_queue_and_tooltips_in_chrome(self) -> None:
        all_views = needs_all_page_proof_views(Path(__file__).resolve().parents[2])
        directory, verdict = self.run_page_proof(gate=not all_views)
        self.assertEqual(verdict.get("views"), 6 if all_views else 1)
        self.assertEqual(list(directory.glob("*.png")), [])
        for report in ("proof.json", "steady-refresh.json"):
            self.assertFalse((directory / report).exists())
