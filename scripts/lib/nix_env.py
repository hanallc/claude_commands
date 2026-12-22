#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Load and prove a worktree's nix environment before starting a process.

Envrc files below ~/rust, ~/worktrees or ~/.claude* are allowed automatically.
Linked worktrees registered by repositories below those roots also qualify.
Numbered copies require a regular envrc that matches their recorded source commit.
Registered scratch copies qualify when their envrc matches their recorded source commit in a trusted repository.
A `copies.py run` snapshot qualifies the same way, by the source commit its binding names.
Other folders require explicit direnv approval.
Without an envrc, the caller keeps its environment without running direnv.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import os
import stat
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple, Protocol, cast, override

if TYPE_CHECKING:
    from collections.abc import Mapping
    from scripts.lib import session_folder
    from scripts.lib.conf import ConfigRead


class Loaded(NamedTuple):
    env: dict[str, str]
    envrc: Path


class NoEnvrc(NamedTuple):
    env: dict[str, str]


class AgentExecGate(Protocol):
    def exec_prepared_agent(self, tool: Literal["claude", "codex"], program: str, arguments: list[str],
                            environment: dict[str, str], *,
                            member: session_folder.Member | session_folder.FolderOwner = ...,
                            prepared_pane: bool = ...) -> int: ...


class Refused(NamedTuple):
    reason: str

    @override
    def __str__(self) -> str:
        return self.reason


def _remaining_timeout(cap: float) -> float:
    """Load deadline support only when a subprocess needs a timeout."""
    from scripts.lib import operation_deadline

    return operation_deadline.remaining(cap)


def _settings() -> ConfigRead:
    from scripts.lib import conf

    return conf.read("nix_env")


def nearest_envrc(directory: Path) -> Path | None:
    """Find the nearest envrc, including the directory itself."""
    directory = directory.expanduser().resolve()
    return next((parent / ".envrc" for parent in (directory, *directory.parents)
                 if (parent / ".envrc").is_file()), None)


def inherited_flake_shell(root: str, environment: Mapping[str, str] = os.environ) -> bool:
    """Check the worktree and file times from the direnv export."""
    if not environment.get("IN_NIX_SHELL") or environment.get("NIX_DIRENV_DID_FALLBACK"):
        return False
    import base64
    import json
    import zlib

    try:
        directory = Path(root).resolve()
        envrc = directory / ".envrc"
        if environment.get("DIRENV_FILE") != str(envrc) or not envrc.is_file():
            return False
        watches = cast(object, json.loads(zlib.decompress(
            base64.urlsafe_b64decode(environment.get("DIRENV_WATCHES", "")))))
        if not isinstance(watches, list):
            return False
        checked: set[Path] = set()
        for watch in cast(list[object], watches):
            match watch:
                case {"path": str(name), "modtime": int(seconds), "exists": bool(exists)}:
                    path = Path(name)
                    if not path.is_absolute() or not _watch_matches(path, seconds, exists):
                        return False
                    checked.add(path)
                case _:
                    return False
        return {envrc, directory / "flake.nix", directory / "flake.lock"} <= checked
    except (OSError, RuntimeError, ValueError, zlib.error):
        return False


def _watch_matches(path: Path, seconds: int, exists: bool) -> bool:
    try:
        current = max(path.lstat().st_mtime_ns, path.stat().st_mtime_ns) // 1_000_000_000
    except FileNotFoundError:
        return not exists
    return exists and current == seconds


def trusted_root(path: Path) -> bool:
    """Whether the resolved path belongs to an automatically approved root."""
    try:
        relative = path.resolve().relative_to(Path.home().resolve())
    except (OSError, ValueError, RuntimeError):
        return False
    settings = _settings()
    return bool(relative.parts and (relative.parts[0] in settings.words("trusted_home_folders")
                                  or relative.parts[0].startswith(settings.text("trusted_home_prefix"))))


