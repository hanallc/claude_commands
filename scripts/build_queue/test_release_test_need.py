"""Check the memory need of release and dev test runs."""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
import tempfile
from typing import cast, final, override
import unittest
from unittest import mock

from scripts.build_queue import admission_records as records, admission_service as service, step_estimator
from scripts.build_queue import admission_protocol as wire, snapshot_codec as codec
from scripts.build_queue import admission_state
from scripts.build_queue.admission_records import ExpectedPeak, GIB, RepositoryIdentity
from scripts.build_queue.admission_test_support import AdmissionFixture, InjectedCrash, only_admitted
from scripts.buildlog import index, store
from scripts.lint import memory_admit as gate
from scripts.lint.memory_test_support import admission_configuration_fixture

HOST = "test-host"
NOW = datetime(2026, 12, 24, 18, tzinfo=UTC)
ENDED = "2026-12-23T18:00:00+00:00"
REPOSITORY = RepositoryIdentity("https://example.org/test/workspace", "workspace", "workspace")
EXACT = "package(hana) & test(one_test)"
OTHER_FILTER = "package(hana) & test(other_test)"
PACKAGE = "package(hana)"
DEV_GIB = (11, 12, 13, 14, 14, 15, 15, 16, 17, 17)


def nextest(*options: str, expression: str = EXACT) -> list[str]:
    return ["cargo", "nextest", "run", *options, "-E", expression]


def headroom(peak_bytes: int) -> int:
    factor = records.read_memory_config(report=False).release_headroom
    return step_estimator.shape_headroom_bytes(peak_bytes, records.ReleaseHeadroom(factor))


