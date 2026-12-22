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
    ClaudeCreditCase("enabled with no balance or limit", {"spend": {"enabled": True, "balance": None},
        "extra_usage": {"is_enabled": True, "credits_can_pay": "yes", "disabled_reason": None, "used_credits": 0}},
        agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.ENABLED,
                                         spent_usd=0.0, credits_can_pay=agent_accounts.ClaudeCreditsCanPay.YES),
        "on · $0.00 spent"),
    ClaudeCreditCase("null balance", {"spend": {"balance": None}, "extra_usage": {
        "is_enabled": True, "credits_can_pay": True, "currency": "USD", "decimal_places": 2,
        "used_credits": 1250, "monthly_limit": 9000}},
        agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.ENABLED, spent_usd=12.50, limit_usd=90.0,
                                         credits_can_pay=agent_accounts.ClaudeCreditsCanPay.YES),
        "on · $12.50 spent of $90.00"),
    ClaudeCreditCase("number balance", {"spend": {"enabled": True, "balance": 46.75, "used": 9.25, "limit": 90}},
        agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.ENABLED,
                                         balance_usd=46.75, spent_usd=9.25, limit_usd=90.0),
        "on · $46.75 left · $9.25 spent of $90.00"),
    ClaudeCreditCase("balance only", {"spend": {"enabled": True, "balance": 27.50}},
        agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.ENABLED, balance_usd=27.50),
        "on · $27.50 left"),
    ClaudeCreditCase("cannot pay", {"spend": {"enabled": True, "balance": 16.5, "used": 9.25},
        "extra_usage": {"credits_can_pay": "no"}},
        agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.ENABLED, balance_usd=16.5,
                                         spent_usd=9.25, credits_can_pay=agent_accounts.ClaudeCreditsCanPay.NO),
        "on · cannot pay"),
    ClaudeCreditCase("disabled with money object balance", {"spend": {"enabled": False,
        "balance": {"amount_minor": 12345, "currency": "USD", "exponent": 3},
        "used": {"amount_minor": 290, "currency": "USD", "exponent": 2},
        "cap": {"amount_minor": 10000, "currency": "USD", "exponent": 2}},
        "extra_usage": {"credits_can_pay": False}},
        agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.DISABLED, 12.345, 2.9, 100.0,
                                         credits_can_pay=agent_accounts.ClaudeCreditsCanPay.NO), "off"),
    ClaudeCreditCase("unknown balance", {"spend": {"enabled": "yes", "balance": {"amount_usd": 10},
        "limit": {"amount_minor": 12345, "currency": "EUR", "exponent": 2}, "used": True}},
        agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.UNKNOWN), "—"),
    ClaudeCreditCase("unknown credit use with a balance", {"spend": {"balance": 17.5}},
        agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.UNKNOWN, balance_usd=17.5), "—"),
    ClaudeCreditCase("disabled with no balance", {"spend": {"enabled": False, "balance": None},
        "extra_usage": {"is_enabled": True, "used_credits": 1250, "monthly_limit": 9000}},
        agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.DISABLED, spent_usd=12.5, limit_usd=90.0), "off"),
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
