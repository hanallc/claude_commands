#!/usr/bin/env python3
"""Report context measurements and save named results without changing the inputs."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections import defaultdict
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import socket
import shlex
import subprocess
import sqlite3
import statistics
import sys
import tempfile
from typing import Literal, cast


from scripts.accounts.role_map import ROLE_MAP_HOST
from scripts.lib import conf
from scripts.lib.user_zone import user_zone
from scripts.usage import collect, weights
from scripts.usage.agents_log import Assignment, assignments, role_at, state_dir
from scripts.usage.context_economy_read import (
    CompactionEvent, Request, Session, SettingsSet, Start,
    SettingsUnknown, ReportSettingsTimeline, configured_checkout, label, read_claude, role_of,
    read_codex, settings_for, settings_timeline, timeline_start,
)


QUANTITIES = (
    "fresh_start", "after_compaction", "at_compaction", "context_per_request",
    "cost_per_request", "requests_per_cycle", "compactions_per_active_hour", "precomputed_share",
)


@dataclass(frozen=True)
class QuantitySummary:
    """The sample count distinguishes an empty quantity from a measured zero."""

    n: int
    median: float
    mean: float
    p25: float
    p75: float


@dataclass(frozen=True)
class SettingsValueMatch:
    key: str
    value: object


@dataclass(frozen=True)
class GroupResult:
    machine: str
    family: Literal["claude", "codex"]
    settings_label: str
    settings_values: dict[str, object]
    settings_commit: str
    week: str
    role: str
    model: str
    requests: int
    cli_versions: tuple[str, ...]
    quantities: dict[str, QuantitySummary]


@dataclass(frozen=True)
class Report:
    since: datetime
    until: datetime
    groups: list[GroupResult]
    left_out: int
    role_quantities: dict[str, dict[str, QuantitySummary]] = field(default_factory=dict)
    unweighted_models: dict[str, int] = field(default_factory=dict)


def summarize(values: Sequence[float]) -> QuantitySummary:
    """Use linear interpolation at (n - 1) times the percentile."""
    if not values:
        return QuantitySummary(0, 0, 0, 0, 0)
    ordered = sorted(values)
    quartiles = statistics.quantiles(ordered, n=4, method="inclusive") if len(ordered) > 1 else ordered * 3
    return QuantitySummary(len(ordered), float(statistics.median(ordered)),
                           statistics.mean(ordered), quartiles[0], quartiles[2])


def _cost(request: Request) -> float:
    return weights.weighted({
        "model": request.model, "input": request.input, "cache_read": request.cache_read,
        "cache_write_5m": request.cache_write_5m, "cache_write_1h": request.cache_write_1h,
        "output": request.output,
    }, request.at)


def _week(at: datetime) -> str:
    year, week, _ = at.astimezone(user_zone()).isocalendar()
    return f"{year}-W{week:02d}"


@dataclass(frozen=True)
class _Measurement:
    at: datetime
    model: str
    quantity: str
    value: float


def _event_model(event: CompactionEvent, requests: Sequence[Request]) -> str:
    preceding = [request for request in requests if request.at <= event.at]
    return (preceding[-1] if preceding else requests[0]).model


def _settings_at(session: Session, at: datetime, timeline: Sequence[SettingsSet]) -> SettingsSet | SettingsUnknown:
    starts = [start for start in session.starts if start.at <= at]
    anchor = max(starts, key=lambda start: start.at).at if starts else session.first_record_at
    return settings_for(anchor, timeline) if isinstance(anchor, datetime) else SettingsUnknown()


def _measurements(session: Session, active_gap_seconds: int, *, starts: Sequence[Start],
                  timeline: Sequence[SettingsSet] = (), weekly: bool = False) -> list[_Measurement]:
    requests = sorted(session.requests, key=lambda request: request.at)
    if not requests:
        return []
    compactions = sorted(session.compactions, key=lambda event: event.at)
    result: list[_Measurement] = []
    for request in requests:
        result.append(_Measurement(request.at, request.model, "context_per_request", float(request.context)))
        try:
            cost = _cost(request)
        except weights.UnweightedModel:
            continue
        result.append(_Measurement(request.at, request.model, "cost_per_request", cost))
    starts = sorted(starts, key=lambda start: start.at)
    for index, start in enumerate(starts):
        following = [request for request in requests if request.at >= start.at
                     and (index + 1 == len(starts) or request.at < starts[index + 1].at)]
        if start.source == "startup" and following:
            first = following[0]
            result.append(_Measurement(first.at, first.model, "fresh_start", float(first.context)))
    for event in compactions:
        model = _event_model(event, requests)
        if isinstance(event.pre_tokens, int):
            result.append(_Measurement(event.at, model, "at_compaction", float(event.pre_tokens)))
        following = [request for request in requests if request.at >= event.at]
        if following:
            first = following[0]
            result.append(_Measurement(first.at, first.model, "after_compaction", float(first.context)))
    for before, after in zip(compactions, compactions[1:]):
        count = sum(before.at <= request.at < after.at for request in requests)
        result.append(_Measurement(after.at, _event_model(after, requests), "requests_per_cycle", float(count)))

    active: dict[tuple[str, str, str], float] = defaultdict(float)
    counts: dict[tuple[str, str, str], list[CompactionEvent]] = defaultdict(list)
    moments: dict[tuple[str, str, str], datetime] = {}
    for request in requests:
        key = _rate_key(session, request.at, request.model, timeline, weekly)
        moments[key] = request.at
    for before, after in zip(requests, requests[1:]):
        gap = (after.at - before.at).total_seconds()
        if 0 < gap < active_gap_seconds:
            active[_rate_key(session, after.at, after.model, timeline, weekly)] += gap
    for event in compactions:
        key = _rate_key(session, event.at, _event_model(event, requests), timeline, weekly)
        counts[key].append(event)
        moments[key] = event.at
    for key, at in moments.items():
        events = counts[key]
        if active[key] > 0:
            result.append(_Measurement(at, key[2], "compactions_per_active_hour", len(events) * 3600 / active[key]))
        known = [event for event in events if event.kind != "unknown"]
        if known:
            share = sum(event.kind == "precomputed" for event in known) / len(known)
            result.append(_Measurement(at, key[2], "precomputed_share", share))
    return result


def _rate_key(session: Session, at: datetime, model: str, timeline: Sequence[SettingsSet],
              weekly: bool) -> tuple[str, str, str]:
    settings = _settings_at(session, at, timeline)
    commit = settings.commit if isinstance(settings, SettingsSet) else "unknown"
    return commit, _week(at) if weekly else "", model


def quantity_samples(session: Session, active_gap_seconds: int) -> dict[str, list[float]]:
    """Return measured samples; unknown compaction kinds do not enter the share."""
    result: dict[str, list[float]] = {name: [] for name in QUANTITIES}
    for measurement in _measurements(session, active_gap_seconds, starts=session.starts):
        result[measurement.quantity].append(measurement.value)
    return result


def _settings_name(settings: SettingsSet | SettingsUnknown, timeline: Sequence[SettingsSet]) -> str:
    if isinstance(settings, SettingsUnknown):
        return "unknown"
    position = next(index for index, entry in enumerate(timeline) if entry is settings)
    previous = timeline[position - 1] if position else SettingsUnknown()
    return label(settings, previous) or settings.commit


@dataclass
class _GroupSamples:
    labels: list[str] = field(default_factory=list)
    values: dict[str, object] = field(default_factory=dict)
    commits: list[str] = field(default_factory=list)
    requests: int = 0
    versions: set[str] = field(default_factory=set)
    quantities: dict[str, list[float]] = field(default_factory=lambda: {name: [] for name in QUANTITIES})


def _group_at(groups: dict[tuple[str, Literal["claude", "codex"], str, str, str], _GroupSamples],
              session: Session, settings: SettingsSet | SettingsUnknown,
              timeline: Sequence[SettingsSet], at: datetime, role: str, model: str,
              by: Literal["settings", "week"]) -> _GroupSamples:
    commit = settings.commit if isinstance(settings, SettingsSet) else "unknown"
    bucket = _week(at) if by == "week" else commit
    group = groups.setdefault((session.machine, session.family, bucket, role, model), _GroupSamples())
    if commit not in group.commits:
        group.labels.append(_settings_name(settings, timeline))
        group.commits.append(commit)
        if isinstance(settings, SettingsSet):
            group.values.update(settings.values)
    return group


def build_report(sessions: Sequence[Session], timelines: Mapping[str, Sequence[SettingsSet]], store: Path,
                 since: datetime, until: datetime, *, by: Literal["settings", "week"] = "settings",
                 role: str = "", family: Literal["claude", "codex", "all"] = "all",
                 where: Sequence[SettingsValueMatch] = ()) -> Report:
    """Measure whole sessions and assign each measurement the settings at its latest start."""
    configuration = conf.read("context_economy")
    minimum = configuration.whole("min_requests")
    active_gap = configuration.whole("active_gap_seconds")
    groups: dict[tuple[str, Literal["claude", "codex"], str, str, str], _GroupSamples] = {}
    role_samples: dict[str, dict[str, list[float]]] = {}
    unweighted_models: dict[str, int] = defaultdict(int)
    left_out = 0
    report_timelines = {machine: ReportSettingsTimeline(entries) for machine, entries in timelines.items()}
    for session in sessions:
        if family != "all" and session.family != family:
            continue
        timeline = report_timelines.get(session.machine, ())
        session_role = role_of(store, session.machine, session.family, session.session_id, session.agent_id)
        if role and role != session_role:
            continue
        session = replace(session,
            requests=[request for request in session.requests if since <= request.at < until],
            compactions=[event for event in session.compactions if since <= event.at < until],
            starts=[start for start in session.starts if start.at < until])
        if len(session.requests) < minimum:
            left_out += 1
            continue
        for request in session.requests:
            settings = _settings_at(session, request.at, timeline)
            if not _matches(settings, where):
                continue
            group = _group_at(groups, session, settings, timeline, request.at, session_role, request.model, by)
            group.requests += 1
            try:
                _ = weights.weights_at(request.model, request.at)
            except weights.UnweightedModel:
                unweighted_models[request.model] += 1
            if request.cli_version:
                group.versions.add(request.cli_version)
            starts = [start for start in session.starts if start.at <= request.at]
            if starts:
                version = max(starts, key=lambda start: start.at).cli_version
                if version:
                    group.versions.add(version)
        measurements = _measurements(session, active_gap, timeline=timeline, weekly=by == "week",
                                     starts=[start for start in session.starts if start.at >= since])
        for measurement in measurements:
            settings = _settings_at(session, measurement.at, timeline)
            if not _matches(settings, where):
                continue
            group = _group_at(groups, session, settings, timeline, measurement.at, session_role, measurement.model, by)
            group.quantities[measurement.quantity].append(measurement.value)
            samples = role_samples.setdefault(session_role, {quantity: [] for quantity in QUANTITIES})
            samples[measurement.quantity].append(measurement.value)
    selection = ", ".join(f"{match.key}={json.dumps(match.value, ensure_ascii=False)}" for match in where)
    results = [GroupResult(machine, group_family, "; ".join(filter(None, (selection, *group.labels))), group.values, ",".join(group.commits),
                           bucket if by == "week" else "", group_role, model, group.requests,
                           tuple(sorted(group.versions)),
                           {name: summarize(values) for name, values in group.quantities.items()})
               for (machine, group_family, bucket, group_role, model), group in sorted(groups.items())]
    return Report(since, until, results, left_out,
                  {group_role: {name: summarize(values) for name, values in samples.items()}
                   for group_role, samples in role_samples.items()}, dict(unweighted_models))


def _matches(settings: SettingsSet | SettingsUnknown, where: Sequence[SettingsValueMatch]) -> bool:
    values = settings.values if isinstance(settings, SettingsSet) else {}
    return all(match.key in values and _json_equal(values[match.key], match.value) for match in where)


def _json_equal(left: object, right: object) -> bool:
    """Keep booleans separate from numbers throughout a JSON value."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        first, second = cast(dict[str, object], left), cast(dict[str, object], right)
        return first.keys() == second.keys() and all(_json_equal(value, second[key]) for key, value in first.items())
    if isinstance(left, list) and isinstance(right, list):
        before, after = cast(list[object], left), cast(list[object], right)
        return len(before) == len(after) and all(_json_equal(a, b) for a, b in zip(before, after))
    return left == right


