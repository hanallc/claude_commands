"""Recognize an ssh failure that ended before the connection opened."""
from __future__ import annotations

import re


SSH_CONNECT_ERROR = re.compile(
    r'^ssh: (?:connect to host \S+ port [0-9]+: |Could not resolve hostname )'
    + r'|^(?:Connection timed out during banner exchange'
    + r'|(?:banner exchange: Connection to \S+ port [0-9]+: |kex_exchange_identification: (?:(?:read|write): )?)'
    + r'(?:Broken pipe|Operation timed out|Connection (?:closed by remote host|reset by peer|timed out)))\r?$',
    re.MULTILINE,
)


def connect_failed(stderr: str) -> bool:
    """True when the error text shows that ssh opened no connection, so the command sent nothing."""
    return SSH_CONNECT_ERROR.search(stderr) is not None
