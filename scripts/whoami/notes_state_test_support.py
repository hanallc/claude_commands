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
from scripts.whoami import agent_notes, quota_alert, run_out


@contextmanager
def private_notes_state(root: Path) -> Generator[None]:
    """Use private configuration and state files for the notes pass."""
    with ExitStack() as stack:
        config = stack.enter_context(scratch_accounts_config())
        _ = (config / "models.conf").write_text("[roles]\n", encoding="utf-8")
        _ = write_config_fixture(config / "machines.conf")
        _ = write_config_fixture(config / "agent_notes.conf",
            "parts.notes.interval_seconds=120\nparts.notes.timeout_seconds=60\nusage.fast_read_percent=10\n")
        _ = cast(object, stack.enter_context(patch.dict(os.environ, {"MODELS_CONFIG_FILE": ""})))
        for module, name, path in (
            (agent_notes, "READINGS_LOG", root / "readings.jsonl"),
            (run_out, "READINGS_LOG", root / "readings.jsonl"),
            (quota_alert, "STATE", root / "quota_alert.json"),
        ):
            _ = stack.enter_context(patch.object(module, name, path))
        yield
