"""Provide private credit settings and Claude credit responses for tests."""
from __future__ import annotations

from dataclasses import dataclass
import unittest
from unittest import mock

from scripts.whoami import agent_accounts

TEST_CREDIT_ACCOUNTS = ("codex1", "codex2", "codex3", "codex4")


@dataclass(frozen=True)
class ClaudeCreditCase:
    name: str
    response: dict[str, object]
    credit_usage: agent_accounts.ClaudeCreditUsage
    cell: str


CLAUDE_CREDIT_CASES = (
    ClaudeCreditCase("null balance", {"spend": {"balance": None}, "extra_usage": {
        "is_enabled": True, "currency": "USD", "decimal_places": 2, "used_credits": 1250, "monthly_limit": 9000}},
        agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.ENABLED, spent_usd=12.50, limit_usd=90.0),
        "$12.50 / $90.00"),
    ClaudeCreditCase("number balance", {"spend": {"enabled": True, "balance": 100.0, "limit": 90}},
        agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.ENABLED, balance_usd=100.0, limit_usd=90.0),
        "$100.00"),
    ClaudeCreditCase("money object balance", {"spend": {"enabled": False,
        "balance": {"amount_minor": 12345, "currency": "USD", "exponent": 3},
        "used": {"amount_minor": 290, "currency": "USD", "exponent": 2},
        "cap": {"amount_minor": 10000, "currency": "USD", "exponent": 2}}},
        agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.DISABLED, 12.345, 2.9, 100.0), "$12.35"),
    ClaudeCreditCase("unknown balance", {"spend": {"enabled": "yes", "balance": {"amount_usd": 10},
        "limit": {"amount_minor": 12345, "currency": "EUR", "exponent": 2}, "used": True}},
        agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.UNKNOWN), "—"),
    ClaudeCreditCase("disabled with no balance", {"spend": {"enabled": False, "balance": None},
        "extra_usage": {"is_enabled": True, "used_credits": 1250, "monthly_limit": 9000}},
        agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.DISABLED, spent_usd=12.5, limit_usd=90.0), "—"),
)


def hold_credit_accounts(test: unittest.TestCase, labels: tuple[str, ...] = TEST_CREDIT_ACCOUNTS) -> set[str]:
    """Return the test's credit accounts; add or remove a label to change the setting."""
    held = set(labels)
    _ = test.enterContext(mock.patch.object(agent_accounts, "codex_credit_accounts", side_effect=lambda: frozenset(held)))
    return held


def set_credits(held: set[str], label: str, setting: str) -> None:
    """Apply a test's "on" or "off" for one account."""
    if setting == "off":
        held.discard(label)
    else:
        held.add(label)
