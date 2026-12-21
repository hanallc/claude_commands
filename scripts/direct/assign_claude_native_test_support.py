"""Restore private Claude launcher fixtures at the path that Git records."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import shlex
import subprocess
import sys
import tempfile
from typing import ClassVar, override

from scripts.direct import assign_claude_test_support as support
from scripts.direct.test_phase_reservation import isolate_fixture_git, model_worktree_variables
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


# The fake CLI uses shell builtins for repeated agents and logs commands.
CLAUDE_REPLY_SHIM = r'''#!/bin/bash
set -euo pipefail
root="$STUB_CLAUDE_ROOT"
if [[ "$1" == logs ]]; then
    if [[ -f "$root/pane.bin" ]]; then cat "$root/pane.bin"; else printf 'stub Claude log\n'; fi
elif [[ "$1" == agents && "$2" == --json ]]; then
    if [[ -f "$root/unreadable_listing_once" ]]; then
        rm "$root/unreadable_listing_once"
        : > "$root/poll-ready"
        printf 'not JSON\n'
    else
        IFS= read -r status < "$root/worker_state" || true
        if [[ "$status" == busy ]]; then
            printf 'idle' > "$root/worker_state"
            : > "$root/poll-ready"
        fi
        cat "$root/listing-$status.json"
        printf '\n'
    fi
else
    exec __PYTHON__ "$root/claude-original.py" "$@"
fi
'''


class ClaudeLauncherFixture(support.AssignClaudeLauncherFixture):
    fixture_root: ClassVar[Path]
    fixture_seed: ClassVar[Path]
    fixture_checkout: ClassVar[Path]
    fixture_staff_parent: ClassVar[str]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        directory = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="launcher-claude-"))).resolve()
        cls.fixture_root = directory / "case"
        cls.fixture_seed = directory / "seed"
        cls.fixture_root.mkdir()
        builder = cls("runTest")
        builder.root = cls.fixture_root
        try:
            builder.prepare_fixture()
            cls.fixture_staff_parent = builder.staff_parent
            cls.fixture_checkout = builder.working_dir
        finally:
            builder.doCleanups()
        _ = cls.fixture_root.rename(cls.fixture_seed)

    @override
    def prepare_fixture(self) -> None:
        super().prepare_fixture()
        # Children can start after cleanup removes the disposable checkout.
        guard = Path("scripts/lib/python_startup/message_guard_test_support.py")
        for checkout in (self.root, self.root / ".claude"):
            (checkout / guard).unlink()
            (checkout / guard).symlink_to(Path(__file__).resolve().parents[2] / guard)
        # The Python fake records the worker ID and account environment for --bg.
        # It also prepares the listing replies.
        original = support.STUB_CLAUDE.replace(
            "    print(f'backgrounded",
            "    for status in ('busy', 'idle'):\n"
            + "        (root / f'listing-{status}.json').write_text(json.dumps([{'id': 'abc12345', 'sessionId': 'abc12345-' + str(uuid.uuid5(uuid.NAMESPACE_URL, name))[9:], 'name': name, 'status': status}]))\n"
            + "    print(f'backgrounded",
        )
        _ = (self.root / "claude-original.py").write_text(original)
        for status in ("busy", "idle", "gone"):
            rows = [] if status == "gone" else [{"id": "abc12345", "sessionId": "abc12345-2222-4333-8444-555555555555", "name": "fixture-impl", "status": status}]
            _ = (self.root / f"listing-{status}.json").write_text(json.dumps(rows))
        _ = (self.root / "claude-bin").write_text(self.cli_shim())

    @override
    def setUp(self) -> None:
        self.root: Path = self.fixture_root
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root)
        # Restore the absolute paths that Git records in the seed.
        _ = subprocess.run(["cp", "-Rp", f"{self.fixture_seed}/.", str(self.root)],
                           check=True, timeout=TEST_HANG_GUARD_SECS)
        self.history_dir: Path = self.root / "history"
        self.working_dir: Path = self.fixture_checkout
        self.config_file: Path = self.root / "direct.conf"
        self.prompt_file: Path = self.root / "implementation_prompt.md"
        self.assign_script: Path = self.root / "scripts/direct/assign.sh"
        isolate_fixture_git(self, self.root)
        self.model_environment: dict[str, str] = model_worktree_variables(self.root, self.root)
        self.__dict__["staff_parent"] = self.fixture_staff_parent

    def cli_shim(self) -> str:
        return CLAUDE_REPLY_SHIM.replace("__PYTHON__", shlex.quote(sys.executable))
