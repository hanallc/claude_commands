"""The Sequence unlinks that the server holds for Undo."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from scripts.production import staff, the_list


@dataclass(frozen=True)
class SequenceUnlinkTarget:
    """Identify the member to unlink and the Sequence on the source card."""

    folder: Path
    keeper: staff.StaffId
    source: int
    number: int
    links: tuple[the_list.SequenceLink, ...]

    @property
    def removed_links(self) -> frozenset[the_list.SequenceLink]:
        return frozenset(link for link in self.links if link.involves(self.number))

    def replacement_links(self) -> set[the_list.SequenceLink]:
        kept = the_list.sequence_links_after_unlink(self.keeper, self.links, self.source, self.number)
        return kept.difference(self.links)


@dataclass(frozen=True)
class HeldSequenceUnlink:
    """An unlink that the server still holds for Undo."""

    hold: str
    target: SequenceUnlinkTarget
    undo_until: float


type HeldSequenceUnlinks = Mapping[Path, tuple[HeldSequenceUnlink, ...]]
