"""Prove the worktree purge at lifecycle events with private Git repositories."""

from __future__ import annotations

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
from typing import ClassVar, cast, final, override
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from scripts.agents import remote, shutdown, stop_resume
from scripts.copies import copies
from scripts.herdr import herdr
from scripts.lib import build_folders, conf, git_files, main_push_lock
from scripts.lint import sweep
from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, RemovalSandbox
from scripts.lint.test_removal_bwrap import PROBE_OUTSIDE
from scripts.message import process_table, session_send
from scripts.production import checkpoint_gate, gate, merge_checkpoint, production_doc, production_lifecycle, staff, unit_config
from scripts.production.production_names import MERGE_CHECKOUT_FIELD
from scripts.worktree import purge, worktree_records, worktrees
from scripts.worktree.test_purge_bwrap import (
    OTHER_OWNER, OWNER, PAYLOAD, REPO, SEED, UNIT, Fixture, Tree, at_final_check, canary, contents, git, origin, process_using,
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
    path = conf.path("build_folders")
    text = path.read_text()
    lines = [line for line in text.splitlines() if line.partition("=")[0].strip() != PURGE_SWITCH]
    lines.append(f"{PURGE_SWITCH}={str(enabled).lower()}")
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

    def record(*arguments: str) -> list[str]:
        messages.append(arguments)
        return [sys.executable, "-B", "-c", "pass"]

    with mock.patch.object(session_send, "send_argv", record):
        yield messages


@final
class LifecycleFixture(Fixture):
    @override
    def make_tree(self, short: str, *, unit: str = UNIT, start: str = "refs/remotes/origin/main") -> Tree:
        branch = f"{unit}/{short}"
        checkout = build_folders.worktree_path(REPO, unit, short)
        output = build_folders.output_path(REPO, unit, short)
        checkout.parent.mkdir(parents=True, exist_ok=True)
        _ = git(self.main, "worktree", "add", "-b", branch, str(checkout), start)
        worktrees.ensure_target_link(checkout, output, record_assignment=True)
        assert worktrees.assigned_output_identity(checkout, output) is not None, output
        canary(output / "payload")
        root = build_folders.build_root()
        with build_folders.build_folder_claim_lock(output, root, exclusive=True):
            pass
        claim = root / ".build-claim-locks" / output.relative_to(root)
        record = worktree_records.WorktreeRecord(
            1, str(checkout), branch, str(self.main), self.base, "main", OWNER if unit == UNIT else OTHER_OWNER,
            "2026-11-29T17:00:00+00:00", worktree_records.RecordedWorktreeOutput(unit, short, output),
        )
        worktrees.write_record(record)
        return Tree(checkout, output, git_files.at(checkout).git_dir, claim.with_suffix(".lock"),
                    worktree_records.record_file(checkout), record)

    def production(self, destination: str) -> production_doc.ProductionDocument:
        document = self.root / "production.md"
        _ = document.write_text(
            f"# Production — proof\n- **Merge branch:** `{destination}`\n" +
            f"- **Showrunner checkout:** `{self.main}`\n- **Log:** production.log\n",
        )
        return production_doc.ProductionDocument(
            document, "proof", destination, self.main, self.root / "production.log", ZoneInfo("UTC"),
        )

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

    def request(self, tree: Tree, *, phase: str = "1") -> merge_checkpoint.MergeRequest:
        tip = git(tree.checkout, "rev-parse", "HEAD")
        _ = git(tree.checkout, "push", "origin", f"HEAD:refs/heads/{tree.record.branch}")
        production = self.production("main").for_owner(self.staff_row(SHOWRUNNER))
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
        with redirect_stdout(output), mock.patch.object(sweep, "main", return_value=0), mock.patch.object(
            subprocess, "run", side_effect=run_nightly,
        ):
            cast(Callable[[], None], getattr(gate, "_sweep_nightly_build_folders"))()
        return output.getvalue()

    def retire(self, *, via: str) -> str:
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

        def finish_after_stop(event: purge.EndEvent) -> purge.EndResults:
            if isinstance(event, purge.Retirement):
                assert stopped, "the retirement checked worktrees before stopping members"
            return finish(event)

        with self.staff_path("unit", worktree=location), ExitStack() as patches:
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
                payload = {"action": "retire", "identity": str(row.id), "merge_branch": "main", "zone": "UTC",
                           "rows": [member.to_json() for member in record.rows]}
                _ = patches.enter_context(mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))))
                status = shutdown.unit_local_command()
                result = cast(dict[str, object], json.loads(output.getvalue()))
                assert status == 0, result
                return str(result["output"])
            if via == "local":
                unit = shutdown.RetiringUnit(production, "unit", tree.checkout, tree.record.branch, row)
                status = shutdown.retirement_retire(unit, settings=conf.read("production"), record=record)
            else:
                status = self.wrap(production, row)
            assert status == 0, output.getvalue()
        return output.getvalue()

    def wrap(self, production: production_doc.Production, row: staff.StaffRow) -> int:
        # Use the resume path for an already wrapped production.
        production = replace(production, doc=self.main / "production.md", log=self.main / "production.log",
                             merge_checkout=self.main)
        lines = [
            "> **Status: PRODUCTION — wrapped.**",
            f"- **Repository:** `{self.main}`",
            f"- **{MERGE_CHECKOUT_FIELD}:** `{self.main}`",
        ]
        exclude = self.main / ".git/info/exclude"
        with exclude.open("a") as target:
            _ = target.write("/production.md\n/production.log\n")
        _ = production.doc.write_text("\n".join(lines) + "\n")
        _ = production.log.touch()
        unit = production_lifecycle.UnitRow("unit", row, self.tree.checkout, self.tree.record.branch)
        prepared = production_lifecycle.PreparedWrapUnit(unit, unit_config.RetiredSession("2026-11-29", row.current_session))
        with ExitStack() as patches:
            for name, result in {
                "units": (unit,), "prepare_wrap_units": (prepared,), "merged_checkpoints": (),
                "require_document_receipt": None, "record_wrap_merge_branch": None, "retire_reservations": None,
                "prepare_document_rebind": None, "complete_document_rebind": production.owner, "tidy_state": None,
                "checkout_ready": production_lifecycle.PlanLanded(self.tip),
            }.items():
                _ = patches.enter_context(mock.patch.object(production_lifecycle, name, return_value=result))
            _ = patches.enter_context(mock.patch.object(staff, "declares_merge_checkout", return_value=True))
            _ = patches.enter_context(mock.patch.object(unit_config, "park"))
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
    with ExitStack() as patches:
        if not enabled and via != "wrap":
            _ = patches.enter_context(mock.patch.object(shutdown, "retirement_remove", return_value=[]))
        result = fixture.retire(via=via)
    expect_report(result, fixture.tree, 0)
    expect_report(result, extra, 0)
    if enabled:
        fixture.check_removed(fixture.tree, result)
        fixture.check_removed(extra, result)
    else:
        if via != "wrap":
            fixture.check_kept(fixture.tree)
        fixture.check_kept(extra)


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


