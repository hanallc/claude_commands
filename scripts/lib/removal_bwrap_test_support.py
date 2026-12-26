"""Run removal commands against private test data."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
import json
import os
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
from typing import override
from unittest import mock

from scripts.lib import build_folders, conf, conf_fixture, conf_reads, prompt_ledger, removal_approval, removal_proof
from scripts.lib.python_startup import sitecustomize
from scripts.worktree.worktree_links import project_folder

LINUX_PRIVATE_PATHS = tuple(Path(name) for name in ("/home", "/tmp", "/build", "/session", "/dev/shm", "/var/tmp"))
LINUX_CHECKOUT = Path("/home/removal-source")
MAC_BACKEND = Path("/usr/bin/sandbox-exec")
CONFIG_ROOT_KEYS = frozenset(("sweep_floor_roots", "sweep_ci_targets", "holds_file"))
PRODUCER = "11111111-1111-4111-8111-111111111111"
SHOWRUNNER = "33333333-3333-4333-8333-333333333333"
UNIT = "22222222-2222-4222-8222-222222222222"
ACCOUNT = ".claude9"
ROOT_CONFIGS = ("build_folders.conf", "lint.conf", "mac_test.conf", "scratch.conf")
# This program works in a folder, or holds a file open, until its input ends.
HOLD = """
import os
from pathlib import Path
import sys

path = Path(sys.argv[1])
if path.is_dir():
    os.chdir(path)
else:
    held = path.open("rb")
