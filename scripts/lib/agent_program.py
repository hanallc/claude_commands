"""Find an agent executable without loading its launch shell, and recognize a running agent."""
from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal


_LAUNCHER_DIRECTORY = Path(__file__).resolve().parents[1] / "accounts" / "bin"

_CLAUDE_NPM_ENTRY = "/@anthropic-ai/claude-code/cli.js"
CLAUDE_OAUTH_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
CLAUDE_PROVIDER_OVERRIDES = (
    CLAUDE_OAUTH_TOKEN_ENV,
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS", "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD", "CLAUDE_CODE_USE_MANTLE",
    "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL", "ANTHROPIC_AWS_BASE_URL", "ANTHROPIC_BEDROCK_BASE_URL",
    "ANTHROPIC_BEDROCK_MANTLE_BASE_URL", "ANTHROPIC_FOUNDRY_BASE_URL",
    "ANTHROPIC_GOOGLE_CLOUD_BASE_URL", "ANTHROPIC_VERTEX_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS",
    "http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY",
    "NODE_EXTRA_CA_CERTS", "NODE_TLS_REJECT_UNAUTHORIZED", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "NODE_OPTIONS", "NODE_USE_SYSTEM_CA", "OPENSSL_CONF",
    "CLAUDE_CODE_CERT_STORE", "CLAUDE_CODE_CLIENT_CERT", "CLAUDE_CODE_CLIENT_KEY",
    "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE", "CLAUDE_CODE_DISABLE_MTLS_RELOAD_ON_STALE_CONNECTION",
)


def _is_launcher(program: Path) -> bool:
    try:
        if program.resolve().is_relative_to(_LAUNCHER_DIRECTORY):
            return True
        with program.open("rb") as source:
            if source.read(2) == b"#!":
                script = source.read()
                return any(marker in script for marker in (b"nix_env.py", b"lib.nix_env", b"accounts.py", b"scripts.accounts.accounts"))
    except OSError:
        # An executable does not need read permission to run.
        pass
    return False


def resolve_program(tool: Literal["claude", "codex"], *, environment: Mapping[str, str] = os.environ,
                    override: str = "", include_home_installation: bool = True) -> str:
    """Find the agent executable and reject launcher overrides."""
    path = environment.get("PATH", os.defpath)
    if override:
        found = shutil.which(override, path=path or os.curdir)
        if found is None:
            raise PermissionError(f"{tool.upper()}_BIN is not executable: {override}")
        program = Path(found).absolute()
        if _is_launcher(program):
            raise PermissionError(f"{tool.upper()}_BIN points to a launcher: {program}")
        return str(program)
    installed = Path.home() / ".local" / "bin" / tool
    directories = path.split(os.pathsep)
    if include_home_installation:
        directories.append(str(installed.parent))
    for directory in directories:
        found = shutil.which(tool, path=directory or os.curdir)
        if not found:
            continue
        program = Path(found)
        if not _is_launcher(program):
            return str(program.absolute())
    search = f"PATH and {installed}" if include_home_installation else "PATH"
    raise FileNotFoundError(f"{tool} program not found (looked in {search})")


def resolve_claude_worker_program(environment: Mapping[str, str] = os.environ) -> str:
    """Use the Claude worker's executable search order."""
    override = environment.get("CLAUDE_BIN", "")
    if not override:
        path = os.pathsep.join((str(Path.home() / ".local/bin"), environment.get("PATH", os.defpath)))
        environment = {**environment, "PATH": path}
    return resolve_program("claude", environment=environment, override=override)


@dataclass(frozen=True)
class InstalledClaudeScript:
    path: Path

    def matches(self, argument: str) -> bool:
        script = Path(argument)
        if not script.is_absolute():
            return False
        try:
            return script.resolve(strict=True) == self.path
        except (OSError, RuntimeError):
            return False


class ClaudeScriptUnavailable(Enum):
    NO_INSTALLED_SCRIPT = "the Claude launcher does not resolve to an installed script"


def installed_claude_script() -> InstalledClaudeScript | ClaudeScriptUnavailable:
    """Resolve the installed Claude launcher for Node process checks."""
    try:
        entry = Path(resolve_claude_worker_program()).resolve(strict=True)
    except (OSError, RuntimeError):
        return ClaudeScriptUnavailable.NO_INSTALLED_SCRIPT
    if str(entry).endswith(_CLAUDE_NPM_ENTRY):
        return InstalledClaudeScript(entry)
    return ClaudeScriptUnavailable.NO_INSTALLED_SCRIPT


def is_agent_process(arguments: Sequence[str], kind: str) -> bool:
    """The argv is a `kind` agent process, native or through node."""
    if not arguments:
        return False
    executable = Path(arguments[0]).name
    if executable == kind:
        return True
    # The npm installations run a specific script through node, not a bare executable.
    script = arguments[1] if len(arguments) > 1 else ""
    return executable in {"node", "nodejs"} and (
        kind == "claude" and script.endswith(_CLAUDE_NPM_ENTRY)
        or kind == "codex" and script.endswith("/@openai/codex/bin/codex.js")
    )


def is_claude_process(arguments: Sequence[str]) -> bool:
    """The argv is a Claude Code process, native or through node."""
    return is_agent_process(arguments, "claude")


def is_codex_process(arguments: Sequence[str]) -> bool:
    """The argv is a Codex process, native or through node."""
    return is_agent_process(arguments, "codex")


def _main(arguments: list[str]) -> int:
    if len(arguments) != 1 or arguments[0] not in ("claude", "codex"):
        print("usage: agent_program.py <claude|codex>", file=sys.stderr)
        return 2
    tool = "claude" if arguments[0] == "claude" else "codex"
    try:
        print(resolve_program(tool))
    except FileNotFoundError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
