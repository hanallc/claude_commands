"""Save the merge group's work before each external action."""
from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, Unpack, cast

from scripts.lib import file_lock
from scripts.lib.atomic_file import sync_folder, write_text_atomic
from scripts.production import merge_bisect as bisect
from scripts.production.land_queue import BatchCommit as Row
from scripts.production.land_runs import state_dir
from scripts.production.merge_bisect import _Observation  # pyright: ignore[reportPrivateUsage]

type _JsonValue = None | bool | int | float | str | list[_JsonValue] | dict[str, _JsonValue]

_GROUP_ID = re.compile(r"g-[0-9]{8}T[0-9]{6}-[0-9a-f]{8}")
_GROUP_ID_SECONDS = 60
_DONE_LIMIT = 300


class Step(StrEnum):
    CLAIMED = "claimed"
    GATING = "gating"
    ADDING_ENTRIES = "adding_entries"
    PUSHING = "pushing"
    PUSHED = "pushed"
    PROMOTING = "promoting"
    PROMOTED = "promoted"
    COMPLETING = "completing"
    RETURNING = "returning"
    PLANNING = "planning"
    DONE = "done"


class HoldReason(StrEnum):
    MAIN_RED = "main_red"
    UNSETTLED = "unsettled"
    NO_VERDICT = "no_verdict"
    ENTRY_FAILED = "entry_failed"
    FILING_FAILED = "filing_failed"
    FOREIGN_MOVE = "foreign_move"
    SEARCH_LIMIT = "search_limit"


class Release(StrEnum):
    ITEMS_CLOSED = "items_closed"
    RESEND = "resend"
    RESUME_GROUP = "resume_group"


class ResumeAction(StrEnum):
    START_GATE = "start_gate"
    RUN_GATE = "run_gate"
    USE_GATE_RESULT = "use_gate_result"
    ADD_ENTRIES = "add_entries"
    CHECK_PUSH = "check_push"
    MARK_PUSHED = "mark_pushed"
    REMOVE_ENTRIES_AND_REGATE = "remove_entries_and_regate"
    PROMOTE = "promote"
    COMPLETE = "complete"
    RETURN = "return"
    CONTINUE_PLAN = "continue_plan"
    DONE = "done"


@dataclass(frozen=True)
class Member:
    row: Row
    line: str
    item: str
    title: str
    approved_by: str
    approved_commit: str
    outcome: bisect.Outcome = bisect.Outcome.PENDING
    published_tip: str = ""
    failures: tuple[str, ...] = ()
    log: str = ""
    entry_receipts: tuple[str, ...] = ()
    completion_receipt: str = ""
    request_id: str = ""
    # The List items saved on the queue row at add. A legacy row resolves them once at the group start.
    items: tuple[str, ...] = ()


@dataclass(frozen=True)
class Pinned:
    merge_branch: str
    production: str
    gate_policy: _JsonValue
    main_commit: str
    start_tip: str


@dataclass(frozen=True)
class Evidence:
    subset_id: str
    base_commit: str
    purpose: bisect.Purpose
    result: bisect.GateResult

    @property
    def commit(self) -> str:
        return self.result.commit

    @property
    def tree(self) -> str:
        return self.result.tree


@dataclass(frozen=True)
class FailureKey:
    run_id: str
    tree: str
    command: bisect.CommandId
    name: str

    @classmethod
    def from_event(cls, event: bisect.EventResult) -> FailureKey:
        """Identify one failure name in a gate result."""
        entry = event.entry
        return cls(entry.run_id, entry.tree, entry.command, event.name)


type _CommandVerdict = tuple[str, bisect.Purpose, str, str, str, bisect.CommandId, bisect.Passed | bisect.Failed]


def _ledger_verdict(entry: bisect.LedgerEntry) -> _CommandVerdict:
    return entry.run_id, entry.purpose, entry.base, entry.commit, entry.tree, entry.command, entry.result


def _ledger_failure_keys(ledger: Sequence[bisect.LedgerEntry]) -> set[FailureKey]:
    return {FailureKey(entry.run_id, entry.tree, entry.command, name)
            for entry in ledger if isinstance(entry.result, bisect.Failed) for name in entry.result.names}


@dataclass(frozen=True)
class FailureItem:
    key: FailureKey
    receipt: str


@dataclass(frozen=True)
class Hold:
    reason: HoldReason
    items: tuple[str, ...]
    release: Release
    search: bisect.Search | None = None

    def __post_init__(self) -> None:
        if self.reason == HoldReason.SEARCH_LIMIT:
            if self.release != Release.RESUME_GROUP or self.search is None:
                raise ValueError("A search limit hold needs the search position and the resume-group command.")
        elif self.release == Release.RESUME_GROUP or self.search is not None:
            raise ValueError("The resume-group command and search position require a search limit hold.")


@dataclass(frozen=True)
class IntentInputs:
    main: str
    rows: tuple[Row, ...]


@dataclass(frozen=True)
class InputRefusal:
    row: Row
    detail: str
    subset_id: str


@dataclass(frozen=True)
class ReturnEntry:
    row: Row
    item: str
    failures: tuple[str, ...]
    log: str
    time: str
    detail: str = ""
    receipt: str = ""
    inputs: IntentInputs | None = None
    input_refusal: bool = False
    # The land line asked for this return (land_queue.py return-member). It takes the input refusal route.
    requested: bool = False


@dataclass(frozen=True)
class DailyLimitUse:
    """One approved run of the group outside the AWS daily limit (List 2683)."""
    words: str
    approved_by: str
    time: str


@dataclass(frozen=True)
class Counts:
    changes: int
    active: int
    merged: int
    sent_back: int
    pending: int


class _Update(TypedDict, total=False):
    plan: bisect.Plan | None
    evidence: tuple[Evidence, ...]
    hold: Hold | None
    ledger: tuple[bisect.LedgerEntry, ...]
    failure_items: tuple[FailureItem, ...]
    required_failure_items: tuple[FailureKey, ...]
    contains: dict[str, frozenset[str]]
    conflicts: tuple[bisect.MergeConflict, ...]
    scope: frozenset[str]
    returns: tuple[ReturnEntry, ...]
    active: tuple[Row, ...]
    main_commit: str
    base_commit: str
    upstream_commit: str


class _MemberUpdate(TypedDict, total=False):
    published_tip: str
    failures: tuple[str, ...]
    log: str
    entry_receipts: tuple[str, ...]
    completion_receipt: str


type _TipKind = Literal[Step.ADDING_ENTRIES, Step.PUSHING, Step.PUSHED, Step.PROMOTING, Step.PROMOTED, Step.COMPLETING]
_TIP_STEPS: tuple[_TipKind, ...] = (
    Step.ADDING_ENTRIES, Step.PUSHING, Step.PUSHED, Step.PROMOTING, Step.PROMOTED, Step.COMPLETING,
)


@dataclass(frozen=True)
class Gating:
    subset_id: str
    run: bisect.Run
    step: Literal[Step.GATING] = Step.GATING

    def __post_init__(self) -> None:
        if not self.subset_id or not self.run.base_commit:
            raise ValueError("A gate needs a subset ID and a base commit.")


@dataclass(frozen=True)
class TipStep:
    step: _TipKind
    tip: str

    def __post_init__(self) -> None:
        if not self.tip:
            raise ValueError("The saved step needs a tip.")


@dataclass(frozen=True)
class Returning:
    row: Row
    step: Literal[Step.RETURNING] = Step.RETURNING


type _Progress = Literal[Step.CLAIMED, Step.PLANNING, Step.DONE] | Gating | TipStep | Returning