def registered_worktree(folder: Path) -> bool:
    """Prove registration by a trusted repository using only git's pointer files."""
    # Imported here: the no-envrc path keeps its import budget (no dataclasses).
    from scripts.lib import git_files
    try:
        folder = folder.resolve(strict=True)
        git_file = folder / ".git"
        if not stat.S_ISREG(git_file.lstat().st_mode):
            return False
        checkout = git_files.at(folder)
        entry, common = checkout.git_dir, checkout.common_dir
        if entry.parent.name != "worktrees" or common != entry.parent.parent:
            return False
        back_text = (entry / "gitdir").read_text(encoding="utf-8").strip()
        if not back_text or len(back_text.splitlines()) != 1:
            return False
        return trusted_root(common) and (entry / back_text).resolve(strict=True) == git_file
    except (OSError, ValueError, RuntimeError):
        return False


def _envrc_matches_commit(envrc: Path, git_directory: Path, commit: str) -> bool:
    """Compare the file bytes with one commit in the proven repository."""
    import subprocess
    from scripts.buildlog.repository import checkout_git_environment

    timeout = _settings().number("command_timeout_seconds")
    environment = checkout_git_environment()
    command = ["git", "--git-dir", str(git_directory)]
    expected = subprocess.run(
        [*command, "rev-parse", "--verify", "--end-of-options", f"{commit}:.envrc"],
        cwd=git_directory, env=environment, capture_output=True, text=True,
        timeout=_remaining_timeout(timeout), check=True)
    actual = subprocess.run(
        [*command, "hash-object", "--no-filters", "--", str(envrc)],
        cwd=git_directory, env=environment, capture_output=True, text=True,
        timeout=_remaining_timeout(timeout), check=True)
    return bool(expected.stdout.strip()) and expected.stdout.strip() == actual.stdout.strip()


def _legacy_copy_envrc(envrc: Path) -> bool:
    """Compare a legacy copy's or a run snapshot's envrc with its recorded source commit."""
    import subprocess
    from scripts.lib import copy_record, git_files

    try:
        if envrc.name != ".envrc" or not stat.S_ISREG(envrc.lstat().st_mode):
            return False
        folder = envrc.parent.resolve(strict=True)
        record = copy_record.source_of(folder)
        if not isinstance(record, copy_record.RecordedCopySource):
            return False
        source = record.checkout.resolve(strict=True)
        if not source.is_dir() or not trusted_root(source):
            return False
        return _envrc_matches_commit(folder / ".envrc", git_files.at(source).git_dir, record.commit)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return False


def registered_copy(envrc: Path) -> bool:
    """Prove a copy's envrc against its source commit."""
    from scripts.lib import build_folders

    try:
        numbered = build_folders.numbered_copy_envrc(envrc, trusted_source=trusted_root)
        if numbered is not build_folders.NumberedCopyEnvrc.OUTSIDE_COPY:
            return numbered is build_folders.NumberedCopyEnvrc.TRUSTED
        return _legacy_copy_envrc(envrc)
    except (OSError, ValueError, RuntimeError):
        return False


def generated_source(root: Path) -> bool:
    """Accept a scratch record that marks files written by our code."""
    try:
        folder = root.resolve(strict=True)
        from scripts.lib import build_folders, copy_record

        if folder.parent != copy_record.root().resolve() and not copy_record.is_build_clone(folder):
            return False
        numbered = build_folders.numbered_copy_envrc(folder / ".envrc", trusted_source=trusted_root)
        if numbered is not build_folders.NumberedCopyEnvrc.OUTSIDE_COPY:
            return False
        record = copy_record.read_record(folder / copy_record.RECORD)
        return isinstance(record, copy_record.Registered) and record.fields.get("generated_source") is True
    except (OSError, ValueError, RuntimeError):
        return False


