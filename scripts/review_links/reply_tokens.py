"""Identify a reply wait, and read the reply codes of old commands and old records."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import NewType


# An earlier version made codes from this key file. The file can still be on the disk, so the server must not show it.
KEY_NAME = "reply-token.key"


class UnavailableReplyWait(OSError):
    """The server cannot find the reply wait of a saved delivery."""


RawReplyToken = NewType("RawReplyToken", str)
SavedReplyHash = NewType("SavedReplyHash", str)
ReplyExchangeId = NewType("ReplyExchangeId", str)


@dataclass(frozen=True)
class LegacyTokenReference:
    token: RawReplyToken = field(repr=False)


@dataclass(frozen=True)
class LegacyHashReference:
    digest: SavedReplyHash = field(repr=False)


@dataclass(frozen=True)
class InvalidReplyReference:
    """The delivery reference has no recognized format."""


type ReplyDeliveryReference = LegacyTokenReference | LegacyHashReference | ReplyExchangeId | InvalidReplyReference


@dataclass(frozen=True)
class LegacyReplyProof:
    """An old record has the hash of its reply code. A new wait has no code."""

    sha256: SavedReplyHash = field(repr=False)


@dataclass(frozen=True)
class MissingReplyProof:
    """The wait has no saved code hash."""


type ReplyProof = LegacyReplyProof | MissingReplyProof

MISSING_REPLY_PROOF = MissingReplyProof()


def valid(token: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9_-]{43}", token) is not None


def digest(token: RawReplyToken) -> SavedReplyHash:
    return SavedReplyHash(hashlib.sha256(token.encode("ascii")).hexdigest())


def valid_hash(value: str) -> bool:
    return re.fullmatch(r"[0-9a-f]{64}", value) is not None


def matches(expected: SavedReplyHash, token: RawReplyToken) -> bool:
    return valid(token) and digest(token) == expected


def exchange_id(expected: SavedReplyHash) -> ReplyExchangeId:
    """Identify an old wait by its saved code hash."""
    value = hashlib.sha256(b"review-reply-exchange:" + expected.encode("ascii")).hexdigest()
    return ReplyExchangeId("reply-" + value)


def matches_reference(expected: SavedReplyHash, reference: ReplyDeliveryReference) -> bool:
    if isinstance(reference, LegacyTokenReference):
        return matches(expected, reference.token)
    if isinstance(reference, LegacyHashReference):
        return reference.digest == expected
    return reference == exchange_id(expected)


def read_reference(value: str) -> ReplyDeliveryReference:
    """Read a delivery reference, including those from before the store move."""
    if valid(value):
        return LegacyTokenReference(RawReplyToken(value))
    if valid_hash(value):
        return LegacyHashReference(SavedReplyHash(value))
    if re.fullmatch(r"reply-[0-9a-f]{64}", value):
        return ReplyExchangeId(value)
    return InvalidReplyReference()
