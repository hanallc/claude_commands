"""Prove the worktree purge at lifecycle events with private Git repositories."""

from __future__ import annotations

import builtins
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import ModuleType
from typing import ClassVar, cast, final, override
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from scripts.agents import remote, shutdown, stop_resume
from scripts.copies import copies
from scripts.herdr import herdr
from scripts.lib import build_folders, conf, main_push_lock
from scripts.lint import sweep
from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, RemovalSandbox
from scripts.lint.test_removal_bwrap import PROBE_OUTSIDE
from scripts.message import process_table, session_records, session_send
from scripts.production import (checkpoint_gate, fast_track, gate, merge_checkpoint, production_doc,
                                production_lifecycle, staff, unit_config, worker)
from scripts.production.production_names import MERGE_CHECKOUT_FIELD
from scripts.worktree import purge, worktree_records, worktrees
from scripts.worktree.test_purge_bwrap import (
    OTHER_OWNER, OWNER, PAYLOAD, SEED, UNIT, Fixture, Tree, at_final_check, canary, contents, git,
    journal_lines, origin, process_using, purge_journal,
)

PROVE = """
import sys

sys.path.insert(0, sys.argv[1])
from scripts.worktree.test_purge_lifecycle_bwrap import prove_case

prove_case(sys.argv[2])
"""

PURGE_SWITCH = "folders.purge_finished_worktrees"
PRODUCER = "11111111-1111-4111-8111-111111111111"
SHOWRUNNER = "33333333-3333-4333-8333-333333333333"


def set_removal(enabled: bool) -> None:
    write_removal_policy(str(enabled).lower())


def write_removal_policy(value: str) -> None:
    path = conf.path("build_folders")
    text = path.read_text()
    lines = [line for line in text.splitlines() if line.partition("=")[0].strip() != PURGE_SWITCH]
    lines.append(f"{PURGE_SWITCH}={value}")
    _ = path.write_text("\n".join(lines) + "\n")


def expect_candidate(text: str, tree: Tree, count: int) -> None:
    """Check all three facts in the text for one worktree."""
    assert f"{tree.checkout} (branch {tree.record.branch}, {count} commits not on origin/main)" in text, text


def expect_report(output: str, tree: Tree, count: int) -> None:
    prefix = f"Worktree purge: {tree.checkout} "
    lines = [line for line in output.splitlines() if line.startswith(prefix)]
    assert len(lines) == 1, (tree.checkout, output)
    expect_candidate(lines[0], tree, count)


@contextmanager
def record_messages() -> Generator[list[tuple[str, ...]]]:
    messages: list[tuple[str, ...]] = []
    delivered: set[str] = set()

    def record(*arguments: str) -> list[str]:
        assert "--once-per-key" in arguments, arguments
        key = arguments[arguments.index("--key") + 1]
        if key not in delivered:
            messages.append(arguments)
            delivered.add(key)
        return [sys.executable, "-B", "-c", "pass"]

    with mock.patch.object(session_send, "send_argv", record):
        yield messages


@final
class LifecycleFixture(Fixture):
    @override
    def make_tree(self, short: str, *, unit: str = UNIT, start: str = "refs/remotes/origin/main",
                  allocate: bool = True) -> Tree:
        tree = super().make_tree(short, unit=unit, start=start, allocate=allocate)
        if allocate:
            assert worktrees.assigned_output_identity(tree.checkout, tree.output) is not None, tree.output
        return tree

    def production(self, destination: str) -> production_doc.ProductionDocument:
        document = self.root / "production.md"
        _ = document.write_text(
            f"# Production — proof\n- **Merge branch:** `{destination}`\n" +
            f"- **Showrunner checkout:** `{self.main}`\n- **Log:** production.log\n",
        )
        return production_doc.ProductionDocument(
            document, "proof", destination, self.main, self.root / "production.log", ZoneInfo("UTC"),
        )

    def write_live_config(self, tree: Tree) -> bytes:
        data = b'# Keep the comment.\r\nplan = "plans/fixture.md"\r\nresponsibilities = []\r\n'
        path = tree.checkout / ".unit.toml"
        with (self.main / ".git/info/exclude").open("a") as exclude:
            _ = exclude.write("/.unit.toml\n")
        _ = path.write_bytes(data)
        return data

    def staff_row(self, identity: str) -> staff.StaffRow:
        row = staff.snapshot().by_id(staff.StaffId(identity))
        assert row is not None, identity
        return row

    def check_kept(self, tree: Tree) -> None:
        assert tree.checkout.is_dir(), tree
        assert (tree.output / "payload").is_file(), tree
        assert tree.entry.is_dir(), tree
        assert tree.record_path.is_file(), tree
        assert git(tree.checkout, "symbolic-ref", "--short", "HEAD") == tree.record.branch
        assert (tree.checkout / "target").readlink() == tree.output
        for sentinel in self.sentinels:
            assert sentinel.read_bytes() == PAYLOAD, sentinel

    def check_removed(self, tree: Tree, report: str) -> None:
        for path in self.removal_paths(tree):
            assert not os.path.lexists(path), f"purge left {path}\n{report}"
        assert f"worktree {tree.checkout}" not in git(self.main, "worktree", "list", "--porcelain", "-z").split("\0")
        assert self.main.is_dir()
        for sentinel in self.sentinels:
            assert sentinel.read_bytes() == PAYLOAD, sentinel

    def pending(self, tree: Tree) -> Path:
        folder = worktree_records.state_folder().parent / "ends"
        matches = [path for path in folder.glob("*.json") if worktree_records.read_record(path).path == str(tree.checkout)]
        assert len(matches) == 1, (tree.checkout, matches)
        return matches[0]

    def commit(self, tree: Tree, name: str) -> str:
        canary(tree.checkout / name)
        _ = git(tree.checkout, "add", name)
        _ = git(tree.checkout, "commit", "-m", f"Add {name}")
        return git(tree.checkout, "rev-parse", "HEAD")

    def contain(self, *tips: str) -> str:
        _ = git(self.main, "merge", "--no-ff", "-m", "Integrate worktrees", *tips)
        return git(self.main, "rev-parse", "HEAD")

    def push(self, destination: str, tip: str, *, validated: bool = False) -> str:
        production = self.production(destination)
        output = io.StringIO()
        with ExitStack() as run:
            _ = run.enter_context(redirect_stdout(output))
            if validated:
                _ = run.enter_context(mock.patch.object(merge_checkpoint, "run_validation_push",
                                                        side_effect=self.validate_and_push))
                _ = run.enter_context(main_push_lock.main_push_lock(self.main))
                published = merge_checkpoint.push_validate(production, "Fixture format", False,
                                                            self.root / "validate.log", tested_tip=tip)
            else:
                published = merge_checkpoint.push_git(production, tip)
        assert published == tip, (published, tip, output.getvalue())
        assert git(origin(), "rev-parse", f"refs/heads/{destination}") == tip
        return output.getvalue()

    def validate_and_push(self, command: list[str], checkout: Path, _log: Path, _env: dict[str, str]) -> str:
        assert checkout == self.main, checkout
        assert "--quick" in command, command
        destination = command[command.index("--to") + 1]
        return git(checkout, "push", "origin", f"HEAD:refs/heads/{destination}")

    def request(self, tree: Tree, *, phase: str = "1", destination: str = "main") -> merge_checkpoint.MergeRequest:
        tip = git(tree.checkout, "rev-parse", "HEAD")
        _ = git(tree.checkout, "push", "origin", f"HEAD:refs/heads/{tree.record.branch}")
        production = self.production(destination).for_owner(self.staff_row(SHOWRUNNER))
        unit = merge_checkpoint.Unit("unit", self.root / "plan.md", tree.checkout, tree.record.branch,
                                     staff.StaffId(OWNER))
        return merge_checkpoint.MergeRequest(
            production=production, unit=unit, phase=phase, commit=tip, kind=merge_checkpoint.CodeCheckpoint(),
            push=merge_checkpoint.GitPush(), promotion=production_doc.NoPromotion(), merge_tests=(),
            flakes=frozenset(), flaky_tests=frozenset(), units=(), scratch=self.root / "logs",
            trailer=(), review_trial=merge_checkpoint.NoReviewTrial(), delivers="", cancel_prior=False,
            started="", regime="", holds=0, merge_defects=0, excluded="",
        )

    def nightly(self) -> str:
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def run_nightly(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if any(argument.endswith("/mac_test/mac_queue_run.py") for argument in command):
                assert "scripts.worktree.purge" in command[-1], command
                return subprocess.CompletedProcess(command, 0, "", "")
            return run(command, **options)

        output = io.StringIO()
        with ExitStack() as patches:
            _ = patches.enter_context(redirect_stdout(output))
            _ = patches.enter_context(mock.patch.object(sweep, "main", return_value=0))
            _ = patches.enter_context(mock.patch.object(subprocess, "run", side_effect=run_nightly))
            if sys.platform == "darwin":
                _ = patches.enter_context(mock.patch.object(process_table, "snapshot", return_value={}))
            cast(Callable[[], None], getattr(gate, "_sweep_nightly_build_folders"))()
        return output.getvalue()

    def retire(self, *, via: str, expected_status: int = 0, ci_policy: str | None = None) -> str:
        tree = self.tree
        location = {"machine": remote.local_machine(), "path": str(tree.checkout), "state": "present"}
        output = io.StringIO()
        stopped = False
        finish = purge.end_finished_worktrees

        def stop() -> None:
            nonlocal stopped
            stopped = True

        def stop_members(*_args: object) -> tuple[list[object], list[str]]:
            stop()
            return [], []

        def stop_workers(*_args: object) -> list[str]:
            stop()
            return []

        def finish_after_stop(event: purge.EndEvent, *,
                              policy: purge.PurgeMode | purge.PolicyUnavailable | None = None) -> purge.EndResults:
            if isinstance(event, purge.Retirement) and policy is purge.PurgeMode.REMOVE:
                assert stopped, "the retirement checked worktrees before stopping members"
            return finish(event, policy=policy)

        current = self.staff_row(OWNER).worktree
        assignment = self.staff_path("unit", worktree=location) if isinstance(current, staff.WorktreeUnfilled) else nullcontext()
        with assignment, ExitStack() as patches:
            _ = patches.enter_context(redirect_stdout(output))
            if sys.platform == "darwin":
                # sandbox-exec blocks ps. The fixture has no native worker processes.
                _ = patches.enter_context(mock.patch.object(process_table, "snapshot", return_value={}))
            _ = patches.enter_context(mock.patch.object(shutdown, "retirement_pane", return_value=herdr.NoPane("unit")))
            _ = patches.enter_context(mock.patch.object(shutdown, "retirement_stop_members", side_effect=stop_members))
            _ = patches.enter_context(mock.patch.object(stop_resume, "stop_unit_workers",
                                                        side_effect=stop_workers))
            _ = patches.enter_context(mock.patch.object(purge, "end_finished_worktrees", side_effect=finish_after_stop))
            _ = patches.enter_context(mock.patch.object(shutdown, "retirement_close_idle_shell"))
            _ = patches.enter_context(mock.patch.object(shutdown, "retirement_mac_claims", return_value=()))
            _ = patches.enter_context(mock.patch.object(copies, "remove_trees"))
            # The process boundary supplies the stopped members on both machines.
            record = staff.snapshot()
            row = self.staff_row(OWNER)
            production = self.production("main").for_owner(self.staff_row(SHOWRUNNER))
            if via == "remote":
                action = ("purge-retire" if hasattr(shutdown, "_remote_purge_retirement")
                          and purge.purge_policy() is purge.PurgeMode.REMOVE else "retire")
                payload = {"action": action, "identity": str(row.id), "merge_branch": "main", "zone": "UTC",
                           "rows": [member.to_json() for member in record.rows]}
                _ = patches.enter_context(mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))))
                status = shutdown.unit_local_command()
                result = cast(dict[str, object], json.loads(output.getvalue()))
                assert status == expected_status, result
                if not status and purge.purge_policy() is purge.PurgeMode.REMOVE:
                    assert result.get("retains_branch") is True, result
                    assert isinstance(self.staff_row(OWNER).worktree, staff.RemovedWorktree)
                return str(result["output"])
            if via == "local":
                unit = shutdown.RetiringUnit(production, "unit", tree.checkout, tree.record.branch, row)
                status = shutdown.retirement_retire(unit, settings=conf.read("production"), record=record)
            else:
                if tree.checkout.is_dir() and not (tree.checkout / ".unit.toml").exists():
                    _ = self.write_live_config(tree)
                status = self.wrap(production, row, ci_policy=ci_policy)
            assert status == expected_status, output.getvalue()
            if expected_status:
                assert type(self.staff_row(OWNER).worktree) is type(row.worktree)
        return output.getvalue()

    def wrap(self, production: production_doc.Production, row: staff.StaffRow, *,
             retire_unit: bool = True, ci_policy: str | None = None) -> int:
        production = replace(production, doc=self.main / "production.md", log=self.main / "production.log",
                             merge_checkout=self.main)
        status = "wrapped" if ci_policy is None else "running"
        lines = [
            f"> **Status: PRODUCTION — {status}.**",
            f"- **Repository:** `{self.main}`",
            f"- **{MERGE_CHECKOUT_FIELD}:** `{self.main}`",
        ]
        exclude = self.main / ".git/info/exclude"
        with exclude.open("a") as target:
            _ = target.write("/production.md\n/production.log\n")
        _ = production.doc.write_text("\n".join(lines) + "\n")
        _ = production.log.touch()
        assert row.id == OWNER
        with ExitStack() as patches:
            if ci_policy is not None:
                def change_policy(*_args: object) -> None:
                    write_removal_policy(ci_policy)

                _ = patches.enter_context(mock.patch.object(production_lifecycle, "ci_steps", change_policy))
                for name, result in {
                    "push_integration_tip": None, "promote_main": self.tip,
                    "release_edges": None, "command": "",
                }.items():
                    _ = patches.enter_context(mock.patch.object(production_lifecycle, name, return_value=result))
                if hasattr(production_lifecycle, "_promote_main_with_purge"):
                    _ = patches.enter_context(mock.patch.object(production_lifecycle, "_promote_main_with_purge",
                                                                return_value=self.tip))
            if not retire_unit:
                _ = patches.enter_context(mock.patch.object(production_lifecycle, "units", return_value=()))
            for name, result in {
                "merged_checkpoints": (),
                "require_document_receipt": None, "record_wrap_merge_branch": None, "retire_reservations": None,
                "prepare_document_rebind": None, "complete_document_rebind": production.owner, "tidy_state": None,
                "checkout_ready": production_lifecycle.PlanLanded(self.tip),
            }.items():
                _ = patches.enter_context(mock.patch.object(production_lifecycle, name, return_value=result))
            _ = patches.enter_context(mock.patch.object(staff, "declares_merge_checkout", return_value=True))
            return production_lifecycle.wrap(production, lines, True, production_lifecycle.VERDICT_MISSING,
                                             production_lifecycle.VERDICT_MISSING, ())


