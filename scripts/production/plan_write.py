#!/usr/bin/env python3
"""Serve plan edits and staff messages for one Codex job over MCP stdio."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import stat
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from scripts.astra import astra_work
from scripts.lib import atomic_file, file_lock
from scripts.message import address, session_send
from scripts.production import staff
from scripts.production.development_roles import base_kind, document_job_caller_kind

SERVER_NAME = "plan_write"
PROTOCOL_VERSION = "2025-06-18"


def _tool(name: str, description: str, *fields: str, **flags: bool) -> dict[str, object]:
    properties: dict[str, dict[str, object]] = {field: {"type": "string"} for field in fields}
    for flag, default in flags.items():
        properties[flag] = {"type": "boolean", "default": default}
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": list(fields), "additionalProperties": False}}


TOOLS = [
    _tool("edit_plan", "Replace one unique passage in a listed plan. Use an absolute path.", "path", "old_text", "new_text"),
    _tool("write_plan", "Create or replace a complete listed plan. Use an absolute path.", "path", "text"),
]
MESSAGE_TOOL = _tool("send_message", "Send a message to a producer, showrunner or unit by staff name or ID.",
                     "to", "text", urgent=False)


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
    if job.brief.role == "reviewer" and job.profile.family == "codex":
        require_producer_job(job, staff.snapshot(), "Only a Codex designer can write plans.")
    elif job.profile.family != "codex":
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


def producer_job(job: astra_work.DocumentJob, caller_kind: staff.Kind) -> bool:
    return (isinstance(job.outcome, astra_work.JobStillRunning) and job.profile.family == "codex"
            and base_kind(caller_kind) == "producer")


def require_producer_job(job: astra_work.DocumentJob, record: staff.StaffSnapshot,
                         refusal: str = "Only a job that a producer started can use this tool.") -> None:
    """Require an active Codex job that a producer started."""
    if not isinstance(job.outcome, astra_work.JobStillRunning):
        raise ValueError("The job has finished.")
    if job.profile.family != "codex":
        raise ValueError("This tool requires a Codex job.")
    caller = record.rows_by_id.get(staff.StaffId(job.brief.caller))
    if caller is None or not producer_job(job, caller.kind):
        raise ValueError(refusal)


def _message_job(folder: Path) -> tuple[astra_work.DocumentJob, staff.StaffSnapshot]:
    record = staff.snapshot()
    with file_lock.exclusive(folder / "document-job.lock"):
        job = astra_work.read_document_job(folder)
    require_producer_job(job, record)
    return job, record


def _recipient(record: staff.StaffSnapshot, target: str) -> staff.StaffRow:
    if address.reserved_recipient(target):
        raise ValueError(f"The address {target} is reserved.")
    if record.completeness is staff.StaffCompleteness.INCOMPLETE:
        raise ValueError("The staff record is incomplete.")
    matches = [row for row in record.rows if target in (row.id, row.name) and row in staff.active(record, row.kind)]
    if not matches:
        raise ValueError(f"Unknown staff name or ID: {target}")
    if len(matches) != 1:
        raise ValueError(f"Ambiguous staff name: {target}. Use a staff ID.")
    row = matches[0]
    if not document_job_caller_kind(row.kind):
        raise ValueError(f"Cannot send to a {base_kind(row.kind)}. Choose a producer, showrunner or unit.")
    return row


def _send_message(folder: Path, fields: Mapping[str, object]) -> str:
    job, record = _message_job(folder)
    if not isinstance(job.launch, astra_work.DocumentJobClient) or not job.launch.native_id.strip():
        raise ValueError("The job has no native ID.")
    urgent = fields.get("urgent", False)
    if not isinstance(urgent, bool):
        raise ValueError("Supply urgent as a boolean.")
    row = _recipient(record, _text(fields, "to"))
    command = session_send.send_argv(
        "--to", row.id, "--recipient-kind", row.kind, "--from", job.name, "--text", _text(fields, "text"),
        urgent=urgent, python_interpreter=session_send.PYTHON_LAUNCHER)
    env = session_send.notice_environment()
    env["CODEX_THREAD_ID"] = job.launch.native_id
    _ = env.pop("CLAUDE_CODE_SESSION_ID", None)
    done = subprocess.run(command, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
    lines = (done.stdout or done.stderr).splitlines()
    if not lines:
        raise ValueError(f"send.py returned no output (exit {done.returncode}).")
    if done.returncode:
        raise ValueError(lines[0])
    return lines[0]


def call(folder: Path, name: object, arguments: object) -> dict[str, object]:
    fields: Mapping[str, object] = cast(Mapping[str, object], arguments) if isinstance(arguments, dict) else {}
    try:
        if name == "send_message":
            text = _send_message(folder, fields)
        else:
            with file_lock.exclusive(folder / "document-job.lock"):
                size = _write(folder, name, fields)
            text = f"Wrote {size} bytes."
    except Exception as error:
        reason = str(error) if name == "send_message" else f"{fields.get('path', '<missing path>')}: {error}"
        return {"content": [{"type": "text", "text": " ".join(reason.splitlines())}], "isError": True}
    return {"content": [{"type": "text", "text": text}], "isError": False}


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
        try:
            # The launcher holds the job lock while the client discovers its tools.
            require_producer_job(astra_work.read_document_job(folder), staff.snapshot())
        except Exception:
            result = {"tools": TOOLS}
        else:
            result = {"tools": [*TOOLS, MESSAGE_TOOL]}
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