def prove_case(case: str) -> None:
    os.environ.update(
        GIT_CONFIG_GLOBAL=str(Path.home() / "git-config"), GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="file",
    )
    fixture = LifecycleFixture(case)
    set_removal(not case.startswith("report"))
    _ = conf.path("producer_map").write_text(f"{OWNER}={PRODUCER}\n")
    producer_folder = fixture.root.with_name("producer")
    producer_folder.mkdir()
    location = {"machine": remote.local_machine(), "path": str(producer_folder), "state": "present"}
    with fixture.staff_path("proof", kind="producer", worktree=location), record_messages() as messages:
        run_case(fixture, case, messages)


def run_case(fixture: LifecycleFixture, case: str, messages: list[tuple[str, ...]]) -> None:
    match case:
        case "report" | "report-nightly":
            prove_report(fixture, nightly=case == "report-nightly")
        case "pending" | "validated":
            tip = pending_pair(fixture)
            _ = git(origin(), "merge-base", "--is-ancestor", tip, "main", status=1)
            assert not messages, messages
            main = fixture.contain(tip)
            output = fixture.push("main", main, validated=case == "validated")
            fixture.check_removed(fixture.tree, output)
            expect_report(output, fixture.tree, 0)
        case "failed-push":
            reject_publication(fixture)
        case "resumed" | "resumed-batch":
            prove_resumed_checkpoint(fixture, batch=case == "resumed-batch")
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

    def test_reports_each_candidate_without_removal_or_messages(self) -> None:
        self.prove("report")

    def test_merge_publication_waits_for_a_confirmed_main_push(self) -> None:
        self.prove("pending")

    def test_failed_main_push_preserves_the_pending_pair(self) -> None:
        self.prove("failed-push")

    def test_validated_main_push_removes_published_work(self) -> None:
        self.prove("validated")

    def test_pushed_checkpoint_resume_removes_the_pair_once(self) -> None:
        self.prove("resumed")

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
        self.prove("report-nightly")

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