print("ready", flush=True)
_ = sys.stdin.read()
"""


class ProvedRule(removal_proof.RemovalProof):
    """A sweep rule whose proof record always exists."""

    @override
    def proved(self) -> bool:
        return True


def proved_build_output() -> AbstractContextManager[object]:
    """Let a test in this process remove build output and idle copies, as if the live proof records exist."""
    from scripts.lint import sweep

    build, copy = (ProvedRule(rule.rule, rule.record, rule.reasons)
                   for rule in (sweep.BUILD_OUTPUT_RULE, sweep.IDLE_COPY_RULE))
    return mock.patch.multiple(sweep, BUILD_OUTPUT_RULE=build, IDLE_COPY_RULE=copy)


def config_read_mounts() -> list[str]:
    """Keep the folder of each config read log visible and writable in a sandbox that hides the shared memory folder."""
    logs = map(os.environ.get, (conf_reads.CONF_READ_LOG, conf_reads.CONF_SHIFT_READ_LOG))
    folders = {str(Path(log).parent) for log in logs if log}
    return [word for folder in sorted(folders) for word in ("--bind", folder, folder)]


def inventory(root: Path) -> dict[Path, tuple[int, bytes | str]]:
    """List each entry, its mode, and its file contents or link text."""
    entries: dict[Path, tuple[int, bytes | str]] = {}
    for path in root.rglob("*"):
        mode = path.lstat().st_mode
        payload: bytes | str = ""
        if stat.S_ISLNK(mode):
            payload = str(path.readlink())
        elif stat.S_ISREG(mode):
            payload = path.read_bytes()
        entries[path.relative_to(root)] = (mode, payload)
    return entries


def write_proof_checkout(source: Path) -> None:
    """Create an empty main checkout without starting Git for each sandbox."""
    git = source / ".git"
    # The worktree tests write info/exclude before they add their worktrees.
    for folder in ("info", "objects/info", "objects/pack", "refs/heads", "refs/tags"):
        (git / folder).mkdir(parents=True)
    _ = (git / "HEAD").write_text("ref: refs/heads/main\n")
    _ = (git / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
        + '[remote "origin"]\n\turl = https://example.invalid/proof.git\n'
        + "\tfetch = +refs/heads/*:refs/remotes/origin/*\n"
    )


def staff_text(checkout: Path) -> str:
    """A staff record with a producer in the checkout, a showrunner and its unit."""
    return json.dumps({"schema": 2, "rows": [
        {"id": PRODUCER, "parent": None, "kind": "producer", "name": "proof",
         "worktree": {"machine": "natedev", "path": str(checkout), "state": "present"}},
        {"id": SHOWRUNNER, "parent": None, "kind": "showrunner", "name": "proof"},
        {"id": UNIT, "parent": SHOWRUNNER, "kind": "unit", "name": "unit", "unit_type": "direct"},
    ]})


def set_removal_mode(settings: Path, mode: str) -> None:
    """Set the removal mode in a sandbox copy of the settings, whatever the live value is."""
    text, count = re.subn(r"(?m)^removal\.mode=.*$", f"removal.mode={mode}", settings.read_text())
    if count != 1:
        raise AssertionError(f"{settings} has {count} removal.mode lines, not one")
    _ = settings.write_text(text)


def approval_fault_line(kind: removal_approval.RemovalKind, home: Path) -> str:
    """The text that the sweep prints in the sandbox when the approval record of the kind is absent."""
    record = home / removal_approval.SANDBOX_APPROVALS / f"{kind.value}.json"
    return f"{kind.value} ({kind.words}) waits for nate's approval: {record} is missing or not valid"


def check_kept_without_approval(kind: removal_approval.RemovalKind, sweep: Callable[[], subprocess.CompletedProcess[str]],
                                *roots: Path) -> None:
    """Run one sweep in the sandbox while the approval record is away. Each entry stays and the output names the record."""
    record = removal_approval.record_path(kind)
    approval = record.read_bytes()
    record.unlink()
    before = {root: inventory(root) for root in roots}
    result = sweep()
    printed = result.stdout + result.stderr
    if result.returncode:
        raise AssertionError(printed)
    for root, entries in before.items():
        after = inventory(root)
        if changed := [str(root / path) for path, entry in entries.items() if after.get(path) != entry]:
            raise AssertionError(f"the sweep changed {changed} without the {kind.value} approval:\n{printed}")
    if approval_fault_line(kind, Path.home()) not in printed:
        raise AssertionError(f"the sweep does not name the missing {kind.value} approval:\n{printed}")
    _ = record.write_bytes(approval)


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


def mac_profile(fixture: Path) -> str:
    """Protect the test root and limit writes to the fixture and /dev/null."""
    def subpath(path: Path) -> str:
        return f"(subpath {json.dumps(str(path), ensure_ascii=False)})"

    fixture_path = subpath(fixture)
    return (
        "(version 1)\n"
        "(allow default)\n"
        "(deny network*)\n"
        "(deny file-write*)\n"
        f'(allow file-write* {fixture_path} (literal "/dev/null"))\n'
        f"(deny file-read-data {subpath(fixture.parent)})\n"
        f"(allow file-read-data {fixture_path})\n"
    )


@dataclass
class ProducerTab:
    """The transcript and the prompt record of one session. Each new row is one minute later."""

    transcript: Path
    ledger: Path
    clock: datetime = field(default_factory=lambda: datetime.now(UTC) - timedelta(hours=6))
    rows: list[dict[str, object]] = field(default_factory=list)

    @property
    def session(self) -> str:
        return self.transcript.stem

    def add(self, fields: dict[str, object]) -> datetime:
        self.clock += timedelta(minutes=1)
        self.rows.append({"timestamp": self.clock.isoformat(), **fields})
        self.save()
        return self.clock

    def save(self) -> None:
        self.transcript.parent.mkdir(parents=True, exist_ok=True)
        _ = self.transcript.write_text("".join(json.dumps(row) + "\n" for row in self.rows), encoding="utf-8")

    def catch_up(self) -> None:
        """Make the next row newer than each event until now."""
        self.clock = datetime.now(UTC)

    def show(self, text: str) -> datetime:
        return self.add({"type": "assistant",
                         "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})

    def typed(self, words: str, *, source: prompt_ledger.Source | None = "typed") -> datetime:
        """Add one prompt from the keyboard. With no source, the prompt record has no line for it."""
        moment = self.add({"type": "user", "origin": {"kind": "human"}, "turnOrigin": "human", "promptSource": "typed",
                           "message": {"role": "user", "content": words}})
        if source is not None:
            prompt_ledger.append(self.session, words, moment, self.ledger, source)
        return moment


class BuildMount(Enum):
    REGULAR = "use the private build folder"
    BIND_UNIT = "bind the private source over the unit"


@dataclass(frozen=True)
class RemovalSandbox:
    """Use the platform sandbox for one removal proof."""

    fixture: Path
    mount: BuildMount = BuildMount.REGULAR
    binds: tuple[tuple[Path, Path], ...] = ()
    """More mounts on Linux: a host folder and its path in the sandbox."""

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
        """Write the private roots, the staff record, each approval, the build output proof and an empty queue view."""
        from scripts.build_queue.queue_view_test_support import publish_queue_view
        from scripts.lint import sweep

        self.fixture.mkdir(mode=0o700, parents=True, exist_ok=True)
        for path in (self.build, self.temporary, self.home / ".claude" / "sessions"):
            self.host_path(path).mkdir(parents=True, exist_ok=True)
        config = self.host_path(self.home / "config")
        _ = shutil.copytree(self.checkout / "config", config)
        if sys.platform == "darwin":
            self.configure_mac(config)
        else:
            (self.fixture / LINUX_CHECKOUT.relative_to("/")).mkdir()
        source = self.home / "rust" / "proof"
        write_proof_checkout(self.host_path(source))
        with (config / "build_folders.conf").open("a", encoding="utf-8") as stream:
            _ = stream.write("\n" + conf_fixture.main_checkout_setting("proof", source))
        _ = (self.host_path(self.home) / "staff.json").write_text(staff_text(source))
        _ = self.outside.write_text("outside the removal fixture\n")
        self.approve(*removal_approval.RemovalKind)
        self.write_proof(sweep.BUILD_OUTPUT_RULE.record)
        publish_queue_view(self.host_path(self.home / "buildlog"))

    def tab(self, session: str = PRODUCER, checkout: Path | None = None) -> ProducerTab:
        """Give the tab of a session in the sandbox. By default it is the producer in its own worktree."""
        # A transcript counts only in the password-file home. HOME gets a link to that account folder.
        account = Path(pwd.getpwuid(os.getuid()).pw_dir) / ACCOUNT
        link = self.host_path(self.home) / ACCOUNT
        if not link.is_symlink():
            link.symlink_to(account)
        project = account / "projects" / project_folder(checkout or self.home / "rust" / "proof")
        return ProducerTab(self.host_path(project / f"{session}.jsonl"),
                           self.host_path(self.home / ".local/state/prompt-ledger"))

    def write_proof(self, record: str) -> None:
        """Write the proof record of one sweep rule, with three list names."""
        path = self.host_path(self.home / "sweep" / record)
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"removal_lists": [f"sweep-{index:032x}.jsonl" for index in range(3)]}))

    def approve(self, *kinds: removal_approval.RemovalKind) -> None:
        """Write the sandbox approval record of each kind. In a user namespace the sweep trusts its own user."""
        folder = self.host_path(self.home / removal_approval.SANDBOX_APPROVALS)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for kind in kinds:
            _ = (folder / f"{kind.value}.json").write_text(json.dumps(
                {"kind": kind.value, "words": "bubblewrap proof fixture", "first_run_sha256": "0" * 64}))

    def withdraw(self, *kinds: removal_approval.RemovalKind) -> None:
        """Remove the sandbox approval record of each kind."""
        folder = self.host_path(self.home / removal_approval.SANDBOX_APPROVALS)
        for kind in kinds:
            (folder / f"{kind.value}.json").unlink(missing_ok=True)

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
        _ = (self.fixture / "removal.sb").write_text(mac_profile(self.fixture))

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
        # Direct Python skips the startup hook. Its children can run a live tmp sweep.
        return self.run(str(Path(sys.executable).resolve()), "-B", *arguments, use_cache=False)

    def script(self, script: str, *arguments: str) -> subprocess.CompletedProcess[str]:
        """Run the installed script command with the checkout copy."""
        checkout = self.checkout if sys.platform == "darwin" else LINUX_CHECKOUT
        # The tmp sweep must never list old entries from the caller's cache. These options also start it.
        sweeps_tmp = Path(script).name == "tmp_sweep.py" or not {"--all-machines", "--floor-only"}.isdisjoint(arguments)
        return self.run(str(checkout / "scripts/lib/py"), str(checkout / script), *arguments,
                        use_cache=not sweeps_tmp)

    def run(self, *arguments: str, use_cache: bool = True) -> subprocess.CompletedProcess[str]:
        git = shutil.which("git")
        if git is None:
            raise AssertionError("removal proof requires git on PATH")
        run = self.temporary / ".removal-run" if sys.platform == "linux" else self.fixture
        env = {
            "HOME": str(self.home), "CONF_DIR": str(self.home / "config"), "TMPDIR": str(self.temporary),
            build_folders.GATE_MODULE_TEMP_DIR: str(run),
            "STAFF_FILE": str(self.home / "staff.json"), "BUILD_HOLD_DIR": str(self.home / "holds"),
            "PATH": f"{Path(git).resolve().parent}:/run/current-system/sw/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "LANG": "C.UTF-8", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "CLAUDE_PYTHON": str(Path(sys.executable).resolve()), "USER_ZONE": "UTC",
            "PYTHONDONTWRITEBYTECODE": "1", "LINT_SWEEP_BUDGET_GIB": "24",
            "CLAUDE_DISABLE_DATACLASS_CODE_CACHE": "1",
            "LINT_SWEEP_STATE_DIR": str(self.home / "sweep"), "BUILDLOG_DIR": str(self.home / "buildlog"),
            "SCRATCH_ROOT": str(self.home / "scratch"), "SCRATCH_COPIES_ROOT": str(self.home / "copies"),
            "NOTIFIER_SESSIONS_DIR": str(self.home / ".claude/sessions"),
        }
        if sys.platform == "darwin":
            if not os.access(MAC_BACKEND, os.X_OK):
                raise AssertionError(f"removal proof requires {MAC_BACKEND}")
            profile = self.fixture / "removal.sb"
            env["PATH"] = f"{self.fixture / 'bin'}:{env['PATH']}"
            env["REMOVAL_PROOF_CALLER_ARGS"] = " ".join(arguments)
            return run_mac_fixture_command([str(MAC_BACKEND), "-f", str(profile), *arguments],
                                           cwd=self.fixture, env=env, timeout=90)
        if sys.platform != "linux":
            raise AssertionError(f"removal proof has no sandbox backend for {sys.platform}")
        bubblewrap = shutil.which("bwrap")
        if bubblewrap is None:
            raise AssertionError("removal proof requires bwrap on PATH")
        command = [bubblewrap, "--unshare-all", "--die-with-parent", "--ro-bind", "/", "/",
                   "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/run/user",
                   "--hostname", "natedev", "--clearenv"]
        if use_cache:
            root = sitecustomize.dataclass_code_root()
            if sitecustomize.dataclass_code_usable(root, os.getuid()):
                cache = "/run/user/dataclass-code"
                command.extend(("--ro-bind", root, cache))
                del env["CLAUDE_DISABLE_DATACLASS_CODE_CACHE"]
                env[sitecustomize.DATACLASS_CODE_ROOT_ENV] = cache
        for location in LINUX_PRIVATE_PATHS:
            folder = self.host_path(location)
            folder.mkdir(parents=True, exist_ok=True)
            command.extend(("--bind", str(folder), str(location)))
        command.extend(("--bind", str(self.fixture), str(run)))
        if self.mount is BuildMount.BIND_UNIT:
            command.extend(("--bind", str(self.bind_source), str(self.build / "proof/unit")))
        for source, target in self.binds:
            command.extend(("--bind", str(source), str(target)))
        command.extend(("--ro-bind", str(self.checkout), str(LINUX_CHECKOUT), "--chdir", str(self.home)))
        for key, value in env.items():
            command.extend(("--setenv", key, value))
        return subprocess.run([*command, *arguments], text=True, capture_output=True, timeout=90, check=False)