def _value(value: float, quantity: str) -> str:
    if quantity == "precomputed_share":
        return f"{100 * value:.1f}%"
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def _cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def _window(report: Report) -> str:
    zone = user_zone()
    return f"{report.since.astimezone(zone).isoformat()} to {report.until.astimezone(zone).isoformat()}"


def _week_marks(groups: Sequence[GroupResult]) -> dict[str, str]:
    seen_settings: set[tuple[str, str]] = set()
    seen_versions: set[str] = set()
    seen_models: set[str] = set()
    marks: dict[str, list[str]] = defaultdict(list)
    for group in sorted(groups, key=lambda item: item.week):
        if not group.week:
            continue
        for commit, name in zip(group.settings_commit.split(","), group.settings_label.split("; ")):
            if (group.machine, commit) not in seen_settings:
                marks[group.week].append("new settings: " + name)
                seen_settings.add((group.machine, commit))
        for version in group.cli_versions:
            if version not in seen_versions:
                marks[group.week].append("new CLI: " + version)
                seen_versions.add(version)
        if group.model not in seen_models:
            marks[group.week].append("new model: " + group.model)
            seen_models.add(group.model)
    return {week: "; ".join(entries) for week, entries in marks.items()}


def render_report(report: Report) -> str:
    lines = ["Window: " + _window(report), f"left out: {report.left_out} sessions below min_requests"]
    if report.unweighted_models:
        count = sum(report.unweighted_models.values())
        lines.append(f"cost not weighted: {count} requests ({', '.join(sorted(report.unweighted_models))})")
    marks = _week_marks(report.groups)
    weekly = any(group.week for group in report.groups)
    for quantity in QUANTITIES:
        lines.extend(("", "### " + quantity,
                      "| " + ("week | " if weekly else "") + "machine | family | settings | role | model | n | median | mean | p25 | p75 |",
                      "| " + ("--- | " if weekly else "") + "--- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: |"))
        for group in report.groups:
            summary = group.quantities[quantity]
            if not summary.n:
                continue
            values = [_value(value, quantity) if summary.n else "—"
                      for value in (summary.median, summary.mean, summary.p25, summary.p75)]
            columns = [group.machine, group.family, group.settings_label, group.role, group.model, str(summary.n), *values]
            if weekly:
                columns.insert(0, group.week)
            lines.append("| " + " | ".join(_cell(column) for column in columns) + " |")
    for week, mark in marks.items():
        lines.append(f"{week}: {mark}")
    return "\n".join(lines)


