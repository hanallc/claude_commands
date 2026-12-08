"""Check the one-time migration against an isolated copy of the stores."""
from __future__ import annotations

from contextlib import AbstractContextManager, chdir, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import UTC, datetime
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import BinaryIO, cast
import unittest
from unittest import mock

from scripts.aws_target import cloud_gate, ledger, run_cost
from scripts.buildlog import record, store
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED
from scripts.build_queue.progress_profile import profile_key
from scripts.lib import build_folders, conf_fixture, file_lock
from scripts.lib.testing_folders import PreparedTestRunsParent, test_run_folder
from scripts.production import migrate_gate_words as migration


def private_run_folder(test: unittest.TestCase) -> AbstractContextManager[Path]:
    """Give a run folder below a private folder of the test. The checkout can be a run copy that its run holds."""
    parent = Path(test.enterContext(tempfile.TemporaryDirectory())) / build_folders.TEST_RUNS_NAME
    build_folders.make_test_runs_parent(parent)
    return test_run_folder(PreparedTestRunsParent(parent))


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
        case = StateCopy(self.enterContext(private_run_folder(self)).resolve())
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
            "place": {"first_step": f"owner\t{old_gate}\tfull", "failed_step": f"owner\t{old_affected}\tfull"},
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
        call = json.dumps({"kind": "call", "step": old_gate, "note": json.dumps({"step": old_affected}),
                           "first_step": f"owner\t{old_affected}\t{old_gate}"}) + "\n"
        step = json.dumps({"kind": "step", "step": old_affected}) + "\n"
        tail = '{"step":' + json.dumps(old_gate)
        history = case.save(case.buildlog / "fixture" / "2026-01.jsonl", decoration + call + step + tail)
        pending = case.save(case.buildlog / "pending-steps" / "case.json", json.dumps({
            "row": {"step": old_gate, "failed_step": f"owner\t{old_affected}-extra\t{old_gate}"},
            "month_row_end": len(decoration + call),
        }))
        fixture = case.save(case.root / "test-runs" / "some" / "checkout" / "mg-case"
                            / migration.OLD_FIXTURE_FOLDER / "one" / "result.txt", "kept")

        def contents() -> dict[Path, bytes]:
            return {path: path.read_bytes() for path in case.root.rglob("*") if path.is_file()}

        def run_modes() -> list[str]:
            report = run_cost.gate_runs(ledger.CostLedger(case.aws), datetime.fromtimestamp(0, UTC),
                                        datetime.fromtimestamp(3, UTC), "us-east-2")
            return [run.mode for run in report.runs]

        self.assertCountEqual([row["mode"] for row in store.locked_rows(launches)],
                              [old_gate, old_gate, old_affected, old_affected])
        original = contents()
        preview = self.run_migration(case, "--dry-run")
        self.assertEqual(contents(), original)
        expected = {
            "AWS launch log": 4, "AWS cost ledger": 2, "AWS charge files": 0,
            "Admission progress profiles": 2, "Admission snapshots and sidecars": 2, "Admission journals": 2,
            "Pending buildlog steps": 1, "Retained gate fixture folders": 1, "Buildlog call and step history": 2,
        }
        self.assertEqual(preview.splitlines(), [
            *(f"{name}: would rewrite {n} records" for name, n in expected.items()), "Unidentified profile hashes: 0"])
        self.assertEqual(self.run_migration(case).splitlines(), [
            *(f"{name}: rewrote {n} records" for name, n in expected.items()), "Unidentified profile hashes: 0"])
        self.assertEqual(charges.read_bytes(), original[charges])
        self.assertEqual(cast(object, json.loads(cost.read_text())), {
            "gate_reservations": [{"mode": "gate"}, {"mode": "test-affected"}, {"mode": ""}],
            "inventories": [{"name": old_gate, "mode": old_gate}],
        })
        self.assertEqual(cast(object, json.loads(state.read_text())), {
            "profile": {"step": "gate"},
            "ended": {"kind": "EndedStepIdentity", "source": "step", "name": "test-affected"},
            "place": {"first_step": "owner\tgate\tfull", "failed_step": "owner\ttest-affected\tfull"},
            "unit": old_gate,
        })
        self.assertEqual(sidecar.read_text(), '{"step":"test-affected"}\n')
        self.assertEqual(times.read_text().strip(), '{"step": "gate"      }')
        self.assertEqual(cast(object, json.loads(pending.read_text())), {
            "row": {"step": "gate", "failed_step": f"owner\t{old_affected}-extra\t{old_gate}"},
            "month_row_end": len(decoration + call),
        })
        changed_lines = history.read_text().splitlines(keepends=True)
        self.assertEqual(changed_lines, [
            decoration, call.replace(json.dumps(old_gate), '"gate"      ', 1)
            .replace(f"owner\\t{old_affected}\\t", "owner\\ttest-affected\\t"),
            step.replace(json.dumps(old_affected), '"test-affected"', 1), tail,
        ])
        self.assertFalse(fixture.exists())
        self.assertEqual((fixture.parents[2] / "gate-tests" / "one" / "result.txt").read_text(), "kept")
        for key in (("fixture", "gate", "tests"),
                    ("fixture", "fixture-repo", "test-affected", "", "full", "", ["a", "b"], 2)):
            self.assertEqual((profile_root / profile_key(key) / "case.json").read_text(), '{"measurement":"fixture"}\n')
        self.assertCountEqual(run_modes(), ["gate", "test-affected"])
        after = contents()
        self.assertEqual(self.run_migration(case).splitlines(), [
            *(f"{name}: rewrote 0 records" for name in expected), "Unidentified profile hashes: 0"])
        self.assertEqual(contents(), after)

    def test_refuses_to_write_when_a_writer_holds_a_store_lock(self) -> None:
        case = StateCopy(self.enterContext(private_run_folder(self)).resolve())
        launches = case.save(case.aws / "cloud-gate-launches.jsonl",
                             json.dumps({"mode": migration.OLD_GATE}) + "\n")
        pending = case.save(case.buildlog / "pending-steps" / "case.json",
                            json.dumps({"row": {"step": migration.OLD_GATE}}))
        before = (launches.read_bytes(), pending.read_bytes())
        for lock_path in (case.aws / "cost-ledger.lock", case.aws / ledger.LAUNCH_JOURNAL_LOCK,
                          case.buildlog / record.LAUNCH_LOCK_NAME):
            with self.subTest(lock=lock_path.name), case.save(lock_path, "").open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                with self.assertRaisesRegex(ValueError, f"A writer holds .*{lock_path.name}"):
                    _ = migration.migrate(case.root, dry_run=False, host="fixture")
            self.assertEqual((launches.read_bytes(), pending.read_bytes()), before)

    def test_aws_writer_takes_the_journal_lock_before_opening_the_log(self) -> None:
        case = StateCopy(self.enterContext(private_run_folder(self)).resolve())
        append = store.locked_append

        def locked_append(path: Path):
            self.assertEqual(file_lock.probe_existing_exclusive(case.aws / ledger.LAUNCH_JOURNAL_LOCK),
                             file_lock.LockAvailability.HELD)
            return append(path)

        with mock.patch.object(store, "locked_append", side_effect=locked_append):
            cloud_gate.append_launch(case.aws, {"mode": "gate"}, gate_job=GATE_JOB_NOT_RECORDED)
        self.assertEqual(file_lock.probe_existing_exclusive(case.aws / ledger.LAUNCH_JOURNAL_LOCK),
                         file_lock.LockAvailability.AVAILABLE)
        [row] = store.locked_rows(case.aws / "cloud-gate-launches.jsonl")
        self.assertEqual(row["mode"], "gate")

    def test_migrates_distinct_affected_profiles_without_a_peak_journal(self) -> None:
        case = StateCopy(self.enterContext(private_run_folder(self)).resolve())
        old_word = migration.OLD_AFFECTED
        root = case.admission / "progress_profiles"
        saved = ("fixture", "repo-key", old_word, "selection", "package", "sample", ["a", "b"], 3)
        orphan: tuple[object, ...] = ("fixture", "another-repo", old_word, "", "full", "", [], "unknown")
        _ = case.save(case.admission / "state.json", json.dumps({"reservations": {"episode": {
            "repo": "sample", "repo_identity": "repo-key", "step": old_word, "shape": "selection",
            "test_scope": "package", "package": "sample", "filters": ["b", "a"],
            "test_width": {"kind": "RequestedTestWidth", "threads": 3},
        }}}))
        keys = case.save(case.root / "keys.json", json.dumps([orphan]))
        for key, name in ((saved, "saved.active"), (orphan, "orphan.json")):
            _ = case.save(root / profile_key(key) / name, name)
        self.assertIn("Admission progress profiles: rewrote 2 records",
                      self.run_migration(case, "--profile-keys", str(keys)))
        for key, name in ((saved, "saved.active"), (orphan, "orphan.json")):
            self.assertFalse((root / profile_key(key) / name).exists())
            new_key = (*key[:2], "test-affected", *key[3:])
            self.assertEqual((root / profile_key(new_key) / name).read_text(), name)
        self.assertIn("Admission progress profiles: rewrote 0 records",
                      self.run_migration(case, "--profile-keys", str(keys)))

    def test_scans_words_that_cross_chunk_boundaries(self) -> None:
        case = StateCopy(self.enterContext(private_run_folder(self)).resolve())
        row = json.dumps({"step": migration.OLD_GATE, "failed_step": f"owner\t{migration.OLD_AFFECTED}\tfull"}) + "\n"
        path = case.save(case.buildlog / "fixture" / "2026-01.jsonl", row + row)
        with mock.patch.object(migration, "SCAN_CHUNK", row.index(migration.OLD_GATE) + 2):
            self.assertEqual(migration.migrate_log(path, migration.STEP_FIELDS, dry_run=False), 2)
        self.assertEqual(len(path.read_text()), 2 * len(row))
        for line in path.read_text().splitlines():
            self.assertEqual(cast(object, json.loads(line)), {"step": "gate", "failed_step": "owner\ttest-affected\tfull"})

    def test_reports_unidentified_profile_hashes_and_keeps_their_records(self) -> None:
        case = StateCopy(self.enterContext(private_run_folder(self)).resolve())
        folder = case.admission / "progress_profiles"
        legacy = profile_key(("fixture", "orphan", migration.OLD_AFFECTED, "", "full", "", ["module"], 2))
        current = profile_key(("fixture", "other", "test", "", "full", "", ["module"], 2))
        _ = case.save(case.admission / "anon_peaks.jsonl", json.dumps({
            "repo": "other", "step": "test", "filters": ["module"], "test_threads": 2,
        }) + "\n")
        old_record = case.save(folder / legacy / "run.json", "old profile")
        new_record = case.save(folder / current / "run.json", "current profile")

        for arguments in (("--dry-run",), ()):
            with self.subTest(arguments=arguments):
                output = self.run_migration(case, *arguments)
                self.assertEqual(output.splitlines()[-2:], ["Unidentified profile hashes: 1", legacy])
                self.assertNotIn(current, output)
                self.assertEqual(old_record.read_text(), "old profile")
                self.assertEqual(new_record.read_text(), "current profile")

    def test_dry_run_skips_locked_peak_history_and_continues(self) -> None:
        case = StateCopy(self.enterContext(private_run_folder(self)).resolve())
        old_step = migration.OLD_AFFECTED
        key = ("fixture", "fixture-repo", old_step, "", "full", "", ["module"], 2)
        profile = case.save(case.admission / "progress_profiles" / profile_key(key) / "run.json", "profile")
        row = json.dumps({"repo": "fixture-repo", "step": old_step, "filters": ["module"], "test_threads": 2}) + "\n"
        peaks = case.save(case.admission / migration.PEAK_JOURNAL, row)
        times = case.save(case.admission / "queue_times.jsonl", row)
        month = case.save(case.buildlog / "fixture" / "2026-01.jsonl", row)
        errors = StringIO()
        flock = fcntl.flock

        def require_nonblocking(fd: int | BinaryIO, operation: int) -> None:
            self.assertTrue(operation & fcntl.LOCK_NB)
            flock(fd, operation)

        with peaks.open("rb") as writer:
            flock(writer, fcntl.LOCK_EX)
            with mock.patch.object(fcntl, "flock", side_effect=require_nonblocking), redirect_stderr(errors):
                output = self.run_migration(case, "--dry-run")
        self.assertIn(f"A writer holds {peaks}.", errors.getvalue())
        self.assertIn("Admission progress profiles: would rewrite 0 records", output)
        self.assertIn("Admission journals: would rewrite 1 records", output)
        self.assertIn("Buildlog call and step history: would rewrite 1 records", output)
        for path in (peaks, times, month):
            self.assertEqual(path.read_text(), row)
        self.assertEqual(profile.read_text(), "profile")

        output = self.run_migration(case, "--dry-run")
        self.assertIn("Admission progress profiles: would rewrite 1 records", output)
        self.assertIn("Admission journals: would rewrite 2 records", output)
        with mock.patch.object(fcntl, "flock", wraps=flock) as locks:
            output = self.run_migration(case)
        locks.assert_any_call(mock.ANY, fcntl.LOCK_SH)
        self.assertIn("Admission progress profiles: rewrote 1 records", output)

    def test_fixture_migration_rechecks_the_destination_with_both_names_held(self) -> None:
        case = StateCopy(self.enterContext(private_run_folder(self)).resolve())
        gate = case.root / "fixtures"
        source = gate / "g-retained" / "mg-fixture" / migration.OLD_FIXTURE_FOLDER
        target = source.with_name("gate-tests")
        _ = case.save(source / "result", "keep")
        hold = build_folders.hold_publication_names

        from collections.abc import Collection, Generator
        from contextlib import contextmanager

        @contextmanager
        def occupy_destination(names: Collection[build_folders.PublicationName], *,
                               extend: bool) -> Generator[build_folders.PublicationHold]:
            with hold(names, extend=extend) as acquired:
                self.assertEqual(set(names), {build_folders.PublicationName(gate, path) for path in (source, target)})
                target.mkdir()
                yield acquired

        with (mock.patch.object(build_folders, "configured_" + "gate_root", return_value=case.root / "host-root"),
              mock.patch.object(build_folders, "hold_publication_names", occupy_destination),
              self.assertRaisesRegex(ValueError, "Move the retained fixtures")):
            _ = migration.migrate_gate_folders(case.root, (gate,), dry_run=False)
        self.assertEqual((source / "result").read_text(), "keep")
        self.assertEqual(list(target.iterdir()), [])

    def test_nested_gate_parent_uses_the_registered_host_gate_root(self) -> None:
        case = StateCopy(self.enterContext(private_run_folder(self)).resolve())
        gate = case.root / "host-gate"
        nested = gate / "nested"
        source = nested / "g-retained" / "mg-fixture" / migration.OLD_FIXTURE_FOLDER
        _ = case.save(source / "result", "keep")
        names = (build_folders.PublicationName(gate, nested),)
        with (mock.patch.dict(os.environ, {"HOME": str(case.root / "home")}),
              conf_fixture.host_account_home(case.root / "home"),
              mock.patch.object(build_folders, "configured_gate_root", return_value=gate)):
            with build_folders.host_publications(), build_folders.hold_publication_names(names, borrow=False):
                pass
            self.assertEqual(migration.migrate_gate_folders(case.root, (nested,), dry_run=False), 1)
        self.assertFalse(source.exists())
        self.assertEqual((source.with_name("gate-tests") / "result").read_text(), "keep")

    def test_explicit_fixture_parent_does_not_register_a_host_root(self) -> None:
        case = StateCopy(self.enterContext(private_run_folder(self)).resolve())
        outer = case.root / "fixtures"
        host = outer / "configured-gate"
        source = outer / "g-kept" / "mg-one" / migration.OLD_FIXTURE_FOLDER
        _ = case.save(source / "result", "keep")
        (host / "suite").mkdir(parents=True)
        names = (build_folders.PublicationName(host, host / "suite"),)
        with (mock.patch.dict(os.environ, {"HOME": str(case.root / "home")}),
              conf_fixture.host_account_home(case.root / "home"),
              mock.patch.object(build_folders, "configured_" + "gate_root", return_value=host),
              build_folders.independent_publications()):
            with build_folders.host_publications(), build_folders.hold_publication_names(names):
                pass
            self.assertEqual(migration.migrate_gate_folders(case.root, (outer,), dry_run=False), 1)
        self.assertEqual((source.with_name("gate-tests") / "result").read_text(), "keep")

    def test_live_scan_finds_gate_test_runs_under_each_temporary_root(self) -> None:
        case = StateCopy(self.enterContext(private_run_folder(self)).resolve())
        system_tmp = case.root / "system-tmp"
        configured = case.root / "configured"
        environment = {name: str(case.root / name) for name in ("TMPDIR", "TEMP", "TMP")}
        temporary = (system_tmp, configured, *(Path(value) for value in environment.values()))
        suites = [parent / "gate-test-runs" / "nested" / "mg-case" for parent in temporary]
        for suite in suites:
            _ = case.save(suite / migration.OLD_FIXTURE_FOLDER / "result", "retained")

        def fixture_path(value: str) -> Path:
            return system_tmp if value == "/tmp" else Path(value)

        with (mock.patch.object(migration, "LIVE_ROOT", case.root),
              conf_fixture.host_account_home(case.root / "home"),
              mock.patch.object(migration, "Path", new=fixture_path),
              mock.patch.object(build_folders, "configured_" + "gate_root", return_value=configured),
              mock.patch.object(build_folders, "build_root", return_value=case.root / "build"),
              mock.patch.dict(os.environ, {**environment, "HOME": str(case.root / "home")}, clear=True)):
            self.assertEqual(migration.migrate_gate_folders(case.root, (), dry_run=False), len(suites))
        for suite in suites:
            self.assertFalse((suite / migration.OLD_FIXTURE_FOLDER).exists())
            self.assertEqual((suite / "gate-tests" / "result").read_text(), "retained")

    def test_finds_nested_gate_fixtures_only_in_retained_suite_folders(self) -> None:
        case = StateCopy(self.enterContext(private_run_folder(self)).resolve())
        case.buildlog.mkdir()
        fallback = case.root / "gate-test-runs" / "g-retained" / "gate-test-runs" / "mg-outer"
        outer = fallback / migration.OLD_FIXTURE_FOLDER
        inner = outer / "some-module" / "gate-test-runs" / "mg-inner" / migration.OLD_FIXTURE_FOLDER
        _ = case.save(inner / "result", "nested")
        custom = case.root / "custom"
        other = custom / "unrelated" / "mg-case" / migration.OLD_FIXTURE_FOLDER / "result"
        _ = case.save(other, "unrelated")
        retained = custom / "t-retained" / "gate-test-runs" / "mg-case"
        _ = case.save(retained / migration.OLD_FIXTURE_FOLDER / "result", "retained")

        self.assertIn("Retained gate fixture folders: rewrote 3 records",
                      self.run_migration(case, "--gate-parent", str(custom)))
        self.assertEqual((fallback / "gate-tests/some-module/gate-test-runs/mg-inner/gate-tests/result").read_text(),
                         "nested")
        self.assertFalse(outer.exists())
        self.assertEqual((retained / "gate-tests/result").read_text(), "retained")
        self.assertEqual(other.read_text(), "unrelated")

    def test_reclaims_only_migration_stages_under_the_writer_locks(self) -> None:
        case = StateCopy(self.enterContext(private_run_folder(self)).resolve())
        month = case.save(case.buildlog / "fixture/2026-01.jsonl", '{"step":"gate"}\n')
        stage = case.save(month.with_name(f".{month.name}{migration.STAGING_SUFFIX}"), "partial month")
        pending = case.save(case.buildlog / "pending-steps" / f".missing.json{migration.STAGING_SUFFIX}",
                            "partial document")
        other = case.save(month.with_name(f".{month.name}.other.tmp"), "other program's file")
        unexpected = case.save(month.with_name(f".notes.log{migration.STAGING_SUFFIX}"), "outside the store")

        _ = self.run_migration(case, "--dry-run")
        self.assertTrue(stage.is_file())
        self.assertTrue(pending.is_file())
        with month.open("rb") as writer:
            fcntl.flock(writer, fcntl.LOCK_EX)
            with self.assertRaisesRegex(ValueError, "A writer holds .*2026-01.jsonl"):
                _ = migration.migrate(case.root, dry_run=False, host="fixture")
            self.assertTrue(stage.is_file())
        _ = self.run_migration(case)
        self.assertFalse(stage.exists())
        self.assertFalse(pending.exists())
        self.assertEqual(month.read_text(), '{"step":"gate"}\n')
        self.assertEqual(other.read_text(), "other program's file")
        self.assertEqual(unexpected.read_text(), "outside the store")

    def test_live_write_uses_only_the_aws_launch_lock(self) -> None:
        fixture_home = self.enterContext(private_run_folder(self)).resolve()
        case = StateCopy(fixture_home / "state")
        live_root = fixture_home / ".local" / "state"
        live_root.parent.mkdir()
        live_root.symlink_to(case.root, target_is_directory=True)
        live = StateCopy(live_root)
        launches = case.save(case.aws / migration.AWS_LAUNCH_LOG, '{"mode":"merge-gate"}\n')
        retired = case.save(
            launches.with_name(f".{launches.name}{migration.STAGING_SUFFIX}"), "partial launch log")
        other_paths = (
            case.save(case.aws / migration.AWS_COST_LEDGER, '{"gate_reservations":[{"mode":"merge-gate"}]}'),
            case.save(case.admission / "state.json", '{"step":"merge-gate"}'),
            case.save(case.buildlog / "fixture/2026-01.jsonl", '{"step":"merge-gate"}\n'),
        )
        before = {path: path.read_bytes() for path in other_paths}
        with (mock.patch.object(migration, "LIVE_ROOT", live_root),
              mock.patch.dict(os.environ, {"HOME": str(fixture_home), "BUILD_TARGETS_STATE_DIR": ""}),
              mock.patch.object(migration, "retained_gate_folders", return_value=set()),
              case.save(case.aws / "cost-ledger.lock", "").open("rb") as cost_lock,
              case.save(case.admission / "lock", "").open("rb") as admission_lock):
            for lock in (cost_lock, admission_lock):
                fcntl.flock(lock, fcntl.LOCK_EX)
            with case.save(case.aws / ledger.LAUNCH_JOURNAL_LOCK, "").open("rb") as launch_lock:
                fcntl.flock(launch_lock, fcntl.LOCK_EX)
                with self.assertRaisesRegex(ValueError, f"A writer holds .*{ledger.LAUNCH_JOURNAL_LOCK}"):
                    _ = migration.migrate(case.root, dry_run=False, host="fixture")
                self.assertEqual(launches.read_text(), '{"mode":"merge-gate"}\n')
                self.assertTrue(retired.is_file())
            self.assertIn("AWS launch log: found 1 records", self.run_migration(live, "--dry-run"))
            self.assertTrue(retired.is_file())
            self.assertEqual(self.run_migration(live), "AWS launch log: rewrote 1 records\n")
            preview = self.run_migration(live, "--dry-run")
            self.assertIn("AWS launch log: found 0 records", preview)
            self.assertIn("AWS cost ledger: found 1 records", preview)
            self.assertEqual(self.run_migration(live), "AWS launch log: rewrote 0 records\n")
        self.assertEqual(cast(object, json.loads(launches.read_bytes())), {"mode": "gate"})
        self.assertEqual({path: path.read_bytes() for path in other_paths}, before)
        self.assertFalse(retired.exists())

    def test_live_preview_and_write_use_the_configured_aws_directory(self) -> None:
        fixture_home = self.enterContext(private_run_folder(self)).resolve()
        live = StateCopy(fixture_home / ".local" / "state")
        live.root.mkdir(parents=True)
        configured = fixture_home / "configured-targets"
        target = fixture_home / "targets"
        configured.symlink_to(target, target_is_directory=True)
        journal = target / "aws" / migration.AWS_LAUNCH_LOG
        old_row = '{"mode":"merge-gate"}\n'
        _ = live.save(journal, old_row)
        copied = StateCopy(fixture_home / "copy")
        copied_journal = copied.save(copied.aws / migration.AWS_LAUNCH_LOG, old_row)

        with (mock.patch.object(migration, "LIVE_ROOT", live.root),
              mock.patch.dict(os.environ, {"HOME": str(fixture_home), "BUILD_TARGETS_STATE_DIR": str(configured)}),
              mock.patch.object(migration, "retained_gate_folders", return_value=set())):
            self.assertIn("AWS launch log: found 1 records", self.run_migration(live, "--dry-run"))
            self.assertEqual(journal.read_text(), old_row)
            self.assertEqual(self.run_migration(live), "AWS launch log: rewrote 1 records\n")
            self.assertIn("AWS launch log: found 0 records", self.run_migration(live, "--dry-run"))
            self.assertIn("AWS launch log: would rewrite 1 records", self.run_migration(copied, "--dry-run"))

        self.assertEqual(cast(object, json.loads(journal.read_bytes())), {"mode": "gate"})
        self.assertEqual(copied_journal.read_text(), old_row)
        self.assertFalse((live.root / "build-targets").exists())

    def test_live_migration_refuses_a_relative_aws_state_directory(self) -> None:
        fixture_home = self.enterContext(private_run_folder(self)).resolve()
        live = StateCopy(fixture_home / ".local" / "state")
        live.root.mkdir(parents=True)
        configured = "targets"
        journal = fixture_home / configured / "aws" / migration.AWS_LAUNCH_LOG
        old_row = '{"mode":"merge-gate"}\n'
        _ = live.save(journal, old_row)

        with (mock.patch.object(migration, "LIVE_ROOT", live.root),
              mock.patch.dict(os.environ, {"HOME": str(fixture_home), "BUILD_TARGETS_STATE_DIR": configured}),
              mock.patch.object(migration, "retained_gate_folders", return_value=set()), chdir(fixture_home)):
            for options in (["--dry-run"], []):
                errors = StringIO()
                argv = ["migrate_gate_words.py", str(live.root), *options]
                with self.subTest(options=options), mock.patch.object(sys, "argv", argv), redirect_stderr(errors):
                    self.assertEqual(migration.main(), 1)
                self.assertIn("Set BUILD_TARGETS_STATE_DIR to the absolute path used by the queue service.",
                              errors.getvalue())
        self.assertEqual(journal.read_text(), old_row)
        self.assertFalse((journal.parent / ledger.LAUNCH_JOURNAL_LOCK).exists())
