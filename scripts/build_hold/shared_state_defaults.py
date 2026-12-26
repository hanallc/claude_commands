"""Paths and stop confirmations shared by build-state owners."""

import os
import re
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Literal

from scripts.lib.atomic_file import write_text_atomic


DEFAULT_HOLDER_DIRECTORY = Path(".local/state/build-hold")
DEFAULT_RELEASE_DIRECTORY = DEFAULT_HOLDER_DIRECTORY.with_name(DEFAULT_HOLDER_DIRECTORY.name + "-release")
DEFAULT_ENFORCER_DIRECTORY = Path(".local/state/build-hold-enforcer")
DEFAULT_TARGET_HOLD_DIRECTORY = Path(".local/state/build-hold-targets")
DEFAULT_PROC_ROOT = Path("/proc")
DEFAULT_ADMISSION_SOCKET = Path("/run/build-admission/build-admission.sock")


StopStatus = Literal["stopped", "not_stopped"]


_target: ContextVar[str] = ContextVar("ssh_hold_target", default="")


@contextmanager
def ssh_hold_target(name: str) -> Generator[None]:
    if name and (name in (".", "..") or Path(name).name != name):
        raise ValueError(f"invalid target name: {name}")
    token = _target.set(name)
    try:
        yield
    finally:
        _target.reset(token)


def hold_target() -> str:
    return _target.get()


def target_directory(name: str) -> Path:
    base = Path(os.environ.get("BUILD_HOLD_DIR", str(Path.home() / DEFAULT_HOLDER_DIRECTORY)))
    return base.with_name(base.name + "-targets") / name


def holder_directory() -> Path:
    if name := hold_target():
        return target_directory(name) / "holders"
    return Path(os.environ.get("BUILD_HOLD_DIR", str(Path.home() / DEFAULT_HOLDER_DIRECTORY)))


def has_holder_file(directory: Path) -> bool:
    try:
        return any(path.is_file() for path in directory.iterdir())
    except FileNotFoundError:
        return False


def release_directory() -> Path:
    if name := hold_target():
        return target_directory(name) / "release"
    explicit = os.environ.get("BUILD_HOLD_RELEASE_DIR")
    if explicit is not None:
        return Path(explicit)
    if "BUILD_HOLD_DIR" not in os.environ:
        return Path.home() / DEFAULT_RELEASE_DIRECTORY
    holders = holder_directory().absolute()
    return holders.with_name(holders.name + "-release")


def stop_confirmation_path(request_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", request_id):
        raise ValueError("invalid stop confirmation ID")
    return release_directory() / "stop-confirmations" / f"{request_id}.txt"


def write_stop_confirmation(path: Path, status: StopStatus) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, status + "\n")


def read_stop_confirmation(request_id: str) -> StopStatus | None:
    try:
        status = stop_confirmation_path(request_id).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    if status == "stopped":
        return "stopped"
    return "not_stopped" if status == "not_stopped" else None