def _summary_data(summary: QuantitySummary) -> dict[str, object]:
    return {"n": summary.n, "median": summary.median, "mean": summary.mean, "p25": summary.p25, "p75": summary.p75}


def save_result(name: str, report: Report, folder: Path) -> Path:
    """Write one result with exclusive creation; an existing result remains unchanged."""
    path = folder / (name + ".json")
    groups: list[dict[str, object]] = [{
        "machine": group.machine, "family": group.family,
        "settings_label": group.settings_label, "settings_values": group.settings_values,
        "settings_commit": group.settings_commit, "week": group.week, "role": group.role, "model": group.model,
        "requests": group.requests, "cli_versions": group.cli_versions,
        "quantities": {quantity: _summary_data(summary) for quantity, summary in group.quantities.items()},
    } for group in report.groups]
    data = {"name": name, "window": {"since": report.since.isoformat(), "until": report.until.isoformat()},
            "left_out": report.left_out, "groups": groups, "unweighted_models": report.unweighted_models,
            "role_quantities": {role: {quantity: _summary_data(summary) for quantity, summary in quantities.items()}
                                for role, quantities in report.role_quantities.items()}}
    folder.mkdir(parents=True, exist_ok=True)
    temporary = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder,
                                           prefix="." + name + ".", suffix=".tmp", delete=False)
    temporary_path = Path(temporary.name)
    try:
        with temporary as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            _ = stream.write("\n")
        os.link(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)
    return path


def _object(value: object) -> dict[str, object]:
    return cast(dict[str, object], value)


def _summary(value: object) -> QuantitySummary:
    data = _object(value)
    return QuantitySummary(cast(int, data["n"]), cast(float, data["median"]), cast(float, data["mean"]),
                           cast(float, data["p25"]), cast(float, data["p75"]))