def expect_notice(message: tuple[str, ...], fixture: LifecycleFixture, tree: Tree, count: int,
                  *reasons: str) -> None:
    recipient = message[message.index("--to") + 1]
    producer = fixture.staff_row(PRODUCER)
    assert recipient == f"staff:{producer.id}", message
    text = message[message.index("--text") + 1]
    expect_candidate(text, tree, count)
    assert f"Machine {remote.local_machine()}." in text, text
    assert "Unit unit." in text, text
    assert f"Build output {tree.output}." in text, text
    assert "Publish the commits" in text, text
    for reason in reasons:
        assert reason in text, text


@contextmanager
def quiet_checkpoint() -> Generator[None]:
    """Keep unrelated test, promotion and review services out of the fixture."""
    with ExitStack() as patches:
        for name, result in {
            "tests": "fixture tests passed", "run_batch_tests": "fixture tests passed",
            "record_pushed_merges": None, "notify_published_style": None,
            "record_publication_changes": None, "finish_checkpoint": None, "into": None,
            "check_publication_sources": None,
        }.items():
            _ = patches.enter_context(mock.patch.object(merge_checkpoint, name, return_value=result))
        def no_gate_wait(*_arguments: object) -> nullcontext[None]:
            return nullcontext()

        _ = patches.enter_context(mock.patch.object(merge_checkpoint, "merge_gate_wait", side_effect=no_gate_wait))
        yield


def pending_pair(fixture: LifecycleFixture) -> str:
    worktrees.write_record(replace(fixture.tree.record, merge_branch="production"))
    tip = fixture.commit(fixture.tree, "checkpoint.txt")
    _ = fixture.push("production", tip)
    fixture.check_kept(fixture.tree)
    _ = fixture.pending(fixture.tree)
    return tip


def prove_retirement(fixture: LifecycleFixture, via: str, enabled: bool = True) -> None:
    extra = fixture.make_tree(f"{via}-extra")
    if enabled:
        for tree in (fixture.tree, extra):
            _ = git(tree.checkout, "push", "origin", f"HEAD:refs/heads/{tree.record.branch}")
    keep_checkout = not enabled and via != "wrap"
    with ExitStack() as patches:
        if keep_checkout:
            _ = patches.enter_context(mock.patch.object(shutdown, "retirement_remove", return_value=[]))
        result = fixture.retire(via=via)
    expect_report(result, fixture.tree, 0)
    expect_report(result, extra, 0)
    if enabled:
        for tree in (fixture.tree, extra):
            fixture.check_removed(tree, result)
            ref = f"refs/heads/{tree.record.branch}"
            assert git(fixture.main, "rev-parse", ref) == fixture.tip
            assert git(origin(), "rev-parse", ref) == fixture.tip
    else:
        if via != "wrap":
            fixture.check_kept(fixture.tree)
        fixture.check_kept(extra)


def prove_absent_retirement(fixture: LifecycleFixture) -> None:
    tree = fixture.tree
    tip = fixture.commit(tree, "unsaved.txt")
    ref = f"refs/heads/{tree.record.branch}"
    _ = git(tree.checkout, "push", "origin", f"HEAD:{ref}")
    shutil.rmtree(tree.checkout)
    _ = fixture.retire(via="local", expected_status=1)
    assert git(fixture.main, "rev-parse", ref) == tip
    assert git(origin(), "rev-parse", ref) == tip
    assert tree.output.is_dir() and tree.entry.is_dir()


def prove_leased_retirement(fixture: LifecycleFixture) -> None:
    tree = fixture.tree
    location = {"machine": remote.local_machine(), "path": str(tree.checkout), "state": "present"}
    lock = tree.output.with_name(f"{tree.output.name}.lock")
    lock.touch()
    with fixture.staff_path("unit", worktree=location):
        with process_using(lock, "lock"):
            report = fixture.retire(via="local", expected_status=1)
            expect_candidate(report, tree, 0)
            assert isinstance(fixture.staff_row(OWNER).worktree, staff.PresentWorktree)
            fixture.check_kept(tree)
        report = fixture.nightly()
        fixture.check_removed(tree, report)
        assert isinstance(fixture.staff_row(OWNER).worktree, staff.RemovedWorktree)
    assert git(fixture.main, "rev-parse", f"refs/heads/{tree.record.branch}") == fixture.tip


def prove_parked_wrap(fixture: LifecycleFixture, *, changed: bool) -> None:
    tree = fixture.tree
    owner = fixture.staff_row(OWNER)
    wanted = fixture.write_live_config(tree)
    live = tree.checkout / ".unit.toml"
    parked = unit_config.parked_path(owner.id)
    assert not parked.exists(), parked
    park = unit_config.park_retirement

    def park_then_edit(unit: staff.StaffId, worktree: Path, retired: unit_config.RetiredSession) -> None:
        park(unit, worktree, retired)
        with live.open("ab") as stream:
            _ = stream.write(b"# A later comment.\r\n")

    change = mock.patch.object(unit_config, "park_retirement", park_then_edit) if changed else nullcontext()
    with change:
        report = fixture.retire(via="wrap", expected_status=int(changed))
    assert parked.is_file()
    if changed:
        assert "untracked: .unit.toml" in report, report
        fixture.check_kept(tree)
        assert live.read_bytes() == wanted + b"# A later comment.\r\n"
    else:
        fixture.check_removed(tree, report)
    restored = fixture.root / "restored-config"
    _ = git(fixture.main, "worktree", "add", "--detach", str(restored), fixture.tip)
    unit_config.restore(owner.id, restored)
    assert (restored / ".unit.toml").read_bytes() == wanted
    assert git(fixture.main, "rev-parse", f"refs/heads/{tree.record.branch}") == fixture.tip


def prove_first_remote_park(fixture: LifecycleFixture) -> None:
    tree = fixture.tree
    owner = fixture.staff_row(OWNER)
    expected = fixture.write_live_config(tree)
    assert not unit_config.parked_path(owner.id).exists()
    report = fixture.retire(via="remote")
    fixture.check_removed(tree, report)
    held, = tree.checkout.parent.glob(f".removal-*/{tree.checkout.name}")
    assert (held / ".unit.toml").read_bytes() == expected
    restored = fixture.root / "first-remote-restored"
    _ = git(fixture.main, "worktree", "add", "--detach", str(restored), fixture.tip)
    unit_config.restore_with_purge(owner.id, restored)
    assert (restored / ".unit.toml").read_bytes() == expected


def staff_location(tree: Tree) -> dict[str, str]:
    return {"machine": remote.local_machine(), "path": str(tree.checkout), "state": "present"}