def _progress(step: Step, subset_id: str, tip: str, row: Row | None, run: bisect.Run | None = None) -> _Progress:
    if (bool(subset_id) != (step is Step.GATING) or bool(tip) != (step in _TIP_STEPS)
            or (row is not None) != (step is Step.RETURNING) or (run is not None) != (step is Step.GATING)):
        raise ValueError(f"The action inputs do not match step {step}.")
    if run is not None:
        return Gating(subset_id, run)
    if row is not None:
        return Returning(row)
    for kind in _TIP_STEPS:
        if step is kind:
            return TipStep(kind, tip)
    if step is Step.CLAIMED or step is Step.PLANNING or step is Step.DONE:
        return step
    raise ValueError(f"Invalid step {step}.")


def _initial_run(members: Sequence[Member], base: str, contains: Mapping[str, frozenset[str]]) -> bisect.Run:
    rows = tuple(dict.fromkeys(member.row.commit for member in members))
    return bisect.Run(bisect.Purpose.BISECT, base, bisect.merge_order(rows, contains))


def _saved_observation(subset_id: str, run: bisect.Run, plan: bisect.Plan, evidence: Sequence[Evidence],
                       ledger: Sequence[bisect.LedgerEntry]) -> _Observation | None:
    saved = next((gate for gate in evidence if gate.subset_id == subset_id), None)
    entries = tuple(entry for entry in ledger if entry.run_id == subset_id)
    if saved is not None:
        run = replace(run, purpose=saved.purpose, base_commit=saved.base_commit)
        result = saved.result
    elif entries:
        first = entries[0]
        run = bisect.Run(first.purpose, first.base, first.rows)
        results = {entry.command: entry.result for entry in entries}
        result = bisect.GateResult(first.commit, first.tree, tuple(results), results,
                                   no_verdict=bisect.NoVerdict("The ledger has no full gate result."))
    else:
        return None
    main_commit = entries[0].main if entries else plan.main_commit
    return _Observation(subset_id, run, main_commit, plan.scope, result, plan.recheck_tree)


