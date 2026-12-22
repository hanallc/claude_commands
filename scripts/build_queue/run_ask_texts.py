"""The names and lines of a run's ask for one machine (List 2602).

Each shown text of the ask lives here. verify.sh and mac_run.sh repeat only the argument name.
"""
from __future__ import annotations

from scripts.build_queue import admission_wire as wire

ASK_ARGUMENT = "--one-machine"
ANSWER_COMMAND = "answer-run"
ALLOW_ARGUMENT = "--allow"
REFUSE_ARGUMENT = "--refuse"
ASK_HELP = "the reason why this run needs one machine; the run waits until the producer of its unit answers"
_CLIENT = "~/.claude/scripts/lib/py ~/.claude/scripts/build_queue/admission_client.py"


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