def prove_unavailable_policy(fixture: LifecycleFixture, via: str) -> None:
    tree = fixture.tree
    if via == "checkpoint":
        tip = fixture.contain(pending_pair(fixture))
    else:
        tip = fixture.tip
    _ = fixture.write_live_config(tree)
    ref = f"refs/heads/{tree.record.branch}"
    _ = git(tree.checkout, "push", "origin", f"HEAD:{ref}")
    write_removal_policy("unavailable")
    assert isinstance(purge.purge_policy(), purge.PolicyUnavailable)
    paths = fixture.keep_paths(tree)
    before = tuple(map(contents, paths))
    branch = git(fixture.main, "rev-parse", ref)
    legacy = "_wrap_legacy" if hasattr(production_lifecycle, "_wrap_legacy") else "retire_wrap_legacy"
    with fixture.staff_path("unit", worktree=staff_location(tree)):
        membership = staff.record_path().read_bytes()
        with (
            mock.patch.object(shutdown, "retirement_remove") as remove,
            mock.patch.object(production_lifecycle, legacy) as legacy_wrap,
            mock.patch.object(worktrees, "end_landed") as end_landed,
        ):
            if via == "checkpoint":
                origin_tip = git(origin(), "rev-parse", "refs/heads/main")
                try:
                    report = fixture.push("main", tip)
                except checkpoint_gate.Stop as error:
                    assert (error.step, error.state) == ("worktrees", "held"), error
                    assert "folders.purge_finished_worktrees='unavailable'" in error.detail, error
                else:
                    raise AssertionError(f"publication did not refuse the unavailable policy\n{report}")
                assert git(origin(), "rev-parse", "refs/heads/main") == origin_tip
            else:
                report = fixture.retire(via=via, expected_status=1)
                assert "Worktree removal policy unavailable" in report, report
            remove.assert_not_called()
            legacy_wrap.assert_not_called()
            end_landed.assert_not_called()
        assert staff.record_path().read_bytes() == membership
    assert tuple(map(contents, paths)) == before
    assert git(fixture.main, "rev-parse", ref) == branch == git(origin(), "rev-parse", ref)


def prove_live_director_wrap(fixture: LifecycleFixture) -> None:
    blocked = fixture.tree
    safe = fixture.make_tree("worktree", unit="other")
    _ = fixture.write_live_config(blocked)
    _ = fixture.write_live_config(safe)
    ref = f"refs/heads/{blocked.record.branch}"
    tip = git(blocked.checkout, "rev-parse", "HEAD")
    _ = git(blocked.checkout, "push", "origin", f"{tip}:{ref}")
    record = staff.record_path()
    data = cast(dict[str, list[dict[str, object]]], json.loads(record.read_text()))
    data["rows"].append({"id": OTHER_OWNER, "parent": SHOWRUNNER, "kind": "unit", "name": "other",
                         "unit_type": "direct", "worktree": staff_location(safe)})
    _ = record.write_text(json.dumps(data))
    live = fixture.staff_row(OWNER).current_session
    runner = fixture.staff_row(SHOWRUNNER)

    def evidence(session_id: str) -> session_records.LiveSessionProcess | session_records.SessionNotLive:
        return session_records.LiveSessionProcess(os.getpid()) if session_id == live else session_records.SessionNotLive()

    with (fixture.staff_path("unit", worktree=staff_location(blocked)),
          mock.patch.object(session_records, "session_liveness", evidence),
          mock.patch.object(production_lifecycle, "capture_release") as capture):
        report = fixture.retire(via="wrap", expected_status=1, ci_policy="true")
        capture.assert_not_called()
        assert "cannot prove that unit stopped" in report, report
        assert "**Status: PRODUCTION — running.**" in (fixture.main / "production.md").read_text()
        current = staff.authority_snapshot()
        assert current.by_id(runner.id) == runner, report
        blocked_owner = current.by_id(staff.StaffId(OWNER))
        safe_owner = current.by_id(staff.StaffId(OTHER_OWNER))
        assert blocked_owner is not None and isinstance(blocked_owner.worktree, staff.PresentWorktree), report
        assert safe_owner is not None and isinstance(safe_owner.worktree, staff.RemovedWorktree), report
        assert git(origin(), "rev-parse", ref) == tip
        fixture.check_kept(blocked)
        fixture.check_removed(safe, report)


def prove_retired_recovery(fixture: LifecycleFixture, *, remote_only: bool, interrupt: bool) -> None:
    tree = fixture.tree
    expected = fixture.write_live_config(tree)
    ref = f"refs/heads/{tree.record.branch}"
    _ = git(tree.checkout, "push", "origin", f"HEAD:{ref}")
    with fixture.staff_path("unit", worktree=staff_location(tree)):
        owner = fixture.staff_row(OWNER)
        if interrupt:
            publish = staff.set_worktree

            def fail_removed(identity: staff.StaffId, location: staff.PresentWorktree | staff.RemovedWorktree, *,
                             expected: staff.PresentWorktree | staff.RemovedWorktree | staff.WorktreeUnfilled) -> staff.StaffRow:
                if isinstance(location, staff.RemovedWorktree):
                    raise OSError("fixture interrupted staff publication")
                return publish(identity, location, expected=expected)

            with mock.patch.object(staff, "set_worktree", fail_removed):
                output = fixture.retire(via="local", expected_status=1)
            assert "fixture interrupted staff publication" in output, output
            assert isinstance(fixture.staff_row(OWNER).worktree, staff.PresentWorktree)
            fixture.check_removed(tree, output)
        output = fixture.retire(via="local")
        fixture.check_removed(tree, output)
        row = fixture.staff_row(OWNER)
        assert isinstance(row.worktree, staff.RemovedWorktree)
        assert row.id == owner.id and row.current_session == owner.current_session
        assert git(fixture.main, "rev-parse", ref) == fixture.tip
        assert git(origin(), "rev-parse", ref) == fixture.tip
        if remote_only:
            _ = git(fixture.main, "update-ref", "-d", ref)
        production = fixture.production("main").for_owner(fixture.staff_row(SHOWRUNNER))
        with mock.patch.object(shutdown, "retirement_production_of", return_value=production):
            recovery = shutdown.recovery_find_unit("proof", str(row.id), record=staff.snapshot())
        if hasattr(shutdown, "PurgeUnitRecovery"):
            assert isinstance(recovery, shutdown.PurgeUnitRecovery) and recovery.retains_branch, recovery
        else:
            assert isinstance(recovery, shutdown.RetiredUnitRecovery) and getattr(recovery, "retains_branch", False), recovery
        with mock.patch.object(shutdown, "recovery_has_transcript", return_value=True):
            assert shutdown.recovery_refusals(recovery) == []
        shutdown.recovery_make_worktree(recovery)
        unit_config.restore(row.id, tree.checkout)
        assert (tree.checkout / ".unit.toml").read_bytes() == expected
        assert git(tree.checkout, "rev-parse", "HEAD") == fixture.tip
        assert git(tree.checkout, "branch", "--show-current") == tree.record.branch


def prove_successor_preserves_hold(fixture: LifecycleFixture) -> None:
    tree = fixture.tree
    config = fixture.write_live_config(tree)
    with fixture.staff_path("unit", worktree=staff_location(tree)):
        report = fixture.retire(via="local")
        fixture.check_removed(tree, report)
        hold, = tree.checkout.parent.glob(f".removal-*/{tree.checkout.name}")
        saved = contents(hold)
        journal = purge_journal(tree)
        events = journal_lines(journal)
        retired = fixture.staff_row(OWNER)
        assert isinstance(retired.worktree, staff.RemovedWorktree), retired
        production = fixture.production("main").for_owner(fixture.staff_row(SHOWRUNNER))
        with mock.patch.object(shutdown, "retirement_production_of", return_value=production):
            recovery = shutdown.recovery_find_unit("proof", str(retired.id), record=staff.snapshot())
        assert isinstance(recovery, shutdown.RetiredUnitRecovery), recovery
        with (mock.patch.object(shutdown, "recovery_has_transcript", return_value=True),
              mock.patch.object(shutdown, "recovery_launch"),
              mock.patch.object(shutdown, "recovery_resumed_session_proven", return_value=True),
              mock.patch.object(worker, "restore", return_value=0)):
            status = shutdown.recovery_resume(recovery, staff.snapshot())
        assert status == 0
        successor = fixture.staff_row(OWNER)
        assert isinstance(successor.worktree, staff.PresentWorktree), successor
        updated = journal_lines(journal)
        assert len(updated) == len(events) + 1, "recovery did not record a successor in the predecessor journal"
        if hasattr(worktree_records, "checkout_record_with_generation"):
            record = worktree_records.checkout_record_with_generation(tree.checkout)
            assert isinstance(record, worktree_records.WorktreeGenerationRecord)
            generation = record.generation
            previous = staff.worktree_generation(retired.worktree)
            current = staff.worktree_generation(successor.worktree)
        else:
            record = worktrees.checkout_record(tree.checkout)
            assert record is not None
            generation = getattr(record, "generation", "")
            previous = getattr(retired.worktree, "generation", "")
            current = getattr(successor.worktree, "generation", "")
        assert generation and generation == current and generation != previous
        assert updated == (*events, ["successor", generation])
        assert contents(hold) == saved
        assert git(tree.checkout, "branch", "--show-current") == tree.record.branch
        assert (tree.checkout / ".unit.toml").read_bytes() == config


def prove_superseded_source(fixture: LifecycleFixture) -> None:
    tree = fixture.tree
    old = pending_pair(fixture)
    saved = fixture.pending(tree)
    assert old in saved.read_text()
    _ = git(tree.checkout, "reset", "--hard", fixture.tip)
    newer = fixture.commit(tree, "new-source.txt")
    assert old != newer
    _ = git(tree.checkout, "merge-base", "--is-ancestor", old, newer, status=1)
    published = fixture.contain(old, newer)
    _ = git(fixture.main, "push", "origin", f"{published}:refs/heads/main")
    source = purge.CheckpointSource(tree.checkout, tree.record.branch, newer, staff.StaffId(OWNER))
    event = purge.CheckpointPublication(fixture.main, purge.PublishedCheckpoint("main", published), (source,))
    result = purge.end_finished_worktrees(event)
    assert purge.removed_checkout(result.results.get(tree.checkout), tree.checkout), result
    fixture.check_removed(tree, str(result))
    assert not saved.exists()


