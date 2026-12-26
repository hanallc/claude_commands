"""Test copies checkout."""
from __future__ import annotations
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from typing import TextIO, cast
from unittest import mock
from zoneinfo import ZoneInfo
from scripts.agents import detached_wait_test_support as waiter_fixture
from scripts.copies import remote_copy_records
from scripts.copies.copy_run_state import CopyRunWait
from scripts.copies import copies
from scripts.copies.workspace_test_support import registered_workspace
from scripts.build_hold.owning_session import NoOwningSession
from scripts.build_queue import (
    admission_client, admission_records as records, execution_identity, first_step, placement, queue_wait,
)
from scripts.build_queue import admission_wire as wire
from scripts.lib.build_steps import shell_function
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib import (
    build_copies, build_folders, copy_record, git_files, process_start, scratch, session_folder, folder_publication,
)
from scripts.lint import session_sweep, tmp_sweep
from scripts.lint.memory_test_support import write_config_fixture, write_private_build_roots
from textwrap import dedent
from scripts.mac_test import floor_claims, offload
from scripts.mac_test.claim_state import WHOLE_MAC
from scripts.production.cli_fixture import invoke_cli
from scripts.lib import process_supervisor
from scripts.production.nightly_test_support import nightly_cgroup
from scripts.production import checkpoint_gate, merge_bisect, merge_checkpoint, nightly_run, production_doc, staff
from scripts.production.staff_test_support import fixture_member, fixture_worker
from scripts.copies.standing_copy_test_support import SSH_SOURCE_TRUST, StandingCopyFixture
from scripts.worktree import worktree_records