def read_result(path: Path) -> Report:
    data = _object(cast(object, json.loads(path.read_text(encoding="utf-8"))))
    window = _object(data["window"])
    groups: list[GroupResult] = []
    for raw in cast(list[object], data["groups"]):
        group = _object(raw)
        groups.append(GroupResult(cast(str, group.get("machine", "")), cast(Literal["claude", "codex"], group["family"]),
            cast(str, group["settings_label"]), _object(group["settings_values"]),
            cast(str, group["settings_commit"]), cast(str, group["week"]), cast(str, group["role"]),
            cast(str, group["model"]), cast(int, group["requests"]), tuple(cast(list[str], group["cli_versions"])),
            {name: _summary(value) for name, value in _object(group["quantities"]).items()}))
    return Report(datetime.fromisoformat(cast(str, window["since"])), datetime.fromisoformat(cast(str, window["until"])),
                  groups, cast(int, data["left_out"]),
                  {role: {name: _summary(value) for name, value in _object(quantities).items()}
                   for role, quantities in _object(data["role_quantities"]).items()},
                  {model: cast(int, count) for model, count in _object(data["unweighted_models"]).items()})


def _confounds(saved: Sequence[GroupResult], current: Sequence[GroupResult]) -> list[str]:
    names = sorted({key for report in (saved, current) for group in report for key in group.settings_values})
    differences: list[str] = []
    for name in names:
        before = {(name in group.settings_values, json.dumps(group.settings_values.get(name), sort_keys=True))
                  for group in saved}
        after = {(name in group.settings_values, json.dumps(group.settings_values.get(name), sort_keys=True))
                 for group in current}
        if before != after:
            differences.append(name)
    if {version for group in saved for version in group.cli_versions} != {
            version for group in current for version in group.cli_versions}:
        differences.append("Claude Code version")
    if {group.model for group in saved} != {group.model for group in current}:
        differences.append("model")
    for dimension, before, after in (
        ("machine", {group.machine for group in saved}, {group.machine for group in current}),
        ("family", {group.family for group in saved}, {group.family for group in current}),
    ):
        differences.extend(f"{dimension}={value} (saved only)" for value in sorted(before - after))
        differences.extend(f"{dimension}={value} (current only)" for value in sorted(after - before))
    return list(dict.fromkeys(differences))


@dataclass(frozen=True)
class SampleMean:
    """A sample count weights one mean without inventing pooled percentiles."""

    n: int
    mean: float


@dataclass(frozen=True)
class ComparisonMeasurements:
    """Machine groups select the measurements that enter comparisons."""

    groups: Sequence[GroupResult]
    role_quantities: dict[str, dict[str, SampleMean]]
    notice: str = ""


def comparison_measurements(report: Report) -> ComparisonMeasurements:
    if any(not group.machine for group in report.groups) or (not report.groups and report.role_quantities):
        return ComparisonMeasurements(report.groups, {
            role: {name: SampleMean(summary.n, summary.mean) for name, summary in quantities.items()}
            for role, quantities in report.role_quantities.items()
        }, "The saved totals lack machine labels and can include earlier Mac data. This report shows the original totals.")
    groups = [group for group in report.groups if group.machine == ROLE_MAP_HOST]
    roles: dict[str, dict[str, SampleMean]] = {}
    for group in groups:
        quantities = roles.setdefault(group.role, {name: SampleMean(0, 0) for name in QUANTITIES})
        for name, summary in group.quantities.items():
            previous = quantities[name]
            count = previous.n + summary.n
            quantities[name] = SampleMean(count, (previous.mean * previous.n + summary.mean * summary.n) / count if count else 0)
    return ComparisonMeasurements(groups, roles)