@dataclass(frozen=True)
class GroupRecord:
    group_id: str
    members: tuple[Member, ...]
    pinned: Pinned
    base_commit: str
    progress: _Progress = Step.CLAIMED
    run_count: int = 0
    _revision: int = 0
    plan: bisect.Plan | None = None
    evidence: tuple[Evidence, ...] = ()
    hold: Hold | None = None
    ledger: tuple[bisect.LedgerEntry, ...] = ()
    failure_items: tuple[FailureItem, ...] = ()
    required_failure_items: tuple[FailureKey, ...] = ()
    contains: dict[str, frozenset[str]] | None = None
    conflicts: tuple[bisect.MergeConflict, ...] = ()
    scope: frozenset[str] = frozenset()
    daily_limit_uses: tuple[DailyLimitUse, ...] = ()
    returns: tuple[ReturnEntry, ...] = ()
    active: tuple[Row, ...] = ()
    upstream_commit: str = ""
    plan_offset: int = 0
    claim_sequence: int = 0

    def __post_init__(self) -> None:
        progress = self.progress
        if isinstance(progress, Returning) and all(member.row != progress.row for member in self.members):
            raise ValueError(f"Unknown group row {progress.row}.")
        if isinstance(progress, Gating) and progress.subset_id != f"{self.group_id}/s{self.run_count}":
            raise ValueError("The gate ID must match the group and the saved run number.")

    @property
    def step(self) -> Step:
        return self.progress if isinstance(self.progress, Step) else self.progress.step

    @property
    def subset_id(self) -> str:
        return self.progress.subset_id if isinstance(self.progress, Gating) else ""

    @property
    def tip(self) -> str:
        return self.progress.tip if isinstance(self.progress, TipStep) else ""

    @property
    def row(self) -> Row | None:
        return self.progress.row if isinstance(self.progress, Returning) else None

    def intent_inputs(self, *, main: str | None = None, rows: tuple[Row, ...] | None = None) -> IntentInputs:
        """Identify the main commit and ordered rows for a saved action."""
        return IntentInputs(self.pinned.main_commit if main is None else main,
                            tuple(member.row for member in self.members) if rows is None else rows)

    @property
    def finished_rows(self) -> frozenset[Row]:
        """The rows that need no more work: each one merged or went back, and its receipt is saved."""
        return frozenset(member.row for member in self.members if member.completion_receipt)

    @property
    def counts(self) -> Counts:
        return Counts(
            changes=len(self.members),
            active=len(set(self.active)),
            merged=sum(member.outcome == bisect.Outcome.MERGED for member in self.members),
            sent_back=sum(member.outcome in (bisect.Outcome.SENT_BACK, bisect.Outcome.NEEDS_REBASE) for member in self.members),
            pending=sum(member.outcome == bisect.Outcome.PENDING for member in self.members),
        )

    @property
    def next_subset_id(self) -> str:
        if self.plan is not None:
            return self.evidence_id(bisect.next_run_id(self._keep_pending_gate(self.plan)))
        last_id = f"{self.group_id}/s{self.run_count}"
        if self.run_count > self.plan_offset and not self._has_saved_gate(last_id):
            return last_id
        return f"{self.group_id}/s{self.run_count + 1}"

    def evidence_id(self, planner_id: str) -> str:
        """Give the saved evidence ID for a run in the current plan."""
        return f"{self.group_id}/s{self.plan_offset + int(planner_id.rsplit('/s', 1)[1])}"

    def conflict_run_id(self, conflict: bisect.MergeConflict) -> str:
        """Find the saved run that recorded the conflict."""
        plan = self.plan
        assert plan is not None
        # Conflicts use the run numbers that have no gate observation.
        gate_numbers = {int(gate.run_id.rsplit("/s", 1)[1]) for gate in plan.gates}
        conflict_numbers = (number for number in range(1, len(plan.gates) + len(plan.conflicts) + 1)
                            if number not in gate_numbers)
        runs = dict(zip(plan.conflicts, conflict_numbers, strict=True))
        return f"{self.group_id}/s{self.plan_offset + runs[conflict]}"

    def _planner_ledger(self, plan: bisect.Plan, ledger: Sequence[bisect.LedgerEntry]
                        ) -> tuple[bisect.LedgerEntry, ...]:
        """Keep earlier attempts in the planner when its run numbers restart at one."""
        observed = {gate.run_id for gate in plan.gates}
        entries: list[bisect.LedgerEntry] = []
        for entry in ledger:
            number = int(entry.run_id.rsplit("/s", 1)[1]) - self.plan_offset
            run_id = f"{self.group_id}/s{number}"
            if number <= 0 or run_id in observed:
                entries.append(replace(entry, run_id=run_id))
        return tuple(entries)

    def _event_key(self, event: bisect.EventResult) -> FailureKey:
        key = FailureKey.from_event(event)
        return replace(key, run_id=self.evidence_id(key.run_id))

    def _has_saved_gate(self, subset_id: str) -> bool:
        return (any(gate.subset_id == subset_id for gate in self.evidence)
                or any(entry.run_id == subset_id for entry in self.ledger))

    def members_for_run_rows(self, rows: Sequence[str]) -> tuple[Member, ...]:
        """Find every member that a planner action covers, in planner order."""
        commits = rows if self.plan is None else tuple(self.plan.row_commits[row] for row in rows)
        refused = self.refused_inputs
        return tuple(member for commit in commits for member in self.members
                     if member.row.commit == commit and member.row not in refused)

    @property
    def pending_rows(self) -> frozenset[Row]:
        return frozenset(member.row for member in self.members if member.outcome is bisect.Outcome.PENDING)

    @property
    def refused_inputs(self) -> frozenset[Row]:
        return frozenset(entry.row for entry in self.returns if entry.input_refusal and entry.receipt)

    def held_input_refusal(self) -> InputRefusal | None:
        """Find the refused row in a saved hold from merge preparation."""
        from scripts.production.merge_records import saved_merge_input_refusal

        if (self.hold is None or self.hold.reason is not HoldReason.NO_VERDICT
                or self.hold.release is not Release.RESEND or not self.evidence
                or self.plan is None or not self.plan.gates):
            return None
        last = self.evidence[-1]
        gate = self.plan.gates[-1]
        refusal = last.result.no_verdict
        if (refusal is None or last.commit or last.tree or last.result.selected
                or self.evidence_id(gate.run_id) != last.subset_id or gate.gate.no_verdict != refusal):
            return None
        prefix = saved_merge_input_refusal(refusal.reason)
        if not prefix:
            return None
        commits = {self.plan.row_commits[row] for row in gate.run.rows}
        rows = [member for member in self.members if member.row.commit in commits and member.row.commit.startswith(prefix)]
        if len(rows) == 1 and rows[0].outcome is bisect.Outcome.PENDING:
            return InputRefusal(rows[0].row, refusal.reason, last.subset_id)
        return None

    def begin_input_return(self, refusal: InputRefusal, log: Path, **changes: Unpack[_Update]) -> GroupRecord:
        """Save the refused input before reporting its return."""
        return self._begin_return(refusal.row, str(log), refusal.detail, requested=False, **changes)

    def begin_validation_return(self, row: Row, log: str, detail: str) -> GroupRecord:
        """Save the return of a row whose own files failed the push validation (group 52, Dec 13)."""
        return self._begin_return(row, log, detail, requested=False)

    def begin_requested_return(self, row: Row, log: str, detail: str = "The land line asked the group to return this row.") -> GroupRecord:
        """Save the return that the land line asked for before reporting it (group 8, Dec 12)."""
        return self._begin_return(row, log, detail, requested=True)

    def _begin_return(self, row: Row, log: str, detail: str, *, requested: bool,
                      **changes: Unpack[_Update]) -> GroupRecord:
        member = next(member for member in self.members if member.row == row)
        entry = ReturnEntry(member.row, member.item, (), log, datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            detail, inputs=self.intent_inputs(), input_refusal=True, requested=requested)
        changes.update(returns=(*self.returns, entry), hold=None)
        return self.begin(Step.RETURNING, row=member.row, **changes)

    def finish_input_return(self, entry: ReturnEntry, scope: frozenset[str]) -> GroupRecord:
        """Save the return outcome and continue with the remaining rows."""
        def finish(current: GroupRecord) -> GroupRecord:
            plan = current.plan
            if (current.row != entry.row or entry not in current.returns
                    or not entry.input_refusal or not entry.receipt):
                raise ValueError("The group has no receipt for this input refusal.")
            if entry.requested and any(m.row == entry.row and m.outcome == bisect.Outcome.HELD_WITH_ANCESTOR
                                       for m in current.members):
                current = replace(current, members=tuple(
                    replace(m, outcome=bisect.Outcome.PENDING) if m.row == entry.row else m for m in current.members))
                if plan is not None:
                    plan = replace(plan, decided=tuple(d for d in plan.decided if d.row != entry.row.commit))
            updated = current._with_outcome(entry.row, bisect.Outcome.SENT_BACK,
                                            {"log": entry.log, "completion_receipt": entry.receipt})
            if plan is None:
                # Before the first test run: the next gate tests the remaining rows (List 5821).
                return replace(updated, scope=scope)._begin(Step.PLANNING)
            commit = entry.row.commit
            alias_pending = any(member.row.commit == commit and member.outcome is bisect.Outcome.PENDING
                                for member in updated.members)
            next_plan = bisect.continue_after_input_refusal(plan, None if alias_pending else commit, scope)
            return updated._with_changes({"plan": next_plan})._begin(Step.PLANNING)

        return self._save(finish)

    def start_plan(self, result: bisect.GateResult | bisect.MergeConflict, *, subset_run_limit: int = 30) -> bisect.Plan:
        """Start the planner with one row per commit."""
        run = self._first_run()
        rows = frozenset(run.rows)
        contains = {row: parents & rows for row, parents in (self.contains or {}).items() if row in rows}
        return bisect.start(run.rows, contains, self.pinned.main_commit, self.scope, result,
                            base_commit=self.base_commit, subset_run_limit=subset_run_limit, group_id=self.group_id)

    @property
    def missing_failure_items(self) -> frozenset[FailureKey]:
        """Find the receipts the group must file before its next action."""
        required = set(self.required_failure_items)
        required.update(FailureKey(run.subset_id, run.tree, command, name)
                        for run in self.evidence for command, name in run.result.retried)
        if self.plan is not None:
            required.update(self._event_key(event) for event in self.plan.file_now)
        else:
            passed = {(entry.tree, entry.command) for entry in self.ledger if isinstance(entry.result, bisect.Passed)}
            required.update(key for key in _ledger_failure_keys(self.ledger) if (key.tree, key.command) in passed)
        return frozenset(required.difference(item.key for item in self.failure_items if item.receipt))

    def _require_failure_items(self, *, final: bool) -> None:
        missing = self.missing_final_failure_items if final else self.missing_failure_items
        if missing:
            raise ValueError("Save the required failure receipts before continuing.")

    @property
    def missing_final_failure_items(self) -> frozenset[FailureKey]:
        """Find all receipts required before the group closes or starts a new plan."""
        filed = {item.key for item in self.failure_items if item.receipt}
        return self.missing_failure_items.union(self._final_failure_keys() - filed)

    def _final_failure_keys(self) -> set[FailureKey]:
        def current_run(run_id: str) -> bool:
            return int(run_id.rsplit("/s", 1)[1]) > self.plan_offset

        required = _ledger_failure_keys(tuple(entry for entry in self.ledger if current_run(entry.run_id)))
        required.update(FailureKey(run.subset_id, run.tree, command, name)
                        for run in self.evidence if current_run(run.subset_id) for command, result in run.result.results.items()
                        if isinstance(result, bisect.Failed) for name in result.names)
        if self.plan is None:
            return required
        required.update(replace(key, run_id=self.evidence_id(key.run_id)) for key in _ledger_failure_keys(self.plan.ledger))
        events = bisect.results(replace(self.plan, hold=None)).events
        required.difference_update(self._event_key(event) for event in events
                                   if event.state is bisect.EventState.EXPLAINED)
        required.update(self._event_key(event) for event in events if event.state is not bisect.EventState.EXPLAINED)
        return required

    def begin(self, step: Step, *, subset_id: str = "", tip: str = "", row: Row | None = None,
              **changes: Unpack[_Update]) -> GroupRecord:
        """Save the step and its inputs before the caller starts the action."""
        return self._save(lambda current: current._with_changes(changes)._begin(step, subset_id, tip, row))

    def _begin(self, step: Step, subset_id: str = "", tip: str = "", row: Row | None = None) -> GroupRecord:
        if step == Step.CLAIMED and self.step != Step.CLAIMED:
            raise ValueError("The group already started.")
        if step == Step.GATING:
            plan = None if self.plan is None else self._keep_pending_gate(self.plan)
            if plan is not None and plan.hold is bisect.Hold.SEARCH_LIMIT:
                raise ValueError("Resume the subset search before starting another gate.")
            expected_id = self.next_subset_id if plan is None else self.evidence_id(bisect.next_run_id(plan))
            if subset_id and subset_id != expected_id:
                raise ValueError(f"The next subset ID is {expected_id}.")
            run = (self._first_run() if plan is None
                   else bisect.next_action(plan))
            progress = _progress(step, expected_id, tip, row, run if isinstance(run, bisect.Run) else None)
            return replace(self, progress=progress, plan=plan, run_count=int(expected_id.rsplit("/s", 1)[1]))
        return replace(self, progress=_progress(step, subset_id, tip, row))

    def update(self, **changes: Unpack[_Update]) -> GroupRecord:
        """Save planner state and evidence together without changing the step."""
        return self._save(lambda current: current._with_changes(changes))

    def _first_run(self) -> bisect.Run:
        run = _initial_run(self.members, self.base_commit, self.contains or {})
        pending = {member.row.commit for member in self.members if member.outcome is bisect.Outcome.PENDING}
        return replace(run, rows=tuple(row for row in run.rows if row in pending))

    def _with_changes(self, changes: _Update) -> GroupRecord:
        plan = changes.get("plan")
        if plan is not None:
            if plan.group_id != self.group_id:
                raise ValueError("The planner must use the group ID.")
            previous_conflicts = len(self.plan.conflicts) if self.plan is not None else 0
            past_conflicts = self.conflicts[:len(self.conflicts) - previous_conflicts]
            changes.update(conflicts=(*past_conflicts, *plan.conflicts), scope=plan.scope,
                           contains=dict(plan.contains), main_commit=plan.main_commit, base_commit=plan.base_commit)
        for before, after in (
            (self.evidence, changes.get("evidence", self.evidence)),
            (self.ledger, changes.get("ledger", self.ledger)),
            (self.conflicts, changes.get("conflicts", self.conflicts)),
        ):
            if after[:len(before)] != before:
                raise ValueError("An update must keep the saved gate evidence.")
        items = changes.get("failure_items", self.failure_items)
        if (any(not item.receipt for item in items) or len({item.key for item in items}) != len(items)
                or not set(self.failure_items).issubset(items)):
            raise ValueError("An update must keep one receipt for each filed failure.")
        required = changes.get("required_failure_items", self.required_failure_items)
        if set(self.required_failure_items).difference(required, (item.key for item in items)):
            raise ValueError("Save the required failure receipts before clearing the requirements.")
        returns = changes.get("returns", self.returns)
        by_row = {entry.row: entry for entry in returns}
        if len(by_row) != len(returns):
            raise ValueError("Each row can have one return entry.")
        for entry in self.returns:
            saved = by_row.get(entry.row)
            if saved is None or replace(entry, receipt=entry.receipt or saved.receipt,
                                        log=entry.log if entry.receipt else saved.log) != saved:
                raise ValueError("An update must keep each saved return entry and its receipt.")
        if self.plan is not None and "plan" in changes and plan is None:
            raise ValueError("An update must keep the planner state.")
        ledger = changes.get("ledger", self.ledger)
        evidence = changes.get("evidence", self.evidence)
        seen = {gate.subset_id for gate in self.evidence}
        for gate in evidence[len(self.evidence):]:
            if gate.subset_id in seen:
                raise ValueError("Each executed gate needs a distinct subset ID.")
            seen.add(gate.subset_id)
        if plan is not None:
            if self.plan is None:
                plan = self._restore_preplan_gates(plan, evidence, ledger)
            ledger = self._adopt_plan_ledger(plan, ledger)
        ledger = self._record_evidence(ledger, evidence, plan or self.plan)
        changes["ledger"] = ledger
        if plan is not None:
            changes["plan"] = replace(plan, ledger=self._planner_ledger(plan, ledger))
        main_commit = changes.pop("main_commit", self.pinned.main_commit)
        updated = replace(self, pinned=replace(self.pinned, main_commit=main_commit), **changes)
        return updated._recover_partial_subset()

    def _restore_preplan_gates(self, plan: bisect.Plan, evidence: Sequence[Evidence],
                               ledger: Sequence[bisect.LedgerEntry]) -> bisect.Plan:
        """Keep earlier gates when the first plan accepts the current result."""
        if self.run_count - self.plan_offset < 2:
            return plan
        gates = tuple(
            replace(gate, run_id=f"{self.group_id}/s{number - self.plan_offset}")
            for number in range(self.plan_offset + 1, self.run_count)
            if (gate := _saved_observation(f"{self.group_id}/s{number}", self._first_run(), plan, evidence, ledger)) is not None
        )
        offset = len(gates)
        run_ids = {gate.run_id: f"{self.group_id}/s{offset + int(gate.run_id.rsplit('/s', 1)[1])}"
                   for gate in plan.gates}
        return replace(plan, gates=(*gates, *(replace(gate, run_id=run_ids[gate.run_id]) for gate in plan.gates)),
                       ledger=tuple(replace(entry, run_id=run_ids[entry.run_id]) for entry in plan.ledger))

    def _keep_pending_gate(self, plan: bisect.Plan) -> bisect.Plan:
        """Keep the saved attempt before the planner requests another gate."""
        run = bisect.next_action(plan)
        if not isinstance(run, bisect.Run):
            return plan
        planner_id = bisect.next_run_id(plan)
        subset_id = self.evidence_id(planner_id)
        saved = _saved_observation(subset_id, run, plan, self.evidence, self.ledger)
        if saved is None:
            return plan
        entries = tuple(replace(entry, run_id=planner_id) for entry in self.ledger if entry.run_id == subset_id)
        kept = replace(plan, gates=(*plan.gates, replace(saved, run_id=planner_id)), ledger=(*plan.ledger, *entries))
        if saved.run.purpose is not bisect.Purpose.SUBSET or not saved.gate.tree:
            return kept
        search = replace(kept.search, runs_used=kept.search.runs_used + 1)
        if search.runs_used >= kept.search_stop:
            return replace(kept, search=search, hold=bisect.Hold.SEARCH_LIMIT, action=None)
        return replace(kept, search=search)

    def _recover_partial_subset(self) -> GroupRecord:
        """Count a saved partial subset result before recovery can retry it."""
        plan = self.plan
        if (self.step is not Step.GATING or plan is None or not isinstance(plan.action, bisect.Run)
                or plan.action.purpose is not bisect.Purpose.SUBSET):
            return self
        kept = self._keep_pending_gate(plan)
        if kept is plan or kept.gates[-1].gate.complete or kept.search == plan.search:
            return self
        hold = self.hold
        if hold is None and kept.hold is bisect.Hold.SEARCH_LIMIT:
            hold = Hold(HoldReason.SEARCH_LIMIT, (), Release.RESUME_GROUP, kept.search)
        return replace(self, plan=kept, hold=hold)

    def _adopt_plan_ledger(self, plan: bisect.Plan, ledger: tuple[bisect.LedgerEntry, ...]) -> tuple[bisect.LedgerEntry, ...]:
        if self.plan is not None and plan.ledger[:len(self.plan.ledger)] != self.plan.ledger:
            raise ValueError("An update must keep the saved gate evidence.")
        saved = Counter(_ledger_verdict(entry) for entry in ledger)
        attempts = Counter((entry.tree, entry.command) for entry in ledger)
        added: list[bisect.LedgerEntry] = []
        for observation in plan.ledger:
            entry = replace(observation, run_id=self.evidence_id(observation.run_id))
            verdict = _ledger_verdict(entry)
            if saved[verdict]:
                saved[verdict] -= 1
                continue
            key = entry.tree, entry.command
            attempts[key] += 1
            added.append(replace(entry, attempt=attempts[key]))
        return (*ledger, *added)

    def _record_evidence(self, ledger: tuple[bisect.LedgerEntry, ...], evidence: Sequence[Evidence],
                         plan: bisect.Plan | None) -> tuple[bisect.LedgerEntry, ...]:
        saved = Counter(_ledger_verdict(entry) for entry in ledger)
        attempts = Counter((entry.tree, entry.command) for entry in ledger)
        added: list[bisect.LedgerEntry] = []
        for evidence_run in evidence:
            for command, result in evidence_run.result.results.items():
                if isinstance(result, bisect.NoVerdict):
                    continue
                verdict = (evidence_run.subset_id, evidence_run.purpose, evidence_run.base_commit,
                           evidence_run.commit, evidence_run.tree, command, result)
                if saved[verdict]:
                    saved[verdict] -= 1
                    continue
                key = evidence_run.tree, command
                entry = self._evidence_entry(evidence_run, command, result, attempts[key] + 1, plan)
                if entry is not None:
                    added.append(entry)
                    attempts[key] += 1
        return (*ledger, *added)

    def _evidence_entry(self, evidence: Evidence, command: bisect.CommandId, result: bisect.Passed | bisect.Failed,
                        attempt: int, plan: bisect.Plan | None) -> bisect.LedgerEntry | None:
        progress = self.progress
        if isinstance(progress, Gating) and progress.subset_id == evidence.subset_id:
            run, main = progress.run, self.pinned.main_commit
        elif plan is not None and (observation := next((gate for gate in plan.gates
                                                       if self.evidence_id(gate.run_id) == evidence.subset_id), None)) is not None:
            run, main = observation.run, observation.main
        elif evidence.subset_id == f"{self.group_id}/s1" and self.plan is None:
            run = _initial_run(self.members, evidence.base_commit, self.contains or {})
            main = self.pinned.main_commit
        else:
            return None
        if (run.base_commit, run.purpose) != (evidence.base_commit, evidence.purpose):
            return None
        return bisect.LedgerEntry(evidence.subset_id, run.purpose, run.rows, run.base_commit, main,
                                  evidence.commit, evidence.tree, command, attempt, result)

    def set_outcome(self, row: Row, outcome: bisect.Outcome, **changes: Unpack[_MemberUpdate]) -> GroupRecord:
        """Save an outcome and any receipts for one row."""
        return self._save(lambda current: current._with_outcome(row, outcome, changes))

    def _with_outcome(self, row: Row, outcome: bisect.Outcome, changes: _MemberUpdate) -> GroupRecord:
        for index, member in enumerate(self.members):
            if member.row == row:
                break
        else:
            raise ValueError(f"Unknown group row {row}.")
        updated = replace(member, outcome=outcome, **changes)
        if member.outcome != bisect.Outcome.PENDING and updated.outcome != member.outcome:
            raise ValueError("A recorded outcome cannot change.")
        if (not set(member.entry_receipts).issubset(updated.entry_receipts)
                or member.completion_receipt and updated.completion_receipt != member.completion_receipt):
            raise ValueError("An update must keep the row's receipts.")
        if member.published_tip and updated.published_tip != member.published_tip:
            raise ValueError("An update must keep the row's published tip.")
        members = (*self.members[:index], updated, *self.members[index + 1:])
        active = self.active if outcome == bisect.Outcome.PENDING else tuple(item for item in self.active if item != row)
        return replace(self, members=members, active=active)

    def reopen_ancestor_rows(self, rows: frozenset[Row]) -> GroupRecord:
        """Reopen rows whose ancestor no longer has a return decision."""
        def reopen(current: GroupRecord) -> GroupRecord:
            members = tuple(replace(member, outcome=bisect.Outcome.PENDING)
                            if member.row in rows and member.outcome is bisect.Outcome.HELD_WITH_ANCESTOR else member
                            for member in current.members)
            return replace(current, members=members)
        return self._save(reopen)

    def complete_on_main(self, rows: frozenset[Row], main: str,
                         receipts: Mapping[Row, tuple[str, ...]] | None = None) -> GroupRecord:
        """Save the merged outcomes, and the entry receipts, for rows that another request published."""
        saved = receipts or {}

        def complete(current: GroupRecord) -> GroupRecord:
            members = tuple(replace(member, outcome=bisect.Outcome.MERGED, published_tip=main,
                                    entry_receipts=saved.get(member.row, member.entry_receipts))
                            if member.row in rows else member for member in current.members)
            updated = replace(current, members=members,
                              active=tuple(row for row in current.active if row not in rows),
                              returns=tuple(entry for entry in current.returns if entry.row not in rows))
            if current.plan is None:
                updated = replace(updated, plan_offset=current.run_count)
            else:
                plan = bisect.continue_after_main_merges(current._keep_pending_gate(current.plan),
                                                         frozenset(row.commit for row in rows))
                updated = updated._with_changes({"plan": plan})
            if current.row is None or current.row in rows:
                updated = updated._begin(Step.PLANNING)
            return updated

        return self._save(complete)

    def resume_plan(self, main_commit: str, base_commit: str, scope: frozenset[str], *,
                    upstream_commit: str = "", unmerged: Collection[str] = ()) -> GroupRecord:
        """Save the planner state for the verified main and base commits.

        unmerged names the pending row commits that do not merge on the base by themselves; they go back at once.
        """
        if self.plan is None:
            raise ValueError("The group has no planner state.")
        pending = self._keep_pending_gate(self.plan)
        if not self.counts.pending and pending.stop is bisect.Hold.DONE:
            plan = replace(pending, main_commit=main_commit, base_commit=base_commit, scope=scope)
        elif (pending.hold is bisect.Hold.SEARCH_LIMIT and self.hold is not None
              and self.hold.reason is HoldReason.SEARCH_LIMIT):
            plan = bisect.resume_search(bisect.return_unmerged(replace(pending, scope=scope), base_commit, unmerged),
                                        base_commit, main_commit)
        else:
            durable = {member.row.commit for member in self.members if member.outcome is not bisect.Outcome.PENDING}
            decided = tuple(decision for decision in pending.decided if pending.row_commits[decision.row] in durable)
            if decided != pending.decided and (main_commit, base_commit) == (pending.main_commit, pending.base_commit):
                rows = tuple(row for row in pending.rows if pending.row_commits[row] not in durable)
                midpoint = (len(rows) + 1) // 2
                pending = replace(pending, parts=(rows[:midpoint], rows[midpoint:]) if len(rows) > 1 else (),
                                  candidates=rows if len(rows) == 1 else ())
            pending = replace(pending, decided=decided)
            plan = bisect.main_moved(pending, main_commit, scope, base_commit=base_commit, unmerged=unmerged)
        step = Step.GATING if isinstance(bisect.next_action(plan), bisect.Run) else Step.PLANNING
        def resume(current: GroupRecord) -> GroupRecord:
            returns = tuple(entry for entry in current.returns if entry.row != current.row or entry.receipt)
            resumed = current._with_changes({"plan": plan, "hold": None,
                                             "upstream_commit": upstream_commit or current.upstream_commit})._begin(step)
            return replace(resumed, returns=returns)

        return self._save(resume)

    def _with_member_inputs(self, inputs: Mapping[Row, tuple[str, str]], resolve: Collection[Row]) -> GroupRecord:
        members: list[Member] = []
        for member in self.members:
            if member.outcome is bisect.Outcome.PENDING:
                line, item = inputs[member.row]
                # Only a row of a group that has not started can change its List items. The group resolves them again.
                if member.row in resolve:
                    member = replace(member, items=())
                member = replace(member, line=line, item=item)
            members.append(member)
        return replace(self, members=tuple(members))

    def record_daily_limit_use(self, words: str, approved_by: str) -> GroupRecord:
        """Save the words and the approver of a run outside the daily limit before the run starts."""
        use = DailyLimitUse(words, approved_by, datetime.now(timezone.utc).isoformat(timespec="seconds"))
        return self._save(lambda current: replace(current, daily_limit_uses=(*current.daily_limit_uses, use)))

    def save_member_items(self, items: Mapping[Row, Member]) -> GroupRecord:
        """Save the resolved List items of pending members before any merge uses them."""
        return self._save(lambda current: replace(current, members=tuple(
            replace(member, items=items[member.row].items) if member.row in items else member
            for member in current.members)))

    def update_member_inputs(self, inputs: Mapping[Row, tuple[str, str]], *, resolve: Collection[Row] = ()) -> GroupRecord:
        """Save new invocations for pending rows. The rows in resolve lose their saved List items."""
        return self._save(lambda current: current._with_member_inputs(inputs, resolve))

    def restart_gate(self, inputs: Pinned, member_inputs: Mapping[Row, tuple[str, str]], scope: frozenset[str], *,
                     upstream_commit: str, resolve: Collection[Row] = (), unmerged: Collection[str] = ()) -> GroupRecord:
        """Keep past receipts and start new gate evidence for the changed inputs.

        unmerged names the pending row commits that do not merge on the new base by themselves; they go back at once.
        """
        def restart(current: GroupRecord) -> GroupRecord:
            current._require_failure_items(final=True)
            members = current._with_member_inputs(member_inputs, resolve).members
            pending = {member.row.commit for member in members if member.outcome is bisect.Outcome.PENDING}
            plan = current.plan
            restarted = replace(current, plan_offset=current.run_count)
            complete_group = len(pending) == len(current.members)
            if plan is None or complete_group and plan.gates and plan.gates[0].gate.green:
                plan = None
            else:
                rows = tuple(row for row in plan.rows if plan.row_commits[row] in pending)
                midpoint = (len(rows) + 1) // 2
                parts = (rows[:midpoint], rows[midpoint:]) if len(rows) > 1 else (rows,)
                decided = tuple(decision for decision in plan.decided if decision.row not in rows)
                renewed = replace(plan, gates=(), ledger=(), conflicts=(), decided=decided, parts=parts,
                                  candidates=(), implied=(), search=bisect.Search(),
                                  search_stop=plan.subset_run_limit, recheck_tree=None)
                renewed = replace(renewed, main_commit=inputs.main_commit, base_commit=inputs.start_tip,
                                  ledger=restarted._planner_ledger(renewed, current.ledger))
                plan = bisect.main_moved(renewed, inputs.main_commit, scope, base_commit=inputs.start_tip,
                                         unmerged=unmerged)
            pinned = replace(current.pinned, gate_policy=inputs.gate_policy, main_commit=inputs.main_commit)
            return replace(restarted, members=members, pinned=pinned, base_commit=inputs.start_tip, scope=scope,
                           progress=Step.PLANNING, upstream_commit=upstream_commit, plan=plan, hold=None)

        return self._save(restart)

    def resume_action(self, *, tip_pushed: bool | None = None, tree: str | None = None,
                      commands: Sequence[bisect.CommandId] | None = None) -> ResumeAction:
        """Select recovery from saved evidence and the caller's remote check."""
        if isinstance(self.progress, Gating):
            return self._resume_gate(self.progress, tree, commands)
        match self.step:
            case Step.CLAIMED:
                return ResumeAction.START_GATE
            case Step.PLANNING:
                return ResumeAction.CONTINUE_PLAN
            case Step.ADDING_ENTRIES:
                return ResumeAction.ADD_ENTRIES
            case Step.PUSHING:
                if tip_pushed is None:
                    return ResumeAction.CHECK_PUSH
                return ResumeAction.MARK_PUSHED if tip_pushed else ResumeAction.REMOVE_ENTRIES_AND_REGATE
            case Step.PUSHED | Step.PROMOTING:
                return ResumeAction.PROMOTE
            case Step.PROMOTED | Step.COMPLETING:
                return ResumeAction.COMPLETE
            case Step.RETURNING:
                return ResumeAction.RETURN
            case Step.DONE:
                return ResumeAction.DONE
            case Step.GATING:
                raise ValueError("The saved gate needs its run inputs.")

    def _resume_gate(self, gate: Gating, tree: str | None,
                     commands: Sequence[bisect.CommandId] | None) -> ResumeAction:
        saved = next((run.result for run in reversed(self.evidence)
                      if (run.subset_id, run.base_commit, run.purpose)
                      == (gate.subset_id, gate.run.base_commit, gate.run.purpose)), None)
        commits = tuple(self.plan.row_commits[row] for row in gate.run.rows) if self.plan else gate.run.rows
        if any((conflict.base_commit, conflict.row_commits) == (gate.run.base_commit, commits)
               for conflict in self.conflicts):
            return ResumeAction.CONTINUE_PLAN
        observed = self.plan is not None and self.evidence_id(bisect.next_run_id(self.plan)) != gate.subset_id
        if saved is not None and saved.complete and (tree is None or tree == saved.tree) and (
                commands is None or set(commands) == set(saved.selected)):
            if observed and not saved.green:
                return ResumeAction.CONTINUE_PLAN
            return ResumeAction.USE_GATE_RESULT
        if observed:
            return ResumeAction.CONTINUE_PLAN
        if tree is None and saved is not None:
            tree = saved.tree
            commands = saved.selected
        if tree and commands:
            latest = {entry.command: entry for entry in self.ledger
                      if entry.tree == tree and entry.main == self.pinned.main_commit}
            if all(command in latest for command in commands):
                # The planner may already have asked for a second attempt on a red command.
                if self.plan is None or gate.run.purpose is bisect.Purpose.BISECT or all(
                    isinstance(latest[command].result, bisect.Passed) or latest[command].attempt >= 2
                    for command in commands
                ):
                    return ResumeAction.USE_GATE_RESULT
        return ResumeAction.RUN_GATE

    def _save(self, change: Callable[[GroupRecord], GroupRecord]) -> GroupRecord:
        path = _path(self.group_id)
        with file_lock.exclusive(path.with_suffix(".lock")):
            current = _read(path)
            self._check_revision(current)
            if current.step == Step.DONE:
                raise ValueError("A done group cannot change.")
            updated = replace(change(current), _revision=current._revision + 1)
            if updated.step == Step.DONE:
                updated._require_failure_items(final=True)
            elif updated.step in (Step.ADDING_ENTRIES, Step.PUSHING):
                updated._require_failure_items(final=False)
            _write(path, updated)
        return updated

    def _check_revision(self, current: GroupRecord) -> None:
        if current._revision != self._revision:
            raise ValueError("Load the current group record before saving changes.")

    def close(self) -> GroupRecord:
        """Mark the group done and archive it."""
        path = _path(self.group_id)
        folder = path.parent / "done"
        with file_lock.exclusive(path.with_suffix(".lock")):
            archived = folder / path.name
            current = _read(path if path.exists() else archived)
            self._check_revision(current)
            current._require_failure_items(final=True)
            folder.mkdir(exist_ok=True)
            with file_lock.exclusive(folder / ".trim.lock"):
                if path.exists():
                    done = current
                    if current.step is not Step.DONE:
                        done = replace(current, progress=Step.DONE, _revision=current._revision + 1)
                        _write(path, done)
                    _ = path.replace(archived)
                    sync_folder(folder)
                    sync_folder(path.parent)
                else:
                    done = current
                completed = sorted(folder.glob("g-*.json"), key=lambda item: (item.stat().st_mtime_ns, item.name))
                for previous in completed[:-_DONE_LIMIT]:
                    previous.unlink()
                sync_folder(folder)
        return done


