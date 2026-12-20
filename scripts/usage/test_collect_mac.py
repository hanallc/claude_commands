"""Exercise the usage collector against invented source files."""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import unittest
from contextlib import AbstractContextManager, closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast, final
from unittest.mock import patch
from uuid import uuid4

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import staff
from scripts.usage import collect
from scripts.usage.collect import REMOTE_BOOTSTRAP, reader_payload
from scripts.usage.collect_test_support import (
    CODEX_ACTIVITIES,
    CLAUDE_ACTIVITIES,
    ACTIVITY_SESSION,
    ACTIVITY_THREAD,
    BLOCKED_SESSION,
    FIXTURES,
    MAC_PARENT,
    MAC_SECOND,
    MAC_THREAD,
    MacCollectorFixture,
    READABLE_SESSION,
)


@final
class RemoteReaderTests(unittest.TestCase):
    def test_payload_calls_history_root_without_production_modules(self) -> None:
        probe = """
import importlib.util
print(json.dumps({
    'history_root': str(sys.modules['scripts.lib.unit_runs'].history_root()),
    'production_available': importlib.util.find_spec('scripts.production') is not None,
}))
"""
        with TemporaryDirectory() as folder:
            expected = str(Path(folder) / "history")
            result = subprocess.run(
                [sys.executable, "-I", "-c", REMOTE_BOOTSTRAP + probe],
                input=reader_payload({}), capture_output=True, text=True, timeout=10,
                cwd=folder, env={"HOME": folder, "UNIT_HISTORY_DIR": expected},
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(cast(object, json.loads(result.stdout.splitlines()[-1])), {
            "history_root": expected, "production_available": False,
        })


@final
class MacCollectTests(MacCollectorFixture):
    def test_ssh_starts_before_local_collection_and_mac_turns_follow_local_turns(self) -> None:
        _ = shutil.copytree(self.mac_home / ".claude/projects", self.claude_root, dirs_exist_ok=True)
        local = collect.collect_local
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(TEST_HANG_GUARD_SECS)
            port = cast(tuple[str, int], listener.getsockname())[1]

            def during_read(db: sqlite3.Connection, args: collect.CommandLine, sessions: set[collect.Agent]) -> None:
                with listener.accept()[0] as event:
                    event.settimeout(TEST_HANG_GUARD_SECS)
                    self.assertEqual(event.recv(7, socket.MSG_WAITALL), b"waiting")
                    event.sendall(b"1")
                    local(db, args, sessions)

            with patch.dict(os.environ, {"USAGE_TEST_WAIT_PORT": str(port)}), patch.object(collect, "collect_local", during_read):
                _ = self.mac_collect("wait_for_release")
        rows = self.rows("SELECT machine, min(rowid) AS first, max(rowid) AS last FROM turns GROUP BY machine ORDER BY first")
        self.assertEqual(self.values(rows, "machine"), [("natedev",), ("mac",)])
        self.assertLess(cast(int, rows[0]["last"]), cast(int, rows[1]["first"]))

    def test_remote_live_codex_reads_both_hard_links_with_main_cursors(self) -> None:
        native = str(uuid4())
        source = self.mac_rollout().with_name("rollout-live.jsonl")
        offset, _ = self.write_codex_session(source, native)
        alias = source.with_name("rollout-live-link.jsonl")
        alias.hardlink_to(source)

        _ = self.mac_collect()

        turns = self.rows("SELECT turn_key FROM turns WHERE agent_id = ? ORDER BY turn_key", (native,))
        self.assertEqual(self.all_values(turns), [(f"{path.name}:{offset}",) for path in sorted((source, alias))])
        self.assertEqual(self.values(self.rows("SELECT context FROM cursors WHERE path IN (?, ?)",
                                               (str(source), str(alias))), "context"), [(None,), (None,)])
        self.assert_source_additions(self.mac_collect().output, "codex", 0, "mac")

    def test_remote_codex_hard_link_keeps_the_saved_turn_key_after_path_replacement(self) -> None:
        native = str(uuid4())
        replacement = str(uuid4())
        members: list[staff.StaffRow] = []
        for session in (native, replacement):
            member = staff.StaffId(str(uuid4()))
            members.append(staff.StaffRow(member, "test_producer", f"i1716-{member[:8]}-4-producer", staff.StaffRoot(),
                                          current_session=staff.StaffId(session),
                                          ownership=staff.RecordedOwnership(1, "codex", "mac")))
        authority = self.root / "private-staff.json"
        _ = authority.write_text(staff.StaffSnapshot(tuple(members)).encode())
        _ = self.enterContext(cast(AbstractContextManager[object], patch.dict(os.environ, {"STAFF_FILE": str(authority)})))
        source = self.mac_home / ".codex/sessions/2026/10/11/rollout-job.jsonl"
        offset, _ = self.write_codex_session(source, native)
        _ = self.mac_collect()
        alias = source.with_name("rollout-earlier.jsonl")
        alias.hardlink_to(source)
        _ = self.mac_collect()
        self.assertEqual(self.values(self.turns("codex", native), "turn_key"), [(f"{source.name}:{offset}",)])
        source.unlink()
        replacement_offset, _ = self.write_codex_session(source, replacement)
        run = self.mac_collect()
        self.assert_source_additions(run.output, "codex", 1, "mac")
        self.assertEqual(self.values(self.turns("codex", native), "turn_key"), [(f"{source.name}:{offset}",)])
        self.assertEqual(self.values(self.turns("codex", replacement), "turn_key"),
                         [(f"{source.name}:{replacement_offset}",)])
        second_offset = alias.stat().st_size
        token_line = alias.read_bytes().splitlines(keepends=True)[2]
        self.append_bytes(alias, token_line.replace(b"21:34:59Z", b"21:35:05Z"))
        _ = self.mac_collect()
        self.assertEqual(self.values(self.turns("codex", native), "turn_key"),
                         [(f"{source.name}:{offset}",), (f"{source.name}:{second_offset}",)])

    def test_mac_job_receipt_replays_after_native_cleanup_and_rejects_a_bad_count(self) -> None:
        native = str(uuid4())
        job_id = f"i1716-{native[:8]}-4-reviewer"
        path = self.mac_home / ".codex/sessions/2026/10/11/rollout-job.jsonl"
        turn_offset, _ = self.write_codex_session(path, native)
        start = datetime.fromisoformat("2026-10-10T21:34:57+00:00")
        job = collect.DocumentUsageJob(job_id, "mac", "reviewer", "codex", native, start)
        turns = tuple(turn for turn in collect.read_file("mac", path, "codex", 0) if isinstance(turn, collect.Turn))
        self.assertEqual([turn.key for turn in turns], [f"{path.name}:{turn_offset}"])
        first = self.mac_collect()
        self.assertNotIn("document_jobs", first.output)
        folder = self.mac_home / ".local/state/usage-model/document-usage"
        _ = collect.write_job_usage(job, collect.JobUsageOutcome.INTERRUPTED, collect.CompleteJobUsage(),
                                    turns, folder=folder)
        filename = folder / collect.job_receipt_name(job_id)
        good = filename.read_bytes()
        bad = collect.json_fields(good)
        bad["turn_count"] = 0
        _ = filename.write_text(json.dumps(bad))
        refused = self.mac_collect()
        self.assertIn("mac document_jobs: 0 turns added; partial", refused.output)
        self.assertEqual(self.rows("SELECT * FROM document_usage_jobs"), [])
        _ = filename.write_bytes(good)
        overlap = self.mac_collect()
        self.assertIn("mac document_jobs: 0 turns added; ready", overlap.output)
        path.unlink()
        self.db_path.unlink()
        fresh = self.mac_collect()
        self.assertIn("mac document_jobs: 1 turns added; ready", fresh.output)
        replayed = self.mac_collect()
        self.assertIn("mac document_jobs: 0 turns added; ready", replayed.output)
        rows = self.rows("SELECT * FROM turns WHERE machine = 'mac' AND agent_id = ?", (native,))
        self.assertEqual(self.values(rows, "family", "role", "attribution", "input", "cache_write_5m", "cache_write_1h",
                                     "cache_read", "output"), [("codex", "reviewer", "recorded", 20, 0, 0, 10, 2)])
        self.assertEqual(self.values(self.rows("SELECT * FROM document_usage_jobs"), "job_id", "outcome", "capture"),
                         [(job_id, "interrupted", "complete")])
        self.assertEqual(filename.read_bytes(), good)

    def test_mac_imports_an_older_producer_start_without_changing_the_local_turn(self) -> None:
        identity, native = (staff.StaffId(str(uuid4())) for _ in range(2))
        remote_rollout = self.mac_home / ".codex/sessions/2026/10/11/rollout-producer.jsonl"
        local_rollout = self.codex_root / "2026/10/11/rollout-producer.jsonl"
        _ = self.write_codex_session(remote_rollout, native)
        _ = self.write_codex_session(local_rollout, native)
        start = datetime.fromisoformat("2026-10-10T21:34:58+00:00")
        receipt = staff.OwnerReceipt(identity, native, "codex", "mac", start)
        row = staff.StaffRow(identity, "test_producer", f"i1716-{identity[:8]}-4-producer", staff.StaffRoot(),
                             current_session=native, owner_receipts=(receipt,),
                             ownership=staff.RecordedOwnership(1, "codex", "mac"))
        authority = self.root / "private-staff.json"
        _ = authority.write_text(staff.StaffSnapshot(()).encode())
        with patch.dict(os.environ, {"STAFF_FILE": str(authority)}):
            _ = self.mac_collect()
            self.assertEqual(self.values(self.turns("codex", native), "role"), [(None,), (None,)])
            _ = authority.write_text(staff.StaffSnapshot((row,)).encode())
            for _ in range(2):
                _ = self.mac_collect()
                rows = self.rows("SELECT machine, role, attribution FROM turns WHERE agent_id = ? ORDER BY machine", (native,))
                self.assertEqual(self.all_values(rows), [("mac", "producer", "recorded"), ("natedev", None, "unassigned")])
                starts = self.rows("SELECT machine, family, at FROM producer_usage_starts WHERE agent_id = ?", (native,))
                self.assertEqual(self.all_values(starts), [("mac", "codex", start.isoformat())])

    def test_remote_session_files_keep_matching_request_and_edit_offsets_as_text_keys(self) -> None:
        sessions = self.mac_home / ".codex/sessions"
        shutil.rmtree(sessions)
        first = sessions / "2026/10/10/rollout-first.jsonl"
        second = sessions / "2026/10/11/rollout-second.jsonl"
        turn_offset, edit_offset = self.write_codex_session(first, MAC_THREAD)
        self.assertEqual(self.write_codex_session(second, MAC_THREAD), (turn_offset, edit_offset))
        run = self.mac_collect()
        turns = self.rows("SELECT * FROM turns WHERE machine = 'mac' AND family = 'codex'")
        edits = self.rows("SELECT * FROM edits WHERE machine = 'mac' AND family = 'codex'")
        self.assertEqual(len(turns), 2)
        self.assertEqual(len(edits), 2)
        self.assertCountEqual(self.values(turns, "turn_key"),
                              [(f"{first.name}:{turn_offset}",), (f"{second.name}:{turn_offset}",)])
        self.assertCountEqual(self.values(edits, "edit_key"),
                              [(f"{first.name}:{edit_offset}",), (f"{second.name}:{edit_offset}",)])
        self.assertEqual(self.values(turns, "input", "cache_read", "output"), [(20, 10, 2), (20, 10, 2)])
        self.assertEqual(run.stream["edit_records"], 4, "Two Codex edits and the fixture's two Claude edits")
        before_turns, before_edits = self.all_values(turns), self.all_values(edits)
        repeated = self.mac_collect()
        self.assertEqual(repeated.stream["measurement_records"], 0)
        with closing(sqlite3.connect(self.db_path)) as database, database:
            _ = database.execute("DELETE FROM cursors WHERE machine = 'mac' AND path = ?", (str(first),))
        moved = sessions / "2026/10/12" / second.name
        moved.parent.mkdir(parents=True)
        _ = second.rename(moved)
        replayed = self.mac_collect()
        self.assert_source_additions(replayed.output, "codex", 0, "mac")
        self.assertEqual(self.all_values(self.rows("SELECT * FROM turns WHERE machine = 'mac' AND family = 'codex'")),
                         before_turns)
        self.assertEqual(self.all_values(self.rows("SELECT * FROM edits WHERE machine = 'mac' AND family = 'codex'")),
                         before_edits)

    def test_mac_wire_carries_request_activity(self) -> None:
        self.write_activity_rollout(self.mac_home / ".codex/sessions/2026/10/13/rollout-activity.jsonl")
        self.write_activity_transcript(self.mac_home / ".claude/projects/project" / f"{ACTIVITY_SESSION}.jsonl")
        _ = self.mac_collect()
        self.assertEqual(self.activities("mac", "codex", ACTIVITY_THREAD), CODEX_ACTIVITIES)
        self.assertEqual(self.activities("mac", "claude", ACTIVITY_SESSION), CLAUDE_ACTIVITIES)

    def test_mac_without_a_checkout_matches_local_rows_and_writes_no_remote_files(self) -> None:
        before_entries = sorted(str(path.relative_to(self.mac_home)) for path in self.mac_home.rglob("*"))
        before = {str(path.relative_to(self.mac_home)): path.read_bytes()
                  for path in self.mac_home.rglob("*") if path.is_file()}
        self.claude_root = self.mac_home / ".claude/projects"
        self.codex_root = self.mac_home / ".codex/sessions"
        self.agents_path = self.mac_ledger()
        _ = shutil.copytree(self.mac_history(), self.root / ".local/state/plan-delegate/runs")
        run = self.mac_collect()
        turn_columns = ("family, kind, parent_id, agent_id, turn_key, at, model, effort, input, "
                        + "cache_write_5m, cache_write_1h, cache_read, output, before_first_edit, "
                        + "role, lens, attribution, lens_state, activity, wait_action")
        for table, columns, order in (
            ("turns", turn_columns, "family, parent_id, agent_id, turn_key"),
            ("compactions", "family, parent_id, agent_id, at", "family, parent_id, agent_id, at"),
            ("cursors", "path, offset", "path"),
        ):
            with self.subTest(table=table):
                scope = " AND path NOT LIKE '%/plan-delegate/runs/%'" if table == "cursors" else ""
                remote = self.rows(f"SELECT {columns} FROM {table} WHERE machine = 'mac'{scope} ORDER BY {order}")
                local = self.rows(f"SELECT {columns} FROM {table} WHERE machine = 'natedev'{scope} ORDER BY {order}")
                self.assertEqual(self.all_values(remote), self.all_values(local))
        self.assert_mac_fixture_totals()
        director = self.rows("SELECT role, attribution FROM turns WHERE machine = 'mac' AND agent_id = ?", (MAC_SECOND,))
        self.assertEqual(self.values(director, "role", "attribution"), [("director", "estimated")])
        self.assertEqual(run.stream["turn_records"], 8)
        self.assertEqual(run.stream["compaction_records"], 4)
        self.assertEqual(run.stream["opening_records"], 4)
        self.assertEqual(run.stream["edit_records"], 3)
        self.assertEqual(run.stream["cursor_records"], 4)
        self.assertGreater(run.stream["stdin_bytes"], 10_000)
        self.assertIn("BatchMode=yes", run.stream["options"])
        self.assertEqual(list(self.execution_directory.iterdir()), [])
        after = {str(path.relative_to(self.mac_home)): path.read_bytes()
                 for path in self.mac_home.rglob("*") if path.is_file()}
        self.assertEqual(after, before)
        self.assertEqual(sorted(str(path.relative_to(self.mac_home)) for path in self.mac_home.rglob("*")), before_entries)
        self.assert_source_states(run.output, "natedev", "ready")
        self.assert_source_states(run.output, "mac", "ready")
        diagnostics = self.mac_rows("role_log_sources")
        self.assertEqual(self.values(diagnostics, "problems", "state"), [(1, "ready")])

    def test_unlistable_mac_project_marks_claude_partial_and_keeps_complete_time(self) -> None:
        _ = self.mac_collect()
        previous = self.values(self.rows(
            "SELECT last_complete_at FROM turn_sources WHERE machine = 'mac' AND family = 'claude'"),
            "last_complete_at")
        blocked = self.add_listing_projects(self.mac_home / ".claude/projects")
        self.deny_listing(blocked)
        run = self.mac_collect()
        self.assert_family_state(run.output, "mac", "claude", "partial")
        self.assert_family_state(run.output, "mac", "codex", "ready")
        self.assert_source_additions(run.output, "claude", 1, "mac")
        rows = self.rows("SELECT agent_id, input, output FROM turns WHERE machine = 'mac' AND agent_id IN (?, ?)",
                         (READABLE_SESSION, BLOCKED_SESSION))
        self.assertEqual(self.values(rows, "agent_id", "input", "output"), [(READABLE_SESSION, 7, 9)])
        self.assertEqual(self.values(self.rows(
            "SELECT last_complete_at FROM turn_sources WHERE machine = 'mac' AND family = 'claude'"),
            "last_complete_at"), previous)

    def test_shorter_mac_files_are_read_again_from_zero(self) -> None:
        _ = self.mac_collect()
        for path, replacement in ((self.mac_transcript(MAC_SECOND), "claude-shorter.jsonl"),
                                  (self.mac_rollout(), "codex-shorter.jsonl")):
            before = path.stat().st_size
            _ = shutil.copyfile(FIXTURES / "mac/updates" / replacement, path)
            self.assertLess(path.stat().st_size, before)
        run = self.mac_collect()
        self.assert_source_additions(run.output, "claude", 1, "mac")
        self.assert_source_additions(run.output, "codex", 1, "mac")
        self.assertEqual(run.stream["cursor_records"], 2)
        replacement_rows = self.rows("SELECT family, model, effort, input, cache_read, output, before_first_edit FROM turns "
                                     + "WHERE machine = 'mac' AND at = '2026-10-10T21:35:25+00:00' ORDER BY family")
        self.assertEqual(self.values(replacement_rows, "family", "model", "effort", "input", "cache_read", "output",
                                     "before_first_edit"), [
            ("claude", "claude-haiku-4-5", "medium", 6, 0, 7, 1),
            ("codex", "gpt-6.1-sol", "high", 7, 5, 7, 1),
        ])
        for path in (self.mac_transcript(MAC_SECOND), self.mac_rollout()):
            cursor = self.rows("SELECT offset FROM cursors WHERE machine = 'mac' AND path = ?", (str(path),))
            self.assertEqual(self.values(cursor, "offset"), [(path.stat().st_size,)])

    def test_mac_incomplete_tail_recovers_prior_codex_model_effort_and_edit_context(self) -> None:
        _ = self.mac_collect()
        path = self.mac_rollout()
        complete_size = path.stat().st_size
        tail = (FIXTURES / "mac/updates/codex-append.jsonl").read_bytes()
        self.append_bytes(path, tail[:-9])
        incomplete = self.mac_collect()
        self.assertEqual(incomplete.stream["measurement_records"], 0)
        cursor = self.rows("SELECT offset FROM cursors WHERE machine = 'mac' AND path = ?", (str(path),))
        self.assertEqual(self.values(cursor, "offset"), [(complete_size,)])
        self.append_bytes(path, tail[-9:])
        completed = self.mac_collect()
        self.assert_source_additions(completed.output, "codex", 1, "mac")
        rows = self.rows("SELECT * FROM turns WHERE machine = 'mac' AND family = 'codex' ORDER BY at")
        self.assertEqual(self.values(rows[-1:], "model", "effort", "input", "cache_read", "output", "before_first_edit"),
                         [("gpt-6.1-sol", "low", 30, 30, 5, 0)])
        self.assertEqual(completed.stream["turn_records"], 1)

    def test_no_mac_after_full_read_records_skipped_and_preserves_complete_times(self) -> None:
        _ = self.mac_collect()
        complete_times = self.complete_times("mac")
        previous_sources = self.source_rows("mac")
        snapshot = self.all_values(self.mac_rows("turns"))
        output = self.collect()
        self.assert_source_states(output, "mac", "skipped")
        self.assert_source_states(output, "natedev", "ready")
        self.assertEqual(self.complete_times("mac"), complete_times)
        self.assertEqual(self.all_values(self.mac_rows("turns")), snapshot)
        self.assertFalse((self.root / "ssh-report.json").exists(), "A skipped pass cannot invoke fake SSH")
        for before, after in zip(previous_sources, self.source_rows("mac"), strict=True):
            self.assertGreaterEqual(datetime.fromisoformat(cast(str, after["read_at"])),
                                    datetime.fromisoformat(cast(str, before["read_at"])))

    def test_missing_mac_roots_record_missing_and_preserve_complete_times(self) -> None:
        _ = self.mac_collect()
        complete_times = self.complete_times("mac")
        shutil.rmtree(self.mac_home / ".claude/projects")
        shutil.rmtree(self.mac_home / ".codex/sessions")
        run = self.mac_collect()
        self.assert_source_states(run.output, "mac", "missing")
        self.assertEqual(self.complete_times("mac"), complete_times)
        self.assertEqual(run.stream["measurement_records"], 0)
        self.assertEqual(len(self.mac_rows("turns")), 6)

    def test_unchanged_mac_rerun_transfers_no_measurements_or_cursors(self) -> None:
        _ = self.mac_collect()
        snapshot = {table: self.all_values(self.mac_rows(table)) for table in ("turns", "compactions", "cursors")}
        previous_times = self.complete_times("mac")
        run = self.mac_collect()
        self.assertEqual(run.stream["measurement_records"], 0)
        self.assertEqual(run.stream["cursor_records"], 0)
        self.assert_source_additions(run.output, "claude", 0, "mac")
        self.assert_source_additions(run.output, "codex", 0, "mac")
        self.assert_source_states(run.output, "mac", "ready")
        for table, before in snapshot.items():
            self.assertEqual(self.all_values(self.mac_rows(table)), before, table)
        for before, after in zip(previous_times, self.complete_times("mac"), strict=True):
            self.assertGreater(datetime.fromisoformat(cast(str, after[1])), datetime.fromisoformat(cast(str, before[1])))

    def test_large_non_measurement_line_does_not_cross_the_mac_link(self) -> None:
        first = self.mac_collect()
        snapshot = self.all_values(self.mac_rows("turns"))
        ignored = json.dumps({"type": "user", "timestamp": "2026-10-10T21:36:00Z",
                              "message": {"content": "x" * (2 * 1024 * 1024)}}).encode("utf-8") + b"\n"
        source = self.mac_transcript(MAC_PARENT)
        self.append_bytes(source, ignored)
        run = self.mac_collect()
        self.assertEqual(run.stream["measurement_records"], 0)
        self.assertEqual(run.stream["cursor_records"], 1)
        self.assertLess(run.stream["forwarded_bytes"], len(ignored) // 8)
        self.assertLessEqual(run.stream["forwarded_bytes"], first.stream["forwarded_bytes"] + 8192)
        self.assertEqual(self.all_values(self.mac_rows("turns")), snapshot)
        cursor = self.rows("SELECT offset FROM cursors WHERE machine = 'mac' AND path = ?", (str(source),))
        self.assertEqual(self.values(cursor, "offset"), [(source.stat().st_size,)])



if __name__ == "__main__":
    _ = unittest.main()
