"""Give each form of a page its own random value without one system read for each form.

A read of random bytes gives the interpreter lock back for a very short time. Each thread that waits for the lock then
starts its wait again. In a loop over the rows of a page, a read for each row holds all other threads until the loop
ends. So one read here fetches the values of many forms.
"""
from __future__ import annotations

import os
import re
import secrets
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

NONCE_BYTES = 16
# The largest page takes a few of these reads.
NONCES_PER_READ = 4096

_ready: list[str] = []
# A child process must not give out the values of its parent.
os.register_at_fork(after_in_child=_ready.clear)


@dataclass(frozen=True)
class SignedPrefix:
    prefix: str
    token: str
    sign: Callable[[str], str]


@dataclass(frozen=True)
class PageForms:
    """The random values and the signatures in one page, so that each sent copy can get its own values."""
    nonces: list[str] = field(default_factory=list)
    signed: list[SignedPrefix] = field(default_factory=list)

    def renew(self, body: bytes) -> bytes:
        """Give each form a new random value and its signature."""
        fresh = {nonce: take() for nonce in self.nonces}
        for form in self.signed:
            nonce, state = form.prefix[:_DIGITS], form.prefix[_DIGITS:]
            if nonce in fresh:
                fresh |= _halves(form.token, form.sign(fresh[nonce] + state))
        return _replace(body, fresh)

    def without_values(self, body: bytes) -> bytes:
        """Remove the values that differ in two copies of the same page."""
        values = dict.fromkeys(self.nonces, "")
        for form in self.signed:
            if form.prefix[:_DIGITS] in values:
                values |= _halves(form.token, "")
        return _replace(body, values)


_DIGITS = 2 * NONCE_BYTES
_VALUE = re.compile(rb"[0-9a-f]{%d}" % _DIGITS)
_recording: ContextVar[PageForms | None] = ContextVar("page_forms", default=None)


def _halves(token: str, renewed: str) -> dict[str, str]:
    """A signature has the length of two random values."""
    return {token[:_DIGITS]: renewed[:_DIGITS], token[_DIGITS:]: renewed[_DIGITS:]}


def _replace(body: bytes, values: dict[str, str]) -> bytes:
    encoded = {old.encode(): new.encode() for old, new in values.items()}
    return _VALUE.sub(lambda found: encoded.get(found[0], found[0]), body)


@contextmanager
def recording() -> Generator[PageForms]:
    """Record the forms of the page that this block renders."""
    forms = PageForms()
    token = _recording.set(forms)
    try:
        yield forms
    finally:
        _recording.reset(token)


def record_signature(prefix: str, token: str, sign: Callable[[str], str]) -> None:
    if (forms := _recording.get()) is not None:
        forms.signed.append(SignedPrefix(prefix, token, sign))


def take() -> str:
    """Return a new random value in hexadecimal digits. No value is given out twice."""
    while True:
        try:
            nonce = _ready.pop()
        except IndexError:
            digits = secrets.token_hex(NONCE_BYTES * NONCES_PER_READ)
            size = 2 * NONCE_BYTES
            _ready.extend([digits[start:start + size] for start in range(0, len(digits), size)])
        else:
            if (forms := _recording.get()) is not None:
                forms.nonces.append(nonce)
            return nonce
