"""Run removal commands against private test data."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import json
import os
import shlex
import shutil
import subprocess
import sys

from scripts.lib import conf

LINUX_PRIVATE_PATHS = tuple(Path(name) for name in ("/home", "/tmp", "/build", "/session", "/dev/shm", "/var/tmp"))
LINUX_CHECKOUT = Path("/home/removal-source")
MAC_BACKEND = Path("/usr/bin/sandbox-exec")
CONFIG_ROOT_KEYS = frozenset(("sweep_floor_roots", "sweep_ci_targets", "folder_state_dir", "holds_file"))
ROOT_CONFIGS = ("build_folders.conf", "lint.conf", "mac_test.conf", "scratch.conf")


def run_mac_fixture_command(command: list[str], *, timeout: int, cwd: Path | None = None,
                            env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, text=True,
                              capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as error:
        stdout = (error.stdout or b"").decode(errors="replace")
        stderr = (error.stderr or b"").decode(errors="replace")
        raise AssertionError(
            f"timed out after {timeout} s: {shlex.join(command)}\nstdout:\n{stdout}\nstderr:\n{stderr}"
        ) from error


def is_declared_root(key: str) -> bool:
    return key.startswith("roots.") or key.partition(".")[0] in CONFIG_ROOT_KEYS


def mac_profile(fixture: Path, *, open_fixture_parent: bool = False) -> str:
    """Protect the test root and limit writes to the fixture and /dev/null."""
    def subpath(path: Path) -> str:
        return f"(subpath {json.dumps(str(path), ensure_ascii=False)})"

    fixture_path = subpath(fixture)
    parent = f" (literal {json.dumps(str(fixture.parent), ensure_ascii=False)})" if open_fixture_parent else ""
    return (
        "(version 1)\n"
        "(allow default)\n"
        "(deny network*)\n"
        "(deny file-write*)\n"
        f'(allow file-write* {fixture_path} (literal "/dev/null"))\n'
        f"(deny file-read-data {subpath(fixture.parent)})\n"
        f"(allow file-read-data {fixture_path}{parent})\n"
    )


class BuildMount(Enum):
    REGULAR = "use the private build folder"
    BIND_UNIT = "bind the private source over the unit"


@dataclass(frozen=True)
class RemovalSandbox:
    """Use the platform sandbox for one removal proof."""

    fixture: Path
    mount: BuildMount = BuildMount.REGULAR
    bind_target: Path | None = None
    git_program: Path | None = None
    open_fixture_parent: bool = False
    timeout: int = 90

    @property
    def checkout(self) -> Path:
        return Path(__file__).resolve().parents[2]

    @property
    def home(self) -> Path:
        return self.fixture / "home" if sys.platform == "darwin" else Path("/home/removal-proof")

    @property
    def temporary(self) -> Path:
        return self.fixture / "tmp" if sys.platform == "darwin" else Path("/tmp")

    @property
    def build(self) -> Path:
        return self.home / "build" if sys.platform == "darwin" else Path("/build")

    @property
    def outside(self) -> Path:
        return self.fixture.parent / "outside"

    @property
    def bind_source(self) -> Path:
        return self.fixture / "bind-source"

    def host_path(self, path: Path) -> Path:
        roots = (self.fixture,) if sys.platform == "darwin" else LINUX_PRIVATE_PATHS
        if (not path.is_absolute() or ".." in path.parts or not any(path.is_relative_to(root) for root in roots)
                or sys.platform == "linux" and path.is_relative_to(LINUX_CHECKOUT)):
            raise AssertionError(f"removal proof has no private folder for {path}")
        local = path if sys.platform == "darwin" else self.fixture / path.relative_to("/")
        if not local.resolve().is_relative_to(self.fixture):
            raise AssertionError(f"the removal proof path leaves the fixture: {path}")
        return local

    def contains(self, path: Path) -> bool:
        try:
            _ = self.host_path(path)
        except (AssertionError, OSError, RuntimeError):
            return False
        return True

    def configure(self) -> None:
        """Write the private roots and staff record."""
        for path in (self.build, self.temporary, self.home / ".claude" / "sessions"):
            self.host_path(path).mkdir(parents=True, exist_ok=True)
        config = self.host_path(self.home / "config")
        _ = shutil.copytree(self.checkout / "config", config)
        if sys.platform == "darwin":
            self.configure_mac(config)
        else:
            (self.fixture / LINUX_CHECKOUT.relative_to("/")).mkdir()
        producer = "11111111-1111-4111-8111-111111111111"
        showrunner = "33333333-3333-4333-8333-333333333333"
        unit = "22222222-2222-4222-8222-222222222222"
        _ = (self.host_path(self.home) / "staff.json").write_text(json.dumps({"schema": 2, "rows": [
            {"id": producer, "parent": None, "kind": "producer", "name": "proof",
             "worktree": {"machine": "natedev", "path": str(self.home / "rust" / "proof"), "state": "present"}},
            {"id": showrunner, "parent": None, "kind": "showrunner", "name": "proof"},
            {"id": unit, "parent": showrunner, "kind": "unit", "name": "unit", "unit_type": "direct"},
        ]}))
        _ = self.outside.write_text("outside the removal fixture\n")

    def configure_mac(self, config: Path) -> None:
        for name in ROOT_CONFIGS:
            path = config / name
            source = path.read_text()
            lines: list[str] = []
            for line in source.splitlines():
                key, _, value = line.partition("=")
                if is_declared_root(key):
                    private = " ".join(str(self.private_root(word)) for word in shlex.split(value))
                    line = f"{key}={private}"
                lines.append(line)
            if name == "build_folders.conf":
                templates = next(
                    setting.value for key, setting in conf.settings(source).items()
                    if key.startswith("removal.path_templates.") and setting.value.startswith("~/build/")
                )
                lines.append(f"removal.path_templates={templates}")
            _ = path.write_text("\n".join(lines) + "\n")
        fixture_bin = self.fixture / "bin"
        fixture_bin.mkdir()
        commands = {
            "ssh": r"""#!/bin/sh
