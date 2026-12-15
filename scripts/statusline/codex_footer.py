"""Serve the shared status line as a Codex MCP resource."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import TypedDict, cast

from scripts.lib import conf, conf_reads, user_zone
from scripts.production import staff
from scripts.statusline import assignment
from scripts.whoami.agent_accounts import codex_home_role_label

SERVER = "local-statusline"
URI = "ui://local-statusline/footer"
STATE = "com.openai/codex-statusline-state"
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


class FooterPayload(TypedDict):
    session_id: str
    cwd: str
    model: dict[str, str]
    effort: dict[str, str]
    context_window: dict[str, int]
    rate_limits: dict[str, dict[str, object]]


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


def readable_file(path: Path) -> Path:
    return path if path.is_file() and os.access(path, os.R_OK) else Path(os.devnull)


@conf_reads.without_recording()
def render(state: dict[str, object]) -> dict[str, object]:
    payload = footer_payload(state)
    footer = assignment.read_footer(dict(payload), payload["cwd"], staff.record_path(),
                                    mode=assignment.FooterMode.LOCAL_READ_ONLY)
    account_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    account = codex_home_role_label(account_home)
    colors = readable_file(conf.path("statusline"))
    labels = readable_file(Path.home() / ".local/state/agent-notes/by-label.json")
    try:
        zone = user_zone.user_zone_name()
    except (ValueError, OSError, conf.Unusable):
        zone = "America/New_York"
    env = {**os.environ, "TZ": zone}
    if "TZDIR" not in env and Path("/etc/zoneinfo").is_dir():
        env["TZDIR"] = "/etc/zoneinfo"
    # Use the same formatter for the order, colors, thresholds, and reset times.
    result = subprocess.run(
        ["jq", "-nr", "--argjson", "payload", json.dumps(payload), "--arg", "pwd", payload["cwd"],
         "--arg", "account", account, "--slurpfile", "labels", str(labels), "--rawfile", "colors", str(colors),
         *(argument for name, value in footer.fields.items() for argument in ("--arg", name, value)),
         "-f", str(Path(__file__).with_name("statusline.jq"))],
        env=env, capture_output=True, text=True, timeout=0.5, check=False,
    )
    if result.returncode:
        return {"type": "text", "children": ["Status line unavailable"]}
    return {"type": "col", "props": {"gap": 0}, "children": [
        styled_row(row) for row in result.stdout.rstrip("\n").split("\n")
    ]}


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
                tree = render(fields(fields(params.get("_meta")).get(STATE)))
            except (OSError, ValueError, subprocess.SubprocessError):
                tree = {"type": "text", "children": ["Status line unavailable"]}
            return {"contents": [{"uri": URI, "mimeType": "application/json", "text": json.dumps(tree)}]}
        case "resources/read" | "tools/call":
            raise ValueError("Unknown resource or tool")
        case _:
            raise KeyError(method)


def main() -> None:
    for line in sys.stdin.buffer:
        reply: dict[str, object] = {"jsonrpc": "2.0", "id": None}
        try:
            request = fields(cast(object, json.loads(line)))
            method = request.get("method")
            if not isinstance(method, str):
                reply["error"] = {"code": -32600, "message": "Invalid request"}
            elif "id" not in request:
                continue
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


if __name__ == "__main__":
    main()
