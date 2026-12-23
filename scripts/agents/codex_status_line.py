"""Keep the Codex status line in a folder that holds another Codex home."""
import json
import tomllib
from pathlib import Path
from typing import cast

SERVER = "local-statusline"
SETTING = f"mcp_servers.{SERVER}"


def _server(config: Path) -> object:
    """Return the status line server of a config file, or None."""
    servers = cast(dict[str, object], tomllib.loads(config.read_text(encoding="utf-8"))).get("mcp_servers")
    return cast(dict[str, object], servers).get(SERVER) if isinstance(servers, dict) else None


def options(folder: Path, home: Path) -> list[str]:
    """Return the launch option that keeps the status line of this home.

    Codex reads `.codex` in the launch folder as project settings, and refuses
    a status line server with a field from a project. A launch option has
    priority over the project, so it must hold every field.
    """
    project = folder / ".codex"
    try:
        if project.resolve() == home.resolve() or _server(project / "config.toml") is None:
            return []
        server = _server(home / "config.toml")
        if server is None:
            return []
        # These separators make JSON a TOML inline table. TOML requires an escape for DEL.
        table = json.dumps(server, ensure_ascii=False, separators=(",", "=")).replace("\x7f", r"\u007f")
    except (OSError, ValueError, TypeError):
        # Codex reports a bad config file itself. A status line must not stop a launch.
        return []
    return ["-c", f"{SETTING}={table}"]