def prove_shell_lookup_failure(fixture: LifecycleFixture) -> None:
    tree = fixture.tree
    source = fixture.commit(tree, "shell-checkpoint.txt")
    tip = fixture.contain(source)
    fake = fixture.root / "bin"
    fake.mkdir()
    gh = fake / "gh"
    _ = gh.write_text("#!/bin/sh\nprintf 'fixture CI lookup failed\\n' >&2\nexit 7\n")
    gh.chmod(0o700)
    script = Path(__file__).resolve().parents[1] / "validate_and_push/push_direct.sh"
    environment = {
        **os.environ, "PATH": f"{fake}:{os.environ['PATH']}", "PUSH_TARGET_BRANCH": "main",
        "WORKTREE_PURGE_IN_CALLER": "0", "WORKTREE_PURGE_PREVIOUS": fixture.tip,
        "WORKTREE_PURGE_SOURCES": json.dumps([[str(tree.checkout), tree.record.branch, source, OWNER]]),
    }
    result = subprocess.run(["bash", str(script)], cwd=fixture.main, env=environment, capture_output=True,
                            text=True, check=False, timeout=60)
    assert result.returncode == 7 and "fixture CI lookup failed" in result.stderr, result
    assert git(origin(), "rev-parse", "main") == tip
    assert source in fixture.pending(tree).read_text()
    fixture.check_kept(tree)
    report = fixture.nightly()
    fixture.check_removed(tree, report)


def prove_orig_head_grace(fixture: LifecycleFixture, messages: list[tuple[str, ...]]) -> None:
    tree = fixture.tree
    source = pending_pair(fixture)
    _ = git(tree.checkout, "update-ref", "ORIG_HEAD", source)
    report = fixture.nightly()
    expect_report(report, tree, 1)
    assert report.count(f"commit not on origin/main: {source}") == 1, report
    assert not messages, messages
    pending = fixture.pending(tree)
    saved = cast(dict[str, object], json.loads(pending.read_text()))
    saved["saved_at"] = time.time() - (conf.read("build_folders").whole("folders.unused_days") + 1) * 86400
    _ = pending.write_text(json.dumps(saved))
    expect_report(fixture.nightly(), tree, 1)
    assert len(messages) == 1, messages
    expect_notice(messages[0], fixture, tree, 1, f"commit not on origin/main: {source} (ORIG_HEAD)")
    fixture.check_kept(tree)


def prove_wrap_policy_after_ci(fixture: LifecycleFixture, switch: str) -> None:
    tree = fixture.tree
    config = fixture.write_live_config(tree)
    ref = f"refs/heads/{tree.record.branch}"
    _ = git(tree.checkout, "push", "origin", f"HEAD:{ref}")
    set_removal(switch != "true")
    with fixture.staff_path("unit", worktree=staff_location(tree)):
        before = staff.record_path().read_bytes()
        prepare = production_lifecycle.prepare_wrap_units
        with (mock.patch.object(production_lifecycle, "prepare_wrap_units", wraps=prepare) as prep,
              mock.patch.object(production_lifecycle, "capture_release")):
            report = fixture.retire(via="wrap", expected_status=int(switch == "unavailable"), ci_policy=switch)
        if switch == "unavailable":
            assert "Worktree removal policy unavailable" in report, report
            assert staff.record_path().read_bytes() == before
            fixture.check_kept(tree)
            prep.assert_not_called()
        else:
            assert isinstance(fixture.staff_row(OWNER).worktree, staff.RemovedWorktree)
            parked = unit_config.parked_path(staff.StaffId(OWNER))
            assert parked.is_file()
            if switch == "true":
                prep.assert_called_once()
                fixture.check_removed(tree, report)
                held, = tree.checkout.parent.glob(f".removal-*/{tree.checkout.name}")
                assert (held / ".unit.toml").read_bytes() == config
            else:
                prep.assert_called_once()
                assert not tree.checkout.exists()
                assert not tuple(tree.checkout.parent.glob(f".removal-*/{tree.checkout.name}"))
    expected = 1 if switch == "false" else 0
    _ = git(fixture.main, "show-ref", "--verify", "--quiet", ref, status=expected)
    _ = git(origin(), "show-ref", "--verify", "--quiet", ref, status=expected)


def prove_retirement_receipt(fixture: LifecycleFixture, variant: str) -> None:
    tree = fixture.tree
    _ = git(fixture.main, "worktree", "remove", "--force", str(tree.checkout))
    with fixture.staff_path("unit", worktree=staff_location(tree)):
        owner = fixture.staff_row(OWNER)
        removed = staff.RemovedWorktree(remote.local_machine(), tree.checkout, staff.ParkedBranch(tree.record.branch))
        row = staff.set_worktree(owner.id, removed, expected=owner.worktree)
        journal = purge.retirement_journal(row)
        if variant != "legacy":
            journal.parent.mkdir(parents=True, exist_ok=True)
            data = json.dumps({
                "state": "removed", "identity": str(row.id), "worktree": str(tree.checkout),
                "branch": tree.record.branch, "session": row.current_session,
                "checkout": str(fixture.main), "record": "0" * 64,
            })
            _ = journal.write_text("unreadable JSON" if variant == "unreadable" else data)
        before = staff.record_path().read_bytes()
        with mock.patch.object(worktrees, "remove_git_checkout") as legacy:
            report = fixture.retire(via="local", expected_status=int(variant != "legacy"))
        legacy.assert_not_called()
        assert staff.record_path().read_bytes() == before
        if variant == "legacy":
            assert "unchanged" in report and not journal.exists(), report
        else:
            assert journal.is_file(), report
        assert git(fixture.main, "rev-parse", f"refs/heads/{tree.record.branch}") == fixture.tip


def prove_config_proof(fixture: LifecycleFixture, variant: str) -> None:
    tree = fixture.tree
    owner = fixture.staff_row(OWNER)
    live = fixture.write_live_config(tree)
    retirement = unit_config.RetiredSession("2026-11-29", owner.current_session)
    parked = unit_config.parked_path(owner.id)
    if variant == "legacy":
        _ = unit_config.park(owner.id, tree.checkout, retirement)
        assert not parked.with_suffix(".source").exists()
    else:
        unit_config.park_retirement(owner.id, tree.checkout, retirement)

    if variant == "atime":
        raw = parked.with_suffix(".source")
        previous = raw.stat()
        os.utime(raw, ns=(1_000_000_000, previous.st_mtime_ns))
        before = raw.stat()
        assert unit_config.has_saved_source(owner.id, tree.checkout)
        after = raw.stat()
        assert after.st_atime_ns != before.st_atime_ns
        assert after.st_ctime_ns == before.st_ctime_ns
        assert raw.read_bytes() == live
        return

    if variant == "port":
        text = parked.read_text()
        _ = parked.write_text("port = 12345\n" + text)
    workers = mock.patch.object(process_table, "snapshot", return_value={}) if sys.platform == "darwin" else nullcontext()
    with fixture.staff_path("unit", worktree=staff_location(tree)), workers:
        reason = purge.UnitRetirement(owner.id, owner.current_session)
        if variant == "legacy":
            preview = purge.purge_finished_worktree(tree.record, reason, purge.PurgeMode.REPORT)
            assert preview == purge.WorktreeWouldPurge(tree.checkout, tree.output, tree.entry), preview
        fixture.expect_kept(purge.WorktreeNeedsReview, "untracked: .unit.toml", reason=reason, tree=tree)
        assert (tree.checkout / ".unit.toml").read_bytes() == live


def prove_busy_publication(fixture: LifecycleFixture) -> None:
    tree = fixture.tree
    source = pending_pair(fixture)
    tip = fixture.contain(source)
    pending = fixture.pending(tree)
    lock = pending.with_suffix(".lock.lock")
    lock.touch(exist_ok=True)
    receipts = pending.parent.parent / "publications"
    with process_using(lock, "lock"):
        report = fixture.push("main", tip)
        assert "another end check is in progress" in report, report
        fixture.check_kept(tree)
        receipt, = receipts.glob(f"{tip}-*.json")
        assert str(tree.checkout) in receipt.read_text() and source in receipt.read_text()
    report = fixture.nightly()
    fixture.check_removed(tree, report)
    assert not receipt.exists()


def prove_publication_order(fixture: LifecycleFixture, *, report: bool) -> None:
    tree = fixture.tree
    worktrees.write_record(replace(tree.record, merge_branch="production"))
    if report:
        set_removal(False)
    first = fixture.commit(tree, "first-source.txt")
    _ = fixture.push("production", first)
    pending = fixture.pending(tree)
    original = pending.read_bytes()
    newer = fixture.commit(tree, "latest-source.txt")
    _ = fixture.push("production", newer)
    if report:
        assert pending.read_bytes() == original
        assert not tuple(pending.parent.glob("*.lock"))
    else:
        saved = pending.read_bytes()
        assert saved != original and newer.encode() in saved
        source = purge.CheckpointSource(tree.checkout, tree.record.branch, first, staff.StaffId(OWNER))
        event = purge.CheckpointPublication(fixture.main, purge.PublishedCheckpoint("production", first), (source,))
        _ = purge.end_finished_worktrees(event)
        assert pending.read_bytes() == saved
    fixture.check_kept(tree)


def publish_source(fixture: LifecycleFixture, tree: Tree, tip: str, source: str, *,
                   destination: str = "production") -> purge.EndResults:
    evidence = purge.CheckpointSource(tree.checkout, tree.record.branch, source, staff.StaffId(OWNER))
    event = purge.CheckpointPublication(fixture.main, purge.PublishedCheckpoint(destination, tip), (evidence,))
    return purge.end_finished_worktrees(event)


def publication_end(path: Path) -> dict[str, object]:
    saved = cast(dict[str, object], json.loads(path.read_text()))
    return cast(dict[str, object], saved["end"])


def prove_bad_publication_row(fixture: LifecycleFixture) -> None:
    first = fixture.tree
    second = fixture.make_tree("other-publication")
    trees = (first, second)
    sources = tuple(purge.CheckpointSource(tree.checkout, tree.record.branch,
                                         fixture.commit(tree, f"{tree.checkout.name}.txt"), staff.StaffId(OWNER))
                    for tree in trees)
    tip = fixture.contain(*(source.commit for source in sources))
    event = purge.CheckpointPublication(fixture.main, purge.PublishedCheckpoint("production", tip), sources)
    _ = git(fixture.main, "push", "origin", f"{tip}:refs/heads/production")
    with mock.patch.object(purge, "_end_lock", side_effect=BlockingIOError("fixture defers all receipt rows")):
        _ = purge.end_finished_worktrees(event)
    folder = worktree_records.state_folder().parent
    receipt, = (folder / "publications").glob(f"{tip}-*.json")
    rows = cast(list[list[str]], json.loads(receipt.read_text()))
    damaged, intact = (next(tree for tree in trees if str(tree.checkout) == row[1]) for row in sorted(rows))
    valid = damaged.record_path.read_bytes()
    _ = damaged.record_path.write_text("{")
    before = receipt.read_bytes()
    report = fixture.nightly()
    assert receipt.read_bytes() == before
    assert publication_end(fixture.pending(intact))["tip"] == tip
    assert f"Worktree purge: {damaged.checkout} (branch unknown" in report and "Publication pending" in report, report
    _ = damaged.record_path.write_bytes(valid)
    _ = fixture.nightly()
    assert publication_end(fixture.pending(damaged))["tip"] == tip and not receipt.exists()