def create(members: Sequence[Member], pinned: Pinned, *, contains: dict[str, frozenset[str]] | None = None,
           scope: frozenset[str] | None = None, upstream_commit: str = "") -> GroupRecord:
    """Claim the members and save the pinned inputs."""
    if not members:
        raise ValueError("A group needs at least one member.")
    rows = tuple(member.row for member in members)
    if len(set(rows)) != len(rows):
        raise ValueError("Each group member needs a distinct row.")
    if any(member.approved_by and member.approved_commit != member.row.commit for member in members):
        raise ValueError("A group member's go must name its exact commit.")
    sequence = _next_claim_sequence()
    started = datetime.now(timezone.utc).replace(microsecond=0)
    # A group that ends in its first second leaves its ID. A new claim of the same first row takes the next free second.
    for offset in range(_GROUP_ID_SECONDS):
        group_id = f"g-{started + timedelta(seconds=offset):%Y%m%dT%H%M%S}-{rows[0].commit[:8].lower()}"
        path = _path(group_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock.exclusive(path.with_suffix(".lock")):
            if path.exists() or (path.parent / "done" / path.name).exists():
                continue
            record = GroupRecord(group_id, tuple(members), pinned, pinned.start_tip, upstream_commit=upstream_commit,
                                 contains=contains, scope=frozenset() if scope is None else scope,
                                 claim_sequence=sequence)
            _write(path, record)
            return record
    raise FileExistsError(f"Groups of {rows[0].commit[:10]} exist for each second from {started:%Y%m%dT%H%M%S}.")


def active() -> dict[str, GroupRecord]:
    """Read the active group records in claim order.

    A record from before the claim sequence has sequence 0 and goes first, in ID order.
    """
    records: list[GroupRecord] = []
    for path in sorted((state_dir() / "groups").glob("g-*.json")):
        try:
            records.append(load(path.stem))
        except FileNotFoundError:
            continue
    return {record.group_id: record for record in sorted(records, key=lambda record: record.claim_sequence)}


def _next_claim_sequence() -> int:
    """Take the next claim number. The ID time can be ahead of the clock, so it cannot give the claim order."""
    path = state_dir() / "groups" / "claim_sequence"
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_suffix(".lock")):
        try:
            sequence = int(path.read_text(encoding="utf-8")) + 1
        except FileNotFoundError:
            sequence = 1
        write_text_atomic(path, f"{sequence}\n")
    return sequence


