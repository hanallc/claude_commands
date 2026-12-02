"""Private state paths for tests that run the agent notes pass."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
from typing import cast
from unittest.mock import patch

from scripts.accounts.home_test_support import scratch_accounts_config
from scripts.lint.memory_test_support import write_config_fixture
from scripts.whoami import agent_notes, codex_pacer, quota_alert, run_out


@contextmanager
def private_notes_state(root: Path) -> Generator[None]:
    """Use private configuration and state files for the notes pass."""
    pacer = root / "codex-pacer"
    with ExitStack() as stack:
        config = stack.enter_context(scratch_accounts_config())
        _ = (config / "models.conf").write_text("[direct.options]\n", encoding="utf-8")
        _ = write_config_fixture(config / "codex_pacer.conf")
        _ = write_config_fixture(config / "machines.conf")
        _ = cast(object, stack.enter_context(patch.dict(os.environ, {"MODELS_CONFIG_FILE": ""})))
        for module, name, path in (
            (agent_notes, "READINGS_LOG", root / "readings.jsonl"),
            (run_out, "READINGS_LOG", root / "readings.jsonl"),
            (quota_alert, "STATE", root / "quota_alert.json"),
            (codex_pacer, "STATE_DIR", pacer),
            (codex_pacer, "STATE_FILE", pacer / "state.json"),
            (codex_pacer, "PLAN_FILE", pacer / "plan.json"),
            (codex_pacer, "TIER_FILE", pacer / "tier"),
            (codex_pacer, "SESSIONS", root / ".codex/sessions"),
            (codex_pacer, "CODEX_CONFIG", root / ".codex/config.toml"),
        ):
            _ = stack.enter_context(patch.object(module, name, path))
        yield