def compare_reports(saved: Report, current: Report) -> str:
    saved_measurements = comparison_measurements(saved)
    current_measurements = comparison_measurements(current)
    lines = ["Saved window: " + _window(saved), "Current window: " + _window(current),
             "confounds: " + (", ".join(_confounds(saved_measurements.groups, current_measurements.groups)) or "none"), "",
             "| quantity | role | saved mean | current mean | change | saved n | current n |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    for name, measurements in (("Saved", saved_measurements), ("Current", current_measurements)):
        if measurements.notice:
            lines.insert(2, f"{name}: {measurements.notice}")
    empty = SampleMean(0, 0)
    for role in sorted(saved_measurements.role_quantities.keys() | current_measurements.role_quantities.keys()):
        for quantity in QUANTITIES:
            before = saved_measurements.role_quantities.get(role, {}).get(quantity, empty)
            after = current_measurements.role_quantities.get(role, {}).get(quantity, empty)
            if min(before.n, after.n) < 10:
                change = "too few"
            elif before.mean == 0:
                change = "0%" if after.mean == 0 else "undefined (saved zero)"
            else:
                change = f"{100 * (after.mean - before.mean) / before.mean:+.1f}%"
            lines.append("| " + " | ".join((quantity, _cell(role),
                _value(before.mean, quantity) if before.n else "—", _value(after.mean, quantity) if after.n else "—",
                change, str(before.n), str(after.n))) + " |")
    return "\n".join(lines)


CHANGE_QUANTITIES = ("cost_per_request", "context_per_request", "after_compaction", "compactions_per_active_hour")
CHANGE_NAMES = {"cost_per_request": "cost per request", "context_per_request": "context per request",
                "after_compaction": "context after compaction", "compactions_per_active_hour": "compactions per active hour"}
ChangeVerdict = Literal["better", "worse", "mixed", "no clear change", "too few sessions"]


@dataclass(frozen=True)
class TrackedChange:
    """One tracked value changes on one machine at a known time."""

    machine: str
    key: str
    before: SettingsSet
    after: SettingsSet

    def description(self) -> str:
        def value(settings: SettingsSet) -> str:
            return json.dumps(settings.values[self.key], ensure_ascii=False, sort_keys=True) if self.key in settings.values else "<absent>"

        return f"{self.key}: {value(self.before)} -> {value(self.after)}"


@dataclass
class ChangeSide:
    """Session means give each session equal weight in one comparison window."""

    sessions: int = 0
    requests: int = 0
    quantities: dict[str, list[float]] = field(default_factory=lambda: {name: [] for name in CHANGE_QUANTITIES})
    models: set[str] = field(default_factory=set)
    versions: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class ChangeComparison:
    family: str
    role: str
    before: ChangeSide
    after: ChangeSide
    verdict: ChangeVerdict = "too few sessions"
    better: tuple[str, ...] = ()
    worse: tuple[str, ...] = ()
    unjudged: tuple[str, ...] = ()


@dataclass(frozen=True)
class ChangeAnalysis:
    change: TrackedChange
    comparisons: tuple[ChangeComparison, ...]
    confounds: tuple[str, ...]
    @property
    def verdict(self) -> ChangeVerdict:
        judged = {row.verdict for row in self.comparisons if row.verdict != "too few sessions"}
        if not judged:
            return "too few sessions"
        if "mixed" in judged or {"better", "worse"} <= judged:
            return "mixed"
        if "better" in judged:
            return "better"
        return "worse" if "worse" in judged else "no clear change"


def tracked_changes(timelines: Mapping[str, Sequence[SettingsSet]]) -> list[TrackedChange]:
    """Skip the initial snapshot because its preceding values are unknown."""
    changes: list[TrackedChange] = []
    for machine, timeline in timelines.items():
        ordered = sorted(timeline, key=lambda entry: entry.at)
        for before, after in zip(ordered, ordered[1:]):
            for key in sorted(before.values.keys() | after.values.keys()):
                if (key in before.values) != (key in after.values) or not _json_equal(before.values.get(key), after.values.get(key)):
                    changes.append(TrackedChange(machine, key, before, after))
    return sorted(changes, key=lambda change: (change.after.at, change.machine, change.key), reverse=True)


def _change_side(sessions: Sequence[tuple[Session, str]], timeline: Sequence[SettingsSet], change: TrackedChange,
                 expected: SettingsSet, since: datetime, until: datetime, minimum: int,
                 active_gap: int, window: timedelta) -> dict[tuple[str, str], ChangeSide]:
    sides: dict[tuple[str, str], ChangeSide] = {}

    def included(session: Session, at: datetime, selected: SettingsSet, beginning: datetime, end: datetime) -> bool:
        if not beginning <= at < end:
            return False
        settings = _settings_at(session, at, timeline)
        if isinstance(settings, SettingsUnknown):
            return False
        return ((change.key in settings.values) == (change.key in selected.values)
                and _json_equal(settings.values.get(change.key), selected.values.get(change.key)))

    for session, role in sessions:
        before_count = sum(included(session, request.at, change.before, change.after.at - window, change.after.at)
                           for request in session.requests)
        after_count = sum(included(session, request.at, change.after, change.after.at, change.after.at + window)
                          for request in session.requests)
        if (before_count > after_count) != (expected is change.before):
            continue
        requests = [request for request in session.requests if included(session, request.at, expected, since, until)]
        if len(requests) < minimum:
            continue
        selected = replace(session, requests=requests,
                           compactions=[event for event in session.compactions
                                        if included(session, event.at, expected, since, until)])
        samples = quantity_samples(selected, active_gap)
        side = sides.setdefault((session.family, role), ChangeSide())
        side.sessions += 1
        side.requests += len(requests)
        side.models.update(request.model for request in requests)
        side.versions.update(request.cli_version for request in requests if request.cli_version)
        for quantity in CHANGE_QUANTITIES:
            if samples[quantity]:
                side.quantities[quantity].append(statistics.mean(samples[quantity]))
    return sides


def _judge_role(row: ChangeComparison, minimum: int, threshold: int) -> ChangeComparison:
    unjudged = tuple(name for name in CHANGE_QUANTITIES
                     if min(len(row.before.quantities[name]), len(row.after.quantities[name])) < minimum)
    if len(unjudged) == len(CHANGE_QUANTITIES):
        return replace(row, unjudged=unjudged)
    better: list[str] = []
    worse: list[str] = []
    for quantity in CHANGE_QUANTITIES:
        if quantity in unjudged:
            continue
        old = statistics.mean(row.before.quantities[quantity])
        new = statistics.mean(row.after.quantities[quantity])
        if old == 0:
            if new > 0:
                worse.append(quantity)
        elif abs(100 * (new - old) / old) >= threshold:
            (better if new < old else worse).append(quantity)
    verdict: ChangeVerdict = ("mixed" if better and worse else "better" if better else "worse" if worse else "no clear change")
    return replace(row, verdict=verdict, better=tuple(better), worse=tuple(worse), unjudged=unjudged)


def _file_size(value: object) -> str:
    if not isinstance(value, dict):
        return "absent"
    size = cast(dict[str, object], value).get("bytes")
    return f"{size / 1000:.0f} KB" if isinstance(size, (int, float)) else "unknown size"


def _change_confounds(change: TrackedChange, candidates: Sequence[TrackedChange], window: timedelta,
                      files: Sequence[str], codex_keys: Sequence[str]) -> tuple[str, ...]:
    nearby = [other for other in candidates if other is not change and other.machine == change.machine
              and change.after.at - window <= other.after.at < change.after.at + window
              and (change.key in files or other.key in files or (other.key in codex_keys) == (change.key in codex_keys))]
    grouped: dict[str, list[TrackedChange]] = defaultdict(list)
    for other in nearby:
        grouped[other.key].append(other)
    descriptions: list[str] = []
    for key, edits in sorted(grouped.items()):
        ordered = sorted(edits, key=lambda entry: entry.after.at)
        if key in files:
            noun = "edit" if len(edits) == 1 else "edits"
            descriptions.append(f"{Path(key).name}: {len(edits)} {noun}, "
                                + f"{_file_size(ordered[0].before.values.get(key))} -> {_file_size(ordered[-1].after.values.get(key))}")
        else:
            descriptions.append(TrackedChange(change.machine, key, ordered[0].before, ordered[-1].after).description())
    return tuple(descriptions)


def analyze_changes(sessions: Sequence[Session], timelines: Mapping[str, Sequence[SettingsSet]], store: Path,
                    since: datetime, until: datetime, *, files: bool = False) -> list[ChangeAnalysis]:
    """Compare the observed settings exposure in each time window, separately by family and role."""
    configuration = conf.read("context_economy")
    window = timedelta(hours=configuration.whole("changes_window_hours"))
    minimum = configuration.whole("changes_min_sessions")
    threshold = configuration.whole("changes_min_percent")
    min_requests = configuration.whole("min_requests")
    active_gap = configuration.whole("active_gap_seconds")
    tracked_files = configuration.words("files")
    codex_keys = configuration.words("codex_settings_keys")
    candidates = tracked_changes(timelines)
    by_machine: dict[str, list[tuple[Session, str]]] = defaultdict(list)
    local_roles = assignments(store.parent / "agents.jsonl")
    local_machine = socket.gethostname()
    for session in sessions:
        role = role_of(store, session.machine, session.family, session.session_id, session.agent_id)
        if role == "unknown" and session.machine == local_machine and session.requests:
            assignment = role_at(local_roles, session.agent_id, max(request.at for request in session.requests))
            if isinstance(assignment, Assignment):
                role = assignment.role
        by_machine[session.machine].append((session, role))
    results: list[ChangeAnalysis] = []
    for change in candidates:
        moment = change.after.at
        if not since <= moment < until:
            continue
        is_file = change.key in tracked_files
        if is_file and not files:
            continue
        relevant = [entry for entry in by_machine[change.machine]
                    if is_file or entry[0].family == ("codex" if change.key in codex_keys else "claude")]
        timeline = ReportSettingsTimeline(timelines[change.machine])
        before = _change_side(relevant, timeline, change, change.before, moment - window,
                              moment, min_requests, active_gap, window)
        after = _change_side(relevant, timeline, change, change.after, moment,
                             min(until, moment + window), min_requests, active_gap, window)
        if not before or not after:
            continue
        comparisons = tuple(_judge_role(ChangeComparison(family, role, before.get((family, role), ChangeSide()),
                                                          after.get((family, role), ChangeSide())), minimum, threshold)
                            for family, role in sorted(before.keys() | after.keys()))
        confounds = list(_change_confounds(change, candidates, window, tracked_files, codex_keys))
        for row in comparisons:
            for name, old, new in (("model", row.before.models, row.after.models),
                                   ("CLI version", row.before.versions, row.after.versions)):
                if old and new and old != new:
                    confounds.append(f"{row.family}/{row.role} {name}: {', '.join(sorted(old)) or 'none'} -> "
                                     + (", ".join(sorted(new)) or "none"))
        results.append(ChangeAnalysis(change, comparisons, tuple(confounds)))
    return results


def _compact_value(value: float) -> str:
    return f"{value / 1000:.1f}k" if abs(value) >= 1000 else _value(value, "")


def _movement(row: ChangeComparison, quantity: str) -> str:
    before = statistics.mean(row.before.quantities[quantity])
    after = statistics.mean(row.after.quantities[quantity])
    percent = f"{100 * (after - before) / before:+.0f}%" if before else "from zero"
    return f"{CHANGE_NAMES[quantity]} {percent} ({_compact_value(before)} -> {_compact_value(after)})"


def render_changes(analyses: Sequence[ChangeAnalysis], *, since: datetime, files: bool = False,
                   detail: bool = False) -> str:
    configuration = conf.read("context_economy")
    hours = configuration.whole("changes_window_hours")
    minimum = configuration.whole("changes_min_sessions")
    threshold = configuration.whole("changes_min_percent")
    counts = {verdict: sum(entry.verdict == verdict for entry in analyses)
              for verdict in ("better", "worse", "mixed", "no clear change", "too few sessions")}
    totals = [f"{counts[name]} {name}" for name in ("better", "worse", "mixed")]
    if counts["no clear change"]:
        totals.append(f"{counts['no clear change']} no clear change")
    totals.append(f"{counts['too few sessions']} not judged")
    kind = "changes" if files else "settings changes"
    lines = [f"{len(analyses)} {kind} since {since.astimezone(user_zone()):%Y-%m-%d}: " + ", ".join(totals)]
    if detail:
        lines.extend((f"Window: {hours} hours per side; at least {minimum} sessions per side and measure; noise limit {threshold}%.",
                      "Cost uses weighted tokens, not money. Each session contributes its mean from its larger matching side.",
                      "Verdicts describe observed movement. Other changes and task difficulty can affect the measures."))
    for analysis in analyses:
        change = analysis.change
        lines.append(f"{change.after.at.astimezone(user_zone()):%Y-%m-%d %H:%M}  {change.machine}  "
                     + change.description().replace("<absent>", "absent"))
        families = {row.family for row in analysis.comparisons}
        short: list[str] = []
        for row in analysis.comparisons:
            role = f"{row.family}/{row.role}" if len(families) > 1 else row.role
            count = f"{row.before.sessions} -> {row.after.sessions} sessions"
            if row.verdict == "too few sessions":
                short.append(f"{role} ({count})")
            else:
                movements = [direction + ": " + ", ".join(_movement(row, name) for name in quantities)
                             for direction, quantities in (("worse", row.worse), ("better", row.better)) if quantities]
                lines.append(f"  {role} ({count}): {row.verdict} — "
                             + ("; ".join(movements) or f"all judged measures stay below the {threshold}% noise limit")
                             + (" (" + "; ".join(f"{CHANGE_NAMES[name]}: too few samples" for name in row.unjudged) + ")"
                                if row.unjudged else ""))
            if detail:
                lines.append(f"    {role}: requests {row.before.requests} -> {row.after.requests}")
                for quantity in CHANGE_QUANTITIES:
                    old, new = summarize(row.before.quantities[quantity]), summarize(row.after.quantities[quantity])
                    first = _value(old.mean, quantity) if old.n else "unavailable"
                    second = _value(new.mean, quantity) if new.n else "unavailable"
                    if not old.n or not new.n:
                        percent = "unavailable"
                    elif old.mean == 0:
                        percent = "0.0%" if new.mean == 0 else "undefined (before zero)"
                    else:
                        percent = f"{100 * (new.mean - old.mean) / old.mean:+.1f}%"
                    shortage = "; too few samples" if quantity in row.unjudged else ""
                    lines.append(f"    {quantity}: {first} -> {second} ({percent}); sessions {old.n} -> {new.n}{shortage}")
        if short:
            lines.append("  not judged: " + ", ".join(short))
        lines.append("  also changed: " + ("; ".join(analysis.confounds) or "none recorded"))
    return "\n".join(lines)


def trend(folder: Path, role: str = "") -> str:
    reports = [(path.stem, read_result(path)) for path in folder.glob("*.json")]
    lines = ["| result | window | roles | requests | " + " | ".join(QUANTITIES) + " |",
             "| --- | --- | --- | ---: | " + " | ".join(["---"] * len(QUANTITIES)) + " |"]
    for name, report in sorted(reports, key=lambda entry: (entry[1].since, entry[0])):
        measurements = comparison_measurements(report)
        if measurements.notice:
            lines.append(f"{name}: {measurements.notice}")
        roles = sorted(group_role for group_role in measurements.role_quantities if not role or group_role == role)
        if role and not roles:
            continue
        quantities = ["; ".join(f"{group_role}: {_value(summary.mean, quantity)} (n={summary.n})"
                               if summary.n else f"{group_role}: — (n=0)"
                               for group_role in roles
                               for summary in [measurements.role_quantities[group_role][quantity]])
                      for quantity in QUANTITIES]
        count = sum(group.requests for group in measurements.groups if group.role in roles)
        lines.append("| " + " | ".join(_cell(column) for column in
            [name, _window(report), ", ".join(roles), str(count), *quantities]) + " |")
    return "\n".join(lines)


class _Arguments(argparse.Namespace):
    command: str = "report"
    name: str = ""
    last_week: bool = False
    files: bool = False
    detail: bool = False
    since: str = ""
    until: str = ""
    role: str = ""
    by: Literal["settings", "week"] = "settings"
    family: Literal["claude", "codex", "all"] = "all"
    where: list[SettingsValueMatch]
    codex_root: list[Path]
    projects_root: Path
    store: Path | collect.DefaultStore
    checkout: Path
    saved_results: Path

    def __init__(self) -> None:
        super().__init__()
        self.projects_root = Path.home() / ".claude/projects"
        self.store = collect.DefaultStore()
        self.checkout = configured_checkout()
        self.saved_results = state_dir() / "context_economy"
        self.where = []
        self.codex_root = []

    def report_store(self) -> Path:
        return self.store.for_report() if isinstance(self.store, collect.DefaultStore) else self.store


def _where(value: str) -> SettingsValueMatch:
    key, separator, raw = value.partition("=")
    if not separator or not key:
        raise argparse.ArgumentTypeError("use <key>=<json>")
    try:
        return SettingsValueMatch(key, cast(object, json.loads(raw)))
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    hourly = commands.add_parser("hourly")
    _ = hourly.add_argument("--store", type=Path, default=argparse.SUPPRESS)
    for command in ("report", "save", "compare", "trend", "changes"):
        subcommand = commands.add_parser(command)
        for path in ("projects-root", "store", "checkout", "saved-results"):
            _ = subcommand.add_argument("--" + path, type=Path, default=argparse.SUPPRESS)
        if command == "compare":
            _ = subcommand.add_argument("name")
        if command == "save":
            _ = subcommand.add_argument("name", nargs="?", default="")
            _ = subcommand.add_argument("--last-week", action="store_true")
        if command != "trend":
            _ = subcommand.add_argument("--since", default="")
            _ = subcommand.add_argument("--until", default="")
            _ = subcommand.add_argument("--family", choices=("claude", "codex", "all"), default="all")
            _ = subcommand.add_argument("--codex-root", type=Path, action="append", default=argparse.SUPPRESS)
        if command in ("report", "trend"):
            _ = subcommand.add_argument("--role", default="")
        if command == "report":
            _ = subcommand.add_argument("--by", choices=("settings", "week"), default="settings")
        if command == "changes":
            _ = subcommand.add_argument("--files", action="store_true")
            _ = subcommand.add_argument("--detail", action="store_true")
        if command in ("report", "save", "compare"):
            _ = subcommand.add_argument("--where", type=_where, action="append", default=argparse.SUPPRESS)
    return parser


def _bound(value: str, fallback: datetime) -> datetime:
    if not value:
        return fallback
    at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return at.replace(tzinfo=user_zone()) if at.tzinfo is None else at


def current_time() -> datetime:
    return datetime.now(user_zone())


@dataclass(frozen=True)
class _HourlyRow:
    label: str
    units: float
    cost: float
    cost_per_unit: float

    def line(self) -> str:
        return (f"| {self.label} | {self.units:g} | {self.cost / 1e6:.1f}M | {self.cost_per_unit / 1e6:.2f}M |")


def hourly_rates(store: Path) -> str:
    """Read natedev unit director costs for complete hours without session logs."""
    from scripts.usage.usage_report import open_read_store

    configuration = conf.read("context_economy")
    recent_hours = configuration.whole("hourly_recent_hours")
    baseline_days = configuration.whole("hourly_baseline_days")
    dated = weights.sql_weights("t.model", "t.at")
    with closing(open_read_store(store)) as database:
        newest = cast(str | None, cast(sqlite3.Row, database.execute(
            "SELECT max(at) AS newest FROM turns WHERE machine = 'natedev'").fetchone())["newest"])
        if newest is None:
            return "No requests in the ledger."
        as_of = datetime.fromisoformat(newest).astimezone(timezone.utc)
        end = as_of.replace(minute=0, second=0, microsecond=0)
        recent = end - timedelta(hours=recent_hours)
        rows = cast(list[sqlite3.Row], database.execute(
            "SELECT substr(t.at, 1, 13) AS hour, count(DISTINCT t.machine || ' ' || t.agent_id) AS units, "
            + "sum(t.input + w.cached * t.cache_read + w.write_5m * t.cache_write_5m "
            + "+ w.write_1h * t.cache_write_1h + w.output * t.output) AS cost "
            + f"FROM turns t JOIN ({dated.entries}) w ON w.weight_entry = {dated.active_entry} "
            + "WHERE t.machine = 'natedev' AND t.role = 'director' AND t.at >= ? AND t.at < ? GROUP BY hour ORDER BY hour",
            ((recent - timedelta(days=baseline_days)).isoformat(), end.isoformat())).fetchall())
    zone = user_zone()
    hours = [(datetime.fromisoformat(cast(str, row["hour"]) + ":00:00+00:00"), cast(int, row["units"]), cast(float, row["cost"]))
             for row in rows]
    baseline = [(units, cost, cost / units) for at, units, cost in hours if at < recent]
    table = ["| hour | active units | cost per hour | cost per unit per hour |", "| --- | ---: | ---: | ---: |"]
    if baseline:
        summaries = [summarize([float(row[column]) for row in baseline]) for column in range(3)]
        table.append(_HourlyRow("normal (median)", *(summary.median for summary in summaries)).line())
        table.append(_HourlyRow("busy (p75)", *(summary.p75 for summary in summaries)).line())
    table.extend(_HourlyRow(at.astimezone(zone).strftime("%a %H:00"), units, cost, cost / units).line()
                 for at, units, cost in hours if at >= recent)
    return (f"Ledger as of {as_of.astimezone(zone):%a %H:%M %Z}. The hour in progress is not shown. "
            + f"Normal and busy cover the {baseline_days} days before these hours.\n\n" + "\n".join(table))


def last_week(now: datetime) -> tuple[str, datetime, datetime]:
    """Name the previous complete ISO week and retain its local midnight bounds."""
    local = now.astimezone(user_zone())
    until = local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=local.weekday())
    since = until - timedelta(days=7)
    year, week, _ = since.isocalendar()
    return f"week-{year}-W{week:02d}", since, until