def prove_publication_ancestry(fixture: LifecycleFixture, case: str) -> None:
    tree = fixture.tree
    old_source = fixture.commit(tree, "old-source.txt")
    _ = git(tree.checkout, "reset", "--hard", fixture.tip)
    new_source = fixture.commit(tree, "new-source.txt")
    _ = git(tree.checkout, "merge", "--no-ff", "-m", "Join sources", old_source)
    common = git(tree.checkout, "rev-parse", "HEAD")
    saved = git(fixture.main, "commit-tree", "HEAD^{tree}", "-p", common, "-m", "Saved publication")
    if case == "incomparable":
        incoming = git(fixture.main, "commit-tree", "HEAD^{tree}", "-p", common, "-m", "Other publication")
    else:
        incoming = common
    _ = git(fixture.main, "push", "origin", f"{saved}:refs/heads/production")
    _ = publish_source(fixture, tree, saved, new_source)
    pending = fixture.pending(tree)
    if case == "missing-source":
        fields = cast(dict[str, object], json.loads(pending.read_text()))
        cast(dict[str, object], fields["end"])["source"] = ""
        _ = pending.write_text(json.dumps(fields) + "\n")
    before = pending.read_bytes()
    output = io.StringIO()
    with redirect_stdout(output):
        _ = publish_source(fixture, tree, incoming, old_source)
    assert pending.read_bytes() == before, (publication_end(pending), output.getvalue())
    receipts = tuple((pending.parent.parent / "publications").glob(f"{incoming}-*.json"))
    if case == "incomparable":
        assert len(receipts) == 1 and "publications are incomparable" in output.getvalue(), output.getvalue()
    else:
        assert not receipts, receipts
    fixture.check_kept(tree)


def prove_equal_tip_repairs_source(fixture: LifecycleFixture) -> None:
    tree = fixture.tree
    first = fixture.commit(tree, "first-source.txt")
    second = fixture.commit(tree, "second-source.txt")
    tip = fixture.contain(second)
    canary(tree.checkout / "unsaved.txt")
    _ = git(fixture.main, "push", "origin", f"{tip}:refs/heads/main", f"{tip}:refs/heads/production")
    _ = publish_source(fixture, tree, tip, first, destination="main")
    pending = fixture.pending(tree)
    fields = cast(dict[str, object], json.loads(pending.read_text()))
    cast(dict[str, object], fields["end"])["source"] = ""
    _ = pending.write_text(json.dumps(fields) + "\n")
    _ = publish_source(fixture, tree, tip, first, destination="main")
    assert publication_end(pending)["source"] == first
    repaired = pending.read_bytes()
    _ = publish_source(fixture, tree, tip, second)
    assert pending.read_bytes() == repaired and publication_end(pending)["destination"] == "main"
    fixture.check_kept(tree)


def prove_live_receipt_consumed_once(fixture: LifecycleFixture) -> None:
    tree = fixture.tree
    source = fixture.commit(tree, "checkpoint.txt")
    _ = git(fixture.main, "push", "origin", f"{source}:refs/heads/production")
    _ = publish_source(fixture, tree, source, source)
    pending = fixture.pending(tree)
    before = pending.read_bytes()
    assert not tuple((pending.parent.parent / "publications").glob("*.json"))
    with mock.patch.object(purge, "_replay_publication", wraps=getattr(purge, "_replay_publication")) as replay:
        _ = fixture.nightly()
    replay.assert_not_called()
    assert pending.read_bytes() == before


def prove_follow_order(fixture: LifecycleFixture, *, fails: bool) -> None:
    tree = fixture.tree
    tip = fixture.contain(pending_pair(fixture))
    production = fixture.production("main")
    paths = production_doc.EnrolledPaths(fixture.main, production.doc, production.log,
                                         fixture.root / "notes", fixture.main)
    order: list[str] = []
    set_removal(fails)

    def run(command: list[str], checkout: Path, _log: Path, _env: dict[str, str]) -> str:
        assert checkout == fixture.main, checkout
        if "--publish-only" in command:
            order.append("publish")
            _ = git(checkout, "push", "origin", f"{tip}:refs/heads/main")
            return f"{tip} pushed\n"
        assert "--follow-published" in command, command
        order.append("follow")
        if fails:
            fixture.check_removed(tree, "")
            raise checkpoint_gate.Stop("push", "failed", "fixture CI follow failed", "inspect CI")
        fixture.check_kept(tree)
        return ""

    def end_landed(repo: Path, branch: str) -> list[worktrees.Ended | worktrees.Kept]:
        assert (repo, branch) == (fixture.main, "main")
        order.append("legacy cleanup")
        return []

    with (
        mock.patch.object(production_doc, "resolve_production_paths", return_value=paths),
        mock.patch.object(merge_checkpoint, "validate_checkpoint_copy", return_value=tip),
        mock.patch.object(merge_checkpoint, "run_validation_push", side_effect=run),
        mock.patch.object(worktrees, "end_landed", side_effect=end_landed),
        main_push_lock.main_push_lock(fixture.main),
    ):
        try:
            published = merge_checkpoint.push_validate(production, "Fixture format", False,
                                                        fixture.root / "validate.log", tested_tip=tip)
        except checkpoint_gate.Stop as error:
            assert fails and error.detail == "fixture CI follow failed", error
        else:
            assert not fails and published == tip
    assert order == (["publish", "follow"] if fails else ["publish", "follow", "legacy cleanup"]), order
    assert git(origin(), "rev-parse", "main") == tip


def prove_deleted_destination(fixture: LifecycleFixture) -> None:
    tree = fixture.tree
    tip = fixture.contain(pending_pair(fixture))
    _ = git(origin(), "update-ref", "-d", "refs/heads/production")
    report = fixture.push("main", tip)
    fixture.check_removed(tree, report)


def prove_source_after_reset(fixture: LifecycleFixture, messages: list[tuple[str, ...]]) -> None:
    tree = fixture.tree
    source = pending_pair(fixture)
    tip = fixture.contain(source)
    _ = git(fixture.main, "push", "origin", f"{tip}:refs/heads/main")
    _ = git(tree.checkout, "reset", "--hard", fixture.tip)
    report = fixture.nightly()
    expect_report(report, tree, 0)
    assert "the branch no longer contains the recorded source commit" in report, report
    fixture.check_kept(tree)
    assert len(messages) == 1, messages
    expect_notice(messages[0], fixture, tree, 0, "the branch no longer contains the recorded source commit")


def prove_notice_delay_after_main_landing(fixture: LifecycleFixture, messages: list[tuple[str, ...]]) -> None:
    tree = fixture.tree
    source = pending_pair(fixture)
    _ = git(fixture.main, "commit", "--allow-empty", "-m", "Landed only on main")
    landed = git(fixture.main, "rev-parse", "HEAD")
    _ = git(fixture.main, "push", "origin", f"{landed}:refs/heads/main")
    _ = git(tree.checkout, "switch", "--detach", landed)
    _ = git(tree.checkout, "switch", tree.record.branch)
    _ = git(origin(), "merge-base", "--is-ancestor", landed, "refs/heads/production", status=1)
    report = fixture.nightly()
    expect_report(report, tree, 1)
    assert f"commit not on origin/main: {source}" in report, report
    assert f"commit not on origin/main: {landed}" not in report, report
    assert not messages, messages
    fixture.check_kept(tree)


def prove_dirty_unpublished(fixture: LifecycleFixture, messages: list[tuple[str, ...]]) -> None:
    tree = fixture.tree
    first = pending_pair(fixture)
    newest = fixture.commit(tree, "outside-destination.txt")
    canary(tree.checkout / "untracked.txt")
    output = fixture.nightly()
    expect_report(output, tree, 2)
    assert len(messages) == 1, messages
    expect_notice(messages[0], fixture, tree, 2, f"commit not on origin/main: {first}",
                  f"commit not on origin/main: {newest}", "untracked: untracked.txt")
    fixture.check_kept(tree)


def prove_notice_retry(fixture: LifecycleFixture) -> None:
    tree = fixture.tree
    tip = fixture.contain(pending_pair(fixture))
    canary(tree.checkout / "untracked.txt")
    attempts: list[str] = []
    receipt = fixture.root / "notice-receipt"
    delivered = fixture.root / "notice-delivered"
    sender = """
from pathlib import Path
import sys

attempt, receipt, delivered, key = sys.argv[1:]
if attempt == "1":
    print("fixture send failed", file=sys.stderr)
    raise SystemExit(3)
saved = Path(receipt)
if saved.exists():
    assert saved.read_text() == key
else:
    Path(delivered).write_text(key)
    saved.write_text(key)
"""

    def send(*args: str) -> list[str]:
        assert "--once-per-key" in args, args
        key = args[args.index("--key") + 1]
        attempts.append(key)
        return [sys.executable, "-B", "-c", sender, str(len(attempts)), str(receipt), str(delivered), key]

    with mock.patch.object(session_send, "send_argv", send):
        failed = fixture.push("main", tip)
        assert "fixture send failed" in failed and not receipt.exists(), failed
        _ = fixture.nightly()
        assert receipt.read_text() == attempts[0] and len(attempts) == 2, attempts
        before = delivered.stat()
        _ = fixture.nightly()
        assert delivered.stat() == before
    assert len(set(attempts)) == 1, attempts
    fixture.check_kept(tree)