def load(group_id: str) -> GroupRecord:
    """Read an active or archived group record."""
    path = _path(group_id)
    try:
        return _read(path)
    except FileNotFoundError:
        return _read(path.parent / "done" / path.name)


def _path(group_id: str) -> Path:
    if _GROUP_ID.fullmatch(group_id) is None:
        raise ValueError(f"Invalid group ID {group_id!r}.")
    return state_dir() / "groups" / f"{group_id}.json"


def _write(path: Path, record: GroupRecord) -> None:
    data = cast(dict[str, object], asdict(replace(record, plan=None, ledger=(), evidence=())))
    progress = record.progress
    _ = data.pop("progress")
    data.update(step=record.step, subset_id=record.subset_id, tip=record.tip, row=record.row)
    if isinstance(progress, Gating):
        data["gate_run"] = asdict(progress.run)
    data["plan"] = None if record.plan is None else record.plan.to_json()
    data["evidence"] = [_evidence_json(run) for run in record.evidence]
    data["ledger"] = [_ledger_json(entry) for entry in record.ledger]
    data["scope"] = sorted(record.scope)
    if record.contains is not None:
        data["contains"] = {row: sorted(ancestors) for row, ancestors in record.contains.items()}
    write_text_atomic(path, json.dumps(data, allow_nan=False) + "\n")


