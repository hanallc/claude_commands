"""Recover resources from a Verify process that ended during a wait."""

from __future__ import annotations

from contextlib import suppress
import fcntl
import json
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import sys
import tempfile
from typing import cast

if __name__ == "__main__":
    with open(Path(__file__).resolve().parents[1] / "lib/package_root.py") as package_root:
        exec(package_root.read(), {"__file__": package_root.name})

from scripts.lib.boot_identity import boot_identity
from scripts.lib.process_start import STANDARD_PROCESS_READ_BUDGET, Started, Unreadable, process_start, ps_read_timeout

FIELDS = (
    "call", "owner", "start", "kind", "job", "group", "runner", "target", "settings", "repository",
    "folder", "phase_session", "tree", "step_record", "step_state", "token_waiter", "temp",
    "board", "slot", "mac_result", "exit_diagnostics",
)


def state_directory() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state / "verify" / "waits"


def check_directory(directory: Path) -> None:
    result = directory.lstat()
    if not stat.S_ISDIR(result.st_mode) or result.st_uid != os.getuid() or result.st_mode & 0o077:
        raise ValueError(f"{directory}: the Verify wait directory is not private")


def current_boot() -> str:
    return boot_identity() if sys.platform == "linux" else ""


def current_start(pid: str) -> str:
    if not pid:
        return ""
    value = process_start(int(pid))
    if isinstance(value, Unreadable):
        raise ValueError(f"cannot read process {pid}: {value.reason}")
    return value.start if isinstance(value, Started) else ""


def save(words: list[str]) -> Path:
    if len(words) != len(FIELDS):
        raise ValueError("invalid Verify wait fields")
    data: dict[str, str] = dict(zip(FIELDS, words, strict=True))
    call = data["call"]
    if not call.startswith("v") or call != Path(call).name:
        raise ValueError("invalid Verify call id")
    if not data["start"] or current_start(data["owner"]) != data["start"]:
        raise ValueError("the Verify wait owner changed")
    data["boot"] = current_boot()
    data["host"] = os.uname().nodename
    for key in ("job", "group", "runner"):
        data[f"{key}_start"] = current_start(data[key])
    if data["exit_diagnostics"]:
        data["exit_diagnostics"] = str(Path(data["exit_diagnostics"]).absolute())
    for key in ("folder", "tree", "temp", "mac_result", "exit_diagnostics"):
        if data[key]:
            with suppress(FileNotFoundError):
                entry = Path(data[key]).lstat()
                data[f"{key}_device"], data[f"{key}_inode"] = str(entry.st_dev), str(entry.st_ino)
    data["wait_ids"] = "\n".join(sorted(phase_wait_ids(Path(data["folder"])))) if data["folder"] else ""
    directory = state_directory()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_directory(directory)
    record = directory / f"{call}.json"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, prefix=".wait-",
                                     delete=False) as staged:
        stage = Path(staged.name)
        try:
            json.dump(data, staged)
            staged.flush()
            os.replace(stage, record)
        finally:
            stage.unlink(missing_ok=True)
    return record


