"""Serve the shared status line as a Codex MCP resource.

The server holds only the standard library and render_cache.py. It reuses the saved session rows itself and runs
statusline.sh to format them, or to read and save them when they are out of date.
"""
from __future__ import annotations

import json
import os
import re
import select
import sys
import threading
import time

from scripts.statusline import render_cache

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import TypedDict, cast

    class FooterPayload(TypedDict):
        session_id: str
        cwd: str
        model: dict[str, str]
        effort: dict[str, str]
        context_window: dict[str, int]
        rate_limits: dict[str, dict[str, object]]
else:
    FooterPayload = dict
    cast = render_cache.cast

STATUSLINE = os.path.dirname(os.path.abspath(__file__))
SERVER = "local-statusline"
URI = "ui://local-statusline/footer"
STATE = "com.openai/codex-statusline-state"
# The render time limit in statusline.conf, the config file that statusline.sh reads.
RENDER_TIMEOUT_KEY = "codex.render_timeout"
# The reply waits and the retry delay of the background render, also in statusline.conf.
REPLY_WAIT_KEY = "codex.reply_wait_ms"
FIRST_WAIT_KEY = "codex.first_wait_ms"
RETRY_DELAY_KEY = "codex.retry_delay"
UNAVAILABLE: dict[str, object] = {"type": "text", "children": ["Status line unavailable"]}
# L5670: a footer older than its minute ends its first row with a gray age, such as "| 3 min old".
AGE_COLOR = "#808080"
# The row key that statusline.sh gives for each session and folder; the shell alone forms the key.
SAVED_KEYS: dict[tuple[str, str], str] = {}
# The last footer of each session and folder, with the inputs that made it. A read with the same inputs reuses it.
LAST_FOOTERS: dict[tuple[str, str], tuple[str, dict[str, object]]] = {}
# The footer shows times to the minute, and statusline.jq compares stored quota times with the clock.
# The minute is an input, so a reused footer is never older than its minute.
FOOTER_SECONDS = 60
TOOL_NAME = "statusline"
TOOL: dict[str, object] = {
    "name": TOOL_NAME,
    "title": "Local status line",
    "description": "Display the local assignment and usage footer.",
    "inputSchema": {"type": "object", "properties": {}},
    "_meta": {"openai/ui": {"entrypoints": [{"type": "statusline", "resourceUri": URI}]}},
}
SGR = re.compile(r"\x1b\[([0-9;]+)m")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
ANSI_COLORS = ("black", "red", "green", "yellow", "blue", "magenta", "cyan", "white")
BRIGHT_COLORS = ("#808080", "#ff0000", "#00ff00", "#ffff00", "#0000ff", "#ff00ff", "#00ffff", "#ffffff")


