"""Select the Tailscale daemon for this platform."""
from __future__ import annotations

import sys

# The nixos repository sets this path in modules/darwin/tailscale.nix.
_DARWIN_SOCKET = "/var/run/tailscaled.socket"


def argv(*args: str) -> list[str]:
    """Return the command that queries the local Tailscale daemon."""
    if sys.platform == "darwin":
        return ["tailscale", f"--socket={_DARWIN_SOCKET}", *args]
    return ["tailscale", *args]