def prove_publication_retry(fixture: LifecycleFixture, *, shell: bool) -> None:
    pending_tree = fixture.tree
    pending_tip = pending_pair(fixture)
    live = fixture.make_tree("live-unit")
    live_tip = fixture.commit(live, "live.txt")
    tip = fixture.contain(pending_tip, live_tip)
    if shell:
        script = Path(__file__).resolve().parents[1] / "validate_and_push/push_direct.sh"
        env = {**os.environ, "PUSH_TARGET_BRANCH": "main", "WORKTREE_PURGE_IN_CALLER": "0"}
        result = subprocess.run(["bash", str(script), "--publish-only", tip], cwd=fixture.main, env=env,
                                capture_output=True, text=True, check=False, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines()[-1] == f"{tip} pushed", result.stdout
        report = result.stderr
    else:
        _ = git(fixture.main, "push", "origin", f"{tip}:refs/heads/main")
        copy = fixture.root / "fast-track-copy"
        _ = git(fixture.root, "clone", "--no-local", str(origin()), str(copy))
        canary(live.checkout / "live.txt")
        _ = (live.checkout / "live.txt").write_text("fast track change\n")
        patch = git(live.checkout, "diff", "--binary", "--", "live.txt").encode() + b"\n"
        selected = fast_track.SelectedPatch(patch, live_tip, "", "", "")
        output = io.StringIO()
        with (
            redirect_stdout(output),
            mock.patch.object(copies, "source_owner", return_value="proof"),
            mock.patch.object(copies, "standing", return_value=nullcontext(copy)),
            mock.patch.object(fast_track, "reconcile"),
            mock.patch.object(fast_track, "fast_check"),
            mock.patch.object(fast_track, "prepare_attempt"),
        ):
            tip = fast_track.push_patch(fast_track.GitRunner(), fixture.main, "proof", "unit", "Fixture",
                                       ["live.txt"], selected, fast_track.FastTrackLimits(30, 1, 10, 1, ()),
                                       conf.read("fast_track"))
        report = output.getvalue()
    assert git(origin(), "rev-parse", "main") == tip
    fixture.check_removed(pending_tree, report)
    fixture.check_kept(live)


def prove_duplicate_publication(fixture: LifecycleFixture) -> None:
    tip = fixture.contain(pending_pair(fixture))
    _ = git(fixture.main, "push", "origin", f"{tip}:refs/heads/main")
    production = fixture.production("main").for_owner(fixture.staff_row(SHOWRUNNER))
    row = fixture.staff_row(OWNER)
    first = io.StringIO()
    second = io.StringIO()
    with redirect_stdout(first):
        assert fixture.wrap(production, row, retire_unit=False) == 0, first.getvalue()
    fixture.check_removed(fixture.tree, first.getvalue())
    expect_report(first.getvalue(), fixture.tree, 0)
    with redirect_stdout(second):
        assert fixture.wrap(production, row, retire_unit=False) == 0, second.getvalue()
    assert f"Worktree purge: {fixture.tree.checkout} " not in second.getvalue(), second.getvalue()
    fixture.check_removed(fixture.tree, second.getvalue())
    assert git(origin(), "rev-parse", "main") == tip


def reject_publication(fixture: LifecycleFixture) -> None:
    tip = pending_pair(fixture)
    main = fixture.contain(tip)
    hook = origin() / "hooks/pre-receive"
    hook.parent.mkdir()
    _ = hook.write_text("#!/bin/sh\nprintf 'fixture rejects publication\\n' >&2\nexit 1\n")
    hook.chmod(0o700)
    _ = git(origin(), "config", "core.hooksPath", str(hook.parent))
    with redirect_stdout(io.StringIO()):
        try:
            _ = merge_checkpoint.push_git(fixture.production("main"), main)
        except checkpoint_gate.Stop as error:
            assert "fixture rejects publication" in error.detail, error
        else:
            raise AssertionError("the fixture origin accepted the rejected push")
    assert git(origin(), "rev-parse", "refs/heads/main") == fixture.tip
    fixture.check_kept(fixture.tree)


def prove_resumed_checkpoint(fixture: LifecycleFixture, *, batch: bool) -> None:
    tree = fixture.tree
    _ = fixture.commit(tree, "resumed.txt")
    request = fixture.request(tree)
    tip = fixture.contain(request.commit)
    _ = git(fixture.main, "push", "origin", f"{tip}:refs/heads/main")
    record = merge_checkpoint.BatchResumeRecord(fixture.root / "batch.tsv", (request,), ())
    if batch:
        record.store_merge_state(merge_checkpoint.NO_BATCH_MERGE)
    output = io.StringIO()

    def run() -> int:
        return merge_checkpoint.run_recorded_batch(record) if batch else merge_checkpoint.run(request)

    def interrupt() -> None:
        raise InterruptedError("fixture interruption after publication")

    with quiet_checkpoint(), redirect_stdout(output), mock.patch.object(
        merge_checkpoint, "publish_checkpoint", side_effect=AssertionError("resume published a second time"),
    ), mock.patch.object(
        merge_checkpoint, "push_git", side_effect=AssertionError("resume pushed a second time"),
    ):
        with at_final_check(interrupt, after_journal=True):
            assert run() == 0, output.getvalue()
        expect_report(output.getvalue(), tree, 0)
        assert "fixture interruption after publication" in output.getvalue(), output.getvalue()
        fixture.check_kept(tree)
        _ = output.seek(0)
        _ = output.truncate()
        assert run() == 0, output.getvalue()
        expect_report(output.getvalue(), tree, 0)
        _ = output.seek(0)
        _ = output.truncate()
        assert run() == 0, output.getvalue()
        assert f"Worktree purge: {tree.checkout} " not in output.getvalue(), output.getvalue()
    assert git(origin(), "rev-parse", "refs/heads/main") == tip
    fixture.check_removed(tree, output.getvalue())


def prove_retested_checkpoint(fixture: LifecycleFixture) -> None:
    tree = fixture.tree
    _ = fixture.commit(tree, "checkpoint.txt")
    request = fixture.request(tree, destination="production")
    checkout = fixture.main
    _ = git(checkout, "switch", "-c", "production")
    pushed = fixture.contain(request.commit)
    _ = git(checkout, "push", "origin", f"{pushed}:refs/heads/production")
    _ = git(checkout, "switch", "main")
    canary(checkout / "main-update.txt")
    _ = git(checkout, "add", "main-update.txt")
    _ = git(checkout, "commit", "-m", "Advance main before promotion resumes")
    main_tip = git(checkout, "rev-parse", "HEAD")
    _ = git(checkout, "push", "origin", "main")
    _ = git(checkout, "switch", "production")
    output = io.StringIO()
    cleanup_reports: list[str] = []
    tested: list[str] = []
    end_landed = worktrees.end_landed

    def record_test(production: production_doc.ProductionDocument, paths: tuple[str, ...],
                    *_arguments: object, **_options: object) -> str:
        assert paths == ("main-update.txt",), paths
        tested.append(git(production.checkout, "rev-parse", "HEAD"))
        return "fixture tests passed"

    def record_end_landed(repository: Path, branch: str) -> list[worktrees.Ended | worktrees.Kept]:
        cleanup_reports.append(output.getvalue())
        return end_landed(repository, branch)

    with (quiet_checkpoint(), redirect_stdout(output),
          mock.patch.object(merge_checkpoint, "checkpoint_tests", record_test),
          mock.patch.object(worktrees, "end_landed", record_end_landed)):
        assert merge_checkpoint.run(request) == 0, output.getvalue()
    published = git(origin(), "rev-parse", "refs/heads/production")
    assert published != pushed
    assert git(checkout, "merge-base", "--is-ancestor", main_tip, published) == ""
    assert tested == [published], tested
    resumed = f"push: ok — production already pushed at {published}"
    report = output.getvalue()
    assert resumed in report, report
    assert len(cleanup_reports) == 2, report
    assert f"push: ok — production pushed at {published}" in cleanup_reports[0], report
    assert resumed not in cleanup_reports[0] and resumed in cleanup_reports[1], report


def prove_batch(fixture: LifecycleFixture) -> None:
    first, second = fixture.tree, fixture.make_tree("batch-second")
    requests: list[merge_checkpoint.MergeRequest] = []
    for index, tree in enumerate((first, second), 1):
        _ = fixture.commit(tree, f"batch-{index}.txt")
        requests.append(fixture.request(tree, phase=str(index)))
    rows = tuple(requests)
    record = merge_checkpoint.BatchResumeRecord(fixture.root / "batch.tsv", rows, ())
    record.store_merge_state(merge_checkpoint.NO_BATCH_MERGE)
    output = io.StringIO()
    with quiet_checkpoint(), redirect_stdout(output):
        result = merge_checkpoint.run_recorded_batch(record)
    assert result == 0, output.getvalue()
    for tree, request in zip((first, second), rows, strict=True):
        _ = git(origin(), "merge-base", "--is-ancestor", request.commit, "main")
        expect_report(output.getvalue(), tree, 0)
        fixture.check_removed(tree, output.getvalue())


def prove_legacy(fixture: LifecycleFixture) -> None:
    tree = fixture.tree
    blank = fixture.make_tree("legacy-blank")
    unclear = fixture.make_tree("legacy-unclear", start=fixture.base)
    for candidate, changed in (
        (tree, replace(tree.record, merge_branch="old-production")),
        (blank, replace(blank.record, owner="")),
        (unclear, replace(unclear.record, owner="", merge_branch="old-production")),
    ):
        worktrees.write_record(changed)
    rows: list[merge_checkpoint.MergeRequest] = []
    for index, candidate in enumerate((tree, blank), 1):
        _ = fixture.commit(candidate, f"legacy-{index}.txt")
        rows.append(fixture.request(candidate, phase=str(index)))
    requests = tuple(rows)
    record = merge_checkpoint.BatchResumeRecord(fixture.root / "legacy.tsv", requests, ())
    record.store_merge_state(merge_checkpoint.NO_BATCH_MERGE)
    output = io.StringIO()
    with quiet_checkpoint(), redirect_stdout(output):
        status = merge_checkpoint.run_recorded_batch(record)
    assert status == 0, output.getvalue()
    for candidate in (tree, blank):
        expect_report(output.getvalue(), candidate, 0)
        fixture.check_removed(candidate, output.getvalue())
    fixture.check_kept(unclear)


def prove_held_output(fixture: LifecycleFixture) -> None:
    tree = fixture.tree
    tip = fixture.contain(pending_pair(fixture))
    with process_using(tree.claim, "lock"):
        result = fixture.push("main", tip)
        expect_report(result, tree, 0)
        fixture.check_kept(tree)
        _ = fixture.nightly()
        fixture.check_kept(tree)
    output = fixture.nightly()
    expect_report(output, tree, 0)
    fixture.check_removed(tree, output)


def prove_missing_owner(fixture: LifecycleFixture) -> None:
    tree = fixture.tree
    tip = fixture.contain(pending_pair(fixture))
    location = {"machine": "unavailable-proof-host", "path": str(tree.checkout), "state": "present"}
    with fixture.staff_path("unit", worktree=location):
        _ = fixture.push("main", tip)
        fixture.check_kept(tree)
        _ = fixture.nightly()
        fixture.check_kept(tree)
    output = fixture.nightly()
    expect_report(output, tree, 0)
    fixture.check_removed(tree, output)


def prove_unsafe(fixture: LifecycleFixture, messages: list[tuple[str, ...]], *, save: bool = False) -> None:
    tree = fixture.tree
    tip = fixture.contain(pending_pair(fixture))
    canary(tree.checkout / "tracked.txt")
    _ = git(tree.checkout, "add", "tracked.txt")
    _ = (tree.checkout / "tracked.txt").write_text("unstaged change\n")
    canary(tree.checkout / "loose.txt")
    output = fixture.push("main", tip)
    expect_report(output, tree, 0)
    assert len(messages) == 1, messages
    expect_notice(messages[0], fixture, tree, 0, "staged: tracked.txt", "unstaged: tracked.txt", "untracked: loose.txt")
    fixture.check_kept(tree)
    _ = fixture.nightly()
    assert len(messages) == 1, messages
    if save:
        _ = git(tree.checkout, "add", "tracked.txt", "loose.txt")
        _ = git(tree.checkout, "commit", "-m", "Save the work")
        saved = git(tree.checkout, "rev-parse", "HEAD")
        main = fixture.contain(saved)
        _ = git(fixture.main, "push", "origin", f"{main}:refs/heads/main")
        _ = git(origin(), "merge-base", "--is-ancestor", saved, "refs/heads/main")
        assert git(tree.checkout, "status", "--porcelain", "--untracked-files=all") == ""
        output = fixture.nightly()
        expect_report(output, tree, 0)
        fixture.check_removed(tree, output)
        assert len(messages) == 1, messages


def prove_neighbors(fixture: LifecycleFixture, messages: list[tuple[str, ...]]) -> None:
    blocked, clean = fixture.tree, fixture.make_tree("neighbor-clean")
    for tree in (blocked, clean):
        worktrees.write_record(replace(tree.record, merge_branch="production"))
    tip = fixture.contain(fixture.commit(blocked, "blocked.txt"), fixture.commit(clean, "clean.txt"))
    _ = fixture.push("production", tip)
    canary(blocked.checkout / "untracked.txt")
    result = fixture.push("main", tip)
    expect_report(result, blocked, 0)
    expect_report(result, clean, 0)
    fixture.check_kept(blocked)
    fixture.check_removed(clean, result)
    assert len(messages) == 1, messages
    expect_notice(messages[0], fixture, blocked, 0, "untracked: untracked.txt")


def prove_overdue(fixture: LifecycleFixture, messages: list[tuple[str, ...]]) -> None:
    tree = fixture.tree
    tip = pending_pair(fixture)
    expect_report(fixture.nightly(), tree, 1)
    fixture.check_kept(tree)
    assert not messages, messages
    pending = fixture.pending(tree)
    record = cast(dict[str, object], json.loads(pending.read_text()))
    days = conf.read("build_folders").whole("folders.unused_days")
    record["saved_at"] = time.time() - (days + 1) * 86400
    _ = pending.write_text(json.dumps(record) + "\n")
    expect_report(fixture.nightly(), tree, 1)
    fixture.check_kept(tree)
    assert len(messages) == 1, messages
    expect_notice(messages[0], fixture, tree, 1, f"commit not on origin/main: {tip}")
    _ = fixture.nightly()
    assert len(messages) == 1, messages


def prove_orphan_locks(fixture: LifecycleFixture) -> None:
    root = build_folders.build_root()
    unit = fixture.tree.output.parent
    free, held = (unit / name for name in ("nightly-free", "nightly-held"))
    for path in (free, held):
        with build_folders.build_folder_claim_lock(path, root, exclusive=True):
            pass
    lock_dir = fixture.tree.claim.parent
    free_lock, held_lock = (lock_dir / f"{path.name}.lock" for path in (free, held))
    assert free_lock.is_file() and held_lock.is_file()
    with process_using(held_lock, "lock"):
        _ = fixture.nightly()
        assert not free_lock.exists()
        assert held_lock.is_file()
        fixture.check_kept(fixture.tree)
    _ = fixture.nightly()
    assert not held_lock.exists()


def prove_report(fixture: LifecycleFixture, *, nightly: bool) -> None:
    dirty = fixture.make_tree("report-dirty")
    for candidate in (fixture.tree, dirty):
        worktrees.write_record(replace(candidate.record, merge_branch="production"))
    clean = fixture.commit(fixture.tree, "clean.txt")
    _ = fixture.commit(dirty, "local-1")
    unmerged = fixture.commit(dirty, "local-2")
    combined = fixture.contain(clean, unmerged)
    canary(dirty.checkout / "tracked.txt")
    canary(dirty.checkout / "untracked.txt")
    paths = (dirty.checkout, dirty.output, fixture.tree.checkout, fixture.tree.output)
    before = tuple(map(contents, paths))
    requests = tuple(fixture.request(tree, destination="production") for tree in (fixture.tree, dirty))
    with merge_checkpoint.checkpoint_sources(requests):
        output = fixture.push("production", combined)
    assert tuple(map(contents, paths)) == before
    expect_report(output, fixture.tree, 1)
    expect_report(output, dirty, 2)
    _ = fixture.pending(fixture.tree)
    _ = fixture.pending(dirty)
    _ = git(fixture.main, "reset", "--hard", clean)
    if nightly:
        _ = git(fixture.main, "push", "origin", f"{clean}:refs/heads/main")
        output = fixture.nightly()
    else:
        output = fixture.push("main", clean)
    assert tuple(map(contents, paths)) == before
    expect_report(output, fixture.tree, 0)
    expect_report(output, dirty, 2)
    assert "unstaged: tracked.txt" in output, output
    assert "untracked: untracked.txt" in output, output


def prove_nightly_sweeps_without_report(fixture: LifecycleFixture, *, missing_module: bool) -> None:
    mac_home = fixture.root / "nightly-mac"
    launcher = mac_home / ".claude/scripts/lib/py"
    launcher.parent.mkdir(parents=True)
    _ = launcher.write_text(r"""#!/bin/sh
case "$*" in
  "-m scripts.worktree.purge") printf "report\n" >> "$HOME/calls"; exit 1 ;;
  *"/scripts/lint/sweep.py --unused-folders" | "scripts/lint/sweep.py --unused-folders")
    printf "sweep\n" >> "$HOME/calls" ;;
  *) exit 2 ;;
esac
""")
    launcher.chmod(0o700)
    local_sweeps: list[list[str]] = []
    run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
    import_module = cast(Callable[..., ModuleType], builtins.__import__)
    report_error = "No module named 'scripts.worktree.purge'" if missing_module else "fixture report failed"

    def load_module(name: str, *arguments: object, **options: object) -> ModuleType:
        if missing_module and name == "scripts.worktree" and len(arguments) >= 3 and arguments[2] == ("purge",):
            raise ModuleNotFoundError(report_error)
        return import_module(name, *arguments, **options)

    def fail_report(event: purge.Nightly) -> purge.EndResults:
        assert isinstance(event, purge.Nightly), event
        raise OSError(report_error)

    def local_sweep(arguments: list[str]) -> int:
        local_sweeps.append(arguments)
        return 0

    notice = [sys.executable, "-B", "-c", "pass"]

    def run_queued_sweep(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        if any(argument.endswith("/mac_test/mac_queue_run.py") for argument in command):
            return run(["/bin/sh", "-c", command[-1]], env={**os.environ, "HOME": str(mac_home)},
                       timeout=10, **options)
        assert command == notice, command
        return run(command, **options)

    def notice_command(*_arguments: str) -> list[str]:
        return notice

    output = io.StringIO()
    with (redirect_stdout(output), mock.patch.object(builtins, "__import__", load_module),
          mock.patch.object(purge, "end_finished_worktrees", fail_report),
          mock.patch.object(sweep, "main", local_sweep),
          mock.patch.object(subprocess, "run", run_queued_sweep),
          mock.patch.object(session_send, "send_argv", notice_command)):
        try:
            cast(Callable[[], None], getattr(gate, "_sweep_nightly_build_folders"))()
        except ModuleNotFoundError as error:
            raise AssertionError(f"Nightly stopped before the sweeps: {error}") from error
    mac_calls = (mac_home / "calls").read_text().splitlines()
    assert (local_sweeps, mac_calls) == ([["--unused-folders"]], ["report", "sweep"]), output.getvalue()
    assert f"Nightly worktree report on natedev failed: {report_error}" in output.getvalue(), output.getvalue()


def prove_case(case: str) -> None:
    os.environ.update(
        GIT_CONFIG_GLOBAL=str(Path.home() / "git-config"), GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="file",
    )
    fixture = LifecycleFixture(case)
    set_removal(not case.startswith("report"))
    _ = conf.path("producer_map").write_text(f"{OWNER}={PRODUCER}\n")
    producer_folder = fixture.root / "producer"
    producer_folder.mkdir()
    location = {"machine": remote.local_machine(), "path": str(producer_folder), "state": "present"}
    with fixture.staff_path("proof", kind="producer", worktree=location), record_messages() as messages:
        run_case(fixture, case, messages)


def run_case(fixture: LifecycleFixture, case: str, messages: list[tuple[str, ...]]) -> None:
    match case:
        case "report" | "report-nightly":
            prove_report(fixture, nightly=case == "report-nightly")
        case "report-nightly-missing-module" | "report-nightly-failure":
            prove_nightly_sweeps_without_report(fixture, missing_module=case == "report-nightly-missing-module")
        case "pending" | "validated":
            tip = pending_pair(fixture)
            _ = git(origin(), "merge-base", "--is-ancestor", tip, "main", status=1)
            assert not messages, messages
            main = fixture.contain(tip)
            output = fixture.push("main", main, validated=case == "validated")
            fixture.check_removed(fixture.tree, output)
            expect_report(output, fixture.tree, 0)
        case "absent-retirement":
            prove_absent_retirement(fixture)
            return
        case "leased-retirement":
            prove_leased_retirement(fixture)
        case "ci-enabled" | "ci-legacy" | "ci-unavailable":
            switch = {"ci-enabled": "true", "ci-legacy": "false", "ci-unavailable": "unavailable"}
            prove_wrap_policy_after_ci(fixture, switch[case])
        case "legacy-retired" | "unreadable-retired" | "contradictory-retired":
            prove_retirement_receipt(fixture, case.removesuffix("-retired"))
        case "config-atime" | "config-port" | "config-legacy":
            prove_config_proof(fixture, case.removeprefix("config-"))
        case "busy-publication":
            prove_busy_publication(fixture)
        case "delayed-publication" | "report-publications":
            prove_publication_order(fixture, report=case == "report-publications")
        case "bad-publication-row":
            prove_bad_publication_row(fixture)
        case "incomparable" | "missing-source" | "stale-divergent":
            prove_publication_ancestry(fixture, case)
        case "equal-publication":
            prove_equal_tip_repairs_source(fixture)
            assert len(messages) == 1, messages
            expect_notice(messages[0], fixture, fixture.tree, 0, "untracked: unsaved.txt")
            return
        case "live-receipt":
            prove_live_receipt_consumed_once(fixture)
        case "first-remote":
            prove_first_remote_park(fixture)
        case "unavailable-local" | "unavailable-wrap" | "unavailable-checkpoint":
            prove_unavailable_policy(fixture, case.removeprefix("unavailable-"))
        case "live-director":
            prove_live_director_wrap(fixture)
        case "recover-local" | "recover-remote" | "recover-interrupted":
            prove_retired_recovery(fixture, remote_only=case == "recover-remote", interrupt=case == "recover-interrupted")
        case "recover-successor":
            prove_successor_preserves_hold(fixture)
        case "superseded-source":
            prove_superseded_source(fixture)
        case "failed-shell-lookup":
            prove_shell_lookup_failure(fixture)
        case "orig-head-grace":
            prove_orig_head_grace(fixture, messages)
            return
        case "parked-wrap" | "changed-parked-wrap":
            prove_parked_wrap(fixture, changed=case == "changed-parked-wrap")
            return
        case "failed-follow" | "legacy-follow":
            prove_follow_order(fixture, fails=case == "failed-follow")
        case "deleted-destination":
            prove_deleted_destination(fixture)
        case "source-reset":
            prove_source_after_reset(fixture, messages)
            return
        case "notice-delay-after-main":
            prove_notice_delay_after_main_landing(fixture, messages)
        case "dirty-unpublished":
            prove_dirty_unpublished(fixture, messages)
            return
        case "notice-retry":
            prove_notice_retry(fixture)
        case "fast-track" | "shell-publication":
            prove_publication_retry(fixture, shell=case == "shell-publication")
        case "duplicate-publication":
            prove_duplicate_publication(fixture)
        case "failed-push":
            reject_publication(fixture)
        case "resumed" | "resumed-batch":
            prove_resumed_checkpoint(fixture, batch=case == "resumed-batch")
        case "report-retested-resume":
            prove_retested_checkpoint(fixture)
        case "batch":
            prove_batch(fixture)
        case "legacy":
            prove_legacy(fixture)
        case "local" | "remote" | "wrap":
            prove_retirement(fixture, case)
        case "report-local" | "report-remote" | "report-wrap":
            prove_retirement(fixture, case.removeprefix("report-"), enabled=False)
        case "held":
            prove_held_output(fixture)
        case "owner-unavailable":
            prove_missing_owner(fixture)
        case "unsafe" | "saved":
            prove_unsafe(fixture, messages, save=case == "saved")
            return
        case "neighbors":
            prove_neighbors(fixture, messages)
            return
        case "overdue":
            prove_overdue(fixture, messages)
            return
        case "orphan":
            prove_orphan_locks(fixture)
        case _:
            raise AssertionError(case)
    assert not messages, messages


@unittest.skipUnless(sys.platform in ("linux", "darwin"), "requires bubblewrap on Linux or sandbox-exec on macOS")
@final
class PurgeLifecycleSandboxTests(unittest.TestCase):
    sandbox: ClassVar[RemovalSandbox]
    source: ClassVar[Path]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="purge-lifecycle-"))).resolve()
        program = shutil.which("git")
        assert program is not None, "the worktree lifecycle proof requires Git"
        cls.sandbox = RemovalSandbox(root / "fixture", git_program=Path(program).resolve(),
                                     open_fixture_parent=True, timeout=230)
        cls.sandbox.configure()
        cls.source = cls.sandbox.checkout if sys.platform == "darwin" else LINUX_CHECKOUT
        if sys.platform == "darwin":
            for program in ("lsof", "ps"):
                (cls.sandbox.fixture / "bin" / program).unlink()
        cls.check_child(cls.sandbox.python("-c", PROBE_OUTSIDE, str(cls.sandbox.outside)))
        cls.check_child(cls.sandbox.python("-c", SEED, str(cls.source)))

    @staticmethod
    def check_child(result: subprocess.CompletedProcess[str]) -> None:
        if result.returncode != 0:
            raise AssertionError(
                f"sandbox exited with {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )

    def prove(self, case: str) -> None:
        before = self.sandbox.outside.read_bytes()
        self.check_child(self.sandbox.python("-c", PROVE, str(self.source), case))
        self.assertEqual(self.sandbox.outside.read_bytes(), before)

    def test_wrap_uses_enabled_policy_after_ci(self) -> None:
        self.prove("ci-enabled")

    def test_wrap_prepares_legacy_policy_after_ci(self) -> None:
        self.prove("ci-legacy")

    def test_wrap_keeps_refs_when_policy_becomes_unavailable(self) -> None:
        self.prove("ci-unavailable")

    def test_legacy_retirement_remains_complete(self) -> None:
        self.prove("legacy-retired")

    def test_unreadable_or_contradictory_receipt_stays_pending(self) -> None:
        self.prove("unreadable-retired")
        self.prove("contradictory-retired")

    def test_config_read_ignores_access_time(self) -> None:
        self.prove("config-atime")

    def test_purge_rejects_parked_port_change(self) -> None:
        self.prove("config-port")

    def test_legacy_parked_config_is_permitted_only_in_report_mode(self) -> None:
        self.prove("config-legacy")

    def test_publication_receipt_survives_busy_end_lock(self) -> None:
        self.prove("busy-publication")

    def test_delayed_publication_keeps_new_source(self) -> None:
        self.prove("delayed-publication")

    def test_bad_publication_row_preserves_receipt_and_allows_next(self) -> None:
        self.prove("bad-publication-row")

    def test_incomparable_publication_remains_pending(self) -> None:
        self.prove("incomparable")

    def test_stale_publication_cannot_replace_a_saved_tip_without_a_source(self) -> None:
        self.prove("missing-source")

    def test_stale_publication_cannot_replace_a_newer_divergent_source(self) -> None:
        self.prove("stale-divergent")

    def test_equal_tip_repairs_source_and_preserves_main_evidence(self) -> None:
        self.prove("equal-publication")

    def test_live_receipt_is_consumed_once(self) -> None:
        self.prove("live-receipt")

    def test_disabled_end_records_are_create_only(self) -> None:
        self.prove("report-publications")

    def test_remote_retirement_parks_exact_config_before_first_purge(self) -> None:
        self.prove("first-remote")

    def test_unavailable_policy_keeps_local_retirement_state(self) -> None:
        self.prove("unavailable-local")

    def test_unavailable_policy_keeps_wrap_state(self) -> None:
        self.prove("unavailable-wrap")

    def test_unavailable_policy_keeps_checkpoint_state(self) -> None:
        self.prove("unavailable-checkpoint")

    def test_wrap_keeps_a_live_director_and_retires_an_independent_checkout(self) -> None:
        self.prove("live-director")

    def test_recovery_reuses_retained_local_branch(self) -> None:
        self.prove("recover-local")

    def test_recovery_reuses_retained_remote_branch(self) -> None:
        self.prove("recover-remote")

    def test_retirement_retries_staff_publication_then_recovers(self) -> None:
        self.prove("recover-interrupted")

    def test_recovery_records_successor_and_keeps_old_hold(self) -> None:
        self.prove("recover-successor")

    def test_new_checkpoint_source_replaces_obsolete_pending_source(self) -> None:
        self.prove("superseded-source")

    def test_legacy_shell_records_source_before_failed_ci_lookup(self) -> None:
        self.prove("failed-shell-lookup")

    def test_orig_head_commit_counts_once_and_observes_notice_grace(self) -> None:
        self.prove("orig-head-grace")

    def test_absent_retirement_preserves_unpublished_refs(self) -> None:
        self.prove("absent-retirement")

    def test_leased_retirement_keeps_staff_location_until_nightly_removes_pair(self) -> None:
        self.prove("leased-retirement")

    def test_wrap_accepts_an_ignored_unit_config_with_a_parked_copy(self) -> None:
        self.prove("parked-wrap")

    def test_wrap_keeps_an_ignored_unit_config_when_the_parked_copy_differs(self) -> None:
        self.prove("changed-parked-wrap")

    def test_nightly_keeps_a_branch_reset_before_its_recorded_source(self) -> None:
        self.prove("source-reset")

    def test_notice_delay_excludes_commits_already_on_main(self) -> None:
        self.prove("notice-delay-after-main")

    def test_confirmed_publication_removes_pending_work_before_failed_ci_follow(self) -> None:
        self.prove("failed-follow")

    def test_legacy_end_landed_runs_after_ci_follow(self) -> None:
        self.prove("legacy-follow")

    def test_a_deleted_production_branch_does_not_block_a_landed_pair(self) -> None:
        self.prove("deleted-destination")

    def test_dirty_work_notifies_immediately_with_unpublished_commits(self) -> None:
        self.prove("dirty-unpublished")

    def test_failed_notice_retries_with_the_same_key(self) -> None:
        self.prove("notice-retry")

    def test_fast_track_retries_only_pending_worktrees(self) -> None:
        self.prove("fast-track")

    def test_push_direct_retries_only_pending_worktrees(self) -> None:
        self.prove("shell-publication")

    def test_a_second_wrap_publication_for_the_same_tip_is_idempotent(self) -> None:
        self.prove("duplicate-publication")

    def test_reports_each_candidate_without_removal_or_messages(self) -> None:
        self.prove("report")

    def test_merge_publication_waits_for_a_confirmed_main_push(self) -> None:
        self.prove("pending")

    def test_failed_main_push_preserves_the_pending_pair(self) -> None:
        self.prove("failed-push")

    def test_validated_main_push_removes_published_work(self) -> None:
        self.prove("validated")

    def test_pushed_checkpoint_resume_removes_the_pair_once(self) -> None:
        for case in ("resumed", "report-retested-resume"):
            with self.subTest(case=case):
                self.prove(case)

    def test_pushed_batch_resume_removes_the_pair_once(self) -> None:
        self.prove("resumed-batch")

    def test_batch_publication_checks_every_row(self) -> None:
        self.prove("batch")

    def test_legacy_records_need_positive_checkpoint_proof(self) -> None:
        self.prove("legacy")

    def test_local_retirement_checks_primary_and_extra_worktrees(self) -> None:
        self.prove("local")

    def test_remote_retirement_checks_primary_and_extra_worktrees(self) -> None:
        self.prove("remote")

    def test_production_wrap_checks_primary_and_extra_worktrees(self) -> None:
        self.prove("wrap")

    def test_local_retirement_reports_with_removal_off(self) -> None:
        self.prove("report-local")

    def test_remote_retirement_reports_with_removal_off(self) -> None:
        self.prove("report-remote")

    def test_production_wrap_reports_with_removal_off(self) -> None:
        self.prove("report-wrap")

    def test_nightly_reports_with_removal_off(self) -> None:
        for case in ("report-nightly", "report-nightly-missing-module", "report-nightly-failure"):
            with self.subTest(case=case):
                self.prove(case)

    def test_nightly_retries_output_after_lock_release(self) -> None:
        self.prove("held")

    def test_nightly_retries_after_owner_machine_returns(self) -> None:
        self.prove("owner-unavailable")

    def test_unsafe_work_sends_one_message_with_all_reasons(self) -> None:
        self.prove("unsafe")

    def test_nightly_removes_the_pair_after_work_is_saved(self) -> None:
        self.prove("saved")

    def test_unmerged_work_notifies_only_after_the_nightly_grace_period(self) -> None:
        self.prove("overdue")

    def test_a_blocked_checkout_does_not_block_clean_neighbors(self) -> None:
        self.prove("neighbors")

    def test_nightly_removes_orphan_claim_locks_only_when_free(self) -> None:
        self.prove("orphan")