def fields(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def text(value: object) -> str:
    return CONTROL.sub(" ", value) if isinstance(value, str) else ""


def quota_windows(account: dict[str, object]) -> dict[str, dict[str, object]]:
    snapshots = account.get("rate_limits")
    if not isinstance(snapshots, list):
        return {}
    for entry in cast(list[object], snapshots):
        snapshot = fields(entry)
        if snapshot.get("limit_id") != "codex":
            continue
        by_duration = {300: "five_hour", 10080: "seven_day"}
        slots = ((fields(snapshot.get("primary_limit")), "five_hour"),
                 (fields(snapshot.get("secondary_limit")), "seven_day"))
        windows: dict[str, dict[str, object]] = {}
        for window, _ in slots:
            duration = window.get("window_minutes")
            if isinstance(duration, int) and duration in by_duration:
                _ = windows.setdefault(by_duration[duration], window)
        for window, name in slots:
            if window and window.get("window_minutes") is None:
                _ = windows.setdefault(name, window)
        return {name: {"used_percentage": window.get("used_percent"), "resets_at": window.get("resets_at")}
                for name, window in windows.items()}
    return {}


def footer_payload(state: dict[str, object]) -> FooterPayload:
    thread = fields(state.get("thread"))
    model = fields(thread.get("model"))
    context = fields(fields(thread.get("usage")).get("context"))
    context_window: dict[str, int] = {}
    for source, target in (("used_tokens", "total_input_tokens"), ("context_window_size", "context_window_size")):
        value = context.get(source)
        if type(value) is int and value >= 0:
            context_window[target] = value
    return FooterPayload(
        session_id=text(thread.get("id")),
        cwd=text(fields(thread.get("workspace")).get("cwd")) or os.getcwd(),
        model={"display_name": text(model.get("display_name"))},
        effort={"level": text(model.get("reasoning_level"))},
        context_window=context_window,
        rate_limits=quota_windows(fields(state.get("account"))),
    )


def rgb_color(channels: tuple[int, int, int]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*channels)


def foreground(code: str) -> str:
    if code.startswith("38;2;"):
        red, green, blue = (int(channel) for channel in code.split(";")[2:])
        return rgb_color((red, green, blue))
    if code.startswith("38;5;"):
        index = int(code.split(";")[2])
        if 16 <= index < 232:
            red, rest = divmod(index - 16, 36)
            green, blue = divmod(rest, 6)
            levels = (0, 95, 135, 175, 215, 255)
            return rgb_color((levels[red], levels[green], levels[blue]))
    if code.isdecimal():
        number = int(code)
        if 30 <= number <= 37:
            return ANSI_COLORS[number - 30]
        if 90 <= number <= 97:
            return BRIGHT_COLORS[number - 90]
    return ""


def styled_row(row: str) -> dict[str, object]:
    children: list[str | dict[str, object]] = []
    color, bold = "", False
    parts = SGR.split(row)
    for span, code in zip(parts[::2], [*parts[1::2], "0"], strict=True):
        span = text(span)
        if span:
            props: dict[str, str | bool] = {}
            if color:
                props["color"] = color
            if bold:
                props["weight"] = "bold"
            children.append({"type": "text", "props": props, "children": [span]} if props else span)
        if code == "0":
            color, bold = "", False
        elif code in ("1", "22"):
            bold = code == "1"
        else:
            color = foreground(code)
    return {"type": "text", "props": {"preserveWhitespace": True}, "children": children}


def config_number(key: str) -> int:
    """Read one positive whole number from the config folder of statusline.sh."""
    folder = os.environ.get("CONF_DIR") or os.path.join(STATUSLINE, "../../config")
    with open(os.path.join(folder, "statusline.conf"), encoding="utf-8") as config:
        for line in config:
            name, separator, value = line.rstrip("\n").partition("=")
            if separator and name == key and value.isdecimal() and int(value) > 0:
                return int(value)
    raise ValueError(f"statusline.conf has no valid {key}")


def render_timeout() -> int:
    return config_number(RENDER_TIMEOUT_KEY)


class Waits:
    """The reply waits in seconds: with a last good footer, before the first footer, and after a failed render."""

    __slots__: tuple[str, ...] = ("reply", "first", "retry")

    def __init__(self, reply: float, first: float, retry: float) -> None:
        self.reply: float = reply
        self.first: float = first
        self.retry: float = retry


def reply_waits() -> Waits:
    return Waits(config_number(REPLY_WAIT_KEY) / 1000, config_number(FIRST_WAIT_KEY) / 1000,
                 config_number(RETRY_DELAY_KEY))


class RenderFailed(Exception):
    """statusline.sh ended with an error status or ran past its time limit."""


class Finished:
    """The exit status and the output of one statusline.sh run."""

    __slots__: tuple[str, ...] = ("returncode", "stdout")

    def __init__(self, returncode: int, stdout: str) -> None:
        self.returncode: int = returncode
        self.stdout: str = stdout


def run_status_line(folder: str, env: dict[str, str], payload: str, key_write: int) -> Finished:
    """Run statusline.sh in the folder, with the key pipe open in the shell.

    List 2924: os.posix_spawnp and select replace the subprocess module, which costs about 1 MB in the provider.
    """
    deadline = time.monotonic() + render_timeout()
    stdin_read, stdin_write = os.pipe()
    stdout_read, stdout_write = os.pipe()
    os.set_inheritable(key_write, True)
    try:
        pid = os.posix_spawnp("sh", [
            "sh", "-c", 'cd "$2" || exit; statusline=$1; . "$statusline/statusline.sh"', "sh", STATUSLINE, folder,
        ], env, file_actions=[
            (os.POSIX_SPAWN_DUP2, stdin_read, 0), (os.POSIX_SPAWN_DUP2, stdout_write, 1),
            (os.POSIX_SPAWN_OPEN, 2, os.devnull, os.O_WRONLY, 0),
        ])
    finally:
        os.set_inheritable(key_write, False)
        os.close(stdin_read)
        os.close(stdout_write)
    try:
        # The payload is far smaller than a pipe buffer, so the write cannot wait for the shell.
        with os.fdopen(stdin_write, "wb") as stdin:
            _ = stdin.write(payload.encode())
    except BrokenPipeError:
        pass
    output = bytearray()
    with os.fdopen(stdout_read, "rb", buffering=0) as stdout:
        while (remaining := deadline - time.monotonic()) > 0 and select.select([stdout], [], [], remaining)[0]:
            chunk = stdout.read(65536)
            if not chunk:
                break
            output += chunk
        else:
            os.kill(pid, 9)
            _ = os.waitpid(pid, 0)
            raise RenderFailed("statusline.sh ran past codex.render_timeout")
    return Finished(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), output.decode(errors="replace"))


