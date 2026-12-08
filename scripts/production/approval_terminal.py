"""Verify that an approval comes from a supported Linux terminal session."""

import re
import stat
from dataclasses import dataclass
from os import fstat, getpid, getuid, readlink
from pathlib import Path


_PROC = Path("/proc")
_SHELL = re.compile(r"(?:/nix/store/[^/]+|/usr)?/bin/(?:bash|dash|fish|sh|zsh)")
_SYSTEM_BIN = Path("/run/current-system/sw/bin")
_SYSTEM_PROFILES = Path("/etc/profiles/per-user")
_SSH_PROGRAMS = {b"sshd", b"sshd-session"}
_SSH_SERVICES = {"/system.slice/sshd.service", "/system.slice/ssh.service"}


@dataclass(frozen=True)
class Process:
    entry: Path
    pid: int
    name: bytes
    parent: int
    group: int
    session: int
    tty: int
    foreground: int

    def cgroup(self) -> str:
        for line in (self.entry / "cgroup").read_text().splitlines():
            if line.startswith("0::/"):
                return line[3:]
        raise ValueError("no unified cgroup")

    def executable(self) -> str:
        return readlink(self.entry / "exe")

    def is_root(self) -> bool:
        return any(line.split() == [b"Uid:", b"0", b"0", b"0", b"0"]
                   for line in (self.entry / "status").read_bytes().splitlines())


def _process(proc: Path, pid: int) -> Process:
    if pid <= 1:
        raise ValueError("no terminal parent")
    entry = proc / str(pid)
    header, close, tail = (entry / "stat").read_bytes().rpartition(b")")
    number, opening, name = header.partition(b" (")
    fields = tail.split()
    if not close or not opening or number != str(pid).encode() or len(fields) < 6 or fields[0] in (b"Z", b"X", b"x"):
        raise ValueError("invalid process stat")
    parent, group, session, tty, foreground = (int(field) for field in fields[1:6])
    return Process(entry, pid, name, parent, group, session, tty & 0xffff_ffff, foreground)


def _stdio_matches(tty: int) -> bool:
    for fd in (0, 1, 2):
        info = fstat(fd)
        if not stat.S_ISCHR(info.st_mode) or info.st_rdev != tty:
            return False
    return True


def _ssh_login(proc: Path, leader: Process, scope: str) -> bool:
    parent = _process(proc, leader.parent)
    if leader.name == b"login" and leader.is_root():
        return parent.cgroup() == "/system.slice/tailscaled.service" and parent.is_root()
    if not _SHELL.fullmatch(leader.executable()) or parent.name not in _SSH_PROGRAMS:
        return False
    # OpenSSH can put a user process between the shell and the root monitor.
    for _ in range(2):
        if parent.name not in _SSH_PROGRAMS or parent.cgroup() not in _SSH_SERVICES | {scope}:
            return False
        if parent.is_root():
            return True
        parent = _process(proc, parent.parent)
    return False


def _is_installed_ghostty(provider: Process) -> bool:
    executable = provider.executable()
    for launcher in (_SYSTEM_BIN / "ghostty", *_SYSTEM_PROFILES.glob("*/bin/ghostty")):
        try:
            installed = launcher.resolve(strict=True)
        except FileNotFoundError:
            continue
        if executable in (str(installed), str(installed.with_name(".ghostty-wrapped"))):
            return True
    return False


def _has_user_terminal(proc: Path, pid: int, uid: int) -> bool:
    caller = _process(proc, pid)
    if not caller.tty or caller.group <= 0 or caller.group != caller.foreground or caller.session == pid:
        return False
    if not _stdio_matches(caller.tty):
        return False

    scope = caller.cgroup()
    user = f"/user.slice/user-{uid}.slice"
    desktop = f"{user}/user@{uid}.service/app.slice"
    ghostty_scope = f"{desktop}/app-ghostty-surface-transient-{caller.session}.scope"
    ssh_scope = re.fullmatch(rf"{re.escape(user)}/session-[a-z0-9]+\.scope", scope)
    if scope != ghostty_scope and not ssh_scope:
        return False

    child = caller
    for _ in range(32):
        parent = _process(proc, child.parent)
        if parent.session != caller.session or parent.tty != caller.tty or parent.cgroup() != scope:
            return False
        if parent.pid == caller.session:
            leader = parent
            break
        if not _SHELL.fullmatch(parent.executable()):
            return False
        child = parent
    else:
        return False

    if ssh_scope:
        return _ssh_login(proc, leader, scope)
    if not _SHELL.fullmatch(leader.executable()):
        return False
    provider = _process(proc, leader.parent)
    return (provider.tty == 0 and provider.cgroup() == f"{desktop}/app-com.mitchellh.ghostty.service"
            and _is_installed_ghostty(provider))


def is_user_terminal() -> bool:
    """Require a foreground terminal from Ghostty or a system SSH login."""
    try:
        return _has_user_terminal(_PROC, getpid(), getuid())
    except (OSError, ValueError):
        return False
