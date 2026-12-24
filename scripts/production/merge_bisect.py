"""Plan the tests and publications of a merge group."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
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
    # A failure that failed again alone in the same run: stable at once (way B, List 2714).
    confirmed: frozenset[Failure] = frozenset()

    def __post_init__(self) -> None:
        if len(set(self.selected)) != len(self.selected) or set(self.selected) != set(self.results):
            raise ValueError("Each selected command must have one result.")
        if any(command not in self.selected for command, _ in (*self.retried, *self.confirmed)):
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


class _Stage(StrEnum):
    WHOLE = "whole"
    MAIN = "main"
    BISECT = "bisect"
    RECHECK = "recheck"
    # Saved records of the older search can hold these stages; the planner continues them as a bisect.
    CONFIRM_TIP = "confirm-tip"
    SUBSET = "subset"
    CONFIRM_MAIN = "confirm-main"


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
    # Rows whose red result is known without a run: the red part they were split from had a green first half.
    implied: tuple[str, ...] = ()
    # A joint run was red: the green parts publish one at a time on the moving tip.
    sequential: bool = False
    # The search level: one run for each part, all on one base (List 2714).
    level: tuple[Run, ...] = ()
    # The green parts of earlier levels that are not published. Each run of the level holds them.
    carry: tuple[tuple[str, ...], ...] = ()
    # The one run of the carried parts together. It runs beside the level.
    joint: Run | None = None
    # A red row alone and its run: the run starts again on the same tree before the row goes back.
    confirms: tuple[tuple[str, Run], ...] = ()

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
                parts=_split(ordered) if len(ordered) > 1 else (ordered,), search_stop=subset_run_limit,
                implied=_split(ordered)[1] if len(ordered) > 1 else ())
    if isinstance(result, GateResult) and result.green:
        return replace(_record_gate(plan, initial, result), action=Publish(ordered, result.commit))
    return _advance(_record(plan, initial, result))


def next_action(plan: Plan) -> Run | Publish | None:
    return plan.action


def searching(plan: Plan) -> bool:
    """Tell whether the plan runs its search runs at the same time (List 2714)."""
    return not plan.sequential and plan.stage in (_Stage.MAIN, _Stage.BISECT)


def search_runs(plan: Plan) -> tuple[Run, ...]:
    """Give each run of the search that can start now (List 2714).

    The main check runs beside the first level. The parts of one level run at the same time, and the next level
    starts when the last part of the level ends. The joint run of the carried green parts and the second run of
    each red row alone run beside the level. Nothing starts while a publication waits.
    """
    action = next_action(plan)
    if not isinstance(action, Run):
        return ()
    if not searching(plan):
        return (action,)
    return _search_starts(plan, _History(plan)) or (action,)


def search_wants(plan: Plan, run: Run) -> bool:
    """Tell whether the search still needs the result of a live run (List 2714)."""
    if searching(plan) and isinstance(next_action(plan), Publish):
        return run in _search_starts(plan, _History(plan))
    return run in search_runs(plan)


def _search_starts(plan: Plan, history: _History) -> tuple[Run, ...]:
    """The runs of the search with no result: main, then the parts, then the joint run, then the second runs."""
    runs: list[Run] = []
    if plan.stage is _Stage.MAIN:
        main = Run(Purpose.MAIN, plan.main_commit, ())
        if _gate(plan, history, main, confirm=True) == main:
            runs.append(main)
    pending = _pending(plan)
    level = [run for part, run in zip(plan.parts, plan.level, strict=True) if pending.intersection(part)
             ] if len(plan.level) == len(plan.parts) else []
    joint = [plan.joint] if plan.joint is not None and _carried(plan) else []
    for run in (*level, *joint):
        if run not in runs and _gate(plan, history, run) == run:
            runs.append(run)
    for row, run in plan.confirms:
        if row in pending and run not in runs and _gate(plan, history, run, confirm=True) == run:
            runs.append(run)
    return tuple(runs)


def observe_search(plan: Plan, run: Run, result: GateResult | MergeConflict) -> Plan:
    """Record the result of one run of the search, then plan again at once (List 2714).

    A result for a run the search no longer needs is dropped: its rows were decided while it ran.
    """
    if not search_wants(plan, run):
        return plan
    if isinstance(result, GateResult) and result.commit and result.tree and any(
            command_attempts(plan, result.tree, command) >= 2 for command in result.selected):
        raise ValueError("The run used a third attempt of a command on one tree.")
    return _finish_run(_record(replace(plan, action=run), run, result))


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
        return replace(plan, stage=_Stage.WHOLE, parts=(), candidates=(), remaining=(), implied=(),
                       search=Search(runs_used=plan.search.runs_used), sequential=False, level=(), carry=(),
                       joint=None, confirms=())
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
    return _finish_run(_record(plan, run, gate, reused=True))


def observe(plan: Plan, action: Run | GateToRun, result: GateResult | MergeConflict) -> Plan:
    """Record a gate result or a failure during preparation."""
    run = action.run if isinstance(action, GateToRun) else action
    if run != next_action(plan):
        raise ValueError("The result does not match the next run.")
    gate = result if isinstance(result, GateResult) else None
    if isinstance(action, GateToRun):
        if gate is None or (gate.commit, gate.tree) != (action.commit, action.tree):
            raise ValueError("The result must match the authorized gate.")
        # A failed group can stop early. Keep only the commands that ran, in authorized order.
        if gate.selected != action.selected and not (
            any(isinstance(result, Failed) for result in gate.results.values())
            and gate.selected == tuple(command for command in action.selected if command in gate.results)
        ):
            raise ValueError("The result must match the authorized gate.")
    elif gate is not None and gate.commit and gate.tree:
        checked = prepare_gate(plan, run, gate.commit, gate.tree, gate.selected)
        if isinstance(checked, Plan):
            return checked
    return _finish_run(_record(plan, run, result))


def _finish_run(plan: Plan) -> Plan:
    return _advance(replace(plan, action=None, recheck_tree=None))


def _rejoin(plan: Plan) -> Plan:
    """Test every pending row again as one part on the current tip."""
    pending = _pending(plan)
    rows = tuple(row for row in plan.rows if row in pending)
    return replace(plan, stage=_Stage.BISECT, parts=(rows,) if rows else (), candidates=(), remaining=(),
                   implied=(), search=Search(runs_used=plan.search.runs_used), sequential=False, level=(), carry=(),
                   joint=None, confirms=())


def published(plan: Plan, publish: Publish, tip: str) -> Plan:
    """Complete every row of the published part and use its actual tip."""
    if publish != next_action(plan):
        raise ValueError("The publication does not match the next action.")
    updated = replace(plan, base_commit=tip, action=None,
                      decided=(*plan.decided, *(RowResult(row, Outcome.MERGED) for row in publish.rows)))
    if plan.stage in (_Stage.MAIN, _Stage.WHOLE):
        return _advance(replace(updated, stage=_Stage.RECHECK))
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
    When no run was red and the rows were green together, or wait for their whole run, they run whole on the new
    base. They split only after a red run (List 5961).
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
    # A plan that held with only green gates found no gate for its scope: the rows run whole, or their gate counts.
    whole = (plan.stage is _Stage.WHOLE or plan.hold is Hold.HELD
             or isinstance(plan.action, Publish) and _pending(plan) <= set(plan.action.rows))
    if whole and all(observation.gate.green for observation in plan.gates):
        return _advance(replace(plan, main_commit=main_commit, base_commit=base, scope=scope, hold=None,
                                pinned_rows=pinned_rows, stage=_Stage.WHOLE, parts=(), candidates=(), implied=(),
                                remaining=(), search=Search(runs_used=plan.search.runs_used),
                                action=None, recheck_tree=None, sequential=False, level=(), carry=(), joint=None,
                                confirms=()))
    moved = (base, main_commit) != (plan.base_commit, plan.main_commit)
    if moved:
        # The split parts stay, so a main that moves often cannot hold a row in the group for ever (group 7, Dec 11).
        # A red that was implied on the old tip is not known on the new one.
        # A row that waits for its publication runs again as its own part.
        parts = _all_parts(plan)
        if unplaced := tuple(row for row in pending if not any(row in part for part in parts)):
            parts = tuple(sorted((*parts, unplaced), key=lambda rows: plan.rows.index(rows[0])))
        implied = ()
    else:
        parts, implied = (_all_parts(plan) if plan.level or plan.carry or plan.confirms else plan.parts), plan.implied
    return _advance(replace(plan, main_commit=main_commit, base_commit=base, scope=scope, hold=None,
                            pinned_rows=pinned_rows, stage=_Stage.MAIN, parts=parts, candidates=(), implied=implied,
                            remaining=(), search=Search(runs_used=plan.search.runs_used),
                            action=None, recheck_tree=None, sequential=False, level=(), carry=(), joint=None,
                            confirms=()))



def tested_whole(plan: Plan, run: Run) -> tuple[str, str] | None:
    """The base and the tested tip of the last whole test of the rows of run, when it was green on another base."""
    if plan.stage is not _Stage.WHOLE:
        return None
    last = next((observation for observation in reversed(plan.gates)
                 if observation.run.rows == run.rows and observation.gate.selected), None)
    if last is None or not last.gate.green or last.run.base_commit == run.base_commit:
        return None
    return last.run.base_commit, last.gate.commit


def resume_search(plan: Plan, base_commit: str, main_commit: str) -> Plan:
    """Give a paused search another set of candidates and runs."""
    if plan.hold is not Hold.SEARCH_LIMIT:
        raise ValueError("The search has no limit hold.")
    updated = replace(plan, search_stop=plan.search.runs_used + plan.subset_run_limit,
                      subset_candidates_checked=0)
    if main_commit != plan.main_commit:
        pinned = frozenset(decision.row for decision in plan.decided if decision.outcome is Outcome.MERGED)
        return _advance(replace(updated, main_commit=main_commit, base_commit=base_commit, pinned_rows=pinned,
                                hold=None, stage=_Stage.MAIN, parts=(), sequential=False, level=(), carry=(),
                                joint=None, confirms=()))
    if base_commit != plan.base_commit:
        return _advance(_rejoin(replace(updated, base_commit=base_commit, hold=None)))
    return _advance(replace(updated, hold=None))


@final
class _History:
    def __init__(self, plan: Plan) -> None:
        self.counts: dict[tuple[str, CommandId], int] = {}
        self.commands: dict[tuple[str, CommandId], list[LedgerEntry]] = {}
        self.gates: dict[tuple[str, tuple[str, ...], frozenset[str]], _Observation] = {}
        self.complete: dict[tuple[str, tuple[str, ...], frozenset[str]], _Observation] = {}
        self.green: dict[tuple[str, tuple[str, ...]], list[_Observation]] = {}
        self.by_selection: dict[tuple[str, frozenset[CommandId]], GateResult] = {}
        self.executed_runs = frozenset(entry.run_id for entry in plan.ledger)
        self.conflicts = {(conflict.base_commit, conflict.row_commits): conflict for conflict in plan.conflicts}
        self.retried: set[tuple[str, CommandId, str]] = set()
        self.confirmed: set[tuple[str, CommandId, str]] = set()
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
                    if gate.green:
                        self.green.setdefault((run.base_commit, run.rows), []).append(observation)
            self.retried.update((gate.tree, command, name) for command, name in gate.retried)
            if observation.run_id not in unusable:
                self.confirmed.update((gate.tree, command, name) for command, name in gate.confirmed)
        for entry in plan.ledger:
            key = entry.tree, entry.command
            self.counts[key] = self.counts.get(key, 0) + 1
            if entry.run_id not in unusable:
                self.commands.setdefault(key, []).append(entry)

    def verdict(self, base: str, rows: tuple[str, ...], scope: frozenset[str]) -> _Observation | None:
        """The complete gate of the scope, else the last executed green gate whose scope holds the whole scope."""
        return self.complete.get((base, rows, scope)) or next(
            (observation for observation in reversed(self.green.get((base, rows), [])) if observation.scope >= scope), None)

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
        """Tell if a failure failed two times: in two runs, or again alone in one run (way B, List 2714)."""
        failures = sum(isinstance(entry.result, Failed) and name in entry.result.names
                       for entry in self.commands.get((tree, command), ()))
        return not self.intermittent(tree, command, name) and (
            failures == 2 or failures == 1 and (tree, command, name) in self.confirmed)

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
    """Reuse the gate of the same ordered rows and base for the selected scope.

    A group whose first gate has no verdict waits for that gate. A gate of another scope does not stop a new run.
    """
    if _closed_rows(plan).intersection(run.rows):
        return None
    if (conflict := history.conflicts.get(_key(plan, run))) is not None:
        return conflict
    group_gate = (len(plan.rows) > 1 and bool(plan.gates)
                  and Run(Purpose.BISECT, run.base_commit, run.rows) == plan.gates[0].run)
    if observation := history.verdict(run.base_commit, run.rows, plan.scope):
        gate = observation.gate
        if gate.green or group_gate or not confirm or not history.can_retry(gate):
            return observation
    latest = history.gates.get((run.base_commit, run.rows, plan.scope))
    if latest is not None and (group_gate and not plan.gates[0].gate.complete
                               or not history.can_retry(latest.gate)):
        return None
    return run


def _offer(plan: Plan, run: Run, observation: _Observation) -> Plan:
    if (run.base_commit != plan.base_commit or not observation.gate.green
            or (observation.gate.selected and not any(entry.run_id == observation.run_id for entry in plan.ledger))
            or not frozenset(run.rows) <= _pending(plan)):
        raise ValueError("Publication requires a green gate of pending rows on the current tip.")
    return replace(plan, action=Publish(run.rows, observation.gate.commit))


def _stable(history: _History, gate: GateResult) -> frozenset[Failure]:
    return frozenset((command, name) for command in gate.selected
                     for entry in history.commands.get((gate.tree, command), ())
                     if isinstance(entry.result, Failed)
                     for name in entry.result.names if history.stable(gate.tree, command, name))


def _row_decision(plan: Plan, history: _History, row: str, run: Run,
                  gate: _Observation | MergeConflict | None) -> RowResult | None:
    """Send back a row whose run failed twice on the same tree with a test that passes on main."""
    merged = tuple(other for other in plan.rows if any(
        decision.row == other and decision.outcome is Outcome.MERGED for decision in plan.decided))
    if isinstance(gate, MergeConflict) and gate.row == row:
        return RowResult(row, Outcome.NEEDS_REBASE, with_rows=merged, conflict=gate)
    # A run that also holds a pending row cannot name this row. A published row in the run is on the tip now.
    if not isinstance(gate, _Observation) or row not in run.rows or any(
            other != row and other not in merged for other in run.rows):
        return None
    main = history.verdict(plan.main_commit, (), plan.scope)
    main_trees = {obs.gate.tree for obs in plan.gates
                  if obs.run.base_commit == plan.main_commit and not obs.run.rows}
    evidence = frozenset((command, name) for command, name in _stable(history, gate.gate)
                         if (main is not None and main.gate.green)
                         or any(history.passed(tree, command) for tree in main_trees))
    if not evidence:
        return None
    return RowResult(row, Outcome.SENT_BACK, frozenset(name for _, name in evidence), evidence=evidence)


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
                   action=None, recheck_tree=None, sequential=False, level=(), carry=(), joint=None, confirms=())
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
                plan = replace(plan, stage=_Stage.MAIN, parts=_split(rows) if len(rows) > 1 else (rows,),
                               implied=_split(rows)[1] if len(rows) > 1 else ())
            case _Stage.MAIN | _Stage.BISECT if not plan.sequential:
                plan = _advance_search(plan, history)
                if plan.action is not None or plan.hold is not None:
                    return plan
            case _Stage.MAIN:
                run = Run(Purpose.MAIN, plan.main_commit, ())
                gate = _gate(plan, history, run, confirm=True)
                if isinstance(gate, Run):
                    return replace(plan, action=gate)
                if not isinstance(gate, _Observation):
                    return replace(plan, hold=Hold.HELD)
                if not gate.gate.green:
                    return replace(plan, hold=Hold.MAIN_RED)
                plan = replace(plan, stage=_Stage.BISECT)
            case _Stage.BISECT:
                if not plan.parts:
                    if not pending:
                        plan = replace(plan, stage=_Stage.RECHECK)
                        continue
                    plan = _rejoin(plan)
                red_row = _red_row(plan, history, pending)
                if isinstance(red_row, Plan):
                    if red_row.action is not None or red_row.hold is not None:
                        return red_row
                    plan = red_row
                    continue
                if (early := _green_part(plan, history, pending)) is not None:
                    return early
                part, *rest = plan.parts
                rows = tuple(row for row in part if row in pending)
                if not rows:
                    plan = replace(plan, parts=tuple(rest))
                    continue
                if len(rows) > 1 and rows == plan.implied:
                    # The red part held these rows on top of the first half that just merged: the tree is the same.
                    first, second = _split(rows)
                    plan = replace(plan, parts=(first, second, *rest), implied=second)
                    continue
                run = _run(plan, Purpose.BISECT, rows)
                # A row alone runs a second time on the same tree before it goes back.
                gate = _gate(plan, history, run, confirm=len(rows) == 1)
                if isinstance(gate, Run):
                    return replace(plan, action=gate)
                if isinstance(gate, _Observation) and gate.gate.green and history.executed(gate):
                    return _offer(plan, run, gate)
                if len(rows) > 1:
                    first, second = _split(rows)
                    plan = replace(plan, parts=(first, second, *rest), implied=second)
                    continue
                decision = _row_decision(plan, history, next(iter(rows)), run, gate)
                if decision is None:
                    return replace(plan, hold=Hold.UNSETTLED)
                # The other pending rows run again as one part, so each green part merges in one run.
                plan = _rejoin(_record_decision(plan, decision))
            case _Stage.CONFIRM_TIP | _Stage.SUBSET | _Stage.CONFIRM_MAIN:
                plan = _rejoin(plan)
            case _Stage.RECHECK:
                return _recheck(plan, history)


def _advance_search(plan: Plan, history: _History) -> Plan:
    """Plan the search one level at a time (List 2714).

    The main check runs beside the first level. Each part of a level runs on the same base, and the level ends when
    its last part ends. At the end of a level:

    1. The carried green parts publish after their joint run is green.
    2. One green part that ran on the present tip publishes at once.
    3. A red part splits, and its halves make the next level.
    4. A red row alone runs again on the same tree beside the next level. Two failures send it back.
    5. Two or more green parts are carried: their joint run runs beside the next level, and each run of the next
       level holds them.

    A red joint run ends the search: the parts publish one at a time, each on the tip before it.
    """
    main_open = False
    if plan.stage is _Stage.MAIN:
        main = Run(Purpose.MAIN, plan.main_commit, ())
        gate = _gate(plan, history, main, confirm=True)
        if isinstance(gate, Run):
            main_open = True
        elif not isinstance(gate, _Observation):
            return replace(plan, hold=Hold.HELD)
        elif not gate.gate.green:
            return replace(plan, hold=Hold.MAIN_RED)
        else:
            plan = replace(plan, stage=_Stage.BISECT)
    while True:
        if len(plan.level) != len(plan.parts) or _unplaced(plan):
            plan = _level(plan, (*plan.parts, *((_unplaced(plan),) if _unplaced(plan) else ())), plan.carry)
        plan = _decide_confirms(plan, history)
        if plan.hold is not None:
            return plan
        carried = _carried(plan)
        joint = None
        if carried:
            assert plan.joint is not None
            joint = _gate(plan, history, plan.joint)
            if joint is None:
                return replace(plan, hold=Hold.HELD)
            if not isinstance(joint, Run) and not _green(history, joint):
                # The carried parts fail together.
                return _one_at_a_time(plan)
        results: list[tuple[tuple[str, ...], Run, _Observation | MergeConflict]] = []
        level_open = main_open or isinstance(joint, Run)
        for part, run in zip(plan.parts, plan.level, strict=True):
            rows = tuple(row for row in part if row in _pending(plan))
            if not rows:
                continue
            gate = _gate(plan, history, run)
            if gate is None:
                return replace(plan, hold=Hold.HELD)
            if isinstance(gate, Run):
                level_open = True
                continue
            results.append((rows, run, gate))
        if level_open:
            return _search_action(plan, history)
        if carried:
            assert plan.joint is not None and isinstance(joint, _Observation)
            return _offer(plan, plan.joint, joint)
        ended = _end_level(plan, history, results)
        if ended.action is not None or ended.hold is not None or ended.sequential:
            return ended
        if not _pending(ended):
            return replace(ended, stage=_Stage.RECHECK, parts=(), level=(), carry=(), joint=None, confirms=())
        if ended == plan:
            # Only second runs are left.
            return _search_action(plan, history)
        plan = ended


def _search_action(plan: Plan, history: _History) -> Plan:
    runs = _search_starts(plan, history)
    if not runs:
        # Each caller has a run with no result, so this does not occur. If it does, the group holds by name and
        # its rows go back to be sent again; other merge groups continue (List 2714).
        return replace(plan, hold=Hold.UNSETTLED)
    return replace(plan, action=runs[0])


def _green(history: _History, gate: _Observation | MergeConflict | Run | None) -> bool:
    return isinstance(gate, _Observation) and gate.gate.green and history.executed(gate)


def _carried(plan: Plan) -> tuple[str, ...]:
    """The rows of the carried parts that are not published."""
    rows = frozenset(row for part in plan.carry for row in part).intersection(_pending(plan))
    return tuple(row for row in plan.rows if row in rows)


def _unplaced(plan: Plan) -> tuple[str, ...]:
    """The pending rows in no part, no carried part and no second run."""
    placed = frozenset(row for part in (*plan.parts, *plan.carry) for row in part).union(
        row for row, _ in plan.confirms)
    return tuple(row for row in plan.rows if row in _pending(plan) and row not in placed)


def _level(plan: Plan, parts: tuple[tuple[str, ...], ...], carry: tuple[tuple[str, ...], ...]) -> Plan:
    """Start a level on the present tip: each run holds its part and the carried parts."""
    parts = tuple(part for part in parts if part)
    carry = tuple(part for part in carry if part)
    carried = frozenset(row for part in carry for row in part)
    level = tuple(Run(Purpose.BISECT, plan.base_commit, tuple(
        row for row in plan.rows if row in carried or row in _run(plan, Purpose.BISECT, part).rows)) for part in parts)
    joint = _run(plan, Purpose.BISECT, tuple(row for row in plan.rows if row in carried)) if carry else None
    return replace(plan, parts=parts, level=level, carry=carry, joint=joint)


def _end_level(plan: Plan, history: _History,
               results: list[tuple[tuple[str, ...], Run, _Observation | MergeConflict]]) -> Plan:
    """Split the red parts, carry the green parts and start the next level. The carried parts are published."""
    greens: list[tuple[str, ...]] = []
    parts: list[tuple[str, ...]] = []
    confirms = list(plan.confirms)
    decided = plan
    for rows, run, gate in results:
        first = rows[0]
        if _green(history, gate):
            greens.append(rows)
        elif isinstance(gate, _Observation) and gate.gate.green:
            # A green that a reused result gave cannot publish: the parts publish one at a time.
            # Keep the decisions of this loop (List 2714).
            return _one_at_a_time(decided)
        elif len(rows) > 1:
            parts.extend(_split(rows))
        elif isinstance(gate, MergeConflict) and gate.row == first:
            decision = _row_decision(decided, history, first, run, gate)
            assert decision is not None
            decided = _record_decision(decided, decision)
        elif _other_pending(plan, first, run):
            # The run also holds a pending row of another part: the row runs again on the next level.
            parts.append(rows)
        elif (decision := _row_decision(decided, history, first, run, gate)) is not None:
            # Way B (List 2714): a failure that failed again alone in the run sends the row back at once.
            decided = _record_decision(decided, decision)
        else:
            confirms.append((first, run))
    for row, run in plan.confirms:
        if row in _pending(plan) and _green(history, _gate(plan, history, run, confirm=True)):
            # The second run passed: the row is a green part of this level.
            greens.append((row,))
            confirms.remove((row, run))
    if greens:
        joint = _run(decided, Purpose.BISECT, tuple(row for row in decided.rows if any(row in part for part in greens)))
        if _green(history, gate := _gate(decided, history, joint)):
            # One green part that ran on the present tip publishes at once. The next level starts on the new tip.
            assert isinstance(gate, _Observation)
            return _offer(replace(decided, parts=tuple(parts), level=(), carry=(), joint=None,
                                  confirms=tuple(confirms)), joint, gate)
    return _level(replace(decided, confirms=tuple(confirms)), tuple(parts), tuple(greens))


def _other_pending(plan: Plan, row: str, run: Run) -> bool:
    pending = _pending(plan)
    return any(other != row and other in pending for other in run.rows)


def _decide_confirms(plan: Plan, history: _History) -> Plan:
    """Send back each red row alone whose second run on the same tree failed again."""
    for row, run in plan.confirms:
        if row not in _pending(plan) or _other_pending(plan, row, run):
            continue
        gate = _gate(plan, history, run, confirm=True)
        if gate is None:
            return replace(plan, hold=Hold.HELD)
        if isinstance(gate, Run) or _green(history, gate):
            continue
        decision = _row_decision(plan, history, row, run, gate)
        if decision is None:
            return replace(plan, hold=Hold.UNSETTLED)
        plan = _record_decision(plan, decision)
    return replace(plan, confirms=tuple((row, run) for row, run in plan.confirms if row in _pending(plan)))


def _one_at_a_time(plan: Plan) -> Plan:
    """End the level search: every pending row runs again in its part, one part at a time on the moving tip."""
    return replace(plan, parts=_all_parts(plan), level=(), carry=(), joint=None, confirms=(), implied=(),
                   sequential=True, action=None)


def _all_parts(plan: Plan) -> tuple[tuple[str, ...], ...]:
    """The carried parts, the level parts and each row of a second run, in row order, with pending rows only."""
    pending = _pending(plan)
    parts = (*plan.carry, *plan.parts, *((row,) for row, _ in plan.confirms))
    kept = [rows for rows in (tuple(row for row in part if row in pending) for part in parts) if rows]
    return tuple(sorted(kept, key=lambda rows: plan.rows.index(rows[0])))


def _red_row(plan: Plan, history: _History, pending: frozenset[str]) -> Plan | None:
    """Decide a later part of one row that was red on the current tip, before a publication moves the tip.

    Only a search run gives a later part a gate on the current tip. The row runs its second time on the same tree.
    """
    for part in plan.parts[1:]:
        rows = tuple(row for row in part if row in pending)
        run = _run(plan, Purpose.BISECT, rows)
        if len(rows) != 1 or run.rows != rows:
            continue
        observation = history.verdict(run.base_commit, run.rows, plan.scope)
        if observation is None or observation.gate.green or not history.executed(observation):
            continue
        gate = _gate(plan, history, run, confirm=True)
        if isinstance(gate, Run):
            return replace(plan, action=gate)
        decision = _row_decision(plan, history, rows[0], run, gate)
        if decision is None:
            return replace(plan, hold=Hold.UNSETTLED)
        return replace(_record_decision(plan, decision), parts=tuple(other for other in plan.parts if other != part))
    return None


def _green_part(plan: Plan, history: _History, pending: frozenset[str]) -> Plan | None:
    """Offer the first part with an executed green gate on the current tip.

    Only a search run gives a part other than the next one a gate on the current tip. The publication moves the tip,
    so each other part that was red on this tip splits at once, and its halves run on the new tip without a second
    run of the whole part. A later publication also ends the implied red of the first part's second half.
    A red row alone is decided first.
    """
    for index, part in enumerate(plan.parts):
        rows = tuple(row for row in part if row in pending)
        if not rows:
            continue
        run = _run(plan, Purpose.BISECT, rows)
        observation = history.verdict(run.base_commit, run.rows, plan.scope)
        if observation is None or not observation.gate.green or not history.executed(observation):
            continue
        head = tuple(row for row in plan.parts[0] if row in pending)
        if index and len(head) == 1 and _run(plan, Purpose.BISECT, head).rows == head and history.verdict(
                plan.base_commit, head, plan.scope) is not None:
            # A red row alone is decided on this tip first, so its two runs see the same tree.
            return None
        parts: list[tuple[str, ...]] = []
        for other in plan.parts:
            other_rows = tuple(row for row in other if row in pending)
            other_run = _run(plan, Purpose.BISECT, other_rows)
            other_gate = history.verdict(plan.base_commit, other_rows, plan.scope)
            if (other is not part and len(other_rows) > 1 and other_run.rows == other_rows and other_gate is not None
                    and not other_gate.gate.green and history.executed(other_gate)):
                parts.extend(_split(other_rows))
            else:
                parts.append(other)
        return _offer(replace(plan, parts=tuple(parts), implied=() if index else plan.implied), run, observation)
    return None


def _events(plan: Plan, history: _History) -> tuple[EventResult, ...]:
    events: dict[tuple[str, CommandId, str], EventResult] = {}
    merged = {decision.row for decision in plan.decided if decision.outcome is Outcome.MERGED}
    returned = {decision.row: decision.evidence for decision in plan.decided if decision.outcome is Outcome.SENT_BACK}
    entries = {(entry.run_id, entry.command): entry for entry in plan.ledger}
    main = history.verdict(plan.main_commit, (), plan.scope) if plan.hold is Hold.MAIN_RED else None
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
    confirmed: NotRequired[list[_FailureJSON]]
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


class _ConfirmJSON(TypedDict):
    row: str
    run: _RunJSON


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
    implied: NotRequired[list[str]]
    sequential: NotRequired[bool]
    level: NotRequired[list[_RunJSON]]
    carry: NotRequired[list[list[str]]]
    joint: NotRequired[_RunJSON | None]
    confirms: NotRequired[list[_ConfirmJSON]]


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
            "retried": _failure_json(gate.retried), "confirmed": _failure_json(gate.confirmed),
            "no_verdict": gate.no_verdict.reason if gate.no_verdict is not None else None,
            "recheck_tree": observation.recheck_tree}


def _observation(data: _GateJSON) -> _Observation:
    unavailable = data["no_verdict"]
    selected = tuple(_command(command) for command in data["selected"])
    results = dict(zip(selected, (_verdict(result) for result in data["results"]), strict=True))
    gate = GateResult(data["commit"], data["tree"], selected, results, _failures(data["retried"]),
                      NoVerdict(unavailable) if unavailable is not None else None,
                      _failures(data.get("confirmed", [])))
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
        "subset_candidates_checked": plan.subset_candidates_checked, "implied": list(plan.implied),
        "sequential": plan.sequential, "level": [_run_json(run) for run in plan.level],
        "carry": [list(rows) for rows in plan.carry],
        "joint": _run_json(plan.joint) if plan.joint is not None else None,
        "confirms": [{"row": row, "run": _run_json(run)} for row, run in plan.confirms],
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
        data.get("subset_candidates_checked", 0), tuple(data.get("implied", [])), data.get("sequential", False),
        tuple(_read_run(run) for run in data.get("level", [])), tuple(tuple(rows) for rows in data.get("carry", [])),
        _read_run(joint) if (joint := data.get("joint")) is not None else None,
        tuple((confirm["row"], _read_run(confirm["run"])) for confirm in data.get("confirms", [])),
    )
    if isinstance(action, Publish):
        history = _History(plan)
        evidence = history.verdict(plan.base_commit, action.rows, plan.scope)
        if (evidence is None or evidence.gate.commit != action.commit or not evidence.gate.green
                or not history.executed(evidence)):
            return _advance(replace(plan, action=None))
    return plan