def trusted_envrc(envrc: Path) -> bool:
    """Check numbered copy proof before checking general approval."""
    from scripts.lib import build_folders

    try:
        numbered = build_folders.numbered_copy_envrc(envrc, trusted_source=trusted_root)
        if numbered is not build_folders.NumberedCopyEnvrc.OUTSIDE_COPY:
            return numbered is build_folders.NumberedCopyEnvrc.TRUSTED
        resolved = envrc.resolve(strict=True)
        if resolved != envrc.absolute() and build_folders.numbered_copy_envrc(
                resolved, trusted_source=trusted_root) is not build_folders.NumberedCopyEnvrc.OUTSIDE_COPY:
            return False
        return trusted_root(resolved) or registered_worktree(resolved.parent) or _legacy_copy_envrc(envrc)
    except (OSError, ValueError, RuntimeError):
        return False


def last_line(text: str, fallback: str) -> str:
    lines = text.strip().splitlines()
    return lines[-1].strip() if lines else fallback


def ensure(directory: Path, base_env: Mapping[str, str] = os.environ) -> Loaded | NoEnvrc | Refused:
    """Apply direnv's export diff and require proof that a nix shell loaded."""
    try:
        directory = directory.expanduser().resolve()
        if not directory.is_dir():
            return Refused(f"nix_env: {directory}: directory does not exist")
        envrc = nearest_envrc(directory)
        environment = dict(base_env)
        if envrc is None:
            return NoEnvrc(environment)
        from scripts.lib import build_folders, copy_record

        numbered = copy_record.numbered_copy_checkout(directory)
        if isinstance(numbered, copy_record.OutsideNumberedCopy):
            numbered = copy_record.numbered_copy_checkout(envrc.resolve())
        if isinstance(numbered, copy_record.OutsideNumberedCopy):
            return _load_envrc(directory, envrc, environment, environment)
        with build_folders.numbered_copy_use_lease(numbered) as lease:
            if isinstance(lease, build_folders.NumberedCopyUseRefused):
                return Refused(f"nix_env: {directory}: {lease.reason}")
            envrc = nearest_envrc(directory)
            if envrc is None:
                return NoEnvrc(environment)
            command_env = {**environment, **lease.environment}
            return _load_envrc(directory, envrc, environment, command_env, pass_fds=lease.pass_fds)
    except (OSError, ValueError, RuntimeError) as error:
        return Refused(f"nix_env: {directory}: " + last_line(str(error), type(error).__name__))


def _load_envrc(directory: Path, envrc: Path, environment: dict[str, str], command_env: Mapping[str, str], *,
                pass_fds: tuple[int, ...] = ()) -> Loaded | Refused:
    """Prove the selected envrc and apply direnv's export."""
    # Pay JSON's startup cost only when decoding direnv status or an export.
    import json
    import subprocess

    timeout = _settings().number("command_timeout_seconds")

    def run(*args: str) -> str:
        return subprocess.run(["direnv", *args], cwd=directory, env=command_env, capture_output=True,
                              text=True, timeout=_remaining_timeout(timeout), check=True, pass_fds=pass_fds).stdout

    def already_allowed() -> bool:
        try:
            match cast(object, json.loads(run("status", "--json"))):
                case {"state": {"foundRC": {"path": str(found), "allowed": int(allowed)}}}:
                    return type(allowed) is int and allowed == 0 and Path(found).resolve() == envrc.resolve()
                case _:
                    return False
        except (subprocess.CalledProcessError, ValueError, OSError, RuntimeError):
            return False

    trusted = trusted_envrc(envrc)
    try:
        # Repeated approval changes the timestamp that nix-direnv uses to validate its cache.
        if trusted and not already_allowed():
            _ = run("allow", str(envrc))
        exported = run("export", "json")
    except subprocess.CalledProcessError as error:
        detail = cast(object, error.stderr)
        stderr = detail if isinstance(detail, str) else ""
        reason = last_line(stderr, f"direnv exit {error.returncode}")
        if not trusted and any(word in stderr.lower() for word in ("not allowed", "blocked", "denied")):
            # Pay shlex's startup cost only for an explicit approval hint.
            import shlex

            reason += "; run " + shlex.join(["direnv", "allow", str(envrc)])
        return Refused(f"nix_env: {directory}: {reason}")
    except subprocess.TimeoutExpired as error:
        detail = error.stderr
        stderr = detail.decode(errors="replace") if isinstance(detail, bytes) else detail or ""
        return Refused(f"nix_env: {directory}: " + last_line(stderr, f"direnv timed out after {timeout:g} s"))

    # direnv's no-update path succeeds without emitting an export object.
    diff: object = json.loads(exported) if exported.strip() else {}
    if not isinstance(diff, dict):
        return Refused(f"nix_env: {directory}: direnv export is not a JSON object")
    for key, value in cast(dict[str, object], diff).items():
        if not key or "=" in key or "\0" in key:
            return Refused(f"nix_env: {directory}: direnv export has an invalid variable name")
        if value is None:
            if key in environment:
                del environment[key]
        elif isinstance(value, str) and "\0" not in value:
            environment[key] = value
        else:
            return Refused(f"nix_env: {directory}: direnv export has an invalid value for {key}")
    if not environment.get("IN_NIX_SHELL"):
        return Refused(f"nix_env: {directory}: .envrc loaded but no nix shell (IN_NIX_SHELL unset)")
    return Loaded(environment, envrc)


