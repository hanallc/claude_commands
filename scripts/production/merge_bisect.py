"""Plan the tests and publications of a merge group."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from math import comb
from types import MappingProxyType
from typing import NotRequired, TypedDict, cast, final


class Purpose(StrEnum):
    BISECT = "bisect"
    MAIN = "main"
    CONFIRM_MAIN = "confirm-main"
    CONFIRM_TIP = "confirm-tip"
    SUBSET = "subset"
    RECHECK = "recheck"


@dataclass(frozen=True)
class Run:
    """Request preparation of a checkout for the gate."""

    purpose: Purpose
    base_commit: str
    rows: tuple[str, ...]


@dataclass(frozen=True)
class Publish:
    rows: tuple[str, ...]
    commit: str


@dataclass(frozen=True, order=True)
class CommandId:
    cwd: str
    args: tuple[str, ...]


@dataclass(frozen=True)
class GateToRun:
    """Authorize the gate on the prepared checkout."""

    run: Run
    commit: str
    tree: str
    selected: tuple[CommandId, ...]


@dataclass(frozen=True)
class Passed:
    pass


@dataclass(frozen=True)
class Failed:
    names: frozenset[str]

    def __post_init__(self) -> None:
        if not self.names:
            raise ValueError("A failed command must name its failure.")


@dataclass(frozen=True)
class NoVerdict:
    reason: str


PASSED = Passed()
type CommandResult = Passed | Failed | NoVerdict
type Failure = tuple[CommandId, str]


@dataclass(frozen=True)
class GateResult:
    commit: str
    tree: str
    selected: tuple[CommandId, ...]
    results: Mapping[CommandId, CommandResult]
    retried: frozenset[Failure] = frozenset()
    no_verdict: NoVerdict | None = None

    def __post_init__(self) -> None:
        if len(set(self.selected)) != len(self.selected) or set(self.selected) != set(self.results):
            raise ValueError("Each selected command must have one result.")
        if any(command not in self.selected for command, _ in self.retried):
            raise ValueError("A retry must name a selected command.")
        if self.complete and (not self.commit or not self.tree):
            raise ValueError("A complete gate must name its commit and tree.")
        object.__setattr__(self, "results", MappingProxyType(dict(self.results)))

    @property
    def complete(self) -> bool:
        return self.no_verdict is None and all(not isinstance(result, NoVerdict) for result in self.results.values())

    @property
    def green(self) -> bool:
        return self.complete and all(isinstance(result, Passed) for result in self.results.values())


@dataclass(frozen=True)
class MergeConflict:
    """A row that does not merge. A row with alone set does not merge on the run base by itself."""

    base_commit: str
    row_commits: tuple[str, ...]
    row: str
    alone: bool = False


@dataclass(frozen=True)
class LedgerEntry:
    run_id: str
    purpose: Purpose
    rows: tuple[str, ...]
    base: str
    main: str
    commit: str
    tree: str
    command: CommandId
    attempt: int
    result: Passed | Failed


class Outcome(StrEnum):
    MERGED = "merged"
    SENT_BACK = "sent-back"
    NEEDS_REBASE = "needs-rebase"
    HELD_WITH_ANCESTOR = "held-with-ancestor"
    PENDING = "pending"


@dataclass(frozen=True)
class RowResult:
    row: str
    outcome: Outcome
    failures: frozenset[str] = frozenset()
    with_rows: tuple[str, ...] = ()
    conflict: MergeConflict | None = None
    evidence: frozenset[Failure] = frozenset()
    input_refusal: bool = False

    def __post_init__(self) -> None:
        match self.outcome:
            case Outcome.SENT_BACK:
                valid = (self.input_refusal != bool(self.evidence)
                         and self.failures == frozenset(name for _, name in self.evidence)
                         and not self.with_rows and self.conflict is None)
            case Outcome.NEEDS_REBASE:
                valid = not self.evidence and bool(self.failures) != (self.conflict is not None)
            case Outcome.HELD_WITH_ANCESTOR:
                valid = len(self.with_rows) == 1 and not (self.evidence or self.failures or self.conflict)
            case Outcome.MERGED | Outcome.PENDING:
                valid = not (self.evidence or self.failures or self.with_rows or self.conflict)
        if not valid or self.input_refusal and self.outcome is not Outcome.SENT_BACK:
            raise ValueError("The evidence must match the row outcome.")


class EventState(StrEnum):
    INTERMITTENT = "intermittent"
    EXPLAINED = "explained"
    UNEXPLAINED = "unexplained"


@dataclass(frozen=True)
class EventResult:
    entry: LedgerEntry
    name: str
    state: EventState
    main_red: bool = False


@dataclass(frozen=True)
class GroupResult:
    rows: tuple[RowResult, ...]
    events: tuple[EventResult, ...]
    unresolved: tuple[str, ...]


class Hold(StrEnum):
    ACTIVE = "active"
    DONE = "done"
    MAIN_RED = "main-red"
    HELD = "held"
    UNSETTLED = "unsettled"
    SEARCH_LIMIT = "search-limit"


@dataclass(frozen=True)
class Search:
    candidates: tuple[str, ...] = ()
    size: int = 0
    next_index: int = 0
    runs_used: int = 0


SUBSET_CANDIDATE_LIMIT = 64


class _Stage(StrEnum):
    WHOLE = "whole"
    MAIN = "main"
    BISECT = "bisect"
    CONFIRM_TIP = "confirm-tip"
    SUBSET = "subset"
    CONFIRM_MAIN = "confirm-main"
    RECHECK = "recheck"


@dataclass(frozen=True)
class _Observation:
    run_id: str
    run: Run
    main: str
    scope: frozenset[str]
    gate: GateResult
    recheck_tree: str | None = None


@dataclass(frozen=True)
class Plan:
    rows: tuple[str, ...]
    contains: Mapping[str, frozenset[str]]
    row_commits: Mapping[str, str]
    main_commit: str
    base_commit: str
    scope: frozenset[str]
    subset_run_limit: int
    group_id: str
    ledger: tuple[LedgerEntry, ...] = ()
    conflicts: tuple[MergeConflict, ...] = ()
    search: Search = field(default_factory=Search)
    hold: Hold | None = None
    stage: _Stage = _Stage.MAIN
    parts: tuple[tuple[str, ...], ...] = ()
    candidates: tuple[str, ...] = ()
    remaining: tuple[str, ...] = ()
    decided: tuple[RowResult, ...] = ()
    gates: tuple[_Observation, ...] = ()
    pinned_rows: frozenset[str] = frozenset()
    search_stop: int = 0
    action: Run | Publish | None = None
    recheck_tree: str | None = None
    subset_candidates_checked: int = 0

    @property
    def stop(self) -> Hold:
        if self.hold is not None:
            return self.hold
        return Hold.ACTIVE if self.action is not None else Hold.DONE

    @property
    def file_now(self) -> tuple[EventResult, ...]:
        events = _events(self, _History(self))
        return tuple(event for event in events if event.state is EventState.INTERMITTENT
                     or self.hold is Hold.UNSETTLED and event.state is EventState.UNEXPLAINED
                     or event.main_red)

    def to_json(self) -> PlanJSON:
        return to_json(self)

    @classmethod
    def from_json(cls, data: Mapping[str, object]) -> Plan:
        return from_json(data)


def _ordered_rows(rows: tuple[str, ...], contains: Mapping[str, frozenset[str]]) -> tuple[
        tuple[str, ...], Mapping[str, frozenset[str]]]:
    if not rows or len(set(rows)) != len(rows):
        raise ValueError("The group must have distinct rows.")
    if set(contains).difference(rows) or any(set(ancestors).difference(rows) for ancestors in contains.values()):
        raise ValueError("Ancestry must refer to group rows.")
    ordered: list[str] = []
    ancestors: dict[str, frozenset[str]] = {}
    waiting = list(rows)
    while waiting:
        for row in waiting:
            parents = contains.get(row, frozenset())
            if parents <= ancestors.keys():
                ancestors[row] = parents.union(*(ancestors[parent] for parent in parents))
                ordered.append(row)
                waiting.remove(row)
                break
        else:
            raise ValueError("Group ancestry contains a cycle.")
    return tuple(ordered), MappingProxyType(ancestors)


def merge_order(rows: tuple[str, ...], contains: Mapping[str, frozenset[str]]) -> tuple[str, ...]:
    """The order in which the group gate merges its rows: each row after the rows it contains, else in the given order."""
    return _ordered_rows(rows, contains)[0]


def _split(rows: tuple[str, ...]) -> tuple[tuple[str, ...], ...]:
    middle = (len(rows) + 1) // 2
    return rows[:middle], rows[middle:]


def start(rows: tuple[str, ...], contains: Mapping[str, frozenset[str]], main_commit: str, scope: frozenset[str],
          result: GateResult | MergeConflict, *, base_commit: str | None = None, subset_run_limit: int = 30,
          group_id: str = "group", row_commits: Mapping[str, str] | None = None) -> Plan:
    """Record the red group gate and plan the first run on pinned main."""
    if subset_run_limit < 0:
        raise ValueError("The subset run limit must be nonnegative.")
    ordered, ancestry = _ordered_rows(rows, contains)
    commits = {row: row for row in rows} if row_commits is None else dict(row_commits)
    if commits.keys() != ancestry.keys():
        raise ValueError("Each group row must have one commit.")
    base = main_commit if base_commit is None else base_commit
    initial = Run(Purpose.BISECT, base, ordered)
    plan = Plan(ordered, ancestry, MappingProxyType(commits), main_commit, base, scope, subset_run_limit, group_id,
                parts=_split(ordered) if len(ordered) > 1 else (),
                candidates=ordered if len(ordered) == 1 else (), search_stop=subset_run_limit)
    if isinstance(result, GateResult) and result.green:
        return replace(_record_gate(plan, initial, result), action=Publish(ordered, result.commit))
    return _advance(_record(plan, initial, result))


def next_action(plan: Plan) -> Run | Publish | None:
    return plan.action


def next_run_id(plan: Plan) -> str:
    """Name the next attempt, including attempts that stop before the gate."""
    return f"{plan.group_id}/s{len(plan.gates) + len(plan.conflicts) + 1}"


def recheck_tree(plan: Plan) -> str | None:
    """Give the expected tree of the next recheck."""
    return plan.recheck_tree


def command_attempts(plan: Plan, tree: str, command: CommandId) -> int:
    """Count the attempts a prepared tree used for a command."""
    return sum(entry.tree == tree and entry.command == command for entry in plan.ledger)


def _record_gate(plan: Plan, run: Run, gate: GateResult, *, reused: bool = False) -> Plan:
    observation = _Observation(next_run_id(plan), run, plan.main_commit, plan.scope, gate, plan.recheck_tree)
    gates = (*plan.gates, observation)
    if reused:
        return replace(plan, gates=gates)
    history = _History(plan)
    ledger = tuple(
        _entry(observation, command, history.attempts(gate.tree, command) + 1, result)
        for command in gate.selected if not isinstance(result := gate.results[command], NoVerdict)
    )
    return replace(plan, ledger=(*plan.ledger, *ledger), gates=gates)


def _entry(observation: _Observation, command: CommandId, attempt: int, result: Passed | Failed) -> LedgerEntry:
    run, gate = observation.run, observation.gate
    return LedgerEntry(observation.run_id, run.purpose, run.rows, run.base_commit, observation.main,
                       gate.commit, gate.tree, command, attempt, result)


def _key(plan: Plan, run: Run) -> tuple[str, tuple[str, ...]]:
    return run.base_commit, tuple(plan.row_commits[row] for row in run.rows)


def _record(plan: Plan, run: Run, result: GateResult | MergeConflict, *, reused: bool = False) -> Plan:
    if isinstance(result, MergeConflict):
        if _key(plan, run) != (result.base_commit, result.row_commits) or result.row not in run.rows:
            raise ValueError("The conflict does not match the run.")
        plan = replace(plan, conflicts=(*plan.conflicts, result))
        if not result.alone:
            return plan
        # The row goes back to its owner at once. The other pending rows run again as one whole run.
        plan = _record_decision(plan, RowResult(result.row, Outcome.NEEDS_REBASE, conflict=result))
        return replace(plan, stage=_Stage.WHOLE, parts=(), candidates=(), remaining=(),
                       search=Search(runs_used=plan.search.runs_used))
    recorded = _record_gate(plan, run, result, reused=reused)
    if not result.complete and run.purpose is not Purpose.RECHECK:
        return replace(recorded, hold=Hold.HELD)
    return recorded


def prepare_gate(plan: Plan, run: Run, commit: str, tree: str, selected: tuple[CommandId, ...]) -> GateToRun | Plan:
    """Check the prepared tree and commands before the caller starts the gate.

    A plan result uses existing evidence or holds if the evidence is incomplete.
    """
    if run != next_action(plan) or not commit or not tree:
        raise ValueError("The prepared checkout must match the next run.")
    history = _History(plan)
    if all(history.attempts(tree, command) < 2 for command in selected):
        return GateToRun(run, commit, tree, selected)
    previous = history.by_selection.get((tree, frozenset(selected)))
    if previous is None or (run.purpose is Purpose.RECHECK and tree != plan.recheck_tree):
        gate = GateResult(commit, tree, selected, dict.fromkeys(selected, NoVerdict("Attempt limit reached.")))
    else:
        gate = GateResult(commit, tree, selected, previous.results)
    return _finish_run(_record(plan, run, gate, reused=True), run, ran_gate=False)


def observe(plan: Plan, action: Run | GateToRun, result: GateResult | MergeConflict) -> Plan:
    """Record a gate result or a failure during preparation."""
    run = action.run if isinstance(action, GateToRun) else action
    if run != next_action(plan):
        raise ValueError("The result does not match the next run.")
    gate = result if isinstance(result, GateResult) else None
    if isinstance(action, GateToRun):
        if gate is None or (gate.commit, gate.tree, gate.selected) != (action.commit, action.tree, action.selected):
            raise ValueError("The result must match the authorized gate.")
    elif gate is not None and gate.commit and gate.tree:
        checked = prepare_gate(plan, run, gate.commit, gate.tree, gate.selected)
        if isinstance(checked, Plan):
            return checked
    return _finish_run(_record(plan, run, result), run, ran_gate=gate is not None and bool(gate.tree))


def _finish_run(plan: Plan, run: Run, *, ran_gate: bool) -> Plan:
    plan = replace(plan, action=None, recheck_tree=None)
    if run.purpose is Purpose.SUBSET:
        plan = replace(plan, search=_next_subset(plan.search, ran_gate=ran_gate))
        if ran_gate and plan.gates[-1].gate.green:
            return _offer(plan, run, plan.gates[-1])
    return _advance(plan)


def _restart_round(plan: Plan) -> Plan:
    pending = _pending(plan)
    candidates = tuple(row for row in plan.rows if row in pending and row in plan.candidates)
    # A row that never failed alone goes first, so a main that moves during the round lets it publish first and the
    # round ends sooner. Each red row then runs on that tip (group 8, Dec 12).
    failed_alone = _failed_alone(plan)
    remaining = (*(row for row in candidates if row not in failed_alone),
                 *(row for row in candidates if row in failed_alone))
    return replace(plan, candidates=candidates, remaining=remaining, stage=_Stage.CONFIRM_TIP,
                   search=Search(runs_used=plan.search.runs_used))


def _red_alone_before(plan: Plan, history: _History, row: str, observation: _Observation) -> bool:
    """The row is stable red alone on pinned main now and had the same stable failure alone on an earlier pinned main."""
    run = observation.run
    if run.base_commit != plan.main_commit or run.rows != (row,) or (plan.main_commit, (), plan.scope) not in history.complete:
        return False
    names = frozenset(name for _, name in _stable(history, observation.gate))
    return bool(names) and any(
        earlier.run.rows == (row,) and earlier.run.base_commit == earlier.main != plan.main_commit
        and names <= frozenset(name for _, name in _stable(history, earlier.gate))
        for earlier in plan.gates)


def _failed_alone(plan: Plan) -> frozenset[str]:
    return frozenset(observation.run.rows[0] for observation in plan.gates
                     if len(observation.run.rows) == 1 and not observation.gate.green)


def published(plan: Plan, publish: Publish, tip: str) -> Plan:
    """Complete every row of the published part and use its actual tip."""
    if publish != next_action(plan):
        raise ValueError("The publication does not match the next action.")
    updated = replace(plan, base_commit=tip, action=None,
                      decided=(*plan.decided, *(RowResult(row, Outcome.MERGED) for row in publish.rows)))
    if plan.stage is not _Stage.BISECT:
        if plan.stage in (_Stage.MAIN, _Stage.WHOLE):
            return _advance(replace(updated, stage=_Stage.RECHECK))
        updated = _restart_round(updated)
    return _advance(updated)


def _pending(plan: Plan) -> frozenset[str]:
    return frozenset(plan.rows).difference(decision.row for decision in plan.decided)


def _closed_rows(plan: Plan) -> frozenset[str]:
    return frozenset(decision.row for decision in plan.decided
                     if decision.outcome in (Outcome.SENT_BACK, Outcome.HELD_WITH_ANCESTOR))


def return_unmerged(plan: Plan, base_commit: str, unmerged: Collection[str]) -> Plan:
    """Send back each pending row whose commit is in unmerged: it does not merge on base_commit by itself."""
    for row in plan.rows:
        if row in _pending(plan) and plan.row_commits[row] in unmerged:
            conflict = MergeConflict(base_commit, (plan.row_commits[row],), row, alone=True)
            plan = _record_decision(replace(plan, conflicts=(*plan.conflicts, conflict)),
                                    RowResult(row, Outcome.NEEDS_REBASE, conflict=conflict))
    return plan


def main_moved(plan: Plan, main_commit: str, scope: frozenset[str], *, base_commit: str | None = None,
               unmerged: Collection[str] = ()) -> Plan:
    """Keep past gate evidence and check the new pinned main first.

    unmerged names the commits of pending rows that do not merge on the new base by themselves. Each such row
    goes back at once, before any gate runs (List 2467: a main check has no rows, so it finds no conflict).
    """
    if base_commit is None:
        base_commit = plan.base_commit if main_commit == plan.main_commit else main_commit
    base = base_commit
    plan = return_unmerged(plan, base, unmerged)
    pinned_rows = (frozenset(decision.row for decision in plan.decided if decision.outcome is Outcome.MERGED)
                   if main_commit != plan.main_commit else plan.pinned_rows)
    if not _pending(plan):
        return replace(plan, main_commit=main_commit, base_commit=base, scope=scope, hold=None, action=None,
                       pinned_rows=pinned_rows, recheck_tree=None)
    pending = tuple(row for row in plan.rows if row in _pending(plan))
    moved = (base, main_commit) != (plan.base_commit, plan.main_commit)
    if moved:
        # A row that failed alone on any tree is a candidate, and the split parts stay, so a main that moves often
        # cannot hold a row in the group for ever (group 7, Dec 11).
        failed_alone = _failed_alone(plan)
        candidates = _with(tuple(row for row in plan.candidates if row in pending),
                           tuple(row for row in pending if row in failed_alone))
        rest = tuple(row for row in pending if row not in candidates)
        parts = tuple(part for part in (tuple(row for row in part if row in rest) for part in plan.parts) if part)
        unsplit = tuple(row for row in rest if not any(row in part for part in parts))
        parts = (*parts, unsplit) if unsplit else parts
        if len(parts) == 1 and len(parts[0]) == 1:
            candidates, parts = (*candidates, *parts[0]), ()
    else:
        parts, candidates = plan.parts, plan.candidates
    return _advance(replace(plan, main_commit=main_commit, base_commit=base, scope=scope, hold=None,
                            pinned_rows=pinned_rows, stage=_Stage.MAIN, parts=parts, candidates=candidates,
                            remaining=(), search=Search(runs_used=plan.search.runs_used),
                            action=None, recheck_tree=None))


def resume_search(plan: Plan, base_commit: str, main_commit: str) -> Plan:
    """Give a paused search another set of candidates and runs."""
    if plan.hold is not Hold.SEARCH_LIMIT:
        raise ValueError("The search has no limit hold.")
    updated = replace(plan, search_stop=plan.search.runs_used + plan.subset_run_limit,
                      subset_candidates_checked=0)
    if main_commit != plan.main_commit:
        pinned = frozenset(decision.row for decision in plan.decided if decision.outcome is Outcome.MERGED)
        return _advance(replace(updated, main_commit=main_commit, base_commit=base_commit, pinned_rows=pinned,
                                hold=None, stage=_Stage.MAIN, parts=()))
    if base_commit != plan.base_commit:
        return _advance(_restart_round(replace(updated, base_commit=base_commit, hold=None)))
    return _advance(replace(updated, hold=None))


@final
class _History:
    def __init__(self, plan: Plan) -> None:
        self.counts: dict[tuple[str, CommandId], int] = {}
        self.commands: dict[tuple[str, CommandId], list[LedgerEntry]] = {}
        self.gates: dict[tuple[str, tuple[str, ...], frozenset[str]], _Observation] = {}
        self.complete: dict[tuple[str, tuple[str, ...], frozenset[str]], _Observation] = {}
        self.by_selection: dict[tuple[str, frozenset[CommandId]], GateResult] = {}
        self.executed_runs = frozenset(entry.run_id for entry in plan.ledger)
        self.conflicts = {(conflict.base_commit, conflict.row_commits): conflict for conflict in plan.conflicts}
        self.retried: set[tuple[str, CommandId, str]] = set()
        unusable = set[str]()
        for observation in plan.gates:
            run, gate = observation.run, observation.gate
            if run.purpose is Purpose.RECHECK and (not gate.complete or gate.tree != observation.recheck_tree):
                unusable.add(observation.run_id)
                continue
            key = run.base_commit, run.rows, observation.scope
            self.gates[key] = observation
            if gate.complete:
                self.complete[key] = observation
                if self.executed(observation):
                    self.by_selection[gate.tree, frozenset(gate.selected)] = gate
            self.retried.update((gate.tree, command, name) for command, name in gate.retried)
        for entry in plan.ledger:
            key = entry.tree, entry.command
            self.counts[key] = self.counts.get(key, 0) + 1
            if entry.run_id not in unusable:
                self.commands.setdefault(key, []).append(entry)

    def attempts(self, tree: str, command: CommandId) -> int:
        return self.counts.get((tree, command), 0)

    def executed(self, observation: _Observation) -> bool:
        # A gate with no commands never uses the attempt cache.
        return not observation.gate.selected or observation.run_id in self.executed_runs

    def intermittent(self, tree: str, command: CommandId, name: str) -> bool:
        return (tree, command, name) in self.retried or self.passed(tree, command)

    def passed(self, tree: str, command: CommandId) -> bool:
        return any(isinstance(entry.result, Passed) for entry in self.commands.get((tree, command), ()))

    def stable(self, tree: str, command: CommandId, name: str) -> bool:
        return not self.intermittent(tree, command, name) and sum(
            isinstance(entry.result, Failed) and name in entry.result.names
            for entry in self.commands.get((tree, command), ())) == 2

    def can_retry(self, gate: GateResult) -> bool:
        return all(self.attempts(gate.tree, command) < 2 for command in gate.selected)

    def clean_pass(self, gate: GateResult) -> bool:
        return gate.green and all(isinstance(entry.result, Passed) for command in gate.selected
                                  for entry in self.commands.get((gate.tree, command), ())) and not any(
            tree == gate.tree and command in gate.selected for tree, command, _ in self.retried)


def _run(plan: Plan, purpose: Purpose, rows: tuple[str, ...], *, on_main: bool = False) -> Run:
    base = plan.main_commit if on_main else plan.base_commit
    ancestors = frozenset(rows).union(*(plan.contains[row] for row in rows))
    present = plan.pinned_rows if on_main or base == plan.main_commit else frozenset(
        decision.row for decision in plan.decided if decision.outcome is Outcome.MERGED)
    return Run(purpose, base, tuple(row for row in plan.rows if row in ancestors and row not in present))


def _gate(plan: Plan, history: _History, run: Run, *, confirm: bool = False) -> _Observation | MergeConflict | Run | None:
    """Reuse the gate of the same ordered rows, base and selected scope."""
    if _closed_rows(plan).intersection(run.rows):
        return None
    if (conflict := history.conflicts.get(_key(plan, run))) is not None:
        return conflict
    group_gate = (len(plan.rows) > 1 and bool(plan.gates)
                  and Run(Purpose.BISECT, run.base_commit, run.rows) == plan.gates[0].run)
    if observation := history.complete.get((run.base_commit, run.rows, plan.scope)):
        gate = observation.gate
        if gate.green or group_gate or not confirm or not history.can_retry(gate):
            return observation
    latest = history.gates.get((run.base_commit, run.rows, plan.scope))
    if group_gate or (latest is not None and not history.can_retry(latest.gate)):
        return None
    return run


def _with(candidates: tuple[str, ...], rows: tuple[str, ...]) -> tuple[str, ...]:
    return (*candidates, *(row for row in rows if row not in candidates))


def _offer(plan: Plan, run: Run, observation: _Observation) -> Plan:
    if (run.base_commit != plan.base_commit or not observation.gate.green
            or (observation.gate.selected and not any(entry.run_id == observation.run_id for entry in plan.ledger))
            or not frozenset(run.rows) <= _pending(plan)):
        raise ValueError("Publication requires a green gate of pending rows on the current tip.")
    return replace(plan, action=Publish(run.rows, observation.gate.commit))


def _subset(search: Search) -> tuple[str, ...]:
    """Find the subset at the stored index in queue order."""
    index, size = search.next_index, search.size
    remaining = len(search.candidates)
    subset: list[str] = []
    for row in search.candidates:
        if not size:
            break
        remaining -= 1
        count = comb(remaining, size - 1)
        if index < count:
            subset.append(row)
            size -= 1
        else:
            index -= count
    return tuple(subset)


def _next_subset(search: Search, *, ran_gate: bool = False) -> Search:
    index = search.next_index + 1
    used = search.runs_used + ran_gate
    if index == comb(len(search.candidates), search.size):
        return replace(search, size=search.size - 1, next_index=0, runs_used=used)
    return replace(search, next_index=index, runs_used=used)


def _stable(history: _History, gate: GateResult) -> frozenset[Failure]:
    return frozenset((command, name) for command in gate.selected
                     for entry in history.commands.get((gate.tree, command), ())
                     if isinstance(entry.result, Failed)
                     for name in entry.result.names if history.stable(gate.tree, command, name))


def _decision(plan: Plan, history: _History, row: str, main_run: Run, isolated: GateResult | MergeConflict | None,
              tip: GateResult | MergeConflict | None) -> RowResult:
    merged = tuple(candidate for candidate in plan.rows if any(
        decision.row == candidate and decision.outcome is Outcome.MERGED for decision in plan.decided))
    if isinstance(isolated, GateResult) and not isolated.green:
        stable = _stable(history, isolated)
        base = history.complete[(plan.main_commit, (), plan.scope)].gate
        # An earlier green run must cover any ancestor that the pinned main lacks.
        ancestors = tuple(other for other in main_run.rows if other != row)
        ancestor = history.complete.get((plan.main_commit, ancestors, plan.scope)) if ancestors else None
        if ancestors and (ancestor is None or not ancestor.gate.green):
            stable = frozenset[Failure]()
        if ancestor is not None:
            base = ancestor.gate
            # This tip contains only the required ancestors since pinned main.
            if not stable and base.green and base.commit == plan.base_commit and isinstance(tip, GateResult):
                stable = _stable(history, tip)
        evidence = frozenset((command, name) for command, name in stable
                             if command not in base.selected or history.passed(base.tree, command))
        if evidence:
            return RowResult(row, Outcome.SENT_BACK, frozenset(name for _, name in evidence), evidence=evidence)
    if isinstance(tip, MergeConflict) and tip.row == row:
        return RowResult(row, Outcome.NEEDS_REBASE, with_rows=merged, conflict=tip)
    if isinstance(isolated, GateResult) and history.clean_pass(isolated) and isinstance(tip, GateResult):
        evidence = _stable(history, tip)
        if evidence:
            return RowResult(row, Outcome.NEEDS_REBASE, frozenset(name for _, name in evidence), merged)
    return RowResult(row, Outcome.PENDING)


def _record_decision(plan: Plan, decision: RowResult) -> Plan:
    descendants = tuple(RowResult(row, Outcome.HELD_WITH_ANCESTOR, with_rows=(decision.row,))
                        for row in plan.rows if row in _pending(plan) and decision.row in plan.contains[row]
                        and (decision.outcome is Outcome.SENT_BACK
                             or decision.conflict is not None and decision.conflict.alone))
    return replace(plan, decided=(*plan.decided, decision, *descendants))


def continue_after_input_refusal(plan: Plan, row: str | None, scope: frozenset[str]) -> Plan:
    """Test the remaining rows together after the group returns a refused input."""
    if row is not None:
        plan = _record_decision(plan, RowResult(row, Outcome.SENT_BACK, input_refusal=True))
    return _continue_with_pending(plan, scope)


def continue_after_main_merges(plan: Plan, commits: frozenset[str]) -> Plan:
    """Complete rows whose commits are already on published main."""
    rows = frozenset(row for row in plan.rows if plan.row_commits[row] in commits)
    decided = tuple(decision for decision in plan.decided if decision.row not in rows)
    decided += tuple(RowResult(row, Outcome.MERGED) for row in plan.rows if row in rows)
    plan = replace(plan, decided=decided, pinned_rows=plan.pinned_rows | rows)
    if not _pending(plan):
        return replace(plan, action=None, hold=None)
    return _continue_with_pending(plan, plan.scope)


def _continue_with_pending(plan: Plan, scope: frozenset[str]) -> Plan:
    waiting = _pending(plan)
    pending = tuple(row for row in plan.rows if row in waiting)
    plan = replace(plan, scope=scope, hold=None, stage=_Stage.BISECT, parts=(pending,) if pending else (),
                   candidates=(), remaining=(), search=Search(runs_used=plan.search.runs_used),
                   action=None, recheck_tree=None)
    return replace(plan, action=_run(plan, Purpose.BISECT, pending)) if pending else _advance(plan)


def _advance(plan: Plan) -> Plan:
    if plan.hold is not None:
        return plan
    history = _History(plan)
    while True:
        pending = _pending(plan)
        match plan.stage:
            case _Stage.WHOLE:
                rows = tuple(row for row in plan.rows if row in pending)
                if not rows:
                    return plan
                run = _run(plan, Purpose.BISECT, rows)
                gate = _gate(plan, history, run)
                if isinstance(gate, Run):
                    return replace(plan, action=gate)
                if isinstance(gate, _Observation) and gate.gate.green and history.executed(gate):
                    return _offer(plan, run, gate)
                plan = replace(plan, stage=_Stage.MAIN, parts=_split(rows) if len(rows) > 1 else (),
                               candidates=rows if len(rows) == 1 else ())
            case _Stage.MAIN:
                run = Run(Purpose.MAIN, plan.main_commit, ())
                gate = _gate(plan, history, run, confirm=True)
                if isinstance(gate, Run):
                    return replace(plan, action=gate)
                if not isinstance(gate, _Observation):
                    return replace(plan, hold=Hold.HELD)
                if not gate.gate.green:
                    return replace(plan, hold=Hold.MAIN_RED)
                if plan.candidates and plan.parts:
                    # A row that failed alone before a main move is checked on the new main first.
                    plan = replace(plan, stage=_Stage.CONFIRM_MAIN, remaining=plan.candidates)
                    continue
                plan = replace(plan, stage=_Stage.BISECT)
            case _Stage.BISECT:
                if not plan.parts:
                    plan = _restart_round(plan)
                    continue
                part, *rest = plan.parts
                rows = tuple(row for row in part if row in pending)
                if not rows:
                    plan = replace(plan, parts=tuple(rest))
                    continue
                run = _run(plan, Purpose.BISECT, rows)
                gate = _gate(plan, history, run)
                if isinstance(gate, Run):
                    return replace(plan, action=gate)
                if isinstance(gate, _Observation) and gate.gate.green and history.executed(gate):
                    return _offer(plan, run, gate)
                if len(rows) > 1:
                    plan = replace(plan, parts=(*_split(rows), *rest))
                else:
                    plan = replace(plan, parts=tuple(rest), candidates=_with(plan.candidates, rows))
            case _Stage.CONFIRM_TIP:
                if not plan.remaining:
                    candidates = plan.candidates
                    # Each subset of a chain has the same rows as its last candidate.
                    if all(parent in plan.contains[child] for parent, child in zip(candidates, candidates[1:])):
                        plan = replace(plan, stage=_Stage.CONFIRM_MAIN, remaining=candidates)
                        continue
                    plan = replace(plan, stage=_Stage.SUBSET,
                                   search=replace(plan.search, candidates=candidates, size=len(candidates), next_index=0))
                    continue
                row, *rest = plan.remaining
                run = _run(plan, Purpose.CONFIRM_TIP, (row,))
                gate = _gate(plan, history, run, confirm=True)
                if isinstance(gate, Run):
                    return replace(plan, action=gate)
                if isinstance(gate, _Observation) and gate.gate.green and history.executed(gate):
                    return _offer(plan, run, gate)
                plan = replace(plan, remaining=tuple(rest))
                if isinstance(gate, _Observation) and _red_alone_before(plan, history, row, gate):
                    # On pinned main this run is the row's confirm-main run. The same stable failure alone on an
                    # earlier pinned main returns the row now, so a main that moves each round cannot keep it.
                    decision = _decision(plan, history, row, run, gate.gate, gate.gate)
                    if decision.outcome is Outcome.SENT_BACK:
                        plan = _record_decision(replace(plan, candidates=tuple(
                            candidate for candidate in plan.candidates if candidate != row)), decision)
            case _Stage.SUBSET:
                if plan.search.size < 2:
                    plan = replace(plan, stage=_Stage.CONFIRM_MAIN, remaining=plan.candidates)
                    continue
                if plan.subset_candidates_checked >= SUBSET_CANDIDATE_LIMIT:
                    return replace(plan, hold=Hold.SEARCH_LIMIT)
                plan = replace(plan, subset_candidates_checked=plan.subset_candidates_checked + 1)
                run = _run(plan, Purpose.SUBSET, _subset(plan.search))
                previous = history.complete.get((run.base_commit, run.rows, plan.scope))
                retry_full_set = (plan.search.size == len(plan.search.candidates) and previous is not None
                                  and previous.run.purpose is not Purpose.SUBSET)
                gate = _gate(plan, history, run, confirm=retry_full_set)
                if isinstance(gate, Run):
                    if plan.search.runs_used >= plan.search_stop:
                        return replace(plan, hold=Hold.SEARCH_LIMIT)
                    return replace(plan, action=gate)
                plan = replace(plan, search=_next_subset(plan.search))
                if isinstance(gate, _Observation) and gate.gate.green and history.executed(gate):
                    return _offer(plan, run, gate)
            case _Stage.CONFIRM_MAIN:
                if not plan.remaining:
                    plan = replace(plan, stage=_Stage.BISECT if plan.parts else _Stage.RECHECK,
                                   candidates=tuple(row for row in plan.candidates if row in pending))
                    continue
                row, *rest = plan.remaining
                if row not in pending:
                    plan = replace(plan, remaining=tuple(rest))
                    continue
                main_run = _run(plan, Purpose.CONFIRM_MAIN, (row,), on_main=True)
                isolated = _gate(plan, history, main_run, confirm=True)
                if isinstance(isolated, Run):
                    return replace(plan, action=isolated)
                tip_run = _run(plan, Purpose.CONFIRM_TIP, (row,))
                tip = _gate(plan, history, tip_run, confirm=True)
                if isinstance(tip, Run):
                    return replace(plan, action=tip)
                if isinstance(tip, _Observation) and tip.gate.green:
                    if history.executed(tip):
                        return _offer(plan, tip_run, tip)
                    return replace(plan, hold=Hold.UNSETTLED)
                decision = _decision(plan, history, row, main_run,
                                     isolated.gate if isinstance(isolated, _Observation) else isolated,
                                     tip.gate if isinstance(tip, _Observation) else tip)
                if decision.outcome is Outcome.PENDING:
                    return replace(plan, hold=Hold.UNSETTLED)
                plan = _record_decision(replace(plan, remaining=tuple(rest)), decision)
            case _Stage.RECHECK:
                return _recheck(plan, history)


def _events(plan: Plan, history: _History) -> tuple[EventResult, ...]:
    events: dict[tuple[str, CommandId, str], EventResult] = {}
    merged = {decision.row for decision in plan.decided if decision.outcome is Outcome.MERGED}
    returned = {decision.row: decision.evidence for decision in plan.decided if decision.outcome is Outcome.SENT_BACK}
    entries = {(entry.run_id, entry.command): entry for entry in plan.ledger}
    main = history.complete.get((plan.main_commit, (), plan.scope)) if plan.hold is Hold.MAIN_RED else None
    reused_main = main.gate if main is not None and not history.executed(main) else None
    for entry in plan.ledger:
        if not isinstance(entry.result, Failed):
            continue
        main_red = main is not None and (
            (entry.purpose is Purpose.MAIN and entry.base == plan.main_commit)
            or (reused_main is not None and entry.tree == reused_main.tree
                and isinstance(reused_main.results.get(entry.command), Failed))
        )
        rows = frozenset(entry.rows).union(*(plan.contains[row] for row in entry.rows))
        for name in sorted(entry.result.names):
            if history.intermittent(entry.tree, entry.command, name):
                state = EventState.INTERMITTENT
            elif not main_red and (any((entry.command, name) in returned.get(row, ()) for row in rows)
                                   or bool(rows) and rows <= merged and history.stable(entry.tree, entry.command, name)):
                state = EventState.EXPLAINED
            else:
                state = EventState.UNEXPLAINED
            events[entry.run_id, entry.command, name] = EventResult(entry, name, state, main_red)
    for observation in plan.gates:
        for command, name in sorted(observation.gate.retried):
            key = observation.run_id, command, name
            entry = entries.get((observation.run_id, command))
            if entry is None:
                entry = _entry(observation, command, 0, Failed(frozenset({name})))
            events[key] = EventResult(entry, name, EventState.INTERMITTENT, key in events and events[key].main_red)
    return tuple(events.values())


def _recheck(plan: Plan, history: _History) -> Plan:
    checked = {(observation.run.base_commit, observation.run.rows) for observation in plan.gates
               if observation.run.purpose is Purpose.RECHECK}
    skipped = frozenset(decision.row for decision in plan.decided
                        if decision.input_refusal or decision.outcome is Outcome.HELD_WITH_ANCESTOR)
    for event in _events(plan, history):
        entry = event.entry
        if (event.state is not EventState.UNEXPLAINED or history.stable(entry.tree, entry.command, event.name)
                or entry.main != plan.main_commit or (entry.base, entry.rows) in checked):
            continue
        run = Run(Purpose.RECHECK, entry.base, entry.rows)
        observation = history.gates.get((entry.base, entry.rows, plan.scope))
        if (skipped.intersection(run.rows) or observation is None or observation.gate.tree != entry.tree
                or not history.can_retry(observation.gate) or _key(plan, run) in history.conflicts):
            continue
        return replace(plan, action=run, recheck_tree=entry.tree)
    return plan


def results(plan: Plan) -> GroupResult:
    """Report every row and the events that need receipts."""
    decided = {decision.row: decision for decision in plan.decided}
    rows = tuple(decided.get(row, RowResult(row, Outcome.PENDING)) for row in plan.rows)
    events = _events(plan, _History(plan))
    if plan.hold in (Hold.HELD, Hold.SEARCH_LIMIT, Hold.MAIN_RED):
        pending = _pending(plan)
        events = tuple(event for event in events if event.state is not EventState.UNEXPLAINED
                       or event.main_red or not pending.intersection(event.entry.rows))
    unresolved = tuple(row.row for row in rows if row.outcome is Outcome.PENDING and plan.hold is Hold.SEARCH_LIMIT)
    return GroupResult(rows, events, unresolved)


class _CommandJSON(TypedDict):
    cwd: str
    args: list[str]


class _VerdictJSON(TypedDict):
    names: list[str]
    no_verdict: str | None


type _FailureJSON = tuple[_CommandJSON, str]


class _RunJSON(TypedDict):
    purpose: str
    base_commit: str
    rows: list[str]


class _PublishJSON(TypedDict):
    rows: list[str]
    commit: str


class _ConflictJSON(TypedDict):
    base_commit: str
    row_commits: list[str]
    row: str
    alone: NotRequired[bool]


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
    result: _VerdictJSON


class _GateJSON(TypedDict):
    run_id: str
    run: _RunJSON
    main: str
    scope: list[str]
    commit: str
    tree: str
    selected: list[_CommandJSON]
    results: list[_VerdictJSON]
    retried: list[_FailureJSON]
    no_verdict: str | None
    recheck_tree: str | None


class _RowJSON(TypedDict):
    row: str
    outcome: str
    failures: list[str]
    with_rows: list[str]
    conflict: _ConflictJSON | None
    evidence: list[_FailureJSON]
    input_refusal: NotRequired[bool]


class _SearchJSON(TypedDict):
    candidates: list[str]
    size: int
    next_index: int
    runs_used: int


class PlanJSON(TypedDict):
    rows: list[str]
    contains: dict[str, list[str]]
    row_commits: dict[str, str]
    main_commit: str
    base_commit: str
    scope: list[str]
    subset_run_limit: int
    group_id: str
    ledger: list[_LedgerJSON]
    conflicts: list[_ConflictJSON]
    search: _SearchJSON
    hold: str | None
    stage: str
    parts: list[list[str]]
    candidates: list[str]
    remaining: list[str]
    decided: list[_RowJSON]
    gates: list[_GateJSON]
    pinned_rows: list[str]
    search_stop: int
    run: _RunJSON | None
    publish: _PublishJSON | None
    recheck_tree: str | None
    subset_candidates_checked: NotRequired[int]


def _command_json(command: CommandId) -> _CommandJSON:
    return {"cwd": command.cwd, "args": list(command.args)}


def _command(data: _CommandJSON) -> CommandId:
    return CommandId(data["cwd"], tuple(data["args"]))


def _verdict_json(result: CommandResult) -> _VerdictJSON:
    return {"names": sorted(result.names) if isinstance(result, Failed) else [],
            "no_verdict": result.reason if isinstance(result, NoVerdict) else None}


def _verdict(data: _VerdictJSON) -> CommandResult:
    if data["no_verdict"] is not None:
        return NoVerdict(data["no_verdict"])
    return Failed(frozenset(data["names"])) if data["names"] else PASSED


def _failure_json(failures: frozenset[Failure]) -> list[_FailureJSON]:
    return [(_command_json(command), name) for command, name in sorted(failures)]


def _failures(data: list[_FailureJSON]) -> frozenset[Failure]:
    return frozenset((_command(command), name) for command, name in data)


def _run_json(run: Run) -> _RunJSON:
    return {"purpose": run.purpose.value, "base_commit": run.base_commit, "rows": list(run.rows)}


def _read_run(data: _RunJSON) -> Run:
    return Run(Purpose(data["purpose"]), data["base_commit"], tuple(data["rows"]))


def _conflict_json(conflict: MergeConflict) -> _ConflictJSON:
    data: _ConflictJSON = {"base_commit": conflict.base_commit, "row_commits": list(conflict.row_commits),
                           "row": conflict.row}
    if conflict.alone:
        data["alone"] = True
    return data


def _conflict(data: _ConflictJSON) -> MergeConflict:
    return MergeConflict(data["base_commit"], tuple(data["row_commits"]), data["row"], data.get("alone", False))


def _ledger_json(entry: LedgerEntry) -> _LedgerJSON:
    return {"run_id": entry.run_id, "purpose": entry.purpose.value, "rows": list(entry.rows), "base": entry.base,
            "main": entry.main, "commit": entry.commit, "tree": entry.tree, "command": _command_json(entry.command),
            "attempt": entry.attempt, "result": _verdict_json(entry.result)}


def _ledger_entry(data: _LedgerJSON) -> LedgerEntry:
    verdict = _verdict(data["result"])
    if isinstance(verdict, NoVerdict):
        raise ValueError("A ledger entry must have a verdict.")
    return LedgerEntry(data["run_id"], Purpose(data["purpose"]), tuple(data["rows"]), data["base"], data["main"],
                       data["commit"], data["tree"], _command(data["command"]), data["attempt"], verdict)


def _observation_json(observation: _Observation) -> _GateJSON:
    gate = observation.gate
    return {"run_id": observation.run_id, "run": _run_json(observation.run), "main": observation.main,
            "scope": sorted(observation.scope), "commit": gate.commit, "tree": gate.tree,
            "selected": [_command_json(command) for command in gate.selected],
            "results": [_verdict_json(gate.results[command]) for command in gate.selected],
            "retried": _failure_json(gate.retried),
            "no_verdict": gate.no_verdict.reason if gate.no_verdict is not None else None,
            "recheck_tree": observation.recheck_tree}


def _observation(data: _GateJSON) -> _Observation:
    unavailable = data["no_verdict"]
    selected = tuple(_command(command) for command in data["selected"])
    results = dict(zip(selected, (_verdict(result) for result in data["results"]), strict=True))
    gate = GateResult(data["commit"], data["tree"], selected, results, _failures(data["retried"]),
                      NoVerdict(unavailable) if unavailable is not None else None)
    return _Observation(data["run_id"], _read_run(data["run"]), data["main"], frozenset(data["scope"]),
                        gate, data["recheck_tree"])


def _row_json(row: RowResult) -> _RowJSON:
    result: _RowJSON = {"row": row.row, "outcome": row.outcome.value, "failures": sorted(row.failures),
                        "with_rows": list(row.with_rows), "conflict": _conflict_json(row.conflict) if row.conflict else None,
                        "evidence": _failure_json(row.evidence)}
    if row.input_refusal:
        result["input_refusal"] = True
    return result


def _row(data: _RowJSON) -> RowResult:
    conflict = data["conflict"]
    return RowResult(data["row"], Outcome(data["outcome"]), frozenset(data["failures"]), tuple(data["with_rows"]),
                     _conflict(conflict) if conflict is not None else None, _failures(data["evidence"]),
                     input_refusal=data.get("input_refusal", False))


def to_json(plan: Plan) -> PlanJSON:
    """Save the planner as plain data for the group record."""
    action, search = next_action(plan), plan.search
    return {
        "rows": list(plan.rows), "contains": {row: sorted(ancestors) for row, ancestors in plan.contains.items()},
        "row_commits": dict(plan.row_commits), "main_commit": plan.main_commit, "base_commit": plan.base_commit,
        "scope": sorted(plan.scope), "subset_run_limit": plan.subset_run_limit, "group_id": plan.group_id,
        "ledger": [_ledger_json(entry) for entry in plan.ledger],
        "conflicts": [_conflict_json(conflict) for conflict in plan.conflicts],
        "search": {"candidates": list(search.candidates), "size": search.size, "next_index": search.next_index,
                   "runs_used": search.runs_used},
        "hold": plan.hold.value if plan.hold is not None else None, "stage": plan.stage.value,
        "parts": [list(rows) for rows in plan.parts], "candidates": list(plan.candidates),
        "remaining": list(plan.remaining), "decided": [_row_json(row) for row in plan.decided],
        "gates": [_observation_json(observation) for observation in plan.gates],
        "pinned_rows": sorted(plan.pinned_rows), "search_stop": plan.search_stop,
        "run": _run_json(action) if isinstance(action, Run) else None,
        "publish": {"rows": list(action.rows), "commit": action.commit} if isinstance(action, Publish) else None,
        "recheck_tree": plan.recheck_tree,
        "subset_candidates_checked": plan.subset_candidates_checked,
    }


def from_json(value: Mapping[str, object]) -> Plan:
    """Restore the next action and its evidence from a group record."""
    data = cast(PlanJSON, value)
    search, run, publish = data["search"], data["run"], data["publish"]
    action = (_read_run(run) if run is not None else
              Publish(tuple(publish["rows"]), publish["commit"]) if publish is not None else None)
    plan = Plan(
        tuple(data["rows"]), MappingProxyType({row: frozenset(ancestors) for row, ancestors in data["contains"].items()}),
        MappingProxyType(dict(data["row_commits"])), data["main_commit"], data["base_commit"], frozenset(data["scope"]),
        data["subset_run_limit"], data["group_id"], tuple(_ledger_entry(entry) for entry in data["ledger"]),
        tuple(_conflict(conflict) for conflict in data["conflicts"]),
        Search(tuple(search["candidates"]), search["size"], search["next_index"], search["runs_used"]),
        Hold(data["hold"]) if data["hold"] is not None else None, _Stage(data["stage"]),
        tuple(tuple(rows) for rows in data["parts"]), tuple(data["candidates"]), tuple(data["remaining"]),
        tuple(_row(row) for row in data["decided"]), tuple(_observation(gate) for gate in data["gates"]),
        frozenset(data["pinned_rows"]), data["search_stop"], action, data["recheck_tree"],
        data.get("subset_candidates_checked", 0),
    )
    if isinstance(action, Publish):
        history = _History(plan)
        evidence = history.complete.get((plan.base_commit, action.rows, plan.scope))
        if (evidence is None or evidence.gate.commit != action.commit or not evidence.gate.green
                or not history.executed(evidence)):
            return _advance(replace(plan, action=None))
    return plan