class StandingTests(StandingCopyFixture):
    def test_copy_step_passes_its_checkout_hold_from_before_the_maker_lease(self) -> None:
        from scripts.lint.memory_test_support import require_prefix_before_legacy

        maker = build_folders.build_folder_creation
        launcher = build_folders.run_build_command
        held: dict[Path, tuple[int, ...]] = {}
        launched: list[Path] = []

        def check_maker(path: Path, **options: object) -> AbstractContextManager[tuple[int, ...]]:
            require_prefix_before_legacy(path)
            held[path] = build_folders.held_publication_descriptors()
            return maker(path, publish_lease=options.get("publish_lease", False) is True)

        def check_launch(command: Sequence[str], *, path: Path, environment: Mapping[str, str],
                         pass_fds: Sequence[int], publication: build_folders.PublicationHold) -> int:
            require_prefix_before_legacy(path)
            self.assertTrue(publication.descriptors)
            self.assertTrue(set(publication.descriptors).issubset(held[path]))
            launched.append(path)
            return launcher(command, path=path, environment=environment, pass_fds=pass_fds,
                            publication=publication)

        args = copies.CopyArguments()
        args.tree = self.git(self.source, "rev-parse", "HEAD^{tree}")
        args.command = ["sh", "-c", "exit 0"]
        with (mock.patch.object(build_folders, "build_folder_creation", check_maker),
              mock.patch.object(build_folders, "run_build_command", check_launch)):
            self.assertEqual(copies.run_copy_step(self.source, args), 0)
        self.assertEqual(len(launched), 1)

    def test_run_reserves_the_command_names_before_the_maker_lease(self) -> None:
        from scripts.lint.memory_test_support import require_prefix_before_legacy

        snapshot_root = self.base / "scratch"
        snapshot_root.mkdir(exist_ok=True)
        explicit_target = self.base / "build/other/main"
        maker = build_folders.build_folder_creation
        held: dict[Path, tuple[int, ...]] = {}
        launched: list[Path] = []
        published: list[Path] = []

        def check_maker(path: Path, **options: object) -> AbstractContextManager[tuple[int, ...]]:
            if path.parent in (snapshot_root, self.gates, build_folders.main_output_path("claude")):
                require_prefix_before_legacy(path)
                held[path] = build_folders.held_publication_descriptors()
            return maker(path, publish_lease=options.get("publish_lease", False) is True)

        def inspect_child(arguments: Sequence[str], *, cwd: Path, pass_fds: tuple[int, ...],
                          env: dict[str, str], text: bool) -> object:
            self.assertTrue(text)
            paths = copies.command_write_paths(cwd, env)
            if cwd.parent == self.gates:
                self.assertEqual(arguments[-1], str(explicit_target))
                with build_folders.independent_publications():
                    with build_folders.hold_path_changes((explicit_target,)):
                        pass
            names = build_folders.path_change_names(paths)
            with build_folders.independent_publications(), self.assertRaises(build_folders.PublicationNameHeld):
                with build_folders.hold_publication_names((), shared=names):
                    pass
            allocated = cwd.parent if "COPIES_STEP_OUTPUT" in env else cwd
            self.assertTrue(set(held[allocated]).intersection(pass_fds))
            self.assertTrue(set(build_folders.command_publication_hold(paths).descriptors).issubset(pass_fds))
            launched.append(allocated)
            return object()

        def wait(start: Callable[[], process_supervisor.ManagedProcess[str]]) -> int:
            with mock.patch.object(process_supervisor, "launch", side_effect=inspect_child):
                _ = start()
            return 0

        def check_publish(tree: Path, *_values: object, **_options: object) -> None:
            require_prefix_before_legacy(tree)
            published.append(tree)

        with (mock.patch.object(build_folders, "inherited_temporary_parent", return_value=snapshot_root),
              mock.patch.object(build_folders, "build_folder_creation", check_maker),
              mock.patch.object(copies, "wait_command_child", wait), mock.patch.object(copies, "publish_files", check_publish)):
            args = copies.CopyArguments(repo=str(self.source), item="L2467")
            policy = copies.CommittedSource(self.head)
            self.assertEqual(copies.run_copy(args, ("true", "--target-dir", str(explicit_target)), policy, copies.NO_MERGE), 0)
            args.publish = ["target/result"]
            self.assertEqual(copies.run_copy(args, ("bash", "verify.sh", "check"), policy, copies.NO_MERGE), 0)
        self.assertEqual(len(launched), 2)
        self.assertEqual(published, [launched[0], launched[1] / "source"])

    def test_run_holds_the_source_name_through_the_code_copy_and_releases_it_before_wait(self) -> None:
        hold = build_folders.hold_path_changes
        contested: list[Path] = []

        @contextmanager
        def compete(changes: Iterable[Path], *, extra: Iterable[build_folders.PublicationName] = ()
                    ) -> Generator[build_folders.PublicationHold]:
            paths = tuple(changes)
            with ExitStack() as attempt:
                if len(paths) == 1 and paths[0].name == "run-code":
                    folder = paths[0].parent
                    key, = build_folders.publication_keys(build_folders.path_change_names((folder,)))
                    state = folder_publication.publication_state((key.root,), paths=(folder,))
                    lock = folder_publication.publication_lock_path(state, key)
                    try:
                        _ = attempt.enter_context(folder_publication.publication_lock(
                            state, lock, exclusive=True, wait=False, busy=folder_publication.PublicationNameHeld(key)))
                    except folder_publication.PublicationNameHeld:
                        contested.append(folder)
                with hold(paths, extra=extra) as held:
                    yield held

        def start_wait(state: CopyRunWait) -> None:
            folder = state.pin.parent.parent
            self.assertEqual(contested, [folder])
            for relative in ("scripts/copies/copies.py", "config/copies.conf"):
                self.assertEqual((state.pin.parent / relative).read_bytes(),
                                 (state.original.parents[2] / relative).read_bytes())
            with build_folders.independent_publications(), hold((folder,)):
                self.assertEqual(Path.cwd(), folder / "source")
            raise SystemExit(0)

        args = copies.CopyArguments(repo=str(self.source), item="L2887")
        with (mock.patch.object(build_folders, "hold_path_changes", compete),
              mock.patch.object(copies, "start_copy_wait", start_wait), self.assertRaises(SystemExit) as stopped):
            _ = copies.run_copy(args, ("true",), copies.CommittedSource(self.head), copies.NO_MERGE, wait_args=())
        self.assertEqual(stopped.exception.code, 0)

    def test_requested_source_puts_the_snapshot_in_the_main_tools_output(self) -> None:
        with copies.requested_source(self.source, copies.CommittedSource(self.head), copies.NO_MERGE) as snapshot:
            self.assertEqual(snapshot.parent, build_folders.build_root() / "claude/main/copies-source")
            self.assertFalse(snapshot.is_relative_to(build_folders.inherited_temporary_parent()))

    def test_scratch_recorder_clones_a_snapshot_with_an_inherited_hold(self) -> None:
        scratch_root = self.base / "scratch"
        scratch_root.mkdir(exist_ok=True)
        with mock.patch.object(build_folders, "inherited_temporary_parent", return_value=scratch_root):
            with copies.requested_source(self.source, copies.CommittedSource(self.head), copies.NO_MERGE,
                                         command_use=build_folders.AllocateCommandFolder()) as snapshot:
                command = [sys.executable, str(Path(copies.__file__).resolve()), "hold", "--scratch", "--repo",
                           str(snapshot), "--tree", self.git(snapshot, "rev-parse", "HEAD^{tree}"), "--", "true"]
                environment = {**os.environ, "COPIES_STEP_SOURCE": str(snapshot), "COPIES_STEP_POOL": str(self.source)}
                result = copies.launch_command(command, cwd=snapshot, pass_fds=(), env=environment, text=True)
                self.assertEqual(result.returncode, 0)

    def test_scratch_recorder_reuses_head_in_a_held_numbered_copy(self) -> None:
        with build_copies.take_copy(self.source, self.head, showrunner="builds", unit="queue",
                                    work="doc", purpose="test", hold_command=True) as copy:
            tree = self.git(copy.path, "rev-parse", "HEAD^{tree}")
            command = [sys.executable, str(Path(copies.__file__).resolve()), "hold", "--scratch",
                       "--repo", str(copy.path), "--tree", tree, "--", "git", "rev-parse", "HEAD"]
            environment = {key: value for key, value in os.environ.items() if key != "COPIES_STEP_SOURCE"}
            result = subprocess.run(command, cwd=copy.path, env=environment, capture_output=True,
                                    text=True, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), self.head)

    def test_copy_retries_its_own_busy_name_on_a_case_insensitive_volume(self) -> None:
        _ = staff.rename(staff.StaffId(self.owner_id), "MixedCase")
        first = self.gates.parent / "MixedCase" / "1"
        with (mock.patch.object(folder_publication, "publication_case_sensitive", return_value=False),
              build_folders.independent_publications(), build_folders.hold_path_changes((first,)),
              build_folders.independent_publications()):
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
                self.assertEqual(tree, first.with_name("2"))

    def test_run_reports_a_command_publication_refusal_without_a_traceback(self) -> None:
        output = self.base / "output-link"
        output.symlink_to(self.source, target_is_directory=True)
        result = self.run_cli(command=("true", "--target-dir", str(output)))
        self.assertEqual(result.returncode, copies.COPY_ERROR_STATUS, result.stderr)
        self.assertEqual(result.stderr, f"copies: {output}: the Cargo output path uses a symbolic link\n")

    def test_clone_holds_its_destination_before_the_build_use_lock(self) -> None:
        root = copy_record.build_root()
        root.mkdir(parents=True, exist_ok=True)
        destination = root / "checkout/.clone/hana-planned"
        probe = build_folders.path_change_names((destination,))
        self.assertEqual(len(probe), 1)
        real_use = cast(Callable[..., AbstractContextManager[None]], getattr(copies, "_build_folder_use"))
        observed: list[Path] = []

        @contextmanager
        def checked_use(*paths: Path) -> Generator[None]:
            self.assertEqual(paths[-1], destination)
            with self.assertRaises(build_folders.PublicationNameHeld), build_folders.hold_publication_names(
                    probe, borrow=False):
                self.fail("the destination was available")
            observed.append(destination)
            with real_use(*paths):
                yield

        with (mock.patch.object(scratch, "random_suffix", return_value="planned"),
              mock.patch.object(copies, "_build_folder_use", checked_use)):
            self.assertEqual(copies.clone(self.source, "gate:publication"), destination)
        self.assertEqual(observed, [destination])

    def test_live_capture_keeps_shared_git_state_for_independent_trials(self) -> None:
        linked = self.base / "linked"
        _ = self.git(self.source, "worktree", "add", "-qb", "linked", str(linked))
        checkout = git_files.at(linked)
        tracked = linked / "tracked.txt"
        _ = tracked.write_text("staged change\n")
        _ = self.git(linked, "add", "tracked.txt")
        staged_blob = self.git(linked, "rev-parse", ":tracked.txt")
        _ = tracked.write_text("unstaged change\n")
        _ = (linked / "new.txt").write_text("untracked file\n")
        _ = (linked / "ignored.txt").write_text("ignored file\n")
        _ = (linked / "plan.md").write_text("plan file\n")
        record = linked / "staff.json"
        _ = record.write_text("live staff record\n")
        with copies.live_worktree_capture() as capture:
            checkouts = capture.save_checkouts({self.source, linked}, {linked / "plan.md"}, record)
            mounts = {mount.live: mount.stored for mount in checkouts.mounts}
            self.assertEqual(set(mounts), {self.source, linked, checkout.common_dir})
            self.assertEqual(len(checkouts.objects), 1)
            with copies.live_worktree_capture() as other:
                self.assertNotEqual(capture.root, other.root)
                self.assertGreaterEqual(build_folders.build_folder_lock_fd(capture.root), 0)
            original = tracked.read_bytes()
            _ = tracked.write_text("new live change\n")
            blob = checkout.common_dir / "objects" / staged_blob[:2] / staged_blob[2:]
            blob.unlink()
            _ = self.git(self.source, "branch", "added-after-capture")
            for name in ("python", "rust"):
                with self.subTest(trial=name):
                    trial = capture.root / name
                    capture.copy_trial_mounts(trial, checkouts)
                    tree = trial / mounts[linked]
                    common = trial / mounts[checkout.common_dir]
                    registration = common / checkout.git_dir.relative_to(checkout.common_dir)
                    self.assertEqual((tree / ".git").read_bytes(), (linked / ".git").read_bytes())
                    self.assertEqual((tree / "tracked.txt").read_bytes(), original)
                    self.assertEqual((tree / "new.txt").read_text(), "untracked file\n")
                    self.assertEqual((tree / "plan.md").read_text(), "plan file\n")
                    self.assertFalse((tree / "ignored.txt").exists())
                    self.assertFalse((tree / record.name).exists())
                    self.assertEqual(self.git(tree, "--git-dir", str(registration), "--work-tree", str(tree),
                                              "show", ":tracked.txt"), "staged change")
                    self.assertEqual(self.git(tree, "--git-dir", str(registration), "branch", "--list",
                                              "added-after-capture"), "")
                    _ = (tree / "tracked.txt").write_text(f"{name} result\n")
        self.assertFalse(capture.root.exists())
        self.assertEqual(tracked.read_text(), "new live change\n")

    def test_live_capture_keeps_git_metadata_for_an_unselected_checkout(self) -> None:
        unselected = self.base / "unselected"
        _ = self.git(self.source, "worktree", "add", "-q", "--detach", str(unselected))
        _ = (unselected / "private.txt").write_text("outside the selected checkout\n")
        checkout = git_files.at(unselected)
        registration = checkout.git_dir.relative_to(checkout.common_dir)
        with copies.live_worktree_capture() as capture:
            checkouts = capture.save_checkouts({self.source}, set(), self.base / "staff.json")
            mounts = {mount.live: mount.stored for mount in checkouts.mounts}
            self.assertEqual(set(mounts), {self.source, checkout.common_dir})
            saved = capture.root / "before" / mounts[checkout.common_dir] / registration
            expected = {path.relative_to(checkout.git_dir): path.read_bytes()
                        for path in checkout.git_dir.rglob("*") if path.is_file()}
            self.assertIn(Path("HEAD"), expected)
            self.assertEqual({path.relative_to(saved): path.read_bytes()
                              for path in saved.rglob("*") if path.is_file()}, expected)

    def test_live_capture_skips_a_registration_that_vanishes_during_copy(self) -> None:
        for stage in ("after enumeration", "before metadata read"):
            with self.subTest(stage=stage):
                self._check_vanished_registration(stage)

    def test_live_capture_accepts_a_vanished_worktrees_directory(self) -> None:
        for stage in ("before common enumeration", "at enumeration", "before metadata read"):
            with self.subTest(stage=stage):
                self._check_vanished_worktrees_directory(stage)

    def test_live_capture_propagates_a_registration_copy_error(self) -> None:
        linked = self.base / "linked"
        _ = self.git(self.source, "worktree", "add", "-q", "--detach", str(linked))
        registration = git_files.at(linked).git_dir
        scan = os.scandir

        def scan_with_error(
            path: str | os.PathLike[str] | int | None = None,
        ) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
            if isinstance(path, (str, os.PathLike)) and Path(path) == registration:
                raise PermissionError(f"{registration}: cannot read")
            return scan(path)

        with (copies.live_worktree_capture() as capture,
              mock.patch.object(os, "scandir", new=scan_with_error),
              self.assertRaisesRegex(shutil.Error, re.escape(f"{registration}: cannot read"))):
            _ = capture.save_checkouts({linked}, set(), self.base / "staff.json")

    def test_live_capture_skips_the_first_registration_if_it_vanishes(self) -> None:
        common = git_files.at(self.source).common_dir
        registrations = common / "worktrees"
        linked = self.base / "linked"
        registration = registrations / linked.name
        scan = os.scandir
        self.assertFalse(registrations.exists())

        @contextmanager
        def scan_during_capture(path: str | os.PathLike[str] | int | None = None) -> Generator[Iterator[os.DirEntry[str]]]:
            directory = Path(path) if isinstance(path, (str, os.PathLike)) else None
            if directory == common:
                _ = self.git(self.source, "worktree", "add", "-q", "--detach", str(linked))
            with scan(path) as entries:
                if directory == registration:
                    listed = list(entries)
                    _ = self.git(self.source, "worktree", "remove", str(linked))
                    yield iter(listed)
                else:
                    yield entries

        with (copies.live_worktree_capture() as capture,
              mock.patch.object(os, "scandir", new=scan_during_capture)):
            checkouts = capture.save_checkouts({self.source}, set(), self.base / "staff.json")
            mounts = {mount.live: mount.stored for mount in checkouts.mounts}
            saved = capture.root / "before" / mounts[common]
            self.assertFalse(registrations.exists())
            self.assertFalse((saved / registrations.name).exists())
            self.assertEqual((saved / "HEAD").read_bytes(), (common / "HEAD").read_bytes())

    def test_live_capture_skips_a_ref_when_its_parent_becomes_a_file(self) -> None:
        _ = self.git(self.source, "branch", "topic/old")
        common = git_files.at(self.source).common_dir
        topic = common / "refs" / "heads" / "topic"
        scan = os.scandir

        @contextmanager
        def scan_during_capture(path: str | os.PathLike[str] | int | None = None) -> Generator[Iterator[os.DirEntry[str]]]:
            directory = Path(path) if isinstance(path, (str, os.PathLike)) else None
            with scan(path) as entries:
                if directory == topic:
                    listed = list(entries)
                    _ = self.git(self.source, "branch", "-D", "topic/old")
                    _ = self.git(self.source, "branch", "topic")
                    yield iter(listed)
                else:
                    yield entries

        with (copies.live_worktree_capture() as capture,
              mock.patch.object(os, "scandir", new=scan_during_capture)):
            checkouts = capture.save_checkouts({self.source}, set(), self.base / "staff.json")
            mounts = {mount.live: mount.stored for mount in checkouts.mounts}
            saved = capture.root / "before" / mounts[common]
            self.assertTrue(topic.is_file())
            self.assertFalse((saved / topic.relative_to(common) / "old").exists())
            self.assertEqual((saved / "HEAD").read_bytes(), (common / "HEAD").read_bytes())

    def test_live_capture_releases_its_lease_on_term(self) -> None:
        with self.assertRaises(copies.RunTerminated), copies.term_ends_run(), copies.live_worktree_capture() as capture:
            self.assertTrue(capture.root.is_dir())
            signal.raise_signal(signal.SIGTERM)
        self.assertFalse(capture.root.exists())
        with copies.live_worktree_capture() as next_capture:
            self.assertEqual(next_capture.root, capture.root)

    def test_run_uses_the_submitted_item_before_the_delivery_and_phase_items(self) -> None:
        _ = self._open_item_phase()
        self._save_delivery_item()
        result, item = self._submit_item_fixture("--merge", self.published, "--item", "L2467")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(item, "L2467 SUBMITTED")

    def test_run_uses_the_delivery_item_before_the_phase_item(self) -> None:
        _ = self._open_item_phase()
        self._save_delivery_item()
        result, item = self._submit_item_fixture("--merge", self.published)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(item, "L2468 DELIVERY_RECORD")

    def test_run_uses_the_open_phase_item(self) -> None:
        _ = self._open_item_phase()
        result, item = self._submit_item_fixture()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(item, "L2469 PHASE")

    def test_run_uses_the_standing_item_without_a_delivery_or_phase_item(self) -> None:
        self._set_standing_items(maintenance="L2470")
        result, item = self._submit_item_fixture("--owner", "maintenance")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(item, "L2470 STANDING")

    def test_run_refuses_an_invalid_standing_item_before_creating_a_copy(self) -> None:
        self._set_standing_items(nightly="L2470", main_repair="L2471", maintenance="invalid")
        with mock.patch.object(first_step, "admitted_run") as admit:
            result, item = self._submit_item_fixture("--owner", "maintenance")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--item", result.stderr)
        self.assertEqual(item, "")
        self.assertFalse(self.gates.exists())
        admit.assert_not_called()

    def test_missing_item_switch_needs_all_three_standing_keys(self) -> None:
        self._set_standing_items(nightly="L2470", maintenance="L2471")
        result, item = self._submit_item_fixture()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(item, "MISSING MISSING")
        self.assertEqual(result.stderr.splitlines(),
                         ["List item key item.standing.main_repair is unset. The job will run with MISSING."])

        self._set_standing_items(main_repair="L2472")
        with mock.patch.object(copies, "_command_copy") as admit:
            result, _ = self._submit_item_fixture()
        self.assertEqual(result.returncode, 2)
        self.assertIn("--item", result.stderr)
        self.assertNotIn("will run", result.stderr)
        admit.assert_not_called()

    def test_nightly_type_check_uses_its_standing_item_when_main_matches_a_delivery(self) -> None:
        self.write_config({**self.settings, "owner.nightly": "nightly"})
        self._save_delivery_item()
        observed: list[records.ItemRecord | None] = []

        @contextmanager
        def admit(*_args: object, **_options: object) -> Generator[copies.DirectCommandCopy]:
            observed.append(records.ItemRecord.from_source(os.environ[admission_client.ITEM_ENV],
                                                           os.environ[admission_client.ITEM_SOURCE_ENV]))
            yield copies.DirectCommandCopy(self.source)

        missing = dict.fromkeys((admission_client.ITEM_ENV, admission_client.ITEM_SOURCE_ENV), "")
        with (mock.patch.dict(os.environ, missing),
              mock.patch.object(copies, "_command_copy", side_effect=admit),
              mock.patch.object(first_step, "gate_targets", return_value=placement.GateTargets((), ())),
              mock.patch.object(first_step, "canonical_gate_command", return_value=False),
              mock.patch.object(copies, "launch_command", return_value=subprocess.CompletedProcess([], 0)),
              nightly_cgroup(), mock.patch.object(nightly_run, "tell_not_run") as tell):
            command = ("basedpyright", "--repo", str(self.source), "--production", "fixture")
            missing_result = self.cli(*command)
            self._set_standing_items(nightly="L2470")
            configured_result = self.cli(*command)
        self.assertEqual(missing_result.returncode, 0, missing_result.stderr)
        self.assertEqual(missing_result.stderr.splitlines(),
                         ["List item key item.standing.nightly is unset. The job will run with MISSING."])
        self.assertEqual(configured_result.returncode, 0, configured_result.stderr)
        self.assertEqual(configured_result.stderr, "")
        self.assertEqual(observed, [records.ItemRecord("", "STANDING"), records.ItemRecord("L2470", "STANDING")])
        tell.assert_not_called()

    def test_maintenance_and_main_repair_use_their_standing_items_on_a_delivered_commit(self) -> None:
        self._save_delivery_item()
        self._set_standing_items(maintenance="L2470", main_repair="L2471")
        for owner, number in (("maintenance", "L2470"), ("main-repair", "L2471")):
            with self.subTest(owner=owner):
                result, item = self._submit_item_fixture("--owner", owner)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(item, f"{number} STANDING")

    def test_promotion_smoke_uses_the_commits_delivery_item_without_merge(self) -> None:
        self._save_delivery_item()
        smoke = self.base / "smoke_launch.sh"
        _ = smoke.write_text('printf "%s %s" "$BUILDLOG_ITEM" "$BUILDLOG_ITEM_SOURCE" > "$3"\n')
        saved = self.base / "smoke.log"
        with mock.patch.dict(os.environ, copies.item_environment(records.ItemRecord("L2469", "PHASE"))):
            result = self.cli("run", "--repo", str(self.source), "--commit", self.published, "--",
                              "bash", str(smoke), ".", self.published, str(saved))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(saved.read_text(), "L2468 DELIVERY_RECORD")

    def test_nested_merge_uses_its_delivery_item_before_the_inherited_phase_item(self) -> None:
        tree = self.git(self.source, "rev-parse", f"{self.head}^{{tree}}")
        feature = self.git(self.source, "commit-tree", tree, "-p", self.head, "-m", "Feature")
        _ = self.git(self.source, "branch", "feature", feature)
        self._save_delivery_item(feature, feature)
        result, item = self._submit_item_fixture("--merge", "feature", inherited=records.ItemRecord("L2469", "PHASE"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(item, "L2468 DELIVERY_RECORD")
        path = self._detached_item_run(self._open_item_phase(), "copies.py", "run", "--repo", str(self.source),
                                       "--commit", self.head, "--merge", "feature", "--", "true")
        saved = cast(dict[str, object], json.loads(path.read_text()))
        self.assertEqual(saved["item"], records.ItemRecord("L2468", "DELIVERY_RECORD").payload())

    def test_unit_merge_uses_the_change_item_of_an_unnumbered_checkpoint(self) -> None:
        tree = self.git(self.source, "rev-parse", f"{self.head}^{{tree}}")
        commit = self.git(self.source, "commit-tree", tree, "-p", self.head, "-m", "Feature",
                          "-m", "Change-Review-Item: L2468")
        owner = staff.local_snapshot().by_id(staff.StaffId(self.owner_id))
        assert owner is not None
        production = production_doc.Production(self.base / "production.md", "fixture", "main", self.source,
                                               self.base / "production.log", ZoneInfo("UTC"), owner)
        unit = merge_checkpoint.Unit("fixture", self.base / "plan.md", self.source, "main", owner.id)
        request = merge_checkpoint.MergeRequest(
            production, unit, "fixture", commit, merge_checkpoint.CodeCheckpoint(), merge_checkpoint.GitPush(),
            production_doc.NoPromotion(), (), frozenset(), frozenset(), (unit,), self.base, (),
            merge_checkpoint.NoReviewTrial(), "Update the package.", False, "", "after", 0, 0, "")
        with (mock.patch.dict(os.environ, copies.item_environment(records.ItemRecord("L2469", "PHASE"))),
              mock.patch.object(merge_checkpoint, "checkpoint_tests", return_value="green") as gate):
            self.assertEqual(merge_checkpoint.tests(request, (), commit), "green")
        self.assertEqual(gate.call_args.kwargs["item"], records.ItemRecord("L2468", "SUBMITTED"))

    def test_verify_session_dir_uses_its_open_phase_without_a_caller_identity(self) -> None:
        run = self._open_item_phase()
        scripts = Path(__file__).resolve().parents[1]
        verify = scripts / "direct/verify.sh"
        setup = verify.read_text().split('VERIFY_SESSION_TEMP_REQUESTED=0\n', 1)[1].split('\nCMD=', 1)[0]
        script = ('set -eu\n' + setup + '\n' + shell_function(verify.read_text(), "resolve_verify_item")
                  + '\nverify_helper() { "$VERIFY_PY" "$@"; }\nresolve_verify_item\n'
                  + 'printf "%s %s" "$BUILDLOG_ITEM" "$BUILDLOG_ITEM_SOURCE"\n')
        environment = {**os.environ, **dict.fromkeys(("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID",
                                                       "BUILDLOG_OWNER_STAFF_ID", admission_client.ITEM_ENV), ""),
                       "STEP_COPIES_SCRIPT": str(scripts / "copies/copies.py"), "VERIFY_PY": sys.executable}
        result = subprocess.run(["bash", "-c", script, "verify.sh", "--session-dir", str(run), "check"],
                                env=environment, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "L2469 PHASE")

    def test_detached_verify_uses_its_explicit_item_before_the_open_phase(self) -> None:
        path = self._detached_item_run(self._open_item_phase(), "bash", "verify.sh", "test", "--item", "L2467")
        saved = cast(dict[str, object], json.loads(path.read_text()))
        self.assertEqual(saved["item"], records.ItemRecord("L2467", "SUBMITTED").payload())

    def test_detached_record_saves_one_item_and_refuses_one_without_its_source(self) -> None:
        path = self._detached_item_run(self._open_item_phase(), "bash", "verify.sh", "test")
        saved = cast(dict[str, object], json.loads(path.read_text()))
        self.assertEqual(saved["item"], records.ItemRecord("L2469", "PHASE").payload())
        self.assertNotIn("item_source", saved)
        saved["item"] = {"item": "L2469"}
        _ = path.write_text(json.dumps(saved))
        with self.assertRaisesRegex(ValueError, "must contain its item and source"):
            _ = waiter_fixture.run_and_finish(path)

    def test_batch_test_selected_only_by_the_second_row_uses_its_item(self) -> None:
        owner = staff.local_snapshot().by_id(staff.StaffId(self.owner_id))
        assert owner is not None
        production = production_doc.Production(self.base / "production.md", "fixture", "main", self.source,
                                               self.base / "production.log", ZoneInfo("UTC"), owner)
        unit = merge_checkpoint.Unit("fixture", self.base / "plan.md", self.source, "main", owner.id)
        first = merge_checkpoint.MergeRequest(
            production, unit, "l2467p1", self.published, merge_checkpoint.CodeCheckpoint(), merge_checkpoint.GitPush(),
            production_doc.NoPromotion(), (), frozenset(), frozenset(), (unit,), self.base, (),
            merge_checkpoint.NoReviewTrial(), "Update the first package.", False, "", "after", 0, 0, "", list_item="L2467")
        second = first._replace(phase="l2468p1", commit=self.head, list_item="L2468")
        requests = (first, second)
        record = merge_checkpoint.BatchResumeRecord(self.base / "batch.json", requests, requests)
        rollback = merge_checkpoint.BatchGateRun(production, self.published, self.head, self.published, record)
        steps = {name: checkpoint_gate.CheckpointTestStep(f"package {name}", ["verify.sh", "test", name], self.source)
                 for name in ("first", "second")}
        paths = {first.commit: ("first",), second.commit: ("second",)}
        observed: list[tuple[str, str]] = []

        def select_steps(_production: production_doc.ProductionDocument, names: tuple[str, ...],
                         _commands: tuple[tuple[str, ...], ...]) -> list[checkpoint_gate.CheckpointTestStep]:
            return [steps[name] for name in names]

        def run(_production: production_doc.ProductionDocument, group: Sequence[checkpoint_gate.CheckpointTestStep],
                *_args: object, run_to_end: bool = False, **_kwargs: object) -> str | tuple[checkpoint_gate.CommandRun, ...]:
            observed.extend((step.label, os.environ[admission_client.ITEM_ENV]) for step in group)
            if run_to_end:
                return tuple(checkpoint_gate.CommandRun(step, merge_bisect.Passed()) for step in group)
            return ", ".join(step.label for step in group)

        with (mock.patch.object(checkpoint_gate, "test_steps", side_effect=select_steps),
              mock.patch.object(checkpoint_gate, "run_test_steps", side_effect=run)):
            log = self.base / "batch.log"
            _ = merge_checkpoint.run_batch_tests(first, tuple(steps), requests, lambda row: paths[row.commit], log, rollback)
            result = merge_checkpoint.run_batch_tests(first, tuple(steps), requests, lambda row: paths[row.commit],
                                                       log, rollback, run_to_end=True)
        self.assertEqual(result.no_verdict, None)
        self.assertEqual(observed, [("package first", "L2467"), ("package second", "L2468")] * 2)

    def test_run_saves_the_item_in_the_remote_assignment(self) -> None:
        revision = self.commit_gate_script("""\
            import os
            from pathlib import Path
            import sys

            payload = Path(os.environ["BUILDLOG_PLACEMENT_FILE"]).read_bytes()
            Path(sys.argv[2]).write_bytes(payload)
        """)
        target = placement.PlacementDestination("ssh", "mac-linux", "fixture-guest", WHOLE_MAC)
        owner = placement.SubmittingOwner("fixture", os.getpid(), "123")
        source = execution_identity.SourceKeyKnown("fixture-source")
        session = NoOwningSession()
        assignment = placement.PlacementAssignment("fixture-episode", "fixture-attempt", target, source,
                                                    owner, session, 1.0)
        profile = records.ProgramProfile("gate", str(self.base), str(self.source),
                                         records.HistoryPeakSizing(1, records.FirstProgramPeak(1), 0.0))
        payload = self.base / "remote-assignment.json"
        command = (sys.executable, "scripts/production/gate.py", "--tests-only", str(payload))
        constraints = placement.PlacementConstraints(source, command, str(self.source), "", session,
                                                     (placement.PlacementCandidate(target),))
        request = wire.PlacementRequest(assignment.episode, owner, assignment.since, profile, constraints)
        item = records.ItemRecord("L2467", "SUBMITTED")

        def assign(candidate: wire.PlacementRequest, *_: object) -> wire.Assignment:
            transferred = wire.parse_request(wire.encode_request(candidate))
            assert isinstance(transferred, wire.PlacementRequest)
            self.assertEqual(transferred.identity.item, item)
            return wire.Assignment(assignment)

        with (mock.patch.object(first_step, "_gate_request", return_value=request),
              mock.patch.object(first_step, "gate_targets", return_value=placement.GateTargets(("mac-linux",), ())),
              mock.patch.object(admission_client, "_control_reply", side_effect=assign) as placed,
              mock.patch.object(admission_client, "cancel_placement", return_value=wire.Ok())):
            result = self.run_cli("--commit", revision, command=command)
        self.assertEqual(result.returncode, 0, result.stderr)
        placed.assert_called_once()
        transferred = wire.read_assignment(payload)
        self.assertEqual(transferred.assignment, assignment)
        self.assertEqual(transferred.item, item)

    def test_run_keeps_a_numbered_copy_with_the_childs_reason(self) -> None:
        reason = "checkout exit is unconfirmed"
        result = self.run_cli(command=(
            "sh", "-euc", 'printf %s "$1" > "$COPIES_KEEP_FILE"', "writer",
            reason,
        ))
        self.assertEqual(result.returncode, 0, result.stderr)
        first = self.gates / "1"
        self.assertEqual(build_folders.build_folder_state(first), "kept")
        self.assertEqual(first.with_name("1.keep").read_text(), reason)
        self.assertIs(build_folders.folder_lease_fields(first)["released"], False)
        listing = self.cli("list")
        self.assertEqual(listing.returncode, 0, listing.stderr)
        row = next(line.split("\t") for line in listing.stdout.splitlines() if str(first) in line)
        self.assertEqual(row[7], "kept")
        with build_folders.folder_removal_lease(first) as lease:
            self.assertIsInstance(lease, build_folders.RefusedRemovalLease)
        location = self.base / "command-location"
        next_run = self.run_cli(command=(
            "sh", "-euc", 'printf %s "$(pwd -P)" > "$1"', "writer",
            str(location),
        ))
        self.assertEqual(next_run.returncode, 0, next_run.stderr)
        self.assertEqual(Path(location.read_text()), self.gates / "2")
        self.assertTrue(first.is_dir())

    def test_run_reuses_a_numbered_copy_when_the_child_leaves_no_reason(self) -> None:
        result = self.run_cli(command=(
            "sh", "-euc",
            'case $COPIES_KEEP_FILE in /*) ;; *) exit 1 ;; esac; test ! -e "$COPIES_KEEP_FILE"; '
            + 'touch "$COPIES_KEEP_FILE"; exit 7',
        ))
        self.assertEqual(result.returncode, 7, result.stderr)
        first = self.gates / "1"
        self.assertEqual(build_folders.build_folder_state(first), "free")
        self.assertFalse(first.with_name("1.keep").exists())
        self.assertIs(build_folders.folder_lease_fields(first)["released"], True)
        location = self.base / "command-location"
        next_run = self.run_cli(command=(
            "sh", "-euc", 'printf %s "$(pwd -P)" > "$1"', "writer",
            str(location),
        ))
        self.assertEqual(next_run.returncode, 0, next_run.stderr)
        self.assertEqual(Path(location.read_text()), first)

    def test_verify_releases_its_source_before_the_remote_step_uses_the_moved_worktree(self) -> None:
        trusted = Path.home() / "rust"
        trusted.mkdir()
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "nix_env.conf", "trusted_home_folders=rust\n")
        storage = self.base / "build/origin/source-store/1"
        storage.mkdir(parents=True)
        _ = self.git(storage, "init", "-qb", "main")
        _ = (storage / "tracked.txt").write_text("Saved source.\n")
        _ = self.git(storage, "add", ".")
        _ = self.git(storage, "commit", "-qm", "Save the source")
        old = trusted / "before"
        moved = trusted / "after"
        _ = self.git(storage, "worktree", "add", "-qb", "before", str(old))
        head = self.git(old, "rev-parse", "HEAD")
        record_path = self.base / "run.json"
        driver = self.base / "copies.py"
        _ = driver.write_text(dedent("""\
            import json
            import os
            import sys
            import time
            from pathlib import Path

            from scripts.copies import copies
            from scripts.lib import process_start

            pid = os.getpid()
            started = process_start.process_start(pid)
            assert isinstance(started, process_start.Started)
            path = Path(os.environ["UNIT_DETACHED_RECORD"])
            path.write_text(json.dumps({
                "run_id": path.stem, "session_dir": str(path.parent), "worker": "copies-test",
                "staff_id": os.environ["BUILDLOG_OWNER_STAFF_ID"], "label": "Verify fixture",
                "log": str(path.with_suffix(".log")), "started_at": time.time(), "pid": os.getppid(),
                "director_dir": "", "done_message_file": "",
                "status": "running", "command_pid": pid, "command_group": os.getpgid(pid),
                "command_started": started.start, "command": [sys.executable, *sys.argv],
            }))
            raise SystemExit(copies.main(sys.argv[1:]))
            """))
        verifier = self.base / "verify.sh"
        _ = verifier.write_text(dedent("""\
            import json
            import os
            import subprocess
            import sys
            from pathlib import Path

            sys.path.insert(0, sys.argv[2])
            from scripts.copies import copies
            from scripts.lib import copy_record, nix_env
            from scripts.mac_test.offload import trusted_linux_source

            print("Snapshot ready", flush=True)
            if sys.stdin.readline() != "continue\\n":
                raise SystemExit(2)
            source = Path(os.environ["COPIES_STEP_SOURCE"])
            tree = subprocess.check_output(["git", "write-tree"], cwd=source, text=True).strip()
            caller = Path(os.environ["COPIES_STEP_REPOSITORY"])
            git_dir = Path(os.environ["COPIES_STEP_GIT_DIR"])
            trust = copies.SshSourceTrust(trusted_linux_source, nix_env.trusted_root, nix_env.registered_worktree)
            with copies.remote_step_source(source, tree, caller, trust, caller_git_dir=git_dir) as checkout:
                saved = copy_record.read_record(checkout / copy_record.RECORD)
                assert isinstance(saved, copy_record.Registered)
                Path(sys.argv[1]).write_text(json.dumps({
                    "snapshot": str(source), "file": (checkout / "tracked.txt").read_text(),
                    "source": saved.fields.get("source_path"), "commit": saved.fields.get("source_commit"),
                }))
            """))
        checkout = Path(copies.__file__).resolve().parents[2]
        output = self.base / "verify-result.json"
        errors = self.base / "verify-errors"
        environment = {**os.environ, "PYTHONPATH": str(checkout), "UNIT_DETACHED_RUN": "1",
                       "UNIT_DETACHED_RECORD": str(record_path), "BUILDLOG_OWNER_STAFF_ID": self.owner_id}
        command = [sys.executable, str(driver), "run", "--repo", str(old), "--commit", "HEAD", "--item", "L2467", "--",
                   sys.executable, str(verifier), str(output), str(checkout)]
        with errors.open("w+") as logs, process_supervisor.launch(command, cwd=old, env=environment, text=True,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=logs) as child:
            assert child.stdout is not None and child.stdin is not None
            output_pipe = cast(TextIO, child.stdout)
            self.assertTrue(select.select([output_pipe], [], [], TEST_HANG_GUARD_SECS)[0],
                            "Verify did not reach its snapshot.")
            self.assertEqual(output_pipe.readline().strip(), "Snapshot ready", errors.read_text())
            with self.subTest(check="source lease"):
                with build_folders.folder_removal_lease(storage, create=True, wait=False) as lease:
                    self.assertIsInstance(lease, build_folders.HeldFolderRemovalLease)
            with self.subTest(check="release record"):
                released = cast(dict[str, object], json.loads(record_path.read_text()))
                self.assertIs(released.get("copies_source_released"), True)
            if sys.platform == "linux":
                cwd = Path(os.readlink(f"/proc/{child.pid}/cwd"))
                self.assertFalse(cwd.is_relative_to(old), cwd)
            _ = self.git(storage, "worktree", "move", str(old), str(moved))
            _ = (moved / "tracked.txt").write_text("Later edit.\n")
            _ = child.stdin.write("continue\n")
            child.stdin.flush()
            _ = child.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(child.returncode, 0, errors.read_text())
        result = cast(dict[str, str], json.loads(output.read_text()))
        self.assertEqual((result["file"], result["source"], result["commit"]), ("Saved source.\n", str(moved), head))
        self.assertNotEqual(Path(result["snapshot"]), moved)

    def test_claude_and_codex_workers_use_their_unit_owner(self) -> None:
        self.publish_head()
        unit = next(row for row in staff.local_snapshot().rows if row.kind == "unit")
        worker = fixture_worker("builds-impl", unit.id)
        for variable in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
            with self.subTest(variable=variable), mock.patch.dict(os.environ, {
                "CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": "", variable: worker.current_session,
            }):
                if variable == "CODEX_THREAD_ID":
                    self.assertEqual(copies.caller_owner(), str(unit.id))
                    continue
                location = self.base / "command-location"
                result = self.run_cli(command=(
                    "sh", "-euc", """printf '["%s", "%s"]' "$(pwd -P)" "$COPIES_STEP_OWNER" > "$1\"""", "writer",
                    str(location),
                ))
                self.assertEqual(result.returncode, 0, result.stderr)
                folder, owner = cast(list[str], json.loads(location.read_text()))
                self.assertEqual(owner, str(unit.id))
                self.assertEqual(Path(folder), self.gates / "1")
                self.assertEqual(build_folders.build_folder_state(Path(folder)), "free")
                with copies.standing(owner, self.source, copies.CommittedSource(self.head)) as tree:
                    self.assertEqual(self.lease(tree)["unit"], self.gates.name)
                removed = self.cli("remove")
                self.assertEqual(removed.returncode, 0, removed.stderr)
                self.assertEqual(removed.stdout.splitlines(), [f"selected {tree}", f"removed {tree}"])
                self.assertFalse(tree.exists())

        # The user, 11-16: a test or lint run showed as a gate of the base commit's subject.
        for step, merging, purpose in (("integrate", False, "integrate"), ("lint", True, "lint"), ("run", False, "run")):
            with self.subTest(step=step, merging=merging):
                revision = self.git(self.source, "rev-parse", "HEAD")
                _ = self.git(self.source, "commit", "--allow-empty", "-qm", "Later source work")
                merge = copies.MergeRevision(self.git(self.source, "rev-parse", "HEAD")) if merging else copies.NO_MERGE
                with copies.standing(self.owner_id, self.source, copies.CommittedSource(revision), merge=merge, step=step) as tree:
                    lease = self.lease(tree)
                    self.assertEqual(lease["unit"], tree.parent.name)
                    self.assertEqual((lease["work"], lease["purpose"]), (step, purpose))

    def test_a_renamed_unit_uses_its_current_name(self) -> None:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as original:
            _ = (original / "target/artifact").write_text("warm")
        _ = staff.rename(staff.StaffId(self.owner_id), "renamed")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as renamed:
            self.assertEqual(renamed, original.parent.with_name("renamed") / "1")
            self.assertEqual((original / "target/artifact").read_text(), "warm")

    def test_distinct_units_use_their_own_first_copy(self) -> None:
        parent = fixture_member("showrunner", name="another-production")
        other = fixture_member("unit", name="other-owner", parent=parent.id)
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as first:
            with copies.standing(str(other.id), self.source, copies.CommittedSource(self.head)) as second:
                self.assertEqual(first, self.gates / "1")
                self.assertEqual(second, self.gates.with_name("other-owner") / "1")
        with copies.standing(str(other.id), self.source, copies.CommittedSource(self.head)) as reused:
            self.assertEqual(reused, second)
            self.assertEqual(self.git(reused, "rev-parse", "HEAD"), self.head)

    def test_a_role_keeps_its_copy_when_a_staff_row_changes_name(self) -> None:
        with copies.standing("toolchain-trial", self.source, copies.CommittedSource(self.head)) as tree:
            _ = (tree / "target/artifact").write_text("role cache")
        _ = staff.rename(staff.StaffId(self.owner_id), "renamed")
        copies.remove_trees(self.owner_id)
        with copies.standing("toolchain-trial", self.source, copies.CommittedSource(self.head)) as reused:
            self.assertEqual(reused, tree)
            self.assertEqual(reused, tree)
            self.assertEqual((reused / "target/artifact").read_text(), "role cache")
        copies.remove_trees("toolchain-trial")
        self.assertTrue(tree.exists())

    def test_missing_staff_row_refuses_run_and_remove_in_one_line(self) -> None:
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "absent", "CODEX_THREAD_ID": ""}):
            for arguments in (("run", "--repo", str(self.source), "--commit", "HEAD", "--item", "L2467", "--", "true"),
                              ("remove",)):
                with self.subTest(arguments=arguments):
                    result = self.cli(*arguments)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(result.stderr, "copies: calling session has no staff row or unit owner\n")
                    self.assertFalse(self.gates.exists())

    def test_a_verify_on_a_frozen_snapshot_takes_no_second_snapshot(self) -> None:
        # A second snapshot names the first as its repository. direnv then blocks its .envrc (the cargo-liner bump gate).
        with copies.requested_source(self.source, copies.CommittedSource(self.head), copies.NO_MERGE) as snapshot:
            source, snapshots = self.verify_admission_source(snapshot)
            self.assertEqual(snapshots, 0)
            self.assertEqual(source, snapshot)
            self.assertEqual(copy_record.source_of(source),
                             copy_record.RecordedCopySource(self.source.resolve(), self.head))

    def test_a_verify_on_a_checkout_still_takes_its_own_snapshot(self) -> None:
        source, snapshots = self.verify_admission_source(self.source)
        self.assertEqual(snapshots, 1)
        self.assertNotEqual(source, self.source.resolve())
        self.assertEqual(source.parent.parent, build_folders.build_root() / "claude/main")

    def test_free_copy_does_not_resolve_the_queue_name(self) -> None:
        command = ("bash", "-c", "bash /fixture/verify.sh check hana")
        with mock.patch.object(queue_wait, "command_queue_name", wraps=queue_wait.command_queue_name) as resolve:
            with copies.command_tree(self.owner_id, self.source, copies.CommittedSource(self.head), command) as tree:
                self.assertTrue(tree.is_dir())
        resolve.assert_not_called()

    def test_copy_uses_the_requested_tree_if_head_moves_after_lookup(self) -> None:
        incoming = self.incoming()
        requested_tree = self.git(self.source, "rev-parse", f"{incoming}^{{tree}}")
        real_git = copies.git

        def advance_head() -> None:
            _ = self.git(self.source, "update-ref", "HEAD", incoming, self.head)

        def git(repo: Path, *arguments: str, data: bytes | None = None) -> bytes:
            if repo == self.source and arguments[-2:] == ("HEAD^{commit}", "HEAD^{tree}"):
                # Move HEAD between Git's two revision arguments.
                result = real_git(repo, *arguments[:-1], data=data)
                advance_head()
                return result + real_git(repo, *arguments[:-2], "HEAD^{tree}")
            result = real_git(repo, *arguments, data=data)
            if repo == self.source and arguments[:1] == ("log",):
                advance_head()
            return result

        output = self.base / "copy-tree"
        args = copies.CopyArguments()
        args.tree = requested_tree
        args.command = ["sh", "-eu", "-c", 'git rev-parse HEAD^{tree} > "$1"', "copy-command", str(output)]
        with mock.patch.object(copies, "git", side_effect=git):
            self.assertEqual(copies.run_copy_step(self.source, args), 0)
        self.assertEqual(self.git(self.source, "rev-parse", "HEAD"), incoming)
        self.assertEqual(output.read_text().strip(), requested_tree)

    def test_copy_accepts_a_source_that_configures_utf16_log_output(self) -> None:
        _ = self.git(self.source, "config", "i18n.logOutputEncoding", "UTF-16")
        tree = self.git(self.source, "rev-parse", "HEAD^{tree}")
        output = self.base / "copy-head"
        result = self.cli("hold", "--repo", str(self.source), "--tree", tree,
                          "--", "sh", "-eu", "-c",
                          'git rev-parse HEAD > "$1"', "copy-command", str(output))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output.read_text().strip(), self.head)

    def test_fresh_gate_holds_the_commit_and_lock_then_removes_its_task_folder(self) -> None:
        base = self.fresh_base()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(base)) as tree:
            self.assertEqual(tree, self.gates / '1')
            self.assertEqual(self.git(tree, 'rev-parse', 'HEAD'), base)
            self.assertEqual(build_folders.build_folder_state(tree), 'held')
            self.assertEqual(list(scratch.registered_copy_paths()), [])
            self.assertEqual(self.git(self.source, 'branch', '--show-current'), 'main')
        self.assertTrue(tree.exists())
        self.assertEqual(build_folders.build_folder_state(tree), 'free')

    def test_a_staff_name_with_a_dot_gets_a_valid_fresh_folder(self) -> None:
        base = self.fresh_base()
        _ = staff.rename(staff.StaffId(self.owner_id), 'unit.test')
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(base)) as tree:
            self.assertEqual(tree.name, '1')
            self.assertEqual(self.git(tree, 'rev-parse', 'HEAD'), base)
            self.assertEqual(self.lease(tree)['unit'], tree.parent.name)
            listing = self.cli('list')
            self.assertIn('unit.test', listing.stdout)
        self.assertEqual(build_folders.build_folder_state(tree), 'free')

    def test_fresh_gate_removes_its_folder_after_a_caller_exception(self) -> None:
        base = self.fresh_base()
        failure = ValueError("the gate failed")
        folders: list[Path] = []
        with self.assertRaises(ValueError) as raised:
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(base)) as tree:
                folders.append(tree)
                raise failure
        self.assertIs(raised.exception, failure)
        self.assertTrue(folders[0].exists())
        self.assertEqual(build_folders.build_folder_state(folders[0]), "free")

    def test_fresh_gate_removes_its_folder_after_a_merge_conflict(self) -> None:
        _ = self.fresh_base()
        _ = self.git(self.source, "switch", "-qc", "incoming")
        _ = (self.source / "tracked.txt").write_text("incoming conflict\n")
        _ = self.git(self.source, "commit", "-qam", "incoming conflict")
        _ = self.git(self.source, "switch", "-q", "main")
        _ = (self.source / "tracked.txt").write_text("base conflict\n")
        _ = self.git(self.source, "commit", "-qam", "base conflict")
        base = self.git(self.source, "rev-parse", "HEAD")
        with self.assertRaises(copies.PreparationError):
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(base),
                                 merge=copies.MergeRevision("incoming")):
                self.fail("A conflicting merge must not enter the caller")
        self.assertEqual(list((self.base / "scratch").rglob("checkout")), [])

    def test_fresh_gates_of_one_owner_overlap_without_reusing_a_tree(self) -> None:
        base = self.fresh_base()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(base)) as first:
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(base)) as second:
                self.assertNotEqual(first, second)
                self.assertTrue(first.exists())
                self.assertTrue(second.exists())
                self.assertTrue(second.is_relative_to(self.gates))
            self.assertTrue(second.exists())
            self.assertTrue(first.exists())
        self.assertTrue(first.exists())

    def test_overlapping_gates_build_in_their_own_leased_caches(self) -> None:
        previous = os.environ.get('CARGO_BUILD_BUILD_DIR')
        with copies.standing(self.owner_id, self.source, copies.CommittedSource('HEAD')) as first:
            first_output = Path(os.environ['CARGO_BUILD_BUILD_DIR'])
            with copies.standing(self.owner_id, self.source, copies.CommittedSource('HEAD')) as second:
                second_output = Path(os.environ['CARGO_BUILD_BUILD_DIR'])
                self.assertNotEqual(first_output, second_output)
                self.assertEqual(first_output, first / "target")
                self.assertEqual(second_output, second / "target")
                for tree in (first, second):
                    self.assertFalse((tree / 'target').is_symlink())
                    self.assertEqual(self.git(tree, 'status', '--porcelain'), '')
                    self.assertEqual(build_folders.build_folder_state(tree), 'held')
            self.assertEqual(os.environ['CARGO_BUILD_BUILD_DIR'], str(first_output))
        self.assertEqual(os.environ.get('CARGO_BUILD_BUILD_DIR'), previous)
        self.assertEqual(build_folders.build_folder_state(first), 'free')
        self.assertEqual(build_folders.build_folder_state(second), 'free')
        # A command inside a build copy inherits that copy's cache; a gate it opens builds in its own copy's cache.
        outer = str(self.base / "cargo" / "outer-copy1")
        with mock.patch.dict(os.environ, {"CARGO_BUILD_BUILD_DIR": outer}):
            with copies.standing(self.owner_id, self.source, copies.CommittedSource('HEAD')) as first:
                self.assertEqual(os.environ['CARGO_BUILD_BUILD_DIR'], str(first / "target"))
            self.assertEqual(os.environ['CARGO_BUILD_BUILD_DIR'], outer)
        for output in (str(self.base / "explicit-output"), "relative-output"):
            with self.subTest(output=output), mock.patch.dict(os.environ, {"CARGO_BUILD_BUILD_DIR": output}):
                with copies.standing(self.owner_id, self.source, copies.CommittedSource('HEAD')) as first:
                    self.assertEqual(os.environ['CARGO_BUILD_BUILD_DIR'], str(first / "target"))
                    with copies.standing(self.owner_id, self.source, copies.CommittedSource('HEAD')) as second:
                        self.assertEqual(os.environ['CARGO_BUILD_BUILD_DIR'], str(second / "target"))
                    self.assertEqual(os.environ['CARGO_BUILD_BUILD_DIR'], str(first / "target"))

    def test_rescued_workspace_retry_removes_unchanged_source_and_keeps_new_edits(self) -> None:
        for changed in (False, True):
            with self.subTest(changed=changed):
                name = f"rescued-retry-{changed}"
                task = f"gate:{name}"
                tree = copies.workspace_path(self.owner_id, self.source, name)
                manifest = self.base / f"{name}.json"
                _ = manifest.write_text(json.dumps({"version": 2, "canonical": str(self.source), "base": self.head,
                    "crates": {"saved": {"checkout": str(tree), "stage": "abandoned"}}}))
                created: dict[Path, os.stat_result] = {}
                with registered_workspace(self.owner_id, self.source, self.head, name=name, branch="worker",
                                      task=task, run_manifest=manifest, on_create=created.__setitem__):
                    _ = (tree / "tracked.txt").write_text("saved dirty workspace\n")
                with (mock.patch.object(copies, "rescue_workspace", wraps=copies.rescue_workspace) as rescue,
                      mock.patch.object(scratch, "remove", side_effect=OSError("stop after intent"))):
                    with self.assertRaisesRegex(copies.CopyError, "stop after intent"):
                        copies.end_workspaces(task, [tree], created=created)
                    rescue.assert_called_once()
                self.assertTrue(scratch.removal_mark(tree).is_file())
                if changed:
                    _ = (tree / "tracked.txt").write_text("new edit after rescue\n")
                with mock.patch.object(copies, "rescue_workspace", side_effect=AssertionError("duplicate rescue")):
                    if changed:
                        with self.assertRaisesRegex((copies.CopyError, scratch.ScratchError), "uncommitted changes"):
                            copies.end_workspaces(task, [tree], created=created)
                    else:
                        copies.end_workspaces(task, [tree], created=created)
                if changed:
                    self.assertEqual((tree / "tracked.txt").read_text(), "new edit after rescue\n")
                    self.assertTrue(scratch.removal_mark(tree).is_file())
                else:
                    self.assertFalse(tree.exists())
                    self.assertFalse(scratch.removal_mark(tree).exists())

    def test_workspace_cleanup_exports_clean_branch_commits_before_deletion(self) -> None:
        run_git = copies.git

        def refuse_export(repo: Path, *arguments: str, data: bytes | None = None) -> bytes:
            if arguments and arguments[0] == "fetch":
                raise copies.CopyError("stash rescue export refused")
            return run_git(repo, *arguments, data=data)

        for source_gone, export_failure in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(source_gone=source_gone, export_failure=export_failure):
                source = self.base / f"rescue-source-{source_gone}-{export_failure}"
                _ = self.git(self.base, "clone", "-q", str(self.source), str(source))
                for key in ("user.name", "user.email"):
                    _ = self.git(source, "config", key, self.git(self.source, "config", key))
                name = f"rescue-{source_gone}-{export_failure}"
                task = f"gate:{name}"
                tree = copies.workspace_path(self.owner_id, source, name)
                manifest = self.base / f"{name}.json"
                _ = manifest.write_text(json.dumps({"version": 2, "canonical": str(source), "base": self.head,
                    "crates": {"saved": {"checkout": str(tree), "stage": "abandoned"}}}))
                created: dict[Path, os.stat_result] = {}
                with registered_workspace(self.owner_id, source, self.head, name=name, branch="worker",
                                      task=task, run_manifest=manifest, on_create=created.__setitem__):
                    _ = (tree / "tracked.txt").write_text("unpublished clean commit\n")
                    _ = self.git(tree, "commit", "-qam", "workspace commit")
                    tip = self.git(tree, "rev-parse", "HEAD")
                    _ = self.git(tree, "branch", "saved-work")
                    _ = self.git(tree, "reset", "--hard", self.head)
                    stash_contents = (f"first stashed edit {name}", f"second stashed edit {name}")
                    for content in stash_contents:
                        _ = (tree / "tracked.txt").write_text(content + "\n")
                        _ = self.git(tree, "stash", "push", "-qm", content)
                    stashes = self.git(tree, "reflog", "show", "--format=%H", "refs/stash").splitlines()
                    self.assertEqual(len(stashes), 2)
                    for stash in stashes:
                        self.assertNotEqual(subprocess.run(["git", "-C", str(source), "cat-file", "-e", stash],
                            check=False, capture_output=True).returncode, 0)
                    _ = self.git(tree, "repack", "-a", "-d")
                    (tree / ".git/objects/info/alternates").unlink()
                if source_gone:
                    _ = self.git(tree, "remote", "set-url", "origin", "https://example.invalid/gone.git")
                    shutil.rmtree(source)
                if export_failure:
                    with mock.patch.object(copies, "git", side_effect=refuse_export):
                        with self.assertRaisesRegex(copies.CopyError, "stash rescue export refused"):
                            copies.end_workspaces(task, [tree], created=created)
                    self.assertTrue(tree.exists())
                    self.assertEqual(self.git(tree, "reflog", "show", "--format=%H", "refs/stash").splitlines(), stashes)
                copies.end_workspaces(task, [tree], created=created)
                self.assertFalse(tree.exists())
                root = copy_record.copies_root()
                destination = (root.with_name(root.name + "-rescues.git") if source_gone
                               else copies.copy_source(source))
                refs = self.git(destination, "for-each-ref", "--format=%(refname)", "refs/rescue/").splitlines()
                self.assertTrue(refs)
                self.assertTrue(any(subprocess.run(["git", "-C", str(destination), "merge-base", "--is-ancestor",
                    tip, ref], check=False).returncode == 0 for ref in refs))
                self.assertEqual(self.git(destination, "show", tip + ":tracked.txt"), "unpublished clean commit")
                for stash, content in zip(stashes, reversed(stash_contents), strict=True):
                    self.assertTrue(any(subprocess.run(["git", "-C", str(destination), "merge-base", "--is-ancestor",
                        stash, ref], check=False).returncode == 0 for ref in refs))
                    self.assertEqual(self.git(destination, "show", stash + ":tracked.txt"), content)

    def test_nested_manifest_and_uncommitted_root_manifest_keep_a_fresh_gate(self) -> None:
        _ = self.fresh_base()
        nested = self.source / "scripts/proof_crate"
        nested.mkdir(parents=True)
        _ = (nested / "Cargo.toml").write_text("[workspace]\n")
        _ = self.git(self.source, "add", ".")
        _ = self.git(self.source, "commit", "-qm", "add a nested manifest")
        base = self.git(self.source, "rev-parse", "HEAD")
        _ = (self.source / "Cargo.toml").write_text("[workspace]\n")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(base)) as tree:
            self.assertTrue(tree.is_relative_to(self.gates))
            self.assertTrue((tree / "scripts/proof_crate/Cargo.toml").exists())
            self.assertFalse((tree / "Cargo.toml").exists())
        self.assertTrue(tree.exists())

    def test_committed_root_manifest_reuses_output_despite_working_file_removal(self) -> None:
        (self.source / "Cargo.toml").unlink()
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as tree:
            output = tree / "target/compiled"
            _ = output.write_text("retained output")
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as reused:
            self.assertEqual(reused, tree)
            self.assertEqual(reused, tree)
            self.assertEqual(output.read_text(), "retained output")
            self.assertEqual((reused / "Cargo.toml").read_text(), "[workspace]\n")

    def test_fresh_gate_applies_working_changes_before_a_merge(self) -> None:
        base = self.fresh_base()
        incoming = self.incoming()
        _ = (self.source / "untracked.txt").write_text("working content\n")
        with copies.standing(self.owner_id, self.source, copies.WorktreeSource(base, self.source),
                             merge=copies.MergeRevision("incoming")) as tree:
            self.assertTrue(tree.is_relative_to(self.gates))
            self.assertEqual(self.git(tree, "rev-parse", "HEAD^2"), incoming)
            self.assertEqual((tree / "incoming.txt").read_text(), "merged content\n")
            self.assertEqual((tree / "untracked.txt").read_text(), "working content\n")
        self.assertTrue(tree.exists())

    def test_fresh_gate_removal_failure_preserves_the_caller_exception(self) -> None:
        base = self.fresh_base()
        failure = ValueError('the gate failed')
        tree = self.gates / '1'
        with self.assertRaises(ValueError) as raised:
            with copies.standing(self.owner_id, self.source, copies.CommittedSource(base)) as held:
                self.assertEqual(held, tree)
                _ = (held / 'target/proof').write_text('keep the output')
                raise failure
        self.assertIs(raised.exception, failure)
        self.assertEqual((tree / 'target/proof').read_text(), 'keep the output')
        self.assertEqual(build_folders.build_folder_state(tree), 'free')

    @contextmanager
    def clone_build_root(self, root: Path) -> Generator[None]:
        settings = Path(os.environ["CONF_DIR"]) / "build_folders.conf"
        saved = settings.read_bytes()
        try:
            write_private_build_roots(settings, self.base / "case-builds" / root.name)
            yield
        finally:
            _ = settings.write_bytes(saved)

    def test_clone_cli_creates_a_task_owned_checkout_without_a_root_busy_mark(self) -> None:
        arguments = ("clone", str(self.source), "--task", "gate:camera")
        blocked_registry = self.base / "unwritable-registry"
        blocked_registry.touch()
        self.write_config({**self.settings, "remote_registry": str(blocked_registry)})
        with self.subTest(holder="unwritable registry"):
            result = self.cli(*arguments, "--name", "camera")
            self.assertEqual(result.returncode, 0, result.stderr)
        self.write_config(self.settings)
        checkout = Path(result.stdout.strip())
        self.assertEqual(checkout.parent, self.base / "build/checkout/copy-owner")
        self.assertEqual((checkout / "tracked.txt").read_text(), "source HEAD\n")
        self.assertFalse((checkout / scratch.BUSY).exists())
        record = scratch.task_of(checkout)
        assert isinstance(record, copy_record.Registered)
        self.assertEqual(record.task, "gate:camera")
        self.assertIs(record.fields["test_hana_clone"], True)
        self.assertEqual(record.fields["source_path"], str(self.source))
        self.assertEqual(record.fields["source_commit"], self.git(checkout, "rev-parse", "HEAD"))
        self.assertEqual([entry.path for entry in scratch.end("gate:camera")], [checkout])
        self.assertTrue(checkout.is_dir())
        self.assertEqual((self.source / "tracked.txt").read_text(), "source HEAD\n")

        with self.subTest(holder="retired explicit owner"):
            folder = checkout.parent
            before = set(folder.iterdir())
            missing_owner = "00000000-0000-4000-8000-000000000001"
            refused = self.cli(*arguments, "--name", "retired-owner", "--owner", missing_owner)
            self.assertEqual(set(folder.iterdir()), before, refused.stderr)
            self.assertNotEqual(refused.returncode, 0, refused.stdout)
            self.assertIn("copy owner is absent from staff", refused.stderr)

        with self.subTest(holder="implicit Mac clone has a natedev owner"):
            from scripts.agents import remote
            from scripts.production.staff_test_support import private_publication_peer

            row = staff.by_id(staff.StaffId(self.owner_id))
            assert row is not None
            staff_file = Path(os.environ["STAFF_FILE"])
            saved = staff_file.read_bytes()
            with private_publication_peer(self.base):
                _ = staff.set_worktree(row.id, staff.PresentWorktree("natedev", self.source), expected=row.worktree)
            try:
                with mock.patch.object(remote, "local_machine", return_value="mac"):
                    result = self.cli(*arguments, "--name", "peer-owner")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((Path(result.stdout.strip()) / "tracked.txt").read_text(), "source HEAD\n")
            finally:
                _ = staff_file.write_bytes(saved)

        for explicit in (True, False):
            with self.subTest(holder="owner disappears during clone", explicit=explicit):
                staff_file = Path(os.environ["STAFF_FILE"])
                saved = staff_file.read_bytes()
                initialize = copies.initialize_git
                created: list[Path] = []

                def retire_during_clone(path: Path, source: Path) -> None:
                    initialize(path, source)
                    created.append(path)
                    _ = staff_file.write_text('{"schema": 2, "rows": []}\n')

                try:
                    with mock.patch.object(copies, "initialize_git", side_effect=retire_during_clone):
                        result = self.cli(*arguments, "--name", "owner-lost",
                                          *(("--owner", self.owner_id) if explicit else ()))
                finally:
                    _ = staff_file.write_bytes(saved)
                (created_path,) = created
                self.assertEqual((created_path / "tracked.txt").read_text(), "source HEAD\n")
                self.assertIsInstance(scratch.task_of(created_path), copy_record.Registered)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("copy owner is absent from staff", result.stderr)
                self.assertIn(f"localhost:{created_path}", result.stderr)

        dashless = self.owner_id.replace("-", "")
        partly_dashed = self.owner_id.replace("-", "", 1)
        for maker_owner, caller_owner in ((self.owner_id, dashless), (dashless, self.owner_id),
                                          (partly_dashed, self.owner_id), (partly_dashed, partly_dashed)):
            with self.subTest(maker=maker_owner, caller=caller_owner), \
                    tempfile.TemporaryDirectory(prefix="clone-spelling-", dir=self.base) as directory, \
                    mock.patch.dict(os.environ, {copy_record.ROOT_ENV: directory}):
                with self.clone_lease_fixture(Path(directory), maker_owner, "fixture", [], second=False) as (maker, trees):
                    assert maker.stdin is not None
                    maker.stdin.close()
                    self.assertEqual(maker.wait(timeout=TEST_HANG_GUARD_SECS), 0)
                    result = self.cli(*arguments, "--name", "new-clone", "--owner", caller_owner)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn("The holder ended for these clones.", result.stderr)
                    self.assertIn(str(trees[0]), result.stderr)

        for holder in ("gone", "implicit owner", "live", "registration exited", "another owner",
                       "another host", "reused", "unreadable", "malformed start", "replaced clone",
                       "protected checkout", "wrong clone path", "invalid repository", "same owner replacement",
                       "unusual start", "session command", "lease after setup", "implicit lease after setup"):
            with self.subTest(holder=holder), tempfile.TemporaryDirectory(prefix="lease case ",
                                                                         dir=self.base) as directory, \
                    mock.patch.dict(os.environ, {copy_record.ROOT_ENV: directory}), self.clone_build_root(Path(directory)), ExitStack() as scope:
                root = Path(directory)
                self.write_config({**self.settings, "remote_registry": str(root / "mirrors")})
                owner = "another-owner" if holder == "another owner" else self.owner_id
                saved_session = "--flag-like" if holder == "session command" else "fixture"
                parent = root
                setup: list[Path] = []
                if holder == "session command":
                    session_root = root / "sessions"
                    parent = session_root / "clone maker"
                    parent.mkdir(parents=True)
                    _ = cast(object, scope.enter_context(mock.patch.dict(os.environ, {session_folder.ROOT_ENV: str(session_root)})))
                if holder in ("lease after setup", "implicit lease after setup"):
                    owner_options = ("--owner", owner) if holder == "lease after setup" else ()
                    result = self.cli(*arguments, "--name", "previous", "--repository", "origin",
                                      "--session", saved_session, *owner_options)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    completed = Path(result.stdout.strip())
                    self.assertEqual((completed / "tracked.txt").read_text(), "source HEAD\n")
                    setup.append(completed)
                with self.clone_lease_fixture(parent, owner, saved_session, setup, second=holder == "gone") as (maker, existing):
                    assert maker.stdin is not None
                    if holder not in ("live", "registration exited"):
                        maker.stdin.close()
                        self.assertEqual(maker.wait(timeout=TEST_HANG_GUARD_SECS), 0)
                    tree = existing[0]
                    if holder in ("registration exited", "protected checkout", "wrong clone path", "malformed start",
                                  "invalid repository", "another host", "same owner replacement"):
                        # The registrar runs separately from the folder lease holder.
                        register = ("register-remote", "--host", "localhost", "--path", str(tree), "--owner", owner,
                                    "--repository", "origin", "--session", "fixture")
                        if holder == "registration exited":
                            # This holder starts the real command line; the others fork the same CLI.
                            registration = subprocess.run([sys.executable, str(Path(copies.__file__).resolve()),
                                *register], text=True, capture_output=True, check=False, timeout=TEST_HANG_GUARD_SECS)
                        else:
                            registration = self.forked_copies(*register)
                        self.assertEqual(registration.returncode, 0, registration.stderr)
                    if holder in ("reused", "unreadable", "malformed start", "unusual start"):
                        fields = copies.clone_lease_fields(tree)
                        if holder == "unreadable":
                            fields["pid"] = "unknown"
                        elif holder == "malformed start":
                            fields.update(pid=os.getpid(), process_start="bad identity")
                        elif holder == "unusual start":
                            current = process_start.process_start(os.getpid())
                            assert isinstance(current, process_start.Started)
                            fields.update(pid=os.getpid(), process_start=(
                                "0" + current.start if os.uname().sysname == "Linux" else "Sun Feb 31 22:00:00 2020"))
                        else:
                            fields.update(pid=os.getpid(), process_start=(
                                "0" if os.uname().sysname == "Linux" else "Wed Nov  4 22:00:00 2020"))
                        _ = build_folders.lease_path(tree).write_text(json.dumps(fields))
                    elif holder in ("another host", "invalid repository"):
                        path = remote_copy_records.remote_record_path(remote_copy_records.RemoteMirror(owner, copies.SelectedRepository("origin"),
                                                                           "localhost", str(tree), saved_session))
                        fields = cast(dict[str, object], json.loads(path.read_text()))
                        if holder == "another host":
                            fields["host"] = "other-host"
                        else:
                            del fields["repo"]
                        _ = path.write_text(json.dumps(fields))
                    elif holder == "replaced clone":
                        copies.mark_mirror(tree, "another-owner", "origin", "fixture")
                    elif holder == "same owner replacement":
                        copies.mark_mirror(tree, owner, "origin", "replacement")
                        copies.register_scratch_clone(tree, copies.CloneSource.UNAPPROVED,
                                                     owner=owner, repository="origin", session="replacement")
                    elif holder == "wrong clone path":
                        _ = scratch.update_record(tree, lambda current: {
                            **(current.fields if isinstance(current, copy_record.Registered) else {}),
                            "clone_path": str(root / "different clone"),
                        })

                    if holder in ("gone", "implicit owner", "reused", "session command", "lease after setup",
                                  "implicit lease after setup"):
                        before = sorted(root.rglob("*"))
                        contents = self.snapshot(root)
                        owner_options = () if holder in ("implicit owner", "implicit lease after setup") else ("--owner", self.owner_id)
                        result = self.cli(*arguments, "--name", "camera", *owner_options)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, "")
                        lines = result.stderr.splitlines()
                        self.assertEqual(lines[1:1 + len(existing)], [str(path) for path in existing])
                        self.assertEqual(lines[1 + len(existing)], "Run one removal command per path.")
                        commands = [shlex.split(line) for line in lines[2 + len(existing):]]
                        session_options = ([f"--session={saved_session}"] if holder == "session command"
                                           else ["--session", saved_session])
                        self.assertEqual(commands, [[
                            "~/.claude/scripts/lib/py", "~/.claude/scripts/copies/copies.py", "mirror-remove",
                            "--path", str(path), "--owner", self.owner_id, "--repository", "origin",
                            *session_options, "--host", "localhost",
                        ] for path in existing])
                        for path, command in zip(existing, commands, strict=True):
                            removal = copies.parse_copy_arguments(command[2:])
                            self.assertEqual((removal.action, removal.path, removal.owner, removal.repository,
                                              removal.session, removal.host),
                                             ("mirror-remove", str(path), self.owner_id, "origin", saved_session, "localhost"))
                        self.assertEqual(sorted(root.rglob("*")), before)
                        self.assertEqual(self.snapshot(root), contents)
                    else:
                        # The name check runs after the guard and before Git creates another clone.
                        options = [*arguments, "--name", "invalid/name"]
                        result = invoke_cli(copies, lambda: copies.main(options), options, dict(os.environ),
                                            tree if holder == "protected checkout" else self.base)
                        self.assertIn("a name is letters, digits, - and _", result.stderr)

    def test_clone_cli_registers_the_source_repository_for_retirement(self) -> None:
        options = ("--owner", self.owner_id, "--session", "setup", "--task", "gate:retirement")
        origin = self.base / "origin.git"
        _ = self.git(origin, "remote", "set-url", "origin", "~missing-home-l6032/upstream.git")
        for source in (self.base / "missing", self.source):
            with self.subTest(source=source):
                before = list(self.base.glob("build/*/*/hana-*"))
                refused = self.cli("clone", str(source), *options)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("--repository", refused.stderr)
                self.assertNotIn("Traceback", refused.stderr)
                self.assertEqual(list(self.base.glob("build/*/*/hana-*")), before)
        _ = self.git(origin, "remote", "set-url", "origin", "https://example.invalid/upstream.git")
        for extra, name in (((), "upstream"), (("--repository", "selected"), "selected")):
            with self.subTest(repository=name):
                result = self.cli("clone", str(self.source), *options, *extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                tree = Path(result.stdout.strip())
                record = floor_claims.read_mirror_record(tree / floor_claims.MIRROR_RECORD)
                self.assertEqual(record["repo"], name)
                mirror = copies.local_clone_registration(tree, self.owner_id)
                self.assertEqual(mirror.repository.name, name)
                self.assertIn(mirror, copies.owned_remote_mirrors(self.owner_id, copies.SelectedRepository(name)))
                with mock.patch.object(floor_claims, "claim_reader_reply", return_value={"repositories": [], "mirrors": []}):
                    removed = self.cli("mirror-remove", "--host", "localhost", "--path", mirror.path,
                                       "--owner", mirror.owner, "--repository", name, "--session", mirror.session)
                self.assertEqual(removed.returncode, 0, removed.stderr)
                self.assertFalse(tree.exists())
                copies.unregister_remote(mirror.host, mirror.path)

    def test_local_clone_removal_matches_the_worktree_of_each_claim(self) -> None:
        other = {"path": str(self.source), "session": "first", "what": "test"}
        unknown = {"session": "unknown", "what": "test"}
        for repository, scope in (("hana", "hana"), ("claude_commands", ".claude")):
            tree = copies.clone(self.source, "gate:claims", owner=self.owner_id, repository=repository, session="fixture")
            record = tree / floor_claims.MIRROR_RECORD
            before = record.read_bytes()
            exact = {"path": str(tree), "session": "exact", "what": "test"}
            cases: list[tuple[str, list[dict[str, str]], str]] = []
            if repository == "hana":
                link = self.base / "alias"
                link.symlink_to(tree, target_is_directory=True)
                loop = self.base / "loop"
                loop.symlink_to(loop)
                inside = {"path": str(tree / ".git"), "session": "second", "what": "build"}
                cases.extend([
                    ("same", [{"path": str(tree)}], "a live claim"),
                    ("child", [inside], "session second (build)"),
                    ("second", [other, inside], "session second (build)"),
                    ("alias", [{"path": str(link / "missing")}], "a live claim"),
                    ("unreadable", [{"path": str(loop)}], "a live claim"),
                    ("unknown", [other, {}], "a live claim"),
                    ("old reply", [], "a live claim"),
                    ("all", [], "claim evidence unavailable"),
                    ("unknown first", [unknown, exact], "session exact (test)"),
                    ("unknown last", [exact, unknown], "session exact (test)"),
                    ("invalid after unknown", [unknown, {"path": "relative"}], "claim evidence unavailable"),
                ])
            else:
                cases.append(("different names", [exact], "session exact (test)"))
            cases.append(("unrelated", [other], ""))
            for case, worktrees, reason in cases:
                reply: dict[str, object] = {"repositories": ["*" if case == "all" else scope], "mirrors": []}
                if worktrees:
                    reply["worktrees"] = worktrees
                with (self.subTest(repository=repository, case=case),
                      mock.patch.object(floor_claims, "claim_reader_reply", return_value=reply)):
                    result = self.cli("mirror-remove", "--host", "localhost", "--path", str(tree),
                                      "--owner", self.owner_id, "--repository", repository, "--session", "fixture")
                    if reason:
                        self.assertNotEqual(result.returncode, 0, result.stdout)
                        self.assertIn(reason, result.stderr)
                        self.assertEqual(record.read_bytes(), before)
                        self.assertEqual((tree / "tracked.txt").read_text(), "source HEAD\n")
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertFalse(tree.exists())

    def test_the_session_sweep_knows_each_file_that_the_copy_tool_writes(self) -> None:
        """List 6062: a new file of the copy tool must fail here, and not keep each ended session folder."""
        work = self.base / "work"
        _ = self.git(self.source, "worktree", "add", "-q", "--detach", str(work), self.published)
        # An old clone lies directly in the build root. Its side files go beside it.
        with (self.clone_build_root(self.base / "ended"),
              mock.patch.object(copies, "clone_unit_folder", return_value=copy_record.build_root())):
            tree = copies.clone(work, "gate:ended", owner=self.owner_id, repository="hana", session="fixture")
        session = tree.parent
        with copies.claim_tree(tree, create=True):
            pass
        self.assertTrue((tree / ".git" / scratch.BUSY).is_file())
        shutil.rmtree(work)
        # The fixture uses one folder as build root and session folder. A real session folder is no build root.
        shutil.rmtree(session / ".build-claim-locks")
        with (mock.patch.object(session_sweep.SessionOwners, "keep", return_value=None),
              mock.patch.object(worktree_records, "main_checkout_for_word", return_value=self.source)):
            found = session_sweep.ended_folder(session, session_sweep.SessionOwners(frozenset(), None),
                                               tmp_sweep.ProcessUsesKnown([]), time.time())
        self.assertIsInstance(found, int, found)

    def test_owner_remove_uses_the_local_clone_marker_and_lease(self) -> None:
        remove_cases = ("no registry", "no task record", "ended lease holder", "stopped after move")
        for case in (*remove_cases, "another owner", "live lease", "live claim", "uncommitted changes",
                     "dirty build clone", "registered outside scope"):
            with self.subTest(case=case):
                session_root = self.base / case
                session = session_root / "caller"
                session.mkdir(parents=True)
                with (mock.patch.dict(os.environ, {session_folder.ROOT_ENV: str(session_root)}),
                      mock.patch.object(session_folder, "caller_folder", return_value=session),
                      self.clone_build_root(session_root), ExitStack() as fixtures):
                    if case in ("no task record", "uncommitted changes"):
                        # Only legacy session clones allow removal without a task record.
                        spec = build_folders.BuildFolderSpec(kind="scratch", parent=session, suffix_length=6,
                            purpose=copies.clone_owner_prefix(self.owner_id) + "hana", suffix="legacy", owner=self.owner_id)
                        _ = fixtures.enter_context(mock.patch.object(scratch, "task_spec", return_value=spec))
                    tree = copies.clone(self.source, "gate:old-clone", owner=self.owner_id, repository="hana",
                                        session="fixture", register_mirror=case == "registered outside scope")
                    if case == "registered outside scope":
                        outer = floor_claims.mirror_parent_lock_path(tree)
                        self.assertEqual(outer.parent, copy_record.build_root() / "checkout")
                        self.assertTrue(outer.is_file())
                        self.assertEqual(floor_claims.mirror_parent_lock_path(tree / "checkout").parent, tree.parent)
                if case in ("no task record", "uncommitted changes"):
                    (tree / copy_record.RECORD).unlink()
                if case in ("uncommitted changes", "dirty build clone"):
                    _ = (tree / "tracked.txt").write_text("keep this edit\n")
                if case == "another owner":
                    copies.mark_mirror(tree, "other-owner", "hana", "fixture")
                lease = build_folders.lease_path(tree)
                if case in ("ended lease holder", "live lease"):
                    fields = copies.clone_lease_fields(tree)
                    if case == "ended lease holder":
                        with subprocess.Popen(["true"]) as holder:
                            self.assertEqual(holder.wait(timeout=TEST_HANG_GUARD_SECS), 0)
                        pid = holder.pid
                    else:
                        pid = os.getpid()
                    _ = lease.write_text(json.dumps({**fields, "released": False, "pid": pid}))
                claims = frozenset({"hana"}) if case == "live claim" else frozenset[str]()
                with (mock.patch.dict(os.environ, {session_folder.ROOT_ENV: str(session_root)}),
                      self.clone_build_root(session_root),
                      mock.patch.object(floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(claims))):
                    options = ("--repo", str(self.source)) if case == "registered outside scope" else ()
                    if case == "stopped after move":
                        with (mock.patch.object(scratch, "remove", side_effect=OSError("stop after move")),
                              mock.patch.object(build_folders, "_restore_removal")):
                            first = self.cli("remove", *options)
                        self.assertNotEqual(first.returncode, 0)
                        self.assertFalse(tree.exists())
                        self.assertTrue(scratch.removal_mark(tree).is_file())
                        self.assertIn(str(tree), scratch.holds())
                    result = self.cli("remove", *options)
                if case in remove_cases:
                    self.assertFalse(scratch.removal_mark(tree).exists())
                    self.assertNotIn(str(tree), scratch.holds())
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), [f"selected {tree}", f"removed {tree}"])
                    self.assertFalse(tree.exists())
                    self.assertFalse(lease.exists())
                    self.assertFalse(tree.with_name(tree.name + ".lock").exists())
                    self.assertEqual(copies.owned_remote_mirrors(self.owner_id), [])
                elif case == "registered outside scope":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), [
                        "No copies selected. Use copies.py remove --copy PATH to request a specific copy.",
                    ])
                    self.assertTrue(tree.is_dir())
                    self.assertTrue(lease.is_file())
                    mirror, = copies.owned_remote_mirrors(self.owner_id)
                    self.assertEqual(mirror.path, str(tree))
                else:
                    self.assertTrue(tree.is_dir())
                    self.assertNotEqual(result.returncode, 0)
                    line, = result.stderr.splitlines()
                    self.assertIn(str(tree), line)
                    reason = {"another owner": "another owner", "live lease": "lease holder",
                              "live claim": "busy", "uncommitted changes": "uncommitted changes",
                              "dirty build clone": "uncommitted changes"}[case]
                    self.assertIn(reason, line)

    def test_owner_selects_clones_by_record_after_a_rename(self) -> None:
        build = copy_record.build_root()
        old_form = build_folders.BuildFolderSpec(kind="scratch", parent=build, suffix_length=6,
            purpose=copies.clone_owner_prefix(self.owner_id) + "hana", suffix="legacy", owner=self.owner_id)

        def clone(word: str, owner: str) -> Path:
            return copies.clone(self.source, "gate:select", word, owner=owner, repository="hana", session="fixture")

        with mock.patch.object(scratch, "task_spec", return_value=old_form):
            old = clone("hana", self.owner_id)
        first, other = clone("first", self.owner_id), clone("other", "other-unit")
        _ = staff.rename(staff.StaffId(self.owner_id), "renamed")
        second = clone("second", self.owner_id)
        self.assertEqual([path.parent for path in (old, first, other, second)],
                         [build, *(build / "checkout" / unit for unit in ("copy-owner", "other-unit", "renamed"))])
        self.assertEqual(sorted(copies.owner_clone_paths(self.owner_id)), sorted((old, first, second)))
        _ = (first / "tracked.txt").write_text("keep this edit\n")
        with mock.patch.object(floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(frozenset())):
            result = self.cli("remove")
        self.assertIn("uncommitted changes", result.stderr)
        self.assertEqual([path.exists() for path in (old, first, other, second)], [False, True, True, False],
                         result.stdout + result.stderr)

        with self.subTest("a worktree has the name"), mock.patch.object(scratch, "random_suffix", return_value="taken"):
            (copy_record.worktree_root() / "checkout/renamed/hana-taken").mkdir(parents=True)
            with self.assertRaisesRegex(copies.CopyError, "a worktree has this name"):
                _ = clone("hana", self.owner_id)

    def test_task_end_during_clone_setup_keeps_completion_fields(self) -> None:
        task = "gate:clone-setup"
        ended = time.time()
        initialize = copies.initialize_git

        def end_during_setup(path: Path, source: Path) -> None:
            self.assertEqual([entry.path for entry in scratch.end(task, now=ended)], [path])
            self.assertTrue(path.is_dir())
            initialize(path, source)

        with mock.patch.object(copies, "initialize_git", side_effect=end_during_setup):
            checkout = copies.clone(self.source, task)
        record = scratch.task_of(checkout)
        assert isinstance(record, copy_record.Registered)
        self.assertEqual(record.fields.get("ended"), ended)
        self.assertEqual(record.fields.get("ended_task"), task)
        self.assertIs(record.fields["test_hana_clone"], True)
        self.assertEqual(record.fields["source_path"], str(self.source))
        self.assertEqual(record.fields["source_commit"], self.head)

    def test_ssh_copy_preserves_the_validated_caller_anchor(self) -> None:
        trusted = Path.home() / "rust"
        trusted.mkdir()
        config = Path(os.environ["CONF_DIR"]) / "nix_env.conf"
        _ = write_config_fixture(config, "trusted_home_folders=rust\n")
        binaries = self.base / "bin"
        binaries.mkdir()
        direnv = binaries / "direnv"
        _ = direnv.write_text("#!/bin/sh\nexit 1\n")
        direnv.chmod(0o755)
        fixture_path = str(binaries) + os.pathsep + os.environ["PATH"]

        plain = trusted / "plain"
        _ = self.git(self.source, "clone", "-q", str(self.source), str(plain))
        repository = trusted / "repository"
        _ = self.git(plain, "clone", "-q", str(plain), str(repository))
        for checkout in (repository, self.source):
            _ = (checkout / ".envrc").write_text("export FIXTURE_ENVRC=1\n")
            _ = self.git(checkout, "add", ".envrc")
            _ = self.git(checkout, "commit", "-qm", "Add the approved envrc")
        approved_commit = self.git(repository, "rev-parse", "HEAD")

        outside = self.base / "linked-outside"
        _ = self.git(repository, "worktree", "add", "-q", "--detach", str(outside))
        inside = trusted / "linked-inside"
        _ = self.git(self.source, "worktree", "add", "-q", "--detach", str(inside))
        task_clone = copies.clone(repository, "gate:ssh-envrc")
        _ = self.git(task_clone, "commit", "--allow-empty", "-qm", "Advance the task clone")
        self.assertNotEqual(self.git(task_clone, "rev-parse", "HEAD"), approved_commit)
        readable = copies.clone(plain, "gate:ssh-readable")
        invalid = copies.clone(plain, "gate:ssh-invalid-anchor")
        _ = scratch.update_record(invalid, lambda record: {
            **(record.fields if isinstance(record, copy_record.Registered) else {}),
            "generated_source": True, "source_commit": "f" * len(self.head),
        })
        for caller in (readable, invalid):
            record_path = copy_record.record_path(caller)
            assert record_path is not None
            self.assertIsInstance(copy_record.read_record(record_path), copy_record.Registered)

        cases = (
            ("trusted-envrc", repository, True, str(repository), approved_commit),
            ("linked-outside", outside, True, str(repository), approved_commit),
            ("linked-inside", inside, True, str(inside), self.git(inside, "rev-parse", "HEAD")),
            ("task-clone", task_clone, True, str(repository), approved_commit),
            ("trusted-no-envrc", plain, True, str(plain), self.head),
            ("untrusted-readable-record", readable, False, None, None),
            ("approved-with-invalid-anchor", invalid, True, None, None),
        )
        for name, caller, caller_approved, anchor_path, anchor_commit in cases:
            with self.subTest(caller=name), mock.patch.dict(os.environ, {"PATH": fixture_path}):
                self.assertEqual(offload.trusted_linux_source(caller), caller_approved)
                with copies.requested_source(caller, copies.CommittedSource("HEAD"), copies.NO_MERGE) as source:
                    _ = (source / "tracked.txt").write_text("the admitted change\n")
                    tree = copies.staged_tree(source, include_worktree=True)
                    with copies.remote_step_source(source, tree, caller, SSH_SOURCE_TRUST) as checkout:
                        self.assertEqual((checkout / "tracked.txt").read_text(), "the admitted change\n")
                        approved = anchor_path is not None
                        self.assertEqual(offload.trusted_linux_source(checkout), approved,
                                         "SSH copy approval differs from its validated anchor")
                        record = copy_record.read_record(checkout / copy_record.RECORD)
                        assert isinstance(record, copy_record.Registered)
                        self.assertEqual(record.fields.get("source_path"), anchor_path)
                        self.assertEqual(record.fields.get("source_commit"), anchor_commit)
                        self.assertEqual("generated_source" in record.fields, approved)


if __name__ == "__main__":
    _ = unittest.main()