def caller_claude_program(program: str) -> str:
    """Resolve the caller's override with its current PATH."""
    from scripts.lib.agent_program import resolve_program

    override = os.environ.get("CLAUDE_BIN")
    tool = "claude"
    return resolve_program(tool, override=override) if override else program


def main(arguments: list[str]) -> int:
    if len(arguments) == 2 and arguments[0] == "ensure" and arguments[1]:
        outcome = ensure(Path(arguments[1]))
        if isinstance(outcome, Refused):
            print(outcome.reason, file=sys.stderr)
            return 1
        # Pay JSON's startup cost only when the CLI serializes an environment.
        import json

        print(json.dumps(outcome.env))
        return 0
    if len(arguments) >= 2:
        if arguments[0] == "exec":
            return _exec_in_environment(arguments[1:])
        if arguments[0] == "exec-claude":
            return _exec_claude(arguments[1:])
    print("nix_env: usage: nix_env.py ensure DIR | {exec,exec-claude} ABSOLUTE_PROGRAM [ARGS...]", file=sys.stderr)
    return 2


def _load_exec_environment() -> dict[str, str] | Refused:
    verify_root = os.environ.get("VERIFY_NIX_ENV_REEXEC", "")
    if Path(verify_root).is_absolute():
        directory = Path(verify_root)
        if not (directory / ".envrc").is_file():
            return Refused(f"nix_env: {directory}: the flake requires a worktree .envrc")
        base = dict(os.environ)
        # Let direnv unload the old export, then require a fresh shell marker.
        for name in ("DIRENV_WATCHES", "IN_NIX_SHELL", "NIX_DIRENV_DID_FALLBACK"):
            _ = base.pop(name, None)
        outcome = ensure(directory, base)
        if isinstance(outcome, NoEnvrc):
            return Refused(f"nix_env: {directory}: the flake requires a worktree .envrc")
        if isinstance(outcome, Loaded) and outcome.env.get("NIX_DIRENV_DID_FALLBACK"):
            return Refused(f"nix_env: {directory}: direnv loaded an older nix shell")
    else:
        outcome = ensure(Path.cwd())
    if isinstance(outcome, Refused):
        return outcome
    if isinstance(outcome, Loaded):
        outcome.env["NIX_ENV_ENVRC"] = str(outcome.envrc.resolve())
    else:
        _ = outcome.env.pop("NIX_ENV_ENVRC", None)
    return outcome.env


def _accounts_gate() -> AgentExecGate:
    from importlib import import_module

    return cast(AgentExecGate, cast(object, import_module("scripts.accounts.accounts")))