case "$*" in
    *floor_claims.py*) printf '%s\n' '{"repositories":[],"mirrors":[]}' ;;
    *) exit 1 ;;
esac
""",
            "lsof": "#!/bin/sh\nprintf 'p1\\nfcwd\\nn/\\n'\n",
            "ps": r"""#!/bin/sh
[ "$*" = '-axww -o pid=,ppid=,args=' ] || exit 1
printf '1 0 launchd\n%s 1 %s\n' "$PPID" "$REMOVAL_PROOF_CALLER_ARGS"
""",
        }
        for name, script in commands.items():
            path = fixture_bin / name
            _ = path.write_text(script)
            path.chmod(0o700)
        _ = (self.fixture / "removal.sb").write_text(mac_profile(self.fixture, open_fixture_parent=self.open_fixture_parent))

    def private_root(self, word: str) -> Path:
        if word.startswith("~/"):
            return self.home / word.removeprefix("~/")
        path = Path(word.replace("${TMPDIR}", str(self.temporary)))
        if path.is_relative_to(self.temporary):
            return path
        if path.is_relative_to("/build"):
            return self.build / path.relative_to("/build")
        if path.is_relative_to("/tmp"):
            return self.temporary / path.relative_to("/tmp")
        return self.fixture / path.as_posix().lstrip("/")

    def python(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        """Run one Python command in the platform sandbox."""
        return self.run(str(Path(sys.executable).resolve()), "-B", *arguments)

    def script(self, script: str, *arguments: str) -> subprocess.CompletedProcess[str]:
        """Run the installed script command with the checkout copy."""
        checkout = self.checkout if sys.platform == "darwin" else LINUX_CHECKOUT
        return self.run(str(checkout / "scripts/lib/py"), str(checkout / script), *arguments)

    def run(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        env = {
            "HOME": str(self.home), "CONF_DIR": str(self.home / "config"), "TMPDIR": str(self.temporary),
            "STAFF_FILE": str(self.home / "staff.json"), "BUILD_HOLD_DIR": str(self.home / "holds"),
            "PATH": "/run/current-system/sw/bin:/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C.UTF-8",
            "CLAUDE_PYTHON": str(Path(sys.executable).resolve()), "USER_ZONE": "UTC",
            "PYTHONDONTWRITEBYTECODE": "1", "LINT_SWEEP_BUDGET_GIB": "24",
            "CLAUDE_DISABLE_DATACLASS_CODE_CACHE": "1",
            "LINT_SWEEP_STATE_DIR": str(self.home / "sweep"), "BUILDLOG_DIR": str(self.home / "buildlog"),
            "SCRATCH_ROOT": str(self.home / "scratch"), "SCRATCH_COPIES_ROOT": str(self.home / "copies"),
            "NOTIFIER_SESSIONS_DIR": str(self.home / ".claude/sessions"),
        }
        if self.git_program is not None:
            env["PATH"] = f"{self.git_program.parent}:{env['PATH']}"
        if sys.platform == "darwin":
            if not os.access(MAC_BACKEND, os.X_OK):
                raise AssertionError(f"removal proof requires {MAC_BACKEND}")
            profile = self.fixture / "removal.sb"
            env["PATH"] = f"{self.fixture / 'bin'}:{env['PATH']}"
            env["REMOVAL_PROOF_CALLER_ARGS"] = " ".join(arguments)
            return run_mac_fixture_command([str(MAC_BACKEND), "-f", str(profile), *arguments],
                                           cwd=self.fixture, env=env, timeout=self.timeout)
        if sys.platform != "linux":
            raise AssertionError(f"removal proof has no sandbox backend for {sys.platform}")
        bubblewrap = shutil.which("bwrap")
        if bubblewrap is None:
            raise AssertionError("removal proof requires bwrap on PATH")
        command = [bubblewrap, "--unshare-all", "--die-with-parent", "--ro-bind", "/", "/",
                   "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/run/user",
                   "--hostname", "natedev", "--clearenv"]
        for location in LINUX_PRIVATE_PATHS:
            folder = self.host_path(location)
            folder.mkdir(parents=True, exist_ok=True)
            command.extend(("--bind", str(folder), str(location)))
        if self.bind_target is not None:
            if self.bind_target == self.build or not self.bind_target.is_relative_to(self.build):
                raise AssertionError("the bind target must be below the private build root")
            if self.bind_source.resolve() != self.bind_source or not self.bind_source.is_dir():
                raise AssertionError("the bind source must be a folder inside the fixture")
            self.host_path(self.bind_target).mkdir(parents=True, exist_ok=True)
            command.extend(("--bind", str(self.bind_source), str(self.bind_target)))
        elif self.mount is BuildMount.BIND_UNIT:
            command.extend(("--bind", str(self.bind_source), str(self.build / "proof/unit")))
        command.extend(("--ro-bind", str(self.checkout), str(LINUX_CHECKOUT), "--chdir", str(self.home)))
        for key, value in env.items():
            command.extend(("--setenv", key, value))
        return subprocess.run([*command, *arguments], text=True, capture_output=True, timeout=self.timeout, check=False)
