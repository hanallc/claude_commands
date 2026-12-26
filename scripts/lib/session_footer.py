"""Parse the model and effort that a live session shows in its footer."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from scripts.lib import codex_models_cache

CLAUDE_MODEL = r"(?:claude-)?[a-zA-Z]+[ -]\d+(?:[.-]\d+)*"
DISPLAY_EFFORT = r"low|medium|high|xhigh|max|ultra"
_CLAUDE_FOOTER_FIELD = re.compile(
    rf"\s*({CLAUDE_MODEL})(?:\s+(?P<effort>{DISPLAY_EFFORT}))?"
    + r"(?:\s+\d+(?:\.\d)?%(?:\s*…)?"  # Complete percentage.
    + r"|\s+\d+(?:\.\d?)?…"             # Cut inside the percentage.
    + r"|(?(effort)\s*…))?"             # A cut after the model alone can hide part of its version.
    + r"(?:\s+·.*)?\s*"
)
_CODEX_MODEL = r"gpt-[a-z0-9][a-z0-9.-]*"
_CODEX_MODEL_AND_EFFORT = re.compile(rf"(.+?) (none|minimal|{DISPLAY_EFFORT})(?: (?:fast|standard|flex))?")


@dataclass(frozen=True)
class ScreenModel:
    model: str = ""
    effort: str = ""


def claude_model_key(model: str) -> str:
    return re.sub(r"[ .]", "-", model.lower().removeprefix("claude-"))


def current_claude_model(footer: tuple[str, ...]) -> ScreenModel:
    """Read the model key and effort that Claude displays now. The full model ID is `claude-` and the key."""
    for line in footer:
        for field in line.split("|"):
            if status := _CLAUDE_FOOTER_FIELD.fullmatch(field):
                return ScreenModel(claude_model_key(status[1]), status["effort"] or "")
    return ScreenModel()


def codex_models(home: Path) -> dict[str, set[str]]:
    """Map each model ID and display name in the Codex catalog to its model IDs."""
    try:
        cache = codex_models_cache.read_models_cache(home / "models_cache.json", retry_delays=())
    except codex_models_cache.ModelsCacheUnreadable:
        return {}
    names: dict[str, set[str]] = {}
    for value in cast(list[object], cache["models"]):
        if not isinstance(value, dict):
            continue
        row = cast(dict[str, object], value)
        slug = row.get("slug")
        label = row.get("display_name")
        if isinstance(slug, str) and slug:
            names.setdefault(slug, set()).add(slug)
            if isinstance(label, str) and label:
                names.setdefault(label, set()).add(slug)
    return names


def _codex_model(name: str, catalog: dict[str, set[str]]) -> str:
    if name in catalog:
        slugs = catalog[name]
        return next(iter(slugs)) if len(slugs) == 1 else ""
    return name if re.fullmatch(_CODEX_MODEL, name) else ""


def current_codex_models(footer: tuple[str, ...], catalog: dict[str, set[str]]) -> set[ScreenModel]:
    """Read each full model ID and effort that Codex displays now. One entry is the usual result."""
    fields = {part.strip() for line in footer for part in line.split("|")}
    return {ScreenModel(model, match[2]) for part in fields if (match := _CODEX_MODEL_AND_EFFORT.fullmatch(part))
            and (model := _codex_model(match[1], catalog))}
