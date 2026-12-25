"""The parts of a validation run that work in the box: the page server, the browser and the scripted role."""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Generator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TypedDict, cast, override

from scripts.lib import conf
from scripts.lib.process_failure import failure_detail
from scripts.list_copy import manifest
from scripts.list_copy.box import BOX_ADDRESS, INSTALLED, LIBRARY, OUTBOX, REPORT, SEND_OUTCOME
from scripts.production import record_store, staff
from scripts.review_links.browser_test_support import MarionetteFirefox

PY = INSTALLED / "scripts/lib/py"
LIST_TOOL = INSTALLED / "scripts/production/the_list.py"
SERVER = INSTALLED / "scripts/review_links/serve.py"
# The browser asks for the library address of the page. The box has no network, so the request goes to this server.
LIBRARY_RULE = """
const [address, file] = arguments;
const observer = {observe(subject) {
  const channel = subject.QueryInterface(Ci.nsIHttpChannel);
  if (channel.URI.spec === address) channel.redirectTo(Services.io.newURI(file));
}};
Services.obs.addObserver(observer, 'http-on-modify-request');
"""


class OutboxLine(TypedDict):
    time: float
    program: str
    arguments: list[str]
    text: str
    answer: str


def outbox() -> list[OutboxLine]:
    """Read what the programs in the box would have sent."""
    return [cast(OutboxLine, json.loads(line)) for line in OUTBOX.read_text(encoding="utf-8").splitlines()]


def answer_sends(outcome: str) -> None:
    """Set the outcome line of the next sends, such as `failed 3`. An empty text lets them succeed."""
    if outcome:
        _ = SEND_OUTCOME.write_text(outcome, encoding="utf-8")
    else:
        SEND_OUTCOME.unlink(missing_ok=True)


@dataclass(frozen=True)
class ScriptedRole:
    """One staff member that runs the agent tools with its own session identity and no model."""
    row: staff.StaffRow

    def tool(self, *arguments: str, program: Path = LIST_TOOL) -> subprocess.CompletedProcess[str]:
        """Run one agent tool as this role. A refused command raises its message."""
        result = subprocess.run([str(PY), str(program), *arguments], stdin=subprocess.DEVNULL, capture_output=True,
                                env={**os.environ, "CLAUDE_CODE_SESSION_ID": self.row.current_session},
                                text=True, timeout=conf.read(manifest.CONFIG).number("tool_limit_seconds"), check=False)
        if result.returncode:
            raise RuntimeError(f"{program.name} {arguments[0]} ended with {result.returncode}: {failure_detail(result)}")
        return result


@contextmanager
def sends_with(outcome: str) -> Generator[None]:
    """Give each send in this block the outcome. The sends always succeed again after it."""
    answer_sends(outcome)
    try:
        yield
    finally:
        answer_sends("")


@dataclass(frozen=True)
class ToolStart:
    """One start of a tool. A refused start keeps the words of the tool. `errors` is the stderr of a start that ended with 0."""
    output: str
    refusal: str
    errors: str = ""


def start_tool(role: ScriptedRole, arguments: Sequence[str], *, program: Path) -> ToolStart:
    try:
        done = role.tool(*arguments, program=program)
        return ToolStart(done.stdout.strip(), "", done.stderr.strip())
    except RuntimeError as error:
        return ToolStart("", str(error))


def start_together(role: ScriptedRole, starts: Sequence[Sequence[str]], *, program: Path = LIST_TOOL
                   ) -> tuple[ToolStart, ...]:
    """Start each command at one time and wait for all of them."""
    ready = threading.Barrier(len(starts))

    def run(arguments: Sequence[str]) -> ToolStart:
        _ = ready.wait()
        return start_tool(role, arguments, program=program)

    with ThreadPoolExecutor(len(starts)) as workers:
        return tuple(workers.map(run, starts))


def proof_roles() -> tuple[ScriptedRole, ScriptedRole]:
    """Select the List producer and the unit from the copied staff file."""
    snapshot = staff.local_snapshot()
    producer = record_store.list_keeper_row(conf.read("console"), snapshot)
    if not producer.current_session:
        raise ValueError("The List producer in the copy needs a session.")
    for unit in sorted(staff.active(snapshot, "unit"), key=lambda row: row.id):
        if not unit.current_session or isinstance(unit.exited, staff.Exited) or isinstance(unit.paused, staff.Paused):
            continue
        parent = snapshot.parent_of(unit)
        if (parent and parent.kind == "showrunner" and isinstance(parent.doc, (staff.LiveDoc, staff.WrappedDoc))
                and parent.doc.path.is_file()):
            return ScriptedRole(producer), ScriptedRole(unit)
    raise ValueError("The copy has no suitable unit. The unit needs a session and must not be paused or exited. "
                     + "The copy must contain the production document of its parent showrunner.")


class PageServer:
    """The real page server on the copy. It can stop and start again, as after a restart."""

    def __init__(self) -> None:
        self.address: str = f"http://{BOX_ADDRESS}:{conf.read('review_links').whole('server_port')}"
        self.log: Path = REPORT / "server.log"
        self.process: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        with self.log.open("ab") as log:
            self.process = subprocess.Popen([str(PY), str(SERVER)], stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        deadline = time.monotonic() + conf.read(manifest.CONFIG).number("server_start_seconds")
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                break
            try:
                with cast(Generator[None], urllib.request.urlopen(self.address + "/console/", timeout=5)):  # pyright: ignore[reportGeneralTypeIssues]
                    return
            except urllib.error.HTTPError:
                return
            except OSError:
                time.sleep(0.2)
        raise RuntimeError("the page server did not start:\n" + self.log.read_text(errors="replace")[-4000:])

    def stop(self) -> None:
        if self.process is not None:
            self.process.kill()
            _ = self.process.wait()
            self.process = None

    def __enter__(self) -> PageServer:
        self.start()
        return self

    def __exit__(self, *_error: object) -> None:
        self.stop()


class _LibraryFile(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        content = (LIBRARY / "file").read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/javascript")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        _ = self.wfile.write(content)

    @override
    def log_message(self, format: str, *args: object) -> None:
        del format, args


@contextmanager
def box_browser(folder: Path) -> Generator[MarionetteFirefox]:
    """Open the browser of the box. It answers the library address from the file and reaches only this box."""
    server = ThreadingHTTPServer((BOX_ADDRESS, 0), _LibraryFile)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        folder.mkdir()
        browser = MarionetteFirefox(folder)
        try:
            _ = browser.command("Marionette:SetContext", {"value": "chrome"})
            address = (LIBRARY / "address").read_text(encoding="utf-8")
            _ = browser.script(LIBRARY_RULE, [address, f"http://{BOX_ADDRESS}:{server.server_port}/library.js"])
            _ = browser.command("Marionette:SetContext", {"value": "content"})
            yield browser
        finally:
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
