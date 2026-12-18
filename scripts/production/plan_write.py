#!/usr/bin/env python3
"""Serve plan edits for one Codex designer over MCP stdio."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import stat
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from scripts.astra import astra_work
from scripts.lib import atomic_file, file_lock

SERVER_NAME = "plan_write"
PROTOCOL_VERSION = "2025-06-18"


def _tool(name: str, description: str, *fields: str) -> dict[str, object]:
    properties = {field: {"type": "string"} for field in ("path", *fields)}
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": list(properties), "additionalProperties": False}}


TOOLS = [
    _tool("edit_plan", "Replace one unique passage in a listed plan. Use an absolute path.", "old_text", "new_text"),
    _tool("write_plan", "Create or replace a complete listed plan. Use an absolute path.", "text"),
]


def _check_path(path: Path) -> None:
    if path.resolve() != path or path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError("Use a canonical path without symbolic links.")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("The plan must be a regular file with one link.")


def _text(arguments: Mapping[str, object], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str):
        raise ValueError(f"Supply {key} as text.")
    return value


def _write(folder: Path, name: object, arguments: Mapping[str, object]) -> int:
    job = astra_work.read_document_job(folder)
    if not isinstance(job.outcome, astra_work.JobStillRunning):
        raise ValueError("The job has finished.")
    if job.brief.role != "designer" or job.profile.family != "codex":
        raise ValueError("Only a Codex designer can write plans.")
    value = _text(arguments, "path")
    path = Path(value)
    if not path.is_absolute() or value != str(path) or value not in job.brief.plan_paths:
        raise ValueError("Use an absolute path from the saved plan list.")
    _check_path(path)
    if name == "edit_plan":
        old = _text(arguments, "old_text")
        if not old:
            raise ValueError("old_text is empty.")
        original = path.read_bytes().decode("utf-8")
        start = original.find(old)
        if start < 0:
            raise ValueError("old_text has no match.")
        if original.find(old, start + 1) >= 0:
            raise ValueError("old_text has more than one match.")
        text = original.replace(old, _text(arguments, "new_text"), 1)
    elif name == "write_plan":
        text = _text(arguments, "text")
    else:
        raise ValueError("Unknown plan tool.")
    size = len(text.encode("utf-8"))
    atomic_file.write_text_atomic(path, text, before_replace=lambda: _check_path(path))
    return size


def call(folder: Path, name: object, arguments: object) -> dict[str, object]:
    fields: Mapping[str, object] = cast(Mapping[str, object], arguments) if isinstance(arguments, dict) else {}
    try:
        with file_lock.exclusive(folder / "document-job.lock"):
            size = _write(folder, name, fields)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        reason = f"{fields.get('path', '<missing path>')}: {error}"
        return {"content": [{"type": "text", "text": " ".join(reason.splitlines())}], "isError": True}
    return {"content": [{"type": "text", "text": f"Wrote {size} bytes."}], "isError": False}


def answer(folder: Path, message: Mapping[str, object]) -> dict[str, object] | None:
    """Answer a JSON-RPC request. Ignore notifications."""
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
        result = {"tools": TOOLS}
    elif method == "tools/call":
        result = call(folder, params.get("name"), params.get("arguments"))
    else:
        return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": f"unknown method: {method}"}}
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


def codex_config(folder: Path) -> str:
    """Start the required writer for this job."""
    script = Path(__file__).resolve()
    command, server, job = (json.dumps(str(path), ensure_ascii=False).replace("\x7f", r"\u007f")
                            for path in (script.parents[1] / "lib" / "py", script, folder))
    return f'mcp_servers.{SERVER_NAME}={{command={command},args=[{server},{job}],required=true,default_tools_approval_mode="approve"}}'


def main() -> int:
    if len(sys.argv) != 2:
        return 2
    folder = Path(sys.argv[1])
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            message = cast(object, json.loads(line))
        except json.JSONDecodeError:
            reply: dict[str, object] | None = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            reply = answer(folder, cast(Mapping[str, object], message)) if isinstance(message, dict) else None
        if reply is not None:
            _ = sys.stdout.write(json.dumps(reply) + "\n")
            _ = sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
