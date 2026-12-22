"""The names and lines of a run's ask for one machine (List 2602).

Each shown text of the ask lives here. verify.sh and mac_run.sh repeat only the argument name.
"""
from __future__ import annotations

import argparse
from collections.abc import Sequence
from typing import override

from scripts.build_queue import admission_wire as wire

ASK_ARGUMENT = "--one-machine"
ANSWER_COMMAND = "answer-run"
ALLOW_ARGUMENT = "--allow"
REFUSE_ARGUMENT = "--refuse"
ASK_HELP = "the reason why this run needs one machine; the run waits until the producer of its unit answers"
_CLIENT = "~/.claude/scripts/lib/py ~/.claude/scripts/build_queue/admission_client.py"


class _ReasonAction(argparse.Action):
    """Take the reason. A type function does not serve, because argparse also gives it the empty default."""

    @override
    def __call__(self, parser: argparse.ArgumentParser, namespace: argparse.Namespace,
                 values: str | Sequence[object] | None, option_string: str | None = None) -> None:
        words = values.strip() if isinstance(values, str) else ""
        if not words:
            parser.error(f"{ASK_ARGUMENT} needs the reason in words")
        setattr(namespace, self.dest, words)


def add_ask_argument(parser: argparse.ArgumentParser) -> None:
    """Add the argument that asks for one machine. An absent argument gives an empty reason."""
    _ = parser.add_argument(ASK_ARGUMENT, dest="one_machine", metavar="REASON", action=_ReasonAction, default="",
                            help=ASK_HELP)


def waiting_line(ask: wire.RunAsk) -> str:
    """The line of a run that waits for the answer."""
    return f"queue: this run waits for producer {ask.producer} to allow one machine"


def refused_line(ask: wire.RunAsk, words: str) -> str:
    """The one line of a run that the producer refused."""
    return f"queue: producer {ask.producer} refused one machine for this run: {words}"


def producer_message(ask: wire.RunAsk) -> str:
    """The message that asks the producer for an answer."""
    answer = f"{_CLIENT} {ANSWER_COMMAND} {ask.number}"
    return (f"Build queue: a run of {ask.member} waits for you to allow one machine.\n"
            + f"Command: {ask.command}\nReason: {ask.words}\n"
            + f"Allow: {answer} {ALLOW_ARGUMENT} <machine>\n"
            + f'Refuse: {answer} {REFUSE_ARGUMENT} "<words>"')
