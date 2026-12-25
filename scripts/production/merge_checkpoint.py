#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Merge, test, push, promote, and record one production checkpoint.

Before the merge, require a Change-Review line on each incoming non-merge commit.
A commit that changes only Markdown or only tests can omit the line. After the push,
each visible change becomes a row in the change-review list of the production's top-level showrunner
(`change_review.py`), with the doc stamped into its frontmatter; the first row creates a missing list, and the list commits itself when it sits in a git
work tree. A refused commit warns and never fails the merge. A recorded code checkpoint ends its
phase: the scratch folders of task `phase:<unit>/<phase>` (scripts/lib/scratch.py) are removed.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import bisect
import fcntl
import hashlib
import json
from io import StringIO
import os
import re
import shlex
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout, suppress
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from itertools import count, groupby
from pathlib import Path, PurePath, PurePosixPath
from types import FrameType
from typing import IO, Literal, NamedTuple, Never, cast, overload, override
from zoneinfo import ZoneInfo

from scripts.list_stop.admission import admitted
from scripts.production import list_records
from scripts.lib import recorder_snapshot, step_report


def _publication_list(sources: Iterable[Path], record: staff.StaffSnapshot | None,
                      report_unchanged: bool) -> Iterator[change_review.ResolvedPublicationList]:
    """Yield the first list that resolves. Report when no list resolves."""
    from scripts.production.production_doc import FieldAbsent, optional_field

    for source in sources:
        lines = source.read_text(encoding="utf-8").splitlines()
        if isinstance(optional_field(lines, "Change review"), FieldAbsent):
            continue

        from scripts.production import change_review

        result = change_review.list_path_from_lines(source, lines, record=record)
        if isinstance(result, change_review.ResolvedPublicationList):
            yield result
            return
    if report_unchanged:
        step_report.report("change review", "ok", "the production doc has no Change review line; no rows written")


# The publisher prints this line when the lists and the scan record hold the merges of this run. A deadline after
# it cuts only the scan of older merges, which the next merge run reads, so the run does not fail.
OWN_MERGES_PUBLISHED = "the merges of this run are published"


def _write_publication_changes(repo: Path, production: Path, branch: str, doc: Path, report_unchanged: bool,
                               record: staff.StaffSnapshot | None,
                               known_producer: change_review.KnownMergeProducer | change_review.UnknownProducer,
                               limit: change_review.ScanLimit | None = None) -> bool:
    """Write the entries and report them. Return False when a list was not written (List 2467, astra P1-1)."""
    from scripts.production import change_review

    failure = ""
    try:
        rows = change_review.list_ready_rows(repo, production, branch, record=record, known_producer=known_producer,
                                             limit=limit)
    except change_review.ReviewListDurabilityUnconfirmed as error:
        # The rows can lack their item links, so the run fails and the next merge run binds them (astra P1-6).
        rows = list(error.written_rows)
        failure = f"{error.list_path}: durability unconfirmed after replacement ({error}); retry after the repair"
    except change_review.ReviewListWriteFailed as error:
        rows = list(error.written_rows)
        failure = f"{error.list_path} not written: {error}; retry after the repair"
    except (change_review.ChangeReviewError, OSError) as error:
        step_report.report("change review", "failed", f"{doc} not written: {error}; retry after the repair")
        return False
    rows_by_list: dict[Path, list[str]] = {}
    for row in rows:
        rows_by_list.setdefault(row.list_path, []).append(row.markdown)
    if not rows and not failure and report_unchanged:
        rows_by_list[doc] = []
    for path, written in rows_by_list.items():
        step_report.report("change review", "ok",
                           f"{len(written)} row(s) added to {path}" + "".join(f"; {row}" for row in written))
    if limit is not None and limit.left:
        # A stopped scan is not a failure: it read the merges of this run, and the next merge run reads the older
        # merges this scan did not reach.
        step_report.report("change review", "ok",
                           (f"the scan stopped at its time limit: {limit.read} merge(s) read, {limit.recorded} recorded, "
                            + f"{limit.left} older merge(s) left for the next merge run"))
    if limit is not None and limit.incomplete:
        # List 2467 rule 1: a scan that could not fetch or link its items fails the run.
        failure = "; ".join((*filter(None, (failure,)), *limit.incomplete, "retry after the repair"))
    if failure:
        step_report.report("change review", "failed", failure)
    return not failure


def _publish_review_command(arguments: list[str]) -> int:
    _ = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    _ = signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
    started = time.monotonic()
    parser = argparse.ArgumentParser(prog="merge_checkpoint.py --publish-review")
    _ = parser.add_argument("repo", type=Path)
    _ = parser.add_argument("production", type=Path)
    _ = parser.add_argument("branch")
    _ = parser.add_argument("--quiet", action="store_true")
    _ = parser.add_argument("--producer", nargs=2)
    _ = parser.add_argument("--production-staff", action="store_true")
    _ = parser.add_argument("--review-doc", action="append", type=Path, default=[])
    _ = parser.add_argument("--scan-seconds", type=float)
    _ = parser.add_argument("--require-merge", action="append", default=[])
    args = parser.parse_args(arguments)
    from scripts.production import staff

    payload = sys.stdin.read()
    record = replace(staff.StaffSnapshot.decode(payload), production=cast(bool, args.production_staff)) if payload else None
    production = cast(Path, args.production)
    report_unchanged = not cast(bool, args.quiet)
    written = True
    sources = cast(list[Path], args.review_doc) or [production]
    lists = list(_publication_list(sources, record, report_unchanged))
    for index, review_list in enumerate(lists):
        from scripts.production import change_review

        producer = cast(list[str] | None, args.producer)
        known = (change_review.KnownMergeProducer(producer[0], staff.StaffId(producer[1])) if producer
                 else change_review.UNKNOWN_PRODUCER)
        seconds = cast(float | None, args.scan_seconds)
        required = frozenset(cast(list[str], args.require_merge))
        limit = change_review.ScanLimit(started + seconds, required) if seconds is not None else None
        if limit is not None and index == len(lists) - 1 and written:
            # Each list before this one is written in full, so this marker says every list has this run's merges.
            limit.published = lambda: step_report.report("change review", "ok", OWN_MERGES_PUBLISHED)
        # A list that was not written fails the publication, so the merge run cannot finish without its entries.
        written = _write_publication_changes(cast(Path, args.repo), production, cast(str, args.branch),
                                             review_list.path, report_unchanged, record, known, limit) and written
    if not lists and _declares_review_list(sources):
        written = _require_no_pairs(cast(Path, args.repo), cast(list[str], args.require_merge))
    return 0 if written else 1


def _declares_review_list(sources: Iterable[Path]) -> bool:
    """A production with no Change review line keeps no review list, so its merges need no entries."""
    from scripts.production.production_doc import FieldAbsent, optional_field

    return any(not isinstance(optional_field(source.read_text(encoding="utf-8").splitlines(), "Change review"), FieldAbsent)
               for source in sources)


def _require_no_pairs(repo: Path, merges: Sequence[str]) -> bool:
    """A merge whose commits name items needs the list that its production names. If that list does not resolve,
    the run fails (astra P1-1)."""
    from scripts.production import change_review

    try:
        named = sorted({pair.item for merge in dict.fromkeys(merges)
                        for pair in change_review.merge_required_pairs(repo, merge)})
    except (change_review.ChangeReviewError, OSError) as error:
        step_report.report("change review", "failed", f"cannot read the items of this run: {error}; retry after the repair")
        return False
    if named:
        step_report.report("change review", "failed",
                           (f"no Change review list resolves for items {', '.join(named)} of this run; "
                            + "name the list in the Change review line, then retry"))
        return False
    return True


if __name__ == "__main__" and sys.argv[1:2] == ["--publish-review"]:
    raise SystemExit(_publish_review_command(sys.argv[2:]))


from scripts.aws_target.daily_limit import (OUTSIDE_DAILY_LIMIT_FLAG, CountedInDailyLimit, DailyLimitScope,
                                           OutsideDailyLimit, command_daily_limit, daily_limit_scope)
from scripts.copies import copies
from scripts.build_queue import placement
from scripts.build_queue.admission_records import ItemRecord
from scripts.lib import build_folders, cancellation, code_pin, file_lock, git_files, git_merge_tree, index_move, merged_branch
from scripts.lib.atomic_file import (
    is_staging_file_name, prepared_replacement, sync_folder, write_text_atomic,
)
from scripts.lib.build_steps import GATE_PRELAUNCH_REFUSED_STATUS, VerifyCommand, verify_command
from scripts.production import (behavior_check, change_record_alert, change_review, checkpoint_gate, land_queue,
                                land_runs, merge_bisect)
from scripts.production import merge_group_record, production_log, promotion, search_checkouts, the_list
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.production.gate_modules import GateRefused
from scripts.production.list_destination import ListDestination
from scripts.production.land_queue import BatchStopped as BatchStopped, BlockingCause as BlockingCause, FiledBlockingItem
from scripts.worktree import worktree_records, worktrees
from scripts.lib import land_main, main_publish, main_push_lock, origin_deletion, process_group, process_stop, scratch, ssh_connect
from scripts.lib import unit_runs, waiting_rows
from scripts.lib.main_push_lock import merge_lock
from scripts.lib.main_sync import IN_PROGRESS
from scripts.production.showrunners import owner_for
from scripts.production.production_doc import Production, ProductionDocument, Refusal, cell_value, production_field, read_production

from scripts.direct import phase_reservation, progress_history  # noqa: E402
from scripts.production import gate, production_doc, session_staff, staff, unit_config, unit_lookup, unit_names  # noqa: E402
from scripts.agents import remote  # noqa: E402
from scripts.lib.probe_session import PROBE_ENV  # noqa: E402
from scripts.message import sessions  # noqa: E402
from scripts.lib.process_failure import failure_detail  # noqa: E402
from scripts.lib import conf  # noqa: E402
from scripts.message import session_send  # noqa: E402

PYTHON = str(Path(__file__).resolve().parents[1] / "lib/py")
CHECKPOINT_PUSH_STARTED = ContextVar("checkpoint_push_started", default=False)
CHECKPOINT_PUBLISHED = ContextVar("checkpoint_published", default=False)
DOCS_TESTS_SKIPPED = "tests skipped for docs-only checkpoint"
GROUP_RELOAD_ENV = "MERGE_CHECKPOINT_GROUP_RELOAD"


class ValidateAndPush(NamedTuple):
    pass


class GitPush(NamedTuple):
    pass


class PushedTip(NamedTuple):
    tip: str


class NotYetPushed(NamedTuple):
    pass


@dataclass(frozen=True)
class VerifiedIntegrationTip:
    checkout: Path
    sha: str

    def require_current(self, branch: str, fetched_checkout: Path) -> None:
        current = good(git(self.checkout, "rev-parse", "--verify", f"refs/heads/{branch}"), "promote")
        if current != self.sha:
            raise checkpoint_gate.Stop("promote", "held", f"integration tip changed from {self.sha} to {current}",
                                       "check CI for the current integration tip and retry")
        remote_ref = f"refs/remotes/origin/{branch}"
        if git(fetched_checkout, "merge-base", "--is-ancestor", remote_ref, self.sha).returncode:
            raise checkpoint_gate.Stop("promote", "held", f"{remote_ref} has commits outside {self.sha}",
                                       "check CI for the current integration tip and retry")


class PromotionAlreadyAtTip(NamedTuple):
    tip: str


class PromotionAdvanced(NamedTuple):
    tip: str


class PromotionOriginPushed(NamedTuple):
    tip: str


class PromotionRetainedNewerCheckout(NamedTuple):
    tip: str
    local_tip: str


class PromotionNotPushed(NamedTuple):
    tip: str


class CodeCheckpoint(NamedTuple):
    pass


class ShrinkCommit(NamedTuple):
    pass


class AsBuiltCommit(NamedTuple):
    """A unit's closing documentation commit after its last phase merged."""


UNKNOWN_FINDINGS = "unknown"


class ReviewTrial(NamedTuple):
    ux_findings: str
    code_findings: str
    review_minutes: str
    ux_check_minutes: str
    ux_repair_minutes: str


class NoReviewTrial(NamedTuple):
    pass


class Unit(NamedTuple):
    name: str
    plan: Path | unit_config.StandbyPlan | unit_config.PermanentPlan
    worktree: Path
    branch: str
    staff_id: staff.StaffId


class RetiredUnit(Unit):
    """The unit of a finished group member that has no staff row (List 5994). Only its name can be read."""

    @classmethod
    def named(cls, name: str) -> RetiredUnit:
        return cls(name, unit_config.StandbyPlan(), Path(), "", staff.StaffId(""))

    @override
    def __getattribute__(self, name: str) -> object:
        if name in ("plan", "worktree", "branch", "staff_id"):
            raise Refusal(f"{self.name} has no staff row. Its row is finished, so no step can use its {name}.")
        return cast(object, super().__getattribute__(name))


class UnitUnavailable(NamedTuple):
    name: str
    reason: str


class StaffParentIsDestination(NamedTuple):
    pass


class MergePolicy(NamedTuple):
    push: ValidateAndPush | GitPush
    promotion: production_doc.NoPromotion | production_doc.PromoteTo
    merge_tests: tuple[tuple[str, ...], ...]
    flakes: frozenset[str]
    flaky_tests: frozenset[str]
    test_error: str = ""


@dataclass(frozen=True)
class GateProduction(Production):
    """Use the private checkout for Git and retain the showrunner checkout for records."""

    showrunner: Production
    start_tip: str
    shared_gate: bool
    output: Path  # The build folder that the gate checkout's target links to.
    checkout_notice_attempts: set[str] = field(default_factory=set, init=False, repr=False, compare=False)
    pending_checkout_notices: list[str] = field(default_factory=list, init=False, repr=False, compare=False)


def showrunner_checkout(production: ProductionDocument) -> Path:
    return production.showrunner.checkout if isinstance(production, GateProduction) else production.checkout


def merge_tip_ref(production: ProductionDocument) -> str:
    return "HEAD" if isinstance(production, GateProduction) else production.merge_branch


class MergeRequest(NamedTuple):
    """The destination production and the staff parent that authorizes the merge."""

    production: Production
    unit: Unit
    phase: str
    commit: str
    kind: CodeCheckpoint | ShrinkCommit | AsBuiltCommit
    push: ValidateAndPush | GitPush
    promotion: production_doc.NoPromotion | production_doc.PromoteTo
    merge_tests: tuple[tuple[str, ...], ...]
    flakes: frozenset[str]
    flaky_tests: frozenset[str]
    units: tuple[Unit | UnitUnavailable, ...]
    scratch: Path
    trailer: tuple[str, ...]
    review_trial: ReviewTrial | NoReviewTrial
    delivers: str
    cancel_prior: bool
    started: str
    regime: str
    holds: int
    merge_defects: int
    excluded: str
    merge_kind: land_queue.MergeKind = land_queue.MergeKind.USUAL
    staff_record: staff.StaffSnapshot | None = None
    staff_parent: Production | StaffParentIsDestination = StaffParentIsDestination()
    batch_argument_line: str = ""
    list_item: str | None = None
    # The List items saved on the queue row at add; a group merge uses them and does not resolve again.
    items: tuple[str, ...] = ()
    order_row: land_queue.LineItem | None = None
    test_error: str = ""

    @property
    def tests_after_merge(self) -> bool:
        return self.merge_kind in (land_queue.MergeKind.BYPASS, land_queue.MergeKind.FIX)

    @property
    def parent_production(self) -> Production:
        """Resolve the parent at the time of use, so a moved parent document reads at its new path."""
        if isinstance(self.unit, RetiredUnit):
            raise Refusal(f"{self.unit.name} has no staff row. Its row is finished, so no step can use its parent.")
        if isinstance(self.staff_parent, StaffParentIsDestination):
            return self.production.showrunner if isinstance(self.production, GateProduction) else self.production
        try:
            return production_doc.current_production(self.staff_parent)
        except Refusal as error:
            raise OSError(str(error)) from error


def report_worktree_result(result: worktrees.Ended | worktrees.Kept) -> None:
    if isinstance(result, worktrees.Ended):
        checkpoint_gate.report("worktrees", "ended", f"{result.path}; branch {result.branch}")
    else:
        checkpoint_gate.report("worktrees", "kept", f"{result.path}: {result.reason}".replace("\n", "; "))


def report_pushed_worktrees(production: ProductionDocument) -> None:
    """Report or end each landed worktree. The scan can take minutes, so call it after main moves."""
    for result in worktrees.end_landed(production.checkout, production.merge_branch):
        report_worktree_result(result)


def git(checkout: Path, *args: str, berth_session: str = "",
        environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Allow a stop during the Git process wait in a deferred loop."""
    command = ["git", "-C", str(checkout), *args]
    if args[:1] == ("merge",):
        if berth_session:
            environment = {**os.environ, phase_reservation.SESSION_ENVIRONMENT: berth_session}
            result = cancellation.interruptible(lambda: subprocess.run(command, capture_output=True, check=False,
                                                                        env=environment))
        else:
            result = cancellation.interruptible(lambda: subprocess.run(command, capture_output=True, check=False))
        return subprocess.CompletedProcess(command, result.returncode,
                                           result.stdout.decode(errors="replace"),
                                           result.stderr.decode(errors="replace"))
    # Two checks, not args[:2] == ("push", "origin"): test_gate_promotion reads that tuple as a direct push.
    pass_fds = main_push_lock.held_merge_lock_fds() if args[:1] == ("push",) and args[1:2] == ("origin",) else ()
    return cancellation.interruptible(lambda: subprocess.run(command, capture_output=True, text=True, check=False,
                                                               pass_fds=pass_fds, env=environment))


def local_git(checkout: Path, *args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    """Read Git state without a lazy fetch and use stable diagnostics."""
    command = ["git", "-C", str(checkout), *args]
    environment = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "LC_ALL": "C"}
    return cancellation.interruptible(lambda: subprocess.run(command, env=environment, capture_output=True,
                                                               text=True, check=False, input=input_text))


def good(result: subprocess.CompletedProcess[str], step: str) -> str:
    if result.returncode:
        if ssh_connect.connect_failed(result.stderr):
            raise checkpoint_gate.OriginUnreachable(step, failure_detail(result))
        raise checkpoint_gate.Stop(step, "failed", failure_detail(result),
                   "the showrunner will inspect the failed command")
    return result.stdout.strip()


def listed_names(lines: list[str], field: str) -> frozenset[str]:
    """A doc field's names: the backtick-quoted ones, else a comma list before " — "."""
    present = production_doc.optional_field(lines, field)
    if isinstance(present, production_doc.FieldAbsent):
        return frozenset()
    quoted = re.findall(r"`([^`]+)`", present.text)
    names = quoted if quoted else present.text.split(" — ", 1)[0].split(",")
    return frozenset(name.strip() for name in names if name.strip())


def unit_from_row(row: staff.StaffRow, resolver: session_staff.RowResolver) -> Unit | UnitUnavailable:
    """A local unit from its staff row, its branch and its `.unit.toml`."""
    name = row.name
    location = row.worktree
    if not isinstance(location, staff.PresentWorktree) or location.machine != remote.local_machine():
        return UnitUnavailable(name, "the worktree is not on this machine")
    branch = resolver.unit_branch(row)
    if not isinstance(branch, session_staff.Branch):
        return UnitUnavailable(name, branch.reason)
    try:
        config = resolver.unit_config(row)
    except unit_config.ConfigRefused as error:
        return UnitUnavailable(name, str(error))
    if isinstance(config, session_staff.NoUnitConfig):
        return UnitUnavailable(name, "no unit configuration")
    if not isinstance(config, unit_config.UnitConfig):
        return UnitUnavailable(name, config.reason)
    plan = config.plan.path if isinstance(config.plan, unit_config.PlanFile) else config.plan
    return Unit(name, plan, location.path, branch.name, row.id)


def parse_merge_tests(lines: list[str], checkout: Path, *, check_programs: bool = True) -> tuple[tuple[str, ...], ...]:
    """Split and expand the configured Merge tests commands."""
    field = production_doc.optional_field(lines, "Merge tests")
    if isinstance(field, production_doc.FieldAbsent):
        raise Refusal("production doc lacks Merge tests")
    first_comment = len(field.text)
    in_backticks = False
    for index, char in enumerate(field.text):
        if char == "`":
            in_backticks = not in_backticks
        elif char == "(" and not in_backticks:
            first_comment = index
            break
    commands: list[tuple[str, ...]] = []
    value = field.text[:first_comment]
    rule = checkpoint_gate.CHANGED_CRATES_AND_DEPENDENTS
    if re.search(rf"\b{rule[0]}\b", re.sub(r"`[^`]*`", "", value)):
        commands.append(rule)
    for entry in cast(list[str], re.findall(r"`([^`]+)`", value)):
        try:
            words = [os.path.expandvars(os.path.expanduser(word)) for word in shlex.split(entry)]
        except ValueError as error:
            raise Refusal(f"Merge tests entry `{entry}` does not split into words: {error}") from error
        if not words:
            raise Refusal(f"Merge tests entry `{entry}` is empty")
        for word in words:
            unset = re.search(r"\$\{?([A-Za-z_]\w*)", word)
            if unset:
                raise Refusal(f"Merge tests entry `{entry}` names ${unset[1]}, which is not set")
        commands.append(tuple(words))
    result = tuple(commands)
    if check_programs:
        require_merge_test_programs(result, checkout)
    return result


def daily_limit_merge_tests(merge_tests: tuple[tuple[str, ...], ...],
                            daily_limit: DailyLimitScope) -> tuple[tuple[str, ...], ...]:
    """Give each merge gate nate's words, as `gate.py --outside-daily-limit` takes them (List 1095).

    The queue and the AWS ledger read the words from the gate command. Each Merge tests entry must
    be gate.py: another command cannot take the words to its gate.
    """
    if isinstance(daily_limit, CountedInDailyLimit):
        return merge_tests
    if not merge_tests:
        raise Refusal(f"{OUTSIDE_DAILY_LIMIT_FLAG} needs a gate.py Merge tests entry; this production has none")
    for command in merge_tests:
        if command == checkpoint_gate.CHANGED_CRATES_AND_DEPENDENTS:
            raise Refusal(f"{OUTSIDE_DAILY_LIMIT_FLAG} needs gate.py merge tests. The rule {command[0]} uses verify.sh.")
        if not checkpoint_gate.is_gate_command(command):
            raise Refusal(f"{OUTSIDE_DAILY_LIMIT_FLAG} needs gate.py merge tests: Merge tests entry "
                          + f"`{shlex.join(command)}` is not gate.py, so the words cannot reach its gate")
    return tuple((*command, OUTSIDE_DAILY_LIMIT_FLAG, daily_limit.words) for command in merge_tests)


def tests_after_merge(args: argparse.Namespace) -> bool:
    urgent = cast(bool, getattr(args, "tests_after_merge", False))
    if urgent and any((cast(bool, args.shrink), cast(bool, args.as_built),
                     cast(str | None, getattr(args, "from_child", None)))):
        raise Refusal("--tests-after-merge applies only to a code checkpoint requested by the user")
    return urgent


def worktree_in_repo(row: staff.StaffRow, main_checkout: Path) -> bool:
    location = row.worktree
    if not isinstance(location, staff.PresentWorktree) or location.machine != remote.local_machine():
        return False
    try:
        return worktree_records.main_checkout(location.path) == main_checkout
    except worktree_records.Refused:
        return False


def read_merge_policy(production: ProductionDocument, daily_limit: DailyLimitScope, *, bypass: bool = False) -> MergePolicy:
    lines = production.doc.read_text(encoding="utf-8").splitlines()
    push_field = production_doc.optional_field(lines, "Push")
    push_raw = cell_value(push_field.text) if isinstance(push_field, production_doc.FieldPresent) else "validate_and_push"
    if push_raw not in ("git", "validate_and_push"):
        raise Refusal(f"unknown Push mode: {push_raw}")
    push = GitPush() if push_raw == "git" else ValidateAndPush()
    promotion = production_doc.promotion_from_doc(lines)
    if isinstance(promotion, production_doc.PromoteTo):
        for checkout in promotion.checkouts:
            if not checkout.is_dir():
                raise Refusal(f"Promote checkout {checkout} does not exist; name an existing checkout, or none")
    try:
        commands = parse_merge_tests(lines, production.checkout, check_programs=False)
    except Refusal as error:
        if not bypass:
            raise
        return MergePolicy(push, promotion, (), frozenset(), frozenset(), str(error))
    return MergePolicy(push, promotion, daily_limit_merge_tests(commands, daily_limit),
                       listed_names(lines, "Known flakes"), listed_names(lines, "Known flaky tests"))


def require_merge_branch(production: ProductionDocument) -> None:
    branch = good(git(production.checkout, "branch", "--show-current"), "input")
    if branch != production.merge_branch:
        raise Refusal(f"{production.checkout}: merge checkout is on {branch or 'detached HEAD'}, "
                      + f"expected {production.merge_branch}")


def record_gate_checkout(checkout: Path, source: Path, layout: worktree_records.RecordedWorktreeOutput, base: str) -> None:
    """Write the worktree record of the gate checkout when it has none. A problem here prints a line and stops no merge.

    HEAD is detached, so the record names no branch. It names no merge branch, so no merge ends the checkout.
    """
    def kept(reason: object) -> None:
        checkpoint_gate.report("gate checkout", "kept", " ".join(f"worktree record: {reason}".split()))

    try:
        record = replace(worktrees.new_record(checkout, "", worktree_records.main_checkout(source), base, layout.unit, ""),
                         layout=layout)
        try:
            saved = worktree_records.checkout_record(checkout)
        except ValueError as error:
            # The target link cannot be made while the record is unreadable.
            kept(f"{error}; the gate writes it again")
            saved = None
        if saved is None:
            worktrees.write_record(record)
        elif replace(saved, base=record.base, made_at=record.made_at) != record:
            kept(f"{worktree_records.record_file(checkout)} does not match {checkout}; the gate does not change it")
    except (OSError, worktree_records.Refused) as error:
        kept(error)


def open_gate_checkout(production: Production, record: staff.StaffSnapshot | None = None) -> GateProduction:
    """Open the retained gate without replacing a possible green tip."""
    require_merge_branch(production)
    source = production.checkout.resolve()
    start_tip = good(git(source, "rev-parse", "HEAD"), "gate checkout")
    with staff.supplied_snapshot(record) if record is not None else nullcontext():
        merge_unit = staff.serving_merge_unit(production.owner.id)
    owner_name = merge_unit.name if merge_unit is not None else production.name
    root = os.environ.get("MERGE_CHECKPOINT_GATE_ROOT")
    checkout = (Path(root).expanduser() / owner_name if root else
                build_folders.worktree_path(build_folders.repo_word(source), owner_name, "gate")).absolute()
    if checkout != checkout.resolve() or checkout.is_relative_to(source) or source.is_relative_to(checkout):
        raise Refusal(f"{checkout}: unsafe path for the gate checkout")
    common = Path(good(git(source, "rev-parse", "--path-format=absolute", "--git-common-dir"), "gate checkout"))
    refusal = f"{checkout}: expected the private gate checkout for {owner_name}"
    owner_path = common if merge_unit is not None else source
    expected_owner = f"{owner_path}\n{owner_name}\n"
    intent = checkout.with_name(checkout.name + ".checkpoint-gate-intent")
    intent_prefix = f"{expected_owner}{checkout}\n"
    if intent.is_symlink():
        raise Refusal(refusal)
    try:
        saved_intent = intent.read_text(encoding="utf-8")
    except FileNotFoundError:
        reason = ""
    else:
        reason = saved_intent.removeprefix(intent_prefix).rstrip("\n")
        if (saved_intent != f"{intent_prefix}{reason}\n"
                or not re.fullmatch(r"checkpoint-gate:[0-9a-f]{32}", reason)):
            raise Refusal(refusal)
    if not checkout.exists() or (reason and worktrees.empty_checkout_path(checkout)):
        if not reason:
            reason = f"checkpoint-gate:{os.urandom(16).hex()}"
            write_text_atomic(intent, f"{intent_prefix}{reason}\n")
        try:
            _ = build_folders.create_build_folder(build_folders.LinkedEditableRepository(
                checkout, source, build_folders.DetachedWorktreeCommit(start_tip, reason), allow_empty=True))
        except OSError as error:
            raise checkpoint_gate.Stop("gate checkout", "failed", str(error),
                                       "the showrunner will inspect the failed checkout") from error
    metadata = good(git(checkout, "rev-parse", "--absolute-git-dir", "--show-toplevel"), "gate checkout")
    directory, separator, toplevel = metadata.partition("\n")
    if not separator or "\n" in toplevel:
        raise Refusal(refusal)
    git_dir, top = Path(directory), Path(toplevel)
    owner = git_dir / worktrees.CHECKPOINT_GATE_OWNER
    listing = worktree_records.read_worktree_list(
        source, lambda: local_git(source, "worktree", "list", "--porcelain", "-z"))
    registered = good(listing, "gate checkout").split("\0")
    if (top != checkout or git_dir.parent != common / "worktrees" or f"worktree {checkout}" not in registered
            or owner.is_symlink()):
        raise Refusal(refusal)
    if (directories := _CHECKOUT_DIRS.get()) is not None:
        directories[checkout] = git_dir
    locked = git_dir / "locked"
    created_by_gate = bool(reason and locked.is_file() and not locked.is_symlink()
                           and locked.read_text(encoding="utf-8").rstrip("\n") == reason)
    if owner.exists():
        if not owner.is_file() or owner.read_text(encoding="utf-8") != expected_owner:
            raise Refusal(refusal)
    else:
        if not created_by_gate or git(checkout, "symbolic-ref", "-q", "HEAD").returncode != 1:
            raise Refusal(refusal)
        write_text_atomic(owner, expected_owner)
    if created_by_gate:
        _ = good(git(source, "worktree", "unlock", str(checkout)), "gate checkout")
    if reason:
        intent.unlink()
    layout = worktrees.output_record(build_folders.repo_word(source), owner_name, "gate")
    record_gate_checkout(checkout, source, layout, start_tip)
    return GateProduction(production.doc, production.name, production.merge_branch, checkout,
                          production.log, production.zone, production.owner, production, start_tip, merge_unit is not None,
                          layout.output,
                          enrolled_main=production.enrolled_main)


def gate_has_green_tip(production: GateProduction, tip: str) -> bool:
    checkout = production.checkout
    return (bool(tip) and git(checkout, "symbolic-ref", "-q", "HEAD").returncode == 1
            and good(git(checkout, "rev-parse", "HEAD"), "gate checkout") == tip
            and isinstance(read_open_merge(merge_head_path(checkout)), NoOpenMerge)
            and not good(git(checkout, "status", "--porcelain", "--untracked-files=all"), "gate checkout"))


def start_gate_checkout(production: GateProduction, published_tip: str) -> None:
    checkout = production.checkout
    _ = good(git(checkout, "checkout", "--detach", "--force", "--no-recurse-submodules", production.start_tip),
             "gate checkout")
    _ = good(git(checkout, "clean", "-ffdx"), "gate checkout")
    # The clean removes the target link; Cargo writes to the build disk only through the link.
    try:
        worktrees.ensure_target_link(checkout, production.output, save_existing=False)
    except (OSError, ValueError) as error:
        raise checkpoint_gate.Stop("gate checkout", "failed", f"target link: {error}",
                                   "the showrunner will inspect the gate checkout") from error
    if not batch_ancestor(checkout, published_tip, production.start_tip):
        _ = good(git(checkout, "merge", "--ff-only", "--no-autostash", published_tip), "gate checkout")
    checkpoint_gate.report("gate checkout", "ok", f"{checkout} starts at {production.start_tip}")


def advance_showrunner_checkout(production: GateProduction, tip: str) -> None:
    checkout = production.showrunner.checkout
    before = ""
    try:
        require_merge_branch(production.showrunner)
        branch = f"refs/heads/{production.merge_branch}"
        before = good(git(checkout, "rev-parse", branch), "showrunner checkout")
        git_dir = _checkout_git_dir(checkout, "showrunner checkout")
        if any((git_dir / name).exists() for name in (*IN_PROGRESS, "REVERT_HEAD", "sequencer")):
            reason = "a Git operation is in progress"
        elif good(git(checkout, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all"),
                  "showrunner checkout"):
            reason = "the checkout has local changes"
        elif not batch_ancestor(checkout, before, tip):
            reason = f"the checkout cannot fast-forward to {tip}"
        else:
            if before != tip:
                with gate.hold_checkout_code(fcntl.LOCK_EX):
                    _ = code_pin.pin_before_move(checkout)
                    fast_forward_showrunner_branch(checkout, branch, before, tip)
            return
    except (Refusal, OSError, ValueError, checkpoint_gate.Stop) as error:
        reason = str(error)
    reason = " ".join(reason.splitlines())
    checkpoint_gate.report("showrunner checkout", "kept", reason)
    if reason in production.checkout_notice_attempts:
        return
    production.checkout_notice_attempts.add(reason)
    previous = f" at {before[:7]}" if before else ""
    production.pending_checkout_notices.append(
        f"showrunner checkout {checkout} kept{previous} (the merged tip is {tip[:7]}): {reason.removesuffix('.')}. "
        + "Clear the cause; the next merge moves it.")


def deliver_checkout_notices(production: GateProduction) -> None:
    notices = tuple(production.pending_checkout_notices)
    production.pending_checkout_notices.clear()
    for message in notices:
        _ = send_showrunner_message(production.showrunner.name, production.name, message, "showrunner checkout message")


def fast_forward_showrunner_branch(checkout: Path, branch: str, before: str, tip: str) -> None:
    """Hold the branch update while Git updates the index and worktree."""
    command = ["git", "-C", str(checkout), "update-ref", "--no-deref", "-m", "checkpoint fast-forward", "--stdin"]
    with cancellation.defer_cleanup_signals(), tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as errors:
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, text=True) as ref:
            assert ref.stdin is not None and ref.stdout is not None
            inputs, outputs = ref.stdin, ref.stdout

            def expect(commands: str, reply: str) -> None:
                _ = inputs.write(commands)
                inputs.flush()
                if outputs.readline() != f"{reply}: ok\n":
                    _ = errors.seek(0)
                    raise Refusal(errors.read().strip() or f"Git did not confirm {reply}")

            try:
                if git(checkout, "symbolic-ref", "-q", "HEAD").stdout.strip() != branch:
                    raise Refusal(f"HEAD no longer names {branch}")
                expect("start\n", "start")
                expect(f"update {branch} {tip} {before}\nprepare\n", "prepare")
                # Git also locks HEAD when the update includes its reflog.
                if git(checkout, "symbolic-ref", "-q", "HEAD").stdout.strip() != branch:
                    raise Refusal(f"HEAD no longer names {branch}")
                # The index lock stays held until the branch moves (List 5889).
                with index_move.one_lock_move(checkout, tip) as private:
                    _ = good(git(checkout, "update-index", "--refresh", environment=private), "showrunner checkout")
                    _ = good(git(checkout, "read-tree", "-m", "-u", before, tip, environment=private),
                             "showrunner checkout")
                    try:
                        expect("commit\n", "commit")
                    except (OSError, Refusal):
                        if git(checkout, "rev-parse", "--verify", branch).stdout.strip() == before:
                            _ = good(git(checkout, "read-tree", "-m", "-u", tip, before, environment=private),
                                     "showrunner checkout")
                        raise
            finally:
                # Git aborts an open ref transaction at EOF.
                inputs.close()


def gate_merge_tests(production: GateProduction, commands: tuple[tuple[str, ...], ...]) -> tuple[tuple[str, ...], ...]:
    source = production.showrunner.checkout.resolve()

    def gate_word(word: str) -> str:
        option, equals, value = word.partition("=")
        path = Path(value if equals and not word.startswith("/") else word)
        if not path.is_relative_to(source):
            return word
        relative = f"./{path.relative_to(source)}"
        return f"{option}={relative}" if equals and not word.startswith("/") else relative

    return tuple(tuple(gate_word(word) for word in command) for command in commands)


def require_merge_test_programs(commands: tuple[tuple[str, ...], ...], checkout: Path) -> None:
    for command in commands:
        if command == checkpoint_gate.CHANGED_CRATES_AND_DEPENDENTS:
            continue
        program = command[0]
        located = checkout / program if "/" in program else shutil.which(program)
        if located is None or not (Path(located).is_file() and os.access(located, os.X_OK)):
            raise Refusal(f"Merge tests entry `{shlex.join(command)}` is not a command: {program} is neither on PATH "
                          + f"nor an executable file in {checkout}")


class WorkCheckout(NamedTuple):
    """A worktree that a unit made in the destination repo, when the unit's own worktree is in another repo."""
    path: Path
    branch: str


def _work_checkout(unit: str, main_checkout: Path, commit: str) -> WorkCheckout | None:
    """Find the made worktree of the unit in this repo whose branch holds the commit; any one when no commit is given."""
    for path in sorted(worktree_records.state_folder().glob("*.json")):
        try:
            made = worktree_records.read_record(path)
        except (OSError, ValueError):
            continue
        if made.owner != unit or made.stage is not worktree_records.MakeStage.DONE:
            continue
        checkout = Path(made.path)
        if not worktree_records.registered_checkout(checkout, main_checkout, made.branch):
            continue
        if commit and git(main_checkout, "merge-base", "--is-ancestor", commit, f"refs/heads/{made.branch}").returncode:
            continue
        return WorkCheckout(checkout, made.branch)
    return None


def _checkpoint_staff(production: Production, name: str, record: staff.StaffSnapshot, commit: str = ""
                      ) -> tuple[staff.StaffRow, staff.StaffRow | None, list[staff.StaffRow], Path, WorkCheckout | None]:
    """Find the unit of a row and the staff parent whose production records it.

    A unit of another production whose own worktree is in another repo can send a row from a worktree that it made
    in this repo. The row then merges as a row of this production (List 5805).
    """
    name = unit_names.name(name)
    rows = record.children(production.owner.id, "unit")
    selected = next((row for row in rows if row.name == name), None)
    selected = selected if selected is not None else unit_lookup.unit_row(name, record)
    try:
        main_checkout = worktree_records.main_checkout(production.checkout)
    except worktree_records.Refused as error:
        raise Refusal(str(error)) from error
    parent = None
    work = None
    if selected.parent != staff.ReportsTo(production.owner.id):
        parent = record.parent_of(selected)
        if parent is None or base_kind(parent.kind) != "showrunner":
            raise Refusal(f"unit {name}: staff parent is {parent.name if parent else 'unavailable'}; use that production")
        if worktree_in_repo(selected, main_checkout):
            rows.extend(record.children(parent.id, "unit"))
        elif (work := _work_checkout(name, main_checkout, commit)) is not None:
            parent = None
        else:
            raise Refusal(f"unit {name}: staff parent is {parent.name}, and the unit made no worktree in {main_checkout}"
                          + (f" whose branch holds {commit[:10]}" if commit else "") + "; use that production")
    if isinstance(selected.worktree, staff.RemovedWorktree):
        raise Refusal(f"unit {name} is not a staff unit of this production")
    return selected, parent, rows, main_checkout, work


def check_queued_checkpoint(unit: str, destination: str, branch: str, line: str) -> MergeRequest:
    """Check the unit, the destination and the commit of a queued row. This check reads no List item and no network."""
    record = staff.snapshot()
    production = read_production(destination, record)
    if (production.name, production.merge_branch) != (destination, branch):
        raise Refusal(f"The destination {destination} does not use merge branch {branch}.")
    _ = _checkpoint_staff(production, unit, record)
    request = _batch_request(line, "land line row", destination, "")
    checkout = request.production.checkout
    if not _has_commit(checkout, request.commit):
        raise Refusal(f"{request.commit[:10]} is not in {checkout}. The queue fetches origin/{request.unit.branch} "
                      + "before each claim.")
    return request


def validate_queued_checkpoint(unit: str, destination: str, branch: str, line: str, *,
                               list_item: str = "") -> tuple[str, ...]:
    """Check a queued row and resolve its List items once, for the row to save (List 2467 one source).

    The items come from the phase ID, the trailers, the merge message, the subjects, --list-item and the queue
    --item (list_item), with the conflict check. The claim, the group record and the publication read only the
    saved items.
    """
    from scripts.production import merge_records

    request = check_queued_checkpoint(unit, destination, branch, line)
    if list_item:
        if request.list_item and request.list_item != list_item:
            raise Refusal(f"The queue item {list_item} differs from --list-item {request.list_item}; "
                          + "send it again with one item.")
        request = request._replace(list_item=list_item)
    if isinstance(request.kind, (ShrinkCommit, AsBuiltCommit)):
        # A closing checkpoint outside its scope stays out of every group (List 2467 rule B).
        try:
            check_closing_scope(request, _unit_paths(request, changed_paths(request)))
        except checkpoint_gate.Stop as error:
            raise Refusal(f"{error.detail}; {error.message}") from error
    try:
        return request_items(request, branch)
    except merge_records.MergeRecordRefused as error:
        raise Refusal(str(error)) from error


def fetch_queued_commit(destination: str, line: str) -> str:
    """Fetch the unit branch of a queued row when the merge checkout lacks its commit; return why it failed.

    The queue calls this before it takes the queue lock. The fetch has a deadline.
    """
    try:
        request = _batch_request(line, "land line row", destination, "")
    except (Refusal, OSError, ValueError, staff.StaffRefused, staff.StaffUnreadable) as error:
        return str(error)
    checkout = request.production.checkout
    if _has_commit(checkout, request.commit):
        return ""
    try:
        fetched = change_review.git_step("-C", str(checkout), "fetch", "--no-prune", "--no-write-fetch-head", "origin",
                                         origin_refspec(request.unit.branch))
    except (change_review.ChangeReviewError, OSError) as error:
        return str(error)
    if not _has_commit(checkout, request.commit):
        # A later push can remove the commit from the branch. Its hash can still be on origin.
        try:
            _ = change_review.git_step("-C", str(checkout), "fetch", "--no-prune", "--no-write-fetch-head",
                                       "origin", request.commit)
        except (change_review.ChangeReviewError, OSError) as error:
            return str(error)
    if fetched.returncode and not _has_commit(checkout, request.commit):
        return f"git fetch origin {request.unit.branch}: {(fetched.stderr or fetched.stdout).strip()}"
    return ""


class _RequestUnits(NamedTuple):
    unit: Unit
    units: tuple[Unit | UnitUnavailable, ...]
    parent: Production | StaffParentIsDestination


def _staff_units(production: Production, name: str, record: staff.StaffSnapshot, commit: str) -> _RequestUnits:
    selected, parent, rows, main_checkout, work = _checkpoint_staff(production, name, record, commit)
    parent_production = read_production(parent) if parent is not None else StaffParentIsDestination()
    resolver = session_staff.RowResolver(record)
    unit = unit_from_row(selected, resolver)
    if isinstance(unit, UnitUnavailable):
        raise Refusal(f"unit {name}: {unit.reason}")
    if work is not None:
        unit = unit._replace(worktree=work.path, branch=work.branch)
    units = (unit, *(unit_from_row(row, resolver) for row in rows
                     if row.id != selected.id and worktree_in_repo(row, main_checkout)))
    return _RequestUnits(unit, units, parent_production)


def _finished_member_units(production: Production, name: str, record: staff.StaffSnapshot, commit: str) -> _RequestUnits:
    """The unit of a group member that merged or went back. The unit can retire while its group runs (List 5994)."""
    try:
        return _staff_units(production, name, record, commit)
    except (Refusal, staff.StaffRefused, staff.StaffUnreadable):
        return _RequestUnits(RetiredUnit.named(unit_names.name(name)), (), StaffParentIsDestination())


class _ProductionFault(Refusal):
    """The production document or its merge policy is not valid. The change is not the cause."""


def request_from(args: argparse.Namespace, *, finished: bool = False,
                 claim: land_queue.UrgentExecution | None = None) -> MergeRequest:
    mode = claim.kind if claim else land_queue.MergeKind.USUAL
    row = claim.row if claim else None
    if tests_after_merge(args) != (mode in (land_queue.MergeKind.BYPASS, land_queue.MergeKind.FIX)):
        raise Refusal("--tests-after-merge needs a matching open claim")
    record = staff.snapshot()
    try:
        production = read_production(cast(str, args.production), record)
        policy = read_merge_policy(production, daily_limit_scope(cast(str, getattr(args, "daily_limit_words", ""))),
                                   bypass=mode == land_queue.MergeKind.BYPASS)
    except Refusal as error:
        raise _ProductionFault(str(error)) from error
    name = cast(str, args.unit)
    read_units = _finished_member_units if finished else _staff_units
    unit, units, parent_production = read_units(production, name, record, cast(str, args.hash))
    if cast(bool, args.cancel_prior) and isinstance(policy.push, GitPush):
        raise Refusal("--cancel-prior applies only to Push: validate_and_push")
    if cast(bool, args.shrink) and cast(bool, args.as_built):
        raise Refusal("--shrink and --as-built are separate checkpoints")
    kind: CodeCheckpoint | ShrinkCommit | AsBuiltCommit = (
        ShrinkCommit() if cast(bool, args.shrink) else AsBuiltCommit() if cast(bool, args.as_built) else CodeCheckpoint())
    trial = cast(str | None, args.review_trial)
    if isinstance(kind, CodeCheckpoint) and not trial:
        raise Refusal("code checkpoint requires --review-trial")
    review_trial: ReviewTrial | NoReviewTrial = review_numbers(trial) if trial else NoReviewTrial()
    delivers = cast(str | None, args.delivers)
    if isinstance(kind, CodeCheckpoint) and (not delivers or not delivers.strip()):
        raise Refusal("code checkpoint requires --delivers")
    if delivers and ("\n" in delivers or "\r" in delivers):
        raise Refusal("--delivers must be one line")
    if not isinstance(kind, CodeCheckpoint) and delivers:
        raise Refusal("--delivers applies only to a code checkpoint")
    scratch = Path(cast(str | None, args.scratch) or os.environ.get("MERGE_CHECKPOINT_SCRATCH")
                   or tempfile.gettempdir()).expanduser()
    return MergeRequest(production, unit, cast(str, args.phase), cast(str, args.hash),
                        kind, policy.push, policy.promotion,
                        policy.merge_tests, policy.flakes, policy.flaky_tests, units, scratch,
                        tuple(cast(list[str], args.trailer)), review_trial, delivers or "",
                        cast(bool, args.cancel_prior), cast(str, args.started),
                        cast(str, args.regime), cast(int, args.holds), cast(int, args.merge_defects),
                        cast(str | None, args.excluded) or "", mode, record, parent_production,
                        list_item=cast(str | None, getattr(args, "list_item", None)),
                        order_row=row, items=tuple(row.get("items", ())) if row else (), test_error=policy.test_error)


class MergedCheckpoint(NamedTuple):
    unit: str
    phase: str
    commit: str


def merged_checkpoints(production: Production, *, record: staff.StaffSnapshot | None = None) -> tuple[MergedCheckpoint, ...]:
    """Git proves which recorded unit checkpoints reached the merge branch."""
    record = record if record is not None else staff.snapshot()
    units = {row.worktree.path.resolve(): row.name for row in record.children(production.owner.id, "unit")
             if not isinstance(row.worktree, staff.WorktreeUnfilled)}
    branches = (f"refs/heads/{production.merge_branch}", f"refs/remotes/origin/{production.merge_branch}")
    refs = good(git(production.checkout, "show-ref", "--", *branches), "ancestry")
    tips = [sha for sha, ref in (line.split(" ", 1) for line in refs.splitlines()) if ref in branches]
    if not tips:
        raise checkpoint_gate.Stop("ancestry", "failed", f"no local or origin ref for {production.merge_branch}",
                                   "the showrunner will inspect the merge branch")
    commits = good(git(production.checkout, "rev-list", "--reverse", "--topo-order", *tips, "--"),
                   "ancestry").splitlines()
    ancestors = set(commits)
    found: dict[str, MergedCheckpoint] = {}
    for event in progress_history.events_for_worktrees(tuple(units), frozenset({"checkpoint"})):
        commit, phase = event.get("checkpoint_commit"), event.get("phase_id")
        if isinstance(commit, str) and isinstance(phase, str) and commit in ancestors:
            found[commit] = MergedCheckpoint(units[Path(str(event["working_dir"]))], phase, commit)
    return tuple(found[commit] for commit in commits if commit in found)


def origin_refspec(branch: str) -> str:
    return f"+refs/heads/{branch}:refs/remotes/origin/{branch}"


def remove_origin_blockers(checkout: Path, output: str, heads: set[str]) -> bool:
    """Remove only stale tracking refs that conflict with a rejected destination."""
    prefix = "refs/remotes/origin/"
    rejected = {fields[3].removeprefix(prefix) for line in output.splitlines()
                if line.startswith("! ") and len(fields := line.split()) == 4 and fields[3].startswith(prefix)}
    rejected.intersection_update(heads)
    if not rejected:
        return False
    refs = good(git(checkout, "for-each-ref", "--format=%(refname) %(objectname) %(symref)", prefix), "ancestry")
    removed = False
    for line in refs.splitlines():
        fields = line.split()
        if len(fields) != 2:  # Keep symbolic refs such as origin/HEAD.
            continue
        ref, old = fields
        branch = ref.removeprefix(prefix)
        if branch not in heads and any(name.startswith(branch + "/") or branch.startswith(name + "/")
                                       for name in rejected):
            _ = good(git(checkout, "update-ref", "--no-deref", "-d", ref, old), "ancestry")
            removed = True
    return removed


def fetch_origin_heads(checkout: Path, *flags: str, branches: Sequence[str] = ("*",),
                       required: Sequence[str] = ()) -> str:
    """Fetch explicit destinations together. A missing unit branch can have a phase branch instead."""
    command = ("fetch", "--no-prune", "--porcelain", *flags, "origin")
    fetched = git(checkout, *command, *map(origin_refspec, branches))
    if fetched.returncode:
        listing = good(git(checkout, "ls-remote", "--heads", "origin"), "ancestry")
        heads = {line.split("\trefs/heads/", 1)[1] for line in listing.splitlines() if "\trefs/heads/" in line}
        if heads.issuperset(required):
            present = [branch for branch in branches if branch == "*" or branch in heads]
            if not present:
                return ""
            if len(present) != len(branches):
                fetched = git(checkout, *command, *map(origin_refspec, present))
            if fetched.returncode and remove_origin_blockers(checkout, fetched.stdout, heads):
                fetched = git(checkout, *command, *map(origin_refspec, present))
    _ = good(fetched, "ancestry")
    return fetched.stdout


def on_origin(request: MergeRequest) -> str | None:
    """Find an origin branch holding the checkpoint, trying the unit branch first."""
    checkout = request.production.checkout
    try:
        unit_tip = land_main.remote_branch_commit(checkout, "origin", request.unit.branch)
    except land_main.RemoteBranchMissing:
        pass
    except land_main.LandError as error:
        raise checkpoint_gate.Stop("ancestry", "failed", str(error),
                                   "the showrunner will inspect the failed command") from error
    else:
        if git(checkout, "merge-base", "--is-ancestor", request.commit, unit_tip).returncode == 0:
            return f"origin/{request.unit.branch}"
    fetched = fetch_origin_heads(checkout, "--verbose")
    advertised = {fields[2]: fields[1] for line in fetched.splitlines()
                  if line[:1] in (" ", "+", "*", "=") and len(fields := line[1:].split()) == 3
                  and fields[2].startswith("refs/remotes/origin/")}
    refs = good(git(checkout, "for-each-ref", "--contains", request.commit,
                    "--format=%(refname) %(objectname) %(symref)", "refs/remotes/origin/"), "ancestry")
    for line in refs.splitlines():
        fields = line.split()
        if len(fields) == 2 and advertised.get(fields[0]) == fields[1]:
            return fields[0].removeprefix("refs/remotes/")
    return None


def merged(request: MergeRequest) -> bool:
    """Whether the production's merge branch already contains the checkpoint."""
    return git(request.production.checkout, "merge-base", "--is-ancestor", request.commit,
               merge_tip_ref(request.production)).returncode == 0


def check_closing_ancestry(request: MergeRequest) -> None:
    checkout = request.production.checkout
    run_git = partial(git, checkout)
    _ = good(run_git("fetch", "origin", "+refs/heads/main:refs/remotes/origin/main"), "ancestry")
    main_tip = good(run_git("rev-parse", "--verify", "refs/remotes/origin/main^{commit}"), "ancestry")
    closing = good(run_git("rev-list", "--first-parent", "--no-merges", "-n", "1", request.commit), "ancestry")
    unmerged = good(run_git("rev-list", "--reverse", "--topo-order", "--no-merges",
                            "--no-commit-header", "--format=%H %P",
                            f"{merge_tip_ref(request.production)}..{request.commit}", f"^{main_tip}"), "ancestry")
    candidates = [line.split() for line in unmerged.splitlines()]
    pending = [row for row in candidates if row[0] != closing]
    if not pending:
        return
    commit = pending[0][0]
    try:
        target = git_merge_tree.prepare_target(run_git, main_tip)
        with cancellation.deferred_stops():
            for commit, *parents in pending:
                cancellation.check()
                if not parents or not git_merge_tree.leaves_target_unchanged(
                        run_git, commit, target, merge_base=parents[0]):
                    break
            else:
                return
    except OSError as error:
        raise checkpoint_gate.Stop("ancestry", "failed", f"{commit} against origin/main ({main_tip}): {error}",
                                   "the showrunner will inspect the failed command") from error
    subject = good(run_git("show", "-s", "--format=%s", commit), "ancestry")
    kind = "shrink" if isinstance(request.kind, ShrinkCommit) else "as-built"
    raise checkpoint_gate.Stop("ancestry", "held", f"unmerged commit {commit[:12]}: {subject}",
                               f"wait for {commit[:12]} to merge, then resend the {kind}")


def ancestry(request: MergeRequest) -> bool:
    origin_branch = on_origin(request)
    if origin_branch is None:
        raise checkpoint_gate.Stop("ancestry", "held", "commit is not on origin",
                   "push your branch to origin and resend the checkpoint")
    already = merged(request)
    if not isinstance(request.kind, CodeCheckpoint):
        check_closing_ancestry(request)
    checkpoint_gate.report("ancestry", "ok", f"checkpoint exists and is on {origin_branch}" +
           ("; already merged" if already else ""))
    return already


def checkpoint_work_branch(request: MergeRequest, *, already_merged: bool) -> str:
    """Save the recorded source branch before this checkpoint can reach the merge branch."""
    checkout = request.production.checkout
    run = partial(git, checkout, "--no-replace-objects")
    try:
        path = checkpoint_record_path(request.production,
                                      f"checkpoint-sources/{request.unit.staff_id}/{request.commit}", "branch")
        try:
            saved = path.read_text(encoding="utf-8").removesuffix("\n")
        except FileNotFoundError:
            pass
        else:
            return saved if saved and not run("check-ref-format", f"refs/heads/{saved}").returncode else ""
        if already_merged:
            return ""

        row = request.staff_record.by_id(request.unit.staff_id) if request.staff_record is not None else None
        override = None
        if row is not None and isinstance(row.run, staff.OpenRun):
            directory = phase_reservation.phase_directory(row.run.path, request.phase)
            override = phase_reservation.phase_worktree_override(directory)
            if override is None and is_test_kind(row.kind):
                override = phase_reservation.retained_phase_checkout(row, request.phase)
        if override is not None:
            trees = (override,)
        else:
            phase_tree = build_folders.worktree_path(build_folders.repo_word(checkout), request.unit.name,
                                                     f"p{request.phase}")
            trees = (phase_tree, request.unit.worktree)
        repo = worktree_records.main_checkout(checkout)
        with cancellation.deferred_stops():
            for tree in trees:
                cancellation.check()
                record = cancellation.interruptible(partial(worktree_records.checkout_record, tree))
                if (record is None or record.stage is not worktree_records.MakeStage.DONE
                        or record.owner != request.unit.name or Path(record.repo).resolve() != repo):
                    continue
                ref = f"refs/heads/{record.branch}"
                if run("check-ref-format", ref).returncode:
                    return ""
                tip = merged_branch.origin_tip(run, ref)
                if not tip:
                    continue
                merged_branch.require_commit(run, tip)
                if merged_branch.is_ancestor(run, request.commit, tip):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    write_text_atomic(path, record.branch + "\n")
                    return record.branch
    except (checkpoint_gate.Stop, OSError, ValueError, conf.Unusable, worktree_records.Refused,
            subprocess.SubprocessError):
        pass
    return ""


def delete_landed_branch(request: MergeRequest, branch: str, published: CheckpointPublication, pushed_tip: str) -> None:
    """Remove refs whose tips contain the checkpoint and are on main."""
    if isinstance(published, promotion.PublishedMain):
        main_publication = published.sha
    elif promotion.is_main_branch(request.production.merge_branch):
        main_publication = pushed_tip
    else:
        return

    if not branch:
        checkpoint_gate.report("branch", "kept", "the submitted work branch is unknown")
        return

    def keep(reason: str) -> None:
        checkpoint_gate.report("branch", "kept", f"{branch}: {' '.join(reason.splitlines())}")

    try:
        checkout = request.production.checkout
        ref = f"refs/heads/{branch}"
        if branch == "main":
            keep("main is long-lived")
            return
        if branch == request.unit.branch:
            keep(f"{request.unit.name} uses this unit branch")
            return
        run = partial(git, checkout, "--no-replace-objects")
        evidence = merged_branch.read_cleanup_tips(run, branch)
        tips = evidence.branches
        if not (commits := evidence.commits()):
            return
        replacements = [source for source, tip in commits
                        if not merged_branch.is_ancestor(run, request.commit, tip)]
        if replacements:
            keep(f"the submitted checkpoint is absent from the branch ({', '.join(replacements)})")
            return
        merged_branch.require_on_main(run, evidence, publication=main_publication)

        def protection() -> str:
            return production_doc.origin_ref_protection(ref) or worktrees.branch_keep_reason(
                checkout, branch, staff.authority_snapshot())

        if reason := protection():
            keep(reason)
            return
        local_tip = tips.local.commit if isinstance(tips.local, merged_branch.PresentTip) else ""
        origin_tip = evidence.push_tip.commit if isinstance(evidence.push_tip, merged_branch.PresentTip) else ""
        if origin_tip:
            if merged_branch.local_tip(run, ref) != local_tip:
                keep("the local tip changed during cleanup")
                return
            result = origin_deletion.delete(checkout, "origin", ref, origin_tip, expected_push_url=evidence.push_url)
            if isinstance(result, origin_deletion.Kept):
                keep(result.reason)
                return
            if isinstance(result, origin_deletion.Deleted):
                checkpoint_gate.report("branch", "deleted", f"origin/{branch}")
        if local_tip:
            if origin_tip and (reason := protection()):
                keep(reason)
                return
            _ = good(run("update-ref", "--no-deref", "-d", ref, local_tip), "branch")
            checkpoint_gate.report("branch", "deleted", f"local {branch}")
    except (checkpoint_gate.Stop, OSError, ValueError, Refusal, staff.StaffRefused,
            subprocess.SubprocessError, worktree_records.Refused) as error:
        keep(str(error))


class _MachineHold(checkpoint_gate.Stop):
    """A held stop that comes from the merge checkout or the record store, not from the row."""


def _row_refusal(error: checkpoint_gate.Stop) -> bool:
    """List 2467 rule 2: a held stop for one row refuses that row, unless the code marks it as a machine fault.

    A failed stop is a machine or tool failure, and so is a _MachineHold. Both hold the group.
    """
    return error.state == "held" and not isinstance(error, _MachineHold)


class _CheckoutConflict(checkpoint_gate.Stop):
    """A held stop from an open merge or from live files. A group returns the row; an order keeps its claim."""


class _MergeInputRefused(checkpoint_gate.Stop):
    """The checkpoint input is refused: no List item, an item conflict, no review line or a closing scope fault.

    In a merge group the row returns alone and the other rows continue (List 2467 rule B). A machine or tool
    failure stays a plain checkpoint_gate.Stop and holds the group.
    """


def change_review_commits(request: MergeRequest) -> list[change_review.Commit]:
    """Check review lines and count selected commits with valid lines."""
    previous = merge_tip_ref(request.production)
    try:
        commits = change_review.unit_commits(request.production.checkout, request.commit, previous,
                                             request.production.merge_branch)
    except change_review.MergeLinesRefused as error:
        # A unit input fault returns this row alone; the other rows continue (List 2467, astra P1-5).
        raise _MergeInputRefused("change review", "held", str(error), change_review.HELD_NEXT_STEP) from error
    except change_review.ChangeReviewError as error:
        raise checkpoint_gate.Stop("change review", "failed", str(error), "the showrunner will inspect the failed command") from error
    if refused := change_review.missing(commits):
        raise _MergeInputRefused("change review", "held", change_review.refusal_summary(refused),
                                 change_review.HELD_NEXT_STEP)
    selected = [commit for commit in change_review.review_commits(commits)
                if (lines := change_review.entries(commit.message))
                and not any(isinstance(line, change_review.Malformed) for line in lines)]
    checkpoint_gate.report("change review", "ok", f"{len(selected)} unit commit(s) carry their {change_review.TRAILER} lines")
    return commits


# The checkpoint records and MERGE_HEAD belong to the worktree. Read their contents on each use.
_CHECKOUT_DIRS = ContextVar[dict[Path, Path] | None]("checkpoint_git_dirs", default=None)


@contextmanager
def _checkout_directories() -> Generator[None]:
    token = _CHECKOUT_DIRS.set({})
    try:
        yield
    finally:
        _CHECKOUT_DIRS.reset(token)


def _checkout_git_dir(checkout: Path, step: str) -> Path:
    directories = _CHECKOUT_DIRS.get()
    key = checkout.absolute()
    if directories is not None and key in directories:
        return directories[key]
    directory = Path(good(git(checkout, "rev-parse", "--absolute-git-dir"), step))
    if directories is not None:
        directories[key] = directory
    return directory


def git_record_path(checkout: Path, relative: str, step: str) -> Path:
    return _checkout_git_dir(checkout, step) / relative


def checkpoint_step_record(checkout: Path, merge_head: str, step: str) -> Path:
    return git_record_path(checkout, f"checkpoint-completed/{merge_head}/{step}", step)


def checkpoint_record_path(production: ProductionDocument, relative: str, step: str) -> Path:
    """Use an existing record in its original checkout."""
    checkout = showrunner_checkout(production)
    current = git_record_path(checkout, relative, step)
    if current.exists() or isinstance(production.enrolled_main, production_doc.LegacyProduction):
        return current
    main = production.enrolled_main
    previous = git_record_path(main, relative, step)
    return previous if previous.exists() else current


def production_checkpoint_step_record(production: ProductionDocument, merge_head: str, step: str) -> Path:
    return checkpoint_record_path(production, f"checkpoint-completed/{merge_head}/{step}", step)


def record_publication_changes(production: ProductionDocument, *, report_unchanged: bool = True,
                               record: staff.StaffSnapshot | None = None,
                               review_docs: tuple[Path, ...] = (),
                               known_producer: change_review.KnownMergeProducer | change_review.UnknownProducer = change_review.UNKNOWN_PRODUCER) -> None:
    """Scan the destination branch after promotion and route rows by producer."""
    for review_list in _publication_list(review_docs or (production.doc,), record, report_unchanged):
        _ = _write_publication_changes(production.checkout, production.doc, production.merge_branch, review_list.path,
                                       report_unchanged, record, known_producer)


PUBLICATION_RETRY = "nothing to resend: the merge is on main, and the next merge run publishes the missing review rows"


def _publication_failure(production: ProductionDocument, review_docs: tuple[Path, ...],
                         record: staff.StaffSnapshot | None, reason: str) -> checkpoint_gate.Stop:
    paths: set[Path] = set()
    for source in (*review_docs, production.doc):
        try:
            path = change_review.list_path(source, record=record)
        except (OSError, ValueError, change_review.ChangeReviewError):
            continue
        if path is not None:
            paths.add(path)
    targets = ", ".join(str(path) for path in sorted(paths)) or f"the Change review line in {production.doc}"
    # Publication runs after promotion, so the merge is already on main: a resend would find nothing to merge.
    return checkpoint_gate.Stop("change review", "failed", f"{targets}: {reason}", PUBLICATION_RETRY)


def _report_publisher_output(stream: IO[str], destination: IO[str]) -> bool:
    """Print the publisher output without its OWN_MERGES_PUBLISHED line; return whether that line was there."""
    _ = stream.seek(0)
    marker = f"change review: ok — {OWN_MERGES_PUBLISHED}\n"
    text = stream.read()
    if shown := text.replace(marker, ""):
        print(shown, end="", file=destination, flush=True)
    return marker in text


def _run_review_publisher(command: list[str], snapshot: str, descriptors: tuple[int, ...], timeout: int) -> str:
    """Return the failure detail after reporting the publisher output."""
    with (tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as payload,
          tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") as output,
          tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") as errors):
        _ = payload.write(snapshot)
        _ = payload.seek(0)
        child = subprocess.Popen(command, stdin=payload, stdout=output, stderr=errors, text=True,
                                 start_new_session=True, pass_fds=descriptors)
        failure = ""
        late = False
        try:
            with process_group.watch_group_leader_exit(child) as await_exit:
                await_exit(timeout)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                process_group.send_process_group(child.pid, signal.SIGKILL)
            late = True
            failure = f"publication exceeded its {timeout}-second deadline"
        finally:
            process_group.stop_process_group(child)
        published = _report_publisher_output(output, sys.stdout)
        _ = _report_publisher_output(errors, sys.stderr)
        if late and published:
            step_report.report("change review", "warning",
                               f"publication passed its {timeout}-second deadline after the merges of this run "
                               + "were published; the next merge run reads the older merges")
            return ""
        return failure or (f"publication exited {child.returncode}" if child.returncode else "")


# List 2607: the scan starts no new merge after this share of the publication deadline. The rest of the
# deadline commits the lists and saves the scan record, so a stopped scan keeps its progress.
SCAN_SHARE = 0.5


def publish_review_after_promotion(production: ProductionDocument, *, report_unchanged: bool = True,
                                   record: staff.StaffSnapshot | None = None, review_docs: tuple[Path, ...] = (),
                                   known_producer: change_review.KnownMergeProducer | change_review.UnknownProducer = change_review.UNKNOWN_PRODUCER,
                                   published: Iterable[str] = ()) -> None:
    """Run the writer from one installed revision after promotion.

    published names the merges of this run. The scan reads them even after its time limit, so each change of
    this run gets its entry in this run (astra P1-2).
    """
    args = [str(production.checkout), str(production.doc), production.merge_branch]
    if not report_unchanged:
        args.append("--quiet")
    if isinstance(known_producer, change_review.KnownMergeProducer):
        args.extend(("--producer", known_producer.merge, known_producer.producer))
    if record is not None and record.production:
        args.append("--production-staff")
    for source in review_docs:
        args.extend(("--review-doc", str(source)))
    required = (*published, known_producer.merge) if isinstance(known_producer, change_review.KnownMergeProducer) else published
    for merge in dict.fromkeys(required):
        args.extend(("--require-merge", merge))
    script = code_pin.CODE_ROOT / "scripts/production/merge_checkpoint.py"
    failure = ""
    try:
        settings = conf.read_or_repository("merge_checkpoint", missing_keys_from_repository=True)
        timeout = settings.whole("review_publication_timeout_seconds")
        args.extend(("--scan-seconds", str(timeout * SCAN_SHARE)))
        with gate.hold_checkout_code(fcntl.LOCK_SH) as code_lock, cancellation.deferred_stops():
            descriptors = (*main_push_lock.held_merge_lock_fds(), code_lock)
            # Keep SIGTERM blocked until the publisher has its snapshot and reports its result.
            mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
            try:
                command = [sys.executable, "-I", "-B", str(script), "--publish-review", *args]
                failure = _run_review_publisher(command, record.encode() if record is not None else "", descriptors,
                                                timeout)
            except OSError as error:
                failure = f"could not run publication: {error}"
            finally:
                _ = signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        if failure:
            raise _publication_failure(production, review_docs, record, failure)
    except BatchStopped:
        if failure:
            error = _publication_failure(production, review_docs, record, failure)
            # The merge is on main, so the report keeps the retry words of the failure.
            checkpoint_gate.report(error.step, error.state, f"{error.detail}; {error.message}".replace("\n", "; "))
        raise
    except (OSError, conf.Unusable) as error:
        raise _publication_failure(production, review_docs, record, f"could not run publication: {error}") from error


def merge_paths(checkout: Path, base: str, tip: str) -> tuple[str, ...]:
    """The paths a merge of `tip` into `base` changes. A three-dot diff picks one merge base, so after a
    criss-cross merge it also lists paths `base` already holds; the merged tree does not. A conflicted
    merge still writes a tree, with the conflicted paths in it, and the conflicts step holds that merge."""
    tree = git(checkout, "merge-tree", "--write-tree", base, tip)
    if tree.returncode not in (0, 1):
        _ = good(tree, "scope")
    output = good(git(checkout, "diff", "--name-only", "--no-renames", base, tree.stdout.split("\n", 1)[0].strip()), "scope")
    return tuple(line for line in output.splitlines() if line)


def changed_paths(request: MergeRequest, base: str = "") -> tuple[str, ...]:
    """The paths the checkpoint changes from `base`, by default the merge branch's tip."""
    return merge_paths(request.production.checkout, base or merge_tip_ref(request.production), request.commit)


def docs_only_paths(checkout: Path, checkpoints: Iterable[tuple[str, str]],
                    merge_tests: tuple[tuple[str, ...], ...]) -> frozenset[str]:
    """Read each checkpoint's own paths from Git before main joins the merge.

    A path counts when it is a regular Markdown file under docs/ or a README.md, and no test file names it.
    """
    # Rust sources can include Markdown. Let the crate rule select the tests.
    if checkpoint_gate.CHANGED_CRATES_AND_DEPENDENTS in merge_tests:
        return frozenset()
    paths: set[str] = set()
    for checkpoint, parent in checkpoints:
        row_paths: set[str] = set()
        result = git(checkout, "merge-base", "--all", parent, checkpoint)
        if result.returncode == 1:
            return frozenset()
        bases = good(result, "test")
        for base in bases.splitlines():
            try:
                diff = git(checkout, "diff", "--raw", "--no-renames", "--ignore-submodules=none", "-z",
                           base, checkpoint, "--")
            except UnicodeDecodeError:
                return frozenset()
            _ = good(diff, "test")
            fields = diff.stdout.split("\0")[:-1]
            for modes, path in zip(fields[::2], fields[1::2], strict=True):
                if (not path.endswith(".md") or not (path.startswith("docs/") or Path(path).name == "README.md")
                        or any(mode not in ("000000", "100644", "100755") for mode in modes[1:].split()[:2])):
                    return frozenset()
                row_paths.add(path)
        if not row_paths or _tests_name_paths(checkout, (checkpoint, parent), row_paths):
            return frozenset()
        paths.update(row_paths)
    return frozenset(paths)


def _tests_name_paths(checkout: Path, trees: tuple[str, ...], paths: Iterable[str]) -> bool:
    """Tell if a test file in either tree names one of the paths; such a file is test input, not a document."""
    patterns = [argument for path in sorted(paths) for argument in ("-e", path)]
    result = git(checkout, "grep", "-l", "-F", *patterns, *trees, "--", "*test*.py")
    if result.returncode == 1:
        return False
    _ = good(result, "test")
    return True


def checkpoint_test_selection(rows: Iterable[tuple[MergeRequest, str]]) -> tuple[frozenset[str], tuple[MergeRequest, ...]]:
    """Return the document paths and the rows that require the gate. Shrink and as-built rows never run tests."""
    docs_paths: set[str] = set()
    gate_rows: list[MergeRequest] = []
    for row, parent in rows:
        if not isinstance(row.kind, CodeCheckpoint):
            continue
        paths = docs_only_paths(row.production.checkout, ((row.commit, parent),), row.merge_tests)
        if paths:
            docs_paths.update(paths)
        else:
            gate_rows.append(row)
    return frozenset(docs_paths), tuple(gate_rows)


def report_docs_tests_skipped(paths: frozenset[str]) -> None:
    if not paths:
        checkpoint_gate.report("test", "ok", "shrink and as-built have no package tests")
        return
    noun = "file" if len(paths) == 1 else "files"
    checkpoint_gate.report("test", "skipped", f"docs-only ({len(paths)} Markdown {noun})")


def _origin_merge_refs(request: MergeRequest) -> list[str]:
    return list(dict.fromkeys([
        f"origin/{request.production.merge_branch}",
        *change_review.reviewed_merge_refs(request.production.checkout, change_review.registered_productions),
    ]))


def _unit_paths(request: MergeRequest, paths: tuple[str, ...]) -> tuple[str, ...]:
    """Keep paths absent at an origin merge base or changed from every base that contains them."""
    if not paths:
        return ()
    own = set(paths)
    for ref in _origin_merge_refs(request):
        try:
            base = git(request.production.checkout, "merge-base", ref, request.commit)
            if base.returncode:
                continue
            changed = git(request.production.checkout, "diff", "--name-only", "--no-renames", "-z",
                          base.stdout.strip(), request.commit, "--", *paths)
            present = git(request.production.checkout, "ls-tree", "--name-only", "-r", "-z",
                          base.stdout.strip(), "--", *paths)
            if changed.returncode or present.returncode:
                continue
        except OSError:
            continue
        unchanged = set(present.stdout.split("\0")) - set(changed.stdout.split("\0"))
        own.difference_update(unchanged)
    return tuple(path for path in paths if path in own)


def _plan_folder(plan: Path) -> Path:
    """The folder of the unit's plans. The as-built step can point the plan at an as-built doc; the plans
    then live beside that as-built folder: docs/plans for docs/as-built, docs/<crate> for docs/<crate>/as-built."""
    folder = plan.parent
    if folder.name != "as-built":
        return folder
    return Path("docs/plans") if folder.parent == Path("docs") else folder.parent


def checkpoint_plan(request: MergeRequest) -> Path:
    """Use a closing item's subject slug or retain the configured plan."""
    plan = request.unit.plan
    configured_path = (plan if isinstance(plan, Path) else
                       Path("standby" if isinstance(plan, unit_config.StandbyPlan) else "permanent"))
    if isinstance(request.kind, CodeCheckpoint):
        return configured_path
    subject = good(git(request.production.checkout, "show", "-s", "--format=%s", request.commit), "scope")
    pattern = (r"shrink\(([^()/\\]+)\): phase \S+ — .+" if isinstance(request.kind, ShrinkCommit)
               else r"docs\(([^()/\\]+)\): as-built")
    match = re.fullmatch(pattern, subject)
    if not match:
        return configured_path
    folder = _plan_folder(plan) if isinstance(plan, Path) and not plan.is_absolute() else Path("docs/plans")
    return folder / (match[1] + ".md")


def _shrink_leaves_main_unchanged(request: MergeRequest) -> bool:
    run_git = partial(git, request.production.checkout)
    _, *parents = good(run_git("rev-list", "--parents", "-n", "1", request.commit), "scope").split()
    if not parents:
        return False
    try:
        return git_merge_tree.leaves_target_unchanged(
            run_git, request.commit, "refs/remotes/origin/main", merge_base=parents[0])
    except OSError as error:
        raise checkpoint_gate.Stop("scope", "failed", f"{request.commit} against origin/main: {error}",
                                   "the showrunner will inspect the failed command") from error


def scope(request: MergeRequest, paths: tuple[str, ...]) -> tuple[str, ...]:
    staged = good(git(request.production.checkout, "diff", "--cached", "--name-only"), "scope")
    if staged:
        raise _MachineHold("scope", "held", f"staged paths in merge checkout: {staged.replace(chr(10), ', ')}",
                   "the showrunner will clear unrelated staged paths, then rerun the checkpoint")
    own_paths = _unit_paths(request, paths)
    imported = len(paths) - len(own_paths)
    check_closing_scope(request, own_paths)
    checkpoint_gate.report("scope", "ok", f"{len(own_paths)} changed paths"
           + (f"; {imported} came from origin merge branches" if imported else ""))
    return own_paths


def check_closing_scope(request: MergeRequest, paths: tuple[str, ...]) -> None:
    """Refuse a shrink or as-built checkpoint whose own paths break its scope rule. Raise checkpoint_gate.Stop."""
    if isinstance(request.kind, ShrinkCommit):
        plan = checkpoint_plan(request).as_posix()
        next_items = str(Path(plan).with_name(Path(plan).stem + "-next.md"))
        unexpected = [path for path in paths if path not in (plan, next_items)]
        if unexpected or (plan not in paths and (paths or not _shrink_leaves_main_unchanged(request))):
            raise _MergeInputRefused("scope", "held", f"shrink paths must be {plan} and optional {next_items}; got {', '.join(paths)}",
                       "commit only the plan doc and its next-items file, then resend the shrink")
    elif isinstance(request.kind, AsBuiltCommit):
        plan = checkpoint_plan(request).as_posix()
        unexpected = [path for path in paths if not path.endswith(".md")]
        if unexpected or plan not in paths:
            plan_exists = bool(good(git(request.production.checkout, "ls-tree", "--name-only",
                                        merge_tip_ref(request.production), "--", plan), "scope"))
            if plan_exists or unexpected or any(PurePosixPath(path).parent != PurePosixPath("docs/as-built")
                                                for path in paths):
                rule = (f"an as-built commit carries only docs and must change or delete {plan}; " if plan_exists
                        else f"an as-built commit without {plan} on the merge branch allows only docs/as-built/*.md; ")
                raise _MergeInputRefused("scope", "held", rule
                           + f"got {', '.join(paths)}",
                           "commit only the as-built docs" + (" and the plan's deletion" if plan_exists else "")
                           + ", then resend the as-built")


def conflicts(request: MergeRequest) -> None:
    checkout = request.production.checkout
    result = git(checkout, "merge-tree", "--write-tree", "--name-only", "HEAD", request.commit)
    if result.returncode:
        if result.returncode == 1:
            raise checkpoint_gate.Stop("conflicts", "held", "conflict: " + failure_detail(result),
                       "merge the merge branch on your unit branch, resolve conflicts, and send a new hash")
        raise checkpoint_gate.Stop("conflicts", "failed", result.stderr.strip() or f"merge-tree exit {result.returncode}",
                   "the showrunner will inspect the merge-tree failure")
    require_live_files_clear(showrunner_checkout(request.production), result.stdout.splitlines()[0], "merge")
    checkpoint_gate.report("conflicts", "ok", "merge tree is clean")


def other_units(request: MergeRequest, paths: tuple[str, ...]) -> None:
    if len(request.units) == 1:
        checkpoint_gate.report("other units", "ok", "no other units")
        return
    for unit in request.units:
        if unit == request.unit:
            continue
        if isinstance(unit, UnitUnavailable):
            checkpoint_gate.report("other units", "unavailable", f"{unit.name}: {unit.reason}")
            continue
        diff = git(request.production.checkout, "diff", "--name-only",
                   f"{merge_tip_ref(request.production)}...{unit.branch}")
        branch_paths: set[str] = set(diff.stdout.splitlines()) if diff.returncode == 0 else set()
        status = git(unit.worktree, "status", "--short")
        worktree_paths = {line[3:] for line in status.stdout.splitlines() if len(line) >= 4}
        overlap = sorted(set(paths) & (branch_paths | worktree_paths))
        checkpoint_gate.report("other units", "ok", f"{unit.name}: {', '.join(overlap) if overlap else 'no overlap'}")


def into(path: PurePath, branch: str, why: str, unblocks: str) -> None:
    print(f"into: {path} ({branch}) — {why}; unblocks: {unblocks}", flush=True)


def checkpoint_merge_target(commit: str, branch: str) -> str:
    return f" ({commit[:7]}) into {branch}"


def merge_subject(request: MergeRequest) -> str:
    kind = (" shrink" if isinstance(request.kind, ShrinkCommit) else " as-built" if isinstance(request.kind, AsBuiltCommit)
            else "")
    return (f"Merge {request.unit.name} phase {request.phase}{kind}"
            + checkpoint_merge_target(request.commit, request.production.merge_branch))


def merge_message(request: MergeRequest) -> str:
    """The merge commit message before the List item trailer."""
    message = merge_subject(request) + "\n\n" + ("Phase plan shrink." if isinstance(request.kind, ShrinkCommit)
                                                  else "Closing as-built docs." if isinstance(request.kind, AsBuiltCommit)
                                                  else request.delivers)
    return message + ("\n\n" + "\n".join(request.trailer) if request.trailer else "")


def _has_commit(checkout: Path, commit: str) -> bool:
    return git(checkout, "cat-file", "-e", f"{commit}^{{commit}}").returncode == 0


def request_items(request: MergeRequest, base: str) -> tuple[str, ...]:
    """The List items of a checkpoint merge into base. Raise MergeRecordRefused when they are not clear."""
    from scripts.production import merge_records

    return merge_records.delivery_items(request.production.checkout, merge_records.DeliveryKind.MERGE, request.commit,
                                        base, phase=request.phase, subject=merge_message(request),
                                        list_item=request.list_item)


def own_request_items(request: MergeRequest, base: str, items: Sequence[str], *, merge_head: str = "") -> tuple[str, ...]:
    """The saved items that a request or its own work names, without the items of joined rows."""
    from scripts.production import merge_records

    production = request.production
    return merge_records.own_items(production.checkout, request.commit, base, items, merge=merge_head,
                                   list_item=request.list_item, merge_message=merge_message(request),
                                   queued=land_queue.queued_commits(production.name, production.merge_branch))


def item_trailers(message: str, items: Sequence[str]) -> str:
    """Add a trailer for each resolved item, so the delivery record keeps the whole checked set."""
    lines = message.splitlines()
    added = [line for item in items if (line := f"{change_review.WORK_ITEM_TRAILER}: {item}") not in lines]
    return message + ("\n\n" + "\n".join(added) if added else "")


def merged_checkpoint(request: MergeRequest) -> str:
    return merge_evidence(request.production, request.commit)


class NoBatchDrop(NamedTuple):
    pass


class DroppedBatchCheckpoint(NamedTuple):
    commit: str
    detail: str = ""


NO_BATCH_DROP = NoBatchDrop()


@dataclass
class BatchGateRun:
    production: ProductionDocument
    start_tip: str
    expected_tip: str
    published_tip: str
    record: BatchResumeRecord
    legacy_exclusion: DroppedBatchCheckpoint | NoBatchDrop = NO_BATCH_DROP

    def finish_merge(self, tip: str) -> None:
        self.expected_tip = tip


class NoBatchGateRun(NamedTuple):
    pass


NO_BATCH_GATE_RUN = NoBatchGateRun()


def _report_run_folders(work: phase_reservation.CheckpointWork, commit: str, folders: tuple[Path, ...]) -> None:
    """Say that the release can miss the reservation, because the history names no single run folder."""
    reservations: list[str] = []
    for folder in folders:
        with suppress(OSError, ValueError, recorder_snapshot.OldRecorderState):
            reservations.append(phase_reservation.recorded_reservation(
                phase_reservation.phase_directory(folder, work.phase)))
    found = ("folders with this run: " + ", ".join(map(str, folders)) if folders
             else "no run root and no unit folder holds this run")
    checkpoint_gate.report("record", "warning", f"phase {work.phase}, checkpoint {commit[:7]}: reservation "
                           + (", ".join(sorted(set(filter(None, reservations)))) or "unknown")
                           + f" can stay active; searched {work.run}; {found}")


def _checkpoint_work(request: MergeRequest, owner: staff.StaffRow, *,
                     report_folders: bool = False) -> phase_reservation.CheckpointWork | None:
    from scripts.direct import plan_history

    checkout = request.production.checkout
    commit = phase_reservation.commit_id(checkout, request.commit)
    history = plan_history.history_root() / "runs"
    try:
        events, unreadable = progress_history.load_events(("checkpoint",), record=request.staff_record)
    except (OSError, UnicodeError) as error:
        raise phase_reservation.StateRefused(f"{history}: cannot read checkpoint history for {commit}: {error}") from error
    if unreadable:
        incomplete = [str(path) for path in sorted(history.glob("*.jsonl"))
                      if isinstance(plan_history.read_run_history(path), plan_history.IncompleteRunHistory)]
        location = ", ".join(incomplete) or str(history)
        raise phase_reservation.StateRefused(f"{location}: {unreadable} unreadable checkpoint records for lookup of {commit}")
    matches: dict[phase_reservation.CheckpointWork, tuple[Path, ...]] = {}
    for event in events:
        if event.get("phase_id") != request.phase or event.get("checkpoint_commit") != commit:
            continue
        recorded_owner = event.get("owner_staff_id")
        if recorded_owner != owner.id and (recorded_owner or event.get("working_dir") != str(request.unit.worktree)):
            continue
        run = event.get("session_dir")
        instance = event.get("phase_instance_id", "")
        if run in (None, "") and instance == "":
            # Older provenance records carry no Berth work identity.
            continue
        if not isinstance(run, str) or not Path(run).is_absolute() or not isinstance(instance, str):
            raise phase_reservation.StateRefused(f"{history}: checkpoint {commit} has an invalid phase record")
        folders = unit_runs.present_runs(Path(run), run_id if isinstance(run_id := event.get("run_id"), str) else "")
        folder = folders[0] if len(folders) == 1 else Path(run)
        matches[phase_reservation.CheckpointWork(folder, request.phase, instance)] = folders
    if len(matches) > 1:
        if (any(phase_reservation.checkpoint_has_berth_record(owner, work) for work in matches)
                or phase_reservation.retained_checkpoint_key(owner, request.phase)):
            raise phase_reservation.StateRefused(f"{history}: more than one phase instance recorded checkpoint {commit}")
        return None
    work = next(iter(matches), None)
    if report_folders and work is not None and len(matches[work]) != 1:
        _report_run_folders(work, commit, matches[work])
    return work


def _checkpoint_work_name(request: MergeRequest) -> str:
    staff_record = request.staff_record
    owner = staff_record.by_id(request.unit.staff_id) if staff_record is not None else None
    if owner is None:
        return ""
    work = _checkpoint_work(request, owner)
    if work is None:
        return phase_reservation.retained_checkpoint_key(owner, request.phase)
    if not phase_reservation.checkpoint_has_berth_record(owner, work):
        return ""
    return phase_reservation.phase_session_for_owner(owner, work.run, work.phase, instance=work.instance)


def merge(request: MergeRequest, *, batch_checkout: BatchGateRun | NoBatchGateRun = NO_BATCH_GATE_RUN,
          save_delivery: bool = True) -> str:
    checkout = request.production.checkout
    staged = good(git(checkout, "diff", "--cached", "--name-only"), "merge")
    if staged:
        raise _MachineHold("merge", "held", f"staged paths in merge checkout: {staged.replace(chr(10), ', ')}",
                   "the showrunner will clear unrelated staged paths, then rerun the checkpoint")
    short = request.commit[:7]
    from scripts.production import merge_records

    message = merge_message(request)
    try:
        items = own_request_items(request, "HEAD", request.items or request_items(request, "HEAD"))
    except merge_records.MergeRecordRefused as error:
        input_refused = isinstance(error, (merge_records.DeliveryInputRefused, merge_records.DeliveryItemConflict))
        stop = _MergeInputRefused if input_refused else checkpoint_gate.Stop
        raise stop("merge", "held", str(error), "name the List item, then send the checkpoint again") from error
    message = item_trailers(message, items)
    with build_folders.tool_folder("merge-message") as directory:
        message_path = Path(directory) / f"merge_{short}.msg"
        _ = message_path.write_text(message + "\n", encoding="utf-8")
        try:
            key = _checkpoint_work_name(request)
        except (OSError, ValueError) as error:
            raise checkpoint_gate.Stop("merge", "held", str(error), "Repair the checkpoint work record and retry.") from error
        options = ("--no-ff", "-q", "-F", str(message_path))
        result = (run_merge_command(checkout, batch_checkout, "merge", request.commit, *options, berth_session=key)
                  if key else run_merge_command(checkout, batch_checkout, "merge", request.commit, *options))
    if result.returncode:
        raise checkpoint_gate.Stop("merge", "failed", result.stderr.strip() or "merge failed",
                   "the showrunner will inspect the merge failure")
    head = good(git(checkout, "rev-parse", "HEAD"), "merge")
    if isinstance(batch_checkout, BatchGateRun):
        batch_checkout.finish_merge(head)
    if not save_delivery:
        checkpoint_gate.report("merge", "ok", f"Prepared {head} for the gate.")
        return head
    change_review.record_merge_producer(change_review.KnownMergeProducer(head, request.unit.staff_id))
    try:
        saved = merge_records.record_delivery(checkout, merge_records.DeliveryKind.MERGE, request.commit, f"{head}^1", head,
                                              request.production.merge_branch, phase=request.phase, subject=message,
                                              list_item=request.list_item, items=items)
    except merge_records.MergeRecordRefused as error:
        if not isinstance(batch_checkout, BatchGateRun):
            _ = git(checkout, "reset", "--keep", f"{head}^1")
        raise checkpoint_gate.Stop("merge", "failed", str(error), "repair the record store, then send the checkpoint again") from error
    checkpoint_gate.report("merge", "ok", f"merged as {head}; delivery record " + ", ".join(row.item for row in saved))
    return head


def record_resumed_merge(request: MergeRequest, merge_head: str) -> None:
    """Save missing delivery records before the push. A group row records the saved items that its merge names.

    A search merges with a message that names no item. The row then records the items of its own work.
    """
    from scripts.production import merge_records

    message = good(git(request.production.checkout, "log", "-1", "--format=%B", merge_head), "merge")
    named = change_review.named_work_items((message,), ())
    try:
        items = (tuple(item for item in request.items if item in named)
                 or own_request_items(request, f"{merge_head}^1", request.items, merge_head=merge_head))
    except merge_records.MergeRecordRefused as error:
        raise checkpoint_gate.Stop("record", "failed", str(error),
                                   "repair the record store, then send the checkpoint again") from error
    _record_checkpoint_delivery(request.production, request.commit, merge_head, phase=request.phase,
                                list_item=request.list_item, items=items)


def _record_checkpoint_delivery(production: ProductionDocument, source: str, merge_head: str, *,
                                phase: str = "", list_item: str | None = None, handoff: bool = False,
                                items: Sequence[str] = ()) -> None:
    from scripts.production import merge_records

    checkout = production.checkout
    message = good(git(checkout, "log", "-1", "--format=%B", merge_head), "merge")
    if handoff and not list_item and not change_review.named_work_items((message,), ()):
        return
    try:
        saved = merge_records.record_delivery(checkout, merge_records.DeliveryKind.MERGE, source, f"{merge_head}^1",
                                              merge_head, production.merge_branch, phase=phase, subject=message,
                                              list_item=list_item, items=items)
    except merge_records.DeliveryItemConflict as error:
        raise checkpoint_gate.Stop("merge", "held", str(error), "name the List item, then send the checkpoint again") from error
    except merge_records.MergeRecordRefused as error:
        raise checkpoint_gate.Stop("merge", "failed", str(error),
                                   "repair the record store, then send the checkpoint again") from error
    if missing := sorted(set(items).difference(row.item for row in saved)):
        raise _MachineHold("record", "held", f"{source[:10]} has no delivery record for {', '.join(missing)}",
                                   "repair the record store, then send the checkpoint again")
    checkpoint_gate.report("record", "ok", f"delivery record {', '.join(row.item for row in saved)} for {merge_head[:10]}")


def undo_unpushed_merge(production: ProductionDocument, merge_head: str, before_merge_tip: str = "") -> None:
    checkout = production.checkout
    if git(checkout, "merge-base", "--is-ancestor", merge_head,
           f"origin/{production.merge_branch}").returncode == 0:
        raise checkpoint_gate.Stop("red", "failed", "merge is already pushed; cannot reset it",
                   "the showrunner will inspect the merge branch")
    _ = require_tested_tip(production, merge_head)
    base = before_merge_tip or f"{merge_head}^1"
    undone = good(git(checkout, "rev-list", "--first-parent", merge_head, f"^{base}", "--"), "red").split()
    _ = good(git(checkout, "reset", "--keep", base), "red")
    for line in change_review.take_back_changes(undone, production.doc):
        print(line, flush=True)


def _merge_job_item(list_item: str | None, checkout: Path, commit: str, owner: staff.StaffId, *,
                    phase: str = "") -> ItemRecord:
    try:
        return copies.resolve_item(list_item, owner=str(owner), merge_source=checkout, commit=commit, phase=phase,
                                   inherit=False)
    except copies.CopyError as error:
        raise checkpoint_gate.Stop("test", "blocked", str(error), "Resubmit the checkpoint with --list-item.") from error


def resolved_job_item(checkout: Path, commit: str, owner: staff.StaffId) -> ItemRecord:
    """The item of a gate job when only the commit is known: its trailers decide."""
    return _merge_job_item(None, checkout, commit, owner)


def _checkpoint_item(request: MergeRequest) -> ItemRecord:
    """The item of the gate jobs: the request item, else the first item that the queue row saved (astra P2-6)."""
    list_item = request.list_item or (request.items[0] if request.items else None)
    return _merge_job_item(list_item, request.production.checkout, request.commit, request.unit.staff_id,
                           phase=request.phase)


def tests(request: MergeRequest, paths: tuple[str, ...], merge_head: str) -> str:
    if not isinstance(request.kind, CodeCheckpoint):
        checkpoint_gate.report("test", "ok", f"{'shrink' if isinstance(request.kind, ShrinkCommit) else 'as-built'} has no package tests")
        return "no tests"
    checkout = request.production.checkout
    test_tip = good(git(checkout, "rev-parse", "HEAD"), "test")
    before_merge_tip = good(git(checkout, "rev-parse", f"{merge_head}^1"), "test")
    return checkpoint_tests(request.production, paths, request.commit, request.merge_tests,
                            request.flakes, request.scratch, test_tip, request.flaky_tests,
                            before_merge_tip=before_merge_tip, ledger=request.parent_production,
                            item=_checkpoint_item(request))


def checkpoint_tests(production: ProductionDocument, paths: tuple[str, ...], checkpoint: str,
                     merge_tests: tuple[tuple[str, ...], ...], flakes: frozenset[str], scratch: Path,
                     merge_head: str, flaky_tests: frozenset[str], *, before_merge_tip: str = "",
                     ledger: ProductionDocument | None = None, item: ItemRecord | None = None) -> str:
    scratch.mkdir(parents=True, exist_ok=True)
    log = scratch / f"merge_{checkpoint[:7]}_test.log"
    _ = log.write_text("", encoding="utf-8")
    # A resumed merge resets to a pushed tip that holds the checkpoint, so that tip is no base to compare.
    has_base = bool(before_merge_tip) and git(production.checkout, "merge-base", "--is-ancestor",
                                                checkpoint, before_merge_tip).returncode == 1
    with copies.export_item(item) if item is not None else nullcontext():
        return run_checkpoint_tests(production, paths, merge_tests, flakes, flaky_tests, log, merge_head, before_merge_tip,
                                    checkpoint=checkpoint, base_tip=before_merge_tip if has_base else "", ledger=ledger)


def run_checkpoint_tests(production: ProductionDocument, paths: tuple[str, ...],
                         merge_tests: tuple[tuple[str, ...], ...], flakes: frozenset[str], flaky_tests: frozenset[str],
                         log: Path, merge_head: str, before_merge_tip: str, *, checkpoint: str, base_tip: str,
                         ledger: ProductionDocument | None = None) -> str:
    """Append test output and undo an unpublished red checkpoint.

    With a base tip, check a red on that tip with the tested main merge.
    """
    try:
        with checkpoint_gate.merge_test_run():
            return checkpoint_gate.run_checkpoint_test_steps(production, paths, merge_tests, flakes, flaky_tests, log,
                                                             ledger=ledger, merge_head=merge_head)
    except checkpoint_gate.RedCheckpointTests as error:
        undo_unpushed_merge(production, merge_head, before_merge_tip)
        if not base_tip:
            raise
        main_commit = tested_main_commit(production, base_tip, merge_head)
        result = base_red_check(production, error, log, base_tip, paths, merge_tests, main_commit,
                                checkpoint=checkpoint, tested_tip=merge_head)
        if isinstance(result, checkpoint_gate.Stop):
            raise result from error
        return result
    except checkpoint_gate.Stop as error:
        if isinstance(production, GateProduction):
            _ = require_tested_tip(production, merge_head)
        if error.step == "red" and error.state == "failed":
            undo_unpushed_merge(production, merge_head, before_merge_tip)
        raise


def base_red_check(production: ProductionDocument, red: checkpoint_gate.RedCheckpointTests, log: Path,
                   base_tip: str, paths: tuple[str, ...], merge_tests: tuple[tuple[str, ...], ...],
                   main_commit: str | None, *, checkpoint: str, tested_tip: str) -> checkpoint_gate.Stop | str:
    """Run the red commands on the base tip and classify the red.

    Main merges as it did in the tested tree. A main conflict leaves the red as the unit's red.
    """
    checkout = production.checkout
    base = base_tip
    _ = require_tested_tip(production, base_tip)
    try:
        if main_commit is not None:
            merge_main_commit(production, main_commit)
        base = good(git(checkout, "rev-parse", "HEAD"), "red")
        with checkpoint_gate.merge_test_run():
            split = checkpoint_gate.split_base_red(red, checkpoint_gate.test_steps(production, paths, merge_tests), log,
                                                  merge_head=base)
    except MainConflict:
        return red
    finally:
        _ = require_tested_tip(production, base)
        _ = good(git(checkout, "reset", "--keep", base_tip), "red")
    if not split.base:
        return red
    base_labels = checkpoint_gate.red_labels(split.base)
    if not split.unit and all(item.mac_only for item in split.base):
        _ = require_tested_tip(production, base_tip)
        _ = good(git(checkout, "reset", "--keep", tested_tip), "red")
        file_mac_base_bugs(production, checkpoint, base, log, split.base)
        detail = f"Mac-only base red on {base}"
        checkpoint_gate.report("red", "ok", detail)
        return detail
    print(f"merge director: {base_labels} red on base {base} without the checkpoint; "
          + f"repair the base, then run the checkpoint again; test log: {log}", flush=True)
    if split.unit:
        return checkpoint_gate.unit_red(split.unit, log)
    return checkpoint_gate.Stop("red", "held", f"{base_labels} red on base {base}; log {log}",
                                "your checkpoint adds no red; the merge director repairs the base red "
                                + "and runs your checkpoint again, so send nothing")


def file_mac_base_bugs(production: ProductionDocument, checkpoint: str, base: str,
                       log: Path, red: tuple[checkpoint_gate.RedStep, ...]) -> None:
    from scripts.review_links import new_item

    owner = production.owner if isinstance(production, Production) else owner_for(production.name)
    for module in sorted({name for item in red for name in item.names}):
        words = (f"Mac-only base red in {module}\n\nBase commit {base}. Test log {log}.\n"
                 + "Mac-only base red; the merge went on (item 2429)")
        key = f"merge-checkpoint-mac-base-red:{owner.id}:{checkpoint}:{module}"
        try:
            bug = new_item.file_bug(owner.id, words, request_key=key)
        except (new_item.ServerUnavailable, staff.StaffRefused, OSError, ValueError) as error:
            reason = " ".join(str(error).splitlines())
            print(f"merge director: Bug filing failed for {module}. {reason}", file=sys.stderr, flush=True)
        else:
            print(f"merge director: {bug} for {module}", flush=True)


def merge_main(production: ProductionDocument, *,
               batch_checkout: BatchGateRun | NoBatchGateRun = NO_BATCH_GATE_RUN) -> None:
    """Integrate main before the checkpoint selects and runs its tests."""
    checkout = production.checkout
    _ = good(git(checkout, "fetch", "origin", "+refs/heads/main:refs/remotes/origin/main"), "push")
    main = git(checkout, "rev-parse", "refs/remotes/origin/main")
    if main.returncode == 0:
        merge_main_commit(production, main.stdout.strip(), batch_checkout=batch_checkout)


class OpenMerge(NamedTuple):
    targets: tuple[str, ...]


class NoOpenMerge(NamedTuple):
    pass


MERGE_TARGET_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
OPEN_MERGE_ERROR = "You have not concluded your merge (MERGE_HEAD exists)."


def merge_head_path(checkout: Path) -> Path:
    return _checkout_git_dir(checkout, "merge") / "MERGE_HEAD"


def read_open_merge(path: Path) -> OpenMerge | NoOpenMerge:
    try:
        targets = path.read_text(encoding="ascii").split()
    except FileNotFoundError:
        return NoOpenMerge()
    except (OSError, UnicodeError):
        return OpenMerge(())
    return OpenMerge(tuple(targets))


def require_closed_merge(checkout: Path) -> None:
    if isinstance(read_open_merge(merge_head_path(checkout)), OpenMerge):
        raise _CheckoutConflict("push", "held", OPEN_MERGE_ERROR,
                                   "the showrunner will inspect the merge branch")


def run_merge_command(checkout: Path, batch_checkout: BatchGateRun | NoBatchGateRun,
                      step: str, target: str, *options: str, berth_session: str = "") -> subprocess.CompletedProcess[str]:
    args = ("merge", "--no-overwrite-ignore", *options, target)
    merge_head = merge_head_path(checkout)
    if isinstance(read_open_merge(merge_head), OpenMerge):
        return subprocess.CompletedProcess(args, 1, "", OPEN_MERGE_ERROR)
    if isinstance(batch_checkout, BatchGateRun):
        batch_checkout.record.store_pending()
    result = git(checkout, *args, berth_session=berth_session) if berth_session else git(checkout, *args)
    open_merge = read_open_merge(merge_head)
    if isinstance(open_merge, OpenMerge) and not result.returncode:
        raise checkpoint_gate.Stop(step, "failed", "git merge left MERGE_HEAD open",
                                   "the showrunner will inspect the merge options")
    return result


class MainConflict(checkpoint_gate.Stop):
    """A conflict between main and the unpublished merge tip."""

    def __init__(self, paths: tuple[str, ...], error: str) -> None:
        super().__init__("push", "held", f"origin/main conflicts: {', '.join(paths)}; {error}",
                         "merge origin/main into the merge branch, resolve the conflict, and run the push again")
        self.paths: tuple[str, ...] = paths


def main_merge_subject(production: ProductionDocument) -> str:
    return "Merge origin/main into " + production.merge_branch


def tested_main_commit(production: ProductionDocument, base_tip: str, tested_tip: str) -> str | None:
    """Read the latest main merge parent from the tested history above the base."""
    merges = good(git(production.checkout, "log", "--first-parent", "--merges", "--format=%s%x00%P",
                      f"{base_tip}..{tested_tip}"), "red")
    subject = main_merge_subject(production)
    for merge in merges.splitlines():
        title, _, parents = merge.partition("\0")
        tips = parents.split()
        if title == subject and len(tips) == 2:
            return tips[1]
    return None


def merge_main_commit(production: ProductionDocument, main_commit: str, *,
                      batch_checkout: BatchGateRun | NoBatchGateRun = NO_BATCH_GATE_RUN) -> None:
    """Integrate the given main commit without fetching another tip."""
    checkout = production.checkout
    if git(checkout, "merge-base", "--is-ancestor", main_commit, "HEAD").returncode == 0:
        require_closed_merge(checkout)
        return
    preview = git(checkout, "merge-tree", "--write-tree", "--name-only", "HEAD", main_commit)
    if preview.returncode not in (0, 1) or not preview.stdout:
        raise checkpoint_gate.Stop("push", "failed", failure_detail(preview), "inspect the merge preview")
    require_live_files_clear(showrunner_checkout(production), preview.stdout.splitlines()[0], "push")
    merged = run_merge_command(checkout, batch_checkout, "push", main_commit, "--no-ff", "-m",
                               main_merge_subject(production))
    if merged.returncode:
        try:
            conflicts = git(checkout, "--no-optional-locks", "diff", "--name-only", "--diff-filter=U")
        except (OSError, ValueError) as error:
            if isinstance(batch_checkout, NoBatchGateRun):
                raise
            raise checkpoint_gate.Stop("push", "failed", failure_detail(merged),
                                       "the showrunner will inspect the failed command") from error
        if isinstance(batch_checkout, NoBatchGateRun):
            _ = good(conflicts, "push")
            if isinstance(read_open_merge(merge_head_path(checkout)), OpenMerge):
                _ = good(git(checkout, "merge", "--abort"), "push")
        if conflicts.returncode == 0 and conflicts.stdout.strip():
            raise MainConflict(tuple(conflicts.stdout.strip().splitlines()), failure_detail(merged))
        _ = good(merged, "push")
    if isinstance(batch_checkout, BatchGateRun):
        batch_checkout.finish_merge(good(git(checkout, "rev-parse", "HEAD"), "test"))


class TestedTipMoved(checkpoint_gate.Stop):
    """Preserve the checkout when its tip moves during testing."""

    def __init__(self, checkout: Path, tested_tip: str) -> None:
        super().__init__("test", "cancelled",
                         f"publication cancelled because the tree changed after testing {tested_tip} in {checkout}",
                         "resubmit this checkpoint after your edits are done")


def require_tested_tip(production: ProductionDocument, tested_tip: str) -> str:
    if isinstance(production, GateProduction):
        checkout = production.checkout
        if git(checkout, "symbolic-ref", "-q", "HEAD").returncode == 1:
            tip = good(git(checkout, "rev-parse", "HEAD"), "test")
            if tip == tested_tip:
                return tip
        raise TestedTipMoved(checkout, tested_tip)
    ref = f"refs/heads/{production.merge_branch}"
    head = git(production.checkout, "symbolic-ref", "-q", "HEAD")
    if head.returncode or head.stdout.strip() != ref:
        raise TestedTipMoved(production.checkout, tested_tip)
    tips = good(git(production.checkout, "rev-parse", "--revs-only", "HEAD", ref), "test").splitlines()
    if tips == [tested_tip, tested_tip]:
        return tested_tip
    raise TestedTipMoved(production.checkout, tested_tip)


def prepare_checkpoint(production: ProductionDocument, merge_head: str, *, published_tip: str = "",
                       batch_checkout: BatchGateRun | NoBatchGateRun = NO_BATCH_GATE_RUN) -> tuple[str, ...]:
    """Integrate main and select all paths that need checkpoint tests."""
    checkout = production.checkout
    before_merge_tip = good(git(checkout, "rev-parse", f"{merge_head}^1"), "test")
    if isinstance(batch_checkout, BatchGateRun):
        batch_checkout.published_tip = fetch_gate_base(production, "push")
    merge_main(production, batch_checkout=batch_checkout)
    output = good(git(checkout, "diff", "--name-only", "--no-renames", published_tip or before_merge_tip, "HEAD"), "test")
    return tuple(output.splitlines())


def push_git(production: ProductionDocument, tested_tip: str) -> str:
    """Push the tested commit. The push never reads the checkout HEAD."""
    tip = tested_tip

    def run_push(source: Path, *args: str) -> str:
        branch = production.merge_branch
        remote_head = good(git(source, "ls-remote", "--symref", "--", "origin", "HEAD"), "push")
        if branch == land_main.default_branch(remote_head):
            try:
                base = land_main.remote_branch_commit(source, "origin", branch)
                behavior_check.require_review(behavior_check.GitRange(source, base, tip))
            except land_main.LandError as error:
                raise checkpoint_gate.Stop("push", "failed", str(error),
                                           "inspect origin and send the checkpoint again") from error
            except (behavior_check.BehaviorCheckError, OSError) as error:
                raise checkpoint_gate.Stop("push", "held", str(error),
                                           "complete the behavior check and send the checkpoint again") from error
        land_queue.start_push()
        _ = CHECKPOINT_PUSH_STARTED.set(True)
        return good(git(source, *args), "push")

    require_live_files_clear(showrunner_checkout(production), tip, "push")
    promotion.push_checkpoint(production, tip, run_push=run_push)
    checkpoint_gate.report("push", "ok", f"{production.merge_branch} pushed at {tip}")
    return tip


def settings_commits_only(checkout: Path, main_commit: str, tested_tip: str) -> bool:
    """Check that each new main commit has one parent and changes only settings."""
    listed = good(git(checkout, "log", "--format=%x01%P%x00%s", "--name-only", main_commit, f"^{tested_tip}"), "push")
    commits = [entry.strip("\n").split("\n") for entry in listed.split("\x01") if entry.strip()]
    for header, *paths in commits:
        parents, _, subject = header.partition("\0")
        changed = [path for path in paths if path]
        if (len(parents.split()) != 1 or not subject.startswith(main_publish.SETTINGS_SUBJECTS)
                or not changed or not all(path.startswith("config/") for path in changed)):
            return False
    return bool(commits)


class MainPushCandidate(NamedTuple):
    tip: str
    settings_only_merge: bool


@contextmanager
def tested_main_push(production: ProductionDocument, tested_tip: str,
                     retest: Callable[[tuple[str, ...], str], None] | None, *,
                     follow_main: bool = True, checkout_tip: str = "",
                     group: merge_group_record.GroupRecord | None = None,
                     batch_checkout: BatchGateRun | NoBatchGateRun = NO_BATCH_GATE_RUN) -> Generator[MainPushCandidate]:
    """Hold the main lock through retest and publication. Deliver notices after release."""
    checkout = production.checkout
    expected_tip = checkout_tip or tested_tip
    settings_only_merge = False
    with ExitStack() as publication:
        if isinstance(production, GateProduction):
            _ = publication.callback(deliver_checkout_notices, production)
        _ = publication.enter_context(main_push_lock.main_push_lock(checkout, "merge_checkpoint.tested_main_push"))
        published = fetch_gate_base(production, "push")
        if group is not None:
            main = good(git(checkout, "rev-parse", "refs/remotes/origin/main"), "push")
            if _group_base_changed(production, group, published, main):
                raise _GroupBaseMoved()
        if isinstance(batch_checkout, BatchGateRun):
            batch_checkout.published_tip = published
        with cancellation.deferred_stops():
            while follow_main:
                cancellation.check()
                _ = good(git(checkout, "fetch", "origin", "+refs/heads/main:refs/remotes/origin/main"), "push")
                main_commit = good(git(checkout, "rev-parse", "refs/remotes/origin/main"), "push")
                if batch_ancestor(checkout, main_commit, tested_tip):
                    break
                _ = require_tested_tip(production, expected_tip)
                settings_only_merge = expected_tip == tested_tip and settings_commits_only(checkout, main_commit, tested_tip)
                merge_main_commit(production, main_commit, batch_checkout=batch_checkout)
                tip = good(git(checkout, "rev-parse", "HEAD"), "test")
                if retest is not None:
                    if settings_only_merge:
                        checkpoint_gate.report("test", "ok", f"main moved only by settings commits; merged at {tip} with no retest")
                    else:
                        paths = tuple(good(git(checkout, "diff", "--name-only", "--no-renames", tested_tip, tip), "test").splitlines())
                        cancellation.interruptible(partial(retest, paths, tip))
                tested_tip = expected_tip = tip
        _ = require_tested_tip(production, expected_tip)
        require_closed_merge(checkout)
        if isinstance(batch_checkout, BatchGateRun):
            _require_legacy_exclusion(batch_checkout, tested_tip)
        yield MainPushCandidate(tested_tip, settings_only_merge)


def pushed_state(production: ProductionDocument, checkpoint: str) -> PushedTip | NotYetPushed:
    checkout = production.checkout
    branch = production.merge_branch
    remote = f"refs/remotes/origin/{branch}"
    _ = good(git(checkout, "fetch", "origin", f"+refs/heads/{branch}:{remote}"), "push")
    if git(checkout, "merge-base", "--is-ancestor", checkpoint, remote).returncode:
        return NotYetPushed()
    return PushedTip(good(git(checkout, "rev-parse", remote), "push"))


def merge_on_branch(request: MergeRequest) -> bool:
    try:
        return isinstance(pushed_state(request.production, request.commit), PushedTip)
    except checkpoint_gate.Stop:
        return False


def _live_file_conflicts(checkout: Path, tip: str) -> str:
    """The conflicts with enrolled live files, as text. Raise ProductionPathsError when they cannot be read."""
    from scripts.lib.main_sync import live_file_conflicts

    if conflicts := live_file_conflicts(checkout, tip):
        return "incoming tree conflicts with live production files\n" + "\n".join(map(str, conflicts))
    return ""


def live_file_refusal(checkout: Path, tip: str) -> str:
    """Report conflicts with enrolled live files before publication."""
    try:
        return _live_file_conflicts(checkout, tip)
    except production_doc.ProductionPathsError as error:
        return f"cannot verify live files: {error}"


def require_live_files_clear(checkout: Path, tip: str, step: str) -> None:
    """Refuse a tree that conflicts with live files. A check that cannot read them is a tool failure (astra P1-7)."""
    try:
        refusal = _live_file_conflicts(checkout, tip)
    except production_doc.ProductionPathsError as error:
        raise _MachineHold(step, "held", f"cannot verify live files: {error}",
                           "repair the registered production documents, then resume the merge") from error
    if refusal:
        raise _CheckoutConflict(step, "held", refusal, "remove the listed conflicts before publication")


def validate_checkpoint_copy(production: ProductionDocument, base: str, command: list[str], log: Path, *,
                             while_validating: Callable[[], AbstractContextManager[None]] = nullcontext) -> str:
    """Validate an exact commit in a private copy and import its result."""
    checkout = production.checkout
    try:
        with copies.requested_source(checkout, copies.CommittedSource(base), copies.NO_MERGE) as copy:
            with cancellation.deferred_stops():
                for key in ("user.name", "user.email"):
                    cancellation.check()
                    identity = git(checkout, "config", "--get", key)
                    if identity.returncode == 0:
                        _ = good(git(copy, "config", "--local", key, identity.stdout.strip()), "push")
            environment = {**os.environ, "CARGO_TARGET_DIR": str(copy / "target")}
            try:
                with while_validating():
                    _ = run_validation_push([*command, "--validate-only"], copy, log, environment,
                                            pass_fds=(build_folders.build_folder_lock_fd(copy.parent),),
                                            wait=wait_stoppable)
            except ValidationPushFailed as error:
                paths = frozenset(checkout / path.relative_to(copy) if path.is_relative_to(copy) else path
                                  for path in error.paths)
                raise CheckpointValidationFailed(error.detail, paths) from error
            tip = good(git(copy, "rev-parse", "HEAD"), "push")
            if tip != base:
                _ = good(git(checkout, "fetch", "--no-tags", "--", str(copy), tip), "push")
    except copies.CopyError as error:
        raise checkpoint_gate.Stop("push", "failed", str(error), "repair the validation copy and retry") from error
    require_live_files_clear(showrunner_checkout(production), tip, "push")
    _ = require_tested_tip(production, base)
    if tip != base:
        _ = good(git(checkout, "merge", "--no-overwrite-ignore", "--ff-only", tip), "push")
    return tip


class ValidationPushFailed(checkpoint_gate.Stop):
    """A failed validation push with the files named in its diagnostics."""

    def __init__(self, detail: str, paths: frozenset[Path]) -> None:
        super().__init__("push", "failed", detail, "the showrunner will inspect the failed command")
        self.paths: frozenset[Path] = paths


class CheckpointValidationFailed(ValidationPushFailed):
    """Validation ended red before the gate tried to push."""


def validation_push_failure(checkout: Path, log: Path, status: int,
                            output: Iterable[str]) -> ValidationPushFailed:
    """Read the diagnostics from the failed step of this attempt."""
    ansi = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
    step_banner = re.compile(r"=== STEP: (.+) ===")
    step = ""
    lines: list[str] = []
    for raw in output:
        line = ansi.sub("", raw).strip()
        if banner := step_banner.fullmatch(line):
            step = banner[1]
            lines.clear()
        else:
            lines.append(line)

    refusal = next((line for line in lines if line.startswith("!!! Cannot validate")), "")
    marker = re.compile(r"!!! VALIDATION FAILED at step: (.+) !!!")
    failure_marker = next((line for line in reversed(lines)
                           if (match := marker.fullmatch(line)) and (not step or match[1] == step)), "")
    mend_warning = bool(failure_marker) and step in ("cargo-mend", "cargo-mend (in-repo build)")
    file_error = re.compile(r"(.+?)(?::\d+){0,2}:\s+(?:-\s+)?(?:fatal )?error(?:\[\w+\])?:", re.IGNORECASE)
    error_header = re.compile(r"(?:remote: )?(?:fatal|(?:fatal )?error(?:\[\w+\])?):", re.IGNORECASE)
    primary_span = re.compile(r"(?:-->|┌─)\s+(.+):\d+:\d+$")
    missing_module = re.compile(r"Error writing files: failed to resolve mod `[^`]+`: (.+) does not exist")
    paths: set[Path] = set()
    first_error = ""
    span_header = ""
    for line in lines:
        is_error_header = error_header.match(line) is not None
        is_mend_warning = mend_warning and line.startswith("warning:")
        if location := missing_module.fullmatch(line):
            file = Path(os.path.normpath(checkout / location[1]))
            paths.add(file)
            if not first_error:
                display_path = file.relative_to(checkout) if file.is_relative_to(checkout) else file
                first_error = f"{line[:location.start(1)]}{display_path}{line[location.end(1):]}"
        elif is_error_header or line.startswith("Error writing files:") or line == "merge branch moved during validation":
            first_error = first_error or line
        elif not is_mend_warning and (location := file_error.match(line)):
            first_error = first_error or line
            paths.add(Path(os.path.normpath(checkout / location[1])))
        elif span_header and (location := primary_span.fullmatch(line)):
            first_error = first_error or span_header
            paths.add(Path(os.path.normpath(checkout / location[1])))
        span_header = line if is_error_header or is_mend_warning else ""
    if step.startswith("direct push") or refusal:
        paths.clear()
    cause = " ".join(part for part in (failure_marker or refusal, first_error) if part)
    cause = cause or f"no clear failure line (exit {status})"
    if len(cause) > 300:
        cause = cause[:297] + "..."
    return ValidationPushFailed(f"{cause} — log {log}", frozenset(paths))


type ValidationWait = Callable[[list[str], Path, dict[str, str], IO[str], tuple[int, ...]], int]
"""Run the validation command with its output file and give its exit status."""


def wait_stoppable(command: list[str], checkout: Path, environment: dict[str, str], output: IO[str],
                   pass_fds: tuple[int, ...]) -> int:
    """Run a command that has no effect on origin. A stop ends its process group at once."""
    with cancellation.deferred_stops():
        process = subprocess.Popen(command, cwd=checkout, env=environment, pass_fds=pass_fds,
                                   stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            return cancellation.interruptible(process.wait)
        except BaseException:
            process_group.stop_process_group(process)
            raise


def wait_complete(command: list[str], checkout: Path, environment: dict[str, str], output: IO[str],
                  pass_fds: tuple[int, ...]) -> int:
    """Run a command that can change origin. A stop waits for its end."""
    with subprocess.Popen(command, cwd=checkout, env=environment, pass_fds=pass_fds,
                          stdout=output, stderr=subprocess.STDOUT) as process:
        return process.wait()


def run_validation_push(command: list[str], checkout: Path, log: Path, environment: dict[str, str], *,
                        pass_fds: tuple[int, ...] = (),
                        wait: ValidationWait = wait_complete) -> str:
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a+", encoding="utf-8", errors="replace") as output:
        _ = output.write("\n=== validate_and_push.sh ===\n")
        output.flush()
        attempt = output.tell()
        status = wait(command, checkout, environment, output, pass_fds)
        _ = output.seek(attempt)
        if status:
            raise validation_push_failure(checkout, log, status, output)
        return output.read()


def push_validate(production: ProductionDocument, fix_commit: str, log: Path, cancel_prior: bool = False,
                  *, tested_tip: str, before_publish: Callable[[str], None] | None = None,
                  already_validated: bool = False,
                  while_validating: Callable[[], AbstractContextManager[None]] = nullcontext) -> str:
    """Validate the tested tip in a private copy and publish that exact commit.

    No step reads the checkout HEAD. A commit added to the checkout after the tests never reaches origin.
    """
    script = checkpoint_gate.tool("validate_and_push.sh", Path.home() / ".claude/scripts/validate_and_push/validate_and_push.sh",
                  "MERGE_CHECKPOINT_VALIDATE_AND_PUSH")
    command = [script, "--quick", "--to", production.merge_branch,
               "--fix-commit", fix_commit]
    if cancel_prior:
        command.append("--cancel-prior")
    base = require_tested_tip(production, tested_tip)
    require_live_files_clear(showrunner_checkout(production), base, "push")
    environment = main_push_lock.held_environment(production.checkout)
    environment["PRODUCTION_INTEGRATION_PUSH"] = promotion.integration_push_script(production)
    tip = (base if already_validated
           else validate_checkpoint_copy(production, base, command, log, while_validating=while_validating))
    push = ["bash", str(Path(script).resolve().with_name("push_direct.sh"))]
    environment.update(PUSH_TARGET_BRANCH=production.merge_branch, CI_VALIDATED_BASE=base,
                       CANCEL_PRIOR=str(cancel_prior).lower())
    # A legacy main production pushes main in push_direct.sh, so its changes go on their items first.
    land_queue.start_push()
    if before_publish is None:
        promotion.add_before_direct_main(production, tip)
    else:
        before_publish(tip)
    try:
        _ = CHECKPOINT_PUSH_STARTED.set(True)
        publication = run_validation_push([*push, "--publish-only", tip], production.checkout, log, environment,
                                          pass_fds=main_push_lock.held_merge_lock_fds())
        published = publication.splitlines()[-1].split() if publication else []
        if (len(published) != 2 or not MERGE_TARGET_ID.fullmatch(published[0])
                or published[1] not in ("pushed", "contained")):
            raise checkpoint_gate.Stop("push", "failed", "validation returned no publication receipt",
                                       "inspect origin before retrying")
        _ = CHECKPOINT_PUBLISHED.set(True)
    except (BatchStopped, OSError, checkpoint_gate.Stop) as error:
        # A failure can arrive after origin accepts the push.
        with cancellation.defer_cleanup_signals():
            try:
                on_origin = fetch_gate_base(production, "push") == tip
            except (OSError, checkpoint_gate.Stop):
                on_origin = False
            if not on_origin:
                raise
            _ = CHECKPOINT_PUBLISHED.set(True)
        detail = "interrupted" if isinstance(error, BatchStopped) else " ".join(str(error).splitlines())
        checkpoint_gate.report("push", "warning", f"origin has {tip}; publication receipt {detail}")
    else:
        try:
            _ = run_validation_push([*push, "--follow-published", *published], production.checkout, log, environment)
        except (BatchStopped, OSError, checkpoint_gate.Stop) as error:
            detail = "interrupted" if isinstance(error, BatchStopped) else " ".join(str(error).splitlines())
            checkpoint_gate.report("CI follow", "warning", f"{published[0]} is published; {detail}")
    checkpoint_gate.report("push", "ok", f"validated and pushed {tip}")
    return tip


def promote_local_checkout(checkout: Path, merge_branch: str, approved: promotion.ApprovedPromotion,
                           *, integration: Path | None = None) -> (
        PromotionAlreadyAtTip | PromotionOriginPushed | PromotionAdvanced | PromotionNotPushed |
        PromotionRetainedNewerCheckout):
    """Fast-forward a main checkout and publish the requested commit."""
    source = integration if integration is not None else checkout
    tip = approved.sha
    with main_push_lock.main_push_lock(source):
        # One fetch updates both remote-tracking refs that the checks below read.
        refspecs = dict.fromkeys((f"+refs/heads/{merge_branch}:refs/remotes/origin/{merge_branch}",
                                  "+refs/heads/main:refs/remotes/origin/main"))
        _ = good(git(source, "fetch", "origin", *refspecs), "promote")
        current_branch = good(git(checkout, "branch", "--show-current"), "promote")
        if current_branch != "main":
            raise checkpoint_gate.Stop("promote", "failed", f"{checkout} is on {current_branch}, expected main",
                       "switch the promotion checkout to main and rerun this checkpoint")
        current = good(git(source, "rev-parse", "refs/heads/main"), "promote")
        require_live_files_clear(source, tip, "promote")
        at_tip = current == tip
        published = good(git(source, "rev-parse", "refs/remotes/origin/main"), "promote")
        head = current
        installation = None
        if not at_tip:
            if conflict := gate.promotion_edit_conflict(checkout, tip, waiting_rows.WAITING_PATHS):
                raise checkpoint_gate.Stop("promote", "failed", conflict,
                           "clear the listed checkout paths and rerun this checkpoint")
            try:
                gate.check_promotion(source, tip)
            except gate.PromotionExportFailed as error:
                raise checkpoint_gate.Stop("promote", "failed", str(error),
                           "check that the tip exists in the source repository, then rerun this checkpoint") from error
            except GateRefused as error:
                raise checkpoint_gate.Stop("promote", "failed", str(error),
                           "run the conversion that the refusal names, then rerun this checkpoint") from error
            if git(source, "merge-base", "--is-ancestor", tip, current).returncode:
                if git(source, "merge-base", "--is-ancestor", current, tip).returncode:
                    raise checkpoint_gate.Stop("promote", "failed", f"{checkout}: main does not fast-forward to {tip}",
                               "the showrunner will clear the listed checkout paths and rerun this checkpoint")

                def advance() -> None:
                    try:
                        approved.install(checkout, current)
                    except (OSError, UnicodeError) as error:
                        status = git(checkout, "status", "--short").stdout.strip()
                        raise checkpoint_gate.Stop("promote", "failed", f"{checkout}: {status or ' '.join(str(error).split())}",
                                   "the showrunner will clear the listed checkout paths and rerun this checkpoint") from error

                head = tip
                installation = promotion.MainInstallation(checkout, advance)
        foreign = good(git(source, "rev-list", head, "^refs/remotes/origin/main", f"^refs/remotes/origin/{merge_branch}"), "promote")
        if foreign:
            return PromotionNotPushed(published)
        try:
            landed = approved.land(checkout, installation=installation)
        except land_main.LandError as error:
            raise checkpoint_gate.Stop("promote", "failed", str(error), "repair the landing and rerun this checkpoint") from error
        hook = landed.hook
        checkpoint_gate.report("post-push", "warning" if isinstance(hook, land_main.HookFailed) else "ok",
                               land_main.hook_report(hook))
        if head != tip:
            return PromotionRetainedNewerCheckout(tip, head)
        if at_tip:
            return (PromotionOriginPushed(tip) if published != tip and isinstance(landed.push, land_main.Pushed)
                    else PromotionAlreadyAtTip(tip))
        return PromotionAdvanced(tip)


def promotion_label(request: MergeRequest | ChildHandoffRequest) -> str:
    return (f"{request.unit.name} phase {request.phase}" if isinstance(request, MergeRequest)
            else f"{request.child.name} style hand-off")


@dataclass(frozen=True)
class NoPromotionRequired:
    """The production has no promotion destinations."""


type CheckpointPublication = promotion.PublishedMain | NoPromotionRequired


def promote(request: MergeRequest | ChildHandoffRequest, tip: str, *, local_only: bool = False) -> CheckpointPublication:
    main = request.production.enrolled_main
    source = showrunner_checkout(request.production) if isinstance(main, Path) else request.production.checkout
    return promote_targets(checkpoint_destinations(request), request.production.merge_branch, tip,
                           source=source, approval=promotion.CollectedCi(request.production.doc),
                           label=promotion_label(request), local_only=local_only,
                           enrolled_main=main if isinstance(main, Path) else None, record=request.staff_record)


def checkpoint_destinations(request: MergeRequest | ChildHandoffRequest) -> production_doc.NoPromotion | production_doc.PromoteTo:
    destinations = request.promotion
    if not isinstance(destinations, production_doc.PromoteTo) or not isinstance(request.production, GateProduction):
        return destinations
    source = request.production.showrunner.checkout.resolve()
    return production_doc.PromoteTo(tuple(path for path in destinations.checkouts if path.resolve() != source),
                                    destinations.mac)


def finish_promotion(request: MergeRequest | ChildHandoffRequest, result: CheckpointPublication) -> None:
    finish_promotion_targets(checkpoint_destinations(request), label=promotion_label(request), result=result)
    report_pushed_worktrees(request.production)


def promote_targets(destinations: production_doc.NoPromotion | production_doc.PromoteTo,
                    branch: str, tip: str, *, source: Path, approval: promotion.PromotionApproval,
                    label: str, local_only: bool = False,
                    enrolled_main: Path | None = None, record: staff.StaffSnapshot | None = None) -> CheckpointPublication:
    """Publish an approved commit at the production's destinations."""
    if isinstance(destinations, production_doc.NoPromotion):
        checkpoint_gate.report("promote", "ok", "no promotion configured")
        return NoPromotionRequired()

    def install(approved: promotion.ApprovedPromotion) -> None:
        if not destinations.checkouts and not isinstance(approval, promotion.FastTrackInstall):
            try:
                landed = approved.land(source)
            except land_main.LandError as error:
                raise checkpoint_gate.Stop("promote", "failed", str(error), "repair the landing and rerun this checkpoint") from error
            checkpoint_gate.report("post-push", "warning" if isinstance(landed.hook, land_main.HookFailed) else "ok",
                                   land_main.hook_report(landed.hook))
        for checkout in destinations.checkouts:
            if enrolled_main is not None and checkout.resolve() == enrolled_main:
                result = promote_local_checkout(checkout, branch, approved, integration=source)
            else:
                result = promote_local_checkout(checkout, branch, approved)
            if isinstance(result, PromotionNotPushed):
                raise checkpoint_gate.Stop("promote", "held",
                                           f"{checkout} main at {result.tip}; main holds commits not on origin/{branch} and was not pushed",
                                           "repair the local main checkout and rerun this checkpoint")
            already_at = isinstance(result, (PromotionAlreadyAtTip, PromotionOriginPushed))
            detail = f"{checkout} {'already at' if already_at else 'main at'} {result.tip}"
            if isinstance(result, PromotionRetainedNewerCheckout):
                detail += f"; local main remains at {result.local_tip}"
            checkpoint_gate.report("promote", "ok", detail)

    if promotion.is_main_branch(branch) and enrolled_main is None and isinstance(approval, promotion.CollectedCi):
        published = promotion.publish_legacy_main(source, tip, install, approval.document, record=record)
    else:
        published = promotion.publish(approval, source, branch, tip, install, record=record)
    # The merge gate run of this exact commit counts for main red results only now that the push succeeded.
    gate.record_pushed_main(source, published.sha)
    # List 2607 plan A: the count runs at the end of each push to main, and alerts the duty holder once.
    change_record_alert.check(source)
    if not local_only:
        finish_promotion_targets(destinations, label=label, result=published)
    return published


def finish_promotion_targets(destinations: production_doc.NoPromotion | production_doc.PromoteTo,
                             *, label: str, result: CheckpointPublication) -> None:
    """Announce local installs after the main push lock is released.

    nate, Dec 11: a merge does nothing for the Mac. The Mac's own 15 minute claude-sync job pulls main.
    """
    if isinstance(result, NoPromotionRequired) or isinstance(destinations, production_doc.NoPromotion):
        return
    for checkout in destinations.checkouts:
        into(checkout, "main", f"sessions on {os.uname().nodename} run the installed commands from it",
             f"the live gate of {label}")


def review_numbers(line: str) -> ReviewTrial:
    pattern = (rf"review trial: ux (\d+|{UNKNOWN_FINDINGS}) findings, code (\d+|{UNKNOWN_FINDINGS}) findings, "
               + r"review-worker minutes ([\d.]+), "
               + r"ux check minutes ([\d.]+), ux repair minutes ([\d.]+)")
    match = re.fullmatch(pattern, line.strip())
    if match is None:
        raise Refusal("--review-trial must read: review trial: ux <N or unknown> findings, code <N or unknown> findings, "
                      + "review-worker minutes <M>, ux check minutes <U>, ux repair minutes <R>")
    return ReviewTrial(match[1], match[2], match[3], match[4], match[5])


def record(request: MergeRequest, merge_head: str, tests_green: str) -> None:
    recorded = (f"{request.unit.name} phase {request.phase} ({request.commit}) merged as {merge_head}; ")
    parent = request.parent_production
    if parent.log.exists() and recorded in parent.log.read_text(encoding="utf-8"):
        checkpoint_gate.report("record", "ok", "checkpoint already recorded")
        return
    detail = ("review ledger and production log updated" if isinstance(request.kind, CodeCheckpoint)
              else f"{'shrink' if isinstance(request.kind, ShrinkCommit) else 'as-built'} logged without review-ledger row")
    if isinstance(request.kind, CodeCheckpoint):
        numbers = request.review_trial
        if isinstance(numbers, NoReviewTrial):
            raise checkpoint_gate.Stop("record", "failed", "review trial absent", "send the notice's full review trial line")
        merged = good(git(request.production.checkout, "show", "-s", "--format=%cI", merge_head), "record")
        script = checkpoint_gate.tool("review_regime.py", Path.home() / ".claude/scripts/production/review_regime.py",
                      "MERGE_CHECKPOINT_REVIEW_REGIME")
        review_command = [PYTHON, script]
        command = [*review_command, "add", "--unit", request.unit.name, "--plan", checkpoint_plan(request).as_posix(),
                   "--phase", request.phase, "--checkpoint", request.commit,
                   "--regime", request.regime, "--started", request.started, "--merged", merged,
                   "--holds", str(request.holds), "--merge-defects", str(request.merge_defects),
                   *(() if numbers.ux_findings == UNKNOWN_FINDINGS else ("--ux-findings", numbers.ux_findings)),
                   *(() if numbers.code_findings == UNKNOWN_FINDINGS else ("--code-findings", numbers.code_findings)),
                   "--review-minutes", numbers.review_minutes, "--ux-check-minutes", numbers.ux_check_minutes,
                   "--ux-repair-minutes", numbers.ux_repair_minutes]
        if request.excluded:
            command.extend(("--excluded", request.excluded))
        result = subprocess.run(command, cwd=request.production.checkout, capture_output=True, text=True, check=False)
        if result.returncode:
            raise checkpoint_gate.Stop("record", "failed", failure_detail(result),
                       "the showrunner will repair the review record and rerun")
        if result.stdout.startswith("kept "):
            detail = result.stdout.strip() + "; " + detail
    suffix = "; promoted" if isinstance(request.promotion, production_doc.PromoteTo) else ""
    tests_result = (tests_green if tests_green == DOCS_TESTS_SKIPPED else
                    "gate after push" if request.tests_after_merge else f"{tests_green} green")
    entry = f"- {datetime.now(parent.zone):%H:%M %Z}: {recorded}{tests_result}; pushed{suffix}"
    _ = production_log.append_lines(parent.log, (entry,))
    checkpoint_gate.report("record", "ok", detail)


def end_phase_scratch(request: MergeRequest) -> None:
    """End the merged phase's scratch task and report record failures."""
    if not isinstance(request.kind, CodeCheckpoint):
        return
    task = f"phase:{request.unit.name}/{request.phase}"
    try:
        _ = scratch.end(task)
    except (scratch.ScratchError, OSError) as error:
        checkpoint_gate.report("scratch", "warning", f"{task} not removed: {error}")
        return


def notify_style(checkout: Path, branch: str, tip: str) -> bool:
    try:
        script = checkpoint_gate.tool("style_sync.py", Path(__file__).resolve().parents[1] / "style/style_sync.py",
                      "MERGE_CHECKPOINT_STYLE_SYNC")
        _ = sys.stdout.flush()
        result = subprocess.run(
            [PYTHON, script, "notify", "--repo-dir", str(checkout), "--branch", branch, "--tip", tip],
            capture_output=True, text=True, check=False, timeout=30, env=session_send.notice_environment(),
        )
        if result.returncode or result.stdout.strip() or result.stderr.strip():
            detail = failure_detail(result)
            print("style sync: " + detail.replace("\n", "; "), flush=True)
        return result.returncode == 0
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        print("style sync: " + str(error).replace("\n", "; "), flush=True)
        return False


def _record_wait(action: Callable[[], str], fallback: str) -> str:
    # Staff and configuration readers can write warnings to stderr.
    errors = StringIO()
    try:
        with redirect_stderr(errors):
            result = action()
        if result:
            return result
    except SystemExit as error:
        if error.code is not None and not isinstance(error.code, int):
            print(error.code, file=errors)
    except recorder_snapshot.OldRecorderState as error:
        print(error, file=errors)
    except Exception as error:
        import traceback
        traceback.print_exception(error, file=errors, chain=False)
    message = errors.getvalue().encode("utf-8", "backslashreplace").decode("utf-8")
    checkpoint_gate.report("wait", "NotRecorded", message.strip() or fallback)
    return ""


@contextmanager
def _external_merge_wait(start: Callable[[], str]) -> Generator[None, None, None]:
    if os.environ.get(PROBE_ENV) == "1":
        yield
        return
    wait_id = _record_wait(start, "recorder returned no wait id")
    try:
        yield
    finally:
        if wait_id:
            _ = _record_wait(partial(progress_history.finish_external_wait, wait_id), "cannot close the gate wait")


@contextmanager
def gate_wait(worktree: Path, phase_id: str, unit: str, checkpoint: str) -> Generator[None, None, None]:
    """Resolve the full checkpoint in durable history, including finished runs."""
    with _external_merge_wait(partial(progress_history.start_checkpoint_wait, checkpoint, worktree,
                                      phase_id, unit, "checkpoint merge tests")):
        yield


@contextmanager
def child_handoff_wait(production: str, checkpoint: str) -> Generator[None, None, None]:
    """A child branch checkpoint belongs to its production, with no phase."""
    owner = os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID", "")
    with _external_merge_wait(partial(progress_history.start_handoff_wait, production, checkpoint,
                                      owner, "child production merge tests")):
        yield


def record_pushed_merges(production: ProductionDocument, merge_head: str, source_checkpoint: str,
                         tip: str, *, phase_id: str, issue: str = "") -> None:
    """Receipts survive promotion failures and include origin/main integration merges."""
    project = worktree_records.main_checkout(production.checkout).name
    merges = good(git(production.checkout, "rev-list", "--ancestry-path", "--merges", "--reverse",
                      f"{merge_head}..{tip}"), "receipt").splitlines()
    for commit in [merge_head, *merges]:
        if commit != merge_head and git(production.checkout, "merge-base", "--is-ancestor",
                                        f"{commit}^2", "origin/main").returncode != 0:
            break  # A retry can see later units' merges; their own call records them.
        source = source_checkpoint if commit == merge_head else good(
            git(production.checkout, "rev-parse", f"{commit}^2"), "receipt")
        stamp = float(good(git(production.checkout, "show", "-s", "--format=%ct", commit), "receipt"))
        _ = progress_history.write_merge_receipt(
            project=project, phase_id=phase_id, issue=issue, merge_commit=commit,
            source_checkpoint=source, target_branch=production.merge_branch, merged_at=stamp,
        )


# The parent of each after-merge gate scope; a test sets a private slice.
GATE_SLICE = "builds.slice"


@dataclass(frozen=True)
class GateScope:
    """The transient unit that holds an after-merge gate, and the command prefix that starts it there."""

    unit: str
    prefix: tuple[str, ...]

    def environment(self, environment: Mapping[str, str]) -> dict[str, str]:
        """The gate environment. A gate in its own scope is outside the caller's run slice, so it drops that slice.

        The AWS gate controller refuses a caller whose run slice names a slice that does not hold it.
        The gate outlives the caller's detached command, and that run removes its TMPDIR when the command ends.
        So the gate takes back the TMPDIR of the detached run's caller.
        """
        result = dict(environment)
        if (outer := result.pop(process_stop.DETACHED_OUTER_TEMP_ENV, None)) is not None:
            for key in ("TMPDIR", "TEMP", "TMP"):
                _ = result.pop(key, None)
            if outer:
                result.update(TMPDIR=outer, TEMP=outer, TMP=outer)
        if self.unit:
            _ = result.pop(process_stop.DETACHED_SLICE_ENV, None)
        return result


def gate_scope(merge_head: str) -> GateScope:
    """Start the gate in its own scope under builds.slice, so the end of the caller's run does not stop it.

    The gate keeps its PID: systemd-run moves itself into the scope and then runs the gate.
    """
    if sys.platform != "linux" or os.environ.get("BUILDLOG_SCOPE") == "0":
        return GateScope("", ())
    unit = f"after-merge-gate-{merge_head[:12]}-{secrets.token_hex(4)}.scope"
    prefix = ("systemd-run", "--user", "--scope", "--quiet", "--collect", "--expand-environment=no",
              f"--slice={GATE_SLICE}", f"--unit={unit}", "--")
    try:
        probe = subprocess.run([*prefix[:-2], f"--unit={unit.removesuffix('.scope')}-probe.scope", "--", "true"],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=False)
    except subprocess.TimeoutExpired as error:
        raise OSError(f"the gate scope probe did not end: {error}") from error
    if probe.returncode:
        raise OSError(f"the gate scope did not start: {probe.stderr.strip() or f'exit {probe.returncode}'}")
    return GateScope(unit, prefix)


def launch_gate(path: Path, record: checkpoint_gate.AfterMergeGateRecord, merge_head: str, checkout: Path,
                environment: Mapping[str, str]) -> str:
    """Save the record and start its gate in a new scope. Return the start failure, else "".

    The caller holds the record lock.
    """
    checkpoint_gate.save_record(path, record)
    with Path(record["log"]).open("a", encoding="utf-8") as output:
        try:
            scope = gate_scope(merge_head)
            process = subprocess.Popen(
                [*scope.prefix, PYTHON, str(Path(__file__).with_name("after_merge_gate.py").resolve()), "--record", str(path)],
                cwd=checkout, stdin=subprocess.DEVNULL,
                stdout=output, stderr=subprocess.STDOUT, start_new_session=True, env=scope.environment(environment),
            )
            record["scope"] = scope.unit
            record["pid"] = process.pid
            record["proc_start"] = sessions.process_start(process.pid) or ""
            checkpoint_gate.save_record(path, record)
            return ""
        except OSError as error:
            record["result"] = "red"
            record["detail"] = f"start failed: {error}"
            checkpoint_gate.save_record(path, record)
            return record["detail"]


def start_gate(request: MergeRequest, paths: tuple[str, ...], merge_head: str, tip: str) -> None:
    """Record and launch at most one gate for this tip, without delivering notices."""
    path = production_checkpoint_step_record(request.production, merge_head, "bump-gate")
    resume_delivery = False
    launch_failure = ""
    log = path.with_name("bump-gate.log")
    parent = request.parent_production
    record: checkpoint_gate.AfterMergeGateRecord = {
        "tip": tip, "checkpoint": request.commit, "destination": request.production.name,
        "production_doc": str(parent.doc), "name": parent.name,
        "owner_id": str(parent.owner.id), "unit_id": str(request.unit.staff_id),
        "merge_branch": request.production.merge_branch, "checkout": str(request.production.checkout),
        "production_log": str(parent.log),
        "zone": str(parent.zone), "unit": request.unit.name,
        "delivered_to": [],
        "paths": list(paths), "merge_tests": [list(command) for command in request.merge_tests],
        "flakes": sorted(request.flakes), "flaky_tests": sorted(request.flaky_tests),
        "started": datetime.now(parent.zone).isoformat(), "pid": 0, "proc_start": "",
        "result": "pending", "detail": "", "log": str(log),
    }
    if request.merge_kind == land_queue.MergeKind.BYPASS:
        row = request.order_row
        assert row is not None
        record["owner_id"] = str(request.production.owner.id)
        item = row.get("item", "") or request.list_item or next(iter(request.items), "")
        record["bypass"] = checkpoint_gate.BypassMerge(
            commit=merge_head, item=item, producer=land_queue.order_producer(item),
            commands=land_queue.revert_commands(row, merge_head, request.unit.name, request.phase, item))
        if request.test_error:
            record["test_error"] = request.test_error
    with checkpoint_gate.record_lock(path):
        if path.exists():
            previous = checkpoint_gate.read_record(path)
            if previous["tip"] == tip:
                if previous["result"] != "pending":
                    record = previous
                    resume_delivery = True
                else:
                    live = sessions.process_liveness(previous["pid"], previous["proc_start"])
                    if isinstance(live, sessions.LiveSessionProcess):
                        checkpoint_gate.report("after-merge gate", "ok", f"tip {tip} gate still runs as pid {previous['pid']}")
                        return
                    if isinstance(live, sessions.SessionLivenessUnknown):
                        checkpoint_gate.report("after-merge gate", "held", live.reason)
                        return
        if not resume_delivery:
            environment = {**os.environ, **copies.item_environment(_checkpoint_item(request))}
            launch_failure = launch_gate(path, record, merge_head, request.production.checkout, environment)
    if resume_delivery or launch_failure:
        if launch_failure:
            with Path(record["log"]).open("a", encoding="utf-8") as output:
                _ = output.write(launch_failure + "\n")
        checkpoint_gate.report("after-merge gate", "failed" if launch_failure else "ok",
               f"{launch_failure or 'tip ' + tip + ' already ' + record['result']}; log {record['log']}")
        return
    checkpoint_gate.report("after-merge gate", "ok", f"started pid {record['pid']} on pushed tip {tip}; log {record['log']}")


def deliver_gate_result(request: MergeRequest, merge_head: str, tip: str) -> None:
    """Retry completed notices only after the caller releases the main push lock."""
    path = production_checkpoint_step_record(request.production, merge_head, "bump-gate")
    if not path.exists():
        return
    record = checkpoint_gate.read_record(path)
    if record["tip"] != tip or record["result"] == "pending":
        return
    with Path(record["log"]).open("a", encoding="utf-8") as output, redirect_stdout(output):
        checkpoint_gate.send_result(path, record, land_queue.order_producer)


class MissingCheckpoint(checkpoint_gate.Stop):
    """The input commit cannot be resolved."""


def resolved_checkpoint(request: MergeRequest, *, local_only: bool = False) -> MergeRequest:
    """Resolve the checkpoint hash and retain its staff snapshot."""
    if request.staff_record is None:
        request = request._replace(staff_record=staff.snapshot())
    same_parent = isinstance(request.staff_parent, StaffParentIsDestination)
    checkout = request.production.checkout if same_parent else request.unit.worktree
    commit = f"{request.commit}^{{commit}}"
    run_git = local_git if local_only else git
    checkpoint = run_git(checkout, "rev-parse", "--verify", commit)
    if checkpoint.returncode and same_parent:
        checkpoint = run_git(request.unit.worktree, "rev-parse", "--verify", commit)
    if checkpoint.returncode:
        raise MissingCheckpoint("ancestry", "failed", f"commit {request.commit} is absent",
                                "push the checkpoint and send its hash again")
    return request._replace(commit=checkpoint.stdout.strip())


class CheckedCheckpointMerge(NamedTuple):
    commits: list[change_review.Commit]
    paths: tuple[str, ...]
    own_paths: tuple[str, ...]
    merge_head: str


def merge_checked_checkpoint(
    request: MergeRequest, *, batch_checkout: BatchGateRun | NoBatchGateRun = NO_BATCH_GATE_RUN,
    save_delivery: bool = True,
) -> CheckedCheckpointMerge:
    """Check an incoming checkpoint and make its own merge commit."""
    commits = change_review_commits(request)
    paths = changed_paths(request)
    own_paths = scope(request, paths)
    conflicts(request)
    other_units(request, paths)
    tip = (merge(request, batch_checkout=batch_checkout) if save_delivery
           else merge(request, batch_checkout=batch_checkout, save_delivery=False))
    return CheckedCheckpointMerge(commits, paths, own_paths, tip)


def check_publication_sources(request: MergeRequest, commits: list[change_review.Commit]) -> None:
    """Check review ownership before publication."""
    parent_doc = request.parent_production.doc
    if change_review.list_path(parent_doc, record=request.staff_record) is None:
        return
    try:
        _ = change_review.publication_changes(commits, parent_doc, record=request.staff_record,
                                               known_producer=request.unit.staff_id)
    except (change_review.ChangeReviewError, OSError) as error:
        raise checkpoint_gate.Stop("change review", "failed", f"{error}: the staff record is read before the push",
                   "The staff record is unreadable; nothing was pushed; repair the staff record and send the checkpoint again.") from error


def publish_checkpoint(request: MergeRequest, log_folder: Path, tested_tip: str, *,
                       before_publish: Callable[[str], None] | None = None, already_validated: bool = False,
                       while_validating: Callable[[], AbstractContextManager[None]] = nullcontext) -> str:
    """Publish the tested tip through the production's selected push command."""
    if isinstance(request.push, GitPush):
        if before_publish is not None:
            before_publish(tested_tip)
        return push_git(request.production, tested_tip)
    with copies.export_item(_checkpoint_item(request)):
        return push_validate(request.production,
                             f"ci({request.production.name}): format fixes after {request.unit.name} phase {request.phase}",
                             log_folder / f"merge_{request.commit[:7]}_push.log", request.cancel_prior,
                             tested_tip=tested_tip, before_publish=before_publish, already_validated=already_validated,
                             while_validating=while_validating)


def finish_checkpoint(request: MergeRequest, merge_head: str, tests_green: str, *, group_id: str = "") -> None:
    """Record one completed item and print its director's result."""
    promotion_done = production_checkpoint_step_record(request.production, merge_head, "promotion")
    owner = (request.staff_record.by_id(request.unit.staff_id)
             if request.staff_record is not None else None)
    if owner is not None and (is_test_kind(owner.kind) or isinstance(request.kind, CodeCheckpoint)):
        try:
            work = _checkpoint_work(request, owner, report_folders=True)
            release = phase_reservation.release_bound_checkpoint(owner, request.phase, request.commit, merge_head,
                                                                 work=work, repository=request.production.checkout)
        except (OSError, ValueError) as error:
            raise checkpoint_gate.Stop("record", "failed", str(error), "Retry the bound phase release.") from error
        if release.state is phase_reservation.BoundReleaseState.STAYS_HELD:
            checkpoint_gate.report("record", "warning", release.detail)
    record(request, merge_head, tests_green)
    end_phase_scratch(request)
    record_land(request, landed=True, group_id=group_id)
    promotion.report_checkpoint_publication(showrunner_checkout(request.production), request.production.merge_branch,
                                            promotion.CheckpointMainNotice(request.unit.name, request.phase, merge_head))
    try:
        promotion_done.parent.mkdir(parents=True, exist_ok=True)
        promotion_done.touch()
    except OSError as error:
        checkpoint_gate.report("record", "warning", f"{promotion_done}: could not mark completion ({error})")


def land_result_error(request: MergeRequest, *, landed: bool, step: str, state: str, detail: str,
                      group_id: str = "") -> str:
    try:
        land_runs.record_result(commit=request.commit, production=request.production.name, unit=request.unit.name,
                                phase=request.phase, landed=landed, step=step, state=state, detail=detail, group_id=group_id)
    except (OSError, UnicodeDecodeError) as error:
        return str(error)
    return ""


def record_land(request: MergeRequest, *, landed: bool, step: str = "", state: str = "", detail: str = "",
                group_id: str = "") -> None:
    """Add the land result for the units board."""
    if error := land_result_error(request, landed=landed, step=step, state=state, detail=detail, group_id=group_id):
        print(f"land result: not recorded — {error}", flush=True)


def report_checkpoint_stop(request: MergeRequest, error: checkpoint_gate.Stop) -> int:
    checkpoint_gate.report(error.step, error.state, error.detail.replace("\n", "; "))
    record_land(request, landed=False, step=error.step, state=error.state, detail=error.detail)
    print(f"send {request.unit.name}: {error.message}")
    return checkpoint_gate.TREE_CHANGED_STATUS if error.state == "cancelled" else 1


def report_validation_push_stop(error: ValidationPushFailed,
                                checkpoints_with_own_paths: tuple[tuple[MergeRequest, tuple[str, ...]], ...]) -> int:
    """Request a repair only when each reported file has one unit owner."""
    units_by_path: dict[Path, dict[staff.StaffId, tuple[str, str]]] = {path: {} for path in error.paths}
    for request, own_paths in checkpoints_with_own_paths:
        for path in own_paths:
            file = request.production.checkout / path
            if file in units_by_path:
                units_by_path[file][request.unit.staff_id] = (request.unit.name, path)
    files_by_unit: dict[str, list[str]] = {}
    if units_by_path and all(len(units) == 1 for units in units_by_path.values()):
        for units in units_by_path.values():
            unit, path = next(iter(units.values()))
            files_by_unit.setdefault(unit, []).append(path)
    faulty = sorted(files_by_unit)
    notices: list[BatchStopNotice] = []
    for request, _ in checkpoints_with_own_paths:
        unit = request.unit.name
        if files := files_by_unit.get(unit):
            message = f"repair the push failure in {', '.join(sorted(files))} and send a new checkpoint"
        elif faulty:
            change = f"{faulty[0]}'s change" if len(faulty) == 1 else f"changes from {', '.join(faulty)}"
            message = f"nothing was pushed; the push failed in {change}; send this checkpoint again after that repair"
        else:
            message = error.message
        notices.append(BatchStopNotice(request, error.detail, message))
    return finish_batch_stop(error, notices)


class StandaloneCheckpointPush(NamedTuple):
    pass


class ResumedBatchPush(NamedTuple):
    own_paths_by_commit: dict[str, tuple[str, ...]]


STANDALONE_CHECKPOINT_PUSH = StandaloneCheckpointPush()


class PublishNow(NamedTuple):
    """The checkpoint run does the shared publication steps itself."""


PUBLISH_NOW = PublishNow()


class DeferredCheckpoint(NamedTuple):
    """A resumed row that is pushed and promoted, and waits for the shared steps."""

    request: MergeRequest
    merge_head: str
    tests_green: str
    published: CheckpointPublication


class DeferredPublication:
    """The resumed rows whose shared publication steps run once after the last row."""

    def __init__(self) -> None:
        self.style_head: str = ""
        self.tip: str = ""
        self.rows: list[DeferredCheckpoint] = []

    def note_tip(self, merge_head: str, tip: str) -> None:
        self.style_head = self.style_head or merge_head
        self.tip = tip


class FreshGate(NamedTuple):
    pass


class RetainedGreenTip(NamedTuple):
    commit: str


FRESH_GATE = FreshGate()


def run(request: MergeRequest, *, push_scope: StandaloneCheckpointPush | ResumedBatchPush = STANDALONE_CHECKPOINT_PUSH,
        batch_rows: tuple[MergeRequest, ...] = (),
        batch_checkout: BatchGateRun | NoBatchGateRun = NO_BATCH_GATE_RUN,
        shared: PublishNow | DeferredPublication = PUBLISH_NOW,
        gate_start: FreshGate | RetainedGreenTip = FRESH_GATE,
        urgent_claim: land_queue.UrgentExecution | None = None) -> int:
    own_paths: tuple[str, ...] = ()
    try:
        production = request.production
        assert isinstance(production, GateProduction)
        already = ancestry(request)
        checkout = production.checkout
        destination_tip = good(git(checkout, "rev-parse", "HEAD"), "test")
        merge_head = merged_checkpoint(request) if already else ""
        before_merge_tip = good(git(checkout, "rev-parse", f"{merge_head}^1"), "merge") if already else destination_tip
        if isinstance(batch_checkout, BatchGateRun) and batch_rows:
            parents = ((row, f"{merged_checkpoint(row)}^1" if merged(row) else destination_tip) for row in batch_rows)
            docs_paths, gate_rows = checkpoint_test_selection(parents)
        else:
            docs_paths, gate_rows = checkpoint_test_selection(((request, before_merge_tip),))
        if request.merge_kind != land_queue.MergeKind.BYPASS and gate_rows and isinstance(gate_start, FreshGate) and isinstance(batch_checkout, NoBatchGateRun):
            require_merge_test_programs(request.merge_tests, checkout)
        work_branch = checkpoint_work_branch(request, already_merged=already)
        tests_green = ("gate after push" if request.tests_after_merge else
                       "merge tests" if request in gate_rows else "no tests")
        pushed = pushed_state(request.production, request.commit) if already else NotYetPushed()
        if not already:
            commits, checkpoint_paths, own_paths, merge_head = merge_checked_checkpoint(request, batch_checkout=batch_checkout)
        else:
            record_resumed_merge(request, merge_head)
            # The merge branch already contains this checkpoint. Its merge
            # parents retain the original incoming commits even after later merges.
            commits = change_review.merge_commits(request.production.checkout, merge_head)
            # A run killed between its merge and its push left a merge nothing has tested.
            steps = ("scope", "conflicts", "other units", "merge")
            for step in steps:
                checkpoint_gate.report(step, "ok", "checkpoint already merged; resuming promotion")
            checkpoint_paths = changed_paths(request, before_merge_tip)
            if (isinstance(pushed, NotYetPushed) and isinstance(request.push, ValidateAndPush)
                    and isinstance(push_scope, StandaloneCheckpointPush)):
                own_paths = _unit_paths(request, checkpoint_paths)
        paths = checkpoint_paths
        test_tip = (batch_checkout.expected_tip if isinstance(batch_checkout, BatchGateRun)
                    else good(git(request.production.checkout, "rev-parse", "HEAD"), "test"))
        urgent = request.tests_after_merge and bool(gate_rows)
        if not gate_rows:
            tests_green = DOCS_TESTS_SKIPPED if docs_paths else "no tests"
        elif isinstance(pushed, PushedTip) and not urgent:
            for step in ("test", "red"):
                checkpoint_gate.report(step, "ok", "checkpoint already merged; resuming promotion")
        if isinstance(pushed, NotYetPushed):
            check_publication_sources(request, commits)
            if isinstance(batch_checkout, BatchGateRun) and batch_checkout.record.green_tip == test_tip:
                gate_start = RetainedGreenTip(test_tip)
            if isinstance(gate_start, FreshGate):
                paths = prepare_checkpoint(request.production, merge_head, batch_checkout=batch_checkout)
        test_tip = (batch_checkout.expected_tip if isinstance(batch_checkout, BatchGateRun)
                    else good(git(request.production.checkout, "rev-parse", "HEAD"), "test"))

        batch_log = request.scratch / f"merge_{request.commit[:7]}_test.log"
        batch_test_started = False

        def retest(paths: tuple[str, ...], test_tip: str) -> None:
            nonlocal tests_green, batch_test_started
            if urgent:
                return
            try:
                if isinstance(batch_checkout, BatchGateRun):
                    if not batch_test_started:
                        batch_log.parent.mkdir(parents=True, exist_ok=True)
                        _ = batch_log.write_text("", encoding="utf-8")
                        batch_test_started = True

                    def paths_for_row(row: MergeRequest) -> tuple[str, ...] | None:
                        if row not in gate_rows:
                            return None
                        if row == request:
                            return checkpoint_paths
                        base = f"{merged_checkpoint(row)}^1" if merged(row) else destination_tip
                        return changed_paths(row, base)

                    reference = gate_rows[0]
                    batch_checkout.expected_tip = test_tip
                    with ExitStack() as waits:
                        for row in gate_rows:
                            _ = waits.enter_context(gate_wait(row.unit.worktree, row.phase, row.unit.name, row.commit))
                        tests_green = run_batch_tests(reference, paths, batch_rows, paths_for_row, batch_log, batch_checkout)
                else:
                    with gate_wait(request.unit.worktree, request.phase, request.unit.name, request.commit):
                        if isinstance(pushed, PushedTip):
                            tests_green = checkpoint_tests(request.production, paths, request.commit, request.merge_tests,
                                                           request.flakes, request.scratch, test_tip, request.flaky_tests,
                                                           before_merge_tip=pushed.tip, ledger=request.parent_production,
                                                           item=_checkpoint_item(request))
                        else:
                            tests_green = tests(request, paths, merge_head)
            except (OSError, ValueError) as error:
                raise checkpoint_gate.Stop("red", "failed", str(error),
                           "repair the test logging failure and send a new checkpoint") from error

        if not gate_rows:
            report_docs_tests_skipped(docs_paths)
        elif urgent:
            checkpoint_gate.report("test", "ok", "the gate runs on the pushed tip in the background")
        elif (isinstance(pushed, NotYetPushed) and isinstance(gate_start, RetainedGreenTip)
              and gate_start.commit == test_tip):
            kind = "batch " if isinstance(batch_checkout, BatchGateRun) else ""
            checkpoint_gate.report("test", "ok", f"a {kind}test run ended green on {test_tip}")
        elif isinstance(pushed, NotYetPushed):
            retest(paths, test_tip)
            if isinstance(shared, PublishNow):
                store_single_green(production, request.commit, test_tip)
        promotion_done = production_checkpoint_step_record(request.production, merge_head, "promotion")
        tip = ""
        try:
            try:
                with ExitStack() as gate_lock:
                    if urgent:
                        path = production_checkpoint_step_record(request.production, merge_head, "bump-gate")
                        _ = gate_lock.enter_context(checkpoint_gate.record_lock(path))
                    published_tip = pushed.tip if isinstance(pushed, PushedTip) else test_tip
                    finishing_published_row = isinstance(pushed, PushedTip) and (
                        promotion_done.exists() or isinstance(batch_checkout, BatchGateRun) and bool(batch_checkout.record.green_tip))
                    with tested_main_push(request.production, published_tip,
                                          retest if gate_rows else None,
                                          follow_main=not finishing_published_row,
                                          checkout_tip=test_tip, batch_checkout=batch_checkout) as candidate:
                        if isinstance(pushed, NotYetPushed) and not candidate.settings_only_merge and gate_rows:
                            if isinstance(batch_checkout, BatchGateRun):
                                batch_checkout.record.store_green(candidate.tip)
                            elif isinstance(shared, PublishNow) and not urgent:
                                store_single_green(production, request.commit, candidate.tip)
                        batch_checkout = NO_BATCH_GATE_RUN
                        if isinstance(pushed, PushedTip):
                            tip = pushed.tip
                            if candidate.tip != tip:
                                tip = push_git(request.production, candidate.tip)
                            checkpoint_gate.report("push", "ok", f"{request.production.merge_branch} already pushed at {tip}")
                        else:
                            tip = publish_checkpoint(request, request.scratch, candidate.tip)
                        if urgent:
                            paths = tuple(good(git(request.production.checkout, "diff", "--name-only", "--no-renames",
                                                   before_merge_tip, tip), "test").splitlines())
                            start_gate(request, paths, merge_head, tip)
                        if isinstance(shared, PublishNow) or shared.tip != tip:
                            advance_showrunner_checkout(production, tip)
                        gate_lock.close()
                        published = promote(request, tip, local_only=True)
                        if urgent_claim is not None:
                            _notify_urgent_owner(request, merge_head, tip)
                        delete_landed_branch(request, work_branch, published, tip)
            finally:
                if tip:
                    if urgent:
                        deliver_gate_result(request, merge_head, tip)
                    into(showrunner_checkout(request.production), request.production.merge_branch,
                         "the merge branch collects every unit's checkpoints", "the unit’s next checkpoint")
            if isinstance(shared, PublishNow):
                finish_promotion(request, published)
        finally:
            if tip:
                record_pushed_merges(request.production, merge_head, request.commit, tip, phase_id=request.phase,
                                     issue=str(checkpoint_plan(request)))
                if isinstance(shared, PublishNow):
                    notify_published_style(request.production, merge_head, tip)
                else:
                    shared.note_tip(merge_head, tip)
        if isinstance(shared, DeferredPublication):
            shared.rows.append(DeferredCheckpoint(request, merge_head, tests_green, published))
            return 0
        publish_review_after_promotion(request.production, record=request.staff_record,
                                       review_docs=(request.parent_production.doc,),
                                       known_producer=change_review.KnownMergeProducer(merge_head, request.unit.staff_id))
        finish_checkpoint(request, merge_head, tests_green)
        return 0
    except ValidationPushFailed as error:
        if isinstance(push_scope, ResumedBatchPush):
            raise
        if isinstance(error, CheckpointValidationFailed) and isinstance(request.production, GateProduction):
            single_green_path(request.production).unlink(missing_ok=True)
        if urgent_claim is not None and _change_refused(request, error):
            urgent_claim.refuse(error.detail)
        return report_validation_push_stop(error, ((request, own_paths),))
    except checkpoint_gate.Stop as error:
        if isinstance(batch_checkout, BatchGateRun):
            raise
        if urgent_claim is not None and _change_refused(request, error):
            urgent_claim.refuse(error.detail)
        return report_checkpoint_stop(request, error)
    except (OSError, ValueError) as error:
        if isinstance(batch_checkout, BatchGateRun):
            raise checkpoint_gate.Stop("run", "failed", str(error),
                                       "the showrunner will inspect the failed command") from error
        checkpoint_gate.report("run", "failed", str(error).replace("\n", "; "))
        record_land(request, landed=False, step="run", state="failed", detail=str(error))
        print(f"send {request.unit.name}: the showrunner will inspect the failed command")
        return 1


def single_green_path(production: GateProduction, *, handoff: bool = False) -> Path:
    name = "checkpoint-handoff-green" if handoff else "checkpoint-green"
    if production.shared_gate:
        name = f"{name}-{production.owner.id}"
    return git_record_path(production.checkout, name, "gate checkout")


def store_single_green(production: GateProduction, source: str, tip: str, *, handoff: bool = False) -> None:
    _ = require_tested_tip(production, tip)
    write_text_atomic(single_green_path(production, handoff=handoff), f"{source}\t{tip}\n")


def retained_green_tip(production: GateProduction, source: str, published: str, *,
                       handoff: bool = False) -> FreshGate | RetainedGreenTip:
    path = single_green_path(production, handoff=handoff)
    try:
        saved = path.read_text(encoding="ascii")
    except (FileNotFoundError, UnicodeError):
        return FreshGate()
    match = re.fullmatch(rf"{source}\t({MERGE_TARGET_ID.pattern})\n", saved)
    if (match and gate_has_green_tip(production, match[1])
            and batch_ancestor(production.checkout, published, match[1])
            and batch_ancestor(production.checkout, source, match[1])):
        return RetainedGreenTip(match[1])
    return FreshGate()


def fetch_gate_base(production: ProductionDocument, step: str) -> str:
    upstream = f"refs/remotes/origin/{production.merge_branch}"
    # List 2607: the delivery record cut reads origin/main, so main is fetched with the merge branch.
    refspecs = dict.fromkeys((f"+refs/heads/{production.merge_branch}:{upstream}", "+refs/heads/main:refs/remotes/origin/main"))
    _ = good(git(production.checkout, "fetch", "--no-prune", "--no-write-fetch-head", "origin", *refspecs), step)
    return good(git(production.checkout, "rev-parse", upstream), step)


def run_single(request: MergeRequest, *, urgent: land_queue.UrgentExecution | None = None) -> int:
    try:
        published = fetch_gate_base(request.production, "gate checkout")
        request = resolved_checkpoint(request)
        production = open_gate_checkout(request.production, request.staff_record)
        request = request._replace(production=production, merge_tests=gate_merge_tests(production, request.merge_tests))
        if urgent is None:
            gate_start = retained_green_tip(production, request.commit, published)
            if isinstance(gate_start, RetainedGreenTip):
                return run(request, gate_start=gate_start)
        single_green_path(production).unlink(missing_ok=True)
        start_gate_checkout(production, published)
        return run(request, urgent_claim=urgent)
    except BatchStopped:
        return report_checkpoint_stop(request, checkpoint_gate.Stop(
            "merge", "stopped", "the checkpoint run was stopped",
            "send this checkpoint again" if urgent is None else "the change keeps its claim; send nothing"))
    except checkpoint_gate.Stop as error:
        if urgent is not None and _change_refused(request, error):
            urgent.refuse(error.detail)
        return report_checkpoint_stop(request, error)


def _change_refused(request: MergeRequest, error: checkpoint_gate.Stop) -> bool:
    """Whether the change itself caused the stop of its claim, and nothing of it reached origin.

    A machine fault, a stop signal, no place for the tests, a red main and a stop after the push keep the claim for a retry.
    """
    if isinstance(error, MissingCheckpoint) or error.step == "input":
        return True
    named = isinstance(error, (MainConflict, ValidationPushFailed))
    if not named and not isinstance(error, checkpoint_gate.RedCheckpointTests) and (
            not _row_refusal(error) or error.step == "red" or isinstance(error, _CheckoutConflict)):
        return False
    checkout = request.production.checkout
    try:
        published = fetch_gate_base(request.production, "urgent")
        if batch_ancestor(checkout, request.commit, published):
            return False
        # A conflict or a validation failure is of this change only when it names a file of the change.
        return not named or bool({str(checkout / path) for path in changed_paths(request, published)}
                                 & {str(checkout / path) for path in error.paths})
    except (checkpoint_gate.Stop, OSError):
        return False


class MergedBatchItem(NamedTuple):
    """A checked merge and its test paths."""

    request: MergeRequest
    work_branch: str
    merge_head: str
    paths: tuple[str, ...]
    own_paths: tuple[str, ...]


class LegacyBatchMerge(NamedTuple):
    """An older batch record has no in-flight field."""

    targets: tuple[str, ...]


class InFlightBatchMerge(NamedTuple):
    target: str


class PendingGateBatch(NamedTuple):
    dropped_commit: DroppedBatchCheckpoint | NoBatchDrop


class GreenGateBatch(NamedTuple):
    dropped_commit: DroppedBatchCheckpoint | NoBatchDrop
    tip: str


class InvalidBatchMerge(NamedTuple):
    """The saved batch has an invalid merge state."""


@dataclass
class BatchResumeRecord:
    path: Path
    checkpoints: tuple[MergeRequest, ...]
    unpublished_checkpoints: tuple[MergeRequest, ...]
    retirement_attempted: bool = False
    interrupted: bool = False
    green_tip: str = ""
    legacy_exclusion: DroppedBatchCheckpoint | NoBatchDrop = NO_BATCH_DROP
    keep_dropped_for_retry: bool = False

    def checkpoint_rows(self) -> str:
        return "".join(f"{item.commit}\t{item.batch_argument_line}\n" for item in self.checkpoints)

    def active_checkpoints(self) -> tuple[MergeRequest, ...]:
        dropped = self.legacy_exclusion
        if isinstance(dropped, NoBatchDrop):
            return self.checkpoints
        return tuple(item for item in self.checkpoints if item.commit != dropped.commit)

    def pending_record(self) -> str:
        pending = self.checkpoint_rows() + "in-flight\t-\n"
        dropped = self.legacy_exclusion
        if isinstance(dropped, DroppedBatchCheckpoint):
            pending += f"dropped\t{dropped.commit}\n"
            if dropped.detail:
                pending += f"drop-detail\t{dropped.detail}\n"
        return pending

    def store_pending(self) -> None:
        write_text_atomic(self.path, self.pending_record())
        self.green_tip = ""

    def store_green(self, tip: str) -> None:
        """Save the commit that a batch test run ended green on."""
        write_text_atomic(self.path, self.pending_record() + f"green\t{tip}\n")
        self.green_tip = tip

    def retire(self) -> None:
        with cancellation.defer_cleanup_signals():
            self.retirement_attempted = True
            try:
                self.path.unlink(missing_ok=True)
            except OSError as error:
                checkpoint_gate.report("batch", "warning", f"{self.path}: could not remove the batch record ({error})")

    def retire_after_stop(self) -> None:
        """Use the saved state if SIGTERM interrupted an update."""
        self.interrupted = True
        if self.retirement_attempted or CHECKPOINT_PUSH_STARTED.get():
            return
        try:
            saved = saved_batch_rows(self.path.read_text(encoding="utf-8"))
            if saved.text != self.checkpoint_rows() or not saved.pending_without_drop():
                return
            production = self.checkpoints[0].production
            upstream = f"refs/remotes/origin/{production.merge_branch}"
            published = good(local_git(production.checkout, "rev-parse", "--verify", upstream), "batch")
            if not saved.has_published_checkpoint(production.checkout, published):
                self.retire()
        except FileNotFoundError:
            return
        except (OSError, ValueError, checkpoint_gate.Stop) as error:
            checkpoint_gate.report("batch", "warning", f"{self.path}: could not check the batch record ({error})")


class BatchStopNotice(NamedTuple):
    request: MergeRequest
    detail: str
    message: str


class UnknownRowCommands(NamedTuple):
    error: str


class BatchRed(checkpoint_gate.Stop):
    """The gate failure and the notice for each pending row."""

    def __init__(self, red: checkpoint_gate.RedCheckpointTests,
                 notices: tuple[BatchStopNotice, ...], rollback: BatchGateRun, main_tip: str,
                 log: Path, paths: dict[str, tuple[str, ...]]) -> None:
        super().__init__(red.step, red.state, red.detail, red.message)
        self.notices: tuple[BatchStopNotice, ...] = notices
        self.red: tuple[checkpoint_gate.RedStep, ...] = red.red
        self.modules: frozenset[str] = frozenset(name for step in red.red for name in step.names)
        self.tested_tip: str = rollback.expected_tip
        self.main_tip: str = main_tip
        self.log: Path = log
        self.paths: dict[str, tuple[str, ...]] = paths
        self.rollback: BatchGateRun = rollback


@contextmanager
def checkpoint_stop_signal() -> Generator[None]:
    """Stop on the first SIGTERM until publication is confirmed."""
    stopped = False

    def stop(_number: int, _frame: FrameType | None) -> None:
        nonlocal stopped
        if not stopped and not CHECKPOINT_PUBLISHED.get():
            stopped = True
            cancellation.stop(BatchStopped())

    push_started = CHECKPOINT_PUSH_STARTED.set(False)
    published = CHECKPOINT_PUBLISHED.set(False)
    previous = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        _ = signal.signal(signal.SIGTERM, previous)
        CHECKPOINT_PUBLISHED.reset(published)
        CHECKPOINT_PUSH_STARTED.reset(push_started)


def batch_stopped() -> checkpoint_gate.Stop:
    return checkpoint_gate.Stop("batch", "stopped", "the batch run was stopped",
                                "the row waits in the line; send nothing")


def _blocking_run(module: str, output: str, tested_tip: str) -> tuple[str, str]:
    """Find the tested tip and log section for the failure."""
    _, *runs = re.split(r"^Base [0-9a-f]{40}\nTip ([0-9a-f]{40})\nTree [0-9a-f]{40}$", output, flags=re.MULTILINE)
    if not runs:
        return tested_tip, output

    matching = [
        (tip, run)
        for tip, run in zip(runs[::2], runs[1::2], strict=True)
        if (not tested_tip or tip == tested_tip)
        and (module in checkpoint_gate.GATE_GREEN_ALONE.findall(run)
             or any(match[1] == module and match[2] != "0" for match in checkpoint_gate.GATE_RED.finditer(run))
             or (module.startswith("select:")
                 and f"Selection failed for {module.removeprefix('select:')}" in run.splitlines()))
    ]
    if len(matching) == 1:
        return matching[0]
    tips = {tip for tip, _ in matching}
    if not tested_tip and len(tips) == 1:
        tested_tip, = tips
    return tested_tip, ""


def _blocking_owner(module: str, tip: str, group_id: str, members: staff.StaffSnapshot) -> staff.StaffId:
    group = merge_group_record.load(group_id)
    showrunner = owner_for(group.pinned.production, members)
    path = PurePosixPath(module.removeprefix("select:"))
    if not tip or not path.parts or path.is_absolute() or ".." in path.parts:
        return showrunner.id
    if path.suffix != ".py" and not module.startswith("select:"):
        return showrunner.id
    if path.suffix == ".py" and not module.startswith(("scripts/", "select:")):
        path = PurePosixPath("scripts") / path
    checkout = read_production(showrunner).checkout
    blob = local_git(checkout, "cat-file", "-t", f"{tip}:{path}")
    if blob.returncode or blob.stdout.strip() != "blob":
        return showrunner.id
    history = local_git(checkout, "--literal-pathspecs", "log", "-1", "--first-parent", "--format=%H %P",
                        tip, "--", str(path))
    if history.returncode or not history.stdout.strip():
        return showrunner.id
    merge, *parents = history.stdout.split()
    units = staff.active(members, "unit")
    producer = change_review.merge_producer(merge)
    if isinstance(producer, str) and any(unit.id == producer for unit in units):
        return producer

    sources = {merge, *parents[1:]}
    names = {member.row.unit for member in group.members if member.row.commit in sources}
    if len(names) == 1:
        matches = [unit for unit in units if unit.name in names]
        local = [unit for unit in matches if unit.reports_to(showrunner.id)]
        owners = local or matches
        if len(owners) == 1:
            return owners[0].id
    return showrunner.id


def _blocking_under_load(module: str, output: str) -> bool:
    if (checkpoint_gate.GATE_GREEN_ALONE.findall(output) != [module]
            or any(match[2] != "0" and (match[1] != module or " rerun alone " in match[0])
                   for match in checkpoint_gate.GATE_RED.finditer(output))
            or re.search(r"^\w+_EXIT=[1-9-]", output, re.MULTILINE)):
        return False
    for run in re.split(r"(?=^Runner: )|^\w+_EXIT=\d+$", output, flags=re.MULTILINE):
        if checkpoint_gate.GATE_GREEN_ALONE.search(run):
            capacity = re.match(r"Runner: \d+ modules, whole machine, ([1-9]\d*) CPUs$", run, re.MULTILINE)
            load = re.search(r"^One-minute load: start=\d+\.\d+ max=(\d+\.\d+) end=\d+\.\d+$", run, re.MULTILINE)
            return capacity is not None and load is not None and float(load[1]) > int(capacity[1])
    return False


@admitted
def file_blocking(module: str, log: Path, group_id: str, cause: BlockingCause, *,
                  tested_tip: str = "") -> FiledBlockingItem:
    """File a blocking Bug or add the log to the open Bug for this failure.

    Supply the tested tip when different tips in the log report the same failure.
    """
    from scripts.production import record_store

    source = f"merge blocking {cause}"
    description = f"Test {module} failed in a merge group."
    evidence = f"Group {group_id}. Test log {log}."
    with record_store.list_destination_lock():
        for row in list_records.scan_list_records():
            item = row.item
            if item.state is list_records.ItemState.CLOSED or not item.log:
                continue
            added = item.log[0]
            if (added.source != source or not isinstance(added.what, list_records.FieldChange)
                    or added.what.fields.get("description") != description):
                continue
            if evidence not in item.evidence.splitlines():
                try:
                    # Append under the List edit lock to keep any other evidence.
                    _ = the_list._update(row.keeper, item.id, {}, source=source, schedule_edits={},  # pyright: ignore[reportPrivateUsage]
                                         add_evidence=evidence)
                except list_records.ListError:
                    if list_records.load(row.keeper, item.id).state is not list_records.ItemState.CLOSED:
                        raise
                    continue
            return FiledBlockingItem(row.destination)

        try:
            output = log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            output = ""
        tip, run = _blocking_run(module, output, tested_tip)
        members = staff.snapshot()
        owner = _blocking_owner(module, tip, group_id, members)
        route = the_list.report_route(owner, members)
        if cause is BlockingCause.MAIN_RED:
            title = f"Main fails {module}"
        else:
            failure = "under load" if _blocking_under_load(module, run) else "intermittently"
            title = f"Test {module} fails {failure}"
        item = the_list.add(route.keeper, title, owner=owner, source=source, changes={
            "item_type": list_records.ItemType.BUG, "tags": (list_records.Tag("merge blocking"),),
            "producer": route.producer, "unit": route.unit, "description": description, "evidence": evidence,
        })
        return FiledBlockingItem(ListDestination(route.keeper, item.number))


type CheckpointCommand = tuple[tuple[str, ...], Path]


def selected_commands(steps: Iterable[checkpoint_gate.CheckpointTestStep]) -> frozenset[CheckpointCommand]:
    return frozenset((tuple(step.command), step.folder) for step in steps)


def _group_no_verdict(reason: str, commit: str = "", tree: str = "") -> merge_bisect.GateResult:
    return merge_bisect.GateResult(commit, tree, (), {}, no_verdict=merge_bisect.NoVerdict(reason))


def _test_item_groups(steps: Iterable[checkpoint_gate.CheckpointTestStep],
                      item_for_step: Callable[[checkpoint_gate.CheckpointTestStep], ItemRecord] | None
                      ) -> Iterator[tuple[ItemRecord | None, tuple[checkpoint_gate.CheckpointTestStep, ...]]]:
    steps = tuple(steps)
    if item_for_step is None or not steps:
        yield None, steps
        return
    for item, group in groupby(steps, key=item_for_step):
        yield item, tuple(group)


class _SelectedSteps(NamedTuple):
    """The commands that test one merged tree, each with its first step in the selecting checkout."""
    tree: str
    steps: dict[merge_bisect.CommandId, checkpoint_gate.CheckpointTestStep]


def _test_group_tip(production: ProductionDocument, paths: tuple[str, ...],
                    merge_tests: tuple[tuple[str, ...], ...], tip: str, base: str,
                    log: Path, *, item_for_step: Callable[[checkpoint_gate.CheckpointTestStep], ItemRecord] | None = None,
                    authorize: Callable[[str, str, tuple[merge_bisect.CommandId, ...]], bool] | None = None,
                    ) -> merge_bisect.GateResult:
    selected = _select_group_steps(production, paths, merge_tests, tip, base, log, authorize)
    if isinstance(selected, merge_bisect.GateResult):
        return selected
    return _run_group_steps(production, selected, tip, log, item_for_step)


def _select_group_steps(production: ProductionDocument, paths: tuple[str, ...],
                        merge_tests: tuple[tuple[str, ...], ...], tip: str, base: str, log: Path,
                        authorize: Callable[[str, str, tuple[merge_bisect.CommandId, ...]], bool] | None,
                        ) -> _SelectedSteps | merge_bisect.GateResult:
    checkout = production.checkout
    tree = ""
    try:
        head = good(git(checkout, "rev-parse", "--verify", "HEAD"), "test")
        if head != tip:
            return _group_no_verdict(f"The checkout moved from {tip} to {head}", tip)
        tree = good(git(checkout, "rev-parse", "--verify", f"{tip}^{{tree}}"), "test")
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as output:
            _ = output.write(f"Base {base}\nTip {tip}\nTree {tree}\n")
        checkpoint_gate.restore_test_tree(checkout, tip, log, "Checkout before selection")
        steps = checkpoint_gate.test_steps(production, paths, merge_tests)
        by_command: dict[merge_bisect.CommandId, checkpoint_gate.CheckpointTestStep] = {}
        for step in steps:
            folder = step.folder.resolve().relative_to(checkout).as_posix()
            _ = by_command.setdefault(merge_bisect.CommandId(folder, tuple(step.command)), step)
    except checkpoint_gate.SelectionTreeFault as error:
        path = Path(os.path.abspath(error.path))
        if path.is_relative_to(checkout):
            relative = path.relative_to(checkout).as_posix()
            try:
                tracked = git(checkout, "cat-file", "-t", f"{tip}:{relative}")
                if tracked.returncode == 0 and tracked.stdout.strip() == "blob":
                    with log.open("a", encoding="utf-8") as output:
                        _ = output.write(f"Selection failed for {relative}\n{error}\n")
                    command = merge_bisect.CommandId(".", ("select",))
                    if authorize is not None and not authorize(tip, tree, (command,)):
                        return _group_no_verdict("The planner reused the gate evidence.", tip, tree)
                    return merge_bisect.GateResult(tip, tree, (command,),
                                                   {command: merge_bisect.Failed(frozenset({f"select:{relative}"}))})
            except OSError as machine_error:
                return _group_no_verdict(str(machine_error), tip, tree)
        return _group_no_verdict(str(error), tip, tree)
    except (checkpoint_gate.Stop, OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        return _group_no_verdict(str(error), tip, tree)
    selected = tuple(by_command)
    if authorize is not None and not authorize(tip, tree, selected):
        return _group_no_verdict("The planner did not authorize a new gate.", tip, tree)
    return _SelectedSteps(tree, by_command)


def _land_calls(steps: Iterable[checkpoint_gate.CheckpointTestStep]
                ) -> Iterator[tuple[Path, tuple[checkpoint_gate.CheckpointTestStep, ...]]]:
    """Join only consecutive packages that share a Verify folder."""
    for folder, members in groupby(steps, lambda step: checkpoint_gate.package_test_folder(step.folder)
                                   if step.label.startswith("package ") else None):
        if folder is None:
            for step in members:
                yield step.folder, (step,)
        else:
            yield folder, tuple(members)


def _run_group_steps(production: ProductionDocument, selected: _SelectedSteps, tip: str, log: Path,
                     item_for_step: Callable[[checkpoint_gate.CheckpointTestStep], ItemRecord] | None,
                     ) -> merge_bisect.GateResult:
    tree = selected.tree
    results: dict[merge_bisect.CommandId, merge_bisect.CommandResult] = {}
    retried: set[tuple[merge_bisect.CommandId, str]] = set()
    confirmed: set[tuple[merge_bisect.CommandId, str]] = set()
    commands = {(tuple(step.command), step.folder): command for command, step in selected.steps.items()}

    def outcome() -> merge_bisect.GateResult:
        order = tuple(command for command in selected.steps if command in results)
        return merge_bisect.GateResult(tip, tree, order, results, frozenset(retried), confirmed=frozenset(confirmed))

    def owner(step: checkpoint_gate.CheckpointTestStep) -> ItemRecord | merge_bisect.NoVerdict | None:
        try:
            return item_for_step(step) if item_for_step is not None else None
        except (checkpoint_gate.Stop, OSError, ValueError) as error:
            return merge_bisect.NoVerdict(str(error))

    for folder, steps in _land_calls(selected.steps.values()):
        for item, members in groupby(steps, key=owner):
            group = tuple(members)
            if isinstance(item, merge_bisect.NoVerdict):
                for step in group:
                    results[commands[tuple(step.command), step.folder]] = item
                continue
            failed = False
            try:
                with (copies.export_item(item) if item is not None else nullcontext(),
                      checkpoint_gate.merge_test_run(), checkpoint_gate.fail_fast_run()):
                    if len(group) == 1:
                        runs = checkpoint_gate.run_test_steps(production, group, frozenset(), frozenset(), log,
                                                              retry_failed_steps=False, merge_head=tip, run_to_end=True)
                    else:
                        runs = checkpoint_gate.land_package_runs(group, folder, log, tip, production.checkout)
                    for run in runs:
                        step = group[0] if len(group) == 1 else run.step
                        command = commands[tuple(step.command), step.folder]
                        results[command] = run.result
                        retried.update((command, name) for name in run.retried)
                        confirmed.update((command, name) for name in run.confirmed)
                        failed = failed or isinstance(run.result, merge_bisect.Failed)
            except (checkpoint_gate.Stop, OSError, ValueError, subprocess.CalledProcessError) as error:
                for step in group:
                    _ = results.setdefault(commands[tuple(step.command), step.folder], merge_bisect.NoVerdict(str(error)))
            if failed:
                # Keep every named failure from the first red call (List 2714).
                return outcome()
    return outcome()


class _MergedRun(NamedTuple):
    """The merged tip of a group run in its checkout."""
    checkout: Path
    log: Path
    base: str
    tip: str


def _merge_group_run(run: merge_bisect.Run, checkout: Path, log: Path | None,
                     row_commits: Mapping[str, str] | None, merge_row: Callable[[str], None] | None,
                     ) -> _MergedRun | merge_bisect.GateResult | merge_bisect.MergeConflict:
    """Merge the rows of a group run on its base in checkout."""
    try:
        checkout = checkout.resolve()
        root = good(git(checkout, "rev-parse", "--show-toplevel"), "prepare group")
        if Path(root) != checkout:
            return _group_no_verdict(f"{checkout} is not the Git worktree root")
        if log is None:
            log = git_record_path(checkout, "merge-group-test.log", "prepare group")
        require_closed_merge(checkout)
        dirty = good(git(checkout, "status", "--porcelain", "--untracked-files=no"), "prepare group")
        if dirty:
            return _group_no_verdict(f"{checkout} has local changes\n{dirty}")
        ids = (run.base_commit, *(row if row_commits is None else row_commits[row] for row in run.rows))
        if all(MERGE_TARGET_ID.fullmatch(value) for value in ids):
            revisions = [f"{value}^{{commit}}" for value in ids]
            resolved = good(git(checkout, "rev-parse", "--revs-only", "--end-of-options", *revisions, "--"),
                            "prepare group").splitlines()
            if len(resolved) != len(ids) or not all(MERGE_TARGET_ID.fullmatch(value) for value in resolved):
                return _group_no_verdict("Git did not resolve each group commit")
        else:
            resolved = [good(git(checkout, "rev-parse", "--verify", "--end-of-options", f"{value}^{{commit}}"),
                             "prepare group") for value in ids]
        base, commits = resolved[0], tuple(resolved[1:])
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as output:
            _ = output.write(f"Prepare {run.purpose} on {base}\n")
            _ = good(git(checkout, "switch", "--detach", "--no-overwrite-ignore", base), "prepare group")
            # A row that does not merge on the base by itself goes back alone. Only a conflict between rows splits a run.
            for row, commit in zip(run.rows, commits, strict=True):
                alone = git(checkout, "merge-tree", "--write-tree", "--name-only", base, commit)
                _ = output.write(f"Merge check {commit} alone exit={alone.returncode}\n")
                if alone.returncode == 1:
                    _ = output.write(f"{failure_detail(alone)}\n")
                    return merge_bisect.MergeConflict(run.base_commit, commits, row, alone=True)
                _ = good(alone, "prepare group")
            for row, commit in zip(run.rows, commits, strict=True):
                checked = git(checkout, "merge-tree", "--write-tree", "--name-only", "HEAD", commit)
                _ = output.write(f"Merge check {commit} exit={checked.returncode}\n")
                if checked.returncode == 1:
                    _ = output.write(f"{failure_detail(checked)}\n")
                    return merge_bisect.MergeConflict(run.base_commit, commits, row)
                _ = good(checked, "prepare group")
                if merge_row is not None:
                    merge_row(row)
                    continue
                options = ("--no-ff", "-q", "-m", f"Merge group row {commit[:12]}")
                merged = run_merge_command(checkout, NO_BATCH_GATE_RUN, "prepare group", commit, *options)
                command = shlex.join(("git", "merge", "--no-overwrite-ignore", *options, commit))
                _ = output.write(f"{command} exit={merged.returncode}\n")
                _ = good(merged, "prepare group")
        tip = good(git(checkout, "rev-parse", "--verify", "HEAD"), "prepare group")
    except (checkpoint_gate.Stop, OSError, ValueError, KeyError) as error:
        return _group_no_verdict(str(error))
    return _MergedRun(checkout, log, base, tip)


def _tree_production(checkout: Path, log: Path) -> ProductionDocument:
    return ProductionDocument(checkout, checkout.name, "", checkout, log, ZoneInfo("UTC"))


def run_tree(run: merge_bisect.Run, scope: frozenset[str], checkout: Path, *,
             merge_tests: tuple[tuple[str, ...], ...] = (), log: Path | None = None,
             row_commits: Mapping[str, str] | None = None,
             item: ItemRecord | None = None,
             merge_row: Callable[[str], None] | None = None,
             item_for_step: Callable[[checkpoint_gate.CheckpointTestStep], ItemRecord] | None = None,
             authorize: Callable[[str, str, tuple[merge_bisect.CommandId, ...]], bool] | None = None,
             ) -> merge_bisect.GateResult | merge_bisect.MergeConflict:
    """Build and test a group run in its private checkout."""
    merged = _merge_group_run(run, checkout, log, row_commits, merge_row)
    if not isinstance(merged, _MergedRun):
        return merged
    production = _tree_production(merged.checkout, merged.log)
    with copies.export_item(item) if item is not None else nullcontext():
        return _test_group_tip(production, tuple(sorted(scope)), merge_tests, merged.tip, merged.base, merged.log,
                               item_for_step=item_for_step, authorize=authorize)


@overload
def run_batch_tests(reference: MergeRequest, paths: tuple[str, ...],
                    requests: Iterable[MergeRequest], paths_for_row: Callable[[MergeRequest], tuple[str, ...] | None],
                    log: Path, rollback: BatchGateRun, *, run_to_end: Literal[False] = False) -> str: ...


@overload
def run_batch_tests(reference: MergeRequest, paths: tuple[str, ...],
                    requests: Iterable[MergeRequest], paths_for_row: Callable[[MergeRequest], tuple[str, ...] | None],
                    log: Path, rollback: BatchGateRun, *, run_to_end: Literal[True]) -> merge_bisect.GateResult: ...


def run_batch_tests(reference: MergeRequest, paths: tuple[str, ...],
                    requests: Iterable[MergeRequest], paths_for_row: Callable[[MergeRequest], tuple[str, ...] | None],
                    log: Path, rollback: BatchGateRun, *, run_to_end: bool = False) -> str | merge_bisect.GateResult:
    _require_legacy_exclusion(rollback, rollback.expected_tip)
    row_paths: dict[str, tuple[str, ...]] = {}
    row_commands: list[tuple[MergeRequest, frozenset[CheckpointCommand] | UnknownRowCommands]] = []
    for row in requests:
        commands: frozenset[CheckpointCommand] | UnknownRowCommands = frozenset()
        try:
            paths_for_tests = paths_for_row(row)
            if paths_for_tests is not None:
                row_paths[row.commit] = paths_for_tests
                commands = selected_commands(checkpoint_gate.test_steps(row.production, paths_for_tests, row.merge_tests))
        except Exception as error:
            commands = UnknownRowCommands(" ".join(str(error).splitlines()))
        row_commands.append((row, commands))
    command_rows: dict[CheckpointCommand, list[MergeRequest]] = {}
    for row, commands in row_commands:
        if not isinstance(commands, UnknownRowCommands):
            for command in commands:
                command_rows.setdefault(command, []).append(row)
    resolved_items: dict[str, ItemRecord] = {}

    def item_for_step(step: checkpoint_gate.CheckpointTestStep) -> ItemRecord:
        rows = command_rows.get((tuple(step.command), step.folder), ())
        request = rows[0] if len(rows) == 1 else reference
        if request.commit not in resolved_items:
            resolved_items[request.commit] = _checkpoint_item(request)
        return resolved_items[request.commit]

    if run_to_end:
        return _test_group_tip(reference.production, paths, reference.merge_tests, rollback.expected_tip,
                               rollback.start_tip, log, item_for_step=item_for_step)
    steps = checkpoint_gate.test_steps(reference.production, paths, reference.merge_tests)
    main = git(reference.production.checkout, "rev-parse", "--verify", "refs/remotes/origin/main")
    main_tip = main.stdout.strip() if main.returncode == 0 else ""
    try:
        reports: list[str] = []
        with checkpoint_gate.merge_test_run():
            for item, group in _test_item_groups(steps, item_for_step):
                with copies.export_item(item) if item is not None else nullcontext():
                    reports.append(checkpoint_gate.run_test_steps(reference.parent_production, group, reference.flakes,
                                                                  reference.flaky_tests, log, retry_failed_steps=False,
                                                                  merge_head=rollback.expected_tip))
        return ", ".join(reports)
    except checkpoint_gate.Stop as error:
        _ = require_tested_tip(reference.production, rollback.expected_tip)
        if not isinstance(error, checkpoint_gate.RedCheckpointTests):
            raise
        red_commands = selected_commands(red.step for red in error.red)
        notices: list[BatchStopNotice] = []
        for row, commands in row_commands:
            label = f"phase {row.phase} ({row.commit[:12]})"
            message = f"{error.detail}; resend this checkpoint after the repair"
            if isinstance(commands, UnknownRowCommands):
                match = f"changed paths unknown: {commands.error}"
            elif commands & red_commands:
                match = "this row's tests include a red step"
                message = error.message
            else:
                match = "this row's tests include no reported red step"
            notices.append(BatchStopNotice(row, f"{error.detail}; {match}", f"{label}: {match}; {message}"))
        raise BatchRed(error, tuple(notices), rollback, main_tip, log, row_paths) from error


def batch_ancestor(checkout: Path, commit: str, tip: str, *, local_only: bool = False) -> bool:
    run_git = local_git if local_only else git
    result = run_git(checkout, "merge-base", "--is-ancestor", commit, tip)
    if result.returncode == 1:
        return False
    _ = good(result, "batch")
    return True


def _require_legacy_exclusion(checkout: BatchGateRun, tip: str) -> None:
    dropped = checkout.legacy_exclusion
    if isinstance(dropped, DroppedBatchCheckpoint) and batch_ancestor(checkout.production.checkout, dropped.commit, tip):
        raise checkpoint_gate.Stop("batch", "held", f"the survivor tip includes dropped checkpoint {dropped.commit}",
                                   "resolve the ancestor before you resend this checkpoint")


def _record_batch_stops(rows: tuple[BatchStopNotice, ...], stop: checkpoint_gate.Stop,
                        group_id: str) -> tuple[BatchStopNotice, ...]:
    """Save stop results without replacing completed results."""
    path = land_runs.results_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_name(path.name + ".lock")):
        results = land_runs.last_results()
        pending: list[BatchStopNotice] = []
        stops: list[str] = []
        time = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for notice in rows:
            request, detail, _ = notice
            last = results.get(request.commit)
            if last is not None:
                state = last.get("state")
                if last.get("landed") is True and (stop.state == "stopped" or (
                        last.get("production"), last.get("unit"), last.get("phase")) == (
                        request.production.name, request.unit.name, request.phase)):
                    continue
                if stop.state == "stopped" and (state in ("returned", "dropped")
                        or group_id and last.get("group_id") == group_id and state != "stopped"):
                    continue
            result: land_runs.LandResult = {
                "commit": request.commit, "production": request.production.name, "unit": request.unit.name,
                "phase": request.phase, "landed": False, "step": stop.step, "state": stop.state,
                "detail": detail, "time": time,
            }
            if group_id:
                result["group_id"] = group_id
            pending.append(notice)
            stops.append(json.dumps(result))
        if stops:
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except FileNotFoundError:
                lines = []
            write_text_atomic(path, "\n".join([*lines, *stops][-land_runs.KEPT_RESULTS:]) + "\n")
    return tuple(pending)


def run_batch_probes(red: BatchRed, commits: Sequence[str]) -> tuple[subprocess.CompletedProcess[str], ...]:
    """Test the selected modules in parallel on numbered copies of pinned main.

    An empty commit probes main alone. Each probe uses the checkpoint gate targets.
    """
    checkout = red.rollback.production.checkout
    outer = copies.COMMAND_LOCKS.get()
    try:
        owner = copies.source_owner(showrunner_checkout(red.rollback.production))
        with ExitStack() as held:
            probes: list[tuple[str, checkpoint_gate.CheckpointTestStep, checkpoint_gate.GateStepLaunch]] = []
            for commit in commits:
                before = copies.COMMAND_LOCKS.get()
                merge = copies.MergeRevision(commit) if commit else copies.NO_MERGE
                tree = held.enter_context(copies.standing(owner, checkout, copies.CommittedSource(red.main_tip),
                                                          merge=merge, step="test-modules"))
                # Keep the parent leases and this probe's copy lease.
                locks = (*outer, *(fd for fd in copies.COMMAND_LOCKS.get() if fd not in before))
                command = checkpoint_gate.batch_module_command(red.red[0], checkout, tree)
                assert command is not None
                # Check the targets before starting the probes.
                _ = checkpoint_gate.checkpoint_gate_targets(command, tree)
                with checkpoint_gate.merge_test_run():
                    submitted = checkpoint_gate.gate_step_command(checkpoint_gate.main_gate_command(command), tree, locks)
                probes.append((commit, checkpoint_gate.CheckpointTestStep("batch module probe", command, tree),
                               checkpoint_gate.GateStepLaunch(submitted, tree, locks, dict(os.environ))))
            results = checkpoint_gate.run_gate_step_commands([launch for _, _, launch in probes])
            with red.log.open("a", encoding="utf-8") as output:
                for (commit, _, _), result in zip(probes, results, strict=True):
                    _ = output.write(f"\nProbe {commit or 'main'} on {red.main_tip}\n")
                    _ = output.write(result.stdout + result.stderr)
                    _ = output.write(f"\nPROBE_EXIT={result.returncode}\n")
            for (_, step, _), result in zip(probes, results, strict=True):
                checkpoint_gate.stop_test_without_result(step, result, red.log, merge_head="")
            return results
    except (build_folders.CommandPublicationRefused, build_folders.PublicationNameHeld,
            build_folders.BuildFolderClaimHeld, build_folders.CopySourceBusy) as error:
        detail = f"batch module probe {checkpoint_gate.PLACEMENT_FAULT}. Gate status {GATE_PRELAUNCH_REFUSED_STATUS}. {error}"
        raise checkpoint_gate.Stop("test", "blocked", detail, f"Check the gate placement in {red.log}.") from error
    except (copies.CopyError, scratch.ScratchError) as error:
        raise checkpoint_gate.Stop("batch probe", "held", str(error), str(error)) from error


def finish_batch_stop(stop: checkpoint_gate.Stop, notices: Iterable[BatchStopNotice], *,
                      record_results: bool = True, group_id: str = "") -> int:
    """Send all stop notices and record the results."""
    rows = tuple(notices)
    checkpoint_gate.report(stop.step, stop.state, stop.detail.replace("\n", "; "))
    record_errors: list[str] = []
    protect_results = bool(group_id) or stop.state == "stopped"
    if record_results and protect_results and rows:
        try:
            rows = _record_batch_stops(rows, stop, group_id)
        except (OSError, UnicodeDecodeError) as error:
            record_errors.extend(f"{request.unit.name} phase {request.phase}: {error}" for request, _, _ in rows)
    for request, _, message in rows:
        print(f"send {request.unit.name}: {message}", flush=True)

    if record_results and not protect_results:
        for request, detail, _ in rows:
            if error := land_result_error(request, landed=False, step=stop.step, state=stop.state, detail=detail,
                                         group_id=group_id):
                record_errors.append(f"{request.unit.name} phase {request.phase}: {error}")
    for record_error in record_errors:
        print(f"land result: not recorded — {record_error}", flush=True)
    return checkpoint_gate.TREE_CHANGED_STATUS if stop.state == "cancelled" else 1


def batch_stop_notices(requests: tuple[MergeRequest, ...], stop: checkpoint_gate.Stop,
                       *, held_at: int | None = None) -> Iterable[BatchStopNotice]:
    if isinstance(stop, BatchRed):
        yield from stop.notices
        return
    for index, request in enumerate(requests):
        label = f"phase {request.phase} ({request.commit[:12]})"
        detail = stop.detail
        if held_at is not None and index > held_at:
            held = requests[held_at]
            detail = f"Not run because {held.unit.name} phase {held.phase} ({held.commit[:12]}) was held."
            message = detail
        elif isinstance(stop, MainConflict):
            message = f"{detail}; check your checkpoint against origin/main, resolve any conflict, and resend it"
        else:
            message = f"{detail}; {stop.message}"
        yield BatchStopNotice(request, detail, f"{label}: {' '.join(message.splitlines())}")


def finish_interrupted_batch(record: BatchResumeRecord, requests: tuple[MergeRequest, ...]) -> int:
    record.retire_after_stop()
    dropped = record.legacy_exclusion
    active = tuple(item for item in requests
                   if isinstance(dropped, NoBatchDrop) or item.commit != dropped.commit)
    stopped = batch_stopped()
    return finish_batch_stop(stopped, batch_stop_notices(active, stopped))


def run_batch_attempt(requests: tuple[MergeRequest, ...], log: Path,
                      batch_checkout: BatchGateRun) -> int:
    """Merge and test the batch once, then publish it or report the stop."""
    items: list[MergedBatchItem] = []
    tip = ""
    try:
        for request in requests:
            if ancestry(request):
                raise checkpoint_gate.Stop("ancestry", "held", "the batch item is already merged",
                                           "resume it alone with the single command")
            work_branch = checkpoint_work_branch(request, already_merged=False)
            commits, paths, own_paths, merge_head = merge_checked_checkpoint(request, batch_checkout=batch_checkout)
            check_publication_sources(request, commits)
            items.append(MergedBatchItem(request, work_branch, merge_head, paths, own_paths))

        first = items[0]
        shared = first.request
        docs_paths, gate_rows = checkpoint_test_selection((item.request, f"{item.merge_head}^1") for item in items)
        try:
            for row in gate_rows:
                require_merge_test_programs(row.merge_tests, row.production.checkout)
        except Refusal as error:
            raise checkpoint_gate.Stop("test", "failed", str(error),
                                       "repair the Merge tests command and resend the batch") from error
        paths_by_commit = {item.request.commit: item.paths for item in items if item.request in gate_rows}
        test_paths = {path for paths in paths_by_commit.values() for path in paths}
        non_test_paths = {path for item in items if item.request not in gate_rows for path in item.paths}
        tests_green = "merge tests"

        def retest(paths: tuple[str, ...], test_tip: str) -> None:
            nonlocal tests_green
            test_paths.update(set(paths) - non_test_paths)
            with ExitStack() as waits:
                for row in gate_rows:
                    _ = waits.enter_context(gate_wait(row.unit.worktree, row.phase, row.unit.name, row.commit))
                batch_checkout.expected_tip = test_tip
                tests_green = run_batch_tests(gate_rows[0], tuple(sorted(test_paths)), requests,
                                              lambda row: paths_by_commit.get(row.commit), log, batch_checkout)

        remote = f"refs/remotes/origin/{shared.production.merge_branch}"
        _ = good(git(shared.production.checkout, "fetch", "origin",
                     f"+refs/heads/{shared.production.merge_branch}:{remote}"), "test")
        batch_checkout.published_tip = good(git(shared.production.checkout, "rev-parse", remote), "test")
        paths = prepare_checkpoint(shared.production, first.merge_head, published_tip=batch_checkout.published_tip,
                                   batch_checkout=batch_checkout)
        test_tip = batch_checkout.expected_tip
        if not gate_rows:
            report_docs_tests_skipped(docs_paths)
        else:
            retest(paths, test_tip)
        _ = require_tested_tip(shared.production, test_tip)
        if gate_rows:
            batch_checkout.record.store_green(test_tip)
        try:
            try:
                with tested_main_push(shared.production, test_tip, retest if gate_rows else None,
                                      batch_checkout=batch_checkout) as candidate:
                    if not candidate.settings_only_merge and gate_rows:
                        batch_checkout.record.store_green(candidate.tip)
                    batch_checkout.record.keep_dropped_for_retry = isinstance(batch_checkout.legacy_exclusion,
                                                                             DroppedBatchCheckpoint)
                    tip = publish_checkpoint(shared, log.parent, candidate.tip)
                    if isinstance(shared.production, GateProduction):
                        advance_showrunner_checkout(shared.production, tip)
                    if isinstance(batch_checkout.legacy_exclusion, NoBatchDrop):
                        batch_checkout.record.retire()
                    published = promote(shared, tip, local_only=True)
                    for item in items:
                        delete_landed_branch(item.request, item.work_branch, published, tip)
            finally:
                if tip:
                    into(showrunner_checkout(shared.production), shared.production.merge_branch,
                         "the merge branch collects every unit's checkpoints", "the unit’s next checkpoint")
            finish_promotion(shared, published)
        finally:
            if tip:
                for item in items:
                    receipt_tip = tip if item == items[-1] else item.merge_head
                    record_pushed_merges(item.request.production, item.merge_head, item.request.commit, receipt_tip,
                                         phase_id=item.request.phase, issue=str(checkpoint_plan(item.request)))
                notify_published_style(shared.production, first.merge_head, tip)
        review_docs = tuple(dict.fromkeys(item.request.parent_production.doc for item in items))
        publish_review_after_promotion(shared.production, record=shared.staff_record, review_docs=review_docs,
                                       published=(item.merge_head for item in items))
        for item in items:
            result = tests_green if item.request in gate_rows else DOCS_TESTS_SKIPPED
            finish_checkpoint(item.request, item.merge_head, result)
        return 0
    except ValidationPushFailed as error:
        if isinstance(error, CheckpointValidationFailed):
            batch_checkout.record.retire()
        return report_validation_push_stop(error, tuple((item.request, item.own_paths) for item in items))
    except BatchStopped:
        return finish_interrupted_batch(batch_checkout.record, requests)
    except (OSError, ValueError, checkpoint_gate.Stop) as error:
        stop = error if isinstance(error, checkpoint_gate.Stop) else checkpoint_gate.Stop(
            "run", "failed", str(error), "the showrunner will inspect the failed command")
        held_at = len(items) if stop.state == "held" and len(items) < len(requests) else None
        return finish_batch_stop(stop, batch_stop_notices(requests, stop, held_at=held_at))


def checkpoint_completed(request: MergeRequest, upstream: str) -> bool:
    """Require both publication and the promotion marker for the local merge."""
    checkout = request.production.checkout
    try:
        if git(checkout, "merge-base", "--is-ancestor", request.commit, upstream).returncode or not merged(request):
            return False
        merge_head = merged_checkpoint(request)
        return (git(checkout, "merge-base", "--is-ancestor", merge_head, upstream).returncode == 0
                and production_checkpoint_step_record(request.production, merge_head, "promotion").exists())
    except (checkpoint_gate.Stop, OSError, ValueError):
        return False


def finish_deferred_publication(production: ProductionDocument, deferred: DeferredPublication) -> int:
    """Run the shared publication steps once for every resumed row, as the batch route does."""
    rows = deferred.rows
    if not rows:
        return 0
    last = rows[-1].request
    try:
        finish_promotion(last, rows[-1].published)
        review_docs = tuple(dict.fromkeys(row.request.parent_production.doc for row in rows))
        publish_review_after_promotion(production, record=last.staff_record, review_docs=review_docs,
                                       published=(row.merge_head for row in rows))
        for row in rows:
            finish_checkpoint(row.request, row.merge_head, row.tests_green)
        return 0
    except checkpoint_gate.Stop as error:
        return max(report_checkpoint_stop(row.request, error) for row in rows)
    except (OSError, ValueError) as error:
        checkpoint_gate.report("run", "failed", str(error).replace("\n", "; "))
        for row in rows:
            record_land(row.request, landed=False, step="run", state="failed", detail=str(error))
            print(f"send {row.request.unit.name}: the showrunner will inspect the failed command")
        return 1


def resume_merged_items(record: BatchResumeRecord) -> tuple[tuple[MergeRequest, ...], int]:
    """Resume each merged item through the single route, and return the items still to merge.

    Each row pushes, promotes and records its own merge. The shared publication steps run
    once after the last row. A stop leaves them to the rerun, which resumes the same rows.
    A red test or main conflict returns every pending row.
    """
    push_scope: StandaloneCheckpointPush | ResumedBatchPush = STANDALONE_CHECKPOINT_PUSH
    checkpoints = record.active_checkpoints()
    unpublished = record.unpublished_checkpoints
    production = checkpoints[0].production
    upstream = f"refs/remotes/origin/{production.merge_branch}"
    if unpublished and isinstance(unpublished[0].push, ValidateAndPush):
        merge_parents = tuple((item, f"{merged_checkpoint(item)}^1") for item in unpublished)
        try:
            own_paths = {item.commit: _unit_paths(item, changed_paths(item, parent)) for item, parent in merge_parents}
        except (checkpoint_gate.Stop, OSError, ValueError):
            # Request inspection if Git cannot recover all ownership.
            own_paths = {}
        push_scope = ResumedBatchPush(own_paths)
    completed = frozenset(index for index, row in enumerate(checkpoints) if checkpoint_completed(row, upstream))
    deferred = DeferredPublication()
    try:
        return resume_rows(record, push_scope, completed, deferred)
    finally:
        if deferred.tip:
            notify_published_style(production, deferred.style_head, deferred.tip)


def resume_rows(record: BatchResumeRecord, push_scope: StandaloneCheckpointPush | ResumedBatchPush,
                completed: frozenset[int], deferred: DeferredPublication) -> tuple[tuple[MergeRequest, ...], int]:
    remaining: list[MergeRequest] = []
    status = 0
    failed: dict[str, MergeRequest] = {}
    checkpoints = record.active_checkpoints()
    unpublished = record.unpublished_checkpoints
    production = checkpoints[0].production
    checkout = production.checkout
    upstream = f"refs/remotes/origin/{production.merge_branch}"
    for index, request in enumerate(checkpoints):
        cause = failed.get(request.unit.staff_id)
        if cause is not None:
            label = f"{cause.unit.name} phase {cause.phase} ({cause.commit[:12]})"
            status = report_checkpoint_stop(request, checkpoint_gate.Stop(
                "ancestry", "failed", f"later item follows {label}, which failed",
                f"resolve {label}, then resend this checkpoint"))
            continue
        if not merged(request):
            remaining.append(request)
            continue
        checkpoint_gate.report("batch", "resume", f"{request.unit.name} phase {request.phase} is already merged")
        pending_rows = (*remaining, *(row for later, row in enumerate(checkpoints[index:], index)
                                      if later not in completed))
        head = good(git(checkout, "rev-parse", "HEAD"), "merge")
        start_tip = head
        if unpublished and git(checkout, "merge-base", "--is-ancestor", unpublished[0].commit, upstream).returncode == 1:
            start_tip = good(git(checkout, "rev-parse", f"{merged_checkpoint(unpublished[0])}^1"), "merge")
        published_tip = good(git(checkout, "rev-parse", upstream), "merge")
        rollback = BatchGateRun(production, start_tip, head, published_tip, record, record.legacy_exclusion)
        try:
            resumed = run(request, push_scope=push_scope, batch_rows=pending_rows,
                          batch_checkout=rollback if pending_rows else NO_BATCH_GATE_RUN, shared=deferred)
        except ValidationPushFailed as error:
            assert isinstance(push_scope, ResumedBatchPush)
            if isinstance(error, CheckpointValidationFailed):
                record.retire()
            pending = (*remaining, *(item for item in checkpoints[index:]
                                     if item in unpublished or not merged(item)))
            status = report_validation_push_stop(
                error, tuple((item, push_scope.own_paths_by_commit.get(item.commit, ())) for item in pending))
            return (), status
        except checkpoint_gate.Stop as error:
            return (), finish_batch_stop(error, batch_stop_notices(pending_rows, error))
        except BatchStopped:
            return (), finish_interrupted_batch(record, pending_rows)
        if resumed:
            status = resumed
            failed[request.unit.staff_id] = request
    return tuple(remaining), finish_deferred_publication(production, deferred) or status


def unpushed_checkpoint_sources(production: ProductionDocument, published: str) -> set[str]:
    merges = good(git(production.checkout, "log", "--first-parent", "--merges", "--format=%P%x09%s",
                      f"{published}..HEAD"), "batch")
    sources: set[str] = set()
    for line in merges.splitlines():
        parents, _, subject = line.partition("\t")
        source = parents.split()[1]
        if re.fullmatch(rf"Merge {unit_names.NAME.pattern} phase .+ \({source[:7]}\) into \S+", subject):
            sources.add(source)
    return sources


def tracking_branch(checkout: Path, revision: str) -> str:
    """Keep revision suffixes for resolution after the branch refresh."""
    match = re.match(r"^(?:(?:refs/)?remotes/)?origin/(.+)", revision)
    if not match:
        return ""
    branch = re.split(r"[~^:]|@\{", match[1], maxsplit=1)[0]
    if git(checkout, "check-ref-format", f"refs/heads/{branch}").returncode:
        raise Refusal(f"Invalid origin branch in {revision}")
    if branch == "HEAD":
        target = git(checkout, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
        if target.stdout.startswith("refs/remotes/origin/"):
            return target.stdout.strip().removeprefix("refs/remotes/origin/")
    return branch


def resolve_batch_checkpoints(requests: tuple[MergeRequest, ...]) -> tuple[MergeRequest, ...]:
    checkout = requests[0].production.checkout
    named = tuple(tracking_branch(checkout, request.commit) for request in requests)
    branches = dict.fromkeys(branch or request.unit.branch for branch, request in zip(named, requests, strict=True)
                             if branch or not isinstance(request.unit, RetiredUnit))
    _ = fetch_origin_heads(checkout, "--no-write-fetch-head", branches=tuple(branches),
                           required=tuple(filter(None, named)))
    resolved: dict[int, MergeRequest] = {}
    for index, request in enumerate(requests):
        try:
            resolved[index] = resolved_checkpoint(request)
        except checkpoint_gate.Stop:
            continue
    if len(resolved) < len(requests):
        _ = fetch_origin_heads(checkout, "--no-write-fetch-head")
        for index, request in enumerate(requests):
            if index in resolved:
                continue
            try:
                resolved[index] = resolved_checkpoint(request)
            except checkpoint_gate.Stop as error:
                raise Refusal(f"{request.unit.name} phase {request.phase}: {error}") from error
    return tuple(resolved[index] for index in range(len(requests)))


def batch_resume_path(production: ProductionDocument) -> Path:
    """Locate the resume record from the showrunner checkout."""
    filename = f"checkpoint-batches/{production.merge_branch}"
    return checkpoint_record_path(production, filename, "batch")


def batch_merge_state(suffix: str) -> (
        LegacyBatchMerge | InFlightBatchMerge | PendingGateBatch | GreenGateBatch | InvalidBatchMerge):
    saved_drop = rf"(?:dropped\t({MERGE_TARGET_ID.pattern})\n(?:drop-detail\t([^\n]+)\n)?)?"
    saved_green = rf"(?:green\t({MERGE_TARGET_ID.pattern})\n)?"
    if state := re.fullmatch(rf"in-flight\t-\n{saved_drop}{saved_green}", suffix):
        dropped, drop_detail, green = state.groups()
        drop = DroppedBatchCheckpoint(dropped, drop_detail or "") if dropped else NO_BATCH_DROP
        return GreenGateBatch(drop, green) if green else PendingGateBatch(drop)
    target = suffix.removeprefix("in-flight\t").removesuffix("\n")
    if suffix == f"in-flight\t{target}\n" and MERGE_TARGET_ID.fullmatch(target):
        return InFlightBatchMerge(target)
    legacy_rows = [line.partition("\t") for line in suffix.splitlines()]
    if all(name == "main" and MERGE_TARGET_ID.fullmatch(commit) for name, _, commit in legacy_rows):
        return LegacyBatchMerge(tuple(commit for _, _, commit in legacy_rows))
    return InvalidBatchMerge()


class SavedDropOwner(NamedTuple):
    unit: str
    phase: str


class SavedBatchRows(NamedTuple):
    text: str
    commits: frozenset[str]
    suffix: str

    def merge_state(self) -> LegacyBatchMerge | InFlightBatchMerge | PendingGateBatch | GreenGateBatch:
        if not self.commits:
            raise ValueError("the batch resume record has no checkpoints")
        state = batch_merge_state(self.suffix)
        if isinstance(state, InvalidBatchMerge):
            raise ValueError("invalid batch merge state")
        if isinstance(state, (PendingGateBatch, GreenGateBatch)):
            drop = state.dropped_commit
            if isinstance(drop, DroppedBatchCheckpoint) and (drop.commit not in self.commits or len(self.commits) < 2):
                raise ValueError("the batch record names an invalid dropped checkpoint")
        return state

    def pending_without_drop(self) -> bool:
        state = batch_merge_state(self.suffix)
        return (isinstance(state, (LegacyBatchMerge, InFlightBatchMerge))
                or isinstance(state, PendingGateBatch) and isinstance(state.dropped_commit, NoBatchDrop))

    def has_published_checkpoint(self, checkout: Path, published: str) -> bool:
        probe = local_git(checkout, "cat-file", "--batch-check=%(objecttype)",
                          input_text="".join(f"{commit}\n" for commit in self.commits))
        types = probe.stdout.splitlines()
        # A batch diagnostic has no commit ID. Retry in order to keep the first decisive result.
        retry = probe.returncode or probe.stderr or len(types) != len(self.commits)
        for index, commit in enumerate(self.commits):
            if retry:
                single = local_git(checkout, "cat-file", "--batch-check=%(objecttype)", input_text=f"{commit}\n")
                object_type = good(single, "batch")
                if single.stderr:
                    raise ValueError(f"saved checkpoint {commit}: expected commit type, Git reported {single.stderr.strip()}")
            else:
                object_type = types[index]
            if object_type == f"{commit} missing":
                continue
            if object_type != "commit":
                raise ValueError(f"saved checkpoint {commit}: expected commit type, Git reported {object_type}")
            if batch_ancestor(checkout, commit, published, local_only=True):
                return True
        return False

    def dropped_owner(self, commit: str) -> SavedDropOwner:
        arguments = [line[len(commit) + 1:] for line in self.text.splitlines() if line.startswith(f"{commit}\t")]
        if len(arguments) != 1:
            raise Refusal(f"the batch record does not identify one owner for the dropped checkpoint {commit}")
        parser = checkpoint_parser(batch_item=True, saved_item=True)
        args = parser.parse_args(shlex.split(arguments[0]))
        require_unit_arguments(parser, args)
        return SavedDropOwner(unit_names.name(cast(str, args.unit)), cast(str, args.phase))


def saved_batch_rows(data: str) -> SavedBatchRows:
    """Keep the exact argument lines and the commit IDs they name."""
    lines = data.splitlines(keepends=True)
    commits: set[str] = set()
    merge_start = len(lines)
    for index, line in enumerate(lines):
        commit, separator, arguments = line.partition("\t")
        if not MERGE_TARGET_ID.fullmatch(commit):
            merge_start = index
            break
        if not separator or not line.endswith("\n") or not arguments.strip():
            raise ValueError("invalid batch checkpoint row")
        commits.add(commit)
    return SavedBatchRows("".join(lines[:merge_start]), frozenset(commits), "".join(lines[merge_start:]))


def _batch_resume_commits(data: bytes) -> frozenset[str]:
    """Read the commit IDs in a saved batch."""
    rows = saved_batch_rows(data.decode("utf-8"))
    state = rows.merge_state()
    if isinstance(state, InFlightBatchMerge):
        return rows.commits | {state.target}
    if isinstance(state, LegacyBatchMerge):
        return rows.commits.union(state.targets)
    if isinstance(state, GreenGateBatch):
        return rows.commits | {state.tip}
    return rows.commits


BATCH_RESUME_MAX_BYTES = 8 * 1024 * 1024


class SavedBatchUsesTip(NamedTuple):
    path: Path


class NoSavedBatchUse(NamedTuple):
    pass


class _MissingBatchFolder(NamedTuple):
    pass


class UnreadableBatchRecord(Exception):
    """A record or folder could not be checked for use of the tip."""


@contextmanager
def _batch_inspection(path: Path) -> Generator[None]:
    try:
        yield
    except (OSError, ValueError, RecursionError) as error:
        raise UnreadableBatchRecord(f"cannot read the batch resume record ({path}): {error}") from error


@contextmanager
def _open_batch_entry(path: Path, inspected: os.stat_result, *, parent: int | None = None) -> Generator[int]:
    name = path if parent is None else path.name
    with _batch_inspection(path):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        if stat.S_ISDIR(inspected.st_mode):
            flags |= os.O_DIRECTORY
        elif not stat.S_ISREG(inspected.st_mode):
            raise ValueError("expected a folder or a regular file")
        descriptor = os.open(name, flags, dir_fd=parent)
        try:
            opened = os.fstat(descriptor)
            if (stat.S_IFMT(opened.st_mode) != stat.S_IFMT(inspected.st_mode)
                    or not os.path.samestat(inspected, opened)):
                raise ValueError("the entry changed before open")
            yield descriptor
            present = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not os.path.samestat(inspected, present):
                raise ValueError("the entry changed during inspection")
        finally:
            os.close(descriptor)


@contextmanager
def _optional_batch_folder(path: Path, parent: int) -> Generator[int | _MissingBatchFolder]:
    with _batch_inspection(path):
        try:
            status = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            yield _MissingBatchFolder()
            return
        if not stat.S_ISDIR(status.st_mode):
            raise ValueError("expected a folder")
        with _open_batch_entry(path, status, parent=parent) as folder:
            yield folder


def _find_batch_record(path: Path, folder: int, commit: str) -> SavedBatchUsesTip | NoSavedBatchUse:
    for name in os.listdir(folder):
        child = path / name
        with _batch_inspection(child):
            status = os.stat(name, dir_fd=folder, follow_symlinks=False)
        if stat.S_ISREG(status.st_mode) and is_staging_file_name(name):
            continue
        with _open_batch_entry(child, status, parent=folder) as descriptor:
            if stat.S_ISDIR(status.st_mode):
                use = _find_batch_record(child, descriptor, commit)
                if isinstance(use, SavedBatchUsesTip):
                    return use
            else:
                with os.fdopen(descriptor, "rb", closefd=False) as source:
                    data = source.read(BATCH_RESUME_MAX_BYTES + 1)
                if len(data) > BATCH_RESUME_MAX_BYTES:
                    raise ValueError("the batch record is too large")
                if commit in _batch_resume_commits(data):
                    return SavedBatchUsesTip(child)
    return NoSavedBatchUse()


def _batch_use_in_git_directory(path: Path, directory: int, commit: str) -> SavedBatchUsesTip | NoSavedBatchUse:
    records = path / "checkpoint-batches"
    with _optional_batch_folder(records, directory) as folder:
        if isinstance(folder, _MissingBatchFolder):
            return NoSavedBatchUse()
        return _find_batch_record(records, folder, commit)


def _batch_use_in_linked_worktrees(path: Path, common: int, commit: str) -> SavedBatchUsesTip | NoSavedBatchUse:
    with _optional_batch_folder(path, common) as worktrees_folder:
        if isinstance(worktrees_folder, _MissingBatchFolder):
            return NoSavedBatchUse()
        for name in os.listdir(worktrees_folder):
            child = path / name
            with _batch_inspection(child):
                status = os.stat(name, dir_fd=worktrees_folder, follow_symlinks=False)
                if not stat.S_ISDIR(status.st_mode):
                    raise ValueError("expected a linked worktree Git directory")
            with _open_batch_entry(child, status, parent=worktrees_folder) as directory:
                use = _batch_use_in_git_directory(child, directory, commit)
                if isinstance(use, SavedBatchUsesTip):
                    return use
    return NoSavedBatchUse()


def saved_batch_use(checkout: git_files.Checkout, commit: str) -> SavedBatchUsesTip | NoSavedBatchUse:
    """Check saved batches in this clone for use of the commit."""
    common = checkout.common_dir
    linked = common / "worktrees"
    with _open_batch_entry(common, checkout.common_dir_status) as directory:
        use = _batch_use_in_git_directory(common, directory, commit)
        if isinstance(use, SavedBatchUsesTip):
            return use
        use = _batch_use_in_linked_worktrees(linked, directory, commit)
        if isinstance(use, SavedBatchUsesTip):
            return use
    if checkout.git_dir == common or checkout.git_dir.parent == linked:
        return NoSavedBatchUse()
    with _open_batch_entry(checkout.git_dir, checkout.git_dir_status) as directory:
        return _batch_use_in_git_directory(checkout.git_dir, directory, commit)


def bad_batch_record(path: Path, error: Exception) -> Refusal:
    cause = " ".join(str(error).splitlines())
    clear_step = "check that no batch runs, remove this file, then resend the batch"
    return Refusal(f"cannot read batch record {path}: {cause}. {clear_step}")


@contextmanager
def batch_resume_record(production: GateProduction, requests: tuple[MergeRequest, ...],
                        published: str) -> Generator[BatchResumeRecord]:
    """Use an exact green batch or start a new one from the showrunner tip."""
    checkout = production.checkout
    path = batch_resume_path(production)
    record = BatchResumeRecord(path, requests, ())
    rows = record.checkpoint_rows()
    matching_rows = False
    try:
        saved_rows = saved_batch_rows(path.read_text(encoding="utf-8"))
        state = saved_rows.merge_state()
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as error:
        raise bad_batch_record(path, error) from error
    else:
        matching_rows = saved_rows.text == rows
        if not matching_rows:
            if saved_rows.has_published_checkpoint(checkout, published):
                raise Refusal("the queued batch arguments or checkpoint commits changed; resend the original batch")
            if isinstance(state, (PendingGateBatch, GreenGateBatch)) and isinstance(
                    dropped := state.dropped_commit, DroppedBatchCheckpoint):
                try:
                    owner = saved_rows.dropped_owner(dropped.commit)
                except (Refusal, ValueError) as error:
                    raise bad_batch_record(path, error) from error
                if error := saved_drop_result_error(production.name, owner, dropped):
                    raise Refusal(f"could not record the drop of {owner.unit} phase {owner.phase}: {error}")
            path.unlink()
            checkpoint_gate.report("batch", "retired", "the stale batch record has no published row; test the changed rows")
        elif isinstance(state, (PendingGateBatch, GreenGateBatch)):
            dropped = state.dropped_commit
            if isinstance(dropped, DroppedBatchCheckpoint):
                record.legacy_exclusion = dropped
            if (isinstance(state, GreenGateBatch) and gate_has_green_tip(production, state.tip)
                    and batch_ancestor(checkout, published, state.tip)):
                sources = unpushed_checkpoint_sources(production, published)
                record.unpublished_checkpoints = tuple(item for item in record.active_checkpoints()
                                                       if item.commit in sources)
                if record.unpublished_checkpoints:
                    record.green_tip = state.tip
                    checkpoint_gate.report("batch", "resume", f"a test run ended green on {state.tip}; publishing that commit")
    try:
        if not record.green_tip:
            if matching_rows or not {item.commit for item in requests}.isdisjoint(
                    unpushed_checkpoint_sources(production, published)):
                head = good(git(checkout, "rev-parse", "HEAD"), "batch")
                checkpoint_gate.report("batch", "restart", f"no test run ended green on {head}; "
                                       + f"merge and test again from {production.start_tip}")
            single_green_path(production).unlink(missing_ok=True)
            start_gate_checkout(production, published)
            path.parent.mkdir(parents=True, exist_ok=True)
            record.store_pending()
        yield record
        upstream = f"refs/remotes/origin/{production.merge_branch}"
        if (not record.interrupted and not record.retirement_attempted and not record.keep_dropped_for_retry
                and (not record.green_tip or batch_ancestor(checkout, record.green_tip, upstream))):
            record.retire()
    except BatchStopped:
        record.retire_after_stop()
        raise


def saved_drop_result_error(production: str, owner: SavedDropOwner, dropped: DroppedBatchCheckpoint) -> str:
    """Verify or restore the result without repeating the drop notice."""
    result = land_runs.last_results().get(dropped.commit)
    if (result is not None and result.get("state") == "dropped" and result.get("step") == "red"
            and result.get("landed") is False and result.get("production") == production
            and result.get("unit") == owner.unit and result.get("phase") == owner.phase
            and (not dropped.detail or result.get("detail") == dropped.detail)):
        return ""
    if not dropped.detail:
        return "the batch record has no drop reason"
    try:
        land_runs.record_result(commit=dropped.commit, production=production, unit=owner.unit, phase=owner.phase,
                                landed=False, step="red", state="dropped", detail=dropped.detail)
    except (OSError, UnicodeDecodeError) as error:
        return str(error)
    return ""


@dataclass(frozen=True)
class _GroupBatch:
    production: GateProduction
    requests: Mapping[land_queue.BatchCommit, MergeRequest]

    def test_selection(self, group: merge_group_record.GroupRecord,
                       main: str) -> tuple[frozenset[str], tuple[MergeRequest, ...]]:
        return checkpoint_test_selection((request, main) for request in self.gate_requests(group))

    def pending(self, group: merge_group_record.GroupRecord) -> tuple[MergeRequest, ...]:
        return tuple(self.requests[member.row] for member in group.members
                     if member.row in self.requests and member.outcome is merge_bisect.Outcome.PENDING)

    def gate_requests(self, group: merge_group_record.GroupRecord) -> tuple[MergeRequest, ...]:
        excluded = group.refused_inputs.union(member.row for member in group.members
                                              if member.published_tip and not member.completion_receipt)
        return tuple(request for row, request in self.requests.items() if row not in excluded)

    def inputs(self, main: str, base: str) -> merge_group_record.Pinned:
        policy: list[merge_group_record._JsonValue] = []  # pyright: ignore[reportPrivateUsage]
        for request in self.requests.values():
            policy.append({"push": "git" if isinstance(request.push, GitPush) else "validate_and_push",
                           "kind": type(request.kind).__name__,
                           "tests": [command[0] if command == checkpoint_gate.CHANGED_CRATES_AND_DEPENDENTS
                                     else shlex.join(command) for command in request.merge_tests],
                           "flakes": [*sorted(request.flakes)],
                           "flaky_tests": [*sorted(request.flaky_tests)]})
        return merge_group_record.Pinned(self.production.merge_branch, self.production.name, policy, main, base)


class _GroupBaseMoved(Exception):
    """The upstream moved beyond the inputs of the saved gate."""


class _GroupItemBlocked(checkpoint_gate.Stop):
    """An unstarted claim needs a List item."""


class _GroupRowRefused(Exception):
    def __init__(self, row: land_queue.BatchCommit, detail: str) -> None:
        super().__init__(detail)
        self.row: land_queue.BatchCommit = row


class _ValidationChangedTree(Exception):
    def __init__(self, tip: str) -> None:
        super().__init__(tip)
        self.tip: str = tip


def _find_saved_group(production: ProductionDocument,
                      rows: tuple[land_queue.BatchCommit, ...]) -> merge_group_record.GroupRecord | None:
    folder = land_runs.state_dir() / "groups"
    first = rows[0].commit[:8]
    active = sorted(folder.glob("g-*.json"), reverse=True)
    archived = sorted((folder / "done").glob(f"g-*-{first}.json"), reverse=True)
    for paths in (active, archived):
        matches: list[merge_group_record.GroupRecord] = []
        completed = None
        for path in paths:
            try:
                group = merge_group_record.load(path.stem)
            except FileNotFoundError:
                continue
            if (group.pinned.production, group.pinned.merge_branch) != (production.name, production.merge_branch):
                continue
            same_rows = group.intent_inputs().rows == rows
            if group.step is merge_group_record.Step.DONE:
                refused = not group.pinned.start_tip and group.counts.changes == group.counts.pending
                if same_rows and completed is None and not refused:
                    completed = group
            elif same_rows or any(member.row in rows and member.outcome is merge_bisect.Outcome.PENDING
                                  for member in group.members):
                matches.append(group)
        if len(matches) > 1:
            ids = ", ".join(group.group_id for group in matches)
            raise Refusal(f"The batch overlaps groups {ids}. Resume each saved group separately.")
        if matches:
            return matches[0]
        if completed is not None:
            return completed
    return None


def _matching_group(batch: _GroupBatch) -> merge_group_record.GroupRecord | None:
    return _find_saved_group(batch.production, tuple(batch.requests))


def finish_stopped_batch(requests: tuple[MergeRequest, ...], *, group_id: str = "") -> int:
    """Report a stopped batch and keep outcomes from the saved group."""
    if group_id and (reason := land_queue.interruption(group_id)):
        checkpoint_gate.report("batch", "stopped", reason)
        return 1
    stop = batch_stopped()
    if not requests:
        return finish_batch_stop(stop, ())
    try:
        if group_id:
            group = merge_group_record.load(group_id)
        else:
            resolved: list[MergeRequest] = []
            for request in requests:
                try:
                    resolved.append(resolved_checkpoint(request, local_only=True))
                except checkpoint_gate.Stop:
                    resolved.append(request)
            requests = tuple(resolved)
            rows = tuple(land_queue.BatchCommit(request.unit.name, request.phase, request.commit)
                         for request in requests)
            group = _find_saved_group(requests[0].production, rows)
    except (OSError, ValueError, Refusal) as error:
        checkpoint_gate.report("record", "warning", str(error))
        return finish_batch_stop(stop, (), record_results=False)
    if group is not None:
        group_id = group.group_id
        pending = {member.row for member in group.members if member.outcome is merge_bisect.Outcome.PENDING}
        requests = tuple(request for request in requests
                         if land_queue.BatchCommit(request.unit.name, request.phase, request.commit) in pending)
    return finish_batch_stop(stop, batch_stop_notices(requests, stop), group_id=group_id)


def _group_scope(batch: _GroupBatch, group: merge_group_record.GroupRecord, main: str, base: str,
                 gate_rows: tuple[MergeRequest, ...] | None = None) -> frozenset[str]:
    checkout = batch.production.checkout
    if gate_rows is None:
        _, gate_rows = batch.test_selection(group, main)
    paths = {path for request in gate_rows for path in changed_paths(request, main)}
    paths.update(good(git(checkout, "diff", "--name-only", "--no-renames", main, base), "scope").splitlines())
    return frozenset(paths)


def _checkout_group_tip(production: GateProduction, tip: str) -> None:
    checkout = production.checkout
    require_closed_merge(checkout)
    if good(git(checkout, "status", "--porcelain", "--untracked-files=no"), "gate checkout"):
        raise Refusal(f"{checkout} has tracked changes. Inspect the gate checkout before you resend the group.")
    _ = good(git(checkout, "switch", "--detach", "--no-overwrite-ignore", tip), "gate checkout")


def _integrate_group_main(production: GateProduction, base: str, main: str) -> str:
    if batch_ancestor(production.checkout, base, main):
        _checkout_group_tip(production, main)
        return main
    _checkout_group_tip(production, base)
    merge_main_commit(production, main)
    return good(git(production.checkout, "rev-parse", "HEAD"), "batch")


def _group_main(production: GateProduction) -> str:
    return good(git(production.checkout, "rev-parse", "refs/remotes/origin/main"), "batch")


def _start_group(batch: _GroupBatch, published: str, claimed: merge_group_record.GroupRecord
                 ) -> merge_group_record.GroupRecord:
    try:
        members = tuple(member if member.item else replace(member, item=_checkpoint_item(batch.requests[member.row]).item)
                        for member in claimed.members)
    except checkpoint_gate.Stop as error:
        raise _GroupItemBlocked(error.step, error.state, error.detail, error.message) from error
    production = batch.production
    checkout = production.checkout
    require_closed_merge(checkout)
    start_gate_checkout(production, published)
    main = _group_main(production)
    _, gate_rows = batch.test_selection(claimed, main)
    require_merge_test_programs(tuple(dict.fromkeys(command for request in gate_rows
                                                     for command in request.merge_tests)), checkout)
    start = good(git(checkout, "rev-parse", "HEAD"), "batch")
    base = _integrate_group_main(production, start, main)
    commits = tuple(dict.fromkeys(row.commit for row in batch.requests))
    contains = {commit: frozenset(parent for parent in commits
                                  if parent != commit and batch_ancestor(checkout, parent, commit))
                for commit in commits}
    members = _resolve_member_items(batch, members, base)
    pinned = batch.inputs(main, base)
    scope = _group_scope(batch, claimed, main, base, gate_rows)
    return claimed._save(lambda current: replace(  # pyright: ignore[reportPrivateUsage]
        current, members=members, pinned=pinned, base_commit=base, contains=contains, scope=scope,
        upstream_commit=published))


def _resolve_member_items(batch: _GroupBatch, members: tuple[merge_group_record.Member, ...], base: str
                          ) -> tuple[merge_group_record.Member, ...]:
    """Give each pending member with no saved items the items of its own delivery onto base, once.

    Only a member that the queue saved before List 2467 one source lacks them. Saved items stay as they are.
    """
    from scripts.production import merge_records

    resolved: list[merge_group_record.Member] = []
    for member in members:
        if member.items or member.outcome is not merge_bisect.Outcome.PENDING:
            resolved.append(member)
            continue
        try:
            items = request_items(batch.requests[member.row], base)
        except (merge_records.DeliveryInputRefused, merge_records.DeliveryItemConflict):
            # The merge of this row refuses it again and returns it alone; the other rows continue (rule B).
            items = ()
        except merge_records.MergeRecordRefused as error:
            raise _GroupItemBlocked("batch", "held", f"{member.row.unit} {member.row.phase}: {error}",
                                    "name the List item, then send the checkpoint again") from error
        resolved.append(replace(member, items=items))
    return tuple(resolved)


def _save_missing_member_items(batch: _GroupBatch, group: merge_group_record.GroupRecord, base: str
                               ) -> merge_group_record.GroupRecord:
    """Resolve and save the items of pending members that have none, before a merge uses them."""
    if all(member.items for member in group.members if member.outcome is merge_bisect.Outcome.PENDING):
        return group
    members = _resolve_member_items(batch, group.members, base)
    return group.save_member_items({member.row: member for member in members
                                    if member.outcome is merge_bisect.Outcome.PENDING})


def _with_member_items(batch: _GroupBatch, group: merge_group_record.GroupRecord) -> _GroupBatch:
    """Give each request the List items that its row saved. The saved set is the only source for a group row.

    The merge of the row keeps only the items of its own work.
    """
    saved = {member.row: member.items for member in group.members}
    return replace(batch, requests={row: request._replace(items=saved.get(row, request.items))
                                    for row, request in batch.requests.items()})


def _group_log(group: merge_group_record.GroupRecord, run_id: str) -> Path:
    return land_runs.state_dir().absolute() / "groups" / "logs" / group.group_id / f"{run_id.rsplit('/', 1)[-1]}.log"


def _subset_run_limit() -> int:
    def nonnegative(value: str) -> int:
        if re.fullmatch(r"[0-9]+", value) is None:
            raise ValueError("Use a nonnegative whole number.")
        return int(value)

    config = conf.read("merge_groups")
    if not isinstance(config.settings, dict) and config.settings.missing:
        return 30
    return config.value("subset_run_limit", nonnegative, default=30)


def _group_filing_cause(key: merge_group_record.FailureKey, run: merge_group_record.Evidence, *,
                        main_red: bool) -> BlockingCause:
    if main_red or run.purpose is merge_bisect.Purpose.MAIN and (key.command, key.name) not in run.result.retried:
        return BlockingCause.MAIN_RED
    return BlockingCause.INTERMITTENT


def _group_failure_key(group: merge_group_record.GroupRecord, event: merge_bisect.EventResult
                       ) -> merge_group_record.FailureKey:
    key = merge_group_record.FailureKey.from_event(event)
    return replace(key, run_id=group.evidence_id(key.run_id))


def _group_list_destination(receipt: str) -> ListDestination:
    keeper, _, item = receipt.partition("/")
    return ListDestination(staff.StaffId(keeper), int(item.removeprefix("L")))


def _restore_group_filing_holds(group: merge_group_record.GroupRecord) -> None:
    rows = land_queue.read_items()
    if isinstance(rows, land_queue.NoLine):
        return
    runs = {run.subset_id: run for run in group.evidence}
    events = group.plan.file_now if group.plan is not None else ()
    main_red = {_group_failure_key(group, event) for event in events if event.main_red}
    receipts: dict[tuple[str, Path, BlockingCause], ListDestination] = {}
    for item in group.failure_items:
        key = item.key
        cause = _group_filing_cause(key, runs[key.run_id], main_red=key in main_red)
        receipts[key.name, _group_log(group, key.run_id), cause] = _group_list_destination(item.receipt)

    def saved(module: str, log: Path, group_id: str, cause: BlockingCause) -> land_queue.FilingResult:
        if group_id == group.group_id and (destination := receipts.get((module, log, cause))) is not None:
            return FiledBlockingItem(destination)
        return land_queue.FilingFailed.STILL_UNFILED

    with land_queue.edited() as items, cancellation.deferred_stops():
        replacements: dict[str, str] = {}
        for row in items:
            cancellation.check()
            if blockers := row.get("held_on"):
                land_queue._retry_failed_filings(blockers, replacements, saved)  # pyright: ignore[reportPrivateUsage]
                row["held_on"] = list(dict.fromkeys(replacements.get(blocker, blocker) for blocker in blockers))


def _save_group_failure_receipts(batch: _GroupBatch, group: merge_group_record.GroupRecord, *,
                                 final: bool = False) -> merge_group_record.GroupRecord:
    events = (merge_bisect.results(replace(group.plan, hold=None)).events if final and group.plan is not None
              else group.plan.file_now if group.plan is not None else ())
    by_key = {_group_failure_key(group, event): event for event in events
              if event.state is not merge_bisect.EventState.EXPLAINED or event.main_red}
    missing = group.missing_final_failure_items if final else group.missing_failure_items
    runs = {run.subset_id: run for run in group.evidence}
    for key in sorted(missing, key=lambda key: (key.run_id, key.command, key.name)):
        run = runs[key.run_id]
        event = by_key.get(key)
        cause = _group_filing_cause(key, run, main_red=event is not None and event.main_red)
        log = _group_log(group, key.run_id)
        try:
            filed = file_blocking(key.name, log, group.group_id, cause, tested_tip=run.commit)
        except (OSError, ValueError, Refusal) as error:
            hold = merge_group_record.Hold(merge_group_record.HoldReason.FILING_FAILED, (),
                                           merge_group_record.Release.RESEND)
            required = tuple(dict.fromkeys((*group.required_failure_items, *missing)))
            group = group.update(hold=hold, required_failure_items=required)
            land_queue.hold_filing_failure((), key.name, batch.production.name, cause=cause,
                                           group_id=group.group_id, log=log, group=group)
            raise checkpoint_gate.Stop("red", "held", f"Filing failed for {key.name}. {error}",
                                       "Resend the group after you repair the List.") from error
        destination = filed.destination
        receipt = merge_group_record.FailureItem(key, f"{destination.keeper}/L{destination.number}")
        group = group.update(failure_items=(*group.failure_items, receipt))
    return group


def _group_validation_ref(group: merge_group_record.GroupRecord, run_id: str, run: merge_bisect.Run) -> str:
    rows = tuple(member.row for member in group.members_for_run_rows(run.rows))
    inputs = group.intent_inputs(rows=rows)
    identity = json.dumps((inputs.main, inputs.rows, run.base_commit, run.rows, run.purpose), separators=(",", ":"))
    digest = hashlib.sha256(identity.encode()).hexdigest()
    return f"refs/checkpoint-groups/{group.group_id}/validation/{run_id.rsplit('/', 1)[1]}/{digest}"


def _group_validation_tip(checkout: Path, group: merge_group_record.GroupRecord, run_id: str,
                          run: merge_bisect.Run) -> str:
    expected = _group_validation_ref(group, run_id, run)
    refs = good(git(checkout, "for-each-ref", "--format=%(refname) %(objectname)", expected.rsplit("/", 1)[0],
                    f"refs/checkpoint-groups/{run_id}-validation"), "batch")
    tip = ""
    for line in refs.splitlines():
        ref, commit = line.split()
        if ref == expected:
            tip = commit
        else:
            _ = good(git(checkout, "update-ref", "-d", ref, commit), "batch")
    return tip


def _group_gate_ref(run_id: str) -> str:
    return f"refs/checkpoint-groups/{run_id}"


class _SearchFolders:
    """The checkouts of one group search (List 2714).

    The search uses and removes only checkouts that it made. A path that existed before is not free.
    A run merges and selects in the shared checkout, one run at a time. It takes a numbered test folder only
    when the queue admits its first verify step, so memory admission and the /build free space floor bound the
    folders. A run with no verify step first takes its folder at once.
    """

    def __init__(self, batch: _GroupBatch) -> None:
        self.source: Path = batch.production.showrunner.checkout
        gate = batch.production.checkout
        # A fixture gate root keeps the search checkouts beside the gate checkout.
        self.fixture: bool = bool(os.environ.get("MERGE_CHECKPOINT_GATE_ROOT"))
        parent = gate.parent if self.fixture else build_folders.unit_folder(
            build_folders.repo_word(self.source), gate.parent.name)
        self._prefix: str = f"{parent / gate.name}-search"
        self.mark: str = search_checkouts.new_mark()
        self.prepare: threading.Lock = threading.Lock()
        self.leaving: threading.Event = threading.Event()
        self._lock: threading.Lock = threading.Lock()
        # Git can refuse two worktree adds of one repository at the same time.
        self.creating: threading.Lock = threading.Lock()
        # A path is here before its checkout exists, so the end also finds a checkout whose creation failed.
        self.made: list[Path] = []
        self._taken: set[Path] = set()
        self.shared: Path = self._take(0)

    def _take(self, first: int) -> Path:
        path = next(path for slot in count(first) if (path := Path(f"{self._prefix}{slot}")) not in self._taken
                    and (path in self.made or not os.path.lexists(path)))
        if path not in self.made:
            self.made.append(path)
        self._taken.add(path)
        return path

    def checkout(self, path: Path, base: str) -> None:
        """Clean the checkout at a path of this search. Make it when it does not exist."""
        with self.creating:
            if not path.exists():
                search_checkouts.make_checkout(path, self.source, self.mark, base)
            _ = search_checkouts.own_record(path, self.source, self.mark)
            # A search run that stopped can leave a merge or changed files. The checkout holds nothing else.
            _ = git(path, "merge", "--abort")
            _ = good(git(path, "reset", "-q", "--hard"), "search checkout")

    @contextmanager
    def folder(self, tip: str, log: Path) -> Generator[Path]:
        """Hold the lowest free numbered folder at tip while the run tests in it."""
        with self._lock:
            path = self._take(1)
        # When the creation fails, the path stays taken, and the next run takes another number.
        self.checkout(path, tip)
        try:
            _ = good(git(path, "switch", "--detach", "--no-overwrite-ignore", tip), "search checkout")
            checkpoint_gate.restore_test_tree(path, tip, log, "Checkout before the search run")
            yield path
        finally:
            with self._lock:
                self._taken.discard(path)

    def end(self, rows: frozenset[str], *, wait: bool) -> None:
        """Remove the checkouts. Those of a fixture stay, because a test removes a checkout only in bubblewrap."""
        if not self.fixture:
            search_checkouts.end_checkouts(self.made, self.source, self.mark, rows, wait=wait)


@contextmanager
def _search_folders(batch: _GroupBatch, group: merge_group_record.GroupRecord) -> Generator[_SearchFolders]:
    """Give the folders of one search, and end them when no run uses them.

    Only the end after a normal search waits for a worktree move.
    """
    folders = _SearchFolders(batch)
    completed = False
    try:
        yield folders
        completed = True
    finally:
        with cancellation.deferred_stops():
            folders.end(frozenset(member.row.commit for member in group.members), wait=completed)


def _run_search_tree(folders: _SearchFolders, plan: merge_bisect.Plan, run: merge_bisect.Run, scope: frozenset[str],
                     commands: tuple[tuple[str, ...], ...], log: Path) -> merge_bisect.GateResult | merge_bisect.MergeConflict:
    """Merge and select one search run in the shared checkout, then build and test it in its own folder."""
    def authorize(_tip: str, tree: str, selected: tuple[merge_bisect.CommandId, ...]) -> bool:
        return all(merge_bisect.command_attempts(plan, tree, command) < 2 for command in selected)

    # first_step loads the queue client, which a merge without a search does not need.
    from scripts.build_queue import admission_protocol as wire, first_step

    with ExitStack() as stack:
        with folders.prepare:
            folders.checkout(folders.shared, run.base_commit)
            merged = _merge_group_run(run, folders.shared, log, plan.row_commits, None)
            if not isinstance(merged, _MergedRun):
                return merged
            selected = _select_group_steps(_tree_production(merged.checkout, merged.log), tuple(sorted(scope)),
                                           commands, merged.tip, merged.base, log, authorize)
            if isinstance(selected, merge_bisect.GateResult):
                return selected
            first = next((group[0] if len(group) == 1 else checkpoint_gate.test_group_call(group, folder)
                          for folder, group in _land_calls(selected.steps.values())), None)
            held = None
            if first is not None and isinstance(verify_command(first.command), VerifyCommand):
                try:
                    held = stack.enter_context(first_step.held_verify_step(
                        first.command, first.folder, {placement.MERGE_TEST_RUN_ENV: "1"}))
                except first_step.FirstStepRefused as error:
                    return _group_no_verdict(str(error), merged.tip, selected.tree)
        try:
            if held is not None:
                held.wait(folders.leaving.is_set)
            folder = stack.enter_context(folders.folder(merged.tip, log))
        except (first_step.FirstStepRefused, wire.AdmissionUnavailable, OSError, ValueError,
                subprocess.CalledProcessError) as error:
            return _group_no_verdict(str(error), merged.tip, selected.tree)
        steps = {command: step._replace(folder=folder / command.cwd) for command, step in selected.steps.items()}
        if held is not None:
            _ = stack.enter_context(checkpoint_gate.first_step_handoff(
                checkpoint_gate.FirstStepHandoff(held.handoff(), held)))
        return _run_group_steps(_tree_production(folder, log), _SelectedSteps(selected.tree, steps),
                                merged.tip, log, None)


@dataclass(frozen=True, slots=True)
class _SearchRun:
    run: merge_bisect.Run
    number: int
    log: Path
    attempt: int


def _search_returns_due(group: merge_group_record.GroupRecord, plan: merge_bisect.Plan) -> bool:
    return any(decision.outcome in (merge_bisect.Outcome.SENT_BACK, merge_bisect.Outcome.NEEDS_REBASE,
                                    merge_bisect.Outcome.HELD_WITH_ANCESTOR)
               and any(member.outcome is merge_bisect.Outcome.PENDING
                       for member in group.members_for_run_rows((decision.row,))) for decision in plan.decided)


def _record_search_result(batch: _GroupBatch, group: merge_group_record.GroupRecord, live: _SearchRun,
                          result: merge_bisect.GateResult | merge_bisect.MergeConflict) -> merge_group_record.GroupRecord:
    """Save one search result with its log and commit ref, then let the planner act on it at once."""
    plan = group.plan
    assert plan is not None
    run_id = group.evidence_id(merge_bisect.next_run_id(plan))
    if live.log != (final_log := _group_log(group, run_id)) and live.log.is_file():
        _ = live.log.replace(final_log)
    evidence = group.evidence
    required = group.required_failure_items
    if isinstance(result, merge_bisect.GateResult):
        if result.commit:
            _ = good(git(batch.production.checkout, "update-ref", _group_gate_ref(run_id), result.commit), "batch")
        evidence = (*evidence, merge_group_record.Evidence(run_id, live.run.base_commit, live.run.purpose, result))
        if live.run.purpose is merge_bisect.Purpose.MAIN:
            required = (*required, *(merge_group_record.FailureKey(run_id, result.tree, command, name)
                                     for command, verdict in result.results.items()
                                     if isinstance(verdict, merge_bisect.Failed) for name in sorted(verdict.names)))
    return group.update(plan=merge_bisect.observe_search(plan, live.run, result), evidence=evidence,
                        required_failure_items=required)


@contextmanager
def _leave_on_exit(leaving: threading.Event) -> Generator[None]:
    try:
        yield
    finally:
        leaving.set()


def _run_group_search(batch: _GroupBatch, group: merge_group_record.GroupRecord, scope: frozenset[str],
                      commands: tuple[tuple[str, ...], ...]) -> merge_group_record.GroupRecord:
    """Start every run of the search level at once, and act on each result when it arrives (List 2714).

    The search has no limit of its own: each run is a merge test, and the machine places of the build queue
    decide how many run at one time. A change that the planner decides goes back to its owner before the next
    result. A run that the search no longer needs runs to its end, and its result is dropped.
    """
    live: dict[Future[merge_bisect.GateResult | merge_bisect.MergeConflict], _SearchRun] = {}
    moved = False
    plan = group.plan
    assert plan is not None
    # A level has at most one part for each row, plus the main check, the joint run and the second runs.
    most = 2 * len(plan.rows) + 2
    # A deferred stop lets the pool end its runs before the search removes their folders.
    with (_search_folders(batch, group) as folders, cancellation.deferred_stops(),
          ThreadPoolExecutor(max_workers=most, thread_name_prefix="search") as executor):
        def start(run: merge_bisect.Run, attempt: int) -> None:
            plan = group.plan
            assert plan is not None
            number = min(set(range(1, most + 1)).difference(entry.number for entry in live.values()))
            log = _group_log(group, f"{group.evidence_id(merge_bisect.next_run_id(plan))}-live{number}")
            future = executor.submit(copy_context().run, _run_search_tree, folders, plan, run, scope, commands, log)
            live[future] = _SearchRun(run, number, log, attempt)

        # A stop makes each run that still waits for admission leave the queue, so the pool can end.
        with _leave_on_exit(folders.leaving):
            while True:
                cancellation.check()
                plan = group.plan
                assert plan is not None
                if not moved:
                    running = {entry.run for entry in live.values()}
                    waiting = [run for run in merge_bisect.search_runs(plan) if run not in running]
                    # The group returns the row when the live runs end, and tests the other rows together.
                    if waiting and _requested_return(group) is None:
                        for run in waiting:
                            cancellation.check()
                            start(run, 1)
                if not live:
                    break
                done, _ = cancellation.interruptible(lambda: wait(live, return_when=FIRST_COMPLETED))
                for future in done:
                    cancellation.check()
                    entry = live.pop(future)
                    plan = group.plan
                    assert plan is not None
                    try:
                        result = future.result()
                    except (checkpoint_gate.Stop, OSError, ValueError) as error:
                        print(f"A search run of {len(entry.run.rows)} rows stopped: {error}", file=sys.stderr)
                        result = _group_no_verdict(str(error))
                    wanted = not moved and merge_bisect.search_wants(plan, entry.run)
                    if wanted and isinstance(result, merge_bisect.GateResult) and not result.complete and entry.attempt == 1:
                        # A run with no verdict runs once more before the planner holds on it.
                        start(entry.run, 2)
                        continue
                    if not wanted:
                        with suppress(FileNotFoundError):
                            entry.log.unlink()
                        continue
                    group = _record_search_result(batch, group, entry, result)
                    plan = group.plan
                    assert plan is not None
                    if _search_returns_due(group, plan):
                        try:
                            with main_push_lock.main_push_lock(batch.production.checkout, "merge_checkpoint.return"):
                                group = _return_group_decisions(batch, group)
                        except _GroupBaseMoved:
                            moved = True
    if moved:
        group = merge_group_record.load(group.group_id)
        upstream = fetch_gate_base(batch.production, "return")
        return _resume_group_base(batch, group, upstream, _group_main(batch.production))
    return group.begin(merge_group_record.Step.PLANNING)


def _untested_move(checkout: Path, plan: merge_bisect.Plan, run: merge_bisect.Run,
                   merge_tests: tuple[tuple[str, ...], ...]) -> str:
    """Say why a green whole group needs no new test on its new base, or "" when it needs one (List 5961)."""
    tested = merge_bisect.tested_whole(plan, run)
    if tested is None or not batch_ancestor(checkout, tested[0], run.base_commit):
        return ""
    base, tip = tested
    trees = good(git(checkout, "rev-parse", f"{base}^{{tree}}", f"{run.base_commit}^{{tree}}"), "test").splitlines()
    if trees[0] == trees[1]:
        return "with no file change"
    if settings_commits_only(checkout, run.base_commit, base):
        return "only by settings commits"
    paths = docs_only_paths(checkout, ((run.base_commit, base),), merge_tests)
    # A row of the group can add a test that names the document.
    if paths and not _tests_name_paths(checkout, (tip,), paths):
        return "only by documents"
    return ""


def _run_group_gate(batch: _GroupBatch, group: merge_group_record.GroupRecord) -> merge_group_record.GroupRecord:
    gate_step = group.progress
    assert isinstance(gate_step, merge_group_record.Gating)
    run = gate_step.run
    run_id = gate_step.subset_id
    log = _group_log(group, run_id)
    production = batch.production
    checkout = production.checkout
    plan = group.plan
    saved = next((evidence.result for evidence in group.evidence if evidence.subset_id == run_id), None)
    formatted = _group_validation_tip(checkout, group, run_id, run)
    authorization: list[merge_bisect.GateToRun | merge_bisect.Plan] = []
    refusal = None
    if saved is not None and group.resume_action() is merge_group_record.ResumeAction.USE_GATE_RESULT:
        if plan is not None and group.evidence_id(merge_bisect.next_run_id(plan)) != run_id:
            return group.begin(merge_group_record.Step.PLANNING)
        result: merge_bisect.GateResult | merge_bisect.MergeConflict = saved
    else:
        def authorize(tip: str, tree: str, commands: tuple[merge_bisect.CommandId, ...]) -> bool:
            if plan is None:
                return all(sum(entry.tree == tree and entry.command == command for entry in group.ledger) < 2
                           for command in commands)
            checked = merge_bisect.prepare_gate(plan, run, tip, tree, commands)
            authorization.append(checked)
            return isinstance(checked, merge_bisect.GateToRun)

        by_commit = {member.row.commit: batch.requests[member.row] for member in group.members_for_run_rows(run.rows)}

        def merge_row(row: str) -> None:
            commit = row if plan is None else plan.row_commits[row]
            request = by_commit[commit]
            try:
                already = ancestry(request)
                if already:
                    return
                _ = checkpoint_work_branch(request, already_merged=False)
                merged_row = merge_checked_checkpoint(request, save_delivery=False)
                check_publication_sources(request, merged_row.commits)
            except checkpoint_gate.Stop as error:
                if not _row_refusal(error):
                    raise
                refused = land_queue.BatchCommit(request.unit.name, request.phase, request.commit)
                raise _GroupRowRefused(refused, error.detail) from error

        docs, gate_rows = batch.test_selection(group, group.pinned.main_commit)
        if not gate_rows and plan is None:
            report_docs_tests_skipped(docs)
        paths = group.scope if gate_rows or formatted else frozenset[str]()
        if formatted:
            paths = paths.union(good(git(checkout, "diff", "--name-only", "--no-renames", run.base_commit, formatted), "test").splitlines())
        commands = tuple(dict.fromkeys(command for request in gate_rows for command in request.merge_tests))
        if plan is not None and not formatted and (move := _untested_move(checkout, plan, run, commands)):
            checkpoint_gate.report("test", "ok", f"main moved {move}; the green group merges with no retest")
            gate_rows, paths, commands = tuple[MergeRequest, ...](), frozenset[str](), ()
        gate_items: dict[CheckpointCommand, list[MergeRequest]] | None = None
        items: dict[str, ItemRecord] = {}

        def item_for_step(step: checkpoint_gate.CheckpointTestStep) -> ItemRecord:
            nonlocal gate_items
            if gate_items is None:
                gate_items = {}
                for request in gate_rows:
                    own_paths = changed_paths(request, group.pinned.main_commit)
                    steps = checkpoint_gate.test_steps(production, own_paths, request.merge_tests)
                    for identity in selected_commands(steps):
                        gate_items.setdefault(identity, []).append(request)
            owners = gate_items.get((tuple(step.command), step.folder), [])
            request = owners[0] if len(owners) == 1 else next(
                (row for row in by_commit.values() if row in gate_rows), gate_rows[0])
            if request.commit not in items:
                items[request.commit] = _checkpoint_item(request)
            return items[request.commit]

        if plan is not None and not formatted and merge_bisect.searching(plan) and not _initial_gate_needs_verdict(plan, run):
            with ExitStack() as waits:
                with cancellation.deferred_stops():
                    for request in batch.pending(group):
                        cancellation.check()
                        if request in gate_rows:
                            _ = waits.enter_context(gate_wait(request.unit.worktree, request.phase,
                                                             request.unit.name, request.commit))
                return _run_group_search(batch, group, paths, commands)
        with ExitStack() as waits:
            with cancellation.deferred_stops():
                for request in by_commit.values():
                    cancellation.check()
                    if request in gate_rows:
                        _ = waits.enter_context(gate_wait(request.unit.worktree, request.phase,
                                                         request.unit.name, request.commit))
            try:
                with _return_watch(group, group.pending_rows) if plan is None else nullcontext():
                    if formatted:
                        _checkout_group_tip(production, formatted)
                        result = _test_group_tip(production, tuple(sorted(paths)), commands, formatted, run.base_commit, log,
                                                 item_for_step=item_for_step if gate_rows else None, authorize=authorize)
                    else:
                        try:
                            result = run_tree(run, paths, checkout, merge_tests=commands, log=log,
                                              row_commits=None if plan is None else plan.row_commits, merge_row=merge_row,
                                              item_for_step=item_for_step if gate_rows else None, authorize=authorize)
                        except _GroupRowRefused as error:
                            detail = str(error)
                            with log.open("a", encoding="utf-8") as output:
                                _ = output.write(f"{detail}\n")
                            refusal = merge_group_record.InputRefusal(error.row, detail, run_id)
                            result = _group_no_verdict(detail)
            except _ReturnRequested:
                # The row leaves at the next step. The other rows gate again without it.
                print(f"Group {group.group_id}: the line asked for a return, so the first test run stopped.", flush=True)
                return group

    checked = authorization[0] if authorization else run
    if isinstance(checked, merge_bisect.Plan):
        return group.begin(merge_group_record.Step.PLANNING, plan=checked)

    evidence = group.evidence
    required = group.required_failure_items
    if isinstance(result, merge_bisect.GateResult) and saved is None:
        if result.commit:
            _ = good(git(checkout, "update-ref", _group_gate_ref(run_id), result.commit), "batch")
        evidence = (*evidence, merge_group_record.Evidence(run_id, run.base_commit, run.purpose, result))
        if run.purpose is merge_bisect.Purpose.MAIN:
            required = (*required, *(merge_group_record.FailureKey(run_id, result.tree, command, name)
                                     for command, verdict in result.results.items()
                                     if isinstance(verdict, merge_bisect.Failed) for name in sorted(verdict.names)))

    if plan is None:
        next_plan = group.start_plan(result, subset_run_limit=_subset_run_limit())
    elif (formatted or _initial_gate_needs_verdict(plan, run)) and isinstance(result, merge_bisect.GateResult) and result.green:
        next_plan = merge_bisect._record_gate(plan, run, result)  # pyright: ignore[reportPrivateUsage]
        next_plan = replace(next_plan, action=merge_bisect.Publish(run.rows, result.commit))
    else:
        next_plan = merge_bisect.observe(plan, checked, result)
    if refusal is not None:
        return group.begin_input_return(refusal, log, plan=next_plan, evidence=evidence, required_failure_items=required)
    return group.begin(merge_group_record.Step.PLANNING, plan=next_plan, evidence=evidence,
                       required_failure_items=required)


def _regate_group_part(batch: _GroupBatch, group: merge_group_record.GroupRecord, action: merge_bisect.Publish,
                       tip: str, *, validated: bool = False) -> merge_group_record.GroupRecord:
    plan = group.plan
    assert plan is not None
    run = next(gate.run for gate in reversed(plan.gates) if gate.gate.commit == action.commit and gate.gate.green)
    pending = replace(plan, action=run)
    run_id = group.evidence_id(merge_bisect.next_run_id(pending))
    _ = good(git(batch.production.checkout, "update-ref", _group_validation_ref(group, run_id, run), tip), "batch")
    if validated:
        _ = good(git(batch.production.checkout, "update-ref", f"refs/checkpoint-groups/{group.group_id}/validated/{tip}",
                     tip), "batch")
    return group.begin(merge_group_record.Step.GATING, plan=pending)


def _group_part_merges(batch: _GroupBatch, group: merge_group_record.GroupRecord, action: merge_bisect.Publish
                       ) -> tuple[tuple[merge_group_record.Member, MergeRequest, str], ...]:
    return tuple((member, batch.requests[member.row], merged_checkpoint(batch.requests[member.row]))
                 for member in group.members_for_run_rows(action.rows))


def _validation_owner(group: merge_group_record.GroupRecord,
                      rows: tuple[tuple[merge_group_record.Member, MergeRequest, str], ...],
                      error: ValidationPushFailed) -> land_queue.BatchCommit | None:
    """The one pending row whose own files hold every file that the failed validation names."""
    owners: set[land_queue.BatchCommit] = set()
    for member, request, _head in rows:
        own = {request.production.checkout / path
               for path in _unit_paths(request, changed_paths(request, group.pinned.main_commit))}
        if error.paths & own:
            if not error.paths <= own or member.outcome is not merge_bisect.Outcome.PENDING:
                return None
            owners.add(member.row)
    return next(iter(owners)) if len(owners) == 1 else None


def _check_group_main(batch: _GroupBatch, group: merge_group_record.GroupRecord) -> None:
    production = batch.production
    published = fetch_gate_base(production, "push")
    if _group_base_changed(production, group, published, _group_main(production)):
        raise _GroupBaseMoved()


def _push_group_part(batch: _GroupBatch, group: merge_group_record.GroupRecord, action: merge_bisect.Publish
                     ) -> merge_group_record.GroupRecord:
    production = batch.production
    checkout = production.checkout
    _checkout_group_tip(production, action.commit)
    rows = _group_part_merges(batch, group, action)
    shared = rows[0][1]
    part = frozenset(member.row for member, _, _ in rows)
    group = group.begin(merge_group_record.Step.ADDING_ENTRIES, tip=action.commit)

    def before_push(candidate: str) -> None:
        nonlocal group
        _check_group_main(batch, group)
        tested_tree = good(git(checkout, "rev-parse", f"{action.commit}^{{tree}}"), "push")
        candidate_tree = good(git(checkout, "rev-parse", f"{candidate}^{{tree}}"), "push")
        if tested_tree != candidate_tree:
            raise _ValidationChangedTree(candidate)
        if not batch_ancestor(checkout, action.commit, candidate):
            raise Refusal(f"Validation replaced the history of the tested tip {action.commit}.")
        group = group.begin(merge_group_record.Step.ADDING_ENTRIES, tip=candidate)
        for _, request, head in rows:
            change_review.record_merge_producer(change_review.KnownMergeProducer(head, request.unit.staff_id))
            record_resumed_merge(request, head)
        try:
            promotion.add_changes(checkout, production.doc, production.merge_branch, candidate, shared.staff_record)
        except checkpoint_gate.Stop:
            hold = merge_group_record.Hold(merge_group_record.HoldReason.ENTRY_FAILED, (), merge_group_record.Release.RESEND)
            group = group.update(hold=hold)
            raise
        _check_group_main(batch, group)
        with land_queue.publication_without_returns(group, part) as asked:
            if asked:
                raise _ReturnRequested()
            group = group.begin(merge_group_record.Step.PUSHING, tip=candidate)

    log_folder = _group_log(group, "push").parent
    try:
        validated = git(checkout, "show-ref", "--verify", "--quiet",
                        f"refs/checkpoint-groups/{group.group_id}/validated/{action.commit}")
        if validated.returncode == 0:
            tip = publish_checkpoint(shared, log_folder, action.commit, before_publish=before_push, already_validated=True)
        else:
            tip = publish_checkpoint(shared, log_folder, action.commit, before_publish=before_push,
                                     while_validating=lambda: _return_watch(group, part))
    except _ReturnRequested:
        # Nothing is on origin. The next step removes the entries of this part and returns the row.
        print(f"Group {group.group_id}: the line asked for a return, so the push stopped.", flush=True)
        return group
    except _ValidationChangedTree as error:
        return _regate_group_part(batch, group, action, error.tip, validated=True)
    except ValidationPushFailed as error:
        if (owner := _validation_owner(group, rows, error)) is None:
            raise
        # Group 52, Dec 13: the failure stopped the group at adding_entries, and each run failed the same way.
        _remove_group_entries(batch, group)
        return group.begin_validation_return(owner, str(log_folder / f"merge_{shared.commit[:7]}_push.log"),
                                             f"The push validation failed in the files of this row: {error.detail}")
    with cancellation.defer_cleanup_signals():
        group = group.begin(merge_group_record.Step.PUSHED, tip=tip)
        _ = CHECKPOINT_PUBLISHED.set(True)
    return group


def _group_land_receipt(request: MergeRequest, group: merge_group_record.GroupRecord, *,
                        landed: bool, step: str, state: str, detail: str) -> None:
    last = land_runs.last_results().get(request.commit)
    if last is not None and last.get("group_id") == group.group_id and (
            last["production"], last["unit"], last["phase"], last["landed"], last["step"], last["state"], last["detail"]) == (
            request.production.name, request.unit.name, request.phase, landed, step, state, detail):
        return
    if error := land_result_error(request, landed=landed, step=step, state=state, detail=detail, group_id=group.group_id):
        raise checkpoint_gate.Stop(step, "held", error, "Resend the group after you repair the land result store.")


def _complete_group_rows_on_main(batch: _GroupBatch, group: merge_group_record.GroupRecord,
                                 main: str) -> merge_group_record.GroupRecord:
    returned = {entry.row for entry in group.returns if entry.receipt}
    candidates = tuple(member.row for member in group.members if member.row not in returned and member.outcome in (
        merge_bisect.Outcome.PENDING, merge_bisect.Outcome.HELD_WITH_ANCESTOR))
    commits = {commit for commit in dict.fromkeys(row.commit for row in candidates)
               if batch_ancestor(batch.production.checkout, commit, main)}
    rows = tuple(row for row in candidates if row.commit in commits)
    if not rows:
        return group
    members = {member.row: member for member in group.members}
    with cancellation.defer_cleanup_signals():
        receipts = {row: _record_row_on_main(batch, members[row], main) for row in rows}
        for row in rows:
            _group_land_receipt(batch.requests[row], group, landed=True, step="", state="", detail="")
        group = group.complete_on_main(frozenset(rows), main, receipts)
        if not promotion.is_main_branch(batch.production.merge_branch):
            for row in rows:
                promotion.CheckpointMainNotice(row.unit, row.phase, row.commit).on_main(main)
        return group


def _main_delivery(checkout: Path, commit: str, main: str) -> tuple[str, str]:
    """The commit on the first-parent line of main that delivered commit, and its base."""
    path = good(git(checkout, "rev-list", "--first-parent", "--ancestry-path", "--reverse", f"{commit}..{main}"),
                "batch").split()
    if path and not batch_ancestor(checkout, commit, f"{path[0]}^1"):
        return path[0], f"{path[0]}^1"
    # The commit itself is on the first-parent line: a direct push.
    return commit, f"{commit}^1"


def _record_row_on_main(batch: _GroupBatch, member: merge_group_record.Member, main: str) -> tuple[str, ...]:
    """Check a delivery record and an entry for each item of the own work of a row that main already has; add missing ones.

    Another delivery can publish the commit of a row with other items (List 2467 rule A2). Return the entry receipts.
    """
    from scripts.production import delivery_store, merge_records

    if not member.items:
        return ()
    production = batch.production
    checkout = production.checkout
    request = batch.requests[member.row]
    merge, base = _main_delivery(checkout, member.row.commit, main)
    kind = merge_records.DeliveryKind.MERGE if merge != member.row.commit else merge_records.DeliveryKind.DIRECT
    try:
        # The base of a direct push is only the first parent, so it does not show all the own work. All saved items stay.
        items = (member.items if kind is merge_records.DeliveryKind.DIRECT
                 else own_request_items(request, base, member.items, merge_head=merge))
        if missing := sorted(set(items).difference(record.item for record in delivery_store.records_for_merge(merge))):
            _ = merge_records.record_delivery(checkout, kind, member.row.commit, base, merge, production.merge_branch,
                                              items=missing)
    except merge_records.MergeRecordRefused as error:
        raise checkpoint_gate.Stop("record", "failed", str(error),
                                   "repair the record store, then send the group again") from error
    have = change_review.entry_keys()
    if any(not change_review.entry_added(have, item, merge) for item in items):
        try:
            _ = change_review.list_ready_rows(checkout, production.doc, "main", record=request.staff_record,
                                              selection=change_review.AddBeforePush((merge,)))
        except (change_review.ChangeReviewError, OSError) as error:
            raise checkpoint_gate.Stop("record", "failed", str(error),
                                       "repair the change list, then send the group again") from error
        have = change_review.entry_keys()
    if absent := [item for item in items if not change_review.entry_added(have, item, merge)]:
        raise checkpoint_gate.Stop("record", "held", f"{member.row.commit[:10]} is on main, but {', '.join(absent)} "
                                   + f"has no entry for {merge[:10]}", "repair the change list, then send the group again")
    return tuple(f"{item} {merge}" for item in items)


def _complete_group_part(batch: _GroupBatch, group: merge_group_record.GroupRecord,
                         action: merge_bisect.Publish) -> merge_group_record.GroupRecord:
    from scripts.production import delivery_store

    tip = group.tip
    _checkout_group_tip(batch.production, tip)
    rows = _group_part_merges(batch, group, action)
    shared = rows[0][1]
    if group.resume_action() is merge_group_record.ResumeAction.PROMOTE:
        group = group.begin(merge_group_record.Step.PROMOTING, tip=tip)
        advance_showrunner_checkout(batch.production, tip)
        published = promote(shared, tip, local_only=True)
        for _, request, _ in rows:
            delete_landed_branch(request, checkpoint_work_branch(request, already_merged=True), published, tip)
        finish_promotion(shared, published)
        group = group.begin(merge_group_record.Step.PROMOTED, tip=tip)
    # A stopped completion can leave a finished row whose unit retired. It has no owner to tell and no review document.
    owned = tuple(row for row in rows if not isinstance(row[1].unit, RetiredUnit))
    _notify_publish_owners(shared, tip, ((member.title, request, head) for member, request, head in owned))
    # A resumed completion can wake again; the key of the notice collapses the repeat.
    land_queue.wake_published(group.pinned.production, group.pinned.merge_branch, group.group_id, tip)
    group = group.begin(merge_group_record.Step.COMPLETING, tip=tip)
    _clear_ancestor_holds(frozenset(f"ancestor:{request.commit}" for _, request, _ in rows))
    for member, request, head in rows:
        if member.completion_receipt:
            continue
        with cancellation.defer_cleanup_signals():
            record_pushed_merges(request.production, head, request.commit, tip, phase_id=request.phase,
                                 issue=str(checkpoint_plan(request)))
            if not production_checkpoint_step_record(request.production, head, "promotion").exists():
                docs = docs_only_paths(batch.production.checkout, ((request.commit, group.pinned.main_commit),),
                                       request.merge_tests)
                finish_checkpoint(request, head, "no tests" if not isinstance(request.kind, CodeCheckpoint)
                                  else DOCS_TESTS_SKIPPED if docs else "merge tests",
                                  group_id=group.group_id)
            _group_land_receipt(request, group, landed=True, step="", state="", detail="")
            receipts = tuple(f"{entry.item} {head}" for entry in delivery_store.records_for_merge(head)
                             if entry.source == request.commit)
            group = group.set_outcome(member.row, merge_bisect.Outcome.MERGED, published_tip=tip,
                                      entry_receipts=receipts, completion_receipt=head)
    notify_published_style(batch.production, rows[0][2], tip)
    review_docs = tuple(dict.fromkeys(request.parent_production.doc for _, request, _ in owned))
    review_failure = ""
    try:
        publish_review_after_promotion(batch.production, record=shared.staff_record, review_docs=review_docs,
                                       published=(head for _, _, head in rows))
    except checkpoint_gate.Stop as error:
        review_failure = error.detail.removesuffix("; retry after the repair")
    plan = group.plan
    assert plan is not None
    group = group.begin(merge_group_record.Step.PLANNING, plan=merge_bisect.published(plan, action, tip),
                        upstream_commit=tip)
    if review_failure:
        detail = " ".join(review_failure.splitlines())
        checkpoint_gate.report("change review", "deferred", f"{detail}. The next scan for this branch adds the remaining rows.")
    _ = CHECKPOINT_PUBLISHED.set(False)
    _ = CHECKPOINT_PUSH_STARTED.set(False)
    return group


def _group_base_changed(production: ProductionDocument, group: merge_group_record.GroupRecord,
                        published: str, main: str) -> bool:
    main_is_current = main == group.pinned.main_commit or any(
        member.published_tip == main and member.completion_receipt for member in group.members)
    if group.upstream_commit:
        return not main_is_current or published != group.upstream_commit
    return not main_is_current or not batch_ancestor(production.checkout, published, group.base_commit)


def _initial_gate_needs_verdict(plan: merge_bisect.Plan, run: merge_bisect.Run) -> bool:
    return (bool(plan.gates) and run == plan.gates[0].run and not plan.gates[0].gate.complete and not plan.decided
            and all(not isinstance(entry.result, merge_bisect.Failed) for entry in plan.ledger))


def _merge_message_arguments(line: str) -> tuple[object, ...]:
    if not line:
        return ()
    arguments = checkpoint_parser(batch_item=True, saved_item=True).parse_args(shlex.split(line))
    values = cast(dict[str, object], vars(arguments))
    return tuple(values[name] for name in ("shrink", "as_built", "delivers", "trailer", "list_item"))


def _message_changed_rows(batch: _GroupBatch, group: merge_group_record.GroupRecord) -> frozenset[land_queue.BatchCommit]:
    """The pending rows whose new invocation changes the merge message, and so can change the List items."""
    return frozenset(member.row for member in group.members if member.outcome is merge_bisect.Outcome.PENDING
                     and (request := batch.requests.get(member.row)) is not None
                     and member.line != (line := request.batch_argument_line)
                     and _merge_message_arguments(member.line) != _merge_message_arguments(line))


def _keeps_merge_inputs(batch: _GroupBatch, group: merge_group_record.GroupRecord,
                        inputs: merge_group_record.Pinned) -> bool:
    return inputs.gate_policy == group.pinned.gate_policy and not _message_changed_rows(batch, group)


def _group_started(group: merge_group_record.GroupRecord) -> bool:
    return bool(group.pinned.start_tip) or group.step not in (merge_group_record.Step.CLAIMED, merge_group_record.Step.PLANNING)


def _refuse_started_group_change(batch: _GroupBatch, group: merge_group_record.GroupRecord) -> None:
    """A started group takes no change to the List items or the merge message of its rows (List 2467 rule D).

    The check compares each submitted row that the group holds, in any order and in a part of the group.
    The items saved at add stay the only source for the merge and its delivery records. A changed request
    applies after its row returns. If the row merges first, the merge run scan adds the change of each commit.
    """
    if not _group_started(group) or not (changed := _message_changed_rows(batch, group)):
        return
    rows = ", ".join(f"{member.row.unit} {member.row.phase}" for member in group.members if member.row in changed)
    raise Refusal(f"Group {group.group_id} has started. Its rows keep the items saved at add, so it takes no "
                  + f"changed List item or merge message for {rows}. Send the change again after the row returns. "
                  + "If the row merges first, the merge run scan adds the change of each of its commits.")


def _saved_member_inputs(batch: _GroupBatch, group: merge_group_record.GroupRecord, *, keep_items: bool = False
                         ) -> dict[land_queue.BatchCommit, tuple[str, str]]:
    inputs: dict[land_queue.BatchCommit, tuple[str, str]] = {}
    for member in group.members:
        request = batch.requests[member.row]
        if member.outcome is merge_bisect.Outcome.PENDING:
            item = member.item
            if not keep_items and request.batch_argument_line != member.line:
                item = _checkpoint_item(request).item
            inputs[member.row] = request.batch_argument_line, item
    return inputs


def _regate_after_invocation_change(batch: _GroupBatch, group: merge_group_record.GroupRecord
                                    ) -> merge_group_record.GroupRecord:
    plan = group.plan
    action = merge_bisect.next_action(plan) if plan is not None else None
    if isinstance(action, merge_bisect.Publish) and plan is not None:
        result = next(gate.gate for gate in reversed(plan.gates) if gate.gate.commit == action.commit and gate.gate.green)
        if all(merge_bisect.command_attempts(plan, result.tree, command) < 2 for command in result.selected):
            if group.hold is not None:
                group = group.update(hold=None)
            return _regate_group_part(batch, group, action, action.commit)
        return group.begin(merge_group_record.Step.PLANNING, hold=None)
    return group


def _clear_ancestor_holds(blockers: frozenset[str]) -> None:
    if not blockers or isinstance(land_queue.read_items(), land_queue.NoLine):
        return
    with land_queue.edited() as items, cancellation.deferred_stops():
        for row in items:
            cancellation.check()
            if holds := row.get("held_on"):
                row["held_on"] = [hold for hold in holds if hold not in blockers]


def _reopen_provisional_ancestor_rows(group: merge_group_record.GroupRecord) -> merge_group_record.GroupRecord:
    plan = group.plan
    if plan is None:
        return group
    outcomes = {member.row.commit: member.outcome for member in group.members}
    reopened: set[land_queue.BatchCommit] = set()
    for decision in plan.decided:
        if decision.outcome is not merge_bisect.Outcome.HELD_WITH_ANCESTOR:
            continue
        ancestor, = decision.with_rows
        commit = plan.row_commits[ancestor]
        if outcomes[commit] is merge_bisect.Outcome.SENT_BACK:
            continue
        for member in group.members_for_run_rows((decision.row,)):
            if member.outcome is merge_bisect.Outcome.HELD_WITH_ANCESTOR:
                land_queue.clear_group_ancestor_hold(member, commit)
                reopened.add(member.row)
    return group.reopen_ancestor_rows(frozenset(reopened)) if reopened else group


def _resume_group_base(batch: _GroupBatch, group: merge_group_record.GroupRecord, published: str, main: str, *,
                       changed_inputs: bool = False) -> merge_group_record.GroupRecord:
    checkout = batch.production.checkout
    group = _complete_group_rows_on_main(batch, group, main)
    base = group.base_commit
    upstream_moved = (published != group.upstream_commit if group.upstream_commit
                      else not batch_ancestor(checkout, published, base))
    rewind = (upstream_moved and bool(group.upstream_commit)
              and batch_ancestor(checkout, published, group.upstream_commit))
    if upstream_moved:
        if any(
                member.published_tip and not batch_ancestor(checkout, member.published_tip, published)
                and not batch_ancestor(checkout, member.published_tip, main) for member in group.members):
            raise Refusal(f"The remote branch no longer contains every published part of group {group.group_id}.")
        base = published
    inputs = batch.inputs(main, base)
    keep_plan = changed_inputs and not rewind and _keeps_merge_inputs(batch, group, inputs)
    restart = rewind or changed_inputs and not keep_plan
    if restart:
        group = _save_group_failure_receipts(batch, group, final=True)
    base = _integrate_group_main(batch.production, base, main)
    scope = _group_scope(batch, group, main, base)
    group = _reopen_provisional_ancestor_rows(group)
    unmerged = _unmerged_rows(checkout, group, base)
    if restart:
        group = group.restart_gate(replace(inputs, start_tip=base), _saved_member_inputs(batch, group), scope,
                                   upstream_commit=published, resolve=_message_changed_rows(batch, group),
                                   unmerged=unmerged)
        _write_unmerged_logs(group, base, unmerged)
        return _save_missing_member_items(batch, group, base)
    if keep_plan:
        group = group.update_member_inputs(_saved_member_inputs(batch, group, keep_items=True))
        if not upstream_moved and (base, main) == (group.base_commit, group.pinned.main_commit):
            group = _regate_after_invocation_change(_with_member_items(batch, group), group)
            if group.hold is None:
                return group
    if group.plan is None:
        return group.begin(merge_group_record.Step.PLANNING, main_commit=main, base_commit=base, scope=scope, hold=None,
                           upstream_commit=published)
    group = group.resume_plan(main, base, scope, upstream_commit=published, unmerged=unmerged)
    _write_unmerged_logs(group, base, unmerged)
    return group


def _unmerged_rows(checkout: Path, group: merge_group_record.GroupRecord, base: str) -> dict[str, str]:
    """List 2467: each pending row commit that does not merge on the base by itself, with the merge-tree output.

    A main check has no rows, so its preparation finds no conflict. This check runs at each main move instead.
    """
    unmerged: dict[str, str] = {}
    for member in group.members:
        if member.outcome is not merge_bisect.Outcome.PENDING or member.row.commit in unmerged:
            continue
        checked = git(checkout, "merge-tree", "--write-tree", "--name-only", base, member.row.commit)
        if checked.returncode == 1:
            unmerged[member.row.commit] = failure_detail(checked)
        else:
            _ = good(checked, "merge check")
    return unmerged


def _write_unmerged_logs(group: merge_group_record.GroupRecord, base: str, unmerged: Mapping[str, str]) -> None:
    """Write the log of each conflict that the main move recorded, so its return names the merge-tree output."""
    if group.plan is None:
        return
    for conflict in group.plan.conflicts:
        if not conflict.alone or conflict.base_commit != base or len(conflict.row_commits) != 1:
            continue
        commit, = conflict.row_commits
        log = _group_log(group, group.conflict_run_id(conflict))
        if commit not in unmerged or log.exists():
            continue
        log.parent.mkdir(parents=True, exist_ok=True)
        _ = log.write_text(f"Merge check on main move: {commit} on {base} alone exit=1\n{unmerged[commit]}\n",
                           encoding="utf-8")


def _remove_group_entries(batch: _GroupBatch, group: merge_group_record.GroupRecord) -> None:
    from scripts.production import delivery_store

    checkout = batch.production.checkout
    unpublished = good(git(checkout, "rev-list", "--first-parent", group.tip, f"^{group.base_commit}",
                           "^refs/remotes/origin/main", f"^refs/remotes/origin/{batch.production.merge_branch}"), "batch")
    for tip in unpublished.split():
        records = delivery_store.records_for_merge(tip)
        if records:
            for removed in change_review.remove_changes(tip, batch.production.doc):
                checkpoint_gate.report("changes", "removed", f"Removed the unpublished entry {removed}.")
            for source in {record.source for record in records}:
                delivery_store.discard(source, tip)


def _publish_group_part(batch: _GroupBatch, group: merge_group_record.GroupRecord,
                        action: merge_bisect.Publish) -> merge_group_record.GroupRecord:
    checkout = batch.production.checkout
    with main_push_lock.main_push_lock(checkout, "merge_checkpoint.group"):
        resume = group.resume_action()
        if resume is merge_group_record.ResumeAction.CHECK_PUSH:
            upstream = fetch_gate_base(batch.production, "push")
            main = _group_main(batch.production)
            on_origin = any(batch_ancestor(checkout, group.tip, tip) for tip in (upstream, main))
            if on_origin:
                group = group.begin(merge_group_record.Step.PUSHED, tip=group.tip)
            else:
                _remove_group_entries(batch, group)
                if _group_base_changed(batch.production, group, upstream, main):
                    return _resume_group_base(batch, group, upstream, main)
                return _regate_group_part(batch, group, action, action.commit)
        if group.resume_action() in (merge_group_record.ResumeAction.PROMOTE, merge_group_record.ResumeAction.COMPLETE):
            return _complete_group_part(batch, group, action)
        _checkout_group_tip(batch.production, action.commit)
        try:
            with tested_main_push(batch.production, action.commit, lambda _paths, _tip: None,
                                  follow_main=False, group=group):
                group = _push_group_part(batch, group, action)
                return _complete_group_part(batch, group, action) if group.step is merge_group_record.Step.PUSHED else group
        except _GroupBaseMoved:
            group = merge_group_record.load(group.group_id)
            upstream = fetch_gate_base(batch.production, "push")
            if group.step is merge_group_record.Step.ADDING_ENTRIES:
                _remove_group_entries(batch, group)
            return _resume_group_base(batch, group, upstream, _group_main(batch.production))


def _group_return_log(group: merge_group_record.GroupRecord, plan: merge_bisect.Plan,
                      decision: merge_bisect.RowResult) -> str:
    """The log of the run that sent the row back: a conflict, or the row alone on the tip with a stable failure."""
    if decision.conflict is not None:
        return str(_group_log(group, group.conflict_run_id(decision.conflict)))

    history = merge_bisect._History(plan)  # pyright: ignore[reportPrivateUsage]
    merged = frozenset(row.row for row in plan.decided if row.outcome is merge_bisect.Outcome.MERGED)
    # The search decides a row on a tip that holds no other pending row. Its run can hold rows published since.
    tested = next(observation.gate for (_, rows, scope), observation in history.complete.items()
                  if decision.row in rows and frozenset(rows).difference((decision.row,)) <= merged
                  and scope == plan.scope
                  and decision.evidence <= merge_bisect._stable(history, observation.gate))  # pyright: ignore[reportPrivateUsage]
    run_id = next(entry.run_id for entry in reversed(group.ledger)
                  if entry.tree == tested.tree and isinstance(entry.result, merge_bisect.Failed)
                  and any(entry.command == command and name in entry.result.names for command, name in decision.evidence))
    return str(_group_log(group, run_id))


def _save_group_return(request: MergeRequest, group: merge_group_record.GroupRecord, entry: merge_group_record.ReturnEntry
                       ) -> tuple[merge_group_record.GroupRecord, merge_group_record.ReturnEntry]:
    if entry.receipt:
        return group, entry
    log_kind = "Preparation" if entry.input_refusal else "Test"
    detail = (f"{entry.detail} Group {group.group_id}." if entry.requested
              else f"{entry.detail} Decided on pinned main {group.pinned.main_commit}. {log_kind} log {entry.log}.")
    _group_land_receipt(request, group, landed=False, step="red", state="returned", detail=detail)
    print(f"send {request.unit.name}: phase {request.phase} ({request.commit[:12]}). "
          + f"List item {entry.item}. {detail}", flush=True)
    entry = replace(entry, receipt=request.commit)
    return group.update(returns=tuple(entry if saved.row == entry.row else saved for saved in group.returns)), entry


def _requested_return(group: merge_group_record.GroupRecord) -> land_queue.BatchCommit | None:
    """The first pending member that the line asks the group to return, between two steps (group 8, Dec 12).

    A group that stopped at adding_entries also returns it (group 52, Dec 13).
    A group with no plan returns it before its first test run (List 5821).
    """
    if group.step not in (merge_group_record.Step.CLAIMED, merge_group_record.Step.GATING,
                          merge_group_record.Step.PLANNING, merge_group_record.Step.ADDING_ENTRIES):
        return None
    rows = land_queue.return_requests(group)
    returned = {entry.row for entry in group.returns}
    return next((member.row for member in group.members if member.row in rows and member.row not in returned
                 and member.outcome is merge_bisect.Outcome.PENDING), None)


class _ReturnRequested(BaseException):
    """The line asked the group to return a row of its first test run or of the part that it pushes (List 5821)."""


def _return_poll_seconds() -> float:
    def positive(value: str) -> float:
        if re.fullmatch(r"[0-9]+(\.[0-9]+)?", value) is None or float(value) <= 0:
            raise ValueError("Use a positive number of seconds.")
        return float(value)

    config = conf.read("merge_groups")
    if not isinstance(config.settings, dict) and config.settings.missing:
        return 15.0
    return config.value("return_poll_seconds", positive, default=15.0)


@contextmanager
def _return_watch(group: merge_group_record.GroupRecord, rows: frozenset[land_queue.BatchCommit]) -> Generator[None]:
    """Stop the first test run or the push validation when the line asks the group to return one of its rows (List 5821).

    Each of the two covers all its rows together, so its result cannot serve the other rows after one row leaves.
    A later test run keeps its result: the group returns the row after it. The stop reaches only this process.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    finished = threading.Event()
    main = threading.main_thread().ident
    assert main is not None

    def watch() -> None:
        while not finished.wait(_return_poll_seconds()):
            try:
                asked = land_queue.return_requests(group)
            except (OSError, ValueError):
                continue
            if asked & rows:
                signal.pthread_kill(main, signal.SIGUSR1)
                return

    def stop(_number: int, _frame: FrameType | None) -> None:
        cancellation.stop(_ReturnRequested())

    previous = signal.signal(signal.SIGUSR1, stop)
    watcher = threading.Thread(target=watch, name="return-watch", daemon=True)
    try:
        cancellation.start_masked_thread(watcher)
        yield
    finally:
        finished.set()
        if watcher.is_alive():
            watcher.join()
        _ = signal.signal(signal.SIGUSR1, previous)


def _begin_requested_return(batch: _GroupBatch, group: merge_group_record.GroupRecord,
                            row: land_queue.BatchCommit, reason: str) -> merge_group_record.GroupRecord:
    if group.step is merge_group_record.Step.ADDING_ENTRIES:
        _remove_group_entries(batch, group)
    gates = group.plan.gates if group.plan is not None else ()
    return group.begin_requested_return(row, str(_group_log(group, gates[-1].run_id)) if gates else "", reason)


def return_ordered_member(group: merge_group_record.GroupRecord, claim: land_queue.Claim,
                          row: land_queue.BatchCommit, reason: str) -> merge_group_record.GroupRecord:
    requests = batch_requests(claim.batch, claim.destination, "",
                              finished={m.line for m in group.members if m.row in group.finished_rows})
    production = open_gate_checkout(requests[0].production, requests[0].staff_record)
    batch = _with_member_items(_group_batch(production, requests), group)
    if group.step != merge_group_record.Step.RETURNING or group.row != row:
        group = _begin_requested_return(batch, group, row, reason)
    entry = next(saved for saved in reversed(group.returns) if saved.row == row)
    if entry.input_refusal:
        return _return_group_input(batch, group, entry, ordered=True)
    plan = group.plan
    assert plan is not None
    decision = next(result for result in plan.decided if plan.row_commits[result.row] == row.commit)
    return _finish_decision(batch.requests[row], group, entry, decision.outcome).begin(merge_group_record.Step.PLANNING)


def _finish_decision(request: MergeRequest, group: merge_group_record.GroupRecord,
                     entry: merge_group_record.ReturnEntry, outcome: merge_bisect.Outcome) -> merge_group_record.GroupRecord:
    with cancellation.defer_cleanup_signals():
        group, saved = _save_group_return(request, group, entry)
        return group.set_outcome(saved.row, outcome, failures=saved.failures, log=saved.log,
                                 completion_receipt=saved.receipt)


def _return_group_input(batch: _GroupBatch, group: merge_group_record.GroupRecord, entry: merge_group_record.ReturnEntry,
                        *, ordered: bool = False) -> merge_group_record.GroupRecord:
    if not ordered and not entry.receipt:
        upstream = fetch_gate_base(batch.production, "return")
        main = _group_main(batch.production)
        if _group_base_changed(batch.production, group, upstream, main):
            raise _GroupBaseMoved()
    with cancellation.defer_cleanup_signals():
        group, entry = _save_group_return(batch.requests[entry.row], group, entry)
        scope = _group_scope(batch, group, group.pinned.main_commit, group.base_commit) if group.base_commit else frozenset[str]()
        return group.finish_input_return(entry, scope)


def _return_group_decisions(batch: _GroupBatch, group: merge_group_record.GroupRecord) -> merge_group_record.GroupRecord:
    plan = group.plan
    assert plan is not None
    returned = {entry.row: entry for entry in group.returns}
    decisions = {plan.row_commits[result.row]: result for result in merge_bisect.results(plan).rows}
    published = {member.published_tip for member in group.members if member.published_tip}
    production = batch.production
    pending = (member for member in group.members if member.outcome is merge_bisect.Outcome.PENDING)
    ordered = sorted(pending, key=lambda member: (
        member.row != group.row, decisions[member.row.commit].outcome is merge_bisect.Outcome.HELD_WITH_ANCESTOR))
    for member in ordered:
        decision = decisions[member.row.commit]
        if decision.outcome in (merge_bisect.Outcome.PENDING, merge_bisect.Outcome.MERGED):
            continue
        request = batch.requests[member.row]
        saved = returned.get(member.row)
        return_inputs = None
        if saved is None or not saved.receipt:
            upstream = fetch_gate_base(production, "return")
            main = _group_main(production)
            return_inputs = group.intent_inputs(main=main, rows=tuple(batch.requests))
            if batch_ancestor(production.checkout, request.commit, main):
                raise _GroupBaseMoved()
            if any(batch_ancestor(production.checkout, request.commit, tip) for tip in (*published, upstream)):
                raise Refusal(f"The published history contains checkpoint {request.commit}. The group cannot return it.")
            if (_group_base_changed(production, group, upstream, main)
                    or saved is not None and saved.inputs is not None and saved.inputs != return_inputs):
                raise _GroupBaseMoved()
        if decision.outcome is merge_bisect.Outcome.HELD_WITH_ANCESTOR:
            ancestor, = decision.with_rows
            commit = plan.row_commits[ancestor]
            detail = f"Held with returned ancestor {commit}. Send a checkpoint without that ancestor."
            land_queue.hold_group_descendant(group, member.row, commit)
            _group_land_receipt(request, group, landed=False, step="red", state="held", detail=detail)
            print(f"send {request.unit.name}: {detail}", flush=True)
            group = group.set_outcome(member.row, decision.outcome)
            continue
        log = saved.log if saved is not None and saved.receipt else _group_return_log(group, plan, decision)
        if saved is None:
            failures = tuple(sorted(decision.failures))
            if decision.outcome is merge_bisect.Outcome.SENT_BACK:
                detail = f"Red tests {', '.join(failures)}. Repair the tests and send a new checkpoint."
            else:
                with_rows = ", ".join(plan.row_commits[row][:12] for row in decision.with_rows)
                detail = (f"Conflicts with main {decision.conflict.base_commit[:12]} by itself. "
                          + "Merge main into it and send a new tip."
                          if decision.conflict is not None and decision.conflict.alone else
                          f"Conflicts with {with_rows} now on main. Rebase on main and send again."
                          if decision.conflict is not None else
                          f"Passes on main. Fails with {with_rows} now on main. Rebase on main and send again.")
            saved = merge_group_record.ReturnEntry(member.row, member.item, failures, log,
                                                   datetime.now(timezone.utc).isoformat(timespec="seconds"), detail,
                                                   inputs=return_inputs)
            group = group.begin(merge_group_record.Step.RETURNING, row=member.row, returns=(*group.returns, saved))
        elif saved.log != log:
            saved = replace(saved, log=log)
            group = group.update(returns=tuple(saved if entry.row == saved.row else entry for entry in group.returns))
        group = _finish_decision(request, group, saved, decision.outcome)
    if group.step is merge_group_record.Step.RETURNING:
        group = group.begin(merge_group_record.Step.PLANNING)
    return group


def _group_hold_open(hold: merge_group_record.Hold) -> bool:
    if hold.release is not merge_group_record.Release.ITEMS_CLOSED:
        return False
    for receipt in hold.items:
        try:
            destination = _group_list_destination(receipt)
            if list_records.load(destination.keeper, f"L{destination.number}").state is not list_records.ItemState.CLOSED:
                return True
        except (OSError, ValueError):
            return True
    return False


def _report_group_hold(batch: _GroupBatch, group: merge_group_record.GroupRecord,
                       hold: merge_group_record.Hold) -> int:
    detail = hold.reason.value.replace("_", " ")
    if hold.items:
        detail += f". Blocking items {', '.join(hold.items)}"
    if hold.reason is merge_group_record.HoldReason.NO_VERDICT and group.evidence:
        last = group.evidence[-1]
        reason = last.result.no_verdict
        if reason is None:
            reason = next((verdict for verdict in last.result.results.values()
                           if isinstance(verdict, merge_bisect.NoVerdict)), None)
        if reason is not None:
            words = " ".join(reason.reason.splitlines())
            detail += f". {words}. Test log {_group_log(group, last.subset_id)}"
    pending = batch.pending(group)
    checkpoint_gate.report("red", "held", detail)
    for request in pending:
        _group_land_receipt(request, group, landed=False, step="red", state="held", detail=detail)
        print(f"send {request.unit.name}: held, not blamed: {detail}.", flush=True)
    return 1


def _hold_group(batch: _GroupBatch, group: merge_group_record.GroupRecord, plan: merge_bisect.Plan) -> int:
    match plan.stop:
        case merge_bisect.Hold.MAIN_RED:
            reason = merge_group_record.HoldReason.MAIN_RED
            release = merge_group_record.Release.ITEMS_CLOSED
        case merge_bisect.Hold.SEARCH_LIMIT:
            reason = merge_group_record.HoldReason.SEARCH_LIMIT
            release = merge_group_record.Release.RESUME_GROUP
        case merge_bisect.Hold.UNSETTLED:
            reason = merge_group_record.HoldReason.UNSETTLED
            release = merge_group_record.Release.RESEND
        case _:
            reason = merge_group_record.HoldReason.NO_VERDICT
            release = merge_group_record.Release.RESEND
    main_runs = {gate.subset_id for gate in group.evidence
                 if gate.purpose is merge_bisect.Purpose.MAIN and gate.base_commit == group.pinned.main_commit}
    keys = {_group_failure_key(group, event) for event in plan.file_now
            if reason is not merge_group_record.HoldReason.MAIN_RED or event.main_red}
    receipts = tuple(dict.fromkeys(item.receipt for item in group.failure_items
                                   if item.key in keys or reason is merge_group_record.HoldReason.MAIN_RED
                                   and item.key.run_id in main_runs and item.key in group.required_failure_items))
    hold = merge_group_record.Hold(reason, receipts, release, plan.search if release is
                                   merge_group_record.Release.RESUME_GROUP else None)
    group = group.update(hold=hold)
    if reason is merge_group_record.HoldReason.MAIN_RED:
        land_queue.hold_group_rows(group, map(_group_list_destination, receipts))
    return _report_group_hold(batch, group, hold)


def _group_inputs_changed(batch: _GroupBatch, group: merge_group_record.GroupRecord) -> bool:
    policy = batch.inputs(group.pinned.main_commit, group.base_commit).gate_policy
    return (policy != group.pinned.gate_policy
            or any(member.line != batch.requests[member.row].batch_argument_line
                   for member in group.members if member.outcome is merge_bisect.Outcome.PENDING))


def _abort_group_merge(batch: _GroupBatch, group: merge_group_record.GroupRecord) -> None:
    checkout = batch.production.checkout
    if group.step in (merge_group_record.Step.CLAIMED, merge_group_record.Step.GATING, merge_group_record.Step.PLANNING):
        if isinstance(read_open_merge(merge_head_path(checkout)), OpenMerge):
            _ = good(git(checkout, "merge", "--abort"), "recover group")


def _exec_next_group_part(group_id: str) -> None:
    """Load the installed code with the same arguments and lock ownership."""
    merge_fd, = main_push_lock.held_merge_lock_fds()
    script = code_pin.CODE_ROOT / "scripts/production/merge_checkpoint.py"
    with gate.hold_checkout_code(fcntl.LOCK_SH) as code_fd:
        _ = sys.stdout.flush()
        _ = sys.stderr.flush()
        try:
            os.set_inheritable(merge_fd, True)
            os.set_inheritable(code_fd, True)
            os.environ[GROUP_RELOAD_ENV] = f"{group_id} {merge_fd} {code_fd}"
            cancellation.check()
            mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
            try:
                os.execv(sys.executable, [sys.executable, "-I", "-B", str(script), *sys.argv[1:]])
            finally:
                _ = signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        finally:
            _ = os.environ.pop(GROUP_RELOAD_ENV, None)
            os.set_inheritable(merge_fd, False)


def _run_group(batch: _GroupBatch, group: merge_group_record.GroupRecord, upstream: str) -> int:
    if group.step is merge_group_record.Step.DONE:
        return int(any(member.outcome is not merge_bisect.Outcome.MERGED for member in group.members))
    if tuple(batch.requests) != group.intent_inputs().rows:
        raise Refusal(f"Group {group.group_id} needs its saved checkpoints in order.")
    _abort_group_merge(batch, group)
    if group.step in (merge_group_record.Step.CLAIMED, merge_group_record.Step.GATING,
                      merge_group_record.Step.PLANNING, merge_group_record.Step.RETURNING):
        group = _complete_group_rows_on_main(batch, group, _group_main(batch.production))
    final = group.plan is not None and group.plan.stop is merge_bisect.Hold.DONE
    group = _save_group_failure_receipts(batch, group, final=final)
    if group.counts.pending and group.hold is not None and _group_hold_open(group.hold):
        land_queue.hold_group_rows(group, map(_group_list_destination, group.hold.items))
        return _report_group_hold(batch, group, group.hold)
    if group.hold is not None:
        if (refusal := group.held_input_refusal()) is not None and not _group_inputs_changed(batch, group):
            group = group.begin_input_return(refusal, _group_log(group, refusal.subset_id))
        elif group.hold.reason is merge_group_record.HoldReason.FILING_FAILED:
            _restore_group_filing_holds(group)
            group = group.update(hold=None)
        elif group.hold.reason is merge_group_record.HoldReason.ENTRY_FAILED:
            group = group.update(hold=None)
        elif not _group_inputs_changed(batch, group):
            main = _group_main(batch.production)
            unchanged = not _group_base_changed(batch.production, group, upstream, main)
            plan = group.plan
            if group.hold.reason is merge_group_record.HoldReason.SEARCH_LIMIT and unchanged:
                group = group.resume_plan(group.pinned.main_commit, group.base_commit, group.scope)
            elif (group.hold.reason is merge_group_record.HoldReason.NO_VERDICT and unchanged
                  and plan is not None and plan.gates and _initial_gate_needs_verdict(plan, plan.gates[0].run)):
                group = group.begin(merge_group_record.Step.GATING, hold=None,
                                    plan=replace(plan, hold=None, action=plan.gates[0].run))
            else:
                group = _resume_group_base(batch, group, upstream, main)
    elif group.step in (merge_group_record.Step.CLAIMED, merge_group_record.Step.GATING, merge_group_record.Step.PLANNING):
        main = _group_main(batch.production)
        if not _group_inputs_changed(batch, group) and _group_base_changed(batch.production, group, upstream, main):
            group = _resume_group_base(batch, group, upstream, main)
    while True:
        batch = _with_member_items(batch, group)
        group = _save_group_failure_receipts(batch, group)
        if (requested := _requested_return(group)) is not None:
            group = _begin_requested_return(batch, group, requested, "The land line asked the group to return this row.")
        if group.step in (merge_group_record.Step.CLAIMED, merge_group_record.Step.GATING,
                          merge_group_record.Step.PLANNING, merge_group_record.Step.ADDING_ENTRIES):
            if _group_inputs_changed(batch, group):
                upstream = fetch_gate_base(batch.production, "recover group")
                if group.step is merge_group_record.Step.ADDING_ENTRIES:
                    _remove_group_entries(batch, group)
                group = _resume_group_base(batch, group, upstream, _group_main(batch.production), changed_inputs=True)
                batch = _with_member_items(batch, group)
        plan = group.plan
        if plan is None and group.counts.pending and group.step is not merge_group_record.Step.RETURNING:
            if group.step is not merge_group_record.Step.GATING:
                group = group.begin(merge_group_record.Step.GATING)
            group = _run_group_gate(batch, group)
            _exec_next_group_part(group.group_id)
            continue
        action = None if plan is None else merge_bisect.next_action(plan)
        if isinstance(action, merge_bisect.Publish) and group.step is not merge_group_record.Step.RETURNING:
            group = _publish_group_part(batch, group, action)
            _exec_next_group_part(group.group_id)
            continue
        if group.step is merge_group_record.Step.RETURNING or plan is not None and any(
                decision.outcome in (merge_bisect.Outcome.SENT_BACK, merge_bisect.Outcome.NEEDS_REBASE,
                                     merge_bisect.Outcome.HELD_WITH_ANCESTOR)
                and any(member.outcome is merge_bisect.Outcome.PENDING
                        for member in group.members_for_run_rows((decision.row,))) for decision in plan.decided):
            try:
                with main_push_lock.main_push_lock(batch.production.checkout, "merge_checkpoint.return"):
                    input_return = next((entry for entry in group.returns if entry.row == group.row and entry.input_refusal),
                                        None)
                    group = (_return_group_decisions(batch, group) if input_return is None
                             else _return_group_input(batch, group, input_return))
            except _GroupBaseMoved:
                group = merge_group_record.load(group.group_id)
                upstream = fetch_gate_base(batch.production, "return")
                group = _resume_group_base(batch, group, upstream, _group_main(batch.production))
                continue
            if plan is None or group.plan != plan:
                continue
        if plan is None or plan.stop is merge_bisect.Hold.DONE:
            if group.counts.pending:
                raise Refusal(f"Group {group.group_id} still has pending checkpoints.")
            group = _save_group_failure_receipts(batch, group, final=True)
            try:
                done = land_queue.close_group(group)
            except land_queue.Refusal as error:
                raise Refusal(str(error)) from error
            return int(any(member.outcome is not merge_bisect.Outcome.MERGED for member in done.members))
        if not isinstance(action, merge_bisect.Run):
            return _hold_group(batch, group, plan)
        if group.step is not merge_group_record.Step.GATING:
            group = group.begin(merge_group_record.Step.GATING)
        group = _run_group_gate(batch, group)
        _exec_next_group_part(group.group_id)


def _group_batch(production: GateProduction, requests: tuple[MergeRequest, ...]) -> _GroupBatch:
    cancel_prior = any(request.cancel_prior for request in requests)
    adjusted = tuple(request._replace(production=production, cancel_prior=cancel_prior,
                                     merge_tests=gate_merge_tests(production, request.merge_tests))
                     for request in requests)
    rows = {land_queue.BatchCommit(request.unit.name, request.phase, request.commit): request for request in adjusted}
    if len(rows) != len(adjusted):
        raise Refusal("A batch must name distinct checkpoints.")
    return _GroupBatch(production, rows)


def _restore_group_batch(batch: _GroupBatch, group: merge_group_record.GroupRecord, *, use_saved: bool = False) -> _GroupBatch:
    saved = group.intent_inputs()
    if not use_saved and saved.rows == tuple(batch.requests):
        return batch
    daily_words = next((scope.words for request in batch.requests.values() for command in request.merge_tests
                        if isinstance(scope := command_daily_limit(command), OutsideDailyLimit)), "")
    requests = tuple(_batch_request(member.line, group.group_id, group.pinned.production, daily_words,
                                    saved_commit=member.row.commit, finished=member.row in group.finished_rows)
                     for member in group.members)
    restored = _group_batch(batch.production, resolve_batch_checkpoints(requests))
    if tuple(restored.requests) != saved.rows:
        raise Refusal(f"The saved arguments do not match the checkpoints of group {group.group_id}.")
    extra = batch.requests.keys() - restored.requests.keys()
    if extra:
        names = ", ".join(f"{row.unit} {row.phase}" for row in batch.requests if row in extra)
        checkpoint_gate.report("batch", "held", f"Resuming group {group.group_id}. Submit {names} separately.")
    return restored


@_checkout_directories()
def run_batch(requests: tuple[MergeRequest, ...], *, group_id: str | None = None) -> int:
    """Run a batch under the merge lock. Use the saved group when the queue claims it."""
    try:
        published = fetch_gate_base(requests[0].production, "batch")
    except (OSError, checkpoint_gate.Stop) as error:
        stop = checkpoint_gate.Stop(
            "batch", "failed", f"fetch failed: {error}", "send this checkpoint again when origin is available")
        return finish_batch_stop(stop, batch_stop_notices(requests, stop), record_results=False)
    requests = resolve_batch_checkpoints(requests)
    production = open_gate_checkout(requests[0].production, requests[0].staff_record)
    batch = _group_batch(production, requests)
    requests = tuple(batch.requests.values())
    if group_id is None:
        group = _matching_group(batch)
    else:
        group = merge_group_record.load(group_id)
        if (production.name, production.merge_branch) != (group.pinned.production, group.pinned.merge_branch):
            raise Refusal(f"The destination branch of {group_id} changed.")
        if tuple(batch.requests) != group.intent_inputs().rows:
            raise Refusal(f"The resolved checkpoints differ from the approvals of {group_id}.")
    new_claim = group is None
    if group is None:
        path = batch_resume_path(production)
        try:
            legacy = saved_batch_rows(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            raise bad_batch_record(path, error) from error
        else:
            if legacy.text == BatchResumeRecord(path, requests, ()).checkpoint_rows():
                raise Refusal("Use migrate and claim-group for old rows. Use recover-group for a saved group.")
        try:
            claim = land_queue.claim_group(destination=(production.name, production.merge_branch),
                                           requested=batch.requests.keys())
        except land_queue.Refusal as error:
            raise Refusal(str(error)) from error
        if claim is None:
            return 1
        for reason in claim.refused:
            checkpoint_gate.report("batch", "held", f"{reason}. This row stays in the line. The other rows continue.")
        group = merge_group_record.load(claim.group_id)
    elif group_id is None:
        group = land_queue.reconcile_group(group.group_id)
    _refuse_started_group_change(batch, group)
    refused = False
    try:
        land_queue.clear_rerun(group.group_id)
        rows = group.intent_inputs().rows
        land_runs.update_landing([row.commit for row in rows], [f"{row.unit} {row.phase}" for row in rows],
                                 group_id=group.group_id)
        batch = _restore_group_batch(batch, group, use_saved=new_claim)
        if not _group_started(group):
            group = _start_group(batch, published, group)
        elif group.step is not merge_group_record.Step.DONE:
            # A group saved before its claim kept items resolves them one time now.
            group = _save_missing_member_items(batch, group, group.base_commit)
        return _run_group(_with_member_items(batch, group), group, published)
    except (BatchStopped, OSError, ValueError, Refusal, staff.StaffRefused, checkpoint_gate.Stop) as error:
        if isinstance(error, BatchStopped):
            return finish_stopped_batch(tuple(batch.requests.values()), group_id=group.group_id)
        if isinstance(error, checkpoint_gate.OriginUnreachable):
            return report_unreachable_group(group.group_id, error)
        refused = isinstance(error, (Refusal, ValueError, staff.StaffRefused, staff.StaffUnreadable, _GroupItemBlocked))
        latest = merge_group_record.load(group.group_id)
        stop = error if isinstance(error, checkpoint_gate.Stop) else checkpoint_gate.Stop(
            "batch", "failed", str(error), "Resend the group after you repair the problem.")
        return finish_batch_stop(stop, batch_stop_notices(batch.pending(latest), stop), group_id=group.group_id)
    finally:
        if group_id is None or refused:
            land_queue.release_group(group.group_id, refused=refused)


def report_unreachable_group(group_id: str, error: checkpoint_gate.OriginUnreachable) -> int:
    """Keep the group open, and make the next claim-group return it (List 2831).

    A DNS fault failed a group push (Dec 14). The stop told the units that the showrunner would inspect it, and
    the relay of the run result timed out, so nothing ran the group again. Now the units get no notice and no
    failed result, and the next line pass runs the group with no hand step.
    """
    detail = error.detail.replace("\n", "; ")
    try:
        land_queue.request_rerun(group_id)
    except OSError as rerun_error:
        checkpoint_gate.report(error.step, error.state, f"{detail}; no connection opened, so nothing was sent. "
                               + f"The rerun request failed ({rerun_error}): run land_queue.py run-group {group_id} again")
        return 1
    checkpoint_gate.report(error.step, error.state,
                           f"{detail}; no connection opened, so nothing was sent. Group {group_id} stays open: "
                           + "the next claim-group returns it")
    return 1


def hold_for_drop_result(record: BatchResumeRecord, owner: MergeRequest, error: str) -> int:
    record.keep_dropped_for_retry = True
    stop = checkpoint_gate.Stop("batch", "held",
                                f"could not record the drop of {owner.unit.name} phase {owner.phase}: {error}",
                                "send the full batch again")
    return finish_batch_stop(stop, batch_stop_notices(record.active_checkpoints(), stop))


def run_pending_batch(requests: tuple[MergeRequest, ...], resume_record: BatchResumeRecord) -> int:
    production = requests[0].production
    start_tip = good(git(production.checkout, "rev-parse", "HEAD"), "merge")
    published_tip = good(git(production.checkout, "rev-parse", f"origin/{production.merge_branch}"), "merge")
    rollback = BatchGateRun(production, start_tip, start_tip, published_tip, resume_record, resume_record.legacy_exclusion)
    first = requests[0]
    log = first.scratch / f"merge_{first.commit[:7]}_test.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    _ = log.write_text("", encoding="utf-8")
    return run_batch_attempt(requests, log, rollback)


class NotMerged(NamedTuple):
    pass


class MergedNotPushed(NamedTuple):
    merge_head: str


class MergedAndPushed(NamedTuple):
    merge_head: str


class ChildHandoffRequest(NamedTuple):
    production: Production
    child: Production
    checkpoint: str
    push: ValidateAndPush | GitPush
    merge_tests: tuple[tuple[str, ...], ...]
    started: str
    promotion: production_doc.NoPromotion | production_doc.PromoteTo
    root_self: bool
    flakes: frozenset[str]
    flaky_tests: frozenset[str]
    scratch: Path
    staff_record: staff.StaffSnapshot
    list_item: str | None = None


def child_runner(action: str, *arguments: str) -> str:
    script = checkpoint_gate.tool("showrunners.py", Path(__file__).with_name("showrunners.py"), "MERGE_CHECKPOINT_SHOWRUNNERS")
    result = subprocess.run(
        [PYTHON, script, action, *arguments],
        capture_output=True, text=True, check=False, timeout=10,
    )
    if result.returncode:
        raise Refusal(result.stderr.strip() or f"showrunners.py {action} exited {result.returncode}")
    return result.stdout.strip()


def child_request(args: argparse.Namespace) -> ChildHandoffRequest:
    record = staff.snapshot()
    production = read_production(cast(str, args.production), record)
    name = owner_for(cast(str, args.from_child), record).name
    try:
        parent = child_runner("parent", name)
    except Refusal as error:
        raise Refusal(f"{name} is not attached under {production.name}") from error
    root_self = cast(bool, args.root_self)
    if root_self and parent:
        raise Refusal(f"{name} reports to {parent}; --root-self needs a root")
    if not root_self and parent != production.name:
        raise Refusal(f"{name} is not attached under {production.name}")
    child = read_production(name, record)
    lines = child.doc.read_text().splitlines()
    if production_field(lines, "Kind") != "style":
        raise Refusal(f"{name} is not a style production")
    branch_point = production_field(lines, "Branch point").removeprefix("refs/heads/")
    if branch_point != production.merge_branch.removeprefix("refs/heads/"):
        raise Refusal(f"{name} follows branch point {branch_point}, not {production.merge_branch}")
    checkout = production.checkout
    common = good(git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir"), "input")
    if common != good(git(child.checkout, "rev-parse", "--path-format=absolute", "--git-common-dir"), "input"):
        raise Refusal(f"{name} is not in the parent's repository")
    checkpoint = good(git(checkout, "rev-parse", "--verify", f"{cast(str, args.checkpoint)}^{{commit}}"), "ancestry")
    if git(child.checkout, "merge-base", "--is-ancestor", checkpoint, child.merge_branch).returncode:
        raise Refusal(f"checkpoint {checkpoint[:7]} is not on {name}'s merge branch {child.merge_branch}")
    policy = read_merge_policy(production, daily_limit_scope(cast(str, args.daily_limit_words)))
    scratch = Path(os.environ.get("MERGE_CHECKPOINT_SCRATCH") or tempfile.gettempdir()).expanduser()
    return ChildHandoffRequest(production, child, checkpoint, policy.push, policy.merge_tests,
                               cast(str, args.started), policy.promotion,
                               root_self, policy.flakes, policy.flaky_tests, scratch, record,
                               list_item=cast(str | None, getattr(args, "list_item", None)))


def merge_evidence(production: ProductionDocument, checkpoint: str) -> str:
    checkout, branch = production.checkout, merge_tip_ref(production)
    commits = good(git(checkout, "rev-list", "--reverse", "--first-parent", branch), "merge").splitlines()
    index = bisect.bisect_left(commits, True, key=lambda commit:
                              git(checkout, "merge-base", "--is-ancestor", checkpoint, commit).returncode == 0)
    return commits[index] if index < len(commits) else good(git(checkout, "rev-parse", branch), "merge")


def record_handoff_merge(request: ChildHandoffRequest, merge_head: str) -> None:
    try:
        script = checkpoint_gate.tool("style_ledger.py", Path(__file__).resolve().parents[1] / "style/style_ledger.py",
                      "MERGE_CHECKPOINT_STYLE_LEDGER")
        _ = sys.stdout.flush()
        result = subprocess.run(
            [PYTHON, script, "handoff", "merged", "--repo", str(request.child.checkout),
             "--checkpoint", request.checkpoint, "--merge-commit", merge_head],
            capture_output=True, text=True, check=False, timeout=30,
        )
        if result.returncode:
            detail = failure_detail(result)
            print("hand-off ledger: " + detail.replace("\n", "; "), flush=True)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        print("hand-off ledger: " + str(error).replace("\n", "; "), flush=True)


def _notify_urgent_owner(request: MergeRequest, head: str, tip: str) -> None:
    label = request.order_row["label"] if request.order_row else f"{request.unit.name} {request.phase}"
    _notify_publish_owners(request, tip, ((label, request, head),))


def _notify_publish_owners(shared: MergeRequest, tip: str,
                           rows: Iterable[tuple[str, MergeRequest, str]]) -> None:
    """Send one urgent notice per owner after the promotion step succeeds."""
    production = shared.production
    branch = production.merge_branch
    location = (f"On main at {tip}." if isinstance(shared.promotion, production_doc.PromoteTo)
                else f"Published to {branch} at {tip}.")
    by_owner: dict[str, list[str]] = {}
    for label, request, head in rows:
        try:
            owner = request.parent_production.owner.name
        except (Refusal, staff.StaffRefused, OSError, ValueError) as error:
            print(f"publish notice for {label}: {error}", flush=True)
            continue
        by_owner.setdefault(owner, []).append(f"{request.unit.name} phase {request.phase}, row {label}, merge {head}")

    for owner, lines in by_owner.items():
        failure = f"publish notice for {owner}"
        key = hashlib.sha256(f"{branch}\n{owner}".encode()).hexdigest()
        message = "\n".join([location, *lines])
        try:
            receipt = production_checkpoint_step_record(production, tip, f"owner-notice-{key}")
            if receipt.exists():
                continue
            # Urgent: a normal send was kept 15 min (22:20 to 22:35 +07, Dec 17), which breaks the 5-minute rule of List 3064.
            if send_showrunner_message(owner, production.name, message, failure, urgent=True):
                write_text_atomic(receipt, message + "\n")
        except (checkpoint_gate.Stop, Refusal, staff.StaffRefused, OSError, ValueError, subprocess.TimeoutExpired) as error:
            print(f"{failure}: {error}", flush=True)


def send_showrunner_message(recipient: str, sender: str, message: str, failure_label: str, *,
                            urgent: bool = False) -> bool:
    try:
        script = checkpoint_gate.tool("send.py", session_send.default_send_script(), "MERGE_CHECKPOINT_SEND")
        address = child_runner("address", recipient)
        if not address:
            raise Refusal(f"no address for {recipient}")
        settings = conf.read("send")
        delivery_seconds = settings.number("delivery_timeout")
        # The probe took 11.3 s. The group hit the 15 s timeout on Dec 18 at 08:43 +07.
        process_timeout = delivery_seconds + settings.number("caller_margin_seconds")
        result = subprocess.run(session_send.send_argv("--to", address, "--from", sender,
            "--text", message,
            "--timeout", f"{delivery_seconds:g}", send_script=Path(script), python_interpreter=PYTHON,
            urgent=urgent,
        ), capture_output=True, text=True, check=False, timeout=process_timeout, env=session_send.notice_environment())
        if result.returncode:
            raise Refusal(f"send.py: {failure_detail(result)}")
        return True
    except (Refusal, staff.StaffRefused, OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"{failure_label}: " + " ".join(str(error).splitlines()), flush=True)
        return False


def acknowledge_handoff(request: ChildHandoffRequest, merge_head: str) -> None:
    message = f"hand-off {request.checkpoint[:7]} merged as {merge_head[:7]}."
    _ = send_showrunner_message(request.child.name, request.production.name, message, "hand-off acknowledgment")


def finish_handoff(request: ChildHandoffRequest, merge_head: str) -> None:
    if request.root_self:
        print(f"root: run style_ledger.py reconcile to mark {request.checkpoint[:7]} merged", flush=True)
    else:
        record_handoff_merge(request, merge_head)
        acknowledge_handoff(request, merge_head)


def handoff_tests_pending_path(production: ProductionDocument, checkpoint: str) -> Path:
    """Keep untested handoffs across cancelled runs, scratch cleanup, and new sessions."""
    return checkpoint_record_path(production, f"checkpoint-tests-pending/{checkpoint}", "test")


@dataclass(frozen=True)
class HandoffPromotionRecorded:
    """This handoff already completed promotion of the current SHA."""


def handoff_promotion_receipt(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""


def promote_handoff(request: ChildHandoffRequest, merge_head: str, tip: str) -> (
        CheckpointPublication | HandoffPromotionRecorded):
    """Use the completion record for this SHA or publish it again."""
    done = production_checkpoint_step_record(request.production, merge_head, "handoff-promotion")
    if isinstance(request.promotion, production_doc.PromoteTo) and handoff_promotion_receipt(done).strip() == tip.encode():
        return HandoffPromotionRecorded()
    return promote(request, tip, local_only=True)


def finish_handoff_promotion(request: ChildHandoffRequest, merge_head: str,
                             result: CheckpointPublication | HandoffPromotionRecorded) -> None:
    if isinstance(result, promotion.PublishedMain):
        done = production_checkpoint_step_record(request.production, merge_head, "handoff-promotion")
        before = handoff_promotion_receipt(done)
        finish_promotion(request, result)
        with prepared_replacement(done, result.sha + "\n", mode=0o600) as prepared:
            if handoff_promotion_receipt(done) != before:
                raise checkpoint_gate.Stop("promote", "held", f"{done} changed during promotion",
                                           "rerun the handoff")
            _ = prepared.replace(done)
            sync_folder(done.parent)
    else:
        report_pushed_worktrees(request.production)


def notify_published_style(production: ProductionDocument, merge_head: str, tip: str) -> None:
    """Notify style once for each published tip, including failed promotions."""
    done = production_checkpoint_step_record(production, merge_head, "style-notice-" + tip)
    if done.exists():
        return
    if notify_style(showrunner_checkout(production), production.merge_branch, tip):
        done.parent.mkdir(parents=True, exist_ok=True)
        done.touch()


def record_handoff_publication(request: ChildHandoffRequest, merge_head: str, tip: str) -> None:
    record_pushed_merges(request.production, merge_head, request.checkpoint, tip,
                         phase_id="", issue=f"{request.child.name} hand-off")
    notify_published_style(request.production, merge_head, tip)


def record_handoff_completion(request: ChildHandoffRequest, merge_head: str, tip: str) -> None:
    entry = f"{request.child.name} style hand-off ({request.checkpoint}) merged as {merge_head}; pushed at {tip}"
    log = request.production.log
    if log.exists() and entry in log.read_text(encoding="utf-8"):
        return
    _ = production_log.append_lines(log, (f"- {datetime.now(request.production.zone):%H:%M %Z}: {entry}",))


def run_handoff(request: ChildHandoffRequest) -> int:
    from scripts.production import merge_records

    production = open_gate_checkout(request.production, request.staff_record)
    published_tip = fetch_gate_base(production, "gate checkout")
    checkout, branch, checkpoint = production.checkout, production.merge_branch, request.checkpoint
    request = request._replace(production=production, merge_tests=gate_merge_tests(production, request.merge_tests))
    gate_start = retained_green_tip(production, checkpoint, published_tip, handoff=True)
    if isinstance(gate_start, FreshGate):
        single_green_path(production, handoff=True).unlink(missing_ok=True)
        start_gate_checkout(production, published_tip)
    if batch_ancestor(checkout, checkpoint, published_tip):
        delivery: NotMerged | MergedNotPushed | MergedAndPushed = MergedAndPushed(merge_evidence(production, checkpoint))
    elif batch_ancestor(checkout, checkpoint, "HEAD"):
        delivery = MergedNotPushed(merge_evidence(production, checkpoint))
    else:
        delivery = NotMerged()
    before_merge_tip = ""
    merge_parent = "HEAD" if isinstance(delivery, NotMerged) else f"{delivery.merge_head}^1"
    docs_paths = docs_only_paths(checkout, ((checkpoint, merge_parent),), request.merge_tests)
    if not docs_paths and isinstance(gate_start, FreshGate):
        require_merge_test_programs(request.merge_tests, checkout)
    if not isinstance(delivery, NotMerged):
        _record_checkpoint_delivery(production, checkpoint, delivery.merge_head, list_item=request.list_item, handoff=True)

    def retest(paths: tuple[str, ...], test_tip: str) -> None:
        try:
            with child_handoff_wait(request.child.name, checkpoint):
                item = _merge_job_item(request.list_item, checkout, checkpoint, request.child.owner.id)
                with copies.export_item(item):
                    _ = checkpoint_tests(request.production, paths, checkpoint, request.merge_tests,
                                         request.flakes, request.scratch, test_tip, request.flaky_tests,
                                         before_merge_tip=before_merge_tip)
        except (OSError, ValueError) as error:
            raise checkpoint_gate.Stop("red", "failed", str(error), "repair the test logging failure and send a new checkpoint") from error

    if isinstance(delivery, MergedAndPushed):
        print(f"hand-off {checkpoint[:7]} already merged as {delivery.merge_head[:7]}", flush=True)
        if docs_paths:
            report_docs_tests_skipped(docs_paths)
        pushed = pushed_state(request.production, checkpoint)
        tip = pushed.tip if isinstance(pushed, PushedTip) else delivery.merge_head
        before_merge_tip = tip
        try:
            if isinstance(request.promotion, production_doc.PromoteTo):
                follow_main = not production_checkpoint_step_record(
                    request.production, delivery.merge_head, "handoff-promotion").exists()
                checkout_tip = good(git(checkout, "rev-parse", "HEAD"), "test")
                with tested_main_push(request.production, tip, None if docs_paths else retest, follow_main=follow_main,
                                      checkout_tip=checkout_tip) as candidate:
                    if candidate.tip != tip:
                        tip = push_git(request.production, candidate.tip)
                    advance_showrunner_checkout(production, tip)
                    published = promote_handoff(request, delivery.merge_head, tip)
                finish_handoff_promotion(request, delivery.merge_head, published)
            else:
                advance_showrunner_checkout(production, tip)
                deliver_checkout_notices(production)
        finally:
            record_handoff_publication(request, delivery.merge_head, tip)
        publish_review_after_promotion(request.production, report_unchanged=False, published=(delivery.merge_head,))
        record_handoff_completion(request, delivery.merge_head, tip)
        finish_handoff(request, delivery.merge_head)
        return 0
    pending_tests = handoff_tests_pending_path(request.production, checkpoint)
    paths: tuple[str, ...] = ()
    if isinstance(delivery, NotMerged):
        tree = good(git(checkout, "merge-tree", "--write-tree", "HEAD", checkpoint), "conflicts")
        require_live_files_clear(showrunner_checkout(production), tree, "merge")
        message = f"Merge {request.child.name} hand-off ({checkpoint[:7]}) into {branch}"
        if request.list_item:
            try:
                _ = merge_records.delivery_items(checkout, merge_records.DeliveryKind.MERGE, checkpoint, "HEAD",
                                                 subject=message, list_item=request.list_item)
            except merge_records.MergeRecordRefused as error:
                raise checkpoint_gate.Stop("merge", "held", str(error),
                                           "name the List item, then send the checkpoint again") from error
            message += f"\n\n{change_review.WORK_ITEM_TRAILER}: {request.list_item}"
        pending_tests.parent.mkdir(parents=True, exist_ok=True)
        pending_tests.touch()
        _ = good(git(checkout, "merge", "--no-overwrite-ignore", "--no-ff", "-m", message, checkpoint), "merge")
        merge_head = good(git(checkout, "rev-parse", "HEAD"), "merge")
        if request.list_item:
            _record_checkpoint_delivery(production, checkpoint, merge_head, list_item=request.list_item)
    else:
        merge_head = delivery.merge_head
    needs_tests = isinstance(gate_start, FreshGate)
    if needs_tests:
        paths = prepare_checkpoint(request.production, merge_head)
    test_tip = good(git(checkout, "rev-parse", "HEAD"), "test")
    if docs_paths:
        report_docs_tests_skipped(docs_paths)
    elif needs_tests:
        before_merge_tip = good(git(checkout, "rev-parse", f"{merge_head}^1"), "merge")
        retest(paths, test_tip)
        store_single_green(production, checkpoint, test_tip, handoff=True)
    tip = ""
    try:
        before_merge_tip = good(git(checkout, "rev-parse", f"{merge_head}^1"), "push")
        with tested_main_push(request.production, test_tip, None if docs_paths else retest) as candidate:
            if not candidate.settings_only_merge and not docs_paths:
                store_single_green(production, checkpoint, candidate.tip, handoff=True)
            pending_tests.unlink(missing_ok=True)
            if isinstance(request.push, GitPush):
                tip = push_git(request.production, candidate.tip)
            else:
                with copies.export_item(_merge_job_item(request.list_item, checkout, checkpoint, request.child.owner.id)):
                    tip = push_validate(request.production,
                                        f"ci({request.production.name}): format fixes after {request.child.name} style hand-off",
                                        request.scratch / f"merge_{checkpoint[:7]}_push.log", tested_tip=candidate.tip)
            advance_showrunner_checkout(production, tip)
            published = promote_handoff(request, merge_head, tip)
        finish_handoff_promotion(request, merge_head, published)
    except CheckpointValidationFailed:
        single_green_path(production, handoff=True).unlink(missing_ok=True)
        raise
    except TestedTipMoved:
        pending_tests.touch()
        raise
    finally:
        if tip:
            record_handoff_publication(request, merge_head, tip)
    publish_review_after_promotion(request.production, report_unchanged=False, published=(merge_head,))
    record_handoff_completion(request, merge_head, tip)
    finish_handoff(request, merge_head)
    print(f"hand-off {checkpoint[:7]} merged as {merge_head[:7]}", flush=True)
    return 0


class SavedBatchItemParser(argparse.ArgumentParser):
    @override
    def error(self, message: str) -> Never:
        raise Refusal(f"invalid saved batch item: {message}")


def _checkpoint_item_option(value: str) -> str:
    try:
        return copies.submitted_item(value).item
    except copies.CopyError as error:
        raise argparse.ArgumentTypeError("Use --list-item L<number> to name the List item.") from error


def checkpoint_parser(*, batch_item: bool = False, saved_item: bool = False,
                      require_started: bool = True) -> argparse.ArgumentParser:
    """Define each item flag once for single commands and batch lines."""
    parser = (SavedBatchItemParser(add_help=False) if saved_item
              else argparse.ArgumentParser(description=__doc__))
    if not batch_item:
        _ = parser.add_argument("--production", required=True)
        _ = parser.add_argument("--batch", type=Path)
        _ = parser.add_argument("--claim", default="", help=argparse.SUPPRESS)
        _ = parser.add_argument(OUTSIDE_DAILY_LIMIT_FLAG, dest="daily_limit_words", default="",
                                help="nate's words that put each merge gate of this run outside daily_limit_usd")
    _ = parser.add_argument("unit", nargs="?")
    _ = parser.add_argument("phase", nargs="?")
    _ = parser.add_argument("hash", nargs="?")
    _ = parser.add_argument("--from-child")
    _ = parser.add_argument("--checkpoint")
    _ = parser.add_argument("--list-item", metavar="LNNNN", type=_checkpoint_item_option)
    _ = parser.add_argument("--root-self", action="store_true")
    _ = parser.add_argument("--shrink", action="store_true")
    _ = parser.add_argument("--as-built", action="store_true")
    _ = parser.add_argument("--trailer", action="append", default=[])
    _ = parser.add_argument("--review-trial")
    _ = parser.add_argument("--delivers")
    _ = parser.add_argument("--cancel-prior", action="store_true")
    _ = parser.add_argument("--tests-after-merge", action="store_true",
                            help="push a code checkpoint before its background gate")
    _ = parser.add_argument("--started", required=batch_item and require_started)
    _ = parser.add_argument("--regime", choices=("after", "trial"), default="after")
    _ = parser.add_argument("--holds", type=int, default=0)
    _ = parser.add_argument("--merge-defects", type=int, default=0)
    _ = parser.add_argument("--excluded")
    _ = parser.add_argument("--scratch")
    return parser


def require_unit_arguments(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if not (cast(str | None, args.started) or "").strip():
        parser.error("the following arguments are required: --started")
    if cast(bool, args.root_self) or cast(str | None, args.checkpoint):
        parser.error("--root-self and --checkpoint require --from-child")
    if not all((cast(str | None, args.unit), cast(str | None, args.phase), cast(str | None, args.hash))):
        parser.error("unit, phase and hash are required for a unit checkpoint")


def _batch_request(line: str, source: str, production: str, daily_limit_words: str, *,
                   saved_commit: str | None = None, finished: bool = False) -> MergeRequest:
    words = shlex.split(line)
    parser = checkpoint_parser(batch_item=True, saved_item=saved_commit is not None)
    args = parser.parse_args(words)
    if cast(bool, args.tests_after_merge) or cast(str | None, args.from_child) is not None or cast(str | None, args.checkpoint) is not None:
        raise Refusal(f"{source}: --tests-after-merge, --from-child and --checkpoint are not batch items")
    args.production = production
    args.daily_limit_words = daily_limit_words
    require_unit_arguments(parser, args)
    if saved_commit is not None:
        args.hash = saved_commit
    return request_from(args, finished=finished)._replace(batch_argument_line=shlex.join(words))


def batch_requests(path: Path, production: str, daily_limit_words: str, *,
                   finished: Collection[str] = ()) -> tuple[MergeRequest, ...]:
    """Read all item arguments before any batch merge starts. finished holds the lines of the finished group members."""
    requests = tuple(_batch_request(line, f"{path}:{number}", production, daily_limit_words, finished=line in finished)
                     for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if line.strip())
    if not requests:
        raise Refusal("the batch file has no items")
    if any(request.production.checkout != requests[0].production.checkout for request in requests):
        raise Refusal("batch items use different merge checkouts; submit a batch for each checkout")
    return requests


def _resume_reloaded_group(reload: str) -> int:
    group_id, merge_word, code_word = reload.split()
    merge_fd, code_fd = int(merge_word), int(code_word)
    if min(merge_fd, code_fd) < 3 or merge_fd == code_fd:
        raise ValueError("The group reload requires two inherited lock descriptors.")
    try:
        try:
            os.set_inheritable(merge_fd, False)
            os.set_inheritable(code_fd, False)
            # Import the named module that run_claim uses before releasing the code lock.
            from scripts.production import merge_checkpoint

            # A reload keeps the arguments of its first process: land_queue.py run-group or merge_checkpoint.py.
            daily_limit_words = (land_queue.parser().parse_args(sys.argv[1:], namespace=land_queue.Arguments())
                                 .daily_limit_words if sys.argv[1:2] == ["run-group"] else
                                 cast(str, merge_checkpoint.checkpoint_parser().parse_args().daily_limit_words))
        finally:
            os.close(code_fd)
        return land_queue.run_claim(group_id, inherited_merge_fd=merge_fd, daily_limit_words=daily_limit_words)
    finally:
        os.close(merge_fd)


@_checkout_directories()
def main() -> int:
    if reload := os.environ.pop(GROUP_RELOAD_ENV, ""):
        try:
            return _resume_reloaded_group(reload)
        except (land_queue.Refusal, OSError, ValueError) as error:
            checkpoint_gate.report("input", "failed", str(error))
            return 1
    parser = checkpoint_parser()
    args = parser.parse_args()
    urgent_claim = cast(str, args.claim)
    if cast(bool, args.tests_after_merge) and not urgent_claim:
        print("--tests-after-merge needs a matching open --claim", file=sys.stderr)
        return 1
    if urgent_claim and any(cast(dict[str, object], vars(args))[name] for name in ("batch", "from_child", "root_self", "checkpoint")):
        parser.error("--claim requires a single checkpoint")
    batch = cast(Path | None, args.batch)
    if batch is not None:
        if cast(str | None, args.list_item) is not None:
            parser.error("Put --list-item on each batch line.")
        if any((cast(str | None, args.unit), cast(str | None, args.phase), cast(str | None, args.hash))):
            parser.error("--batch is separate from positional item arguments")
        requests: tuple[MergeRequest, ...] = ()
        try:
            with checkpoint_stop_signal():
                requests = batch_requests(batch, cast(str, args.production), cast(str, args.daily_limit_words))
                production = requests[0].production
                owners = [f"{item.unit.name} {item.phase}" for item in requests]
                with (merge_lock(production.checkout, production.name),
                      land_runs.landing([item.commit for item in requests], owners, destination=production.name)):
                    return run_batch(requests)
        except (Refusal, staff.StaffRefused, OSError, ValueError, checkpoint_gate.Stop) as error:
            checkpoint_gate.report("input", "failed", str(error))
            return 1
        except BatchStopped:
            return finish_stopped_batch(requests)
    if not (cast(str | None, args.started) or "").strip():
        parser.error("the following arguments are required: --started")
    if cast(str | None, args.from_child):
        try:
            _ = tests_after_merge(args)
            if not cast(str | None, args.checkpoint):
                raise Refusal("--from-child requires --checkpoint")
            if any((cast(str | None, args.unit), cast(str | None, args.phase), cast(str | None, args.hash),
                    cast(bool, args.shrink), cast(bool, args.as_built), cast(bool, args.tests_after_merge), cast(str | None, args.review_trial),
                    cast(str | None, args.delivers), cast(bool, args.cancel_prior),
                    cast(list[str], args.trailer),
                    cast(str, args.regime) != "after", cast(int, args.holds), cast(int, args.merge_defects),
                    cast(str | None, args.excluded), cast(str | None, args.scratch))):
                raise Refusal("--from-child is separate from unit checkpoint arguments")
            handoff = child_request(args)
            with checkpoint_stop_signal(), merge_lock(handoff.production.checkout, handoff.production.name):
                return run_handoff(handoff)
        except BatchStopped:
            checkpoint_gate.report("merge", "stopped", "the hand-off run was stopped")
            return 1
        except checkpoint_gate.Stop as error:
            if error.step == "change review" and error.state == "failed":
                checkpoint_gate.report(error.step, error.state, " ".join(error.detail.splitlines()))
                return 1
            if error.state in ("cancelled", "held"):
                checkpoint_gate.report(error.step, error.state, error.detail.replace("\n", "; "))
                print(error.message, flush=True)
                return checkpoint_gate.TREE_CHANGED_STATUS if error.state == "cancelled" else 1
            print("merge_checkpoint: " + " ".join(str(error).splitlines()), flush=True)
            return 1
        except (Refusal, staff.StaffRefused, OSError, ValueError, subprocess.TimeoutExpired) as error:
            print("merge_checkpoint: " + " ".join(str(error).splitlines()), flush=True)
            return 1
    require_unit_arguments(parser, args)
    try:
        with (land_queue.run_urgent_claim(urgent_claim, sys.argv[1:]) if urgent_claim else nullcontext()) as urgent:
            try:
                request = request_from(args, claim=urgent) if urgent else request_from(args)
                if urgent is not None:
                    urgent.check_target(request.production.name, request.production.merge_branch)
            except (Refusal, land_queue.Refusal, staff.StaffRefused) as error:
                if urgent is not None and not isinstance(error, _ProductionFault):
                    urgent.refuse(str(error))
                raise
            owners = [f"{request.unit.name} {request.phase}"]
            with (checkpoint_stop_signal(), merge_lock(request.production.checkout, request.production.name),
                  land_runs.landing([request.commit], owners, destination=request.production.name,
                                    claim_id=urgent.claim_id if urgent is not None else "")):
                if urgent is None:
                    return run_single(request)
                with checkpoint_gate.merge_first_run(urgent.first_place):
                    status = run_single(request, urgent=urgent)
                if status == 0 or merge_on_branch(request):
                    # A refused promotion leaves the merge on its branch, and the next promotion carries it
                    # to main. The claim closes, so take-bypass runs the next row (List 2467).
                    urgent.finish()
                return status
    except staff.StaffUnreadable as error:
        checkpoint_gate.report("change review", "failed", f"{error}: the staff record is read before the push")
        return 1
    except (Refusal, land_queue.Refusal, staff.StaffRefused, OSError, ValueError) as error:
        checkpoint_gate.report("input", "failed", str(error))
        print("the change keeps its claim; send nothing" if urgent_claim and isinstance(error, _ProductionFault) else
              f"send {cast(str, args.unit)}: correct the checkpoint input and resend it")
        return 1


if __name__ == "__main__":
    if GROUP_RELOAD_ENV in os.environ:
        # The inherited code lock still holds the checkout, so the pin matches the modules imported above.
        gate.pin_checkout_code()
    raise SystemExit(main())