def main(argv: Sequence[str] = ()) -> int:
    if socket.gethostname().split(".", 1)[0] != ROLE_MAP_HOST:
        command = "~/.claude/scripts/lib/py ~/.claude/scripts/usage/context_economy.py " + shlex.join(argv)
        try:
            return subprocess.run(("ssh", "-o", "BatchMode=yes", ROLE_MAP_HOST, command)).returncode
        except OSError as error:
            print(f"context_economy: {error}", file=sys.stderr)
            return 2
    args = _parser().parse_args(argv, namespace=_Arguments())
    try:
        if args.command == "trend":
            print(trend(args.saved_results, args.role))
            return 0
        if args.command == "hourly":
            print(hourly_rates(args.report_store()))
            return 0
        now = current_time()
        if args.command == "save" and args.last_week:
            if args.name or args.since or args.until or args.where or args.family != "all":
                raise ValueError("save --last-week takes no name, --since/--until, --where, or filtered --family")
            args.name, since, until = last_week(now)
            existing = args.saved_results / (args.name + ".json")
            if existing.is_file():
                print(existing)
                return 0
        else:
            if args.command == "save" and not args.name:
                raise ValueError("save needs a name or --last-week")
            since = _bound(args.since, now - timedelta(days=7))
            until = _bound(args.until, now)
        store = args.report_store()
        machine = socket.gethostname()
        read_since = (since - timedelta(hours=conf.read("context_economy").whole("changes_window_hours"))
                      if args.command == "changes" else since)
        sessions = read_claude(args.projects_root, read_since, until, machine)
        roots = args.codex_root or sorted(Path.home().glob(".codex*/sessions"))
        sessions.extend(read_codex(roots, read_since, until, machine))
        timelines = {machine: settings_timeline(args.checkout, timeline_start(sessions, read_since), until)}
        if args.command == "changes":
            selected = [session for session in sessions if args.family == "all" or session.family == args.family]
            analyses = analyze_changes(selected, timelines, store, since, until, files=args.files)
            print(render_changes(analyses, since=since, files=args.files, detail=args.detail))
            return 0
        report = build_report(sessions, timelines, store, since, until,
                              by=args.by, role=args.role, family=args.family, where=args.where)
        if args.command == "save":
            try:
                saved = save_result(args.name, report, args.saved_results)
            except FileExistsError:
                if not args.last_week:
                    raise
                saved = args.saved_results / (args.name + ".json")
            print(saved)
        elif args.command == "compare":
            print(compare_reports(read_result(args.saved_results / (args.name + ".json")), report))
        else:
            print(render_report(report))
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"context_economy: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