class _MemberJSON(TypedDict):
    row: tuple[str, str, str]
    line: str
    item: str
    title: str
    approved_by: str
    approved_commit: str
    outcome: str
    published_tip: str
    failures: list[str]
    log: str
    entry_receipts: list[str]
    completion_receipt: str
    request_id: NotRequired[str]
    items: NotRequired[list[str]]


class _PinnedJSON(TypedDict):
    merge_branch: str
    production: str
    gate_policy: _JsonValue
    main_commit: str
    start_tip: str


class _CommandJSON(TypedDict):
    cwd: str
    args: list[str]


class _ResultJSON(TypedDict):
    names: list[str]
    no_verdict: str | None


class _EvidenceJSON(TypedDict):
    subset_id: str
    base_commit: str
    purpose: str
    commit: str
    tree: str
    selected: list[_CommandJSON]
    results: list[_ResultJSON]
    retried: list[tuple[_CommandJSON, str]]
    confirmed: NotRequired[list[tuple[_CommandJSON, str]]]
    no_verdict: str | None


class _LedgerJSON(TypedDict):
    run_id: str
    purpose: str
    rows: list[str]
    base: str
    main: str
    commit: str
    tree: str
    command: _CommandJSON
    attempt: int
    names: list[str]


class _ConflictJSON(TypedDict):
    base_commit: str
    row_commits: list[str]
    row: str
    alone: NotRequired[bool]


