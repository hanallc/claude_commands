"""The command line argument of a run's ask for one machine (List 2602).

The service imports run_ask_texts, and it must not load argparse, so the argument lives here.
"""
from __future__ import annotations

import argparse
from collections.abc import Sequence
from typing import override

from scripts.build_queue.run_ask_texts import ASK_ARGUMENT, ASK_HELP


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
