"""Run the agents command and report its progress to the console."""
from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Literal, Required, TypedDict, cast
from uuid import uuid4

from scripts.agents.remote import local_machine
from scripts.agents.staff_record import valid_staff_id
from scripts.herdr import worker_panes
from scripts.production import staff
from scripts.review_links import send_hold

PATH = "/console/pause-actions.json"
SCRIPTS = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Request:
    verb: Literal["pause", "resume"]
    target: str

    @classmethod
    def read(cls, fields: object) -> Request:
        if not isinstance(fields, dict):
            raise ValueError("Select one pause action.")
        data = cast(dict[str, object], fields)
        verb, target = data.get("verb"), data.get("target")
        if data.keys() != {"verb", "target"} or verb not in ("pause", "resume"):
            raise ValueError("Select one pause action.")
        if not isinstance(target, str) or not valid_staff_id(target):
            raise ValueError("Select a staff member.")
        return cls(verb, target)

    def argv(self) -> list[str]:
        why = ["--why", "nate: pause from the org chart"] if self.verb == "pause" else []
        return [str(SCRIPTS / "lib/py"), str(SCRIPTS / "agents/shutdown.py"), self.verb, self.target, *why, "--progress"]


def workers_stopped(row: staff.StaffRow, record: staff.StaffSnapshot) -> bool:
    children = record.children(row.id, "worker")
    if not children:
        return True
    machine = staff.member_machine(row)
    if machine and machine.split(".", 1)[0].casefold() != local_machine().split(".", 1)[0].casefold():
        # Only the remote command can confirm the stops on that machine.
        return False
    stopped = {state.row.id for state in worker_panes.observe(row.id, record)
               if isinstance(state, (worker_panes.ClosedWorker, worker_panes.StoppedWorker))}
    return all(child.id in stopped for child in children)


class PauseBusy(ValueError):
    """A command already changes the pause state."""


class Progress(TypedDict):
    name: str
    done: int
    total: int
    member: str
    running: bool


class Status(TypedDict, total=False):
    state: Required[Literal["running", "done", "failed"]]
    progress: Progress | None
    members: dict[str, bool]
    reason: str


class PauseActions:
    def __init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._current: str = ""
        self._jobs: dict[str, Status] = {}

    def _reserve(self, identity: str) -> None:
        if self._current:
            raise PauseBusy("A pause or resume command is already active.")
        self._current = identity
        if len(self._jobs) >= 32:
            del self._jobs[next(iter(self._jobs))]
        self._jobs[identity] = {"state": "running", "progress": None, "members": {}}

    def replay_with_progress(self, replay: send_hold.Replay) -> send_hold.Replay:
        """Run the admitted command in the hold thread. Keep progress available during the command."""
        def apply(path: str, headers: Mapping[str, str], body: bytes) -> send_hold.HoldReplayOutcome:
            if path != PATH:
                return replay(path, headers, body)
            identity = headers[send_hold.REQUEST_HEADER]
            request = Request.read(cast(object, json.loads(body)))
            with self._lock:
                self._reserve(identity)
            self._run(identity, request)
            with self._lock:
                result = self._jobs[identity]
            return send_hold.HeldResponse(200, "application/json", json.dumps(result).encode())

        return apply

    def start(self, request: Request) -> str:
        with self._lock:
            identity = uuid4().hex
            self._reserve(identity)
            worker = threading.Thread(target=self._run, args=(identity, request), name="Agents pause action", daemon=True)
            try:
                worker.start()
            except (OSError, RuntimeError):
                self._current = ""
                del self._jobs[identity]
                raise
            return identity

    def status(self, identity: str) -> Status | None:
        with self._lock:
            job = self._jobs.get(identity)
            return job.copy() if job is not None else None

    def _run(self, identity: str, request: Request) -> None:
        code = 1
        lines: list[str] = []
        members: dict[str, bool] = {}
        error = ""
        try:
            with subprocess.Popen(request.argv(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, errors="replace",
                                  start_new_session=True) as process:
                assert process.stdout is not None
                for raw in cast(IO[str], process.stdout):
                    line = raw.strip()
                    if not line.startswith("pause-progress "):
                        lines.append(line)
                        if len(lines) > 20:
                            del lines[0]
                        continue
                    progress = cast(Progress, json.loads(line.removeprefix("pause-progress ")))
                    if member := progress["member"]:
                        members[member] = progress["running"]
                    with self._lock:
                        self._jobs[identity].update(progress=progress, members=members.copy())
                code = process.wait()
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as failure:
            error = str(failure)
        finally:
            with self._lock:
                job = self._jobs[identity]
                if code:
                    reason = error or next((line for line in reversed(lines) if line), f"agents exited {code}.")
                    job.update(state="failed", reason=reason)
                else:
                    job.update(state="done")
                self._current = ""


SCRIPT = r"""
async function pauseAction(fields,receive=()=>{}){
 const path='/console/pause-actions.json';
 const person=document.querySelector('[data-staff-id="'+CSS.escape(fields.target)+'"] .org-name');
 const read=async response=>{
  const data=await response.json().catch(()=>({}));
  if(!response.ok) throw new Error(data.reason || 'The agents command failed.');
  return data;
 };
 const response=await heldFetch.setting(path,{slot:'pause/'+fields.target,method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify(fields),buttonName:fields.verb==='pause' ? 'Pause' : 'Resume',
  itemName:person?.textContent.trim() || document.title,hasWords:false,
  onPending:result=>{if(result.progress) receive(result);return false;}});
 const result=await read(response);
 receive(result);
 if(result.state==='failed') throw new Error(result.reason || 'The agents command failed.');
 return result;
}
"""
