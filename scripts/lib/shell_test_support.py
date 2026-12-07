"""Share shell setup for isolated caller tests."""

from pathlib import Path

from scripts.lib.build_steps import shell_function as shell_function, shell_functions as shell_functions


def fixture_zsh_environment() -> dict[str, str]:
    """Keep the fixture PATH through NixOS zsh startup."""
    return {"__NIXOS_SET_ENVIRONMENT_DONE": "1", "__ETC_ZSHENV_SOURCED": "1"}


def refusing_bash_startup(root: Path) -> Path:
    """Make a caller startup file that stops Bash before it runs the command."""
    startup = root / "caller-startup.sh"
    _ = startup.write_text("exit 97\n")
    return startup
