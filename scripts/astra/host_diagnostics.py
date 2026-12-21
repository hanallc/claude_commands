#!/usr/bin/env python3
"""Serve read-only host diagnostics to a Codex consultation over MCP stdio.

The Codex sandbox gives each command its own PID namespace, so a consultation sees only its own processes.
Codex starts MCP servers outside that sandbox. These tools read the host processes and locks.
No tool writes a file or sends a signal.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import pwd
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TypedDict, cast

SERVER_NAME = "host_diagnostics"
PROTOCOL_VERSION = "2025-06-18"
PROC = Path("/proc")
SCRIPTS = Path(__file__).resolve().parents[1]
# lslocks reads only /proc/locks and the mount table; a longer run means a stuck host.
LSLOCKS_TIMEOUT_SECONDS = 10
LOCK_COLUMNS = ("COMMAND", "PID", "TYPE", "MODE", "M", "PATH")


class ToolText(TypedDict):
    type: str
    text: str


class ToolResult(TypedDict):
    content: list[ToolText]
    isError: bool


class ToolUnavailable(Exception):
    """A tool cannot answer the request."""


def _user(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def _process_line(pid: str, ticks: int, uptime: float, page_kib: int) -> str | None:
    folder = PROC / pid
    try:
        stat = (folder / "stat").read_text(encoding="utf-8", errors="replace")
        command = (folder / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", errors="replace").strip()
        owner = folder.stat().st_uid
    except OSError:
        return None
    name_end = stat.rfind(")")
    fields = stat[name_end + 2:].split()
    state, ppid, start, rss = fields[0], fields[1], int(fields[19]), int(fields[21])
    elapsed = max(0, int(uptime - start / ticks))
    shown = command or "[" + stat[stat.find("(") + 1:name_end] + "]"
    return f"{pid}\t{ppid}\t{_user(owner)}\t{state}\t{elapsed}\t{rss * page_kib}\t{shown}"


def list_processes(arguments: Mapping[str, object]) -> str:
    """List the host processes; an optional match keeps lines whose command contains it."""
    match = arguments.get("match", "")
    if not isinstance(match, str):
        raise ToolUnavailable("match must be a string")
    ticks = os.sysconf("SC_CLK_TCK")
    uptime = float((PROC / "uptime").read_text(encoding="utf-8").split()[0])
    page_kib = os.sysconf("SC_PAGE_SIZE") // 1024
    lines: list[str] = []
    for pid in sorted((entry.name for entry in PROC.iterdir() if entry.name.isdigit()), key=int):
        line = _process_line(pid, ticks, uptime, page_kib)
        if line is not None and match in line.split("\t", 6)[6]:
            lines.append(line)
    return "\n".join(["PID\tPPID\tUSER\tSTATE\tELAPSED_S\tRSS_KIB\tCOMMAND", *lines])


def _process_flocks(pid: int) -> list[str]:
    """Read held locks from the descriptors when changes between /proc/locks pages hide the process."""
    folder = PROC / str(pid)
    try:
        command = (folder / "comm").read_text(errors="replace").removesuffix("\n")
        entries = list((folder / "fdinfo").iterdir())
    except OSError:
        return []
    rows: dict[str, str] = {}
    for entry in entries:
        try:
            for line in entry.read_text(errors="replace").splitlines():
                match line.split():
                    case ["lock:", _, "FLOCK", "ADVISORY", mode, owner, key, "0", "EOF"] if owner == str(pid):
                        path = os.readlink(folder / "fd" / entry.name)
                        # Duplicate descriptors share the same lock.
                        rows[key] = f"{_raw(command)} {pid} FLOCK {mode} 0 {_raw(path)}"
                    case _:
                        continue
        except OSError:
            continue
    return list(rows.values())


def _raw(value: str) -> str:
    return "".join(f"\\x{ord(c):02x}" if c.isspace() or c == "\\" else c for c in value)


def list_locks(arguments: Mapping[str, object]) -> str:
    """List the host file locks with lslocks; an optional pid keeps one process."""
    pid = arguments.get("pid")
    program = shutil.which("lslocks")
    if program is None:
        raise ToolUnavailable("lslocks is not installed")
    command = [program, "--raw", "--noheadings", "--output", ",".join(LOCK_COLUMNS)]
    if pid is not None:
        pid = _pid(pid)
        command += ["--pid", str(pid)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=LSLOCKS_TIMEOUT_SECONDS, check=False)
    if result.returncode:
        raise ToolUnavailable(result.stderr.strip() or f"lslocks exited {result.returncode}")
    rows = result.stdout.splitlines()
    if pid is not None and not any(row.split()[2:3] == ["FLOCK"] for row in rows):
        rows.extend(_process_flocks(pid))
    return "\n".join([" ".join(LOCK_COLUMNS), *rows])


def _pid(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).isdigit() or int(value) <= 0:
        raise ToolUnavailable("pid must be a positive whole number")
    return int(value)


def _read(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8", errors="replace")
    except OSError as error:
        return f"unreadable: {error.strerror}"


def read_process(arguments: Mapping[str, object]) -> str:
    """Show the status, command line and open file links of one host process."""
    folder = PROC / str(_pid(arguments.get("pid")))
    if not folder.is_dir():
        raise ToolUnavailable(f"no process {folder.name}")
    links: list[str] = []
    try:
        names = sorted((entry.name for entry in (folder / "fd").iterdir()), key=int)
    except OSError as error:
        names, links = [], [f"unreadable: {error.strerror}"]
    for name in names:
        try:
            links.append(f"{name} -> {os.readlink(folder / 'fd' / name)}")
        except OSError as error:
            links.append(f"{name}: unreadable: {error.strerror}")
    command = _read(folder / "cmdline").replace("\0", " ").strip()
    return "\n".join(["status:", _read(folder / "status").rstrip("\n"), "", "cmdline:", command, "",
                      "fd links:", *links])


PID_SCHEMA = {"type": "integer", "minimum": 1, "description": "The process id."}
TOOLS: dict[str, tuple[Callable[[Mapping[str, object]], str], str, dict[str, object]]] = {
    "list_processes": (list_processes, "List the host processes: pid, parent, user, state, elapsed seconds, RSS and command.",
                       {"type": "object", "properties": {"match": {
                           "type": "string", "description": "Keep only processes whose command contains this text."}}}),
    "list_locks": (list_locks, "List the host file locks (lslocks): command, pid, type, mode and path.",
                   {"type": "object", "properties": {"pid": PID_SCHEMA}}),
    "read_process": (read_process, "Show /proc/<pid> status, the command line and the open file descriptor links.",
                     {"type": "object", "properties": {"pid": PID_SCHEMA}, "required": ["pid"]}),
}
READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}


def call(name: object, arguments: object) -> ToolResult:
    """Run one tool and return its MCP result."""
    tool = TOOLS.get(name) if isinstance(name, str) else None
    if tool is None:
        return {"content": [{"type": "text", "text": f"unknown tool: {name}"}], "isError": True}
    try:
        text = tool[0](cast(Mapping[str, object], arguments) if isinstance(arguments, dict) else {})
    except (ToolUnavailable, OSError, subprocess.SubprocessError, ValueError) as error:
        return {"content": [{"type": "text", "text": str(error)}], "isError": True}
    return {"content": [{"type": "text", "text": text}], "isError": False}


def answer(message: Mapping[str, object]) -> dict[str, object] | None:
    """Answer one JSON-RPC request; a notification gets no answer."""
    if "id" not in message:
        return None
    method = message.get("method")
    raw_params = message.get("params")
    params: Mapping[str, object] = cast(Mapping[str, object], raw_params) if isinstance(raw_params, dict) else {}
    result: object
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {"protocolVersion": version if isinstance(version, str) else PROTOCOL_VERSION,
                  "capabilities": {"tools": {}}, "serverInfo": {"name": SERVER_NAME, "version": "1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [{"name": name, "description": description, "inputSchema": schema, "annotations": READ_ONLY}
                            for name, (_, description, schema) in TOOLS.items()]}
    elif method == "tools/call":
        result = call(params.get("name"), params.get("arguments"))
    else:
        return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": f"unknown method: {method}"}}
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


def codex_config() -> str:
    """Return the Codex -c setting that starts this server for a consultation."""
    # TOML requires an escape for DEL in a basic string.
    command, script = (json.dumps(str(path), ensure_ascii=False).replace("\x7f", r"\u007f")
                       for path in (SCRIPTS / "lib" / "py", Path(__file__).resolve()))
    return f'mcp_servers.{SERVER_NAME}={{command={command},args=[{script}],default_tools_approval_mode="approve"}}'


def main() -> int:
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            message = cast(object, json.loads(line))
        except json.JSONDecodeError:
            reply: dict[str, object] | None = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            reply = answer(cast(Mapping[str, object], message)) if isinstance(message, dict) else None
        if reply is not None:
            _ = sys.stdout.write(json.dumps(reply) + "\n")
            _ = sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