def footer_reader(payload: FooterPayload) -> tuple[str, str]:
    """The displayed thread and folder identify the live reader of this MCP connection."""
    folder = payload["cwd"]
    return payload["session_id"], folder if os.path.isdir(folder) else os.getcwd()


def render(state: dict[str, object]) -> dict[str, object]:
    """Reuse the saved rows when they hold; else statusline.sh reads and saves them, as for the Claude footer."""
    payload = footer_payload(state)
    account_home = os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex")
    reader = footer_reader(payload)
    folder = reader[1]
    env = {name: value for name, value in os.environ.items()
           if name not in ("CONF_READ_LOG", "STATUSLINE_FIELDS", "STATUSLINE_KEY_FD")}
    env.update(STATUSLINE_CODEX_HOME=account_home, PWD=folder)
    if reader not in SAVED_KEYS:
        SAVED_KEYS.clear()
        LAST_FOOTERS.clear()
        render_cache.clear_rows()
    rows_file = render_cache.cache_path(payload["session_id"]) if payload["session_id"] else None
    saved = render_cache.fresh_rows(rows_file) if rows_file is not None and reader in SAVED_KEYS else None
    inputs = ""
    if saved is not None and saved.key == SAVED_KEYS[reader]:
        env["STATUSLINE_FIELDS"] = json.dumps(saved.fields)
        # List 2924: the same payload, rows and minute give the same footer, so no shell starts.
        inputs = json.dumps([payload, saved.key, saved.fields, int(time.time()) // FOOTER_SECONDS])
        last = LAST_FOOTERS.get(reader)
        if last is not None and last[0] == inputs:
            return last[1]
    key_read, key_write = os.pipe()
    env["STATUSLINE_KEY_FD"] = str(key_write)
    try:
        result = run_status_line(folder, env, json.dumps(payload), key_write)
    finally:
        os.close(key_write)
        with os.fdopen(key_read, encoding="utf-8") as told:
            key = told.readline().rstrip("\n")
    if key:
        SAVED_KEYS[reader] = key
    if result.returncode:
        raise RenderFailed(result.returncode)
    tree: dict[str, object] = {"type": "col", "props": {"gap": 0}, "children": [
        styled_row(row) for row in result.stdout.rstrip("\n").split("\n")
    ]}
    if inputs:
        LAST_FOOTERS[reader] = (inputs, tree)
    return tree


def age_text(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes} min old" if minutes < 60 else f"{minutes // 60} h old"


def aged(tree: dict[str, object], seconds: float) -> dict[str, object]:
    """Add the gray age to the end of the first row when the footer is older than its minute (L5670)."""
    rows = tree.get("children")
    if seconds < FOOTER_SECONDS or tree.get("type") != "col" or not isinstance(rows, list) or not rows:
        return tree
    rows = cast(list[object], rows)
    first = fields(rows[0])
    spans = first.get("children")
    if not isinstance(spans, list):
        return tree
    mark: dict[str, object] = {"type": "text", "props": {"color": AGE_COLOR}, "children": [f" | {age_text(seconds)}"]}
    return {**tree, "children": [{**first, "children": [*cast(list[object], spans), mark]}, *rows[1:]]}


class FooterRefresh:
    """Render footers in one background thread, so that a read never waits longer than its reply wait.

    L5670: a render can run up to codex.render_timeout. Codex stops its reads after its own time limit, so a slow
    render must not hold the reply. A read gets the newest footer of its reader; a failed render keeps that footer.
    """

    def __init__(self, render: Callable[[dict[str, object]], dict[str, object]]) -> None:
        self.render: Callable[[dict[str, object]], dict[str, object]] = render
        self.changed: threading.Condition = threading.Condition()
        self.pending: tuple[int, dict[str, object], Waits] | None = None
        self.asked: int = 0
        self.finished: int = 0
        # The reader, its newest good footer, and the monotonic time of that footer's render.
        self.good: tuple[tuple[str, str], dict[str, object], float] | None = None
        self.retry_at: float = 0.0
        self.worker: threading.Thread | None = None

    def footer(self, reader: tuple[str, str]) -> dict[str, object] | None:
        if self.good is None or self.good[0] != reader:
            return None
        return aged(self.good[1], time.monotonic() - self.good[2])

    def read(self, state: dict[str, object]) -> dict[str, object]:
        waits = reply_waits()
        reader = footer_reader(footer_payload(state))
        with self.changed:
            self.asked += 1
            ticket = self.asked
            self.pending = (ticket, state, waits)
            if self.worker is None:
                self.worker = threading.Thread(target=self.run, name="footer-render", daemon=True)
                self.worker.start()
            self.changed.notify_all()
            # A render that waits for its retry time cannot finish within the wait.
            if time.monotonic() >= self.retry_at:
                wait = waits.reply if self.footer(reader) is not None else waits.first
                _ = self.changed.wait_for(lambda: self.finished >= ticket, timeout=wait)
            tree = self.footer(reader)
        return tree if tree is not None else UNAVAILABLE

    def next_state(self) -> tuple[int, dict[str, object], Waits]:
        with self.changed:
            while True:
                _ = self.changed.wait_for(lambda: self.pending is not None)
                delay = self.retry_at - time.monotonic()
                if delay <= 0 and self.pending is not None:
                    pending, self.pending = self.pending, None
                    return pending
                _ = self.changed.wait(max(delay, 0))

    def run(self) -> None:
        while True:
            ticket, state, waits = self.next_state()
            try:
                tree: dict[str, object] | None = self.render(state)
            except (OSError, ValueError, RenderFailed):
                tree = None
            with self.changed:
                if tree is None:
                    self.retry_at = time.monotonic() + waits.retry
                else:
                    self.good = (footer_reader(footer_payload(state)), tree, time.monotonic())
                    self.retry_at = 0.0
                self.finished = ticket
                self.changed.notify_all()


FOOTERS = FooterRefresh(render)


def respond(method: str, params: dict[str, object]) -> dict[str, object]:
    match method:
        case "initialize":
            return {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": SERVER, "version": "1.0"},
            }
        case "ping":
            return {}
        case "tools/list":
            return {"tools": [TOOL]}
        case "tools/call" if params.get("name") == TOOL_NAME:
            return {"content": [{"type": "text", "text": f"The status line resource is {URI}."}]}
        case "resources/list":
            return {"resources": [{"name": "footer", "uri": URI, "mimeType": "application/json"}]}
        case "resources/templates/list":
            return {"resourceTemplates": []}
        case "resources/read" if params.get("uri") == URI:
            try:
                tree = FOOTERS.read(fields(fields(params.get("_meta")).get(STATE)))
            except (OSError, ValueError):
                tree = UNAVAILABLE
            return {"contents": [{"uri": URI, "mimeType": "application/json", "text": json.dumps(tree)}]}
        case "resources/read" | "tools/call":
            raise ValueError("Unknown resource or tool")
        case _:
            raise KeyError(method)


def answer(line: bytes) -> None:
    reply: dict[str, object] = {"jsonrpc": "2.0", "id": None}
    try:
        request = fields(cast(object, json.loads(line)))
        method = request.get("method")
        if not isinstance(method, str):
            reply["error"] = {"code": -32600, "message": "Invalid request"}
        elif "id" not in request:
            return
        else:
            reply["id"] = request["id"]
            reply["result"] = respond(method, fields(request.get("params")))
    except json.JSONDecodeError:
        reply["error"] = {"code": -32700, "message": "Parse error"}
    except KeyError:
        reply["error"] = {"code": -32601, "message": "Method not found"}
    except ValueError:
        reply["error"] = {"code": -32602, "message": "Invalid parameters"}
    print(json.dumps(reply), flush=True)


def main() -> None:
    for line in sys.stdin.buffer:
        answer(line)
        del line


if __name__ == "__main__":
    main()
