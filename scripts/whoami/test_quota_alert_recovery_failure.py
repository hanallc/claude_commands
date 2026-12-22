"""Quota alerts: recovery failure."""

from __future__ import annotations

import json
import unittest
from scripts.whoami import quota_alert_test_support as support
from scripts.whoami import quota_alert
from scripts.accounts import moves

setUpModule = support.setUpModule


class QuotaAlertTests(support.SeededQuotaReminderFixture):
    def test_mixed_routing_journal_closes_legacy_worker_wait_and_no_room_only_once(self) -> None:
        for kind in ("waited", "no room"):
            common = moves.MoveCommon(at=self.now.isoformat(), tool="codex", subject="workers", move_id=kind)
            entry: moves.MoveEntry = (moves.WaitedMove(**common, kind="waited", window="five_hour", reset=self.now.isoformat())
                if kind == "waited" else moves.NoRoomMove(**common, kind="no room", earliest_reset=self.now.isoformat()))
            path = moves.store_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as output:
                _ = output.write(json.dumps({**entry, "subject": "seats"}) + "\n")
        with moves.store_file().open("a", encoding="utf-8") as output:
            _ = output.write(json.dumps(dict(kind="routed to claude", at=self.now.isoformat(), tool="codex",
                fallback_at=self.now.isoformat(), owner="codex1", cause="refusal",
                why="Codex refused work for quota", moved=["direct"])) + "\n")
        _ = self.note("codex1.md", "active", "100")
        for _ in range(2):
            quota_alert._finish_workers_transitions(self.now)  # pyright: ignore[reportPrivateUsage]
            quota_alert._room_again(self.now)  # pyright: ignore[reportPrivateUsage]
        closing = [entry for entry in moves.read_moves() if entry["kind"] in ("wait ended", "room again")]
        self.assertCountEqual([(entry["kind"], entry["move_id"]) for entry in closing],
                              [("wait ended", "waited"), ("room again", "no room")])


if __name__ == "__main__":
    _ = unittest.main()
