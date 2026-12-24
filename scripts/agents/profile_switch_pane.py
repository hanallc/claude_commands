"""The Herdr pane that a profile switch saves and proves."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from scripts.herdr import herdr, herdr_types, pane_reader
from scripts.production import staff


class NoSourcePane(Enum):
    UNSAVED = "unsaved"


@dataclass(frozen=True)
class ProfileSwitchPane:
    session: str
    pane: str
    terminal: str

    def verify(self, client: herdr.Herdr) -> None:
        if client.session != self.session:
            raise ValueError("the Herdr session does not match the saved switch")
        herdr.forget_pane_evidence(self.session, self.pane)
        try:
            terminal = client.command_terminal(self.pane)
        except herdr_types.HerdrFailure as error:
            if isinstance(client.pane_row(self.pane), pane_reader.NoPane):
                raise herdr_types.HerdrFailure(f"{self.pane}: the saved pane is missing", "pane_not_found") from error
            raise
        if terminal != self.terminal:
            raise ValueError("the terminal does not match the saved switch")

    def observe(self, client: herdr.Herdr, family: staff.NativeFamily, *, native: str = "") -> herdr.ForegroundLaunch:
        self.verify(client)
        foreground = client.foreground_launch(self.pane, family)
        self.verify(client)
        if native and foreground.process.current_identity != native:
            raise ValueError("the destination native ID does not match the saved switch")
        return foreground