@final
class ReleaseTestNeedTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "admission").mkdir()
        _ = self.enterContext(mock.patch.object(store, "host_name", return_value=HOST))

    def sample(self, arguments: list[str], *peaks: float, step: str = "nextest", call_id: str = "",
               repository: RepositoryIdentity = REPOSITORY, **fields: object) -> None:
        """Write one history row for each peak, with the selection of these arguments.

        The row leaves out a field with the value None.
        """
        selection = step_estimator.test_selection(arguments)
        for peak in peaks:
            row: dict[str, object] = {
                "host": HOST, "repo": repository.name, "repo_identity": repository.key, "step": step,
                "package": selection.package, "test_scope": selection.scope, "filters": list(selection.filters),
                "anon_peak_bytes": int(peak * GIB), "ended_at": ENDED, "call_id": call_id, "status": 0, **fields}
            store.append_line(self.root / "admission/anon_peaks.jsonl",
                              {name: value for name, value in row.items() if value is not None})

    def index_sample(self, arguments: list[str], gib: int, *, step: str = "nextest", call_id: str = "",
                     crates: int = 2, status: int | None = 0) -> None:
        with closing(sqlite3.connect(index.index_path_in(self.root))) as database, database:
            _ = database.execute("CREATE TABLE IF NOT EXISTS steps(host TEXT, repo TEXT, step TEXT, started_at TEXT, "
                                 + "ended_at TEXT, peak_mem_bytes INTEGER, argv TEXT, crates_compiled INTEGER, "
                                 + "repo_identity TEXT, call_id TEXT, status INTEGER, tests_run INTEGER)")
            _ = database.execute("INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)", (
                HOST, REPOSITORY.name, step, ENDED, ENDED, gib * GIB, json.dumps(arguments), crates,
                REPOSITORY.key, call_id, status))

    def fresh_sample(self, arguments: list[str], gib: int, call_id: str, *, status: int, profile: str = "release") -> None:
        """Write the history row and the index row of one test run that compiled nothing."""
        self.sample(arguments, gib, call_id=call_id, cargo_profile=profile, status=status)
        self.index_sample(arguments, gib, call_id=call_id, crates=0, status=status)

    def fresh_history(self) -> None:
        """Start a new history that holds one fresh dev run."""
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "admission").mkdir()
        self.fresh_sample(nextest(), 3, "dev", status=0, profile="dev")

    def estimate(self, arguments: list[str]) -> ExpectedPeak:
        config = admission_configuration_fixture()
        profile = step_estimator.step_estimate(
            arguments, str(self.root), records.INFER_FROM_ARGV, NOW, self.root, config.policy,
            first_peak_bytes=12 * GIB, share_percent=10,
            location=step_estimator.RepositoryLocation(REPOSITORY, "tree")).profile
        assert isinstance(profile, records.StepProfile)
        return profile.peak

    def test_release_and_dev_runs_read_their_own_history(self) -> None:
        self.sample(nextest(), *DEV_GIB, cargo_profile="dev")
        self.sample(nextest("--release"), 26.6, 27.7, cargo_profile="release")
        for options in (("--release",), ("-r",), ("--cargo-profile", "release"), ("--cargo-profile=release",)):
            with self.subTest(options=options):
                self.assertEqual(self.estimate(nextest(*options)), ExpectedPeak(int(27.7 * GIB), "measured", 2))
        self.assertEqual(self.estimate(nextest()), ExpectedPeak(17 * GIB, "measured", 10))
        self.assertEqual(self.estimate(nextest("--profile", "release")), ExpectedPeak(17 * GIB, "measured", 10))

    def test_a_release_run_without_release_history_adds_the_release_headroom(self) -> None:
        self.sample(nextest(), *DEV_GIB, cargo_profile="dev")
        self.assertEqual(self.estimate(nextest("--release")), ExpectedPeak(headroom(17 * GIB), "measured", 10))

    def test_a_first_release_run_of_a_repository_adds_the_headroom_to_the_first_need(self) -> None:
        self.assertEqual(self.estimate(nextest("--release", expression=PACKAGE)),
                         ExpectedPeak(headroom(12 * GIB), "fallback", 0))

    def test_saved_arguments_prove_the_profile_of_an_old_row(self) -> None:
        release, dev = nextest("--release"), nextest()
        self.sample(release, 27.7, call_id="old-release")
        self.index_sample(release, 30, call_id="old-release")
        self.sample(dev, 11, call_id="old-dev")
        self.index_sample(dev, 12, call_id="old-dev")
        self.sample(dev, 13)
        self.assertEqual(self.estimate(release), ExpectedPeak(int(27.7 * GIB), "measured", 1))
        self.assertEqual(self.estimate(dev), ExpectedPeak(13 * GIB, "measured", 2))

    def test_another_filter_of_the_package_supplies_release_history(self) -> None:
        self.sample(nextest(), 11, cargo_profile="dev")
        self.sample(nextest("--release", expression=OTHER_FILTER), 27, cargo_profile="release")
        self.assertEqual(self.estimate(nextest("--release")), ExpectedPeak(27 * GIB, "measured", 1))

    def test_full_runs_keep_the_histories_apart(self) -> None:
        self.sample(nextest(expression=PACKAGE), *DEV_GIB, cargo_profile="dev")
        self.assertEqual(self.estimate(nextest("--release", expression=PACKAGE)),
                         ExpectedPeak(headroom(17 * GIB), "measured", 10))
        self.sample(nextest("--release", expression=PACKAGE), 27, cargo_profile="release")
        self.assertEqual(self.estimate(nextest("--release", expression=PACKAGE)), ExpectedPeak(27 * GIB, "measured", 1))
        self.assertEqual(self.estimate(nextest(expression=PACKAGE)), ExpectedPeak(17 * GIB, "measured", 10))

    def test_release_rows_of_other_repositories_do_not_replace_the_own_normal_need(self) -> None:
        other = RepositoryIdentity("https://example.org/test/other", "other", "other")
        self.sample(nextest(expression=PACKAGE), 17, cargo_profile="dev")
        self.sample(nextest("--release", expression=PACKAGE), 2, 2, 2, 2, 2, repository=other, cargo_profile="release")
        self.assertEqual(self.estimate(nextest("--release", expression=PACKAGE)),
                         ExpectedPeak(headroom(17 * GIB), "measured", 1))
        self.sample(nextest("--release", expression=PACKAGE), 27, cargo_profile="release")
        self.assertEqual(self.estimate(nextest("--release", expression=PACKAGE)), ExpectedPeak(27 * GIB, "measured", 1))

    def test_indexed_peaks_keep_the_histories_apart(self) -> None:
        self.index_sample(nextest(), 10)
        release = nextest("--release")
        dev_need = int(10 * GIB * step_estimator.ANON_SHARE)
        self.assertEqual(self.estimate(release), ExpectedPeak(headroom(dev_need), "buildlog", 1))
        self.index_sample(release, 30)
        self.assertEqual(self.estimate(release), ExpectedPeak(int(30 * GIB * step_estimator.ANON_SHARE), "buildlog", 1))
        self.assertEqual(self.estimate(nextest()), ExpectedPeak(dev_need, "buildlog", 1))

    def test_a_release_run_that_stopped_before_its_tests_cannot_lower_the_first_need(self) -> None:
        first_need = headroom(17 * GIB)
        for expression in (EXACT, PACKAGE):
            with self.subTest(expression=expression):
                self.sample(nextest(expression=expression), 17, cargo_profile="dev")
                release = nextest("--release", expression=expression)
                self.sample(release, 1, cargo_profile="release", status=101)
                self.index_sample(release, 1, status=101)
                self.assertEqual(self.estimate(release), ExpectedPeak(first_need, "measured", 1))
                self.sample(release, 30, cargo_profile="release", status=101)
                self.assertEqual(self.estimate(release), ExpectedPeak(30 * GIB, "measured", 2))
                self.sample(release, 6, cargo_profile="release", status=100)
                self.assertEqual(self.estimate(release), ExpectedPeak(30 * GIB, "measured", 2))

    def test_an_indexed_release_run_that_stopped_before_its_tests_cannot_lower_the_first_need(self) -> None:
        for expression in (EXACT, PACKAGE):
            with self.subTest(expression=expression):
                self.index_sample(nextest(expression=expression), 10)
                release = nextest("--release", expression=expression)
                self.index_sample(release, 1, status=101)
                first_need = headroom(int(10 * GIB * step_estimator.ANON_SHARE))
                self.assertEqual(self.estimate(release), ExpectedPeak(first_need, "buildlog", 1))
                self.index_sample(release, 30, status=101)
                self.assertEqual(self.estimate(release),
                                 ExpectedPeak(int(30 * GIB * step_estimator.ANON_SHARE), "buildlog", 2))

    def test_a_stopped_release_run_raises_the_need_of_the_finished_runs(self) -> None:
        for expression in (EXACT, PACKAGE):
            with self.subTest(expression=expression):
                self.sample(nextest(expression=expression), 17, cargo_profile="dev")
                release = nextest("--release", expression=expression)
                self.sample(release, 12, cargo_profile="release")
                self.sample(release, 20, cargo_profile="release", status=137)
                self.assertEqual(self.estimate(release), ExpectedPeak(20 * GIB, "measured", 1))

    def test_a_cargo_test_run_with_status_101_is_a_stopped_run(self) -> None:
        for names in ((), ("one_test",)):
            with self.subTest(names=names):
                dev = ["cargo", "test", "-p", "hana", *names]
                release = ["cargo", "test", "-p", "hana", "--release", *names]
                self.sample(dev, 17, step="test", cargo_profile="dev")
                self.sample(release, 12, step="test", cargo_profile="release")
                self.sample(release, 20, step="test", cargo_profile="release", status=101)
                self.assertEqual(self.estimate(release), ExpectedPeak(20 * GIB, "measured", 1))

    def test_ten_stopped_release_runs_cannot_lower_the_need_of_a_finished_run(self) -> None:
        for expression in (EXACT, PACKAGE):
            with self.subTest(expression=expression):
                self.sample(nextest(expression=expression), 17, cargo_profile="dev")
                release = nextest("--release", expression=expression)
                self.sample(release, 40, cargo_profile="release")
                self.sample(release, *[23] * 10, cargo_profile="release", status=101)
                self.assertEqual(self.estimate(release), ExpectedPeak(40 * GIB, "measured", 1))

    def test_a_stopped_run_of_the_package_cannot_replace_the_finished_workspace_peak(self) -> None:
        self.sample(nextest(), 17, cargo_profile="dev")
        self.sample(["cargo", "nextest", "run", "--workspace", "--release"], 40, cargo_profile="release")
        self.sample(nextest("--release"), 23, cargo_profile="release", status=101)
        self.assertEqual(self.estimate(nextest("--release")), ExpectedPeak(40 * GIB, "measured", 1))

    def test_a_stopped_row_cannot_replace_a_finished_indexed_peak(self) -> None:
        for expression in (EXACT, PACKAGE):
            for status in (101, None):
                with self.subTest(expression=expression, status=status), tempfile.TemporaryDirectory() as folder:
                    self.root = Path(folder)
                    (self.root / "admission").mkdir()
                    self.sample(nextest(expression=expression), 17, cargo_profile="dev")
                    release = nextest("--release", expression=expression)
                    self.index_sample(release, 60)
                    self.sample(release, 23, cargo_profile="release", status=status)
                    self.assertEqual(self.estimate(release),
                                     ExpectedPeak(int(60 * GIB * step_estimator.ANON_SHARE), "buildlog", 1))

    def test_an_indexed_release_run_without_a_status_is_a_stopped_run(self) -> None:
        self.sample(nextest(), 17, cargo_profile="dev")
        self.sample(nextest(expression=PACKAGE), 17, cargo_profile="dev")
        self.index_sample(nextest("--release"), 1, status=None)
        self.index_sample(nextest("--release", expression=PACKAGE), 1, status=None)
        for expression in (EXACT, PACKAGE):
            with self.subTest("no status", expression=expression):
                release = nextest("--release", expression=expression)
                self.assertEqual(self.estimate(release), ExpectedPeak(headroom(17 * GIB), "measured", 1))
                self.sample(release, 12, cargo_profile="release")
                self.index_sample(release, 40, status=None)
                self.assertEqual(self.estimate(release),
                                 ExpectedPeak(int(40 * GIB * step_estimator.ANON_SHARE), "buildlog", 2))
        with closing(sqlite3.connect(index.index_path_in(self.root))) as database, database:
            _ = database.execute("ALTER TABLE steps DROP COLUMN status")
        for expression in (EXACT, PACKAGE):
            with self.subTest("no status column", expression=expression):
                self.assertEqual(self.estimate(nextest("--release", expression=expression)),
                                 ExpectedPeak(int(40 * GIB * step_estimator.ANON_SHARE), "buildlog", 2))

    def test_a_new_package_uses_the_release_peak_of_the_workspace(self) -> None:
        workspace = ["cargo", "nextest", "run", "--workspace"]
        self.sample(["cargo", "build"], 9, step="build")
        self.sample(workspace, 14, cargo_profile="dev")
        self.assertEqual(self.estimate(nextest("--release")), ExpectedPeak(headroom(14 * GIB), "measured", 1))
        self.sample([*workspace, "--release"], 27, cargo_profile="release")
        self.assertEqual(self.estimate(nextest("--release")), ExpectedPeak(27 * GIB, "measured", 1))
        self.assertEqual(self.estimate(nextest()), ExpectedPeak(14 * GIB, "measured", 1))

    def test_fresh_runs_keep_the_histories_apart(self) -> None:
        release = nextest("--release")
        self.sample(nextest(), 3, call_id="dev", cargo_profile="dev")
        self.index_sample(nextest(), 4, call_id="dev", crates=0)
        with mock.patch.object(step_estimator, "is_fresh_test", return_value=True):
            self.assertEqual(self.estimate(release), ExpectedPeak(headroom(3 * GIB), "measured", 1))
            self.sample(release, 6, call_id="release", cargo_profile="release")
            self.index_sample(release, 7, call_id="release", crates=0)
            self.assertEqual(self.estimate(release), ExpectedPeak(6 * GIB, "measured", 1))
            self.assertEqual(self.estimate(nextest()), ExpectedPeak(3 * GIB, "measured", 1))

    def test_a_stopped_fresh_release_run_can_only_raise_the_need(self) -> None:
        release = nextest("--release")
        with mock.patch.object(step_estimator, "is_fresh_test", return_value=True):
            with self.subTest("no finished run"):
                self.fresh_history()
                self.fresh_sample(release, 1, "killed", status=137)
                self.assertEqual(self.estimate(release), ExpectedPeak(headroom(3 * GIB), "measured", 1))
            with self.subTest("ten smaller peaks"):
                self.fresh_history()
                self.fresh_sample(release, 6, "finished", status=0)
                for number in range(10):
                    self.fresh_sample(release, 4, f"killed-{number}", status=137)
                self.assertEqual(self.estimate(release), ExpectedPeak(6 * GIB, "measured", 1))
            with self.subTest("a larger peak"):
                self.fresh_history()
                self.fresh_sample(release, 6, "finished", status=0)
                self.fresh_sample(release, 9, "killed", status=137)
                self.assertEqual(self.estimate(release), ExpectedPeak(9 * GIB, "measured", 1))
            with self.subTest("the compile peak of a stopped run"):
                self.fresh_history()
                self.fresh_sample(release, 6, "finished", status=100)
                self.sample(release, 23, cargo_profile="release", status=101)
                self.assertEqual(self.estimate(release), ExpectedPeak(6 * GIB, "measured", 1))

    def test_the_cargo_profile_comes_from_the_flags_of_the_runner(self) -> None:
        cases: tuple[tuple[str, str], ...] = (
            ("cargo nextest run", "dev"),
            ("cargo nextest run --release", "release"),
            ("cargo nextest run -r", "release"),
            ("cargo nextest run --cargo-profile release", "release"),
            ("cargo nextest run --cargo-profile=release", "release"),
            ("cargo nextest run --cargo-profile fast-dev", "fast-dev"),
            ("cargo nextest run --cargo-profile test", "dev"),
            ("cargo nextest run --profile release", "dev"),
            ("cargo nextest run --profile=release", "dev"),
            ("cargo nextest run -P release", "dev"),
            ("cargo nextest run -- --release", "dev"),
            ("cargo nextest run --cargo-profile", ""),
            ("cargo test", "dev"),
            ("cargo test --release", "release"),
            ("cargo test --profile release", "release"),
            ("cargo test --profile=bench", "bench"),
            ("cargo test -- --release", "dev"),
            ("cargo t -r", "release"),
            ("env -- cargo nextest run --release", "release"),
            ("env NAME=value cargo test --release", "release"),
            ("cargo build --release", ""),
            ("", ""),
        )
        for command, profile in cases:
            with self.subTest(command=command):
                self.assertEqual(step_estimator.test_cargo_profile(command.split()), profile)

    def test_phase_need(self) -> None:
        config = replace(admission_configuration_fixture(), release_headroom=1.5, test_phase_margin=1.2)
        row: dict[str, object] = {"test_threads": 8, "repo_identity": REPOSITORY.key, "test_scope": "filtered",
                                  "package": "hana", "filters": ["one_test"]}

        def need(**fields: object) -> records.TestPhaseNeed | gate.NoTestPhaseNeed:
            return gate.test_phase_need({**row, **fields}, HOST, NOW, self.root, config=config, share_percent=10)

        def expected(peak_bytes: int) -> records.TestPhaseNeed:
            return records.TestPhaseNeed(peak_bytes, 1, 8, 8, "same_width", margin=1.2)

        self.assertEqual(need(cargo_profile="release"), gate.NoTestPhaseNeed("no_history"))
        self.sample(nextest(), 11, test_phase_peak_bytes=4 * GIB, test_threads=8, cargo_profile="dev")
        with self.subTest("no release history"):
            self.assertEqual(need(cargo_profile="release"), expected(6 * GIB))
            self.assertEqual(need(cargo_profile="release", test_threads=16),
                             records.TestPhaseNeed(12 * GIB, 1, 16, 8, "scaled_up", margin=1.2))
        for status in (137, None):
            self.sample(nextest("--release"), 9, test_phase_peak_bytes=GIB // 2, test_threads=8,
                        cargo_profile="release", status=status)
            with self.subTest("a stopped release run", status=status):
                self.assertEqual(need(cargo_profile="release"), expected(6 * GIB))
        self.sample(nextest("--release"), 27, test_phase_peak_bytes=20 * GIB, test_threads=8, call_id="old")
        self.index_sample(nextest("--release"), 30, call_id="old")
        with self.subTest("release history"):
            self.assertEqual(need(cargo_profile="release"), expected(20 * GIB))
            self.assertEqual(need(cargo_profile="release", test_threads=16),
                             records.TestPhaseNeed(40 * GIB, 1, 16, 8, "scaled_up", margin=1.2))
        for fields in ({"cargo_profile": "dev"}, {}):
            with self.subTest(fields=fields):
                self.assertEqual(need(**fields), expected(4 * GIB))