def _exec_in_environment(arguments: list[str]) -> int:
    import signal

    from scripts.lib.agent_program import is_codex_process
    from scripts.lib.cancellation import CANCELLATION_SIGNALS
    from scripts.lib import verify_script_pin
    from scripts.lib.operation_environment import agent_environment

    program = Path(arguments[0])
    if not program.is_absolute():
        print("nix_env: exec requires an absolute program path", file=sys.stderr)
        return 2
    pin = verify_script_pin.from_code_root(Path(__file__).resolve().parents[2])
    reexec_pin = pin if isinstance(pin, verify_script_pin.VerifyScriptPin) and program == pin.folder / verify_script_pin.VERIFY_ENTRY else None
    previous_handlers = {number: signal.getsignal(number) for number in CANCELLATION_SIGNALS} if reexec_pin else {}

    def end_setup(number: int, _frame: object) -> None:
        raise SystemExit(128 + number)

    try:
        for number in previous_handlers:
            _ = signal.signal(number, end_setup)
        environment = _load_exec_environment()
        if isinstance(environment, Refused):
            print(environment.reason, file=sys.stderr)
            return 1
        if reexec_pin is not None:
            environment.update(reexec_pin.environment())
        environment = agent_environment(environment)
        if is_codex_process(arguments):
            return _accounts_gate().exec_prepared_agent("codex", arguments[0], arguments[1:], environment)
        match arguments:
            case ["/usr/bin/env", assignment, target, *options] if (
                    assignment.startswith("CODEX_HOME=") and Path(target).is_absolute()
                    and is_codex_process([target, *options])):
                environment["CODEX_HOME"] = assignment.removeprefix("CODEX_HOME=")
                return _accounts_gate().exec_prepared_agent("codex", target, options, environment)
            case _:
                os.execvpe(str(program), arguments, environment)
    except (OSError, ValueError) as error:
        detail = error.__cause__ if isinstance(error.__cause__, OSError) else error
        print("nix_env: " + last_line(str(detail), type(detail).__name__), file=sys.stderr)
        return 1
    finally:
        for number, handler in previous_handlers.items():
            _ = signal.signal(number, handler)


def _exec_claude(options: list[str]) -> int:
    from scripts.herdr.herdr_types import HerdrFailure
    from scripts.lib import session_folder
    from scripts.lib.agent_program import resolve_program
    from scripts.lib.operation_environment import agent_environment

    member: session_folder.Member | session_folder.FolderOwner = session_folder.FolderOwner.LOOK_UP_SESSION
    trust_error: Path | None = None
    prepared = options[0] == "--prepared"
    if prepared:
        options = options[1:]
        if len(options) >= 2 and options[0] == "--trust-error":
            trust_error = Path(options[1])
            options = options[2:]
        if len(options) >= 3 and options[0] == "--member":
            member = session_folder.Member(options[1], options[2])
            options = options[3:]
        if len(options) < 2 or options[0] != "--":
            print("nix_env: --prepared requires -- PROGRAM [ARGS...]", file=sys.stderr)
            return 2
        options = options[1:]
        if options[0] == "claude":
            try:
                options[0] = caller_claude_program(options[0])
            except OSError as error:
                print("nix_env: " + last_line(str(error), type(error).__name__), file=sys.stderr)
                return 1
    program, *options = options
    if not Path(program).is_absolute() and not (prepared and program == "claude"):
        print("nix_env: exec requires an absolute program path", file=sys.stderr)
        return 2
    environment = dict(os.environ) if prepared else _load_exec_environment()
    if isinstance(environment, Refused):
        print(environment.reason, file=sys.stderr)
        return 1
    try:
        environment = agent_environment(environment)
        if program == "claude":
            program = resolve_program(program, environment=environment)
        return _accounts_gate().exec_prepared_agent("claude", program, options, environment, member=member,
                                                     prepared_pane=prepared)
    except (OSError, ValueError) as error:
        cause = error.__cause__
        if trust_error is not None and isinstance(cause, HerdrFailure) and cause.code == "claude_trust":
            try:
                with trust_error.open("x") as report:
                    _ = report.write(str(cause))
            except OSError as write_error:
                print(f"nix_env: cannot report the trust error: {write_error}", file=sys.stderr)
        detail = error.__cause__ if isinstance(error.__cause__, OSError) else error
        print("nix_env: " + last_line(str(detail), type(detail).__name__), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
