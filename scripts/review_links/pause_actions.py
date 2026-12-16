"""Run the agents command and report its progress to the console."""
from __future__ import annotations

import json
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Literal, Required, TypedDict, cast
from uuid import uuid4

from scripts.agents.staff_record import valid_staff_id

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

    def start(self, request: Request) -> str:
        with self._lock:
            if self._current:
                raise PauseBusy("A pause or resume command is already active.")
            identity = uuid4().hex
            self._current = identity
            if len(self._jobs) >= 32:
                del self._jobs[next(iter(self._jobs))]
            self._jobs[identity] = {"state": "running", "progress": None, "members": {}}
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
 const read=async response=>{
  const data=await response.json().catch(()=>({}));
  if(!response.ok) throw new Error(data.reason || 'The agents command failed.');
  return data;
 };
 const {id}=await read(await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},
                                         body:JSON.stringify(fields),signal:AbortSignal.timeout(15000)}));
 for(;;){
  const result=await read(await fetch(path+'?id='+encodeURIComponent(id),
                                      {cache:'no-store',signal:AbortSignal.timeout(15000)}));
  receive(result);
  if(result.state==='failed') throw new Error(result.reason || 'The agents command failed.');
  if(result.state==='done') return result;
  await new Promise(resolve=>setTimeout(resolve,250));
 }
}
"""