@final
class RecordedCargoProfileTests(unittest.TestCase):
    def finish(self, argv: tuple[str, ...], step: str = "nextest", *, forget_profile: bool = False,
               crash: bool = False) -> dict[str, object]:
        """Run one step through a service restart and return its history row.

        With crash, the service stops after it saved the end of the step and before it wrote the row.
        """
        with AdmissionFixture() as fixture:
            request = fixture.request(step=step)
            request = replace(request, argv=argv, sidecar=str(fixture.scope(request.owner)))
            grant = only_admitted(fixture.server.handle_request(request))
            fixture.scoped_peak(grant, 9 * GIB)
            if forget_profile:
                state = fixture.state_dir / "state.json"
                saved = state.read_text()
                self.assertIn('"cargo_profile"', saved)
                _ = state.write_text(saved.replace('"cargo_profile"', '"field_of_another_version"'))
                self.assertEqual(admission_state.read_state(fixture.state_dir).reservations[request.episode].cargo_profile, "")
            release = wire.ReleaseRequest("end", grant.reservation, 0)
            if crash:
                fixture.fault.stage = "after_finalization_intent"
                with self.assertRaises(InjectedCrash):
                    _ = fixture.server.handle_request(release)
                self.assertFalse(fixture.history())
            fixture.restart()
            self.assertEqual(fixture.server.handle_request(release), [wire.Ok()])
            row, = fixture.history()
            return row

    def test_a_new_test_row_carries_its_cargo_profile(self) -> None:
        for options, profile in (((), "dev"), (("--release",), "release"), (("--cargo-profile", "fast"), "fast")):
            with self.subTest(profile=profile):
                self.assertEqual(self.finish(("cargo", "nextest", "run", *options)).get("cargo_profile"), profile)

    def test_a_row_written_after_a_crash_carries_its_cargo_profile(self) -> None:
        row = self.finish(("cargo", "nextest", "run", "--release"), crash=True)
        self.assertEqual((row.get("cargo_profile"), row["status"]), ("release", 0))

    def test_a_compile_row_carries_no_test_profile(self) -> None:
        self.assertNotIn("cargo_profile", self.finish(("cargo", "check", "--release"), "check"))

    def test_saved_state_without_the_field_still_ends_its_step(self) -> None:
        row = self.finish(("cargo", "nextest", "run", "--release"), forget_profile=True)
        self.assertEqual(row["anon_peak_bytes"], 9 * GIB)
        self.assertNotIn("cargo_profile", row)

    def test_a_reservation_message_without_the_field_still_reads(self) -> None:
        with AdmissionFixture() as fixture:
            request = replace(fixture.request(), argv=("cargo", "nextest", "run", "--release"))
            _ = only_admitted(fixture.server.handle_request(request))
            row = service.reservation_row(fixture.server.reservations[request.episode])
            self.assertEqual(row.get("cargo_profile"), "release")
            encoded = cast(dict[str, object], codec.snapshot_value(row))
            del encoded["cargo_profile"]
            decoded = cast(records.Reservation, codec.parse_snapshot_value(encoded, records.Reservation))
            self.assertNotIn("cargo_profile", decoded)


if __name__ == "__main__":
    _ = unittest.main()
