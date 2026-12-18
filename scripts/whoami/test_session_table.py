"""Stable account-session tables preserve the surrounding user-written body."""

from __future__ import annotations

import os
import difflib
import re
import tempfile
import unittest
from pathlib import Path
from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Self, override
from unittest.mock import patch


from scripts.message import roster

from scripts.whoami import session_table
from scripts.whoami import agent_notes
from scripts.whoami import agent_accounts
from scripts.whoami import five_hour
from scripts.whoami import note_file
from scripts.whoami.notes_state_test_support import private_notes_state
from scripts.accounts import accounts


LEGACY_ACCOUNT = roster.AccountLabel("claude 1")
OBSERVED_AT = datetime(2026, 10, 14, 12, tzinfo=timezone.utc)
# TIMESTAMPS from /etc/nixos/modules/linux/agent-sessions-snapshot.py.
SNAPSHOT_TIMESTAMPS = re.compile(
    r"^Snapshot taken |^date_modified:|^weekly_usage_checked_at:|^weekly_remaining_usage:"
    + r"|^credit_balance:|^resets:|^limit_reset:"
)


def snapshot_changes(before: str, after: str) -> list[str]:
    return [line for line in difflib.ndiff(before.splitlines(), after.splitlines())
            if line.startswith(("+ ", "- ")) and not SNAPSHOT_TIMESTAMPS.match(line[2:])]