class _FailureKeyJSON(TypedDict):
    run_id: str
    tree: str
    command: _CommandJSON
    name: str


class _FailureItemJSON(TypedDict):
    key: _FailureKeyJSON
    receipt: str


class _SearchJSON(TypedDict):
    candidates: list[str]
    size: int
    next_index: int
    runs_used: int


class _HoldJSON(TypedDict):
    reason: str
    items: list[str]
    release: str
    search: _SearchJSON | None


class _ReturnJSON(TypedDict):
    row: tuple[str, str, str]
    item: str
    failures: list[str]
    log: str
    time: str
    detail: str
    receipt: str
    inputs: NotRequired[_IntentInputsJSON | None]
    input_refusal: NotRequired[bool]
    requested: NotRequired[bool]


class _DailyLimitUseJSON(TypedDict):
    words: str
    approved_by: str
    time: str


class _IntentInputsJSON(TypedDict):
    main: str
    rows: list[tuple[str, str, str]]


class _RunJSON(TypedDict):
    purpose: str
    base_commit: str
    rows: list[str]


class _GroupJSON(TypedDict):
    group_id: str
    members: list[_MemberJSON]
    pinned: _PinnedJSON
    base_commit: str
    step: str
    subset_id: str
    tip: str
    row: tuple[str, str, str] | None
    gate_run: NotRequired[_RunJSON]
    run_count: int
    upstream_commit: NotRequired[str]
    plan_offset: NotRequired[int]
    claim_sequence: NotRequired[int]
    _revision: int
    plan: bisect.PlanJSON | None
    evidence: list[_EvidenceJSON]
    hold: _HoldJSON | None
    ledger: list[_LedgerJSON]
    failure_items: list[_FailureItemJSON]
    required_failure_items: list[_FailureKeyJSON]
    contains: dict[str, list[str]] | None
    conflicts: list[_ConflictJSON]
    scope: list[str]
    daily_limit_uses: NotRequired[list[_DailyLimitUseJSON]]
    returns: list[_ReturnJSON]
    active: list[tuple[str, str, str]]


