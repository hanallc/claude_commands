"""Give each form of a page its own random value without one system read for each form.

A read of random bytes gives the interpreter lock back for a very short time. Each thread that waits for the lock then
starts its wait again. In a loop over the rows of a page, a read for each row holds all other threads until the loop
ends. So one read here fetches the values of many forms.
"""
from __future__ import annotations

import os
import secrets

NONCE_BYTES = 16
# The largest page takes a few of these reads.
NONCES_PER_READ = 4096

_ready: list[str] = []
# A child process must not give out the values of its parent.
os.register_at_fork(after_in_child=_ready.clear)


def take() -> str:
    """Return a new random value in hexadecimal digits. No value is given out twice."""
    while True:
        try:
            return _ready.pop()
        except IndexError:
            digits = secrets.token_hex(NONCE_BYTES * NONCES_PER_READ)
            size = 2 * NONCE_BYTES
            _ready.extend([digits[start:start + size] for start in range(0, len(digits), size)])
