"""The request that the Accounts page sends to change the program of a live member."""
from __future__ import annotations

from typing import TypedDict, cast

from scripts.review_links import console


class MemberScope(TypedDict):
    group: str
    member: str


class ProgramTarget(TypedDict):
    profile: str
    account: str


class ProgramMove(TypedDict):
    scope: MemberScope
    target: ProgramTarget


def program_move(group: str, member: str, profile: str, account: str) -> ProgramMove:
    """Give the scope and the target of the page. The page test and the server tests use the same ones."""
    return ProgramMove(scope=MemberScope(group=group, member=member), target=ProgramTarget(profile=profile, account=account))


def save_program_move(move: ProgramMove, request_id: str) -> list[dict[str, object]]:
    """Preview and submit the move as the page does. Give the rows of the reply."""
    fields = {**move, "request_id": request_id}
    preview = console.accounts_move(console.accounts_move_request({**fields, "action": "preview"}))
    reply = console.accounts_move(console.accounts_move_request(
        {**fields, "action": "submit", "preview_id": preview["preview_id"]}))
    return cast(list[dict[str, object]], reply["members"])
