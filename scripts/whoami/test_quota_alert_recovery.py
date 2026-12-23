"""Quota alerts: recovery."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
from datetime import timedelta
from multiprocessing import get_context
from pathlib import Path
from typing import Literal, cast
from unittest import mock

from scripts.accounts import role_map
from scripts.lib import conf
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lib.fork_test_support import forked_main
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import write_registry
from scripts.production.staff_test_support import CHECKOUT, STAFF_SCRIPT, SharedStaffOwner
from scripts.whoami import agent_accounts, quota_alert
from scripts.whoami import quota_alert_test_support as support


def preload_tools() -> None:
    """Import both tools before the test installs its mocks or selects a temporary home."""
    from scripts.herdr import test_worker_panes
    from scripts.maintenance import agent_notes_job

    _ = test_worker_panes.WorkerPaneTests, agent_notes_job.main


def run_tool(arguments: list[str], environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Give each call a separate process with the imports of the clean parent."""
    def main() -> None:
        from scripts.agents import pane_record
        from scripts.production import showrunners
        from scripts.whoami import agent_notes, run_out

        # These modules set paths at import. Use the paths of this case in the child.
        home = Path.home()
        readings = home / ".local/state/agent-notes/readings.jsonl"
        run_out.STATE = readings.parent
        run_out.READINGS_LOG = readings
        quota_alert.SESSIONS = home / ".claude/sessions"
        quota_alert.PROTOCOL = home / ".claude/docs/quota_alerts.md"
        showrunners.NOTIFIER_STATE_DIR = Path(environment["NOTIFIER_STATE_DIR"])
        showrunners.SHOWRUNNER_STATE_DIR = Path(environment["SHOWRUNNER_STATE_DIR"])
        pane_record.RECORD_DIR = Path(environment["HERDR_PANE_RECORD_DIR"])
        if arguments[0] == "worker":
            _, registry, name, host, port = arguments
            support.launch_saved_worker(registry, name, host, port)
        else:
            with mock.patch.object(agent_notes, "READINGS_LOG", readings):
                support.quota_entry_case(arguments[1:])

    return forked_main(main, ["-c", *arguments[1:]], environment, Path(__file__).resolve().parents[2],
                       timeout=TEST_HANG_GUARD_SECS)


def setUpModule() -> None:
    global tools, owner_server
    owner_server = SharedStaffOwner(Path(unittest.enterModuleContext(tempfile.TemporaryDirectory())))
    unittest.addModuleCleanup(owner_server.close)
    if sys.platform == "linux":
        home = unittest.enterModuleContext(tempfile.TemporaryDirectory())
        tools = unittest.enterModuleContext(ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")))
        with mock.patch.dict(os.environ, {"HOME": home, "XDG_STATE_HOME": str(Path(home) / "state")}):
            tools.submit(preload_tools).result(timeout=TEST_HANG_GUARD_SECS)
    support.setUpModule()


tools: ProcessPoolExecutor
owner_server: SharedStaffOwner


def quota_entry(case: support.CodexZeroEpisodeFixture, host: str, entry: support.QuotaEntry, *,
                left: int = 0) -> subprocess.CompletedProcess[str]:
    if sys.platform != "linux":
        return support.run_quota_entry(case, host, entry, left=left)
    assert Path.home() == case.root and os.environ.get("QUOTA_TEST_ROLE")
    peer_map = role_map.encode_role_map(role_map.read_authoritative_role_map())
    arguments = ["quota", host, entry, case.now.isoformat(), str(left), json.dumps(sorted(case.credits)), peer_map]
    environment = {**os.environ, "CODEX_HOME": str(case.root / ".codex1")}
    return tools.submit(run_tool, arguments, environment).result()


def launch_worker(path: Path, name: str, host: str) -> subprocess.CompletedProcess[str]:
    with mock.patch.dict(os.environ, {"STAFF_TEST_CHECKOUT": str(CHECKOUT), "STAFF_TEST_SCRIPT": str(STAFF_SCRIPT)}):
        port = owner_server.port if host == "mac" else ""
    if sys.platform != "linux":
        return support.fresh_worker_launch(path, name, host, port)
    return tools.submit(run_tool, ["worker", str(path), name, host, port], dict(os.environ)).result()


class SavedFamilyQuotaTests(unittest.TestCase):
    def check_saved_family(self, family: Literal["claude", "codex"]) -> None:
        model = "opus" if family == "claude" else "gpt-6-sol"
        for host in ("natedev", "mac"):
            for role_key in ("worker", "worker.implement"):
                for legacy_change in ("switch", "restoration"):
                    with self.subTest(host=host, role=role_key, legacy_change=legacy_change), ExitStack() as scope:
                        case = set_up_fixture(scope.callback, support.CodexZeroEpisodeFixture())
                        role_name = support.manual_role_name("fixture")
                        _ = scope.enter_context(support.manual_quota_role(role_name))
                        path = conf.path("models")
                        readings = case.readings(case.now)
                        owner = readings.selected_account
                        assert isinstance(owner, agent_accounts.KnownCodexAccount)
                        support.seed_legacy_family_change(owner, case.now - timedelta(minutes=1), legacy_change)
                        _ = write_registry(path, {"roles": {role_key: f"{family}:{model}:high"}},
                                           base_text=support.REGISTRY)
                        before = (path.read_bytes(), path.stat().st_mtime_ns)
                        _ = case.note(1, "off")
                        if legacy_change == "restoration":
                            refreshed = quota_entry(case, host, "refresh")
                            self.assertEqual(refreshed.returncode, 0, refreshed.stdout + refreshed.stderr)
                            self.assertIn("codex1: 0% left", refreshed.stdout)
                            self.assertIn("notes refreshed; nobody was told", refreshed.stdout)
                            self.assertNotIn("phone ", refreshed.stdout)
                            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
                        refused = quota_entry(case, host, "blocked")
                        self.assertEqual(refused.returncode, 0, refused.stdout + refused.stderr)
                        self.assertIn("phone quota.codex_refused: Codex work stopped for lack of usage", refused.stdout)
                        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

                        exhausted = quota_entry(case, host, "alert")
                        self.assertEqual(exhausted.returncode, 0, exhausted.stdout + exhausted.stderr)
                        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
                        saved = cast(quota_alert.StoredState, json.loads(quota_alert.STATE.read_text()))
                        self.assertNotIn("closed_family_changes", saved)
                        self.assertNotIn("pending_switch", saved)
                        self.assertNotIn("restoration_owed", saved)
                        self.assertNotIn("switch", saved)

                        _ = case.note(1, "off", left=80)
                        recovered = quota_entry(case, host, "timer", left=80)
                        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
                        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
                        after = cast(quota_alert.StoredState, json.loads(quota_alert.STATE.read_text()))
                        self.assertNotIn("closed_family_changes", after)

                        started = launch_worker(path, role_name + "-impl", host)
                        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
                        native, *arguments = started.stdout.splitlines()
                        self.assertEqual(native, family)
                        self.assertIn(model, arguments)

    def test_saved_codex_survives_quota_for_defaults_and_worker_kinds_on_both_hosts(self) -> None:
        self.check_saved_family("codex")

    def test_saved_claude_survives_quota_for_defaults_and_worker_kinds_on_both_hosts(self) -> None:
        self.check_saved_family("claude")


if __name__ == "__main__":
    _ = unittest.main()