def _command(data: _CommandJSON) -> bisect.CommandId:
    return bisect.CommandId(data["cwd"], tuple(data["args"]))


def _failure_key(data: _FailureKeyJSON) -> FailureKey:
    return FailureKey(data["run_id"], data["tree"], _command(data["command"]), data["name"])


def _member(data: _MemberJSON) -> Member:
    return Member(Row(*data["row"]), data["line"], data["item"], data["title"], data["approved_by"],
                  data["approved_commit"], bisect.Outcome(data["outcome"]), data["published_tip"], tuple(data["failures"]),
                  data["log"], tuple(data["entry_receipts"]), data["completion_receipt"], data.get("request_id", ""),
                  tuple(data.get("items", [])))


def _command_json(command: bisect.CommandId) -> _CommandJSON:
    return {"cwd": command.cwd, "args": list(command.args)}


def _result_json(result: bisect.CommandResult) -> _ResultJSON:
    return {"names": sorted(result.names) if isinstance(result, bisect.Failed) else [],
            "no_verdict": result.reason if isinstance(result, bisect.NoVerdict) else None}


def _result(data: _ResultJSON) -> bisect.CommandResult:
    if data["no_verdict"] is not None:
        return bisect.NoVerdict(data["no_verdict"])
    return bisect.Failed(frozenset(data["names"])) if data["names"] else bisect.PASSED


def _evidence_json(run: Evidence) -> _EvidenceJSON:
    gate = run.result
    return {
        "subset_id": run.subset_id, "base_commit": run.base_commit, "purpose": run.purpose.value,
        "commit": gate.commit, "tree": gate.tree, "selected": [_command_json(command) for command in gate.selected],
        "results": [_result_json(gate.results[command]) for command in gate.selected],
        "retried": [(_command_json(command), name) for command, name in sorted(gate.retried)],
        "confirmed": [(_command_json(command), name) for command, name in sorted(gate.confirmed)],
        "no_verdict": gate.no_verdict.reason if gate.no_verdict is not None else None,
    }


def _evidence(data: _EvidenceJSON) -> Evidence:
    unavailable = data["no_verdict"]
    selected = tuple(_command(command) for command in data["selected"])
    results = {command: _result(result) for command, result in zip(selected, data["results"], strict=True)}
    gate = bisect.GateResult(
        data["commit"], data["tree"], selected, results,
        frozenset((_command(command), name) for command, name in data["retried"]),
        bisect.NoVerdict(unavailable) if unavailable is not None else None,
        frozenset((_command(command), name) for command, name in data.get("confirmed", [])),
    )
    return Evidence(data["subset_id"], data["base_commit"], bisect.Purpose(data["purpose"]), gate)


def _ledger_json(entry: bisect.LedgerEntry) -> _LedgerJSON:
    return {
        "run_id": entry.run_id, "purpose": entry.purpose.value, "rows": list(entry.rows), "base": entry.base,
        "main": entry.main, "commit": entry.commit, "tree": entry.tree, "command": _command_json(entry.command),
        "attempt": entry.attempt, "names": sorted(entry.result.names) if isinstance(entry.result, bisect.Failed) else [],
    }


def _ledger_entry(data: _LedgerJSON) -> bisect.LedgerEntry:
    result = bisect.Failed(frozenset(data["names"])) if data["names"] else bisect.PASSED
    return bisect.LedgerEntry(data["run_id"], bisect.Purpose(data["purpose"]), tuple(data["rows"]), data["base"],
                              data["main"], data["commit"], data["tree"], _command(data["command"]),
                              data["attempt"], result)


def _hold(data: _HoldJSON) -> Hold:
    search = data["search"]
    position = (None if search is None else
                bisect.Search(tuple(search["candidates"]), search["size"], search["next_index"], search["runs_used"]))
    return Hold(HoldReason(data["reason"]), tuple(data["items"]), Release(data["release"]), position)


def _return_entry(data: _ReturnJSON) -> ReturnEntry:
    inputs = data.get("inputs")
    saved = IntentInputs(inputs["main"], tuple(Row(*row) for row in inputs["rows"])) if inputs is not None else None
    return ReturnEntry(Row(*data["row"]), data["item"], tuple(data["failures"]), data["log"], data["time"],
                       data["detail"], data["receipt"], saved, data.get("input_refusal", False),
                       data.get("requested", False))


def _read(path: Path) -> GroupRecord:
    data = cast(_GroupJSON, json.loads(path.read_text(encoding="utf-8")))
    if path.stem != data["group_id"]:
        raise ValueError(f"The group ID does not match {path.name}.")
    plan = None if data["plan"] is None else bisect.Plan.from_json(data["plan"])
    members = tuple(_member(member) for member in data["members"])
    contains = None if data["contains"] is None else {
        row: frozenset(ancestors) for row, ancestors in data["contains"].items()
    }
    step = Step(data["step"])
    subset_id = data["subset_id"]
    gate = data.get("gate_run")
    run = None
    if gate is not None:
        run = bisect.Run(bisect.Purpose(gate["purpose"]), gate["base_commit"], tuple(gate["rows"]))
    elif step is Step.GATING and subset_id:
        if plan is not None:
            action = bisect.next_action(plan)
            local_number = int(subset_id.rsplit("/s", 1)[1]) - data.get("plan_offset", 0)
            local_id = f"{data['group_id']}/s{local_number}"
            run = next((item.run for item in plan.gates if item.run_id == local_id), None)
            if run is None and isinstance(action, bisect.Run):
                run = action
        if run is None:
            run = _initial_run(members, data["base_commit"], contains or {})
    row = None if data["row"] is None else Row(*data["row"])
    record = GroupRecord(
        group_id=data["group_id"],
        members=members,
        pinned=Pinned(**data["pinned"]),
        base_commit=data["base_commit"],
        progress=_progress(step, subset_id, data["tip"], row, run),
        run_count=data["run_count"],
        _revision=data["_revision"],
        plan=plan,
        evidence=tuple(_evidence(run) for run in data["evidence"]),
        hold=None if data["hold"] is None else _hold(data["hold"]),
        ledger=tuple(_ledger_entry(entry) for entry in data["ledger"]),
        failure_items=tuple(FailureItem(_failure_key(item["key"]), item["receipt"]) for item in data["failure_items"]),
        required_failure_items=tuple(_failure_key(key) for key in data["required_failure_items"]),
        contains=contains,
        conflicts=tuple(bisect.MergeConflict(conflict["base_commit"], tuple(conflict["row_commits"]), conflict["row"],
                                             conflict.get("alone", False))
                        for conflict in data["conflicts"]),
        scope=frozenset(data["scope"]),
        daily_limit_uses=tuple(DailyLimitUse(**use) for use in data.get("daily_limit_uses", [])),
        returns=tuple(_return_entry(entry) for entry in data["returns"]),
        active=tuple(Row(*row) for row in data["active"]),
        upstream_commit=data.get("upstream_commit", ""),
        plan_offset=data.get("plan_offset", 0),
        claim_sequence=data.get("claim_sequence", 0),
    )
    if plan is not None and record.plan_offset:
        ledger = record._planner_ledger(plan, record.ledger)  # pyright: ignore[reportPrivateUsage]
        record = replace(record, plan=replace(plan, ledger=ledger))
    return record._recover_partial_subset()  # pyright: ignore[reportPrivateUsage]
