"""Check the memory need of release and dev test runs."""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import product
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from typing import cast, final, override
import unittest
from unittest import mock

from scripts.build_queue import admission_client as client, admission_records as records, admission_service as service, step_estimator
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
HANA = RepositoryIdentity("https://example.org/test/hana", "hana", "hana")
EXACT = "package(hana) & test(one_test)"
OTHER_FILTER = "package(hana) & test(other_test)"
PACKAGE = "package(hana)"
ALL = "all()"
STOPPED_STATUSES = (101, 137, 4, None)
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
        self.new_history()
        _ = self.enterContext(mock.patch.object(store, "host_name", return_value=HOST))

    def new_history(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "admission").mkdir()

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
                     crates: int = 2, status: int | None = 0, repository: RepositoryIdentity = REPOSITORY) -> None:
        with closing(sqlite3.connect(index.index_path_in(self.root))) as database, database:
            _ = database.execute("CREATE TABLE IF NOT EXISTS steps(host TEXT, repo TEXT, step TEXT, started_at TEXT, "
                                 + "ended_at TEXT, peak_mem_bytes INTEGER, argv TEXT, crates_compiled INTEGER, "
                                 + "repo_identity TEXT, call_id TEXT, status INTEGER, tests_run INTEGER)")
            _ = database.execute("INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)", (
                HOST, repository.name, step, ENDED, ENDED, gib * GIB, json.dumps(arguments), crates,
                repository.key, call_id, status))

    def fresh_sample(self, arguments: list[str], gib: int, call_id: str, *, status: int | None,
                     profile: str = "release", repository: RepositoryIdentity = REPOSITORY) -> None:
        """Write the history row and the index row of one test run that compiled nothing."""
        self.sample(arguments, gib, call_id=call_id, repository=repository, cargo_profile=profile, status=status)
        self.index_sample(arguments, gib, call_id=call_id, crates=0, status=status, repository=repository)

    def estimate(self, arguments: list[str], *, repository: RepositoryIdentity = REPOSITORY) -> ExpectedPeak:
        config = admission_configuration_fixture()
        profile = step_estimator.step_estimate(
            arguments, str(self.root), records.INFER_FROM_ARGV, NOW, self.root, config.policy,
            first_peak_bytes=12 * GIB, share_percent=10,
            location=step_estimator.RepositoryLocation(repository, "tree")).profile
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

    def test_a_stopped_release_run_changes_no_need(self) -> None:
        workspace = ["cargo", "nextest", "run", "--workspace", "--release"]
        for expression, finished, fresh in product(
                (EXACT, PACKAGE), ("none", "history", "index", "workspace", "fresh"), (False, True)):
            dev, release = nextest(expression=expression), nextest("--release", expression=expression)
            with (self.subTest(expression=expression, finished=finished, fresh=fresh),
                  mock.patch.object(step_estimator, "is_fresh_test", return_value=fresh)):
                self.new_history()
                self.sample(dev, 17, cargo_profile="dev")
                self.fresh_sample(dev, 3, "dev", status=0, profile="dev")
                if finished == "history":
                    self.sample(release, 12, cargo_profile="release", status=100)
                elif finished == "index":
                    self.index_sample(release, 40)
                elif finished == "workspace":
                    self.sample(workspace, 40, cargo_profile="release")
                elif finished == "fresh":
                    self.fresh_sample(release, 6, "finished", status=100)
                needs = [self.estimate(arguments) for arguments in (dev, release)]
                for gib in (1, 90):
                    for status in STOPPED_STATUSES:
                        call_id = f"{gib}-{status}"
                        self.sample(release, gib, call_id=call_id, status=status)
                        self.index_sample(release, gib, call_id=call_id, status=status)
                        self.sample(workspace, gib, cargo_profile="release", status=status)
                        self.fresh_sample(release, gib, f"fresh-{call_id}", status=status)
                    self.assertEqual([self.estimate(arguments) for arguments in (dev, release)], needs)

    def test_an_index_without_a_status_column_supplies_no_release_history(self) -> None:
        for expression in (EXACT, PACKAGE):
            with self.subTest(expression=expression):
                self.new_history()
                self.sample(nextest(expression=expression), 17, cargo_profile="dev")
                release = nextest("--release", expression=expression)
                self.index_sample(release, 1)
                self.index_sample(release, 90)
                with closing(sqlite3.connect(index.index_path_in(self.root))) as database, database:
                    _ = database.execute("ALTER TABLE steps DROP COLUMN status")
                self.assertEqual(self.estimate(release), ExpectedPeak(headroom(17 * GIB), "measured", 1))

    def test_cargo_test_counts_only_status_0_as_a_finished_release_run(self) -> None:
        for names in ((), ("one_test",)):
            with self.subTest(names=names):
                release = ["cargo", "test", "-p", "hana", "--release", *names]
                self.sample(release, 12, step="test", cargo_profile="release")
                self.sample(release, 1, 90, step="test", cargo_profile="release", status=101)
                self.assertEqual(self.estimate(release), ExpectedPeak(12 * GIB, "measured", 1))

    def test_a_new_package_uses_the_release_peak_of_the_workspace(self) -> None:
        workspace = ["cargo", "nextest", "run", "--workspace"]
        self.sample(["cargo", "build"], 9, step="build")
        self.sample(workspace, 14, cargo_profile="dev")
        self.assertEqual(self.estimate(nextest("--release")), ExpectedPeak(headroom(14 * GIB), "measured", 1))
        self.sample([*workspace, "--release"], 27, cargo_profile="release")
        self.assertEqual(self.estimate(nextest("--release")), ExpectedPeak(27 * GIB, "measured", 1))
        self.assertEqual(self.estimate(nextest()), ExpectedPeak(14 * GIB, "measured", 1))

    def test_a_hana_test_step_needs_at_least_a_full_run(self) -> None:
        full = nextest(expression=ALL)
        for step, narrow in (("nextest", nextest(expression=PACKAGE)), ("nextest", nextest()),
                             ("test", ["cargo", "test", "-p", "hana", "one_test"]), ("test", ["cargo", "test"]),
                             ("t", ["cargo", "t"])):
            for repository, expected in ((HANA, 15 * GIB), (REPOSITORY, GIB // 2)):
                with self.subTest(narrow=narrow, repository=repository.name):
                    self.new_history()
                    self.sample(full, 15, 15, 15, 15, 15, repository=repository)
                    self.sample(narrow, 0.5, 0.5, 0.5, 0.5, 0.5, step=step, repository=repository)
                    self.assertEqual(self.estimate(full, repository=repository).bytes, 15 * GIB)
                    self.assertEqual(self.estimate(narrow, repository=repository).bytes, expected)

    def test_a_hana_test_step_keeps_its_larger_need(self) -> None:
        self.sample(nextest(expression=ALL), 15, 15, 15, 15, 15, repository=HANA)
        for step, arguments in (("nextest", nextest()), ("test", ["cargo", "test"])):
            with self.subTest(step=step):
                self.sample(arguments, 20, step=step, repository=HANA)
                self.assertEqual(self.estimate(arguments, repository=HANA), ExpectedPeak(20 * GIB, "measured", 1))

    def test_a_fresh_hana_test_step_keeps_its_small_need(self) -> None:
        self.sample(nextest(expression=ALL), 15, 15, 15, 15, 15, repository=HANA)
        self.sample(nextest(), 2, repository=HANA)
        with mock.patch.object(step_estimator, "is_fresh_test", return_value=True):
            with self.subTest("no fresh history"):
                self.assertEqual(self.estimate(nextest(), repository=HANA), ExpectedPeak(2 * GIB, "measured", 1))
            self.fresh_sample(nextest(), 1, "fresh", status=0, profile="dev", repository=HANA)
            with self.subTest("fresh history"):
                self.assertEqual(self.estimate(nextest(), repository=HANA), ExpectedPeak(GIB, "measured", 1))

    def test_a_hana_release_step_adds_the_headroom_once(self) -> None:
        dev, release = nextest(), nextest("--release")
        self.sample(nextest(expression=ALL), 15, 15, 15, 15, 15, repository=HANA, cargo_profile="dev")
        self.sample(dev, 2, repository=HANA, cargo_profile="dev")
        with self.subTest("no release history"):
            self.assertEqual(self.estimate(release, repository=HANA), ExpectedPeak(headroom(15 * GIB), "measured", 5))
        self.sample(release, 3, repository=HANA, cargo_profile="release")
        with self.subTest("release history of the package only"):
            self.assertEqual(self.estimate(release, repository=HANA), ExpectedPeak(headroom(15 * GIB), "measured", 5))
        self.sample(nextest("--release", expression=ALL), 27, repository=HANA, cargo_profile="release")
        with self.subTest("release history of a full run"):
            self.assertEqual(self.estimate(release, repository=HANA), ExpectedPeak(27 * GIB, "measured", 1))
            self.assertEqual(self.estimate(dev, repository=HANA), ExpectedPeak(15 * GIB, "measured", 5))

    def test_other_hana_steps_keep_their_need(self) -> None:
        for step in ("check", "clippy", "mend", "build"):
            with self.subTest(step=step):
                arguments = ["cargo", step, "-p", "hana"]
                self.sample(["cargo", "nextest", "run"], 15, 15, 15, 15, 15, repository=HANA)
                self.sample(arguments, 2, step=step, call_id=step, repository=HANA)
                self.index_sample(arguments, 2, step=step, call_id=step, repository=HANA)
                self.assertLess(self.estimate(arguments, repository=HANA).bytes, 4 * GIB)

    def test_a_new_estimate_of_a_hana_test_step_keeps_the_full_run_need(self) -> None:
        self.sample(nextest(expression=ALL), 15, 15, 15, 15, 15, repository=HANA)
        self.sample(nextest(), 0.5, repository=HANA)
        policy = admission_configuration_fixture().policy
        profile: records.InferFromArgv | records.StepProfile | records.ProgramProfile = records.INFER_FROM_ARGV
        refresh = timedelta(seconds=policy.timing.estimate_refresh_seconds)
        for now in (NOW, NOW + refresh / 2, NOW + refresh):
            profile = step_estimator.step_estimate(
                nextest(), str(self.root), profile, now, self.root, policy, first_peak_bytes=12 * GIB, share_percent=10,
                location=step_estimator.RepositoryLocation(HANA, "tree")).profile
            assert isinstance(profile, records.StepProfile)
            self.assertEqual(profile.peak, ExpectedPeak(15 * GIB, "measured", 5))

    def test_a_local_clone_of_hana_gets_the_full_run_need(self) -> None:
        source, clone, second = self.root / "p107", self.root / "copy", self.root / "copy2"
        for arguments in (["init", "-q", str(source)], ["-C", str(source), "remote", "add", "origin", HANA.key],
                          ["clone", "-q", str(source), str(clone)], ["clone", "-q", str(clone), str(second)]):
            _ = subprocess.run(["git", *arguments], check=True, capture_output=True)
        self.sample(nextest(expression=ALL), 15, 15, 15, 15, 15, repository=HANA)
        for tree in (source, clone, second):
            with self.subTest(tree=tree.name):
                repository, _ = step_estimator.git_identity(nextest(), str(tree))
                assert isinstance(repository, RepositoryIdentity)
                self.assertEqual((repository.key, repository.name), (HANA.key, HANA.name))
                self.assertEqual(self.estimate(nextest(), repository=repository), ExpectedPeak(15 * GIB, "measured", 5))

    def test_a_clone_keeps_the_folder_of_its_origin_when_the_source_gives_no_other_key(self) -> None:
        outer, bare, clone = self.root / "hana", self.root / "hana/tmp/other.git", self.root / "copy"
        first, second = self.root / "first", self.root / "second"
        for arguments in (["init", "-q", str(outer)], ["-C", str(outer), "remote", "add", "origin", HANA.key],
                          ["init", "-q", "--bare", str(bare)], ["clone", "-q", str(bare), str(clone)],
                          ["init", "-q", str(first)], ["clone", "-q", str(first), str(second)],
                          ["-C", str(first), "remote", "add", "origin", str(second)]):
            _ = subprocess.run(["git", *arguments], check=True, capture_output=True)
        for name, tree, key in (("bare source in a checkout", clone, str(bare).removesuffix(".git")),
                                ("cycle", first, str(second))):
            with self.subTest(name):
                repository, _ = step_estimator.git_identity(nextest(), str(tree))
                assert isinstance(repository, RepositoryIdentity)
                self.assertEqual(repository.key, key)

    def test_the_client_sends_the_full_run_need_of_a_hana_test_step(self) -> None:
        with AdmissionFixture() as fixture:
            self.root = store.root()
            self.sample(nextest(expression=ALL), 15, 15, 15, 15, 15, repository=HANA, ended_at=NOW.isoformat())
            self.sample(nextest(), 0.5, repository=HANA, ended_at=NOW.isoformat())
            owner = fixture.request().owner
            with (mock.patch.object(step_estimator, "git_identity", return_value=(HANA, str(fixture.root))),
                  mock.patch.object(client.CLOCK, "now", return_value=(NOW + timedelta(hours=1)).timestamp())):
                request = client.step_request(nextest(), str(fixture.root), owner, 0, "", "episode")
            self.assertEqual(request.profile.peak, ExpectedPeak(15 * GIB, "measured", 5))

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
        for status, peak in product(STOPPED_STATUSES, (GIB // 2, 90 * GIB)):
            self.sample(nextest("--release"), 9, test_phase_peak_bytes=peak, test_threads=8,
                        cargo_profile="release", status=status)
        with self.subTest("stopped release runs"):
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
