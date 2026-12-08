"""Test terminal approval with process fixtures."""

import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import final, override
from unittest import mock

from scripts.lib import machines
from scripts.production import approval_terminal, production_lifecycle
from scripts.production.production_doc import Refusal


_UID = 1000
_USER = "/user.slice/user-1000.slice"
_APP = f"{_USER}/user@1000.service/app.slice"
_GHOSTTY = f"{_APP}/app-com.mitchellh.ghostty.service"
_SURFACE = f"{_APP}/app-ghostty-surface-transient-30.scope"
_LOGIN = f"{_USER}/session-188.scope"
_TTY = os.makedev(136, 31)
_HOME_MACHINE = "fixture-linux"
_REFUSAL = rf"Run it in a Ghostty window that you open, or in your ssh login to {_HOME_MACHINE}\. A herdr or tmux pane is refused\."


@final
class ApprovalTerminalTests(unittest.TestCase):
    proc: Path = Path()

    @override
    def setUp(self) -> None:
        _ = self.enterContext(mock.patch.object(machines, "workstations", return_value=(
            machines.Workstation("fixture-laptop", "darwin", ()), machines.Workstation(_HOME_MACHINE, "linux", ()),
        )))
        self.proc = Path(self.enterContext(tempfile.TemporaryDirectory())) / "proc"
        self.proc.mkdir()
        self._process(40, 30, 30, _SURFACE, "python3")
        self._process(30, 20, 30, _SURFACE, "zsh")
        self._process(20, 10, 20, _GHOSTTY, ".ghostty-wrapped", tty=0)
        package = self.proc.with_name("bin")
        package.mkdir()
        (package / "ghostty").touch()
        self._set_executable(20, package / ".ghostty-wrapped")
        _ = self.enterContext(mock.patch.object(approval_terminal, "_PROC", self.proc))
        _ = self.enterContext(mock.patch.object(approval_terminal, "_SYSTEM_BIN", package))
        _ = self.enterContext(mock.patch.object(approval_terminal, "_SYSTEM_PROFILES", self.proc.with_name("profiles")))
        _ = self.enterContext(mock.patch.object(approval_terminal, "getpid", return_value=40))
        _ = self.enterContext(mock.patch.object(approval_terminal, "getuid", return_value=_UID))
        _ = self.enterContext(mock.patch.object(
            approval_terminal, "fstat", return_value=SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=_TTY)))

    def _process(self, pid: int, parent: int, session: int, scope: str, name: str,
                 *, tty: int = _TTY, uid: int = _UID, foreground: int = 40) -> None:
        entry = self.proc / str(pid)
        entry.mkdir(exist_ok=True)
        _ = (entry / "stat").write_text(f"{pid} ({name}) S {parent} {pid} {session} {tty} {foreground} 0\n")
        _ = (entry / "cgroup").write_text(f"0::{scope}\n")
        _ = (entry / "status").write_text(f"Uid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
        self._set_executable(pid, Path(f"/nix/store/fixture-{name}/bin/{name}"))

    def _set_executable(self, pid: int, target: Path) -> None:
        executable = self.proc / str(pid) / "exe"
        executable.unlink(missing_ok=True)
        executable.symlink_to(target)

    def test_accepts_a_foreground_shell_in_a_ghostty_surface(self) -> None:
        with mock.patch.dict(os.environ, clear=True):
            production_lifecycle.require_approval_terminal()

    def test_accepts_a_tailscale_ssh_login(self) -> None:
        self._process(40, 35, 30, _LOGIN, "python3")
        self._process(35, 30, 30, _LOGIN, "zsh")
        self._process(30, 20, 30, _LOGIN, "login", uid=0)
        self._process(20, 10, 20, "/system.slice/tailscaled.service", "tailscaled", tty=0, uid=0)
        self.assertTrue(approval_terminal.is_user_terminal())

    def test_accepts_an_openssh_login_with_a_root_monitor(self) -> None:
        self._process(40, 30, 30, _LOGIN, "python3")
        self._process(30, 20, 30, _LOGIN, "zsh")
        self._process(20, 10, 20, _LOGIN, "sshd-session", tty=0)
        self._process(10, 1, 10, "/system.slice/sshd.service", "sshd-session", tty=0, uid=0)
        self.assertTrue(approval_terminal.is_user_terminal())
        self._process(10, 1, 10, "/system.slice/sshd.service", "sshd-session", tty=0)
        self.assertFalse(approval_terminal.is_user_terminal())

    def test_refuses_a_service_manager_pty(self) -> None:
        service = f"{_APP}/run-approval.service"
        self._process(40, 30, 30, service, "python3")
        self._process(30, 10, 30, service, "zsh")
        self._process(10, 1, 10, f"{_USER}/user@1000.service/init.scope", "systemd", tty=0)
        self.assertFalse(approval_terminal.is_user_terminal())

    def test_refuses_a_user_service_with_a_terminal_surface_name(self) -> None:
        self._process(20, 10, 20, f"{_USER}/user@1000.service/init.scope", "systemd", tty=0)
        self.assertFalse(approval_terminal.is_user_terminal())

    def test_refuses_a_provider_with_a_ghostty_name_and_an_unrelated_executable(self) -> None:
        self._process(20, 10, 20, _GHOSTTY, ".ghostty-wrapped", tty=0)
        self.assertFalse(approval_terminal.is_user_terminal())

    def test_environment_cannot_supply_ancestry_or_remove_an_agent_parent(self) -> None:
        other = shutil.copytree(self.proc, self.proc.with_name("environment-proc"), symlinks=True)
        self._process(40, 35, 30, _SURFACE, "python3")
        for name in ("claude", "codex", "node"):
            with self.subTest(program=name):
                self._process(35, 30, 30, _SURFACE, name)
                with mock.patch.dict(os.environ, {"HERDR_PROC": str(other), "SSH_TTY": "/dev/pts/31",
                                                 "TERM_PROGRAM": "ghostty"}, clear=True):
                    with self.assertRaisesRegex(Refusal, rf"^approve-move: {_REFUSAL}$"):
                        production_lifecycle.require_approval_terminal()

    def test_staff_environment_still_refuses_a_verified_terminal(self) -> None:
        for variable in ("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID", "CLAUDECODE"):
            with (self.subTest(variable=variable), mock.patch.dict(os.environ, {variable: "fixture"}, clear=True),
                  mock.patch.object(approval_terminal, "is_user_terminal", return_value=True) as verify):
                with self.assertRaisesRegex(Refusal, rf"^capture-admission-inventory: {_REFUSAL}$"):
                    production_lifecycle.require_approval_terminal("capture-admission-inventory")
                verify.assert_not_called()

    def test_refuses_reparenting_to_init_or_a_subreaper(self) -> None:
        self._process(35, 30, 30, _SURFACE, "subreaper")
        for parent in (1, 35):
            with self.subTest(parent=parent):
                self._process(40, parent, 30, _SURFACE, "python3")
                self.assertFalse(approval_terminal.is_user_terminal())

    def test_refuses_a_detached_session_with_inherited_terminal_descriptors(self) -> None:
        self._process(40, 30, 40, _SURFACE, "python3", tty=0)
        self.assertFalse(approval_terminal.is_user_terminal())

    def test_refuses_multiplexer_and_script_ptys_inside_a_login(self) -> None:
        self._process(40, 30, 30, _LOGIN, "python3")
        self._process(30, 20, 30, _LOGIN, "zsh")
        for name in ("herdr", "tmux: server", "script"):
            with self.subTest(program=name):
                self._process(20, 10, 20, _LOGIN, name, tty=0)
                self.assertFalse(approval_terminal.is_user_terminal())

    def test_refuses_a_login_shell_outside_the_terminal_scope(self) -> None:
        self._process(30, 20, 30, _LOGIN, "zsh")
        self.assertFalse(approval_terminal.is_user_terminal())

    def test_refuses_a_background_process_or_a_different_terminal(self) -> None:
        self._process(40, 30, 30, _SURFACE, "python3", foreground=30)
        self.assertFalse(approval_terminal.is_user_terminal())
        self._process(40, 30, 30, _SURFACE, "python3")
        for mode, device in ((stat.S_IFCHR, os.makedev(136, 32)), (stat.S_IFIFO, _TTY)):
            with (self.subTest(mode=mode, device=device), mock.patch.object(
                    approval_terminal, "fstat", return_value=SimpleNamespace(st_mode=mode, st_rdev=device))):
                self.assertFalse(approval_terminal.is_user_terminal())

    def test_refuses_missing_and_invalid_kernel_facts(self) -> None:
        cgroup = self.proc / "40" / "cgroup"
        cgroup.unlink()
        self.assertFalse(approval_terminal.is_user_terminal())
        _ = cgroup.write_text("invalid\n")
        self.assertFalse(approval_terminal.is_user_terminal())
        _ = (self.proc / "40" / "stat").write_text("40 (python3)\n")
        self.assertFalse(approval_terminal.is_user_terminal())