class SessionTableTests(unittest.TestCase):
    def test_table_round_trips_escaped_cells_and_sorts_machine_role_name_id(self) -> None:
        rows = (
            session_table.SessionRow("zeta", "unit", "natedev", "/home/nate/worktrees/zeta", "unit-z"),
            session_table.SessionRow("review | api", "worker", "macbook", "/Users/nate/rust/api | ui", "thread-1"),
            session_table.SessionRow("runner", "showrunner", "natedev", "/srv/project", "runner-1"),
            session_table.SessionRow("alpha", "unit", "natedev", "/home/nate/worktrees/alpha", "unit-a"),
            session_table.SessionRow("alpha", "unit", "natedev", "/home/nate/worktrees/alpha", "unit-b"),
            session_table.SessionRow("scratch", "freestanding", "natedev", "/tmp/probe", "—"),
            session_table.SessionRow("kept", "unit", "macbook", "~/project", "stale-id",
                                     "2026-10-14T12:00:00+00:00"),
        )
        rendered = session_table.render_section(rows)
        self.assertIn("review \\| api", rendered)
        self.assertIn("~/rust/api \\| ui", rendered)
        self.assertIn("~/worktrees/zeta", rendered)
        parsed = session_table.section_rows(rendered)
        self.assertEqual([row.session_id for row in parsed],
                         ["stale-id", "thread-1", "runner-1", "unit-a", "unit-b", "unit-z", "—"])
        self.assertEqual(parsed[1].name, "review | api")
        self.assertEqual(parsed[1].folder, "~/rust/api | ui")
        self.assertEqual(session_table.render_section(parsed), rendered)

    def test_section_replacement_keeps_other_headings_and_body_in_place(self) -> None:
        section = session_table.render_section((
            session_table.SessionRow("director", "unit", "natedev", "/tmp/project", "sid-1"),
        ))
        for suffix in ("", "## My notes\n\nKeep the conclusion.\n", "# Appendix\nKeep the appendix.\n"):
            with self.subTest(suffix=suffix):
                body = "Introduction.\n\n## Live sessions\n\nOld table.\n\n" + suffix
                rewritten = session_table.replace_section(body, section)
                self.assertTrue(rewritten.startswith("Introduction.\n\n"))
                self.assertEqual(rewritten.count("## Live sessions"), 1)
                self.assertIn("sid-1", rewritten)
                self.assertNotIn("Old table", rewritten)
                if suffix:
                    self.assertTrue(rewritten.endswith(suffix))
                self.assertEqual(session_table.replace_section(rewritten, section), rewritten)

    def test_absent_section_is_appended_and_empty_rows_are_explicit(self) -> None:
        section = session_table.render_section(())
        self.assertIn("No live sessions.", section)
        self.assertEqual(session_table.section_rows(section), ())
        rewritten = session_table.replace_section("Keep this body.\n", section)
        self.assertTrue(rewritten.startswith("Keep this body.\n\n## Live sessions"))
        self.assertEqual(session_table.replace_section(rewritten, section), rewritten)

    def test_unparsable_rows_do_not_hide_valid_neighbors(self) -> None:
        section = ("## Live sessions\n\n| Session | Role | Machine | Folder | Session id |\n"
                   + "| --- | --- | --- | --- | --- |\n"
                   + "| good | unit | natedev | ~/project | sid |\n"
                   + "| bad | unit | natedev | missing cell |\n"
                   + "| bad role | nonsense | natedev | ~/project | sid2 |\n")
        self.assertEqual(session_table.section_rows(section), (
            session_table.SessionRow("good", "unit", "natedev", "~/project", "sid"),
        ))

    def refresh_note(self, root: Path, local: list[roster.RosterEntry], *,
                     at: datetime = OBSERVED_AT,
                     reports: tuple[agent_accounts.Report, ...] = ()) -> note_file.Note:
        class ObservationTime(datetime):
            @classmethod
            @override
            def now(cls, tz: tzinfo | None = None) -> Self:
                return cls.fromtimestamp(at.timestamp(), tz)

        selection = agent_accounts.ClaudeAccountsInUse(agent_accounts.UnreadableIdentity(Path.home() / ".claude", "fixture identity unavailable"), False, (), frozenset())
        with patch.dict(os.environ, {"HOME": str(root), "AGENT_NOTES_DIR": str(root),
                                     "XDG_STATE_HOME": str(root / "state")}), \
             private_notes_state(root / "state"), \
             patch.object(roster, "roster", return_value=roster.Roster(local, [])), \
             patch.object(roster, "peer_snapshot") as peer, \
             patch.object(agent_notes, "live_reports", return_value=list(reports)), \
             patch.object(accounts, "group_note_labels", return_value={}), \
             patch.object(agent_notes, "datetime", ObservationTime), \
             patch.object(five_hour, "watch", return_value=[]):
            _ = agent_notes.update_alert_pass(selection, root / ".codex")
        peer.assert_not_called()
        note = note_file.read_note(root / "claude1.md")
        assert isinstance(note, note_file.Note)
        return note

    def entry(self, *, machine: str = "natedev", label: roster.AccountAttribution = LEGACY_ACCOUNT) -> roster.RosterEntry:
        return roster.RosterEntry(machine, "claude", "unit director", "director", "working",
            roster.Messageable("session:peer-id"), "/home/nate/project", roster.NoShowrunner(),
            roster.NoDirector(), roster.NotAWorker(), session=roster.ClaudeSession("peer-id"), account=label)

    def test_local_legacy_label_lands_in_the_numbered_note(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _ = (root / "claude1.md").write_text("---\nlogin: user@example.invalid\n---\nKeep this body.\n")
            note = self.refresh_note(root, [self.entry()])
            self.assertEqual(note.get("sessions"), "1")
            self.assertNotIn("peer-id", note.text)
            self.assertIn("Keep this body.", note.text)
            self.assertFalse((root / "claude 1.md").exists())

    def test_unchanged_local_sessions_change_only_snapshot_ignored_lines(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _ = (root / "claude1.md").write_text("---\nlogin: user@example.invalid\n---\nKeep this body.\n")
            local = replace(self.entry(machine="natedev"), session=roster.ClaudeSession("local-id"))
            reports = (agent_accounts.Report("Claude", email="user@example.invalid",
                       quotas=[agent_accounts.Quota("Weekly", 40, OBSERVED_AT + timedelta(days=2))]),)
            first = self.refresh_note(root, [local], reports=reports)
            second = self.refresh_note(root, [local], at=OBSERVED_AT + timedelta(minutes=2), reports=reports)
            self.assertEqual(first.get("weekly_usage_checked_at"), second.get("weekly_usage_checked_at"))
            self.assertEqual(snapshot_changes(first.text, second.text), [])
            self.assertNotIn("observed-at", second.text)
            self.assertEqual(second.get("sessions"), "1")
            self.assertNotIn("last seen", second.text)

    def test_session_start_stop_move_and_unattributed_changes_remain_visible_to_snapshot(self) -> None:
        local = self.entry(machine="natedev")
        changed = replace(local, session=roster.ClaudeSession("new-id"))
        cases: tuple[tuple[list[roster.RosterEntry], list[roster.RosterEntry]], ...] = (
            ([], [local]), ([local], []),
            ([local], [replace(local, account=roster.AccountLabel("claude2"))]),
            ([local], [local, changed]),
            ([], [replace(local, account=roster.AccountUnread("unread"))]),
        )
        for before_rows, after_rows in cases:
            with self.subTest(before=before_rows, after=after_rows), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                _ = (root / "claude1.md").write_text("---\nlogin: user@example.invalid\n---\n")
                _ = (root / "claude2.md").write_text("---\nlogin: other@example.invalid\n---\n")
                before = self.refresh_note(root, before_rows)
                after = self.refresh_note(root, after_rows, at=OBSERVED_AT + timedelta(minutes=2))
                if any(isinstance(row.account, roster.AccountUnread) for row in after_rows):
                    self.assertEqual(after.get("sessions"), "0")
                else:
                    self.assertTrue(snapshot_changes(before.text, after.text))

    def test_local_refresh_reads_legacy_observation_without_rewriting_comment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _ = (root / "claude1.md").write_text(
                "---\nlogin: user@example.invalid\n---\n## Live sessions\n\n"
                + "| Session | Role | Machine | Folder | Session id |\n| --- | --- | --- | --- | --- |\n"
                + "| director | unit | mac | ~/project | peer-id <!-- observed-at: 2026-10-14T12:00:00+00:00 --> |\n")
            note = self.refresh_note(root, [], at=OBSERVED_AT + timedelta(hours=1))
            row = session_table.section_rows(note.text)[0]
            self.assertEqual(datetime.fromisoformat(row.observed_at), OBSERVED_AT)
            self.assertIn("observed-at", note.text)
            self.assertEqual(note.get("sessions"), "0")

    def test_kept_row_time_prefers_marker_then_machine_state_then_legacy_comment(self) -> None:
        row = session_table.SessionRow("peer", "unit", "mac", "~/project", "sid", observed_at="legacy")
        self.assertEqual(session_table.last_seen(row, {}).last_seen, "legacy")
        self.assertEqual(session_table.last_seen(row, {"mac": "recorded"}).last_seen, "recorded")
        marked = row._replace(last_seen="frozen")
        kept = session_table.last_seen(marked, {"mac": "newer"})
        self.assertEqual(kept.last_seen, "frozen")
        self.assertNotIn("observed-at", session_table.render_section((kept,)))
        self.assertEqual(session_table.last_seen(row._replace(observed_at=""), {}).last_seen, "unknown")

    def test_unread_local_identity_is_reported_and_never_says_no_live_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _ = (root / "claude1.md").write_text("---\nlogin: user@example.invalid\n---\n")
            unread = self.entry(machine="natedev", label=roster.AccountUnread("identity unreadable"))
            note = self.refresh_note(root, [unread])
            self.assertNotIn("## Live sessions", note.text)
            self.assertNotIn("No live sessions", note.text)
            self.assertEqual(note.get("sessions"), "0")

    def test_collection_uses_only_the_local_roster(self) -> None:
        local = self.entry()
        with (patch.object(roster, "roster", return_value=roster.Roster([local], [])) as read,
              patch.object(roster, "peer_snapshot") as peer):
            result = session_table.live_sessions({})
        read.assert_called_once_with({}, roster.ThisMachine())
        peer.assert_not_called()
        assert isinstance(result, session_table.ReadSessions)
        self.assertEqual(result.rows_by_label, {"claude1": (
            session_table.SessionRow("director", "unit", "natedev", "~/project", "peer-id"),)})

    def test_unreadable_local_roster_returns_no_sessions(self) -> None:
        with patch.object(roster, "roster", side_effect=OSError("registry unreadable")):
            self.assertEqual(session_table.live_sessions({}), session_table.ReadSessions({}, frozenset()))

    def test_collection_preserves_producer_and_session_roles(self) -> None:
        rows = [replace(self.entry(), role="producer"), replace(self.entry(), role="session")]
        with patch.object(roster, "roster", return_value=roster.Roster(rows, [])):
            result = session_table.live_sessions({})
        assert isinstance(result, session_table.ReadSessions)
        self.assertEqual([row.role for group in result.rows_by_label.values() for row in group], ["producer", "session"])

    def test_collection_maps_codex_threads_and_claude_ids_and_skips_unread_accounts(self) -> None:
        base = roster.RosterEntry("natedev", "codex", "worker", "impl", "working",
            roster.CannotReceiveMessages("between turns"), "/srv/project", roster.NoShowrunner(),
            roster.NoDirector(), roster.NotAWorker(), thread=roster.CodexThread("thread-1"),
            account=roster.AccountLabel("codex2"))
        unread = replace(base, name="unread", account=roster.AccountUnread("unknown identity"))
        no_id = replace(base, name="no id", thread=roster.NoCodexThread())
        with patch.object(roster, "roster", return_value=roster.Roster([base, unread, no_id], [])):
            result = session_table.live_sessions({})
        assert isinstance(result, session_table.ReadSessions)
        self.assertEqual([row.session_id for row in result.rows_by_label["codex2"]], ["thread-1", "—"])


if __name__ == "__main__":
    _ = unittest.main()
