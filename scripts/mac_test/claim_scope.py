"""Claim scopes, kept apart from claim_state so a placement import stays small (L643)."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RepositoryScope:
    """A claim that excludes only other claims for the same repository."""

    name: str
    key: str = ""


@dataclass(frozen=True)
class WholeMacScope:
    """This claim names no repository and excludes every other claim."""


ClaimScope = RepositoryScope | WholeMacScope


WHOLE_MAC = WholeMacScope()
