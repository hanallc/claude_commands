"""Pack large text for an ssh link that offers no compression (Tailscale SSH)."""
from __future__ import annotations

import base64
import binascii
import gzip
import zlib


def pack(text: str) -> str:
    """Return the text as one line of base64 gzip."""
    return base64.b64encode(gzip.compress(text.encode(), compresslevel=6, mtime=0)).decode("ascii")


def unpack(packed: str) -> str:
    """Return the text that pack made. Raise ValueError for other input."""
    try:
        return gzip.decompress(base64.b64decode(packed.strip(), validate=True)).decode()
    except (binascii.Error, EOFError, OSError, zlib.error) as error:
        raise ValueError(f"packed text is not readable: {error}") from error
