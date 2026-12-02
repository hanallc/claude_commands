"""Check the one-time migration against an isolated copy of the stores."""
from __future__ import annotations

from contextlib import redirect_stdout
from dataclasses import dataclass
from datetime import UTC, datetime
import fcntl
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from typing import cast
import unittest
from unittest import mock

from scripts.aws_target import ledger, run_cost
from scripts.build_queue.progress_profile import profile_key
from scripts.lib.testing_folders import test_run_folder
from scripts.production import migrate_gate_words as migration


@dataclass(frozen=True)
class StateCopy:
    root: Path

    @property
    def aws(self) -> Path:
        return self.root / "build-targets" / "aws"

    @property
    def buildlog(self) -> Path:
        return self.root / "buildlog"

    @property
    def admission(self) -> Path:
        return self.buildlog / "admission"

    def save(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(text)
        return path


class MigrateGateWordsTests(unittest.TestCase):
    def run_migration(self, case: StateCopy, *arguments: str) -> str:
        output = StringIO()
        argv = ["migrate_gate_words.py", str(case.root), "--host", "fixture", *arguments]
        with mock.patch.object(sys, "argv", argv), redirect_stdout(output):
            self.assertEqual(migration.main(), 0)
        return output.getvalue()

    def test_rewrites_the_stores_once_and_keeps_buildlog_offsets(self) -> None:
        case = StateCopy(self.enterContext(test_run_folder()).resolve())
        old_gate, old_affected = migration.WORDS
        launches = case.aws / "cloud-gate-launches.jsonl"
        rows: list[dict[str, object]] = []
        for number, mode in enumerate((old_gate, old_affected)):
            row = {"attempt": str(number), "mode": mode, "instance_type": "m7a.8xlarge"}
            rows.extend(({**row, "time": 1, "result": "launched"},
                         {**row, "time": 2, "result": "finished", "gate_s": 1}))
        _ = case.save(launches, "".join(json.dumps(row) + "\n" for row in rows))
        cost = case.save(case.aws / "cost-ledger.json", json.dumps({
            "gate_reservations": [{"mode": old_gate}, {"mode": old_affected}, {"mode": ""}],
            "inventories": [{"name": old_gate, "mode": old_gate}],
        }))
        charges = case.save(case.aws / "charges" / "2026-01-01.json",
                            json.dumps({"actual_usd": "0.5", "usage_type": old_gate}))
        state = case.save(case.admission / "state.json", json.dumps({
            "profile": {"step": old_gate},
            "ended": {"kind": "EndedStepIdentity", "source": "step", "name": old_affected},
            "unit": old_gate,
        }))
        sidecar = case.save(case.admission / "1-2-3.waiting", json.dumps({"step": old_affected}))
        times = case.save(case.admission / "queue_times.jsonl", json.dumps({"step": old_gate}) + "\n")
        _ = case.save(case.admission / "anon_peaks.jsonl", json.dumps({
            "host": "fixture", "repo": "fixture-repo", "step": old_affected, "filters": ["b", "a"],
            "test_threads": 2,
        }) + "\n")
        profile_root = case.admission / "progress_profiles"
        gate_key = ("fixture", old_gate, "tests")
        affected_key = ("fixture", "fixture-repo", old_affected, "", "full", "", ["a", "b"], 2)
        for key in (gate_key, affected_key):
            _ = case.save(profile_root / profile_key(key) / "case.json", '{"measurement":"fixture"}\n')
        decoration = json.dumps({"kind": "hold_event", "holder": old_gate}) + "\n"
        call = json.dumps({"kind": "call", "step": old_gate, "note": json.dumps({"step": old_affected})}) + "\n"
        step = json.dumps({"kind": "step", "step": old_affected}) + "\n"
        tail = '{"step":' + json.dumps(old_gate)
        history = case.save(case.buildlog / "fixture" / "2026-01.jsonl", decoration + call + step + tail)
        pending = case.save(case.buildlog / "pending-steps" / "case.json", json.dumps({
            "row": {"step": old_gate}, "month_row_end": len(decoration + call),
        }))

        def contents() -> dict[Path, bytes]:
            return {path: path.read_bytes() for path in case.root.rglob("*") if path.is_file()}

        original = contents()
        preview = self.run_migration(case, "--dry-run")
        self.assertEqual(contents(), original)
        expected = {
            "AWS launch log": 4, "AWS cost ledger": 2, "AWS charge files": 0,
            "Admission snapshots and sidecars": 2, "Admission journals": 2, "Admission progress profiles": 2,
            "Pending buildlog steps": 1, "Buildlog call and step history": 2,
        }
        self.assertEqual(preview.splitlines(), [f"{name}: would rewrite {n} records" for name, n in expected.items()])
        self.assertEqual(self.run_migration(case).splitlines(), [
            f"{name}: rewrote {n} records" for name, n in expected.items()])
        self.assertEqual(charges.read_bytes(), original[charges])
        self.assertEqual(cast(object, json.loads(cost.read_text())), {
            "gate_reservations": [{"mode": "gate"}, {"mode": "test-affected"}, {"mode": ""}],
            "inventories": [{"name": old_gate, "mode": old_gate}],
        })
        self.assertEqual(cast(object, json.loads(state.read_text())), {
            "profile": {"step": "gate"},
            "ended": {"kind": "EndedStepIdentity", "source": "step", "name": "test-affected"},
            "unit": old_gate,
        })
        self.assertEqual(sidecar.read_text(), '{"step":"test-affected"}\n')
        self.assertEqual(times.read_text().strip(), '{"step": "gate"      }')
        self.assertEqual(pending.read_text(), '{"row":{"step":"gate"},"month_row_end":' + str(len(decoration + call)) + '}\n')
        changed_lines = history.read_text().splitlines(keepends=True)
        self.assertEqual(changed_lines, [
            decoration, call.replace(json.dumps(old_gate), '"gate"      ', 1),
            step.replace(json.dumps(old_affected), '"test-affected"', 1), tail,
        ])
        for key in (("fixture", "gate", "tests"),
                    ("fixture", "fixture-repo", "test-affected", "", "full", "", ["a", "b"], 2)):
            self.assertEqual((profile_root / profile_key(key) / "case.json").read_text(), '{"measurement":"fixture"}\n')
        report = run_cost.gate_runs(ledger.CostLedger(case.aws), datetime.fromtimestamp(0, UTC),
                                    datetime.fromtimestamp(3, UTC), "us-east-2")
        self.assertCountEqual([run.mode for run in report.runs], ["gate", "test-affected"])
        after = contents()
        self.assertEqual(self.run_migration(case).splitlines(), [f"{name}: rewrote 0 records" for name in expected])
        self.assertEqual(contents(), after)

    def test_refuses_to_write_when_a_writer_holds_the_ledger_lock(self) -> None:
        case = StateCopy(self.enterContext(test_run_folder()).resolve())
        lock_path = case.save(case.aws / "cost-ledger.lock", "")
        launches = case.save(case.aws / "cloud-gate-launches.jsonl",
                             json.dumps({"mode": migration.OLD_GATE}) + "\n")
        before = launches.read_bytes()
        with lock_path.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaisesRegex(ValueError, "A writer holds .*cost-ledger.lock"):
                _ = migration.migrate(case.root, dry_run=False, host="fixture")
        self.assertEqual(launches.read_bytes(), before)

    def test_refuses_the_live_root_when_the_queue_is_running(self) -> None:
        case = StateCopy(self.enterContext(test_run_folder()).resolve())
        source = case.save(case.admission / "state.json", json.dumps({"step": migration.OLD_GATE}))
        with (mock.patch.object(migration, "LIVE_ROOT", case.root),
              mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                  args=[], returncode=0, stdout="active\n\nactive\n")) as command):
            with self.assertRaisesRegex(ValueError, "Stop build-admission.service build-admission.socket"):
                _ = migration.migrate(case.root, dry_run=False, host="fixture")
        command.assert_called_once()
        self.assertIn(migration.OLD_GATE, source.read_text())