def stop_process(data: dict[str, str], key: str, *, group: bool = False) -> bool:
    start = data[f"{key}_start"]
    if not start:
        return True
    pid_text = data[key]
    if current_start(pid_text) != start:
        return True
    pid = int(pid_text)
    if pid <= 1:
        raise ValueError("invalid Verify child PID")
    from scripts.lib.process_group import send_process_group

    if sys.platform == "linux":
        try:
            descriptor = os.pidfd_open(pid)
        except ProcessLookupError:
            return True
        try:
            if current_start(pid_text) != start:
                return True
            if group:
                if os.getpgid(pid) != pid:
                    raise ValueError(f"Verify process group {pid} changed")
                send_process_group(pid, signal.SIGTERM)
            else:
                signal.pidfd_send_signal(descriptor, signal.SIGTERM)
            readable, _, _ = select.select([descriptor], [], [], ps_read_timeout(STANDARD_PROCESS_READ_BUDGET))
            return bool(readable)
        except ProcessLookupError:
            return True
        finally:
            os.close(descriptor)
    with suppress(ProcessLookupError):
        if current_start(pid_text) != start:
            return True
        if group:
            if os.getpgid(pid) != pid:
                raise ValueError(f"Verify process group {pid} changed")
            send_process_group(pid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    return current_start(pid_text) != start


def phase_wait_paths(folder: Path) -> list[Path]:
    return sorted((*folder.glob("phase-wait.*"), *folder.glob("phase-close.*")))


def phase_wait_ids(folder: Path) -> set[str]:
    ids: set[str] = set()
    for path in phase_wait_paths(folder):
        with suppress(FileNotFoundError):
            value = path.read_text().strip()
            if value:
                ids.add(value)
    return ids


def finish_phase_waits(folder: Path | None, data: dict[str, str]) -> None:
    ids = set(data["wait_ids"].splitlines())
    if folder is not None:
        ids.update(phase_wait_ids(folder))
    for wait_id in sorted(ids):
        if not data["phase_session"]:
            raise ValueError("the Verify wait has no progress history session")
        result = subprocess.run(
            [sys.executable, str(Path(__file__).with_name("progress_history.py")), "finish-wait",
             "--session-dir", data["phase_session"], "--wait-id", wait_id],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, check=False)
        if result.returncode:
            raise ValueError(f"cannot close progress wait {wait_id}")
    if folder is not None:
        for path in phase_wait_paths(folder):
            path.unlink(missing_ok=True)


def release_mac_claims(data: dict[str, str], folder: Path | None) -> None:
    reservation = folder / "ssh-reservation.identity" if folder is not None else None
    has_reservation = reservation is not None and reservation.is_file()
    if not (has_reservation or (data["runner_start"] and data["target"])):
        return
    from scripts.mac_test import claim_state, eligibility, mac_test

    def release(target: str, settings: str, owner: claim_state.ClaimProcessOwner,
                claim_id: claim_state.ClaimIdentity | None = None) -> None:
        paths = claim_state.state_paths(target)
        if not paths.directory.is_dir():
            return
        for path in claim_state.claim_files(paths):
            claim = claim_state.read_run(path)
            if not isinstance(claim, dict) or not owner.matches(claim):
                continue
            identity = claim_state.claim_identity(claim)
            if claim_id is not None and identity != claim_id:
                continue
            repository = eligibility.repository_identity(Path(data["repository"]))
            if not isinstance(repository, eligibility.KnownRepository):
                raise ValueError("cannot identify the repository for Mac claim release")
            result = mac_test.release_exact_claims(
                paths, owner.pid, identity, settings, remote_work=mac_test.EndStoppedWork(repository),
                expected_owner=owner)
            if isinstance(result, mac_test.ClaimReleaseRefused):
                raise ValueError(result.reason)

    if data["runner_start"] and data["target"]:
        release(data["target"], data["settings"], claim_state.ClaimProcessOwner(int(data["runner"]), data["runner_start"]))
    if has_reservation and reservation is not None:
        claim_id, episode, attempt, _ = reservation.read_text().rstrip("\n").split("\t")
        target, settings = reservation.with_name("ssh-reservation").read_text().rstrip("\n").split("\t", 1)
        release(target, settings, claim_state.ClaimProcessOwner(int(data["owner"]), data["start"]),
                claim_state.ClaimIdentity(claim_id, episode, attempt))


def remove_step(data: dict[str, str]) -> None:
    if not data["step_record"] or not data["step_state"]:
        return
    from scripts.direct.step_record import recorded_caller

    record, state = Path(data["step_record"]), Path(data["step_state"])
    try:
        values = cast(object, json.loads(record.read_text()))
    except FileNotFoundError:
        return
    if recorded_caller(values, data["call"]) != (int(data["owner"]), data["start"]):
        raise ValueError("the Verify step record changed")
    record.unlink()
    state.unlink(missing_ok=True)


def recorded_path(data: dict[str, str], key: str) -> tuple[Path, os.stat_result] | None:
    value = data.get(key)
    if not value:
        return None
    path = Path(value)
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return None
    identity = str(entry.st_dev), str(entry.st_ino)
    return (path, entry) if identity == (data.get(f"{key}_device"), data.get(f"{key}_inode")) else None


def release_board_token(data: dict[str, str]) -> None:
    if not data["board"] or not data["slot"]:
        return
    result = subprocess.run(
        ["bash", str(Path(__file__).with_name("board.sh")), "release", data["board"], data["slot"], "cargo",
         "--stopped-pid", data["owner"]],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, check=False)
    if result.returncode:
        raise ValueError("cannot release the stopped Verify call's cargo token")


def prune(data: dict[str, str], boot: str) -> bool:
    if data["host"] != os.uname().nodename:
        return False
    same_boot = data["boot"] == boot
    if same_boot and current_start(data["owner"]) == data["start"]:
        return False
    if same_boot:
        if data["group"]:
            key, group = "group", True
        elif data["runner"]:
            key, group = "runner", False
        else:
            key, group = "job", True
        if not stop_process(data, key, group=group):
            raise ValueError(f"Verify child {data[key]} is still stopping")
    wait_folder = recorded_path(data, "folder")
    folder = wait_folder[0] if wait_folder is not None else None
    release_mac_claims(data, folder)
    finish_phase_waits(folder, data)
    remove_step(data)
    release_board_token(data)
    if data["token_waiter"]:
        waiter = data["token_waiter"]
        for suffix in ("", ".superseded", ".again", ".again.superseded"):
            Path(waiter + suffix).unlink(missing_ok=True)
    mac_result = recorded_path(data, "mac_result")
    if mac_result is not None:
        path, entry = mac_result
        if stat.S_ISDIR(entry.st_mode):
            path.rmdir()
        else:
            path.unlink()
    from scripts.lib.build_folders import remove_build_folder

    for name in ("tree", "temp", "folder"):
        saved = recorded_path(data, name)
        if saved is not None:
            path, entry = saved
            if not remove_build_folder(path, wait=False, expected=entry):
                raise ValueError(f"cannot remove the Verify {name} folder")
    diagnostics = recorded_path(data, "exit_diagnostics")
    if diagnostics is not None:
        path, entry = diagnostics
        if stat.S_ISREG(entry.st_mode):
            path.unlink(missing_ok=True)
    return True


def sweep() -> None:
    directory = state_directory()
    if not directory.exists():
        return
    check_directory(directory)
    boot = current_boot()
    for path in sorted(directory.glob("v*.json")):
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor, encoding="utf-8") as stream:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                original = os.fstat(stream.fileno())
                current = path.stat()
                if (original.st_dev, original.st_ino) != (current.st_dev, current.st_ino):
                    continue
                data = cast(object, json.load(stream))
                if not isinstance(data, dict) or not all(isinstance(value, str) for value in
                        cast(dict[object, object], data).values()):
                    raise ValueError("invalid Verify wait record")
                fields = cast(dict[str, str], data)
                if path.name != f"{fields['call']}.json":
                    raise ValueError("the Verify call does not match the wait record")
                if prune(fields, boot):
                    path.unlink()
        except FileNotFoundError:
            continue
        except (KeyError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            reason = " ".join(str(error).split())
            print(f"verify.sh: cannot recover wait {path.name}: {reason}", file=sys.stderr)


def main(arguments: list[str]) -> int:
    try:
        match arguments:
            case ["create-fifo", path]:
                os.mkfifo(path, 0o600)
            case ["save", *words]:
                print(save(words))
            case ["sweep"]:
                sweep()
            case _:
                return 2
    except (OSError, ValueError) as error:
        print(f"verify.sh: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
