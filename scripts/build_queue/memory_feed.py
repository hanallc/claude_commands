#!/usr/bin/env python3
"""Publish the build memory page and its current queue reading."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import hashlib
import html
import importlib
import io
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import Future
from contextlib import closing, redirect_stderr, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, tzinfo
from decimal import Decimal
from enum import Enum, auto
from functools import cached_property, lru_cache, partial
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NotRequired, TypeGuard, TypedDict, assert_never, cast, final, overload


class CodeRootArguments(argparse.Namespace):
    code_root: Path = Path(__file__).resolve().parents[2]


installed = CodeRootArguments()
if __name__ == "__main__":
    bootstrap = argparse.ArgumentParser(add_help=False)
    _ = bootstrap.add_argument("--code-root", type=Path, default=Path(__file__).resolve().parents[2])
    installed, _remaining = bootstrap.parse_known_args(namespace=installed)

FEED_IMPORT_STARTED_AT_NS = time.time_ns()

from scripts.build_targets.execution_transport import is_box_target
from scripts.aws_target import config as aws_config
from scripts.build_queue import execution_identity
from scripts.build_queue import admission_code


# Preserve the schema check across the imports below.
ADMISSION_VERSION_AT_IMPORT = admission_code.admission_code_version(installed.code_root / "scripts")

from scripts.aws_target import gate_dispatch, gpu_trial_records, ledger, machines, run_cost
from scripts.aws_target.config import default_gate_types, money
from scripts.aws_target.daily_limit import OutsideDailyLimit, command_daily_limit
from scripts.aws_target.gate_pin import BOX_TYPE_FLAG, Pinned, command_pin
from scripts.aws_target.hana_placement_adapter import GpuCargoCommand, gpu_cargo_command, hana_cpu_spot_caps
from scripts.buildlog import aws_costs, charts, cost_actions, index, mac_idle, mac_idle_alert, parse
from scripts.buildlog.store import host_name, root
from scripts.build_queue import progress_profile as progress
from scripts.build_queue import remote_use, rustc_cpu
from scripts.build_queue import scheduled_runs
from scripts.build_queue import snapshot_codec as codec
from scripts.build_queue import approved_moves, cloud_progress, limits_view, placement, program_memory_feed, queue_snapshot
from scripts.build_targets import build_targets, gate_targets, targets
from scripts.build_targets.execution_transport import MAC_LINUX_TRANSFER_ALLOWANCE_SECONDS
from scripts.build_queue.queue_evidence import service_activity_text, step_labels
from scripts.build_queue import aws_bill_categories
from scripts.build_queue import admission_client, admission_protocol as wire, admission_state, ci_runs, kill_action, queue_view
from scripts.build_queue.admission_wire import ReservedCloudSlot
from scripts.build_queue.queue_lines import plain, step_owner_name, step_text
from scripts.build_queue.snapshot_codec import owner_name, row_what
from scripts.build_queue.queue_view import reason_phrase
from scripts.build_queue.admission_jobs import HAND_MADE, StepJob
from scripts.lib.build_steps import GATE_STEPS as GATE_STEPS
from scripts.lib.build_steps import (LONG_VALUE_OPTIONS, RECORDED_STEP_NAMES, VALUE_OPTIONS,
                                     CopiesRunCommand, OtherCommand, StepNames, build_call_arguments, command_script,
                                     copies_run_command, live_process_arguments,
                                     gate_job_from_process, parse_command_program, process_arguments, read_step_names)
from scripts.lib.build_steps import CommandUnreadable as CommandUnreadable
from scripts.build_queue.queue_wait import QueueRowName as QueueRowName
from scripts.build_queue.queue_wait import (SHELLS, NoNamedStep, QueueKind, command_programs,
                                           public_queue_text, recorded_step, verify_value_options)
from scripts.build_queue.scope_activity import LiveBuildRun, NoLiveBuildRun, NotServiceSlice, ScopeProcesses
from scripts.build_queue import admission_records, target_availability
from scripts.build_queue.memory_files import DATA_NAME, PAGE_NAME, PAGE_SOURCE, configured_output_folder, viewer_present
from scripts.build_targets import target_config
from scripts.copies import remote_copy_records
from scripts.herdr import pane_reader
from scripts.herdr.place import HerdrPlace
from scripts.lib.agent_program import is_claude_process, is_codex_process
from scripts.herdr.herdr_types import HerdrFailure
from scripts.lint import memory_admit as gate
from scripts.message import sessions, unit_labels
from scripts.production import hold_words, land_queue, land_runs, merge_bisect, merge_group_record, production_doc, staff, list_records
from scripts.lib import (
    agent_program, background_read, build_folders, code_version, conf, journal_files, process_start, showrunner_state, waits,
)
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.free_memory import release_free_memory
from scripts.lib.proc_text import read_proc_text
from scripts.lib.relaunch_command import relaunch_command
from scripts.lib.release_waiter import local_release_waiter
from scripts.lib.run_number import COMMAND_SCOPE
from scripts.lib.user_zone import user_zone
from scripts.mac_test import claim_state, eligibility
from scripts.review_links import console_theme, item_links, page_frame, review_link
from scripts.review_links.console_paths import console_place_url
from scripts.review_links import staff_names

if TYPE_CHECKING:
    from scripts.mac_test import claim_state

# These function-level imports also belong to the fixed source list.
FUNCTION_IMPORT_MODULES = (
    "scripts.buildlog.record", "scripts.buildlog.holds", "scripts.build_targets.target_config",
    "scripts.build_hold.override_guard",
    "scripts.production.change_routing",
    "scripts.build_hold.build_hold", "scripts.mac_test.mac_test",
)


def feed_code_paths() -> tuple[str, ...]:
    """Freeze the feed modules and startup files after the imports finish."""
    for name in FUNCTION_IMPORT_MODULES:
        _ = importlib.import_module(name)
    source_root = Path(__file__).resolve().parents[2]
    paths = {"scripts/" + relative for relative in admission_code.ADMISSION_CODE_PATHS}
    from scripts.lib.python_startup.sitecustomize import STARTUP_FILES

    paths.update((*STARTUP_FILES, "scripts/build_queue/memory_live.html", "scripts/direct/verify.sh",
                  "config/memory_feed.conf"))
    # Keep the offload sources in the version check without loading the Mac runner.
    paths.update(("scripts/mac_test/offload.py", "scripts/mac_test/offload_folder_record.py",
                  "scripts/mac_test/fix_return.py",
                  "scripts/buildlog/transfer_bytes.py", "scripts/mac_test/abandoned_sessions.py",
                  "scripts/lib/berth_board.py", "scripts/mac_test/nextest_log.py",
                  "scripts/mac_test/leftover_alert.py", "scripts/lib/mac_process_executable.py",
                  "scripts/direct/result_environment.py", "scripts/lib/free_space.py",
                  "scripts/mac_test/run_token.py", "scripts/lib/sizes.py"))
    paths.update(code_version.loaded_source_paths(source_root))
    return tuple(sorted(paths))


FEED_CODE_PATHS = feed_code_paths()
FEED_SOURCES = code_version.InstalledSources(FEED_CODE_PATHS)


def installed_feed_code_version(code_root: Path) -> str:
    """Hash the fixed feed sources and startup files in the installed copy."""
    return FEED_SOURCES.version(code_root)


def loaded_feed_code_version(code_root: Path) -> str:
    """Reject an installation that changes while the feed imports its modules."""
    if admission_code.admission_code_version(code_root / "scripts") != ADMISSION_VERSION_AT_IMPORT:
        return ""
    version = installed_feed_code_version(code_root)
    if code_version.changed_since(code_root, FEED_CODE_PATHS, FEED_IMPORT_STARTED_AT_NS):
        return ""
    return version


LOADED_FEED_CODE_VERSION = loaded_feed_code_version(installed.code_root)


GIB = 1024 ** 3
PROC = Path("/proc")
SYS_BLOCK = Path("/sys/block")
CGROUP = Path("/sys/fs/cgroup")
SWAP_NAMES = {
    "agents": "agent sessions ({count})", "apps": "other apps: {app}",
    "desktop": "desktop session", "system": "system services", "ci": "hana CI",
    "ungrouped": "Unclassified groups", "unattributed": "Not attributed", "total": "All swap used",
    "difference": "Reading difference", "smaller": "{count} smaller groups", "between": "between steps",
    "compiler": "compiler cache",
    "unavailable": "Swap is unreadable: {path}",
    "unattributed_detail": "Pool swap minus the named cgroup readings.",
    "difference_detail": "The named cgroup readings exceed the pool swap.",
    "host": "SwapTotal minus SwapFree from {path}",
    "recorded": "SwapTotal minus SwapFree in the recorded admission reading",
}
SwapCategory = Literal["agents", "desktop", "system", "ci", ""]
SWAP_OWNER_SLICES: dict[str, SwapCategory] = {"app-agents.slice": "agents", "session.slice": "desktop",
                                              "system.slice": "system", "hana.slice": "ci", "hana-ci.slice": "ci"}
SwapPool = Literal["outside", "builds_ci"]
SWAP_POOLS: tuple[SwapPool, ...] = ("outside", "builds_ci")
BUILDS_CI_SLICES = frozenset({"builds.slice", "hana.slice", "hana-ci.slice"})
SwapRowKind = Literal["owner", "ungrouped", "unattributed", "difference", "smaller", "total"]
SwapTitleKind = Literal["staff", "program"]


class MachineColors(TypedDict):
    natedev: str
    mac: str
    aws: str


class ThemeColors(TypedDict):
    remote_memory: str
    machines: MachineColors


class PageColors(TypedDict):
    light: ThemeColors
    dark: ThemeColors


@dataclass(frozen=True)
class FeedConfiguration:
    output_folder: Path
    interval_seconds: float
    history_days: int
    swap_rows: int
    report_refresh_seconds: int
    colors: PageColors
    other_rows: int
    token_dump_seconds: int
    stevie_program: Path


def read_configuration(settings: conf.ConfigRead | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT) -> FeedConfiguration:
    """Read the page settings from one configuration."""
    if isinstance(settings, conf.UseConfiguredValue):
        settings = conf.read("memory_feed")

    def color(key: str) -> str:
        value = settings.text(key)
        if not re.fullmatch(r"[0-9a-fA-F]{6}", value):
            raise ValueError(f"{key}: expected six hexadecimal digits")
        return "#" + value

    def theme(name: str) -> ThemeColors:
        return {"remote_memory": color(f"remote_memory_{name}"), "machines": {
            "natedev": color(f"machine_natedev_{name}"), "mac": color(f"machine_mac_{name}"),
            "aws": color(f"machine_aws_{name}")}}

    return FeedConfiguration(configured_output_folder(settings),
                             settings.number("interval_seconds"), settings.whole("history_days"),
                             settings.whole("swap_rows"), settings.whole("report_refresh_seconds"),
                             {"light": theme("light"), "dark": theme("dark")}, settings.whole("other_rows"),
                             settings.whole("token_dump_seconds"),
                             Path(os.path.expandvars(settings.text("stevie_program"))).expanduser())


class PageArguments(CodeRootArguments):
    once: bool = False
    command: Literal["feed", "link", "refresh-report"] = "feed"


def page_arguments(argv: Sequence[str]) -> PageArguments:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--once", action="store_true", help="Write one reading and exit.")
    _ = parser.add_argument("--code-root", type=Path, default=PageArguments.code_root,
                            help="Read the installed admission code from this repository.")
    commands = parser.add_subparsers(dest="command")
    _ = commands.add_parser("link", help="Print the build memory page link.")
    _ = commands.add_parser("refresh-report", help="Request a report refresh on the next feed cycle.")
    parser.set_defaults(command="feed")
    return parser.parse_args(argv, namespace=PageArguments())


def page_url() -> str:
    """Return the configured page URL without publishing a reading."""
    folder = configured_output_folder(conf.read("memory_feed")).resolve()
    page = folder / PAGE_NAME
    url = review_link.snapshot_url(review_link.review_root().resolve(), page)
    if not page.is_file():
        raise FileNotFoundError(f"Builds page is not available: {page}")
    return url


def page_link() -> int:
    """Print the configured page URL without publishing a reading."""
    try:
        url = page_url()
    except review_link.SNAPSHOT_ERRORS as error:
        print(f"Build page link: {error}")
        return 1
    print(url)
    return 0


@dataclass(frozen=True)
class _PageSection:
    """One Builds page section that a heading button opens in a dialog."""
    action: str
    icon: str
    label: str
    body: str
    title_markup: str = ""

    @property
    def title(self) -> str:
        # The dialog title is the button label unless the section gives its own title markup.
        return self.title_markup or self.label

    @property
    def dialog_id(self) -> str:
        return f"{self.action}-dialog"

    @property
    def title_id(self) -> str:
        return f"{self.action}-title"


_PAGE_SECTIONS = (
    _PageSection("builds-swap", "memory-stick", "Swap and memory pressure", """
<p class="pressure-reason" id="pressure-reason"></p>
<div class="gauges" id="gauges">
  <div class="gauge" data-tip="g-some"><span>Some tasks stall</span><div class="gt"><div class="gf" id="gf-some"></div><div class="gl" id="gl-some"></div><div class="amounts"><span class="bar-amount" id="gv-some" data-start="0"></span><span class="bar-amount limit-label" id="limit-some"></span></div></div></div>
  <div class="gauge" data-tip="g-full"><span>All tasks stall</span><div class="gt"><div class="gf" id="gf-full"></div><div class="gl" id="gl-full"></div><div class="amounts"><span class="bar-amount" id="gv-full" data-start="0"></span><span class="bar-amount limit-label" id="limit-full"></span></div></div></div>
  <div class="gauge" data-tip="g-swap"><span>Swap used <span class="num" id="swap-sum"></span></span><div class="gt"><div class="gf" id="gf-swap"></div><div class="amounts"><span class="bar-amount" id="gv-swap" data-start="0"></span></div></div></div>
</div>
<p class="swap-reserve" id="swap-reserve" data-tip="swap"></p>
<h3>Swap by group</h3>
<div class="swaprows" id="swaprows"></div>
""", title_markup='<span data-tip="swaphead">Swap and memory pressure</span>'),
    _PageSection("builds-costs", "chart-bar-decreasing", "Top 3 costs", """
<div id="report-top">
  <p class="report-window" id="cost-window"></p>
  <div id="top-costs">Reading…</div>
  <p class="report-window">Hours are summed over steps that run at the same time, so a day can pass 24 h.</p>
</div>
"""),
    _PageSection("builds-leftovers", "ghost", "Leftover processes", '<div id="leftover-rows">Reading…</div>'),
)


def _page_action_button(action: str, icon: str, label: str, dialog_id: str) -> str:
    # Stand-in until the newalways branch is on main: replace with page_frame.page_action_button
    # and the owner control's actions argument.
    escaped_label = html.escape(label, quote=True)
    return (f'<button type="button" class="page-action" data-page-action="{action}" aria-label="{escaped_label}" '
            + f'title="{escaped_label}" aria-haspopup="dialog" aria-controls="{dialog_id}">'
            + page_frame.icon_svg(icon) + '</button>')


class RunningTableRule(TypedDict):
    kinds: tuple[str, ...]
    flags: dict[str, tuple[str, ...]]


RUNNING_TABLE_RULE: RunningTableRule = {
    "kinds": ("cloud", "mac-build", "mac-unavailable"),
    "flags": {"guest_run": (), "guest_unconfirmed": (), "scaler_run": (),
              "assignment_target": (), "queued": ("ci",)},
}


def shown_in_running_table(row: Mapping[str, object]) -> bool:
    return row.get("kind") in RUNNING_TABLE_RULE["kinds"] or any(
        row.get(flag) and not any(row.get(exclusion) for exclusion in exclusions)
        for flag, exclusions in RUNNING_TABLE_RULE["flags"].items()
    )


def page_document(interval_seconds: float) -> str:
    """Fill the Builds page template: the frame, the section buttons and dialogs, and the refresh interval."""
    source = console_theme.with_theme(PAGE_SOURCE.read_text(encoding="utf-8"))
    actions = "".join(_page_action_button(section.action, section.icon, section.label, section.dialog_id)
                      for section in _PAGE_SECTIONS)
    # console_dialog adds the shared dialog style and script to each dialog; the page needs them once.
    dialogs = page_frame.CONSOLE_DIALOG_ASSETS + "".join(
        page_frame.console_dialog(section.dialog_id, section.title_id, section.title, section.body)
        .removeprefix(page_frame.CONSOLE_DIALOG_ASSETS) for section in _PAGE_SECTIONS)
    page = (page_frame.template(source, "Builds", "builds")
            .replace("__BUILDS_PAGE_ACTIONS__", actions).replace("__BUILDS_PAGE_DIALOGS__", dialogs)
            .replace("__RUNNING_TABLE_RULE__", json.dumps(RUNNING_TABLE_RULE))
            .replace("__SCHEDULED_RUN_LOG_PATH__", json.dumps(scheduled_runs.LOG_PATH))
            .replace("__MEMORY_FEED_INTERVAL_SECONDS__", json.dumps(interval_seconds)))
    # The Kill send uses the console held send, so the page needs heldFetch even with no New item dialog.
    # The Kill dialog reads the outcome of its sent words after a reload.
    held_send = f'<script>{page_frame.HELD_SEND_SCRIPT}{page_frame.SENT_WORDS_SCRIPT}</script>'
    return page.replace('</head>', staff_names.script({}) + held_send + page_frame.STUDIO_CARD_HOST + '</head>', 1)


page_html = page_document


def publish_page(configuration: FeedConfiguration) -> None:
    """Publish the repository page with the configured refresh interval."""
    page = page_document(configuration.interval_seconds)
    write_text_atomic(configuration.output_folder / PAGE_NAME, page, new_file_mode=0o644)


def gib(value: object) -> float:
    return float(value) / GIB if isinstance(value, (int, float)) else 0.0


def remote_pid(step: admission_records.RunningStep) -> int | admission_records.PidNotRecorded:
    """Return the queue pid, else the pid that the remote run reported."""
    use = step.remote_use
    if isinstance(step.pid, int) or not isinstance(use, remote_use.RemoteUse) or not isinstance(use.pid, int):
        return step.pid
    return use.pid


def remote_used(step: admission_records.RunningStep, unavailable: str) -> float | admission_records.RunUseUnavailable:
    """Return the memory use in GiB that the remote run reported, else the reason it is unavailable."""
    use = step.remote_use
    if isinstance(use, remote_use.RemoteUse) and isinstance(use.used, int):
        return gib(use.used)
    return admission_records.RunUseUnavailable(unavailable)


class GroupPart(TypedDict):
    who_parts: NotRequired[list[staff_names.NamePart]]
    started_at: float
    who: str
    pid: int | admission_records.PidNotRecorded
    gib: float
    age: str


class LeftoverProcess(TypedDict):
    pid: int | admission_records.PidNotRecorded
    program: ProcessName


class LeftoverScope(TypedDict):
    owner: str
    age: str
    used: float
    members: list[LeftoverProcess]


class CIRunnerServiceRam(TypedDict):
    name: str
    bytes: RamReading


class NoProgress(TypedDict):
    kind: Literal["NoProgress"]
    reason: str


class TokenWaitProgress(TypedDict):
    kind: Literal["TokenWaitProgress"]
    stage: str
    tokens: int
    memory_paused: NotRequired[Literal[True]]


class RowProgress(TypedDict):
    kind: Literal["RowProgress"]
    phase: Literal["building", "testing"]
    done: int
    total: int
    percent: float
    unit: Literal["modules", "units", "tests"]


class RoomRow(TypedDict):
    label: str
    gib: float


class HeadRoom(TypedDict):
    """The first waiter's queue cap, build use, reserve, and remaining memory."""
    # Why the queue cap is unavailable; empty when the rows show.
    unavailable: str
    rows: list[RoomRow]


class PageVerifyCall(TypedDict):
    verb: admission_records.VerifyVerb
    call: str
    position: int
    total: int
    step: str


class PageCommandList(TypedDict):
    """The values of one option that names many items, such as each --filter."""
    flag: str
    values: list[str]


class PageCommand(TypedDict):
    """The command of a step, in parts for the Step tooltip (nate, 12-01, List 1093)."""
    program: str
    verb: str
    packages: list[str]
    # Each other option with its value; the value is empty for a flag alone, and the flag is empty for a bare word.
    options: list[tuple[str, str]]
    lists: list[PageCommandList]


class CallNotes(TypedDict, total=False):
    verify: PageVerifyCall
    call: str
    command: PageCommand


CALL_VALUE_OPTIONS = parse.CARGO_VALUE_OPTIONS | frozenset({
    "-E", "--bench", "--bin", "--body", "--change-review", "--checkout", "--checkpoint", "--example",
    "--filter", "--filterset", "--main-checkout", "--main-repo", "--merge-branch",
    "--module", "--module-time-limit-s", "--phase", "--previous-checkpoint", "--production", "--repo",
    "--run-ignored", "--skip", "--ssh", "--test", "--test-threads", "--tree", "--type-dir", "--type-dirs",
    "--unit", "--unit-branch",
})
CALL_ID_OPTIONS = frozenset({"--run-id"})
# These options name many items; the Step tooltip shows their values as a list, also for one value.
CALL_LIST_OPTIONS = frozenset({"--filter", "--module", "--skip"})
CALL_PACKAGE_OPTIONS = frozenset({"-p", "--package"})
CALL_FLAG = re.compile(r"-{1,2}[a-zA-Z][\w-]*")
CALL_ID_FLAG = re.compile(r"(?:^|-)(?:ids?|uuids?|hash(?:es)?|sha(?:1|256)?)(?:-|$)")
CALL_ID_VALUE = re.compile(
    r"(?:sha(?:1|256):)?[0-9a-f]{7,}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


def short_call(call: str) -> str:
    """Show a compact call without repeated values or identifiers."""
    try:
        words = shlex.split(call)
    except ValueError:
        return ""
    return short_call_arguments(words)


def short_call_arguments(words: Sequence[str]) -> str:
    """Show each flag with at most one value."""
    groups: list[tuple[str, str, str | None]] = []
    flags: Counter[str] = Counter()
    value_options = verify_value_options() if words and words[0] == "verify" else CALL_VALUE_OPTIONS
    arguments = iter(words)
    for word in arguments:
        flag, equals, value = word.partition("=")
        if word == "--":
            groups.append((word, "", None))
        elif CALL_FLAG.fullmatch(flag):
            takes_value = flag in value_options or flag in CALL_ID_OPTIONS
            groups.append((flag, equals, value if equals else next(arguments, None) if takes_value else None))
            flags[flag] += 1
        else:
            groups.append(("", "", word))

    shown: list[str] = []
    counts: dict[str, str] = {}
    for flag, equals, value in groups:
        count = flags[flag]
        if count > 1:
            if flag in counts:
                continue
            name = flag.removeprefix("--")
            if flag.startswith("--") and name.isalpha():
                suffix = "" if name.endswith("s") else "es" if name.endswith(("ch", "sh", "x", "z")) else "s"
                counts[flag] = f"{count} {name}{suffix}"
            else:
                counts[flag] = f"{flag} ×{count}"
            continue
        if flag:
            shown.append(flag)
        if value is None:
            continue
        if value.startswith(("/", "~/")):
            value = value.removeprefix("~/").rstrip("/").rsplit("/", 1)[-1] or value
        if CALL_ID_FLAG.search(flag) or CALL_ID_VALUE.fullmatch(value):
            continue
        if equals:
            shown[-1] += equals + value
        else:
            shown.append(value)
    base = shlex.join(shown)
    return " · ".join(part for part in (base, *counts.values()) if part)


def command_parts(words: Sequence[str]) -> PageCommand:
    """Split a call into its program, verb, packages, options and lists of items."""
    program = Path(words[0]).name if words else ""
    rest = list(words[1:])
    verb = rest.pop(0) if rest and not rest[0].startswith("-") else ""
    value_options = verify_value_options() if program == "verify" else CALL_VALUE_OPTIONS
    pairs: list[tuple[str, str]] = []
    arguments = iter(rest)
    for word in arguments:
        if word == "--":
            # After "--" the list options still make lists; the other words stay together as one value.
            tail: list[str] = []
            for after in arguments:
                if after in CALL_LIST_OPTIONS:
                    pairs.append((after, next(arguments, "")))
                else:
                    tail.append(after)
            if tail:
                pairs.append(("--", shlex.join(tail)))
            break
        flag, equals, value = word.partition("=")
        if CALL_FLAG.fullmatch(flag):
            takes_value = flag in value_options or flag in CALL_ID_OPTIONS
            pairs.append((flag, value if equals else next(arguments, "") if takes_value else ""))
        else:
            pairs.append(("", word))
    counts = Counter(flag for flag, _ in pairs if flag)
    packages: list[str] = []
    options: list[tuple[str, str]] = []
    lists: dict[str, list[str]] = {}
    for flag, value in pairs:
        if flag in CALL_PACKAGE_OPTIONS or not flag and program == "verify":
            packages.append(value)
        elif flag in CALL_LIST_OPTIONS or counts[flag] > 1 and value:
            lists.setdefault(flag, []).append(value)
        elif counts[flag] > 1:
            # A repeated flag with no value shows once with its count.
            if (repeated := (f"{flag} ×{counts[flag]}", "")) not in options:
                options.append(repeated)
        else:
            options.append((flag, value))
    return {"program": program, "verb": verb, "packages": packages, "options": options,
            "lists": [{"flag": flag, "values": values} for flag, values in lists.items()]}


def build_command_words(argv: Sequence[str]) -> Sequence[str]:
    """Read the first Cargo or gate call in the recorded command."""
    copies = copies_run_command(argv)
    command = copies.arguments if isinstance(copies, CopiesRunCommand) else argv
    try:
        for program in command_programs(command):
            if arguments := build_call_arguments(program):
                return arguments
    except (ValueError, RecursionError):
        pass
    return ()


def build_command_call(argv: Sequence[str]) -> str:
    """Format the first Cargo or gate call in the recorded command."""
    return short_call_arguments(words) if (words := build_command_words(argv)) else ""


def recorded_process_words(pid: int, start: str) -> Sequence[str]:
    """Read the call only from the recorded process lifetime."""
    argv = live_process_arguments(PROC / str(pid), start)
    return build_command_words(argv) if isinstance(argv, list) else ()


def call_notes(verify: admission_records.VerifyStep, step: str, words: Sequence[str] = ()) -> CallNotes:
    """Use the recorded Verify call when it exists."""
    if isinstance(verify, admission_records.VerifyCall):
        notes: CallNotes = {"verify": {"verb": verify.verb, "call": short_call(verify.call),
                                       "position": verify.position, "total": verify.total, "step": step}}
        # The Step cell tooltip is the one place that shows the call, so a call that shlex cannot split splits at spaces.
        try:
            words = shlex.split(verify.call)
        except ValueError:
            words = verify.call.split()
        notes["command"] = command_parts(words)
        return notes
    return {"call": short_call_arguments(words), "command": command_parts(words)} if words else {}


class ConfirmedGuestRun(TypedDict):
    target: Literal["mac-linux"]
    attempt: str


class ScalerRun(TypedDict):
    """The queue assigned the run to this scaler target."""
    target: str


class RunningSpotPrice(TypedDict):
    usd_per_hour: str
    source: str
    zone: str


class RunningDownload(TypedDict):
    """The input files of a GPU run and the price to bring them to its machine."""
    size_bytes: int
    usd: str


class RunningLaunch(TypedDict):
    launch_id: str
    elapsed_seconds: NotRequired[float]


class TrialWaitDetail(TypedDict):
    kind: Literal["text", "path"]
    text: str


class RunningTrialWait(TypedDict):
    text: str
    hover_text: str
    details: list[TrialWaitDetail]


@dataclass(frozen=True)
class GpuInputLockWait:
    holder_text: str
    region: str
    key: str
    waiter_path: Path
    holder_path: Path


@dataclass(frozen=True)
class GpuCapacityWait:
    round_number: int
    outcome: str
    receipt: Path


@dataclass(frozen=True)
class NoGpuTrialWait:
    """The record does not show a current wait."""


def gpu_lock_process_is_live(row: dict[str, object]) -> bool:
    pid = ledger.nonnegative_integer(row, "pid")
    start = ledger.text(row, "start")
    return pid > 0 and process_start.process_start(pid) == process_start.Started(start)


type AwsMachineKind = Literal["cpu", "gpu"]
type AwsMachineKindReading = AwsMachineKind | Literal["unavailable"]


def hana_command_machine_kind(constraints: placement.PlacementConstraints) -> AwsMachineKindReading:
    """Use the Spot class that Hana placement selects for the submitted command."""
    kind = constraints.command_kind
    if not isinstance(kind, str):
        return "unavailable"
    cargo = gpu_cargo_command(kind, constraints.command)
    if not isinstance(cargo, GpuCargoCommand):
        return "unavailable"
    return "cpu" if cargo.standard_spot else "gpu"


class RunningMachineFields(TypedDict):
    machine_name: NotRequired[str]
    machine_place: NotRequired[str]
    machine_kind: NotRequired[AwsMachineKind]
    # The AWS region from the launch record or the run's report.
    aws_region: NotRequired[str]
    launch: NotRequired[RunningLaunch]
    spot_price: NotRequired[RunningSpotPrice]
    download: NotRequired[RunningDownload]
    trial_wait: NotRequired[RunningTrialWait]


class RowQueueNotes(CallNotes):
    caller: NotRequired[str]
    owner_text: NotRequired[str]
    name_parts: NotRequired[list[staff_names.NamePart]]
    detail_parts: NotRequired[list[staff_names.NamePart]]
    because_parts: NotRequired[list[staff_names.NamePart]]
    key: NotRequired[str]
    merge_group: NotRequired[MergeGroup]
    about: NotRequired[str]
    changes: NotRequired[str]
    # True on the step the queue admits next; only that step shows its room.
    first_in_line: NotRequired[bool]
    head_room: NotRequired[HeadRoom]
    approved_move: NotRequired[ApprovedMoveNote]
    ci_label: NotRequired[str]
    runs_on: NotRequired[str]
    because: NotRequired[str]
    mac_text: NotRequired[str]
    targets: NotRequired[list[str]]
    target_providers: NotRequired[dict[str, placement.PlacementProvider]]
    guest_run: NotRequired[ConfirmedGuestRun]
    # The gate consumed its permission and the queue has no matching start report.
    guest_unconfirmed: NotRequired[Literal["starting", "not confirmed"]]
    scaler_run: NotRequired[ScalerRun]
    mac_state: NotRequired[str]
    runner: NotRequired[unit_labels.Runner]
    worker: NotRequired[str]


class PageOwnerLabels(TypedDict):
    caller: NotRequired[str]
    owner_text: str
    showrunner: str
    unit: str
    ci_label: str
    runner: unit_labels.Runner
    worker: str


# The target names that the page shows.
LOCAL_TARGET = "natedev"
MAC_TARGET = "mac"
EC2_INSTANCE_TYPE = re.compile(r"[a-z0-9-]+\.(?:nano|micro|small|medium|large|[0-9]*xlarge|metal(?:-[0-9]+xl)?)")


def local_machine_places(registry: conf.ConfigRead) -> dict[str, str]:
    """Read the places to show for local machines in the Running table."""
    places: dict[str, str] = {}
    for target in (LOCAL_TARGET, MAC_TARGET):
        try:
            place = registry.value(f"place.{target}", str, default="", allow_blank=True)
        except conf.Unusable:
            continue
        if place:
            places[target] = place
    return places


@dataclass(frozen=True)
class AdmissionStateUnavailable:
    """The saved queue assignments are unavailable."""


@lru_cache(maxsize=1)
def running_cost_state(admission: Path, _stamp: conf.ConfigurationStamp
                       ) -> admission_state.ServiceState | AdmissionStateUnavailable:
    """Read the saved assignments for this version of the queue state."""
    try:
        return admission_state.read_state_without_replies(admission)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return AdmissionStateUnavailable()


@lru_cache(maxsize=1)
def running_cost_bookings(directory: Path, _stamp: conf.ConfigurationStamp) -> tuple[ledger.GateReservation, ...]:
    """Read open bookings for this version of the cost ledger."""
    return tuple(row for row in ledger.CostLedger(directory).read_open_gate_evidence().gate_reservations
                 if isinstance(row.state, (ledger.GateLaunchPending, ledger.GateRunning)))


@lru_cache(maxsize=1)
def gpu_runner_parser() -> argparse.ArgumentParser:
    return build_targets.parser()


def gpu_runner_type(holder: placement.ClaimHolderIdentity) -> str:
    """Read the GPU runner type from the recorded process lifetime."""
    try:
        argv = read_proc_text(PROC / str(holder.pid) / "cmdline").removesuffix("\0").split("\0")
    except OSError:
        return ""
    if process_start.proc_table_start(holder.pid, PROC) != process_start.Started(holder.start_time):
        return ""
    for index, word in enumerate(argv[:-1]):
        if Path(word).name == "build_targets.py" and argv[index + 1] == "run-hana-gpu":
            with redirect_stderr(io.StringIO()):
                try:
                    args = gpu_runner_parser().parse_args(argv[index + 1:], namespace=build_targets.CliArguments())
                except SystemExit:
                    return ""
            return args.box_type.strip()
    return ""


@dataclass(frozen=True)
class RunningAwsPrices:
    """Read machine and price evidence for one queue reading."""
    admission: Path
    now: float
    read_at: float

    @cached_property
    def state(self) -> admission_state.ServiceState | AdmissionStateUnavailable:
        stamp = conf.file_stamp(self.admission / "state.json")
        if not isinstance(stamp, conf.ConfigurationStamp):
            return AdmissionStateUnavailable()
        return running_cost_state(self.admission, stamp)

    @cached_property
    def directory(self) -> Path:
        return target_config.ssh_target_state_directory("aws").resolve()

    @cached_property
    def bookings(self) -> tuple[ledger.GateReservation, ...]:
        stamp = conf.file_stamp(ledger.CostLedger(self.directory).path)
        if not isinstance(stamp, conf.ConfigurationStamp):
            return ()
        try:
            return running_cost_bookings(self.directory, stamp)
        except (OSError, ValueError, RecursionError):
            return ()

    def assignment(self, step: admission_records.RunningStep, target: str,
                   provider: Literal["scaler", "ssh"]
                   ) -> tuple[admission_records.SavedPlacementAssignment, wire.PlacementRequest] | None:
        run = step.owner_run
        if not isinstance(state := self.state, admission_state.ServiceState):
            return None
        if key := step.assignment_key:
            saved = state.assignments.get(key)
            if saved is None or not isinstance(saved.state, placement.CurrentAssignment):
                return None
            assignment = saved.assignment
            if (state.current_assignments.get(assignment.episode) != key
                    or assignment.destination.target != target or assignment.destination.provider != provider):
                return None
            request = state.placement_requests.get(assignment.episode)
            return (saved, request) if request is not None else None
        claim = step.remote_claim
        if is_box_target(target) and isinstance(claim, placement.ProviderClaimReference):
            key = state.current_assignments.get(claim.episode, "")
            saved = state.assignments.get(key)
            request = state.placement_requests.get(claim.episode)
            if (saved is not None and request is not None and saved.provider == claim
                    and saved.assignment.destination.target == target):
                return saved, request
            return None
        if isinstance(run, LiveBuildRun):
            owner = wire.RunIdentity(run.pid, run.start_time)
        elif is_box_target(target):
            owner = wire.NO_RUN
        else:
            return None
        matches: list[tuple[admission_records.SavedPlacementAssignment, wire.PlacementRequest]] = []
        for episode, key in state.current_assignments.items():
            saved = state.assignments[key]
            request = state.placement_requests.get(episode)
            destination = saved.assignment.destination
            # The consumed time rejects a queue view from an earlier assignment of the same run.
            if (request is not None and request.run == owner and destination.provider == provider
                    and destination.target == target and destination.host == step.assignment_host
                    and (request.identity.session_id or claim_state.session_id(request.constraints.session)) == step.session_id
                    and (request.identity.step or request.profile.step) == step.step
                    and (request.identity.folder or request.profile.worktree) == step.folder
                    and (isinstance(owner, wire.RunIdentity) or request.identity.verify == step.verify)
                    and (isinstance(saved.permission, placement.PermissionConsumed)
                         and saved.permission.consumed_at == step.started_at
                         or is_box_target(target) and isinstance(saved.permission, placement.PermissionAvailable)
                         and step.started_at == 0)):
                matches.append((saved, request))
        return matches[0] if len(matches) == 1 else None

    @cached_property
    def cloud_configuration(self) -> conf.ConfigRead:
        return conf.read_or_repository("cloud_gate")

    @cached_property
    def hana_machine_kinds(self) -> dict[str, AwsMachineKind]:
        settings = self.cloud_configuration
        kinds: dict[str, AwsMachineKind] = {}
        try:
            for size in hana_cpu_spot_caps(settings):
                kinds[size] = "cpu"
        except ValueError:
            pass
        try:
            for size in machines.listed("gpu", settings):
                kinds[size] = "gpu"
        except conf.Unusable:
            pass
        return kinds

    @cached_property
    def placement_by_move_id(self) -> dict[str, admission_state.WaiterPlace]:
        if not isinstance(state := self.state, admission_state.ServiceState):
            return {}
        return {place.move_id: place for place in state.places.values() if place.move_id}

    def waiting_hana_kind(self, waiter: admission_records.WaitingStep, move_id: str) -> AwsMachineKindReading:
        state = self.state
        place = self.placement_by_move_id.get(move_id)
        if (not isinstance(state, admission_state.ServiceState) or place is None
                or (place.owner.pid, place.since) != (waiter.pid, waiter.since)):
            return "unavailable"
        request = state.placement_requests.get(place.episode)
        if request is None or request.identity.verify != waiter.verify:
            return "unavailable"
        return hana_command_machine_kind(request.constraints)

    def hana_kind_fields(self, reported_type: str, command_kind: AwsMachineKindReading = "unavailable"
                         ) -> RunningMachineFields:
        """Use the command kind until the provider reports an instance type."""
        kind = self.hana_machine_kinds.get(reported_type) if reported_type else command_kind
        if kind is None or kind == "unavailable":
            return {}
        return {"machine_kind": kind}

    @cached_property
    def default_gate_types(self) -> tuple[str, ...]:
        try:
            return tuple(dict.fromkeys(default_gate_types(self.cloud_configuration)))
        except conf.Unusable:
            return ()

    @cached_property
    def deployed_gate_variants(self) -> tuple[run_cost.GateLaunchVariant, ...]:
        try:
            return run_cost.read_deployed_gate_variants(self.directory, self.default_gate_types, "")
        except RecursionError:
            return ()

    def requested_gate(self, command: Sequence[str]) -> RunningMachineFields:
        if not command:
            return {}
        pin = command_pin(command)
        if isinstance(pin.box_type, Pinned):
            return {"machine_name": pin.box_type.value}
        types = self.default_gate_types
        if len(types) > 1:
            types = tuple(dict.fromkeys(row.instance_type for row in self.deployed_gate_variants if pin.admits(row)))
        return {"machine_name": types[0]} if len(types) == 1 else {}

    def scaler(self, step: admission_records.RunningStep, target: str) -> RunningMachineFields:
        match = self.assignment(step, target, "scaler")
        if match is None:
            return {}
        saved, request = match
        claim = placement.assigned_claim_reference(saved.assignment)
        journal = gate_dispatch.GateDispatchJournal(self.admission / f"aws-gate-{claim.claim_id}.json")
        try:
            dispatch = journal.read()
        except (OSError, ValueError, KeyError, TypeError):
            return self.requested_gate(request.constraints.command)
        if (dispatch.state == "prelaunch" and dispatch.binding.claim == claim
                and dispatch.holder == saved.holder and dispatch.folders
                and (fields := self.gate_box(dispatch.folders[-1], dispatch.binding.directory))):
            return fields
        return self.requested_gate(request.constraints.command)

    @cached_property
    def gpu_trials(self) -> dict[str, RunningMachineFields]:
        return {}

    @cached_property
    def gpu_input_holder_text_by_path(self) -> dict[Path, str]:
        return {}

    def gpu(self, step: admission_records.RunningStep, zone: tzinfo) -> RunningMachineFields:
        kind_fields: RunningMachineFields = {}
        match = self.assignment(step, "hana-gpu", "ssh")
        if match is not None:
            saved, request = match
            command_kind = hana_command_machine_kind(request.constraints)
            claim = placement.assigned_claim_reference(saved.assignment)
            trial = aws_config.gpu_trial_root() / claim.claim_id
            fields = self.gpu_trials.get(claim.claim_id)
            if fields is None:
                fields = self.gpu_trial_fields(trial, claim.claim_id, command_kind, zone)
                self.gpu_trials[claim.claim_id] = fields
            if "machine_name" in fields:
                return fields
            kind_fields = {**fields, **self.hana_kind_fields("", command_kind)}
            try:
                request = gpu_trial_records.read_json(trial / "request.json")
                sizes = gpu_trial_records.string_list(ledger.mapping(request.get("hana_nextest")).get("instance_types"))
                size, = sizes
                if EC2_INSTANCE_TYPE.fullmatch(size):
                    return {**kind_fields, "machine_name": size}
            except (OSError, ValueError, RecursionError):
                pass
            if isinstance(saved.holder, placement.ClaimHolderIdentity) and (size := gpu_runner_type(saved.holder)):
                return {**kind_fields, "machine_name": size}

        if isinstance(step.verify, admission_records.VerifyCall):
            try:
                call = command_parts(shlex.split(step.verify.call))
            except ValueError:
                return kind_fields
            for option in call["lists"]:
                if option["flag"] == BOX_TYPE_FLAG:
                    return {**kind_fields, "machine_name": option["values"][-1]}
            for flag, size in call["options"]:
                if flag == BOX_TYPE_FLAG:
                    return {**kind_fields, "machine_name": size}
        return kind_fields

    def gpu_holder_text(self, path: Path, region: str, key: str, zone: tzinfo) -> str:
        try:
            row = gpu_trial_records.read_json(path)
            if row.get("region") == region and row.get("key") == key and gpu_lock_process_is_live(row):
                since = datetime.fromtimestamp(ledger.instant(row, "since"), zone)
                action = ledger.text(row, "action")
                if action in ("copy", "upload", "setup"):
                    return f'trial {ledger.text(row, "trial")} ({action} since {since:%H:%M})'
        except (OSError, ValueError, OverflowError, RecursionError):
            pass
        return "an unknown holder"

    def gpu_input_wait(self, trial: Path, zone: tzinfo) -> GpuInputLockWait | NoGpuTrialWait:
        waiter = trial / "input-wait.json"
        try:
            row = gpu_trial_records.read_json(waiter)
            region, key = ledger.text(row, "region"), ledger.text(row, "key")
            if not gpu_lock_process_is_live(row):
                return NoGpuTrialWait()
        except (OSError, ValueError, RecursionError):
            return NoGpuTrialWait()
        name = hashlib.sha256(f"{region}\0{key}".encode()).hexdigest()
        holder = self.directory / "gpu-size-trial" / "input-locks" / f"{name}.holder"
        holder_text = self.gpu_input_holder_text_by_path.get(holder)
        if holder_text is None:
            holder_text = self.gpu_holder_text(holder, region, key, zone)
            self.gpu_input_holder_text_by_path[holder] = holder_text
        return GpuInputLockWait(holder_text, region, key, waiter, holder)

    def gpu_capacity_wait(self, trial: Path, claim_id: str, online: dict[str, object]) -> GpuCapacityWait | NoGpuTrialWait:
        try:
            deadline = min(ledger.instant(online, "stop_at"), ledger.instant(online, "capacity_retry_at"))
            number = ledger.nonnegative_integer(online, "capacity_round")
            if deadline <= self.now or number == 0:
                return NoGpuTrialWait()
            path = trial / f"capacity-round-{number}.json"
            receipt = gpu_trial_records.read_json(path)
            outcome = ledger.text(receipt, "outcome")
            if (ledger.nonnegative_integer(receipt, "round") != number
                    or outcome in ("stop time reached", "budget stop", "launched")):
                return NoGpuTrialWait()
        except (OSError, ValueError, RecursionError):
            return NoGpuTrialWait()
        if self.running_gpu_bookings(claim_id):
            return NoGpuTrialWait()
        return GpuCapacityWait(number, outcome, path)

    def running_gpu_bookings(self, claim_id: str) -> tuple[ledger.GateReservation, ...]:
        return tuple(row for row in self.bookings if isinstance(row.state, ledger.GateRunning)
                     and isinstance(row.trial, ledger.GateTrialBudget) and row.trial.trial_id == claim_id)

    def gpu_trial_fields(self, trial: Path, claim_id: str, command_kind: AwsMachineKindReading,
                         zone: tzinfo) -> RunningMachineFields:
        fields: RunningMachineFields = {}
        wait = self.gpu_input_wait(trial, zone)
        try:
            online = gpu_trial_records.read_json(trial / "online.json")
        except FileNotFoundError:
            bookings = self.running_gpu_bookings(claim_id)
            if len(bookings) == 1:
                booking = bookings[0]
                fields.update(self.gpu_box_fields(trial, claim_id, booking.instance_type, booking.attempt,
                                                  command_kind, fallback=booking))
        except (OSError, ValueError, RecursionError):
            pass
        else:
            if online.get("trial") == claim_id:
                try:
                    size, = gpu_trial_records.string_list(online.get("types"))
                    attempt = gpu_trial_records.online_gpu_attempt_id(online, size)
                    fields.update(self.gpu_box_fields(trial, claim_id, size, attempt, command_kind))
                except (ValueError, KeyError, TypeError, RecursionError):
                    pass
                if isinstance(wait, NoGpuTrialWait) and "launch" not in fields and "capacity_retry_at" in online:
                    wait = self.gpu_capacity_wait(trial, claim_id, online)
        match wait:
            case GpuInputLockWait():
                fields["trial_wait"] = {
                    "text": f"waits for {wait.holder_text}",
                    "hover_text": wait.holder_text,
                    "details": [
                        {"kind": "text", "text": wait.region},
                        {"kind": "text", "text": wait.key},
                        {"kind": "path", "text": str(wait.waiter_path)},
                        {"kind": "path", "text": str(wait.holder_path)},
                    ],
                }
            case GpuCapacityWait():
                text = f"GPU capacity round {wait.round_number}: {wait.outcome}"
                fields["trial_wait"] = {
                    "text": text, "hover_text": text,
                    "details": [{"kind": "path", "text": str(wait.receipt)}],
                }
            case NoGpuTrialWait():
                pass
        return fields

    def gpu_box_fields(self, trial: Path, claim_id: str, size: str, attempt: str, command_kind: AwsMachineKindReading,
                       *, fallback: ledger.GateReservation | None = None) -> RunningMachineFields:
        """Read the selected box's launch and price."""
        try:
            if not EC2_INSTANCE_TYPE.fullmatch(size):
                return {}
            box = gpu_trial_records.gpu_box(trial, claim_id, size, attempt)
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return {}

        fields: RunningMachineFields = {"machine_name": size}
        reported_type = size if fallback is not None else ""
        try:
            launch = gpu_trial_records.read_json(box / "launch.json")
            region = ledger.text(launch, "region")
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return {**fields, **self.hana_kind_fields(reported_type, command_kind)}
        instance = launch.get("instance")
        if fallback is not None:
            if (not isinstance(fallback.state, ledger.GateRunning) or region != fallback.region
                    or instance and instance != fallback.state.instance_id):
                return {**fields, **self.hana_kind_fields(reported_type, command_kind)}
            instance = fallback.state.instance_id
        if not isinstance(instance, str) or not instance:
            instance = next((row.state.instance_id for row in self.bookings
                if isinstance(row.state, ledger.GateRunning) and row.attempt == attempt
                and row.region == region and isinstance(row.trial, ledger.GateTrialBudget)
                and row.trial.trial_id == claim_id), "")
        if instance:
            fields["launch"] = self.launch_timing(region, instance, launch.get("launched_at"))
            if isinstance(launched_size := launch.get("instance_type"), str) and EC2_INSTANCE_TYPE.fullmatch(launched_size):
                fields["machine_name"] = launched_size
            reported_type = fields["machine_name"]
        fields.update(self.hana_kind_fields(reported_type, command_kind))
        with suppress(OSError, ValueError, KeyError, TypeError, ArithmeticError, RecursionError):
            download = ledger.mapping(gpu_trial_records.read_json(box / "request.json").get("download"))
            fields["download"] = {"size_bytes": ledger.nonnegative_integer(download, "size_bytes"),
                                  "usd": format(money(ledger.text(download, "usd")), "f")}
        try:
            price = ledger.mapping(launch.get("spot_price"))
            rate = money(str(price.get("usd_per_hour")))
            zone = ledger.text(price, "zone")
        except (ValueError, ArithmeticError):
            return fields
        fields["spot_price"] = {"usd_per_hour": format(rate.normalize(), "f"),
                                "source": ledger.SAVED_SPOT_PRICE, "zone": zone}
        return fields

    def legacy(self, cloud: wire.CloudRow, command: Sequence[str]) -> RunningMachineFields:
        if not isinstance(state := self.state, admission_state.ServiceState):
            return self.requested_gate(command)
        sidecars = {row.sidecar for row in state.reservations.values()
                    if isinstance(row.place, wire.CloudPlace) and row.owner == cloud.owner and row.sidecar}
        if len(sidecars) != 1:
            return self.requested_gate(command)
        workers: list[tuple[Path, str]] = []
        for row in self.bookings:
            if (row.placement_claim or not isinstance(row.owner, ledger.GateWorkerOwner)
                    or not isinstance(row.state, (ledger.GateLaunchPending, ledger.GateRunning))):
                continue
            argv = live_process_arguments(PROC / str(row.owner.pid), row.owner.start)
            if not isinstance(argv, list) or "--sidecar" not in argv or "--worker" not in argv:
                continue
            sidecar = argv[argv.index("--sidecar") + 1:][:1]
            folder = argv[argv.index("--worker") + 1:][:1]
            if sidecar and sidecar[0] in sidecars and folder == [row.owner.folder]:
                instance = row.state.instance_id if isinstance(row.state, ledger.GateRunning) else ""
                workers.append((Path(row.owner.folder), instance))
        if len(workers) == 1:
            folder, instance = workers[0]
            if fields := self.gate_box(folder, self.directory, expected_instance=instance):
                return fields
        return self.requested_gate(command)

    def gate_box(self, folder: Path, directory: Path, *, expected_instance: str = "") -> RunningMachineFields:
        try:
            outcome_path = folder / "outcome.json"
            if outcome_path.is_file():
                outcome = ledger.mapping(cast(object, json.loads(outcome_path.read_text())))
                if outcome.get("status") != "pending":
                    return {}
            launch = ledger.mapping(cast(object, json.loads((folder / "launch.json").read_text())))
            if not launch.get("instance") and not expected_instance:
                if "arguments" in launch:
                    size = ledger.text(ledger.mapping(launch["arguments"]), "InstanceType")
                else:
                    variants = ledger.rows(launch, "variants")
                    size = ledger.text(variants[ledger.nonnegative_integer(launch, "variant")], "instance_type")
                return {"machine_name": size}
            instance = ledger.text(launch, "instance")
            if not instance or expected_instance and expected_instance != instance:
                return {}
            size = ledger.text(ledger.mapping(launch["arguments"]), "InstanceType")
            region, zone = ledger.text(launch, "region"), ledger.text(launch, "zone")
        except (OSError, ValueError, KeyError, IndexError, TypeError, RecursionError):
            return {}
        fields: RunningMachineFields = {"machine_name": size} if size else {}
        if not region:
            return fields
        fields["aws_region"] = region
        fields["launch"] = self.launch_timing(region, instance, launch.get("launched_at"))
        rate = self.zone_prices(directory).get((region, size, zone))
        if rate is not None:
            fields["spot_price"] = {"usd_per_hour": format(rate.normalize(), "f"),
                                    "source": ledger.SAVED_SPOT_PRICE, "zone": zone}
        return fields

    def launch_timing(self, region: str, instance: str, launched_at: object) -> RunningLaunch:
        launch_id = hashlib.sha256(f"{region}:{instance}".encode()).hexdigest()[:24]
        timing: RunningLaunch = {"launch_id": launch_id}
        if isinstance(launched_at, (int, float)) and not isinstance(launched_at, bool) and 0 < launched_at < float("inf"):
            if launched_at <= self.now + self.launch_clock_tolerance:
                timing["elapsed_seconds"] = self.read_at - min(self.read_at, launched_at)
        return timing

    @cached_property
    def launch_clock_tolerance(self) -> int:
        return conf.read_or_repository("build_queue").whole("aws_launch_clock_tolerance_seconds")

    @cached_property
    def max_price_age(self) -> int:
        return conf.read_or_repository("aws_target").whole("price_max_age_seconds")

    @lru_cache(maxsize=1)
    def zone_prices(self, directory: Path) -> dict[tuple[str, str, str], Decimal]:
        try:
            return run_cost.current_zone_prices(directory, self.now, self.max_price_age)
        except (OSError, ValueError, KeyError):
            return {}


@dataclass(frozen=True)
class RunsOn:
    """The machines that can take the step and the recorded reason for a restriction."""

    targets: tuple[str, ...]
    reason: str = ""
    # The machines of the step that are off or do not answer.
    off: tuple[str, ...] = ()

    def text(self) -> str:
        """Name the machines that can take the step, without the reason (nate, L2918: no "only")."""
        return " or ".join(self.targets)


TARGET_NO_ANSWER = "the target does not answer"


class WaitingRestriction(Enum):
    OFF = auto()
    NO_ANSWER = auto()
    OTHER = auto()


def waiting_restriction(reason: str) -> WaitingRestriction:
    """The service publishes some placement codes as display text."""
    words = placement.candidate_reason_words(reason)
    text = placement.PLACEMENT_REASON_TEXT
    if words in (text["off"], text["mac_linux_off"], placement.CLOUD_GATE_OFF_REASON):
        return WaitingRestriction.OFF
    if words in (TARGET_NO_ANSWER, "unreachable", "backoff", text["mac_linux_backoff"], text[placement.MAC_LINUX_NO_ANSWER],
                 placement.MAC_OUTAGE_WAIT):
        return WaitingRestriction.NO_ANSWER
    return WaitingRestriction.OTHER


@dataclass(frozen=True)
class WaitingMachines:
    """Use one switch and probe reading for all waiting rows."""

    switches: Mapping[str, limits_view.TargetSwitch]
    probes: Mapping[str, WaitingRestriction]
    gate_scalers: tuple[str, ...]

    def switch_value(self, name: str) -> Literal["on", "off", "unknown"]:
        """One enabled scaler can take a gate. Every scaler must be off to disable the label."""
        names = self.gate_scalers if name == placement.SCALER_GATE_REASON_LABEL else (name,)
        switches = (self.switches.get(target) for target in names)
        values = {switch.value if switch else None for switch in switches}
        if "on" in values:
            return "on"
        return "off" if values == {"off"} else "unknown"

    def restriction(self, name: str, saved: str = "") -> str:
        value = self.switch_value(name)
        probe = self.probes.get(name)
        prior = waiting_restriction(saved)
        if value == "off" or (value != "on" and probe is WaitingRestriction.OFF):
            return "off"
        if prior is WaitingRestriction.NO_ANSWER:
            return TARGET_NO_ANSWER if saved == "unreachable" else saved
        if probe is WaitingRestriction.NO_ANSWER:
            return TARGET_NO_ANSWER
        if prior is WaitingRestriction.OFF and value != "on":
            return saved
        return ""

    def display_step(self, waiter: admission_records.WaitingStep) -> tuple[admission_records.WaitingStep, dict[str, str]]:
        """Update the display copy and keep the reason for each omitted machine."""
        excluded: dict[str, str] = {}
        cause = waiter.reason
        if isinstance(cause, placement.AllTargetsExcluded):
            for item in cause.exclusions:
                if reason := self.restriction(item.target, item.reason):
                    excluded[item.target] = reason
        candidates: list[placement.CandidateEligibility] = []
        for candidate in waiter.placement_candidates:
            name = candidate.destination.target
            state = candidate.eligibility
            if isinstance(state, placement.FixedExclusion):
                excluded[name] = state.reason
            else:
                saved = "" if isinstance(state, placement.AllowedHost) else state.reason
                reason = self.restriction(name, saved)
                excluded[name] = reason
                if reason:
                    candidate = replace(candidate, eligibility=placement.TemporaryExclusion(reason))
                elif (waiting_restriction(saved) is WaitingRestriction.OFF
                      or (saved == gate_targets.AWS_FIRST_REASON and self.restriction(placement.SCALER_GATE_REASON_LABEL))):
                    candidate = replace(candidate, eligibility=placement.AllowedHost())
            candidates.append(candidate)
        current = tuple(candidates)
        if current != waiter.placement_candidates:
            if isinstance(cause, placement.AllTargetsExcluded):
                cause = placement.all_targets_excluded(current) or admission_records.MachineChoiceWait()
            waiter = replace(waiter, placement_candidates=current, reason=cause)
        if (isinstance(waiter.aws_gate_refusal, admission_records.AwsGateOff)
                and self.switch_value(placement.SCALER_GATE_REASON_LABEL) == "on"):
            waiter = replace(waiter, aws_gate_refusal=admission_records.NoAwsGateRefusal())
        return waiter, excluded

    def available(self, names: Sequence[str], excluded: Mapping[str, str]) -> RunsOn:
        """Keep a place for a capacity wait or a hold. A machine that can never take the step is not in the off list."""
        kept: list[str] = []
        reasons: list[str] = []
        off: list[str] = []
        # A permission with no effect names the Mac, which is not in the names of the step (List 6427).
        without_place = (name for name, reason in excluded.items() if reason == placement.MAC_PERMISSION_WITHOUT_PLACE)
        for name in dict.fromkeys((*names, *without_place)):
            reason = excluded.get(name) or self.restriction(name)
            if reason:
                reasons.append(f"{name}: {placement.candidate_reason_words(reason)}")
                if waiting_restriction(reason) is not WaitingRestriction.OTHER:
                    off.append(name)
            else:
                kept.append(name)
        return RunsOn(tuple(kept), " · ".join(reasons), tuple(off))

    def off_targets(self) -> list[str]:
        """The machines that are off or do not answer, for the page legend."""
        names = dict.fromkeys((*self.switches, *self.probes, placement.SCALER_GATE_REASON_LABEL))
        return [name for name in names if self.restriction(name)]


def waiting_machines(switches: Mapping[str, limits_view.TargetSwitch], snapshots: target_availability.Snapshots,
                     registry: conf.ConfigRead) -> WaitingMachines:
    probes: dict[str, WaitingRestriction] = {}
    if not isinstance(snapshots, target_availability.SnapshotsUnreadable):
        for snapshot in snapshots:
            if (isinstance(snapshot.backoff, eligibility.ActiveBackoff)
                    or any(isinstance(state, targets.Unreachable) for state in snapshot.states)):
                probes[snapshot.target.name] = WaitingRestriction.NO_ANSWER
            elif any(isinstance(state, targets.SwitchedOff) for state in snapshot.states):
                probes[snapshot.target.name] = WaitingRestriction.OFF
    try:
        scalers = tuple(target.name for target in gate_targets.gate_scalers(registry))
    except (OSError, conf.Unusable):
        scalers = ()
    return WaitingMachines(switches, probes, scalers)


def local_runs_on(mac: target_availability.TargetFit | target_availability.NoMacTarget) -> RunsOn:
    """The targets that can take a natedev queue step now: natedev, and the Mac when its routes allow it."""
    if isinstance(mac, target_availability.Allowed):
        return RunsOn((LOCAL_TARGET, MAC_TARGET))
    if isinstance(mac, target_availability.FitUnreadable):
        return RunsOn((LOCAL_TARGET,), "Mac state unknown")
    return RunsOn((LOCAL_TARGET,))


def step_runs_on(route: target_config.StepRoute, routes: target_availability.MacRoutes, step: str, folder: str,
                 package: str | admission_records.PackageNotRecorded, *,
                 candidates: Sequence[placement.CandidateEligibility] = ()) -> RunsOn:
    """The targets that can take a queue step: the queue's candidates, else the route and the Mac routes."""
    if named := placement.candidate_runs_on(candidates):
        return RunsOn(named, route.reason if isinstance(route, target_config.LocalRequired) else "")
    if isinstance(route, target_config.LocalRequired):
        return RunsOn((LOCAL_TARGET,), route.reason)
    if isinstance(route, target_config.PinnedTarget):
        return RunsOn((route.target,))
    if isinstance(route, target_config.MacOnly):
        return RunsOn((MAC_TARGET,))
    return local_runs_on(routes.route_fit(route, step, folder, package))


class TargetNotes(TypedDict):
    mac_text: str
    runs_on: str
    targets: list[str]
    # The machines of a waiting step when each of them is off or does not answer (nate, L2918).
    off_targets: NotRequired[list[str]]
    target_providers: NotRequired[dict[str, placement.PlacementProvider]]
    because: NotRequired[str]
    mac_state: NotRequired[str]
    because_parts: NotRequired[list[staff_names.NamePart]]


def unit_name(unit: str) -> str:
    """Return an empty name when the unit is absent."""
    return "" if unit in ("", "—", unit_labels.OWNER_NOT_RECORDED) else unit


def target_notes(route: target_config.StepRoute, routes: target_availability.MacRoutes, step: str, folder: str,
                 package: str | admission_records.PackageNotRecorded, *,
                 candidates: Sequence[placement.CandidateEligibility] = (), waiting_session: str = "") -> TargetNotes:
    """State the route reason once and name any Mac hold."""
    runs_on = step_runs_on(route, routes, step, folder, package, candidates=candidates)
    route_excludes_mac = isinstance(route, target_config.LocalRequired) or (
        isinstance(route, target_config.PinnedTarget) and not routes.is_mac(route.target))
    passes_hold = mac_hold_passes(routes, waiting_session, candidates)
    notes: TargetNotes = {"runs_on": runs_on.text(), "targets": list(runs_on.targets),
                          "because": route_reason(runs_on.reason), "mac_text": ""}
    if not route_excludes_mac:
        fit = routes.route_fit(route, step, folder, package)
        # For a held Mac, an allowed route gets its note from the hold.
        if not (passes_hold and isinstance(fit, target_availability.Allowed)):
            notes["mac_text"] = target_availability.mac_reason(fit)
    if not passes_hold and mac_only_route(route, routes) and (holds := mac_wait_reason(routes, folder, candidates)):
        notes["because"] = route_reason(holds)
        notes["mac_state"] = holds
        notes["mac_text"] = ""
        mac = routes.mac
        if isinstance(mac, targets.TargetSnapshot) and isinstance(state := mac.states[0], targets.Held):
            identity = target_availability.holder_labels(state, routes.labels)
            owner = unit_name(identity.unit) or identity.session
            parts = staff_names.text_parts("build hold by ", staff_names.StaffReference(owner))
            if identity.showrunner != "—":
                parts.extend(staff_names.text_parts(" (", staff_names.StaffReference(identity.showrunner), ")"))
            parts.extend(staff_names.text_parts(" " + targets.end_text(state.end, routes.zone),
                " — " + state.reason if state.reason else ""))
            if parts and parts[-1]["kind"] == "text":
                parts[-1]["text"] = parts[-1]["text"].rstrip(".")
            if suffix := hold_words.saved_words(state.words, prefix=" | "):
                parts.extend(staff_names.text_parts(suffix))
            notes["because_parts"] = parts
    return notes


NO_TARGET_NOTES: TargetNotes = {"runs_on": "", "targets": [], "mac_text": ""}


def ci_target_notes(machine: str) -> TargetNotes:
    """Give a waiting CI step the host as its one target: the CI runners run there, as the running CI row shows."""
    named = RunsOn((machine,))
    return {"runs_on": named.text(), "targets": list(named.targets), "mac_text": ""}


GATE_REASON_NOT_RECORDED = "the queue did not record a reason"
CLAUDE_GATE_REPOSITORIES = frozenset({"claude", ".claude", "claude_commands"})


def old_claude_gate(step: str, folder: str, project: str = "") -> bool:
    return step in GATE_STEPS and (project in CLAUDE_GATE_REPOSITORIES
                                  or Path(folder).name in CLAUDE_GATE_REPOSITORIES)


def gate_machine(destination: placement.PlacementDestination) -> str:
    if destination.provider == "scaler":
        return placement.SCALER_GATE_REASON_LABEL
    if destination.provider == "local":
        return placement.LOCAL_GATE_REASON_LABEL
    if admission_state.is_mac_linux_guest(destination):
        return placement.GUEST_GATE_REASON_LABEL
    return destination.target if destination.target != placement.SCALER_GATE_REASON_LABEL else ""


GATE_REASON_PROVIDERS: dict[str, placement.PlacementProvider] = {
    placement.LOCAL_GATE_REASON_LABEL: "local",
    placement.GUEST_GATE_REASON_LABEL: "ssh",
    placement.SCALER_GATE_REASON_LABEL: "scaler",
}


def saved_gate_reason_label(selection: placement.GateTargets | None, named: tuple[str, ...]) -> str:
    """Recover the provider of a saved single target from its exclusions."""
    if selection is None or len(named) != 1 or named != selection.names:
        return ""
    excluded = {label for label, _ in selection.exclusions}
    remaining = tuple(label for label in placement.GATE_REASON_LABELS if label not in excluded)
    return remaining[0] if len(remaining) == 1 else ""


def local_memory_wait_phrase(step: admission_records.WaitingStep | admission_records.RunningStep) -> str:
    """Return the admission phrase when the waiting row names the local memory wait."""
    if isinstance(step, admission_records.RunningStep) or step.placement_targets:
        return ""
    cause = step.reason.cause if isinstance(step.reason, admission_records.HeadAdmissionStatus) else step.reason
    return reason_phrase(cause, ()) if names_local_memory_wait(cause) else ""


def repeats_memory_wait(candidate: placement.CandidateEligibility, phrase: str) -> bool:
    # A gate can publish the local admission decision as a temporary exclusion.
    return (bool(phrase) and candidate.destination.provider == "local"
            and isinstance(candidate.eligibility, placement.TemporaryExclusion)
            and candidate.eligibility.reason == phrase)


def gate_target_reasons(selection: placement.GateTargets | None,
                        candidates: tuple[placement.CandidateEligibility, ...],
                        named: tuple[str, ...], *, running: str = "",
                        local_memory_phrase: str = "",
                        machines: tuple[str, ...] = placement.GATE_REASON_LABELS) -> str:
    """Give each excluded machine one reason in machine order."""
    excluded = dict(selection.exclusions) if selection is not None else {}
    named_labels: frozenset[str] = frozenset()
    if selection is not None and not candidates:
        saved_label = saved_gate_reason_label(selection, named)
        named_labels = frozenset({saved_label}) if saved_label else gate_targets.gate_reason_labels(named)
    reasons: list[str] = []
    for machine in machines:
        matching = tuple(row for row in candidates if gate_machine(row.destination) == machine)
        if running == machine or any(row.destination.target == running
                or row.destination.host == running for row in matching):
            continue
        if any(isinstance(row.eligibility, placement.AllowedHost) for row in matching):
            continue
        if matching and local_memory_phrase:
            matching = tuple(row for row in matching if not repeats_memory_wait(row, local_memory_phrase))
            if not matching:
                continue
        reason = next((row.eligibility.reason for row in matching
            if not isinstance(row.eligibility, placement.AllowedHost) and row.eligibility.reason), "")
        reason = reason or excluded.get(machine, "")
        if not reason and (machine in named or machine in named_labels):
            continue
        words = placement.candidate_reason_words(reason)
        reasons.append(f"{machine}: {route_reason(words) or GATE_REASON_NOT_RECORDED}")
    return " · ".join(reasons)


@dataclass(frozen=True)
class GatePlacementRoute:
    """The allowed targets and the machines covered by the gate explanation."""

    targets: tuple[str, ...]
    reason_machines: tuple[str, ...]


@dataclass(frozen=True)
class NoGatePlacementRoute:
    """Use the step's other routing rules."""


def gate_placement_route(step: admission_records.WaitingStep | admission_records.RunningStep
                         ) -> GatePlacementRoute | NoGatePlacementRoute:
    """Read the gate's target list without formatting reasons."""
    candidates = step.placement_candidates
    names = placement.candidate_runs_on(candidates)
    selection = step.gate_targets
    if selection is None and not old_claude_gate(step.step, step.folder, step.project):
        if any(admission_state.is_mac_linux_guest(item.destination) and item.destination.target in names
               for item in candidates):
            return GatePlacementRoute(names, (placement.GUEST_GATE_REASON_LABEL,))
        return NoGatePlacementRoute()
    if isinstance(step, admission_records.WaitingStep) and step.placement_targets and not candidates:
        names = step.placement_targets
    elif not candidates:
        names = selection.names if selection is not None and selection.names else (gate_running_target(step) or LOCAL_TARGET,)
    return GatePlacementRoute(names, placement.GATE_REASON_LABELS)


def gate_running_target(step: admission_records.WaitingStep | admission_records.RunningStep) -> str:
    """Name the machine that accepted the gate."""
    return ((step.assignment_target or step.assignment_host or LOCAL_TARGET)
            if isinstance(step, admission_records.RunningStep) else "")


def gate_placement_notes(step: admission_records.WaitingStep | admission_records.RunningStep) -> TargetNotes | None:
    """Use recorded gate targets and placement evidence for the row."""
    route = gate_placement_route(step)
    if isinstance(route, NoGatePlacementRoute):
        return None
    notes: TargetNotes = {"runs_on": RunsOn(route.targets).text(), "targets": list(route.targets), "mac_text": "",
        "because": gate_target_reasons(step.gate_targets, step.placement_candidates, route.targets,
                                       local_memory_phrase=local_memory_wait_phrase(step),
                                       running=gate_running_target(step), machines=route.reason_machines)}
    providers: dict[str, placement.PlacementProvider] = {
        item.destination.target: item.destination.provider for item in step.placement_candidates
    }
    if not providers and (label := saved_gate_reason_label(step.gate_targets, route.targets)):
        providers[route.targets[0]] = GATE_REASON_PROVIDERS[label]
    if providers:
        notes["target_providers"] = providers
    return notes


def step_target_notes(step: admission_records.WaitingStep | admission_records.RunningStep,
                      routes: target_availability.MacRoutes) -> TargetNotes:
    waiting_session = step.session_id if isinstance(step, admission_records.WaitingStep) else ""
    return gate_placement_notes(step) or target_notes(step.route, routes, step.step, step.folder, step.package,
                                                     candidates=step.placement_candidates, waiting_session=waiting_session)


def assigned_scaler_run(step: admission_records.RunningStep) -> ScalerRun | None:
    """Name the scaler target that holds the started step."""
    if step.started_at > 0 and step.assignment_host:
        for candidate in step.placement_candidates:
            destination = candidate.destination
            if destination.provider == "scaler" and step.assignment_host in (destination.target, destination.host):
                return {"target": destination.target}
    return None


def mac_only_route(route: target_config.StepRoute, routes: target_availability.MacRoutes) -> bool:
    """A Mac-only step, or a step pinned to the Mac target."""
    return isinstance(route, target_config.MacOnly) or (isinstance(route, target_config.PinnedTarget)
                                                        and routes.is_mac(route.target))


CLOUD_RUNS_ON = "AWS"


def head_room(check: admission_records.RoomCheck,
              room: admission_records.MemoryRoom | admission_records.ReadingUnavailable, ram: RamBlocks) -> HeadRoom:
    """Record the first waiter's memory arithmetic without a note."""
    if isinstance(room, admission_records.ReadingUnavailable):
        return {"unavailable": room.reason, "rows": []}
    if missing := room.unavailable_runs:
        return {"unavailable": cap_unavailable_reason(admission_records.CapUnavailable(missing)), "rows": []}
    free = max(0, check.room)
    earlier = max(0, ram["room_bytes"] - free)
    rows: list[RoomRow] = [
        {"label": "Queue cap", "gib": gib(ram["cap_bytes"])},
        {"label": "− Builds", "gib": gib(ram["queued_builds_bytes"] + ram["build_tools_bytes"])},
        {"label": "− Build reserved", "gib": gib(ram["build_covered_bytes"])}]
    if earlier:
        rows.append({"label": "− Earlier waiters", "gib": gib(earlier)})
    rows.append({"label": "= Head room" if earlier else "= Free", "gib": gib(free)})
    return {"unavailable": "", "rows": rows}


def cap_unavailable_reason(cap: admission_records.CapUnavailable) -> str:
    """Name the runs with unknown memory use when the cap is unavailable."""
    missing = "; ".join(f"{run.owner}: {run.use.reason}" for run in cap.runs
                        if isinstance(run.use, admission_records.RunUseUnavailable))
    return f"memory use is unavailable for {missing}" if missing else "memory use is unavailable for a running build"


class StaffUnitName(str):
    """A unit name from resolved staff ownership."""


UnitCell = StaffUnitName | Literal["", "—"]


def staff_unit(identity: unit_labels.UnitLabels, *, missing: Literal["", "—"] = "") -> UnitCell:
    name = public_queue_text(identity.unit)
    return StaffUnitName(name) if name else missing


def page_owner_labels(identity: unit_labels.UnitLabels, *, ci_label: str = "",
                      unit: UnitCell = "", caller: str = "") -> PageOwnerLabels:
    """Show the resolved owner and unit. Keep the CI label for the tooltip."""
    runner = unit_labels.Runner.UNKNOWN if ci_label else identity.runner
    showrunner = "—" if identity.owner_text == "—" else public_queue_text(identity.owner_text)
    if ci_label:
        showrunner = codec.ci_showrunner(conf.read_or_repository("build_admission").text("ci_label"))
    fields: PageOwnerLabels = {"showrunner": showrunner,
            "unit": "" if ci_label else unit, "ci_label": ci_label, "runner": runner,
            "owner_text": codec.select_queue_name(caller, showrunner),
            "worker": public_queue_text(identity.session) if runner is unit_labels.Runner.WORKER else ""}
    if caller:
        fields["caller"] = caller
    return fields


def ci_step_label(runner: str, job: str) -> str:
    """Use the configured CI label when all of its fields are usable."""
    template = conf.read_or_repository("build_admission").text("ci_label")
    return codec.ci_label(template, runner, job)


@dataclass(frozen=True)
class RecordedRunFolder:
    """The full execution path and its matching home, if known."""

    path: str
    home: str = ""


@dataclass(frozen=True)
class RunFolderNotReported:
    """The run has an execution folder that the feed cannot name."""


class RunFolderField(TypedDict, total=False):
    """A row omits this field when it has no execution folder."""

    run_folder: RecordedRunFolder | RunFolderNotReported


def run_folder(folder: str, home: str) -> RecordedRunFolder | RunFolderNotReported:
    path = Path(folder)
    if not path.is_absolute():
        return RunFolderNotReported()
    matching_home = home if home and path.is_relative_to(Path(home)) else ""
    return RecordedRunFolder(folder, matching_home)


class ProcessName(str):
    """The script or program of a process outside the queue."""


class CIJobTitle(str):
    """The CI tooltip identifies the runner and job."""


class QueueRowTitle(TypedDict):
    unit: UnitCell
    step: QueueRowName | ProcessName | CIJobTitle


class NamedQueueRow(TypedDict):
    name: QueueRowName | ProcessName
    title: QueueRowTitle
    tooltip_unit: UnitCell


def queue_row_labels(step: QueueRowName, name: QueueRowName, *, unit: UnitCell = "",
                     ci_label: str = "", caller: str = "") -> NamedQueueRow:
    """Give the page a name and the parts of its tooltip title."""
    name = QueueRowName.owner_only(name, step, caller, ci_label)
    step = QueueRowName.owner_only(step, name)
    if ci_label:
        return {"name": name, "title": {"unit": "", "step": CIJobTitle(ci_label)}, "tooltip_unit": ""}
    if isinstance(unit, StaffUnitName) and step != unit:
        return {"name": name, "title": {"unit": unit, "step": step}, "tooltip_unit": unit}
    return {"name": name, "title": {"unit": "", "step": name}, "tooltip_unit": unit}


def process_row_labels(name: ProcessName) -> NamedQueueRow:
    return {"name": name, "title": {"unit": "", "step": name}, "tooltip_unit": ""}


@overload
def build_row_step(step: str, package: str | admission_records.PackageNotRecorded, project: str,
                   folder: str, names: StepNames, *, kind: QueueKind, what: str = "") -> QueueRowName: ...


@overload
def build_row_step(step: str, package: str | admission_records.PackageNotRecorded, project: str,
                   folder: str, names: StepNames, *, kind: NoNamedStep = NoNamedStep.FOUND, what: str = ""
                   ) -> QueueRowName | NoNamedStep: ...


def build_row_step(step: str, package: str | admission_records.PackageNotRecorded, project: str,
                   folder: str, names: StepNames, *, kind: QueueKind | NoNamedStep = NoNamedStep.FOUND,
                   what: str = "") -> QueueRowName | NoNamedStep:
    """Name what the work does: the caller's own text, or else a name from the step record."""
    own = QueueRowName.recorded_step_text(what)
    if isinstance(own, QueueRowName):
        return own
    name = recorded_step(step, names, package if isinstance(package, str) else "")
    if isinstance(name, QueueRowName):
        return name
    if isinstance(kind, QueueKind):
        return QueueRowName.fixed(kind)
    repository_name = QueueRowName.repository(project, folder)
    if isinstance(repository_name, QueueRowName):
        return repository_name
    program_name = QueueRowName.recorded_program(step)
    return program_name if isinstance(program_name, QueueRowName) else QueueRowName.recorded_step_text(step)


def ended_step_name(facts: admission_records.EndedStepFacts, names: StepNames, caller: str) -> QueueRowName | NoNamedStep:
    step = facts.step if isinstance(facts.step, str) else ""
    if step in GATE_STEPS:
        return QueueRowName.owner_only(caller)
    return build_row_step(step, facts.package,
        facts.project if isinstance(facts.project, str) else "", facts.folder if isinstance(facts.folder, str) else "", names)


class CpuUse(TypedDict):
    """The CPU seconds of a running item: its own processes and the sccache compiles that it asked for."""
    seconds: float


class CpuShare(TypedDict):
    """The latest percent of machine CPU and the run mean, when available."""
    now: float
    average: NotRequired[float]


def box_cpu_share(cpu: remote_use.BoxCpu) -> CpuShare:
    return {"now": cpu.now, "average": cpu.average}


class MachineRun(TypedDict):
    """One AWS machine of a run: when it started and ended (0 for the current machine or an unknown end)."""
    started_at: float
    ended_at: float
    ended_text: str
    aws_ended: bool


class MergeGroupMember(TypedDict):
    row_id: str
    item: str
    title: str
    commit: str
    outcome: merge_bisect.Outcome
    active: bool
    item_key: NotRequired[str]
    item_url: NotRequired[str]


class MergeGroupRound(TypedDict):
    round: int
    purpose: merge_bisect.Purpose
    result: Literal["passed", "failed", "no verdict"]


# The hover names the repository of each merge group (List 2696).
UNKNOWN_MERGE_REPOSITORY = "an unknown repository"


class MergeTest(TypedDict):
    parent: int | None
    label: str
    state: str
    current: bool
    description: str


class MergeGroup(TypedDict):
    id: str
    subset: str
    # The wall time in the group ID, the merge unit that runs the group, and the number of units that sent changes.
    since: float
    runner: str
    units: int
    repository: str
    # The Now line of the hover; empty for a group that no row shows.
    now: str
    changes: int
    active: int
    merged: int
    sent_back: int
    pending: int
    waiting: bool
    # What the current run tests: all changes, part of them, main alone, or a part still in preparation.
    part: Literal["all", "search", "main", "preparing"]
    # Why a held group waits for a release by the merge unit; empty when the group is not held.
    hold: str
    round: int
    rounds: list[MergeGroupRound]
    tests: list[MergeTest]
    active_items: list[str]
    members: list[MergeGroupMember]


class _MergeGroupFields(TypedDict):
    merge_group: NotRequired[MergeGroup]


def _merge_tests(group: merge_group_record.GroupRecord, members: list[MergeGroupMember], *,
                 waiting: bool) -> tuple[list[MergeGroupRound], list[MergeTest]]:
    rows: dict[int, tuple[str, ...]] = {}
    bases: dict[int, str] = {}
    cutoff = group.run_count if group.subset_id else group.run_count + 1
    results: dict[int, MergeGroupRound] = {}
    attempts: dict[str, dict[merge_bisect.CommandId, merge_bisect.LedgerEntry]] = {}
    for entry in group.ledger:
        commands = attempts.setdefault(entry.run_id, {})
        previous = commands.get(entry.command)
        if previous is None or entry.attempt >= previous.attempt:
            commands[entry.command] = entry
    for run_id, commands in attempts.items():
        number = int(run_id.rsplit("/s", 1)[1])
        entry = next(iter(commands.values()))
        rows[number] = entry.rows
        bases[number] = entry.base
        failed = any(isinstance(entry.result, merge_bisect.Failed) for entry in commands.values())
        results[number] = {"round": number, "purpose": entry.purpose,
                           "result": "failed" if failed else "no verdict"}
    plan = group.plan
    if plan is not None:
        for saved in plan.gates:
            number = int(group.evidence_id(saved.run_id).rsplit("/s", 1)[1])
            rows[number] = tuple(plan.row_commits[row] for row in saved.run.rows)
    gates = [(group.evidence_id(saved.run_id), saved.run.purpose, saved.run.base_commit, saved.gate)
             for saved in group.plan.gates] if group.plan is not None else []
    gates.extend((saved.subset_id, saved.purpose, saved.base_commit, saved.result) for saved in group.evidence)
    for run_id, purpose, base, result in gates:
        number = int(run_id.rsplit("/s", 1)[1])
        bases[number] = base
        results[number] = {"round": number, "purpose": purpose,
                           "result": "passed" if result.green else "failed" if result.complete else "no verdict"}
    rounds = [results[number] for number in sorted(results) if number < cutoff]
    current: int | None = None
    if isinstance(group.progress, merge_group_record.Gating):
        run = group.progress.run
        bases[group.run_count] = run.base_commit
        rows[group.run_count] = tuple(plan.row_commits[row] for row in run.rows) if plan else run.rows
        if not waiting and group.hold is None and group.run_count not in results:
            current = group.run_count
    active = group.progress.run if current is not None and isinstance(group.progress, merge_group_record.Gating) else None
    tests = _merge_tree(members, results, rows, current, active.purpose if active else None, bases)
    if active and active.rows:
        tests[-1]["description"] += _confirmation_next(plan, active)
    return rounds, tests


def _confirmation_next(plan: merge_bisect.Plan | None, run: merge_bisect.Run) -> str:
    """Ask the immutable planner what a repeat of the recorded failure would do.

    Only a second run of a red run has a recorded failure to repeat. The search runs a red row alone a second
    time on the same tree (List 2714).
    """
    if plan is None or run not in merge_bisect.search_runs(plan):
        return ""
    previous = next((saved.gate for saved in reversed(plan.gates)
                     if saved.run.base_commit == run.base_commit and saved.run.rows == run.rows
                     and saved.scope == plan.scope and saved.gate.complete), None)
    if previous is None or previous.green:
        return ""
    try:
        after = (merge_bisect.observe_search(plan, run, previous) if merge_bisect.searching(plan)
                 else merge_bisect.observe(plan, run, previous))
    except ValueError:
        return ""
    if any(d.row == run.rows[-1] and d.outcome == merge_bisect.Outcome.SENT_BACK for d in after.decided):
        return " If it fails the same way again, it goes back to its unit."
    if isinstance(after.action, merge_bisect.Run) and after.action.purpose == merge_bisect.Purpose.CONFIRM_TIP:
        return " If the same failure occurs, the planner checks the change on the merged tip."
    if after.hold == merge_bisect.Hold.UNSETTLED:
        return " If the same failure occurs, the planner puts the group on hold."
    return ""


def _merge_tree(members: list[MergeGroupMember], results: dict[int, MergeGroupRound],
                rows: dict[int, tuple[str, ...]], current: int | None,
                purpose: merge_bisect.Purpose | None, bases: dict[int, str]) -> list[MergeTest]:
    """Use one node per saved run. A command retry in the same run adds no node."""
    positions: dict[str, list[int]] = {}
    for index, member in enumerate(members):
        positions.setdefault(member["commit"], []).append(index)
    tests: list[MergeTest] = []
    failures: dict[int, list[int]] = {}
    subsets: list[set[int]] = []
    root: int | None = None
    last_failure: dict[int, int] = {}
    tested_after_merges: set[int] = set()
    numbers = sorted(results)
    if current is not None:
        numbers.append(current)
    original_main = bases.get(numbers[0]) if numbers else None
    for number in numbers:
        recorded = results.get(number)
        run_purpose = recorded["purpose"] if recorded else purpose
        state: str = recorded["result"] if recorded else "in test"
        commits = rows.get(number, ())
        indices = {i for commit in commits for i in positions.get(commit, ())}
        if number == current:
            indices = {i for i, member in enumerate(members) if member["active"]}
        index = len(tests)
        parent = None
        description = ""
        label = f"Test run {number}"
        if not indices:
            if (recorded and recorded["purpose"] == merge_bisect.Purpose.MAIN) or (number == current and not commits):
                label = "main, without the changes"
                description = "This row tests main without the changes. If it fails, the fault is on main and no change goes back."
                parent = root
        else:
            first, last = min(indices), max(indices)
            # A subset belongs to the most recent failed test that contains every member.
            candidates = min((failures.get(i, []) for i in indices), key=len)
            parent = next((i for i in reversed(candidates) if indices <= subsets[i]), None)
            confirmation = run_purpose in (merge_bisect.Purpose.CONFIRM_MAIN, merge_bisect.Purpose.CONFIRM_TIP)
            # The planner puts the required changes before the change under test.
            targets = positions.get(commits[-1], []) if confirmation and commits else []
            if targets:
                parent = last_failure.get(targets[0], parent)
            if len(indices) == 1:
                member = members[first]
                item = member["item"].split("/")[-1]
                label = f"Change {first + 1}" + (f", {item}" if item else "")
                name = item or label
                if parent is not None and subsets[parent] == indices:
                    label = f"{name} again, alone"
                    title = f", {member['title']}" if member["title"] else ""
                    description = f"This row tests {name}{title}, one more time, alone."
                else:
                    description = f"This row tests change {first + 1} alone."
                base_commit = bases.get(number)
                if run_purpose == merge_bisect.Purpose.CONFIRM_TIP and base_commit and base_commit != original_main:
                    tested_after_merges.add(first)
                    label = f"{name} alone, after the merges"
                    description = description.removesuffix(".") + " after the merges."
                if run_purpose == merge_bisect.Purpose.CONFIRM_MAIN:
                    base_name = "main"
                    if base_commit and (first in tested_after_merges or base_commit != original_main):
                        if base_commit == original_main:
                            base_name = "the original main"
                        label = f"{name} alone, on {base_name}"
                    description = description.removesuffix(".") + f" on {base_name}."
            elif len(indices) == len(members):
                label = f"All {len(indices)} changes"
                description = f"This row tests {label.lower()} together. If it passes, {label.lower()} merge."
            else:
                label = (f"Changes {first + 1} to {last + 1}" if last - first + 1 == len(indices)
                         else "Changes " + ", ".join(str(i + 1) for i in sorted(indices)))
                description = f"This row tests {label.lower()} together."
                if run_purpose == merge_bisect.Purpose.BISECT and parent is not None and first > min(subsets[parent]):
                    description += " If it fails, the next tests check each half."
                else:
                    description += f" If it passes, these {len(indices)} changes merge."
            if len(indices) > 1 and confirmation:
                base = "main" if run_purpose == merge_bisect.Purpose.CONFIRM_MAIN else "the merged tip"
                again = " again" if parent is not None and subsets[parent] == indices else ""
                description = f"This row tests {label.lower()}{again} on {base}. The test includes the required changes."
                label += f"{again} on {base}"
            if state == "passed" and all(members[i]["outcome"] == merge_bisect.Outcome.MERGED for i in indices):
                state = "passed, merged"
            if state == "failed":
                if len(indices) == 1:
                    last_failure[first] = index
                for position in targets:
                    last_failure[position] = index
                if parent is None:
                    root = index
                for i in indices:
                    failures.setdefault(i, []).append(index)
        if number == current and purpose == merge_bisect.Purpose.RECHECK:
            description = "This row repeats a test to check an earlier failure."
        subsets.append(indices)
        tests.append({"parent": parent, "label": label, "state": state, "current": number == current,
                      "description": description if number == current else ""})
    for position, index in last_failure.items():
        if members[position]["outcome"] in (merge_bisect.Outcome.SENT_BACK, merge_bisect.Outcome.NEEDS_REBASE):
            tests[index]["state"] = "failed, sent back"
    return tests


_LIST_ITEM_KEY = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.-]*)/(L[1-9][0-9]*)")
_LIST_ITEM_NUMBER = re.compile(r"L[1-9][0-9]*")


def _merge_member_id(member: merge_group_record.Member) -> str:
    return json.dumps(member.row, separators=(",", ":"))


_MERGE_HOLD_WORDS: dict[merge_group_record.HoldReason, str] = {
    merge_group_record.HoldReason.MAIN_RED: "main fails its tests",
    merge_group_record.HoldReason.UNSETTLED: "the result of one change is not settled",
    merge_group_record.HoldReason.NO_VERDICT: "a test run gave no result",
    merge_group_record.HoldReason.ENTRY_FAILED: "one change was refused",
    merge_group_record.HoldReason.FILING_FAILED: "the merge unit could not file a failure item",
    merge_group_record.HoldReason.FOREIGN_MOVE: "main moved outside the merge",
    merge_group_record.HoldReason.SEARCH_LIMIT: "the search for the failing change reached its limit",
}


def _merge_group_part(group: merge_group_record.GroupRecord, tested: int) -> Literal["all", "search", "main", "preparing"]:
    if not isinstance(group.progress, merge_group_record.Gating):
        return "preparing"
    if not tested or group.progress.run.purpose in (merge_bisect.Purpose.MAIN, merge_bisect.Purpose.CONFIRM_MAIN):
        return "main"
    counts = group.counts
    return "all" if tested == counts.changes and not counts.merged and not counts.sent_back else "search"


def _merge_group_view(group: merge_group_record.GroupRecord, items: Mapping[str, list_records.ScannedListRow], *,
                      waiting: bool, repository: str = UNKNOWN_MERGE_REPOSITORY) -> MergeGroup:
    """Show the current subset and the outcome of each member."""
    counts = group.counts
    active = set(group.active)
    if isinstance(group.progress, merge_group_record.Gating):
        active = {member.row for member in group.members_for_run_rows(group.progress.run.rows)}
    members: list[MergeGroupMember] = []
    for member in group.members:
        linked = items.get(member.item)
        title = linked.item.title if linked is not None else member.title
        row: MergeGroupMember = {"row_id": _merge_member_id(member), "item": member.item, "title": title,
                                 "commit": member.row.commit, "outcome": member.outcome, "active": member.row in active}
        target = None
        if linked is not None:
            target = item_links.ItemLinkTarget(linked.keeper, linked.item.number, title,
                                               closed=linked.item.state is list_records.ItemState.CLOSED)
        elif match := _LIST_ITEM_KEY.fullmatch(member.item):
            target = item_links.ItemLinkTarget(match[1], int(match[2][1:]), title, closed=False)
        if target is not None:
            row["item_key"] = f"{target.keeper}/L{target.number}"
            row["item_url"] = console_place_url("studio", target.studio_url())
        members.append(row)
    rounds, tests = _merge_tests(group, members, waiting=waiting)
    since = datetime.strptime(group.group_id[2:17], "%Y%m%dT%H%M%S").replace(tzinfo=UTC).timestamp()
    return {"id": group.group_id, "subset": group.subset_id, "since": since, "runner": group.pinned.merge_branch,
            "units": len({member.row.unit for member in group.members}), "repository": repository, "now": "",
            "changes": counts.changes, "active": len(active),
            "merged": counts.merged, "sent_back": counts.sent_back, "pending": counts.pending,
            "waiting": waiting, "part": _merge_group_part(group, len(active)),
            "hold": _MERGE_HOLD_WORDS[group.hold.reason] if group.hold is not None else "", "round": group.run_count, "rounds": rounds, "tests": tests,
            "active_items": list(dict.fromkeys(member["item"] for member in members if member["active"] and member["item"])),
            "members": members}


def _read_merge_groups() -> dict[str, merge_group_record.GroupRecord]:
    groups: dict[str, merge_group_record.GroupRecord] = {}
    for path in sorted((land_runs.state_dir() / "groups").glob("g-*.json")):
        try:
            group = merge_group_record._read(path)  # pyright: ignore[reportPrivateUsage]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if group.group_id == path.stem and group.step is not merge_group_record.Step.DONE:
            groups[group.group_id] = group
    return groups


type _MergeOutcomes = dict[str, merge_bisect.Outcome]
type _ArchiveVersion = tuple[int, int, int]


class MergeArchive:
    """Keep merge history and repository names between Builds refreshes."""

    def __init__(self) -> None:
        self._versions: dict[str, _ArchiveVersion] | None = None
        self._outcomes: dict[str, _MergeOutcomes] = {}
        self._repositories: dict[staff.LiveDoc | staff.WrappedDoc, str] = {}

    def repository_label(self, production: str, members: staff.StaffSnapshot) -> str:
        """A production name can move to another document. Cache successful reads by document."""
        try:
            owner = staff.showrunner_owner(production, members)
            doc = owner.doc
            if not isinstance(doc, (staff.LiveDoc, staff.WrappedDoc)):
                return UNKNOWN_MERGE_REPOSITORY
            if doc in self._repositories:
                if doc.path.is_file() and os.access(doc.path, os.R_OK):
                    return self._repositories[doc]
                return UNKNOWN_MERGE_REPOSITORY
            checkout = production_doc.read_production(owner).checkout
            word = build_folders.repo_word(checkout)
        except (production_doc.Refusal, OSError, ValueError):
            return UNKNOWN_MERGE_REPOSITORY
        label = "the tools in ~/.claude" if word == build_folders.TOOLS_REPOSITORY else word
        self._repositories[doc] = label
        return label

    def refresh(self) -> tuple[set[str], dict[str, _MergeOutcomes]]:
        folder = land_runs.state_dir() / "groups" / "done"
        versions: dict[str, _ArchiveVersion] = {}
        for path in folder.glob("g-*.json"):
            try:
                info = path.stat()
            except OSError:
                continue
            versions[path.stem] = (info.st_ino, info.st_mtime_ns, info.st_ctime_ns)

        previous = self._versions
        # The first refresh records file versions only.
        # Keep outcomes in the static feed until the archive removes their files.
        outcomes: dict[str, _MergeOutcomes] = {}
        if previous is not None:
            for key, version in versions.items():
                if previous.get(key) == version:
                    if key in self._outcomes:
                        outcomes[key] = self._outcomes[key]
                    continue
                try:
                    group = merge_group_record._read(folder / f"{key}.json")  # pyright: ignore[reportPrivateUsage]
                except (OSError, ValueError, KeyError, TypeError):
                    continue
                outcomes[key] = {_merge_member_id(member): member.outcome for member in group.members}
        self._versions = versions
        self._outcomes = outcomes
        return set(versions), outcomes


class RunRow(RowQueueNotes, NamedQueueRow, RunFolderField, RunningMachineFields):
    item: admission_records.ItemRecord
    assignment_target: NotRequired[str]
    preparation_target: NotRequired[str]
    run_key: NotRequired[str]
    machine_runs: NotRequired[list[MachineRun]]
    kill_ref: NotRequired[str]
    cpu: NotRequired[CpuUse]
    cpu_share: NotRequired[CpuShare]
    read_at: NotRequired[float]
    machine: NotRequired[str]
    vcpus: NotRequired[int | queue_view.UnknownCpuCount]
    tokens: NotRequired[int]
    age: NotRequired[str]
    between_steps: NotRequired[bool]
    next_step: NotRequired[int]
    step_count: NotRequired[int]
    showrunner: str
    unit: str
    progress: RowProgress | TokenWaitProgress | NoProgress
    state: str
    pid: int | admission_records.PidNotRecorded
    detail: str
    used: float | admission_records.RunUseUnavailable
    counted: float | admission_records.RunUseUnavailable
    reserved: float
    started_at: float
    queued: bool
    keep_text: str
    group: str
    parts: list[GroupPart]
    need: NotRequired[float]
    need_part: NotRequired[bool]
    program_memory: NotRequired[str]  # The path of the chart file in the page folder.




@dataclass(frozen=True)
class NotGateStep:
    """The step name already identifies the job."""


StepJobReading = StepJob | NotGateStep | admission_records.PidNotRecorded | CommandUnreadable | OtherCommand


def step_job(step: str, pid: int | admission_records.PidNotRecorded, proc: Path = PROC, *,
             start_time: str = "") -> StepJobReading:
    """Read the natedev gate job from its process arguments."""
    if step not in GATE_STEPS:
        return NotGateStep()
    if not isinstance(pid, int):
        return pid
    return gate_job_from_process(step, proc / str(pid), start_time=start_time, include_landing=True)


def job_step(job: StepJobReading, step: str) -> str:
    """Use the job key when the command identifies the job."""
    return job.step if isinstance(job, StepJob) else step


def assignment_job_name(step: admission_records.RunningStep, job: StepJobReading, names: StepNames) -> str:
    if step.assignment_target and step.project and isinstance(job, StepJob):
        return f"{step.project} · {names.shown(job.step)}"
    return ""


CARGO_STEP_ALIASES = {"b": "build", "c": "check", "d": "doc", "r": "run", "t": "test", "cargo-nextest": "nextest"}


def job_notes(job: StepJobReading, names: StepNames, *, step: str = "",
              verify: admission_records.VerifyStep | None = None, ci: bool = False,
              kind: str = "build-step") -> RowQueueNotes:
    """Describe the recorded work with one template from build_steps.conf."""
    verb = step.partition(" ")[0]
    verb = CARGO_STEP_ALIASES.get(verb, verb)
    fallback = kind
    if isinstance(job, StepJob):
        described = job
        fallback = "gate-job"
    elif ci:
        described = StepJob(f"ci-{verb}" if verb in ("bench", "nextest") else "ci")
        fallback = "ci"
    elif isinstance(verify, admission_records.VerifyCall):
        described = StepJob(f"verify-{verify.verb}")
    elif verb in GATE_STEPS:
        described = StepJob("gate-job")
    else:
        described = StepJob(verb if verb == "cargo" else f"cargo-{verb}" if verb else kind)

    about = names.about(described)
    if not about and isinstance(verify, admission_records.VerifyCall) and described.step == verify.verb:
        about = names.about(StepJob(f"verify-{verify.verb}"))
    if not about and described.step != fallback:
        about = names.about(StepJob(fallback))
    if not about:
        return {}
    notes: RowQueueNotes = {"about": about}
    if isinstance(job, StepJob):
        notes["changes"] = names.changes(job)
    return notes


def step_key(row: RunRow | WaitRow | MacBuildRow | MacReadingUnavailableRow | CloudWorkRow,
             *, assignment_key: str = "") -> str:
    """Keep a row identity across changes to memory, labels, and queue order."""
    identity = [row.get("machine") or "natedev", row.get("kind", "local"), row["pid"],
                row.get("started_at", row.get("since", 0)), row.get("group", ""), ""]
    if assignment_key:
        identity = ["hana-assignment", assignment_key]
    elif row.get("guest_run") or row.get("guest_unconfirmed"):
        # The consume time names the guest run. The pid and attempt come with the confirmation,
        # so they stay out of the key, and an open hover stays when the queue confirms the run.
        identity = [placement.GUEST_GATE_REASON_LABEL, row.get("started_at", 0)]
    return hashlib.sha256(json.dumps(codec.snapshot_value(identity)).encode()).hexdigest()[:24]


class SwapMember(TypedDict):
    name: str
    bytes: int
    title_kind: SwapTitleKind


class SwapRow(TypedDict):
    detail_parts: NotRequired[list[staff_names.NamePart]]
    name: str
    detail: str
    swap: float
    bytes: int
    kind: SwapRowKind
    title_kind: NotRequired[SwapTitleKind]
    pool: SwapPool | Literal["all"]
    category: SwapCategory
    members: list[SwapMember]
    owner_count: int
    showrunner: NotRequired[str]
    unit: NotRequired[str]
    ci_label: NotRequired[str]


@dataclass(frozen=True)
class SwapOwner:
    name: str
    detail: list[staff_names.NamePart]
    identity: unit_labels.UnitLabels
    title_kind: SwapTitleKind


@dataclass(frozen=True)
class SwapUnavailable:
    reason: str


@dataclass(frozen=True)
class SwapReading:
    used: int
    total: int
    builds_ci: int
    rows: list[SwapRow]
    files_read: int


def public_owner_name(name: str, session: str = "") -> str:
    name = public_queue_text(name)
    return "" if name in (session, f"session:{session}") else name


def recorded_caller_name(session: str, name: str) -> str:
    """Use the stored name; a folder alone does not prove a terminal."""
    return codec.select_queue_name(public_owner_name(name, session))


class FeedStaff:
    """Resolve current unit and owner labels from one staff snapshot."""

    def __init__(self, members: staff.StaffSnapshot):
        self.members: staff.StaffSnapshot = members
        self.worktrees: dict[tuple[str, Path], staff.StaffRow | None] = {}
        self.labels_by_id: Mapping[staff.StaffId, unit_labels.UnitLabels] = {
            member.id: unit_labels.recorded_member_labels(members, member) for member in members.rows}

    def labels_for(self, reference: str, machine: str, folder: Path) -> unit_labels.UnitLabels | None:
        member = self.members.by_member_reference(reference) if reference else None
        if member is None and folder.is_absolute():
            member = self.worktree_owner(machine, folder)
        return self.labels_by_id.get(member.id) if member is not None else None

    def placement_tooltip_owner(self, step: admission_records.RunningStep) -> TooltipOwnerOverride | None:
        """Match the caller's raw unit name to the placement."""
        member = self.members.by_current_session(step.session_id) if step.session_id else None
        if member is None or step.unit in ("", "—"):
            return None
        unit = self.members.parent_of(member) if member.kind == "worker" else member
        if unit is None or unit.kind != "unit" or unit.name != step.unit:
            return None
        labels = self.labels_by_id.get(member.id)
        if labels is None or labels.showrunner in ("", "—"):
            return None
        return {"unit": unit.name, "showrunner": labels.showrunner}

    def merge_unit(self, merge_branch: str) -> tuple[str, str]:
        """The merge unit that serves the production of a merge branch, and its showrunner.

        A production with no merge unit shows the production name alone.
        """
        production = next((row for row in staff.active(self.members, "showrunner") if row.name == merge_branch), None)
        unit = staff.serving_merge_unit(production.id, self.members) if production is not None else None
        parent = self.members.parent_of(unit) if unit is not None else None
        return (unit.name, parent.name if parent is not None else "") if unit is not None else (merge_branch, "")

    def fixed_owner_labels(self, staff_id: staff.StaffId) -> unit_labels.UnitLabels | None:
        return self.labels_by_id.get(staff_id)

    def ended_step_labels(self, identity: admission_records.EndedStepFacts) -> unit_labels.UnitLabels:
        """Find the current staff labels by the ended step's fixed ID."""
        if not isinstance(identity.staff_id, admission_records.NoEndedStepStaff):
            if (labels := self.fixed_owner_labels(identity.staff_id)) is not None:
                return labels
        return unit_labels.UnitLabels("")

    def worktree_owner(self, machine: str, folder: Path) -> staff.StaffRow | None:
        key = (machine, folder)
        if key not in self.worktrees:
            self.worktrees[key] = self.members.unit_by_worktree(machine, folder) or self.members.by_worktree(machine, folder)
        return self.worktrees[key]


def leftover_program(pid: int | admission_records.PidNotRecorded, recorded: str) -> ProcessName:
    """Use the script from matching process arguments, or the recorded program."""
    if isinstance(pid, int):
        try:
            argv = process_arguments(PROC / str(pid))
            if argv and Path(argv[0]).name == recorded:
                for command in command_programs(argv):
                    if script := command_script(command):
                        return ProcessName(Path(script).name)
        except (OSError, ValueError, RecursionError):
            pass
    return ProcessName(Path(recorded).name)


@dataclass(frozen=True)
class OutsideMemoryLine:
    """A GPU claim holder waits for the memory safety floor outside the line."""


class MachineWait(TypedDict):
    """The place and current wait for one target."""

    machine: str
    place: int | ReservedCloudSlot | OutsideMemoryLine
    reason: str


class WaitingMachineFields(TypedDict):
    show_reason: NotRequired[bool]
    machine_waits: list[MachineWait]
    target_machine_kinds: NotRequired[dict[str, AwsMachineKind]]


class WaitRow(RowQueueNotes, NamedQueueRow, WaitingMachineFields):
    item: admission_records.ItemRecord
    showrunner: str
    unit: str
    pid: int
    detail: str
    need: float
    since: float
    reason: str
    fits: bool
    why: str
    free: NotRequired[float]


class _WaitingMergeGroup(WaitRow):
    place: Literal[0]


# nate via the producer, Dec 11 (List 2696): a held group says what releases it.
_MERGE_RELEASE_WORDS: dict[merge_group_record.Release, str] = {
    merge_group_record.Release.ITEMS_CLOSED: "its failure items to close",
    merge_group_record.Release.RESEND: "the merge unit to send the merge group again",
    merge_group_record.Release.RESUME_GROUP: "the merge unit to resume the merge group",
}


def _merge_group_stops() -> dict[str, land_runs.LandResult]:
    """The newest land result of each group, kept only when that land failed."""
    newest: dict[str, land_runs.LandResult] = {}
    for result in land_runs.last_results().values():
        group_id = result.get("group_id", "")
        if group_id and (group_id not in newest or result["time"] > newest[group_id]["time"]):
            newest[group_id] = result
    return {group_id: result for group_id, result in newest.items() if result["state"] == "failed"}


def _merge_stop_words(stop: land_runs.LandResult) -> str:
    if stop["step"] == "promote":
        copy = "the copy to the Mac" if stop["detail"].startswith("mac ") else "the copy to the live folders"
        return f"stopped, because {copy} failed at the last step"
    return f"stopped, because the merge run failed in its {stop['step']} step"


@dataclass(frozen=True)
class _MergeLine:
    """A group can wait for a failed land, an order, a fix for main, or another group."""

    stops: dict[str, land_runs.LandResult]
    urgents: dict[str, str]
    running_changes: int


def _merge_run_words(view: MergeGroup) -> str:
    """What the running test run tests, with each count named (nate via the producer, Dec 12 08:09, List 2696)."""
    run, waiting = view["round"], view["pending"]
    # The user, Dec 15 (List 2696): the Now line reads as one plain sentence.
    match view["part"]:
        case "all":
            return f"Test run {run} runs now. It tests all {view['changes']} changes together."
        case "main":
            return f"Test run {run} runs now. It tests main with none of the waiting changes."
        case "search" if view["active"] == waiting:
            return f"Test run {run} runs now. It tests the {waiting} waiting changes together."
        case "search":
            return (f"Test run {run} runs now. "
                    f"It tests {view['active']} of the {waiting} waiting changes to find the change that fails.")
        case "preparing":
            return f"The merge unit prepares test run {run + 1}."


def _merge_group_state(group: merge_group_record.GroupRecord, view: MergeGroup, *, running: bool,
                       line: _MergeLine) -> str:
    """The Now line of the hover: the real state of the group and its cause (nate via the producer, Dec 12, List 2696)."""
    if running:
        return _merge_run_words(view)
    if land_queue.killed(group.group_id):
        return land_queue.KILLED_WORDS
    if group.hold is not None:
        return f"held, because {_MERGE_HOLD_WORDS[group.hold.reason]}. Waits for {_MERGE_RELEASE_WORDS[group.hold.release]}"
    if (stop := line.stops.get(group.group_id)) is not None:
        return _merge_stop_words(stop)
    if urgent := line.urgents.get(group.group_id):
        return f"waits for {urgent}"
    if line.running_changes:
        return f"waits for the merge group of {line.running_changes} changes to finish"
    return f"waits for the merge unit to start test run {group.run_count + 1}" if group.run_count else "waits for its first test run"


def _merge_group_wait_row(key: str, group: MergeGroup, state: str, members: FeedStaff) -> _WaitingMergeGroup:
    """A claimed merge group waits as one row: its merge unit and showrunner, timed from the time in its group ID."""
    # The user, Dec 15 (List 2696): the row names the merge unit and its showrunner; the merge icon marks a merge.
    name = f"Merge group: {group['changes']} changes"
    since = group["since"]
    unit, showrunner = members.merge_unit(group["runner"])
    return {**process_row_labels(ProcessName(name)), "key": f"land-group:{key}",
            "item": admission_records.MISSING_ITEM, "showrunner": showrunner, "unit": unit, "pid": 0, "detail": "",
            "need": 0.0, "since": since, "reason": state, "fits": False, "why": state, "machine_waits": [],
            "merge_group": group, "place": 0}


def _list_items_for(references: set[str]) -> dict[str, list_records.ScannedListRow]:
    """Read each requested file once, including when two keys name the same file."""
    loaded: dict[tuple[Path, str], list_records.ListItem | None] = {}

    @lru_cache(maxsize=None)
    def folder(keeper: staff.StaffId) -> Path:
        return list_records.list_folder_identity(keeper)

    def read(keeper: staff.StaffId, number: str) -> list_records.ScannedListRow | None:
        try:
            identity = (folder(keeper), number)
            if identity not in loaded:
                loaded[identity] = None
                if (identity[0] / f"{number}.md").is_file():
                    loaded[identity] = list_records.load(keeper, number)
        except (OSError, list_records.ListError):
            return None
        item = loaded[identity]
        return list_records.ScannedListRow(keeper, item) if item is not None else None

    found: dict[str, list_records.ScannedListRow] = {}
    for reference in references:
        destination = land_queue._item_destination(reference)  # pyright: ignore[reportPrivateUsage]
        if destination is not None and (item := read(destination.keeper, f"L{destination.number}")) is not None:
            found[reference] = item
    numbers = {reference for reference in references if _LIST_ITEM_NUMBER.fullmatch(reference)}
    if not numbers:
        return found
    try:
        owners = sorted(showrunner_state.state_root().iterdir())
    except OSError:
        return found
    keepers: dict[Path, staff.StaffId] = {}
    for owner in owners:
        try:
            if owner.is_dir() and not owner.is_symlink():
                keeper = staff.StaffId(owner.name)
                _ = keepers.setdefault(folder(keeper), keeper)
        except (OSError, list_records.ListError):
            continue
    for number in numbers:
        matches = (item for keeper in keepers.values() if (item := read(keeper, number)) is not None)
        first = next(matches, None)
        if first is not None and next(matches, None) is None:
            found[number] = first
    return found


class _LandMatch(Enum):
    NO_RECORD = auto()
    STANDALONE = auto()
    GROUP_UNAVAILABLE = auto()


type _LandGroups = dict[tuple[int, str], MergeGroup | _LandMatch]


def _process_land(processes: Mapping[int, gate.ProcessIdentity], lands: _LandGroups,
                  pid: int, start: str) -> tuple[int, str] | None:
    """Find the merge run at or above the process."""
    process = processes.get(pid)
    if process is None or (start and process.start != start):
        return None
    seen: set[int] = set()
    while process is not None and pid not in seen:
        if (pid, process.start) in lands:
            return pid, process.start
        seen.add(pid)
        pid = process.parent
        process = processes.get(pid)
    return None


def _land_queue_views(merge_archive: MergeArchive, members: FeedStaff) -> tuple[_LandGroups, list[WaitRow], dict[str, _MergeOutcomes]]:
    """Read the land line and give each active group one view."""
    lands = {(land["pid"], land["start"]): land.get("group_id", "") for land in land_runs.running_land_records()}
    running = {group_id for group_id in lands.values() if group_id}
    try:
        line = land_queue.read_items()
    except (OSError, ValueError) as error:
        print(f"builds: cannot read the land line: {error}", file=sys.stderr)
        line = land_queue.NoLine()
    items = [] if isinstance(line, land_queue.NoLine) else line
    groups = _read_merge_groups() if running or items else {}
    if items:
        try:
            land_queue.preview_groups(items, groups)
        except (OSError, ValueError, land_queue.Refusal) as error:
            print(f"builds: cannot read the land line: {error}", file=sys.stderr)
            items = []
    claimed = {item.get("claimed_by", "") for item in items}
    visible_ids = running | claimed
    archived, finished = merge_archive.refresh()
    visible = {key: group for key, group in groups.items()
               if key in visible_ids and key not in archived and group.step is not merge_group_record.Step.DONE}
    linked_items = _list_items_for({member.item for group in visible.values() for member in group.members})
    repositories = {name: merge_archive.repository_label(name, members.members)
                    for name in {group.pinned.production for group in visible.values()}}
    views = {key: _merge_group_view(group, linked_items, waiting=key not in running,
                                    repository=repositories[group.pinned.production])
             for key, group in visible.items()}
    urgents: dict[str, str] = {}
    for key, group in visible.items():
        if key in claimed - running:
            order = land_queue.open_order(items, group.pinned.production, group.pinned.merge_branch)
            if order is None:
                fix = land_queue.pending_urgent(group.pinned.production)
                if fix and not fix.get("order"):
                    order = fix
            if order:
                urgents[key] = land_queue.urgent_label(order)
    line = _MergeLine(_merge_group_stops() if claimed - running else {},
                      urgents,
                      sum(views[key]["changes"] for key in running if key in views))
    for key in views:
        views[key]["now"] = _merge_group_state(visible[key], views[key], running=key in running, line=line)
    rows: list[WaitRow] = [_merge_group_wait_row(key, views[key], views[key]["now"], members)
                           for key in visible if key in claimed]
    land_groups: _LandGroups = {identity: views.get(group_id, _LandMatch.GROUP_UNAVAILABLE)
                                if group_id else _LandMatch.STANDALONE for identity, group_id in lands.items()}
    return land_groups, rows, finished


class MemoryWaitRow(WaitRow):
    """A step waits for local admission. Place zero means it waits outside the line."""

    place: int
    order_since: float
    failed_run_since: NotRequired[float]
    candidate_reasons: NotRequired[str]
    # A Claude gate that waits for AWS shows these lines in place of its reasons.
    wait_lines: NotRequired[list[str]]
    move: NotRequired[admission_records.QueueMoveMember]
    order_note: NotRequired[str]
    show_reason_in_tip: NotRequired[bool]
    job_start: NotRequired[str]


class HeldPlaceRow(TypedDict):
    """The place of a failed run (rule 20). It waits for the next run of its unit."""

    kind: Literal["held"]
    key: str
    unit: UnitCell
    since: float
    position: int
    targets: tuple[str, ...]
    off_targets: NotRequired[list[str]]
    reason: NotRequired[str]
    failed_run: str
    failed_step: str
    failed_at: str
    kept_until: str
    ended: admission_records.HeldPlaceEnd
    match_rule: str
    # The move member of the kept place (List 835). The page draws its handle from it.
    move: NotRequired[admission_records.QueueMoveMember]
    # The Verify and Step cells of the kept run, in the form of a run row.
    verify: str
    step: str
    approved_move: NotRequired[ApprovedMoveNote]


def held_place_row(place: admission_records.HeldPlace, zone: tzinfo, names: StepNames,
                   move: admission_records.QueueMoveMember | None = None,
                   approved: ApprovedMoveNote | None = None) -> HeldPlaceRow:
    """Show the kept place and its times in the user's zone."""
    unit = public_queue_text(place.unit)
    match_rule = ("same repository and test family" if admission_records.place_kind(place.job) == "test"
                  else "same repository and job")
    verify = place.job.removeprefix("verify-") if place.job.startswith("verify-") else ""
    # A run row names its job, such as "test all", and never its gate program (List 834).
    job_name = "" if verify or not place.job else names.shown(place.job)
    failed_step = job_name if place.failed_step in GATE_STEPS else place.failed_step
    step = build_row_step(failed_step, "", "", "", names, what=job_name) if failed_step else ""
    row: HeldPlaceRow = {
        "kind": "held", "key": place.failed_run, "unit": StaffUnitName(unit) if unit else "", "since": place.since,
        "position": place.position, "targets": place.machines, "failed_run": place.failed_run,
        "failed_step": public_queue_text(failed_step), "ended": place.ended, "match_rule": match_rule,
        "verify": verify, "step": step if isinstance(step, QueueRowName) else "",
        "failed_at": targets.clock(datetime.fromtimestamp(place.failed_at, UTC), zone),
        "kept_until": targets.clock(datetime.fromtimestamp(place.ends_at, UTC), zone)}
    if move is not None:
        row["move"] = move
    if approved is not None:
        row["approved_move"] = approved
    return row


class TooltipOwnerOverride(TypedDict):
    unit: str
    showrunner: str
    step_is_unit: NotRequired[Literal[True]]


class MacBuildRow(RowQueueNotes, NamedQueueRow, RunFolderField, RunningMachineFields):
    kind: Literal["mac-build"]
    program_memory: NotRequired[str]
    item: admission_records.ItemRecord
    kill_ref: NotRequired[str]
    row_owner: QueueRowName
    cpu: NotRequired[CpuUse]
    cpu_share: NotRequired[CpuShare]
    row_step: str
    repository: str
    gate_label: str
    showrunner: str
    unit: str
    tooltip_owner_override: NotRequired[TooltipOwnerOverride]
    pid: int
    machine: Literal["mac"]
    started_at: float
    read_at: float
    used: float | queue_view.MacMemoryUnavailable
    stage: queue_view.MacBuildStage
    progress: RowProgress | NoProgress
    vcpus: int | queue_view.MacJobsUnavailable


class MacReadingUnavailableRow(RowQueueNotes, NamedQueueRow, RunningMachineFields):
    kind: Literal["mac-unavailable"]
    unit: Literal["—"]
    pid: admission_records.PidNotRecorded
    machine: Literal["mac"]
    started_at: float
    read_at: float
    used: queue_view.MacMemoryUnavailable
    stage: queue_view.MacStageUnavailable
    vcpus: queue_view.MacJobsUnavailable
    status: str


class CloudWorkRow(RowQueueNotes, NamedQueueRow):
    item: admission_records.ItemRecord
    activity: str
    stage: str
    location: str
    failed_modules: int
    kind: Literal["cloud"]
    showrunner: str
    unit: str
    pid: int | admission_records.PidNotRecorded
    detail: str
    machine: Literal["aws", ""]
    vcpus: int | queue_view.UnknownCpuCount
    state: str
    status: str
    chart_status: str
    progress: RowProgress | NoProgress
    stale: bool
    late_age: str
    # nate's words for a run outside the daily limit; absent on a counted run.
    outside_daily_limit: NotRequired[str]


class CloudRunRow(CloudWorkRow, RunFolderField, RunningMachineFields):
    started_at: float


class CloudWaitRow(CloudWorkRow, WaitingMachineFields):
    off_targets: NotRequired[list[str]]
    since: float
    reason: str


@dataclass(frozen=True)
class PressureNotRecorded:
    reason: str


class PressureValues(TypedDict):
    some: float | PressureNotRecorded
    full: float | PressureNotRecorded


class PressureLimits(TypedDict):
    some: float
    full: float


class ReportCost(TypedDict):
    machine: str
    cause: str
    recent: dict[str, object]
    window: dict[str, object]
    # The lowest and highest measured day in hours; empty when no day is measured.
    range: list[float]
    share: str
    action: str


@dataclass(frozen=True)
class ReportSections:
    days: int
    top: tuple[ReportCost, ...]
    start: str
    end: str
    recent_days: int
    zone: str


# The page reads report.json only when this version in memory.json changes.
REPORT_NAME = "report.json"
REPORT_VERSION_LENGTH = 16
REPORT_REFRESH_REQUEST = ".report-refresh"


@dataclass(frozen=True)
class ReportFile:
    text: str
    version: str


def report_body(report: ReportSections | charts.IndexUnavailable, costs: aws_costs.AwsCosts | None) -> str:
    """Keep the encoded charts and costs until the next cost refresh."""
    payload = codec.snapshot_value(report)
    assert isinstance(payload, dict)
    encoded = json.dumps(payload, separators=(",", ":"))
    return encoded if costs is None else with_aws_costs(encoded, costs)


def with_aws_costs(encoded: str, costs: aws_costs.AwsCosts) -> str:
    return encoded[:-1] + ',"aws_costs":' + json.dumps(costs, separators=(",", ":")) + "}"


def schedule_field(schedule: scheduled_runs.Timeline | scheduled_runs.TimelineUnavailable) -> str:
    return ',"scheduled_runs":' + json.dumps(schedule, separators=(",", ":"))


def published_report(body: str, schedule: str) -> ReportFile:
    """A late schedule can replace its own field without a new cost read."""
    text = body[:-1] + schedule + "}" if schedule else body
    return ReportFile(text, hashlib.sha256(text.encode()).hexdigest()[:REPORT_VERSION_LENGTH])


def report_file(report: ReportSections | charts.IndexUnavailable,
                costs: aws_costs.AwsCosts | None = None,
                schedule: scheduled_runs.Timeline | scheduled_runs.TimelineUnavailable | None = None) -> ReportFile:
    return published_report(report_body(report, costs), schedule_field(schedule) if schedule is not None else "")


class SwapTotals(TypedDict):
    used_bytes: int
    capacity_bytes: int
    builds_ci_bytes: int
    outside_bytes: int
    reserve_share_percent: int
    # Swap-in within the window, at most the swap outside builds and CI.
    swap_in_window_bytes: int
    window_seconds: int


class BuildReserveBasis(TypedDict):
    """Build reserved is the share of room to grow, plus memory held between steps and needs with no use reading."""
    growth_bytes: int
    growth_kept_bytes: NotRequired[int]
    share_percent: int
    between_steps_bytes: int
    unread_bytes: int


def build_reserve_basis(room: admission_records.MemoryRoom, share_percent: int) -> BuildReserveBasis:
    parts = [admission_records.keep_aside_parts(hold.memory, share_percent) for hold in room.runs]
    return {"growth_bytes": sum(part.growth for part in parts),
            "growth_kept_bytes": sum(part.growth_kept for part in parts), "share_percent": share_percent,
            "between_steps_bytes": sum(part.between_steps for part in parts),
            "unread_bytes": sum(part.unread for part in parts)}


class MoveNotice(TypedDict):
    """A saved move record that waits for the queue, or the reason the queue refused it."""
    unit: str
    detail: str


class ApprovedMoveNote(TypedDict):
    """The approved move of the exact waiting run or kept place (List 408)."""
    from_place: int
    to_place: int
    at: str
    by: str
    words: str
    grant: bool


class OutsideQueueProcess(TypedDict):
    kill_ref: NotRequired[str]
    pid: int
    start_time: str
    unit: str
    owner: str
    command: str
    age_seconds: float
    current_cpu: float | None
    cpu_seconds: float


class MemoryPage(TypedDict):
    colors: PageColors
    staff_names: NotRequired[dict[str, str]]
    unit_open: NotRequired[str]
    role_labels: NotRequired[dict[str, staff_names.RoleLabel]]
    ok: bool
    read_at: float
    fresh_until: float
    render_seconds: float
    total: float
    available: float
    cap: float | admission_records.CapUnavailable
    floor: float
    cap_text: str
    shortfall: float
    used: float
    reserved: float
    taken: float
    room: float
    room_source: Literal["free"]
    limit: str
    ram: RamBlocks
    memory_status: MemoryStatus
    waiting: int
    smallest_need: float
    pressure: str
    swap: SwapTotals
    build_reserve: BuildReserveBasis
    walk: list[RunRow | CloudRunRow | MacBuildRow | MacReadingUnavailableRow]
    waiters: list[WaitRow | CloudWaitRow]
    finished_merge_groups: NotRequired[dict[str, _MergeOutcomes]]
    # Held places show among the waiters in arrival order; the page places them by since.
    held_places: list[HeldPlaceRow]
    move_revision: NotRequired[str]
    move_line: NotRequired[admission_records.QueueMoveLine]
    swap_by: list[SwapRow]
    move_notices: list[MoveNotice]
    mac_idle_alert: str
    targets: list[target_availability.TargetRow]
    local_targets: NotRequired[list[str]]
    off_targets: NotRequired[list[str]]
    cloud_slots_used: int
    cloud_slots: int
    tokens: TokenPool | TokenPoolUnavailable
    # Empty when the Tokens column holds counts; otherwise why the counts are unknown.
    token_counts: str
    psi: PressureValues
    limits: PressureLimits
    report_version: str
    swap_rows: int
    leftovers: list[LeftoverScope]
    outside_queue: list[OutsideQueueProcess]


class RetainedReading(MemoryPage):
    read_error: str
    error_at: float


@dataclass(frozen=True)
class NoGoodReading:
    pass


class PageUnavailable(TypedDict):
    ok: bool
    error: str
    read_at: float


def ci_runner_units(readings: Sequence[admission_records.UnownedSliceMemory]) -> tuple[Path, ...]:
    """Find runner services below the recorded CI slices."""
    return tuple(sorted({unit for memory in readings if memory.cgroup
                         for unit in Path(memory.cgroup).glob("github-runner-*.service") if unit.is_dir()}))


def ci_runner_name(unit: Path) -> str:
    return unit.name.removeprefix("github-runner-").removesuffix(".service")


class CIRunnerHistory:
    """Keep the last good reading for up to two incomplete process samples."""

    def __init__(self) -> None:
        self.last_good: dict[Path, tuple[int, int]] = {}

    def current(self, unit: Path, sample: RamReading | process_start.Unreadable | None) -> RamReading:
        if isinstance(sample, int):
            self.last_good[unit] = (sample, 0)
            return sample
        if ((sample is None or isinstance(sample, process_start.Unreadable))
                and (previous := self.last_good.get(unit)) is not None and previous[1] < 2):
            amount, misses = previous
            self.last_good[unit] = (amount, misses + 1)
            return amount
        _ = self.last_good.pop(unit, None)
        if isinstance(sample, process_start.Unreadable):
            return admission_records.ReadingUnavailable(sample.reason)
        return sample if sample is not None else admission_records.ReadingUnavailable("no live runner processes in the sample")


def read_ci_runner(
    members: set[int], processes: Mapping[int, gate.ProcessIdentity], cargo: set[int],
) -> RamReading | process_start.Unreadable | None:
    """Read service memory only when each live member is in the process table."""
    candidates = members - cargo
    if not candidates:
        return 0
    pids = candidates.intersection(processes)
    # The table omits ended processes and processes whose stat it could not read.
    for pid in candidates - pids:
        identity = process_start.proc_table_start(pid, PROC)
        if isinstance(identity, process_start.Unreadable):
            return identity
        if isinstance(identity, process_start.Started):
            return process_start.Unreadable(f"runner process {pid} is missing from the process table")
    use = gate.process_memory(pids, PROC).anonymous
    if isinstance(use, admission_records.RunUseUnavailable):
        # A status read can fail or lack valid RssAnon or RssShmem for more than two reads.
        return admission_records.ReadingUnavailable(use.reason)
    if use.bytes:
        return use.bytes
    # A process can exit during the memory read. Check if a zero sample has a live member.
    live = False
    for pid in pids:
        identity = process_start.proc_table_start(pid, PROC)
        if isinstance(identity, process_start.Unreadable):
            return identity
        live |= identity == process_start.Started(processes[pid].start)
    return 0 if live else None


def ci_runner_service_ram(
    units: Sequence[Path],
    steps: Iterable[tuple[admission_records.Reservation, admission_records.ExplainedRunningStep]],
    history: CIRunnerHistory | None = None,
) -> list[CIRunnerServiceRam]:
    """Read cgroup membership before the process table to exclude new Cargo children."""
    if history is not None:
        for unit in history.last_good.keys() - set(units):
            del history.last_good[unit]
    if not units:
        return []
    scopes: set[Path] = set()
    process_roots: dict[int, str] = {}
    for reservation, entry in steps:
        memory = entry.step.measured
        source = memory.anonymous_source if isinstance(memory, admission_records.MeasuredMemory) else None
        if isinstance(source, admission_records.ScopeSource):
            scopes.add(source.directory)
        else:
            process_roots[reservation["pid"]] = reservation["start_time"]
    membership = gate.ScopeMembershipPass()
    samples: dict[Path, set[int] | admission_records.ReadingUnavailable] = {}
    for unit in units:
        try:
            members = membership.read(unit)
            if members:
                scoped = {pid for scope in gate.owned_scope_roots(scopes, unit) for pid in membership.read(scope)}
                samples[unit] = set(members) - scoped
            elif history is not None:
                # A missing or empty service cgroup has no running service.
                _ = history.last_good.pop(unit, None)
        except (OSError, ValueError) as error:
            # A cgroup.procs read, a directory listing, or PID parsing can fail across reads.
            samples[unit] = admission_records.ReadingUnavailable(str(error))
    table_error: admission_records.ReadingUnavailable | None = None
    processes: dict[int, gate.ProcessIdentity] = {}
    if any(isinstance(sample, set) and sample for sample in samples.values()):
        try:
            processes = gate.process_table(PROC)
        except OSError as error:
            # An inaccessible proc directory can stay inaccessible.
            table_error = admission_records.ReadingUnavailable(str(error))
    cargo = gate.process_tree(process_roots, processes)
    history = history if history is not None else CIRunnerHistory()
    services: list[CIRunnerServiceRam] = []
    for unit, sample in samples.items():
        if isinstance(sample, admission_records.ReadingUnavailable):
            amount = sample
        elif table_error is not None and sample:
            amount = table_error
        else:
            amount = read_ci_runner(sample, processes, cargo)
        services.append({"name": ci_runner_name(unit), "bytes": history.current(unit, amount)})
    return services


def ci_service_shares(services: Sequence[CIRunnerServiceRam], charge: int) -> tuple[list[CIRunnerServiceRam], int]:
    """Divide the saved charge. Return the part that has no service reading."""
    measured = sum(known_bytes(service["bytes"]) for service in services)
    complete = all(isinstance(service["bytes"], int) for service in services)
    assigned = charge if measured and complete else min(charge, measured)
    if not measured or assigned == measured:
        return list(services), charge - assigned
    shares: list[CIRunnerServiceRam] = []
    cumulative = previous = 0
    for service in services:
        amount = service["bytes"]
        if isinstance(amount, int):
            cumulative += amount
            boundary = assigned * cumulative // measured
            service = CIRunnerServiceRam(name=service["name"], bytes=boundary - previous)
            previous = boundary
        shares.append(service)
    return shares, charge - assigned


def external_ci_owners(readings: Sequence[admission_records.UnownedSliceMemory],
                       steps: Mapping[str, tuple[admission_records.RunningStep, admission_records.Reservation]],
                       builds: Path) -> set[str]:
    """Find queued runs that the builds slice does not contain."""
    external = [memory for memory in readings if memory.cgroup
                and not Path(memory.cgroup).is_relative_to(builds)]
    scopes = tuple(Path(memory.cgroup) for memory in external)
    pids = {member.pid for memory in external if isinstance(memory.activity, ScopeProcesses)
            for member in memory.activity.members}
    owners: set[str] = set()
    for owner, (step, _) in steps.items():
        if not isinstance(step.measured, admission_records.MeasuredMemory):
            continue
        source = step.measured.anonymous_source
        if isinstance(source, admission_records.ScopeSource):
            if any(source.directory.is_relative_to(scope) for scope in scopes):
                owners.add(owner)
        elif isinstance(source, admission_records.ProcessSource) and step.pid in pids:
            owners.add(owner)
    return owners


def job_start_text(job_start: admission_records.JobStart, now: float, zone: tzinfo) -> str:
    """Show when the GitHub job of a CI step started, in the user zone, and its age."""
    started = targets.clock(datetime.fromtimestamp(job_start.started_at, UTC), zone)
    return f"{started} · {queue_view.duration_text(now - job_start.started_at)} ago"


def row_progress(steps: Sequence[admission_records.RunningStep], token_stage: str, *,
                 memory_paused: bool = False) -> RowProgress | TokenWaitProgress | NoProgress:
    """Use the newest step counter or token wait from the admission reading."""
    reason = "no admission counter"
    phase: Literal["building", "testing"]
    unit: Literal["modules", "units", "tests"]
    for step in sorted(steps, key=lambda step: step.started_at, reverse=True):
        counter = queue_view.step_counter(step)
        if isinstance(counter, progress.NoCounter):
            if isinstance(counter.token_wait, progress.TokenWait):
                wait: TokenWaitProgress = {"kind": "TokenWaitProgress", "stage": token_stage,
                                           "tokens": counter.token_wait.tokens}
                if memory_paused:
                    wait["memory_paused"] = True
                return wait
            reason = counter.reason
            continue
        if counter.phase == "modules" or counter.phase.startswith("suites"):
            phase, unit = "testing", "modules"
        elif counter.phase.startswith("test:"):
            phase, unit = "testing", "tests"
        elif counter.phase.startswith("build:"):
            phase, unit = "building", "units"
        else:
            reason = f"unknown counter phase: {counter.phase}"
            continue
        return {"kind": "RowProgress", "phase": phase, "done": counter.done,
                "total": counter.total, "percent": counter.percent, "unit": unit}
    return {"kind": "NoProgress", "reason": reason}


def step_runner(step: admission_records.RunningStep | admission_records.WaitingStep,
                runners: frozenset[str]) -> str:
    return step.ci_runner or (step.unit if not step.session_id and step.unit in runners else "")


def recorded_ci_label(step: admission_records.RunningStep | admission_records.WaitingStep,
                      runners: frozenset[str]) -> str:
    runner = step_runner(step, runners)
    if not runner:
        return ""
    return public_owner_name(step.session_name, step.session_id) or ci_step_label(runner, "")


def feed_step_labels(step: admission_records.RunningStep | admission_records.WaitingStep,
                     labels: Mapping[str, unit_labels.UnitLabels], runners: frozenset[str]) -> unit_labels.UnitLabels:
    """Use the CI runner record instead of an absent staff owner."""
    if runner := step_runner(step, runners):
        return unit_labels.UnitLabels("hana CI", "hana CI", runner)
    return step_labels(step, labels)


@dataclass(frozen=True)
class StepPageOwner:
    labels: unit_labels.UnitLabels
    caller: str = ""
    unit: UnitCell = ""

    def fields(self, *, ci_label: str = "") -> PageOwnerLabels:
        return page_owner_labels(self.labels, ci_label=ci_label, unit=self.unit, caller=self.caller)


@dataclass(frozen=True)
class LocalStepName:
    """The visible name, tooltip title, and styled parts of a local row."""

    title: QueueRowName
    name: QueueRowName
    parts: list[staff_names.NamePart]


def local_step_name(step: admission_records.RunningStep | admission_records.WaitingStep, owner: StepPageOwner,
                    names: StepNames, labels: Mapping[str, unit_labels.UnitLabels], ci_label: str, job: StepJobReading
                    ) -> LocalStepName | NoNamedStep:
    what = row_what(step.what, "")
    if step.step in GATE_STEPS and not isinstance(job, StepJob) and not what:
        # A gate job that the feed cannot read shows only its owner.
        neutral = QueueRowName.owned(ci_label or step_owner_name(step, labels), "")
        return LocalStepName(neutral, neutral, staff_names.text_parts(neutral))
    title = (build_row_step(step.step, step.package, step.project, step.folder, names, kind=QueueKind.CI, what=what)
             if ci_label else build_row_step(step.step, step.package, step.project, step.folder, names, what=what))
    if isinstance(title, NoNamedStep):
        return title
    who = QueueKind.CI.value if ci_label else step_owner_name(step, labels)
    return LocalStepName(title, QueueRowName.owned(who, title), staff_names.row_parts(who, title, owner.labels.unit))


def step_page_owner(step: admission_records.RunningStep | admission_records.WaitingStep,
                    labels: Mapping[str, unit_labels.UnitLabels], runners: frozenset[str],
                    members: FeedStaff, local_host: str, *,
                    ci_label: str, reservation_caller: str = "") -> StepPageOwner:
    """Use the caller name and current staff labels."""
    if ci_label:
        identity = feed_step_labels(step, labels, runners)
        return StepPageOwner(identity)
    machine = admission_records.execution_host(step, local_host) if isinstance(step, admission_records.RunningStep) else local_host
    member = members.labels_for(step.session_id, machine, Path(step.folder))
    caller = codec.resolve_queue_caller(
        stored_caller=public_owner_name(step.session_name, step.session_id), reservation_caller=reservation_caller,
        staff_caller=member.session if member is not None else "")
    for current in (member, labels.get(step.session_id)):
        if current is not None and public_owner_name(current.owner_text, step.session_id):
            return StepPageOwner(current, caller, unit=staff_unit(current, missing="—"))
    identity = feed_step_labels(step, labels, runners)
    return StepPageOwner(replace(identity, showrunner="", unit=""), caller)


def between_steps_run_row(step: admission_records.RunningStep, memory: admission_records.UnownedSliceMemory,
                          owner: StepPageOwner, names: StepNames,
                          row_progress_reading: RowProgress | TokenWaitProgress | NoProgress) -> RunRow:
    """Show a live queue run between its steps with its owner, in the form of a hold between steps."""
    assert isinstance(activity := memory.activity, ScopeProcesses) and isinstance(run := activity.run, LiveBuildRun)
    return {**process_row_labels(ProcessName(leftover_program(step.pid, activity.program))),
            "item": step.item or admission_records.MISSING_ITEM,
            **owner.fields(), "between_steps": True, "state": "", "pid": run.pid,
            "detail": SWAP_NAMES["between"], "used": gib(memory.bytes), "run_folder": RunFolderNotReported(),
            "counted": 0.0, "reserved": 0.0, "started_at": step.started_at, "progress": row_progress_reading,
            "queued": False, "keep_text": "", "group": "", "parts": [],
            **job_notes(NotGateStep(), names, kind="between-steps")}


def mac_build_units(builds: Sequence[queue_view.MacBuild],
                    mac_claims: Sequence[claim_state.HeldClaim]) -> Mapping[int, unit_labels.UnitLabels]:
    """Use claims that match the build's checkout or submitting session."""
    if not builds:
        return {}
    claims = [claim.record for claim in mac_claims
              if claim.record.get("remote_host", "mac").rsplit("@", 1)[-1] == "mac"]
    leases = [lease for lease in remote_copy_records.held_remote_mirrors()
              if lease.identity.host.rsplit("@", 1)[-1] == "mac"]
    labels = unit_labels.unit_labels_for([claim["submitting_session"] for claim in claims], os.environ)

    def contains(folder: str, project: str) -> bool:
        folder = folder.removeprefix("/private")
        project = project.removeprefix("/private")
        if folder.startswith("~/"):
            folder = folder[1:]
            return project.endswith(folder) or folder + "/" in project
        if not Path(folder).is_absolute():
            return project.endswith("/" + folder) or "/" + folder + "/" in project
        return Path(project).is_relative_to(Path(folder))

    result: dict[int, unit_labels.UnitLabels] = {}
    for build in builds:
        sessions = {lease.session for lease in leases if contains(lease.identity.path, build.folder)}
        if build.session:
            sessions.add(build.session)
        matches = {labels[claim["submitting_session"]] for claim in claims
                   if claim["submitting_session"] in labels and
                   (not build.session or build.session == claim["submitting_session"]) and
                   (contains(claim["worktree"], build.folder) or
                    claim["submitting_session"] in sessions and
                    claim.get("repo_name", "") == build.repository)}
        if len(matches) == 1:
            result[build.pid] = next(iter(matches))
    return result


@dataclass(frozen=True)
class MacBuildSource:
    """The checkout, submitting session, and host of an offloaded build."""

    folder: str
    session: str
    host: str


def mac_verify_call_id(build: queue_view.MacBuild) -> str:
    if build.verify_call_id:
        return build.verify_call_id
    # Older readings may only record the Verify step's placement.
    episode = build.gate_placement.partition("/")[0]
    call_id, _, step = episode.rpartition("-step-")
    return call_id if step.isdecimal() else ""


def mac_verify_sources(call_ids: set[str]) -> dict[str, MacBuildSource]:
    """Read the indexed source calls after their placements leave the queue."""
    if not call_ids:
        return {}
    try:
        with closing(index.read_only()) as database:
            rows = cast(list[tuple[str, str, str, str]], database.execute(
                """SELECT id, COALESCE(NULLIF(worktree, ''), cwd, ''), COALESCE(session, ''), COALESCE(host, '')
                FROM calls WHERE id IN (SELECT value FROM json_each(?)) AND tool = 'verify.sh'""",
                (json.dumps(sorted(call_ids)),)).fetchall())
    except sqlite3.Error:
        # The report index can be absent or replaced during a refresh.
        return {}
    return {call_id: MacBuildSource(folder, session, host)
            for call_id, folder, session, host in rows if folder or session}


def mac_work_row(build: queue_view.MacBuild, reading: queue_view.MacBuildReading,
                 identity: unit_labels.UnitLabels, *, names: StepNames,
                 placed_step: admission_records.RunningStep | None = None, source_folder: str = "",
                 verify_source_missing: bool = False, tooltip_owner: TooltipOwnerOverride | None = None) -> MacBuildRow:
    """Keep Mac memory and its stage separate from natedev admission values."""
    label = ci_step_label(build.ci_runner, build.ci_job) if kill_action.mac_ci(build) else ""
    gate = queue_view.gate_label_text(build)
    # A placed run is the normal case, so its name leaves out the placement id; the other labels mark an exception.
    shown_gate = "" if build.gate_label == queue_view.MacGateLabel.PLACEMENT else gate
    verb, package = queue_view.mac_command_step(build)
    what = row_what(placed_step.what, "") if placed_step is not None else ""
    title_step = build_row_step(verb, package, build.repository, build.folder, RECORDED_STEP_NAMES,
                                kind=QueueKind.MAC, what=what)
    shown_step = title_step if what else recorded_step(verb, names)
    ci = kill_action.mac_ci(build)
    observed_name = build.source_name if placed_step is None and not source_folder else ""
    if observed_name:
        identity = unit_labels.UnitLabels("")
    unit = staff_unit(identity, missing="—")
    caller = observed_name or ("" if label or public_queue_text(identity.owner_text) else codec.select_queue_name(
        public_owner_name(identity.session, build.session)))
    if ci:
        who = QueueKind.CI.value
    elif observed_name:
        who = observed_name
    elif verify_source_missing:
        who = ""
    else:
        checkout = source_folder or (placed_step.folder if placed_step is not None else build.folder)
        who = owner_name(identity, "", caller, Path(checkout).name, build.repository)
    name = QueueRowName.owned(who, shown_step) if isinstance(shown_step, QueueRowName) else title_step
    display_name = name.with_mac_status(shown_gate)
    row_step = ""
    if isinstance(shown_step, QueueRowName):
        row_step = title_step if isinstance(unit, StaffUnitName) and not ci else shown_step
    parts = (staff_names.row_parts(who, shown_step, identity.unit) if isinstance(shown_step, QueueRowName)
             else staff_names.text_parts(name))
    parts.extend(staff_names.text_parts(" · " + shown_gate if shown_gate else ""))
    verify = placed_step.verify if placed_step is not None else admission_records.NotVerifyCall()
    placement_notes = gate_placement_notes(placed_step) if placed_step is not None else None
    words: Sequence[str] = ()
    if not isinstance(verify, admission_records.VerifyCall):
        try:
            words = build_command_words(shlex.split(build.command))
        except ValueError:
            pass
    row: MacBuildRow = {"kind": "mac-build", "row_owner": QueueRowName.owner_only(who), "row_step": row_step,
            "item": (placed_step.item if placed_step is not None else None) or admission_records.MISSING_ITEM,
            **queue_row_labels(title_step, display_name, unit=unit, ci_label=label, caller=caller),
            **call_notes(verify, placed_step.step if placed_step is not None else verb, words),
            **job_notes(NotGateStep(), names, step=verb, verify=verify, ci=ci),
            "name_parts": parts if staff_names.parts_text(parts) == display_name else staff_names.text_parts(display_name),
            **page_owner_labels(identity, ci_label=label, unit=unit, caller=caller), "gate_label": gate, "repository": build.repository,
            "pid": build.pid, "machine": "mac", "started_at": build.started_at, "read_at": reading.read_at,
            "used": gib(build.resident_bytes) if isinstance(build.resident_bytes, int) else build.resident_bytes,
            "stage": build.stage, "vcpus": queue_view.mac_command_jobs(build.command),
            "run_folder": run_folder(build.folder, reading.home),
            "progress": ({"kind": "RowProgress", "phase": "testing" if build.counter.phase.startswith("test:") else "building",
                          "done": build.counter.done, "total": build.counter.total, "percent": build.counter.percent,
                          "unit": "tests" if build.counter.phase.startswith("test:") else "units"}
                         if isinstance(build.counter, progress.ProgressCounter) else
                         {"kind": "NoProgress", "reason": build.counter.reason})}
    if ((placed_step is None or (not placed_step.ci_runner
            and not isinstance(placed_step.verify, admission_records.VerifyCall)))
            and (process := kill_action.mac_target(build))):
        row["kill_ref"] = process.candidate.reference
    if tooltip_owner is not None and not ci:
        title = row["title"]
        step = title["step"] if title["unit"] else row_step or title["step"]
        title_labels = unit_labels.make_labels(step, unit_labels.NoShowrunner(),
                                               unit_labels.DirectsUnit(tooltip_owner["unit"]))
        if title_labels.session == title_labels.unit:
            tooltip_owner = {**tooltip_owner, "step_is_unit": True}
        row["tooltip_owner_override"] = tooltip_owner
    if placement_notes is not None:
        row["runs_on"] = placement_notes["runs_on"]
        row["targets"] = placement_notes["targets"]
        row["mac_text"] = placement_notes["mac_text"]
        if "because" in placement_notes:
            row["because"] = placement_notes["because"]
        if "mac_state" in placement_notes:
            row["mac_state"] = placement_notes["mac_state"]
        if "because_parts" in placement_notes:
            row["because_parts"] = placement_notes["because_parts"]
    if isinstance(build.cpu_seconds, float):
        row["cpu"] = {"seconds": build.cpu_seconds}
    if isinstance(cpu := reading.cpu.share_for(build.pid, build.started_at), remote_use.BoxCpu):
        row["cpu_share"] = box_cpu_share(cpu)
    return row


def cloud_stage(row: wire.CloudRow) -> str:
    """Use the reported stage, or the state when the stage is absent."""
    if isinstance(row.progress, cloud_progress.CloudProgress):
        return row.progress.stage or ("testing" if row.progress.state == "running" else row.progress.state)
    return "testing" if isinstance(row.counter, progress.ProgressCounter) else ""


def machine_runs(spot: remote_use.SpotRetry, zone: tzinfo) -> list[MachineRun]:
    """List each AWS machine of a run, oldest first: the machines AWS ended, then the current one."""
    lost: list[MachineRun] = [{"started_at": machine.started_at, "ended_at": machine.ended_at,
                               "ended_text": targets.clock(datetime.fromtimestamp(machine.ended_at, UTC), zone)
                               if machine.ended_at > 0 else "", "aws_ended": machine.aws_ended}
                              for machine in spot.lost]
    return [*lost, {"started_at": spot.started_at, "ended_at": 0, "ended_text": "", "aws_ended": False}]


def cloud_row_progress(counter: progress.ProgressCounter | progress.NoCounter) -> RowProgress | NoProgress:
    if isinstance(counter, progress.NoCounter):
        return {"kind": "NoProgress", "reason": counter.reason}
    return {"kind": "RowProgress", "phase": "testing", "done": counter.done,
            "total": counter.total, "percent": counter.percent,
            "unit": "tests" if counter.phase.startswith("test:") else "modules"}


def need_in_next_part(steps: Sequence[admission_records.RunningStep]) -> bool:
    """Tell whether the run's need is the peak of the next part of the build, from its progress profile."""
    return any(isinstance(step.measured, admission_records.ProgressAdjustedMemory)
               and isinstance(step.measured.window, progress.WindowPeak) for step in steps)


def wait_why(reason: admission_records.WaitingStepReason) -> str:
    """Name the resource or queue action that a waiter needs."""
    match reason:
        case placement.AllTargetsExcluded():
            return reason.text()
        case admission_records.MachineChoiceWait():
            return "machine choice"
        case admission_records.NeedsMemory(attempt=admission_records.RetryAfterMemoryStop()):
            return admission_records.reason_phrase(reason, ())
        case admission_records.NeedsMemory():
            return "memory"
        case admission_records.BehindHead():
            return "its turn"
        case admission_records.TokenWaitingWaiter():
            return "Cargo token"
        case admission_records.StartSpacingWait():
            return "its turn"
        case admission_records.MemoryPressure(attempt=admission_records.RetryAfterMemoryStop()):
            return admission_records.reason_phrase(reason, ())
        case admission_records.MemoryPressure():
            return "memory pressure"
        case placement.CargoFolderWait():
            return "the build in the same Cargo folder" + admission_records.holders_text(reason.holders)
        case admission_records.BuildSpaceLow() | admission_records.BuildSpaceUnreadable():
            return "build space"
        case admission_records.GpuSlotWait():
            return "GPU slot" + admission_records.holders_text(reason.holders)
        case admission_records.RunLimitWait():
            return admission_records.run_limit_text(reason)
        case admission_records.EstimateExpired():
            return "memory"
        case admission_records.HomeHeld():
            return "build hold"
        case admission_records.ReadingUnavailable() | admission_records.PressureUnavailable():
            return "memory"
        case admission_records.ReadyForAdmission():
            return "its turn"
        case admission_records.HeadAdmissionStatus():
            return wait_why(reason.cause)
        case _:
            assert_never(reason)


def mac_hold_passes(routes: target_availability.MacRoutes, session_id: str,
                    candidates: Sequence[placement.CandidateEligibility]) -> bool:
    """Use the queue decision for a kept run from another session."""
    mac = routes.mac
    if not isinstance(mac, targets.TargetSnapshot) or not isinstance(state := mac.states[0], targets.Held):
        return False
    if session_id and state.holder_session == targets.HolderSession(session_id):
        return True
    return any(row.destination.target == mac.target.name and row.destination.provider == "mac"
               and (isinstance(row.eligibility, placement.AllowedHost)
                    or isinstance(row.eligibility, placement.TemporaryExclusion)
                    # The queue gives these reasons only after the hold and block checks pass.
                    and row.eligibility.reason in ("busy", placement.MAC_OUTAGE_WAIT))
               for row in candidates)


def mac_wait_reason(routes: target_availability.MacRoutes, folder: str,
                    candidates: Sequence[placement.CandidateEligibility], *, session_id: str = "") -> str:
    """Name the current Mac wait and use the repository scope from placement."""
    if mac_hold_passes(routes, session_id, candidates):
        return ""
    mac = routes.mac
    if isinstance(mac, targets.TargetSnapshot):
        state = mac.states[0]
        if isinstance(state, (targets.Free, targets.Running)):
            for candidate in candidates:
                destination = candidate.destination
                if (destination.target == mac.target.name and destination.provider == "mac"
                        and not isinstance(candidate.eligibility, placement.FixedExclusion)):
                    jobs = "; ".join(claim.record["what"] for claim in target_availability.working_claims(mac)
                                     if target_availability.same_repository(claim.scope, destination.scope))
                    return "busy with " + jobs if jobs else ""
    return routes.holds(folder)


def machine_wait_reasons(waiter: admission_records.WaitingStep, notes: TargetNotes,
                         mac_routes_by_target: Mapping[str, target_availability.MacRoutes],
                         note_routes: target_availability.MacRoutes) -> dict[str, str]:
    """Use the reason for each target in the waiting step's route."""
    admission_reason = ("" if isinstance(waiter.reason, admission_records.MachineChoiceWait)
                        else wait_why(waiter.reason))
    if isinstance(waiter.reason, admission_records.HomeHeld):
        admission_reason = home_hold_reason(waiter.reason)
    names = notes["targets"]
    result: dict[str, str] = {}
    for machine in names:
        candidates = [candidate.eligibility for candidate in waiter.placement_candidates
                      if candidate.destination.target == machine
                      and not isinstance(candidate.eligibility, placement.FixedExclusion)]
        provider = notes.get("target_providers", {}).get(machine)
        if provider is None:
            provider = next((row.destination.provider for row in waiter.placement_candidates
                             if row.destination.target == machine), None)
        local = provider == "local" if provider is not None else machine == LOCAL_TARGET
        reason = admission_reason if local else ""
        if reason in ("", "its turn") and candidates and not any(isinstance(state, placement.AllowedHost) for state in candidates):
            recorded = next((state.reason for state in candidates
                             if not isinstance(state, placement.AllowedHost) and state.reason), "")
            reason = ("AWS slot" if recorded == "cloud slots full"
                      else route_reason(placement.candidate_reason_words(recorded))) or reason
        mac_routes = mac_routes_by_target.get(machine)
        if mac_routes is not None:
            mac_held = mac_routes.blocked()
            if not reason or (mac_held and reason == "blocked"):
                note = notes.get("mac_state", "") if mac_routes is note_routes and not mac_held else ""
                reason = route_reason(note or mac_wait_reason(
                    mac_routes, waiter.folder, waiter.placement_candidates, session_id=waiter.session_id)) or reason
        if not reason and not candidates and len(names) == 1 and not waiter.placement_targets:
            reason = admission_reason
        result[machine] = reason or "—"
    return result


def names_local_memory_wait(
    cause: admission_records.WaitingStepReason,
) -> TypeGuard[admission_records.NeedsMemory | admission_records.MemoryPressure]:
    """The row names the local machine for a memory wait. A retry has its own reason."""
    return (isinstance(cause, (admission_records.NeedsMemory, admission_records.MemoryPressure))
            and not isinstance(cause.attempt, admission_records.RetryAfterMemoryStop))


def local_memory_wait_text(cause: admission_records.NeedsMemory | admission_records.MemoryPressure,
                           need: float, free: float) -> str:
    if isinstance(cause, admission_records.MemoryPressure):
        return f"{LOCAL_TARGET}: {wait_why(cause)}"
    return f"{LOCAL_TARGET}: needs {need:.1f} GiB of memory; {free:.1f} GiB is free"


def home_hold_reason(wait: admission_records.HomeHeld) -> str:
    return admission_records.held_text(wait) + hold_words.saved_words(wait.words, prefix=" | ")


AWS_SLOT_WAIT = "Waits for an AWS slot."
AWS_SLOTS_FULL_WAIT = "Waits for an AWS slot: all slots are in use."


def aws_first_lines(step: admission_records.WaitingStep) -> tuple[str, ...]:
    """Say that a Claude gate waits for AWS, and which machines wait for AWS to be off (nate, Dec 9 15:38)."""
    from scripts.build_targets.gate_targets import AWS_FIRST_REASON

    held = tuple(dict.fromkeys(candidate.destination.target for candidate in step.placement_candidates
        if isinstance(candidate.eligibility, placement.TemporaryExclusion)
        and candidate.eligibility.reason == AWS_FIRST_REASON))
    if not held:
        return ()
    full = isinstance(step.aws_gate_refusal, admission_records.AwsGateLimitReached) or any(
        candidate.destination.provider == "scaler" and candidate.eligibility == admission_state.CLOUD_SLOTS_FULL
        for candidate in step.placement_candidates)
    machines = held[0] if len(held) == 1 else ", ".join(held[:-1]) + " and " + held[-1]
    return (AWS_SLOTS_FULL_WAIT if full else AWS_SLOT_WAIT, f"{machines} take Claude gates only while AWS is off.")


def waiting_candidate_reasons(step: admission_records.WaitingStep) -> str:
    """Pair each candidate with the reason from the completed queue pass."""
    if isinstance(step.reason, placement.AllTargetsExcluded):
        return step.reason.text()
    reasons: dict[str, str] = {}
    aws = admission_records.aws_gate_state_text(step.aws_gate_refusal)
    mac_assignment_wait = False
    local_cause = step.reason.cause if isinstance(step.reason, admission_records.HeadAdmissionStatus) else step.reason
    # The row reason names the natedev memory wait (List 2603), so this line leaves it out.
    memory_phrase = local_memory_wait_phrase(step)
    for candidate in step.placement_candidates:
        state = candidate.eligibility
        destination = candidate.destination
        if state == placement.FixedExclusion(placement.MAC_PERMISSION_WITHOUT_PLACE):
            reasons[destination.target] = placement.MAC_PERMISSION_WITHOUT_PLACE
            continue
        if isinstance(state, placement.FixedExclusion) or (aws and destination.provider == "scaler"):
            continue
        if repeats_memory_wait(candidate, memory_phrase):
            continue
        if destination.provider == "local" and isinstance(local_cause, admission_records.HomeHeld):
            reason = home_hold_reason(local_cause)
        elif destination.provider == "local" and isinstance(local_cause, admission_records.BuildSpaceHold):
            reason = reason_phrase(local_cause, ())
        elif isinstance(state, placement.AllowedHost):
            if destination.provider == "local" and memory_phrase:
                continue
            reason = wait_why(local_cause) if destination.provider == "local" else "eligible"
        else:
            reason = placement.candidate_reason_words(state.reason)
            if destination.provider == "mac" and reason.startswith(
                    (placement.MAC_ASSIGNMENT_HOLD_PREFIX, placement.LOST_MAC_CLAIM_PREFIX)):
                mac_assignment_wait = True
            if reason == placement.PLACEMENT_REASON_TEXT["busy"]:
                reason = "busy"
        _ = reasons.setdefault(destination.target, route_reason(reason) or GATE_REASON_NOT_RECORDED)
    if len(reasons) + bool(memory_phrase) > 1 or mac_assignment_wait or aws:
        parts = [f"{target}: {reason}" for target, reason in reasons.items()]
        if aws:
            parts.append(aws)
        return " · ".join(parts)
    return ""


def route_reason(reason: str) -> str:
    """Use a phrase for the route restriction."""
    phrases = {"step writes the tree": "edits the tree", "a direct cargo command runs where it starts": "direct cargo command"}
    phrase = phrases.get(reason, reason.strip().removeprefix("it "))
    return phrase.rstrip(".!?")


def read_stalls() -> PressureValues:
    """Read the current ten-second memory stall averages."""
    path = PROC / "pressure/memory"
    try:
        lines = read_proc_text(path).splitlines()
    except OSError:
        missing = PressureNotRecorded(f"Pressure is unreadable: {path}")
        return {"some": missing, "full": missing}
    values: PressureValues = {"some": PressureNotRecorded(f"Pressure is unreadable: {path}"),
                              "full": PressureNotRecorded(f"Pressure is unreadable: {path}")}
    for line in lines:
        fields = line.split()
        if not fields or fields[0] not in ("some", "full"):
            continue
        name = fields[0]
        for field in fields[1:]:
            if field.startswith("avg10="):
                try:
                    values[name] = float(field.removeprefix("avg10="))
                except ValueError:
                    values[name] = PressureNotRecorded(f"Pressure is unreadable: {path}")
    return values


class TokenPool(TypedDict):
    kind: Literal["TokenPool"]
    total: int
    free: int
    memory_floor_bytes: int
    paused: bool


class TokenPoolUnavailable(TypedDict):
    kind: Literal["TokenPoolUnavailable"]
    reason: str


# stevie prints one line for each option, in argument order: the memory floor in MiB, free tokens, total tokens.
STEVIE_POOL_OPTIONS = ("-a", "-t", "-j")


def stevie_output(program: Path) -> str:
    """Read the natedev jobserver pool; an error returns its reason."""
    limit = waits.read(waits.OwnWait.STEVIE_POOL)
    try:
        result = subprocess.run((str(program), *STEVIE_POOL_OPTIONS), capture_output=True, text=True,
                                timeout=limit.seconds, check=False)
    except subprocess.TimeoutExpired as error:
        raise ValueError(limit.limit_message("the Stevie token pool")) from error
    except OSError as error:
        raise ValueError(f"stevie did not answer: {error}") from error
    if result.returncode != 0:
        raise ValueError(f"stevie exited {result.returncode}: {result.stderr.strip()}")
    return result.stdout


def token_pool(available_bytes: int, program: Path) -> TokenPool | TokenPoolUnavailable:
    """The pool gives no token while MemAvailable is under its floor."""
    try:
        values = [int(value) for value in stevie_output(program).split()]
    except ValueError as error:
        return {"kind": "TokenPoolUnavailable", "reason": str(error)}
    if len(values) != len(STEVIE_POOL_OPTIONS) or min(values) < 0:
        return {"kind": "TokenPoolUnavailable", "reason": f"stevie printed {values}"}
    floor_mib, free, total = values
    floor = floor_mib * 1024 ** 2
    return {"kind": "TokenPool", "total": total, "free": free, "memory_floor_bytes": floor,
            "paused": available_bytes < floor}


@dataclass(frozen=True)
class TokenHolders:
    """The tokens each process held in steve's newest state dump."""
    held: Mapping[int, int]


@dataclass(frozen=True)
class TokenHoldersUnknown:
    reason: str


NO_TOKEN_DUMP_YET = TokenHoldersUnknown("waiting for a steve token dump")
STEVE_UNIT = "steve.service"
# systemctl must never ask for a password: the polkit rule allows this reload alone.
STEVE_DUMP_COMMAND = ("systemctl", "--no-ask-password", "reload", STEVE_UNIT)
STEVE_DUMP_DENIED = "Access denied"
STEVE_DUMP_DENIED_REASON = "no permission to request a steve token dump"
STEVE_DUMP_HEADER = re.compile(r"steve: currently (\d+) tokens available out of (\d+)")
STEVE_DUMP_HOLDER = re.compile(r"\s+PID (\d+)(?: \(.*\))? holds (\d+) tokens:")
STEVE_DUMP_DETAIL = re.compile(r"\s+(job 0x[0-9a-f]+ running for .*|\d+ processes waiting for a job token.*|PID \d+ is .*)")


def request_token_dump() -> str:
    """Ask steve to write its state to the journal; return the reason when it cannot."""
    limit = waits.read(waits.WaitSize.FAST)
    try:
        result = subprocess.run(STEVE_DUMP_COMMAND, capture_output=True, text=True,
                                timeout=limit.seconds, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"systemctl reload steve did not finish: {error}"
    if result.returncode == 0:
        return ""
    if STEVE_DUMP_DENIED in result.stderr:
        return STEVE_DUMP_DENIED_REASON
    message = next(iter(result.stderr.strip().splitlines()), "no message")
    return f"systemctl reload steve exited {result.returncode}: {message}"


def steve_journal(since_seconds: int) -> str:
    """Read steve's journal lines of the last since_seconds, each with its time."""
    limit = waits.read(waits.WaitSize.FAST)

    def read(files: list[str]) -> str:
        result = subprocess.run(("journalctl", "--unit", STEVE_UNIT, "--identifier=steve",
                                 "--output", "short-unix", "--no-pager", "--quiet",
                                 "--since", f"-{since_seconds}s", *files), capture_output=True, text=True,
                                timeout=limit.seconds, check=False)
        if result.returncode != 0:
            raise OSError(f"journalctl exited {result.returncode}: {result.stderr.strip()}")
        return result.stdout

    return journal_files.read_since(time.time() - since_seconds, read)


def token_holders(journal: str) -> TokenHolders | TokenHoldersUnknown:
    """Parse the newest complete dump; a dump is the header line and the indented lines after it.

    A dump is complete when its holder lines add up to the tokens its header says are taken.
    The journal can drop or cut lines, so an incomplete dump gives way to the one before it.
    """
    messages = [line.split(": ", 1)[1] for line in journal.splitlines() if ": " in line]
    starts = [index for index, message in enumerate(messages) if STEVE_DUMP_HEADER.fullmatch(message)]
    if not starts:
        return TokenHoldersUnknown("no recent steve token dump")
    for start in reversed(starts):
        header = STEVE_DUMP_HEADER.fullmatch(messages[start])
        assert header is not None
        held: dict[int, int] = {}
        for message in messages[start + 1:]:
            holder = STEVE_DUMP_HOLDER.fullmatch(message)
            if holder:
                held[int(holder[1])] = held.get(int(holder[1]), 0) + int(holder[2])
            elif not STEVE_DUMP_DETAIL.fullmatch(message):
                break
        if sum(held.values()) == int(header[2]) - int(header[1]):
            return TokenHolders(held)
    return TokenHoldersUnknown("incomplete steve token dumps")


def newest_token_holders(dump_seconds: int) -> TokenHolders | TokenHoldersUnknown:
    """Read the dump that the previous request wrote; an older dump is stale."""
    try:
        return token_holders(steve_journal(2 * dump_seconds))
    except (OSError, subprocess.TimeoutExpired) as error:
        return TokenHoldersUnknown(f"unreadable steve journal · {error}")


def parent_pid(pid: int) -> int:
    """Read the parent of pid, or 0 when the process is gone."""
    try:
        # The command name can hold spaces and parentheses, so read the fields after its last ")".
        return int(read_proc_text(PROC / str(pid) / "stat").rsplit(")", 1)[1].split()[1])
    except (OSError, IndexError, ValueError):
        return 0


PROCESS_DEPTH_LIMIT = 64


def tokens_by_run(holders: TokenHolders, run_pids: set[int]) -> dict[int, int]:
    """Charge each holder's tokens to its nearest ancestor that is a running step."""
    counts: dict[int, int] = {}
    for pid, tokens in holders.held.items():
        ancestor = pid
        for _ in range(PROCESS_DEPTH_LIMIT):
            if ancestor in run_pids:
                counts[ancestor] = counts.get(ancestor, 0) + tokens
                break
            ancestor = parent_pid(ancestor)
            if ancestor <= 1:
                break
    return counts


class ReportRefresh:
    """Reuse the report between scheduled reads until SQLite reports a commit."""

    def __init__(self, days: int) -> None:
        self.days: int = days
        self.page: charts.PageIndex | None = None
        self.identity: tuple[int, int] = (0, 0)
        self.version: int = -1
        self.encoded: str = ""

    def close(self) -> None:
        if self.page is not None:
            self.page.close()
            self.page = None

    def current(self, *, scheduled: bool) -> tuple[str, bool]:
        """Return the report and whether this call read it again."""
        try:
            status = index.read_path_in(root()).stat()
            identity = status.st_dev, status.st_ino
            if self.page is None or identity != self.identity:
                self.close()
                self.page = charts.PageIndex(index.read_only())
                self.identity = identity
                self.version = -1
            version = cast(tuple[int], self.page.connection.execute("PRAGMA data_version").fetchone())[0]
            if not scheduled and self.version == version:
                return self.encoded, False
            report = report_reading(self.days, self.page)
            self.encoded = report_body(report, None)
            self.version = version if isinstance(report, ReportSections) else -1
            return self.encoded, True
        except (OSError, sqlite3.Error):
            # Use the ordinary provider error when the index cannot stay open.
            self.close()
            return report_body(report_reading(self.days), None), True


def report_reading(days: int, page: charts.PageIndex | None = None) -> ReportSections | charts.IndexUnavailable:
    """Read the top costs from one provider result."""
    try:
        recent_days = conf.read("buildlog").whole("top_cost_recent_days")
        if days < recent_days:
            raise conf.Unusable(f"history_days={days} must be at least top_cost_recent_days={recent_days}")
        report = charts.page_data(days, n=3) if page is None else charts.page_data(days, n=3, page=page)
        if isinstance(report, charts.IndexUnavailable):
            return report
        top = report.top
        rows: list[ReportCost] = []
        if not isinstance(top.rows, charts.NoDataYet):
            for row in top.rows:
                window: dict[str, object] = ({"state": "matches recent"} if isinstance(row.window, charts.WindowMatchesRecent)
                          else charts.cost_json(row.window.value, 3600))
                span = charts.daily_range(row.days)
                rows.append({"machine": row.machine, "cause": row.cause,
                             "recent": charts.cost_json(row.recent, 3600 * top.recent_days),
                             "window": window, "range": [] if isinstance(span, charts.RangeUnavailable) else [span.low_hours, span.high_hours],
                             "share": cost_actions.share_text(row.share),
                             "action": cost_actions.action_text(row.action)})
        zone = user_zone()
        return ReportSections(days, tuple(rows), top.start.astimezone(zone).isoformat(),
                              top.end.astimezone(zone).isoformat(), top.recent_days, str(zone))
    except (OSError, ValueError, RuntimeError) as error:
        return charts.IndexUnavailable(str(error))


def swap_row(name: str, detail: str, amount: int, pool: SwapPool | Literal["all"], kind: SwapRowKind = "owner",
             category: SwapCategory = "") -> SwapRow:
    return {"name": name, "detail": detail, "swap": gib(amount), "bytes": amount, "kind": kind,
            "pool": pool, "category": category, "members": [], "owner_count": 0}


def swap_pool(path: Path) -> SwapPool:
    """Place a cgroup in the builds and CI pool or outside it, by its slice membership."""
    return "builds_ci" if BUILDS_CI_SLICES.intersection(path.relative_to(CGROUP).parts) else "outside"


class SwapReadingPass:
    """Read each selected cgroup counter once for one host reading."""

    def __init__(self, owners: Mapping[Path, SwapOwner]) -> None:
        self.owners: Mapping[Path, SwapOwner] = owners
        self.owner_ancestors: set[Path] = {parent for owner in owners for parent in owner.parents}
        self.counters: dict[Path, int | SwapUnavailable] = {}
        self.rows: dict[str, SwapRow] = {}
        self.agent_count: int = 0

    def counter(self, path: Path) -> int | SwapUnavailable:
        if path not in self.counters:
            try:
                self.counters[path] = int((path / "memory.swap.current").read_text())
            except (OSError, ValueError):
                self.counters[path] = SwapUnavailable(SWAP_NAMES["unavailable"].format(path=path / "memory.swap.current"))
        return self.counters[path]

    def children(self, path: Path) -> list[Path]:
        try:
            with os.scandir(path) as entries:
                return sorted(Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False))
        except OSError:
            return []

    def add(self, key: str, name: str, path: Path, detail: str, amount: int,
            kind: Literal["owner", "ungrouped"] = "owner", category: SwapCategory = "", *,
            detail_parts: Sequence[staff_names.NamePart] = ()) -> None:
        if not amount:
            return
        pool = swap_pool(path)
        key = f"{key}:{pool}" if kind == "ungrouped" else key
        if key in self.rows:
            row = self.rows[key]
            row["bytes"] += amount
            row["swap"] = gib(row["bytes"])
            row["detail"] += "; " + detail
            if "detail_parts" in row:
                row["detail_parts"].extend([*staff_names.text_parts("; "), *detail_parts])
            return
        self.rows[key] = swap_row(name, detail, amount, pool, kind, category)
        if detail_parts:
            self.rows[key]["detail_parts"] = list(detail_parts)
        owner = self.owners.get(Path(key))
        if owner is not None:
            identity = page_owner_labels(owner.identity)
            self.rows[key]["showrunner"] = identity["showrunner"]
            self.rows[key]["unit"] = owner.identity.unit
            self.rows[key]["owner_count"] = 1
            self.rows[key]["title_kind"] = owner.title_kind
        elif key == "ci":
            self.rows[key]["ci_label"] = SWAP_NAMES["ci"]

    def visit(self, path: Path) -> int:
        counter = self.counter(path)
        nested_owner = path in self.owner_ancestors
        category = SWAP_OWNER_SLICES.get(path.name, "")
        if path.name.startswith("session-") and path.name.endswith(".scope"):
            category = "desktop"
        leaf = path in self.owners or bool(category) or path.parent.name in ("app.slice", "background.slice")
        children = self.children(path) if not leaf or nested_owner or category == "agents" else []
        charged = 0
        shown = str(path.relative_to(CGROUP))
        if category == "agents":
            self.agent_count += sum(child.name.endswith(".scope") for child in children)
        if path in self.owners and not nested_owner:
            owner = self.owners[path]
            if isinstance(counter, int):
                parts = [*owner.detail, *staff_names.text_parts(" · " + shown)]
                self.add(str(path), owner.name, path, staff_names.parts_text(parts), counter, detail_parts=parts)
        elif category and not nested_owner:
            if isinstance(counter, int):
                self.add(category, SWAP_NAMES[category], path, shown, counter, category=category)
        elif path.parent.name in ("app.slice", "background.slice") and not nested_owner:
            if isinstance(counter, int):
                app = program_name(path)
                name = codec.select_queue_name(codec.format_queue_name(SWAP_NAMES["apps"], app=app))
                self.add(str(path), name, path, shown, counter)
        elif children:
            charged = sum(self.visit(child) for child in children)
            if isinstance(counter, int):
                if path in self.owners:
                    owner = self.owners[path]
                    self.add(str(path), owner.name, path, staff_names.parts_text(owner.detail), counter - charged,
                             detail_parts=owner.detail)
                elif category:
                    self.add(category, SWAP_NAMES[category], path, shown, counter - charged, category=category)
                else:
                    self.add("ungrouped", SWAP_NAMES["ungrouped"], path, shown, counter - charged, "ungrouped")
        elif isinstance(counter, int):
            self.add(str(path), path.name.removesuffix(".scope").removesuffix(".service").removesuffix(".slice"),
                     path, shown, counter)
        return counter if isinstance(counter, int) else charged


@dataclass(frozen=True)
class RecordedHostSwap:
    """Hold the host swap totals the admission decision used."""
    used: int
    capacity: int
    builds_ci: int


@dataclass(frozen=True)
class LiveHostSwap:
    """Read the host swap now; the builds and CI pool is its own group readings."""


LIVE_HOST_SWAP = LiveHostSwap()


def pool_rows(rows: Sequence[SwapRow], ungrouped: Sequence[SwapRow], pool: SwapPool, pool_bytes: int | LiveHostSwap,
              row_limit: int) -> list[SwapRow]:
    """Show one pool's largest groups, its smaller groups and its own reading difference."""
    main = [row for row in rows if row["category"]]
    others = [row for row in rows if not row["category"]]
    count = max(0, row_limit - len(main))
    visible = sorted(main + others[:count], key=lambda row: row["bytes"], reverse=True)
    smaller = others[count:]
    if smaller:
        smaller_row = swap_row(SWAP_NAMES["smaller"].format(count=len(smaller)),
            "; ".join(f"{row['name']}: {row['bytes']} B" for row in smaller),
            sum(row["bytes"] for row in smaller), pool, "smaller")
        smaller_row["members"] = [{"name": row["name"], "bytes": row["bytes"],
                                  "title_kind": row.get("title_kind", "program")} for row in smaller]
        smaller_row["owner_count"] = sum(row["owner_count"] for row in smaller)
        visible.append(smaller_row)
    visible.extend(ungrouped)
    difference = 0 if isinstance(pool_bytes, LiveHostSwap) else pool_bytes - sum(row["bytes"] for row in visible)
    if difference > 0:
        visible.append(swap_row(SWAP_NAMES["unattributed"], SWAP_NAMES["unattributed_detail"], difference, pool,
                                "unattributed"))
    elif difference < 0:
        visible.append(swap_row(SWAP_NAMES["difference"], SWAP_NAMES["difference_detail"], difference, pool,
                                "difference"))
    return visible


def read_swap(steps: Sequence[admission_records.RunningStep], labels: Mapping[str, unit_labels.UnitLabels],
              row_limit: int, names: StepNames, host: RecordedHostSwap | LiveHostSwap = LIVE_HOST_SWAP
              ) -> SwapReading | SwapUnavailable:
    """Account for host swap in two pools, with disjoint cgroup owners and an explicit difference in each pool."""
    owners: dict[Path, SwapOwner] = {}
    builds = gate.builds_slice_cgroup()
    for step in steps:
        memory = step.measured
        if not isinstance(memory, admission_records.MeasuredMemory) or gate.detached_tool_memory(memory, builds):
            continue
        source = memory.anonymous_source
        path: Path
        if isinstance(source, admission_records.ScopeSource):
            path = source.directory
        elif isinstance(memory, admission_records.UnownedSliceMemory) and memory.cgroup:
            path = Path(memory.cgroup)
        else:
            continue
        if path.is_relative_to(CGROUP) and path.name not in SWAP_OWNER_SLICES:
            identity = step_labels(step, labels)
            name = step_text(step, names, labels=labels)
            detail = staff_names.text_parts(staff_names.StaffReference(identity.session))
            title_kind: SwapTitleKind = "program"
            if step.step == SWAP_NAMES["between"]:
                name = identity.session or str(path.name)
                detail = staff_names.text_parts(SWAP_NAMES["between"])
                title_kind = "staff" if identity.session else "program"
            elif isinstance(memory, admission_records.UnownedSliceMemory):
                name = identity.session or memory.owner
                title_kind = "staff" if identity.session else "program"
            elif isinstance(memory, admission_records.CompilerServiceMemory):
                name = SWAP_NAMES["compiler"]
            _ = owners.setdefault(path, SwapOwner(name, detail, identity, title_kind))
    reading = SwapReadingPass(owners)
    for child in reading.children(CGROUP):
        _ = reading.visit(child)
    files_read = len(reading.counters)
    if isinstance(host, LiveHostSwap):
        path = PROC / "meminfo"
        try:
            values = {fields[0].removesuffix(":"): int(fields[1]) * 1024
                      for line in read_proc_text(path).splitlines()
                      if (fields := line.split()) and fields[0] in ("SwapTotal:", "SwapFree:")}
            capacity = values["SwapTotal"]
            used = capacity - values["SwapFree"]
        except (OSError, ValueError, KeyError, IndexError):
            return SwapUnavailable(SWAP_NAMES["unavailable"].format(path=path))
        files_read += 1
        builds_ci = sum(row["bytes"] for row in reading.rows.values() if row["pool"] == "builds_ci")
        pool_bytes: dict[SwapPool, int | LiveHostSwap] = {"outside": used - builds_ci, "builds_ci": host}
        source = SWAP_NAMES["host"].format(path=path)
    else:
        used, capacity, builds_ci = host.used, host.capacity, host.builds_ci
        pool_bytes = {"outside": used - builds_ci, "builds_ci": builds_ci}
        source = SWAP_NAMES["recorded"]
    if "agents" in reading.rows:
        reading.rows["agents"]["name"] = SWAP_NAMES["agents"].format(count=reading.agent_count)
        reading.rows["agents"]["owner_count"] = reading.agent_count
    rows = sorted((row for row in reading.rows.values() if row["kind"] == "owner"),
                  key=lambda row: row["bytes"], reverse=True)
    visible = [row for pool in SWAP_POOLS
               for row in pool_rows([row for row in rows if row["pool"] == pool],
                                    [row for row in reading.rows.values() if row["kind"] == "ungrouped" and row["pool"] == pool],
                                    pool, pool_bytes[pool], row_limit)]
    visible.append(swap_row(SWAP_NAMES["total"], source, used, "all", "total"))
    return SwapReading(used, capacity, builds_ci, visible, files_read)


def swap_text(rows: Sequence[SwapRow]) -> str:
    """Show the same swap rows and Total as the page."""
    return "\n".join(f"{row['name']}: {row['bytes']} B ({row['swap']:.6f} GiB) · {row['detail']}" for row in rows)


class ProgramRam(TypedDict):
    id: str
    name: str
    bytes: int


RamReading = int | admission_records.ReadingUnavailable


class RamBlocks(TypedDict):
    """Give each bar block one byte amount, from the recorded room and one attribution reading."""
    capture_time: float
    attribution_read_at: float
    total_bytes: RamReading
    available_bytes: int
    safety_target_bytes: int
    swap_target_bytes: int
    build_target_bytes: int
    room_bytes: int
    shortfall_bytes: int
    safety_covered_bytes: int
    swap_covered_bytes: int
    build_covered_bytes: int
    safety_missing_bytes: int
    swap_missing_bytes: int
    build_missing_bytes: int
    queued_builds_bytes: int
    build_tools_bytes: int
    rust_analyzer_bytes: int
    sccache_bytes: int
    python_tests_bytes: int
    waiting_runs_bytes: int
    other_build_tools_bytes: int
    # Live swap-backed use for each CI runner service.
    ci_services: list[CIRunnerServiceRam]
    # What builds may use: build tools, queued builds, CI, build reserved and free.
    cap_bytes: int
    agents_bytes: RamReading
    desktop_bytes: RamReading
    desktop_protection_bytes: RamReading
    programs: list[ProgramRam]
    other_programs_bytes: int
    smaller_programs_bytes: int
    smaller_program_count: int
    kernel_bytes: RamReading
    compressed_swap_bytes: RamReading
    kernel_structures_bytes: RamReading
    kernel_counters_bytes: RamReading
    kernel_no_counter_bytes: int
    cache_bytes: RamReading
    unattributed_bytes: int
    missing: list[str]
    agreement: Literal["agree", "disagree"]


MemoryStatusCode = Literal["unavailable", "gpu_slot", "pressure", "shortfall", "no_room", "one_running_memory_wait", "none"]


class MemoryStatus(TypedDict):
    code: MemoryStatusCode
    active_local_build_count: int
    next_need_bytes: int
    check_room_bytes: int


RAM_NAMES = {
    "system": "system services", "background": "background services", "sessions": "login sessions",
    "agents": "Agents", "desktop": "Desktop programs", "kernel": "Kernel, measured", "cache": "File and kernel cache",
}
RUST_ANALYZER = "rust-analyzer"
KERNEL_FIELDS = ("SUnreclaim", "KernelStack", "PageTables")
KERNEL_COUNTER_FIELDS = ("SecPageTables", "Percpu", "VmallocUsed")
# MemTotal less these fields and the kernel parts leaves the kernel memory that no counter names.
COUNTED_FIELDS = ("MemFree", "Active(anon)", "Inactive(anon)", "Active(file)", "Inactive(file)",
                  "Unevictable", "KReclaimable")
CACHE_FIELDS = ("Buffers", "Cached", "Shmem", "KReclaimable", "MemAvailable", "MemFree")


def scope_program(path: Path) -> str:
    """Name a run scope by its program only when every member runs that program."""
    try:
        programs = {read_proc_text(PROC / pid / "comm").strip()
                    for pid in (path / "cgroup.procs").read_text().split()}
    except OSError:
        programs = set[str]()
    if len(programs) != 1:
        return path.name.removesuffix(".scope")
    # A Nix wrapper runs as ".ghostty-wrapped"; its comm is cut to 15 bytes.
    return re.sub(r"^\.(.+)-wrap[a-z]*$", r"\1", programs.pop()) or path.name


def program_name(path: Path) -> str:
    """Name an app cgroup by its program: app-com.google.Chrome-41.scope gives Chrome."""
    name = path.name.removeprefix("app-").removesuffix(".scope").removesuffix(".service").removesuffix(".slice")
    if name.startswith("run-"):
        return scope_program(path)
    name = re.sub(r"(@.*|-[0-9]+|-[0-9a-f]{16,})$", "", name.replace("\\x2d", "-")).removeprefix("google-")
    return name.rsplit(".", 1)[-1] or path.name


def swap_backed_bytes(path: Path) -> int:
    """Read the anonymous plus shared memory of one cgroup: memory that only swap can free."""
    gate.check_memory_reading(path / "memory.stat")
    fields = dict(line.split() for line in (path / "memory.stat").read_text().splitlines())
    return int(fields["anon"]) + int(fields["shmem"])


def other_programs() -> dict[str, int]:
    """Read the programs outside builds, CI, agents and the desktop, by name, each cgroup charge once."""
    user = gate.user_manager_cgroup()
    groups: list[tuple[str, Path]] = [(program_name(child), child) for child in sorted((user / "app.slice").glob("*"))
                                      if child.is_dir() and child.name != "app-agents.slice"]
    groups += [(RAM_NAMES["background"], user / "background.slice"), (RAM_NAMES["system"], CGROUP / "system.slice"),
               (RAM_NAMES["system"], CGROUP / "init.scope")]
    groups += [(RAM_NAMES["sessions"], scope) for scope in sorted(user.parent.glob("session-*.scope"))]
    programs: dict[str, int] = {}
    for name, path in groups:
        try:
            amount = swap_backed_bytes(path)
        except (OSError, ValueError, KeyError):
            continue
        # Chrome and chrome are one program: join names that differ only in case, and keep the capitalized one.
        key = next((known for known in programs if known.lower() == name.lower()), name)
        shown = key if key != key.lower() else name
        programs[shown] = programs.pop(key, 0) + amount
    return programs


def meminfo_bytes() -> dict[str, int] | admission_records.ReadingUnavailable:
    """Read /proc/meminfo once, in bytes."""
    path = PROC / "meminfo"
    try:
        return {fields[0].removesuffix(":"): int(fields[1]) * 1024
                for line in read_proc_text(path).splitlines() if (fields := line.split()) and len(fields) >= 2}
    except (OSError, ValueError) as error:
        return admission_records.ReadingUnavailable(f"{path}: {error}")


def meminfo_fields(values: Mapping[str, int] | admission_records.ReadingUnavailable,
                   names: Sequence[str]) -> Mapping[str, int] | admission_records.ReadingUnavailable:
    if isinstance(values, admission_records.ReadingUnavailable):
        return values
    absent = [name for name in names if name not in values]
    return admission_records.ReadingUnavailable("meminfo lacks " + ", ".join(absent)) if absent else values


def kernel_reading(values: Mapping[str, int] | admission_records.ReadingUnavailable) -> RamReading:
    """Measure the kernel structures in RAM: unreclaimable slab, kernel stacks and page tables."""
    fields = meminfo_fields(values, KERNEL_FIELDS)
    if isinstance(fields, admission_records.ReadingUnavailable):
        return fields
    return sum(fields[name] for name in KERNEL_FIELDS)


def compressed_swap_reading() -> RamReading:
    """Read the RAM that holds compressed swap: mem_used_total, field 3 of each zram device mm_stat."""
    total = 0
    for path in sorted(SYS_BLOCK.glob("zram*/mm_stat")):
        try:
            total += int(path.read_text().split()[2])
        except (OSError, ValueError, IndexError) as error:
            return admission_records.ReadingUnavailable(f"{path}: {error}")
    return total


def memmap_reading() -> RamReading:
    """Read the page descriptors allocated after boot, from /proc/vmstat nr_memmap_pages."""
    path = PROC / "vmstat"
    try:
        pages = dict(line.split() for line in read_proc_text(path).splitlines())["nr_memmap_pages"]
        return int(pages) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, KeyError) as error:
        return admission_records.ReadingUnavailable(f"{path}: {error!r}")


def kernel_counters_reading(values: Mapping[str, int] | admission_records.ReadingUnavailable) -> RamReading:
    """Measure the other counted kernel memory: page descriptors, secondary page tables, per-CPU and vmalloc."""
    fields = meminfo_fields(values, (*KERNEL_COUNTER_FIELDS, "KernelStack"))
    if isinstance(fields, admission_records.ReadingUnavailable):
        return fields
    memmap = memmap_reading()
    if isinstance(memmap, admission_records.ReadingUnavailable):
        return memmap
    # With VMAP_STACK the kernel stacks are vmalloc pages; KernelStack already counts them.
    vmalloc = max(0, fields["VmallocUsed"] - fields["KernelStack"])
    return memmap + fields["SecPageTables"] + fields["Percpu"] + vmalloc


@dataclass(frozen=True)
class KernelRam:
    """Hold the three measured kernel parts and the kernel memory that no counter names."""
    compressed_swap: RamReading
    structures: RamReading
    counters: RamReading
    no_counter: int

    @property
    def total(self) -> RamReading:
        parts = (self.compressed_swap, self.structures, self.counters)
        unavailable = next((part for part in parts if isinstance(part, admission_records.ReadingUnavailable)), None)
        return unavailable if unavailable is not None else sum(known_bytes(part) for part in parts)


def kernel_ram(values: Mapping[str, int] | admission_records.ReadingUnavailable) -> KernelRam:
    """Measure the kernel parts; without every reading, the no-counter amount is 0."""
    structures, counters, compressed = kernel_reading(values), kernel_counters_reading(values), compressed_swap_reading()
    fields = meminfo_fields(values, ("MemTotal", *COUNTED_FIELDS))
    no_counter = 0
    if isinstance(fields, Mapping) and all(isinstance(part, int) for part in (structures, counters, compressed)):
        counted = sum(fields[name] for name in COUNTED_FIELDS)
        no_counter = max(0, fields["MemTotal"] - counted - known_bytes(structures) - known_bytes(counters)
                         - known_bytes(compressed))
    return KernelRam(compressed, structures, counters, no_counter)


def cache_reading(values: Mapping[str, int] | admission_records.ReadingUnavailable) -> RamReading:
    """Estimate the file and kernel cache outside available RAM; a negative estimate stays negative."""
    fields = meminfo_fields(values, CACHE_FIELDS)
    if isinstance(fields, admission_records.ReadingUnavailable):
        return fields
    pool = fields["Buffers"] + fields["Cached"] - fields["Shmem"] + fields["KReclaimable"]
    return pool - max(0, fields["MemAvailable"] - fields["MemFree"])


def slice_program_bytes(reading: admission_records.MeasuredMemory | admission_records.ReadingUnavailable) -> RamReading:
    """Take the anonymous plus shared memory of one slice reading."""
    if isinstance(reading, admission_records.ReadingUnavailable):
        return reading
    if isinstance(reading.anonymous, admission_records.AnonymousRunUse):
        return reading.anonymous.bytes
    return admission_records.ReadingUnavailable(reading.anonymous.reason)


@dataclass(frozen=True)
class BuildToolRam:
    """Hold the builds.slice program RAM that no queued build holds."""
    rust_analyzer: int
    sccache: int
    other: int
    python_tests: int = 0
    waiting_runs: int = 0

    @property
    def bytes(self) -> int:
        """Return tool memory before the saved CI charge."""
        return self.rust_analyzer + self.sccache + self.other + self.python_tests + self.waiting_runs


def python_test_command(command: tuple[str, ...]) -> bool:
    """Identify a Python test runner from its command line."""
    if not command:
        return False
    program = Path(command[0])
    if program.parts[-2:] != ("lib", "py") and not re.fullmatch(r"python(?:\d+(?:\.\d+)?)?", program.name):
        return False
    words = iter(command[1:])
    for arg in words:
        if arg == "--":
            arg = next(words, "")
        elif arg in LONG_VALUE_OPTIONS:
            _ = next(words, "")
            continue
        elif arg.startswith("--"):
            continue
        elif arg == "-":
            return False
        elif arg.startswith("-"):
            for index, flag in enumerate(arg[1:], 2):
                if flag == "m":
                    return (arg[index:] or next(words, "")) in {"unittest", "pytest"}
                if flag == "c":
                    return False
                if flag in VALUE_OPTIONS:
                    if not arg[index:]:
                        _ = next(words, "")
                    break
            continue
        name = Path(arg).name
        return name in ("pytest", "py.test") or name.startswith("test_") and name.endswith(".py")
    return False


class ToolProcessReader:
    """Read process evidence only for candidate tools and their ancestors."""
    def __init__(self) -> None:
        self.identities: dict[int, gate.ProcessIdentity | None] = {}
        self.commands: dict[int, tuple[str, ...]] = {}

    def identity(self, pid: int) -> gate.ProcessIdentity | None:
        if pid not in self.identities:
            self.identities[pid] = None
            try:
                fields = (PROC / str(pid) / "stat").read_bytes().rsplit(b") ", 1)[1].split()
                if fields[0] not in (b"Z", b"X"):
                    self.identities[pid] = gate.ProcessIdentity(int(fields[1]), fields[19].decode())
            except (OSError, ValueError, IndexError):
                pass
        return self.identities[pid]

    def command(self, pid: int) -> tuple[str, ...]:
        if pid not in self.commands:
            try:
                command = (PROC / str(pid) / "cmdline").read_bytes().decode(errors="replace")
                self.commands[pid] = tuple(command.removesuffix("\0").split("\0"))
            except OSError:
                self.commands[pid] = ()
        return self.commands[pid]

    def verify_shell(self, pid: int) -> bool:
        command = tuple(relaunch_command(self.command(pid)))
        if not command:
            return False
        program = Path(command[0]).name.lstrip("-")
        return program == "verify.sh" or (
            program in {"sh", "bash", "dash", "zsh", "ksh"}
            and any(Path(arg).name == "verify.sh" for arg in command[1:]))

    def verify_chain(self, pid: int) -> list[int]:
        """Find the chain from the queue owner to its Verify shell."""
        chain: list[int] = []
        seen: set[int] = set()
        while pid > 1 and pid not in seen:
            identity = self.identity(pid)
            if identity is None:
                break
            chain.append(pid)
            if self.verify_shell(pid):
                return chain
            seen.add(pid)
            pid = identity.parent
        return []

    def verify_helper(self, pid: int) -> bool:
        return any(Path(arg).name in {"local_release_wait.py", "tree_watch.py", "verify_helper.py"}
                   for arg in self.command(pid)[:2])


def tool_children(pid: int) -> set[int]:
    """Read the children of each thread in one queued process."""
    try:
        tasks = list((PROC / str(pid) / "task").iterdir())
    except OSError:
        return set()
    children: set[int] = set()
    for task in tasks:
        try:
            children.update(int(value) for value in (task / "children").read_text().split() if value.isdecimal())
        except OSError:
            continue
    return children


@dataclass(frozen=True)
class WaitingToolProcesses:
    """Hold the queued process trees and their Verify wrappers."""
    queued: set[int]
    wrappers: set[int]


def waiting_tool_processes(waiters: Sequence[admission_records.RankedWaiter],
                           reader: ToolProcessReader) -> WaitingToolProcesses:
    roots: dict[int, bool] = {}
    wrappers: set[int] = set()
    for row in waiters:
        pid = row["pid"]
        owner = reader.identity(pid)
        if owner is None or owner.start != row["start_time"]:
            continue
        chain = reader.verify_chain(pid)
        roots[pid] = bool(chain)
        if not chain:
            continue
        shell = chain[-1]
        wrappers.add(shell)
        wrappers.update(parent for parent in chain[1:-1] if reader.verify_helper(parent))
        roots[shell] = True

    queued: set[int] = set()
    pending = list(roots.items())
    while pending:
        pid, verify = pending.pop()
        if pid in queued:
            continue
        queued.add(pid)
        if verify and reader.verify_helper(pid):
            wrappers.add(pid)
        for child in tool_children(pid) - queued:
            identity = reader.identity(child)
            if identity is not None and identity.parent == pid:
                pending.append((child, verify))
    return WaitingToolProcesses(queued, wrappers)


def tool_group_members(path: Path) -> set[int]:
    procs = path / "cgroup.procs"
    gate.check_memory_reading(procs)
    try:
        return {int(pid) for pid in procs.read_text().split()}
    except (OSError, ValueError):
        return set()


def tool_group_children(path: Path) -> list[Path]:
    try:
        with os.scandir(path) as entries:
            return [Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False)]
    except OSError:
        return []


def read_target_switches() -> Mapping[str, limits_view.TargetSwitch]:
    """Reuse the switches until the live file changes."""
    path = conf.path(limits_view.LANE_SETTINGS_DOCUMENT)
    stamp = conf.file_stamp(path)
    if isinstance(stamp, conf.ConfigurationStamp):
        try:
            return configured_target_switches(path, stamp)
        except conf.Unusable:
            pass
    return {}


@lru_cache(maxsize=1)
def configured_target_switches(path: Path, stamp: conf.ConfigurationStamp) -> Mapping[str, limits_view.TargetSwitch]:
    """Read the switches from the stamped version of the live file."""
    with conf.report_key_changes():
        config = target_config.read_registry(path)
    if config.stamp != stamp or not isinstance(config.settings, dict):
        raise conf.Unusable("The target settings file is unavailable or changed during the read.")
    try:
        registered = target_config.machine_names(config)
    except target_config.ConfigError:
        registered = ()
    return limits_view.target_switches(config, dict.fromkeys((*limits_view.LANE_TARGETS, *registered)))


def direct_test_time_limit_seconds() -> float | None:
    """Check the live configuration stamp before reading the CPU limit."""
    path = conf.path("test_times")
    try:
        stamp = conf.ConfigurationStamp.from_stat(path.stat())
    except OSError:
        stamp = None
    return configured_cpu_limit(path, stamp)


@lru_cache(maxsize=1)
def configured_cpu_limit(path: Path, _stamp: conf.ConfigurationStamp | None) -> float | None:
    """Read the live CPU limit when its file changes."""
    key = "direct_test.time_limit_seconds"
    config = conf.read(path)
    if isinstance(config.settings, dict) and config.effective_key(key) in config.settings:
        try:
            return config.value(key, conf.positive_whole_seconds, recover_invalid=False)
        except conf.Unusable as error:
            print(f"memory feed: outside queue marks disabled: {error}", file=sys.stderr)
    else:
        print(f"memory feed: outside queue marks disabled: {key} missing in {path}", file=sys.stderr)
    return None


@dataclass(frozen=True)
class OutsideProcess:
    parent: int
    start: str
    ticks: int
    reaped_ticks: int
    zombie: bool


def read_outside_process(pid: int) -> OutsideProcess | None:
    try:
        fields = (PROC / str(pid) / "stat").read_bytes().rsplit(b") ", 1)[1].split()
        if fields[0] not in (b"X", b"x") and fields[19].isdigit():
            return OutsideProcess(int(fields[1]), fields[19].decode("ascii"),
                                  int(fields[11]) + int(fields[12]), int(fields[13]) + int(fields[14]),
                                  fields[0] == b"Z")
    except (OSError, ValueError, IndexError):
        pass
    return None


def outside_process_table() -> dict[int, OutsideProcess]:
    """Read CPU counters for live processes and zombies."""
    return {int(name): process for name in os.listdir(PROC) if name.isdecimal()
            and (process := read_outside_process(int(name))) is not None}


def outside_command_line(pid: int) -> tuple[str, ...]:
    try:
        line = read_proc_text(PROC / str(pid) / "cmdline").removesuffix("\0")
    except OSError:
        return ()
    return tuple(line.split("\0")) if line else ()


def outside_process_group(pid: int) -> Path | None:
    try:
        for line in read_proc_text(PROC / str(pid) / "cgroup").splitlines():
            if line.startswith("0::/"):
                return CGROUP / line[4:]
    except OSError:
        pass
    return None


@dataclass(frozen=True)
class OutsideCommand:
    row: OutsideQueueProcess
    sample_seconds: float
    over_limit: bool
    caller: staff.StaffRow | None = None


class OutsideCpuReadings:
    """Keep one CPU sample per live command."""

    def __init__(self) -> None:
        self.sampled_at: float | None = None
        self.samples: dict[tuple[int, str], float] = {}

    def update(self, commands: Sequence[OutsideCommand], now: float) -> None:
        elapsed = now - self.sampled_at if self.sampled_at is not None else 0
        samples: dict[tuple[int, str], float] = {}
        for command in commands:
            row = command.row
            key = (row["pid"], row["start_time"])
            samples[key] = command.sample_seconds
            previous = self.samples.get(key)
            if previous is not None and elapsed > 0:
                row["current_cpu"] = max(0.0, (command.sample_seconds - previous) * 100 / elapsed)
        self.samples = samples
        self.sampled_at = now


class StepCpuReadings:
    """Keep one CPU sample per running local step, so its row shows its share of the machine since the last read."""

    def __init__(self, cpu_count: int | None = None) -> None:
        self.cpu_count: int = cpu_count or os.cpu_count() or 1
        self.samples: dict[str, tuple[float, float]] = {}

    def update(self, seconds: Mapping[str, float], now: float) -> dict[str, float]:
        """Store each step's CPU seconds and return the percent of the machine since its last sample."""
        shares: dict[str, float] = {}
        for key, used in seconds.items():
            previous = self.samples.get(key)
            if previous is not None and now > previous[1]:
                shares[key] = max(0.0, (used - previous[0]) * 100 / (now - previous[1]) / self.cpu_count)
        self.samples = {key: (used, now) for key, used in seconds.items()}
        return shares


def is_codex_agent(command: Sequence[str]) -> bool:
    return bool(command) and (is_codex_process(command) or Path(command[0]).name == "codex-real")


def is_agent_command(command: Sequence[str]) -> bool:
    return is_claude_process(command) or is_codex_agent(command)


@dataclass(frozen=True)
class OutsideThreadHost:
    """The process hosts threads and has no session of its own."""


@dataclass(frozen=True)
class OutsideIdentityUnreadable:
    """The scan could not verify the agent's session."""


@dataclass(frozen=True)
class OutsideEnvironmentUnreadable:
    """The scan could not read the process environment."""


@final
class OutsideQueueScan:
    """Read current placement for one feed refresh."""

    def __init__(self, inputs: admission_records.QueueInputs, processes: dict[int, OutsideProcess],
                 staff_members: FeedStaff, builds: Path, *, for_table: bool) -> None:
        self.processes = processes
        self.staff_members = staff_members
        self.builds = builds
        self.ticks_per_second = os.sysconf("SC_CLK_TCK")
        self.boot_now = time.clock_gettime(time.CLOCK_BOOTTIME)
        self.groups: dict[int, Path | None] = {}
        self.for_table = for_table
        self.running = inputs.running
        self.gate_runs: dict[tuple[int, str], str] | None = None
        self.commands: dict[int, tuple[str, ...]] = {}
        self.native_sessions: dict[int, str | OutsideThreadHost | OutsideIdentityUnreadable] = {}
        self.herdr_pids: set[int] = set()
        self.codex_environments: dict[int, dict[str, str] | OutsideEnvironmentUnreadable] = {}
        self.children: dict[int, list[int]] = {}
        for pid, process in processes.items():
            self.children.setdefault(process.parent, []).append(pid)
        sources = [source for step in inputs.running if admission_records.running_has_reservation(step)
                                and isinstance(step.measured, admission_records.MeasuredMemory)
                                and isinstance(source := step.measured.anonymous_source, admission_records.ScopeSource)]
        self.admitted_scopes = {source.directory for source in sources}
        self.queued: set[int] = set()
        waiters = (row for _, row in inputs.ordered) if for_table else ()
        pending = [row["pid"] for row in (*inputs.reservations, *waiters)
                   if (owner := processes.get(row["pid"])) is not None and owner.start == row["start_time"]]
        pending.extend(run.pid for step in inputs.running if isinstance(run := step.run, LiveBuildRun)
                       and (process := processes.get(run.pid)) is not None and not process.zombie
                       and process.start == run.start_time)
        self.queue_ancestors: set[int] = set()
        if for_table:
            scope_pids = {pid for source in sources for pid in source.members if pid in processes
                          and (group := self.group(pid)) is not None and group.is_relative_to(source.directory)}
            self.queue_ancestors = {ancestor for pid in (*pending, *scope_pids) for ancestor in self.ancestors(pid)}
        while pending:
            pid = pending.pop()
            if pid not in self.queued:
                self.queued.add(pid)
                pending.extend(self.children.get(pid, ()))

    def scope_commands(self, scope: Path, pids: Iterable[int]) -> dict[int, tuple[str, ...]]:
        """Read arguments for live candidates in this scope."""
        commands: dict[int, tuple[str, ...]] = {}
        for pid in pids:
            group = self.group(pid)
            if group is not None and group.is_relative_to(scope) and not self.processes[pid].zombie:
                commands[pid] = self.command(pid)
        return commands

    def command(self, pid: int) -> tuple[str, ...]:
        if pid not in self.commands:
            self.commands[pid] = outside_command_line(pid)
        return self.commands[pid]

    @cached_property
    def claude_sessions(self) -> dict[tuple[int, str], str]:
        return {(record["pid"], start): record["sessionId"] for entry in sessions.read_registry().entries
                if (start := (record := entry.record).get("procStart"))}

    @cached_property
    def herdr_places(self) -> pane_reader.HerdrProcessPlacements:
        return pane_reader.herdr_places({pid for pid in self.herdr_pids
                                  if isinstance(environment := self.codex_environment(pid), dict)
                                  and environment.get("HERDR_PANE_ID") and not environment.get("TMUX_PANE")})

    def codex_environment(self, pid: int) -> dict[str, str] | OutsideEnvironmentUnreadable:
        if pid not in self.codex_environments:
            try:
                self.codex_environments[pid] = pane_reader.process_environment(pid)
            except (OSError, ValueError, HerdrFailure, subprocess.SubprocessError):
                self.codex_environments[pid] = OutsideEnvironmentUnreadable()
        return self.codex_environments[pid]

    def codex_session(self, pid: int) -> str | OutsideIdentityUnreadable:
        try:
            environment = self.codex_environment(pid)
            if isinstance(environment, OutsideEnvironmentUnreadable):
                return OutsideIdentityUnreadable()
            if environment.get("HERDR_PANE_ID") and not environment.get("TMUX_PANE"):
                place = self.herdr_places.get(pid)
            else:
                place = pane_reader.process_placement(pid, environment=environment)
            if isinstance(place, pane_reader.NotInHerdr):
                return pane_reader.codex_resume_thread(pid)
            if not isinstance(place, HerdrPlace):
                return OutsideIdentityUnreadable()
            client = pane_reader.HerdrReader(place.session)
            info = pane_reader.json_object(client.result("pane", "process-info", "--pane", place.pane).get("process_info"),
                                     "Codex pane process info")
            owner = pane_reader.pane_foreground(place, info)
            if not isinstance(owner, pane_reader.ProvedCodexForeground) or owner.pid != pid:
                return OutsideIdentityUnreadable()
            pane = pane_reader.json_object(client.result("pane", "get", place.pane).get("pane"), "Codex pane")
            native = pane_reader.read_foreground_pane_owner(owner, {**pane, "pane_id": place.pane})
            return native.current_identity if native.started == self.processes[pid].start else OutsideIdentityUnreadable()
        except (OSError, ValueError, HerdrFailure, subprocess.SubprocessError):
            return OutsideIdentityUnreadable()

    def read_native_session(self, pid: int, command: tuple[str, ...]) -> str | OutsideThreadHost | OutsideIdentityUnreadable:
        if is_claude_process(command):
            native = self.claude_sessions.get((pid, self.processes[pid].start), "")
        elif agent_program.codex_thread_host(list(command)):
            process = self.current_process(pid)
            return OutsideThreadHost() if process is not None and not process.zombie else OutsideIdentityUnreadable()
        else:
            native = self.codex_session(pid)
        if isinstance(native, OutsideIdentityUnreadable) or not native:
            return OutsideIdentityUnreadable()
        process = self.current_process(pid)
        return native if process is not None and not process.zombie else OutsideIdentityUnreadable()

    def parent_first(self, pids: set[int]) -> Iterable[int]:
        """Visit each candidate after its candidate ancestors."""
        visited: set[int] = set()
        for member in sorted(pids, reverse=True):
            branch: list[int] = []
            for pid in self.ancestors(member):
                if pid in visited:
                    break
                visited.add(pid)
                if pid in pids:
                    branch.append(pid)
            yield from reversed(branch)

    def ancestors(self, pid: int) -> Iterable[int]:
        visited: set[int] = set()
        while (process := self.processes.get(pid)) is not None and pid not in visited:
            visited.add(pid)
            yield pid
            parent = self.processes.get(process.parent)
            if parent is None or int(parent.start) > int(process.start):
                break
            pid = process.parent

    def agent_owner(self, pid: int) -> staff.StaffRow | None:
        for ancestor in self.ancestors(pid):
            if ancestor == pid or not is_agent_command(command := self.command(ancestor)):
                continue
            if ancestor not in self.native_sessions:
                self.native_sessions[ancestor] = self.read_native_session(ancestor, command)
            native = self.native_sessions[ancestor]
            if isinstance(native, OutsideThreadHost):
                continue
            if isinstance(native, OutsideIdentityUnreadable):
                return None
            if (owner := self.staff_members.members.by_current_session(native)) is not None:
                return owner
        return None

    def group(self, pid: int) -> Path | None:
        if pid not in self.groups:
            self.groups[pid] = outside_process_group(pid)
        return self.groups[pid]

    def command_tree(self, pid: int, launchers: set[int], seen: set[int]) -> list[int]:
        """Keep descendants outside the builds slice. Stop at an agent or launcher."""
        tree: list[int] = []
        pending = [pid]
        while pending:
            child = pending.pop()
            if child in seen or child in launchers:
                continue
            if child != pid:
                group = self.group(child)
                if group is not None and group.is_relative_to(self.builds):
                    continue
                command = self.command(child)
                if is_agent_command(command) or is_session_launcher(command):
                    continue
            seen.add(child)
            tree.append(child)
            pending.extend(pid for pid in self.children.get(child, ())
                           if int(self.processes[child].start) <= int(self.processes[pid].start))
        return tree

    def current_process(self, pid: int) -> OutsideProcess | None:
        process = read_outside_process(pid)
        return process if process is not None and process.start == self.processes[pid].start else None

    def command_row(self, pid: int, command: tuple[str, ...], seconds: float,
                    sample: float, *, over_limit: bool) -> OutsideCommand:
        process = self.processes[pid]
        script = command_script(command)
        label = (public_queue_text(Path(script or command[0]).name) or "Unknown command")[:80]
        row: OutsideQueueProcess = {"pid": pid, "start_time": process.start, "unit": "",
            "owner": "", "command": label, "cpu_seconds": seconds,
            "age_seconds": max(0.0, self.boot_now - int(process.start) / self.ticks_per_second), "current_cpu": None}
        return OutsideCommand(row, sample, over_limit)

    def find_owners(self, rows: list[OutsideCommand]) -> None:
        """Collect the Codex candidates before reading their shared Herdr placement."""
        over_limit = [command.row["pid"] for command in rows if command.over_limit]
        ancestors = {ancestor for pid in over_limit for ancestor in self.ancestors(pid) if ancestor != pid}
        self.herdr_pids.update(pid for pid in ancestors if is_codex_agent(argv := self.command(pid))
                               and not agent_program.codex_thread_host(list(argv)))
        for index, command in enumerate(rows):
            row = command.row
            pid = row["pid"]
            if not command.over_limit:
                continue
            caller = self.agent_owner(pid)
            if caller is not None and (owner := self.staff_members.fixed_owner_labels(caller.id)) is not None:
                row["unit"] = staff_unit(owner)
                row["owner"] = public_queue_text(owner.session)
            if self.for_table and pid > 1:
                row["kill_ref"] = (self.gate_run_reference(pid)
                                   or kill_action.OutsideKillCandidate(pid, row["start_time"], row["command"]).reference)
            rows[index] = replace(command, caller=caller)

    def gate_run_reference(self, pid: int) -> str:
        """A row below a test run with a stop route stops through that run, so both rows share one Kill (List 1010)."""
        if self.gate_runs is None:
            try:
                targets = kill_action.gate_targets(self.running, host_name(), lambda: self.staff_members.members,
                                                   lambda: gate.process_table(PROC))
            except (OSError, ValueError):
                targets = {}
            self.gate_runs = {(target.candidate.row_pid, target.candidate.row_start): reference
                              for reference, target in targets.items()}
        return next((reference for ancestor in self.ancestors(pid)
                     if (reference := self.gate_runs.get((ancestor, self.processes[ancestor].start)))), "")

    def has_queue_work(self, pids: Iterable[int], scopes: set[Path]) -> bool:
        return any(pid in self.queued or pid in self.queue_ancestors or (
            bool(scopes) and (group := self.group(pid)) is not None
            and any(group.is_relative_to(scope) for scope in scopes)) for pid in pids)


def outside_scope_pids(scope: Path, processes: Mapping[int, OutsideProcess]) -> set[int]:
    try:
        return gate.scope_members(scope).intersection(processes)
    except (OSError, ValueError):
        return set()


def is_session_launcher(command: tuple[str, ...]) -> bool:
    command = tuple(relaunch_command(command))
    return bool(command) and Path(command_script(command) or command[0]).name == "relaunch.py"


def is_outside_tree_wrapper(command: tuple[str, ...]) -> bool:
    return not command or (
        Path(command[0]).name.lstrip("-") in SHELLS and not command_script(("sh", *command[1:])))


NODE_VALUE_OPTIONS = frozenset({
    "-r", "--require", "--import", "--loader", "--experimental-loader", "-C", "--conditions",
    "--env-file", "--env-file-if-exists", "--inspect-port", "--icu-data-dir", "--openssl-config",
    "--experimental-policy", "--policy-integrity", "--redirect-warnings", "--trace-event-categories",
    "--trace-event-file-pattern", "--diagnostic-dir", "--test-concurrency", "--test-name-pattern",
    "--test-skip-pattern", "--test-reporter", "--test-reporter-destination", "--test-shard", "--test-timeout",
})


def outside_test_runner(command: tuple[str, ...]) -> bool:
    if python_test_command(command):
        return True
    program = parse_command_program(command, keep_path=True)
    if isinstance(program, OtherCommand):
        return False
    path, arguments = program
    name = Path(path).name
    if name == "gate.py":
        return "--promote-only" not in arguments
    if name in {"pytest", "py.test"} or name.startswith("test_") and name.endswith(".py"):
        return True
    if name == "verify.sh":
        args = arguments[2:] if arguments[:1] == ("--session-dir",) else arguments
        if not args:
            return False
        if "test" in args[0].split(","):
            return True
        value_options = verify_value_options()
        words = iter(args[1:])
        for word in words:
            if word in value_options:
                _ = next(words, "")
            elif word == "+" and next(words, "") == "test":
                return True
    if name == "cargo-nextest":
        args = arguments[1:] if arguments[:1] == ("nextest",) else arguments
        return parse.cargo_subcommand(args) in {"run", "r"}
    if name in kill_action.CARGO_PROGRAMS:
        index = parse.cargo_subcommand_index(arguments)
        if index is None:
            return False
        subcommand = arguments[index]
        if subcommand != "nextest":
            return subcommand in {"test", "t"}
        return parse.cargo_subcommand(arguments[index + 1:]) in {"run", "r"}
    if name == "node":
        words = iter(arguments)
        for word in words:
            if word == "--test":
                return True
            if (word in {"-", "--", "-e", "-p"} or word.partition("=")[0] in {"--eval", "--print"}
                    or not word.startswith("-")):
                break
            if word in NODE_VALUE_OPTIONS:
                _ = next(words, "")
    return False


def outside_agent_rows(scopes: Iterable[Path], scan: OutsideQueueScan, limit: float) -> list[OutsideCommand]:
    """Measure command trees below agents and session launchers."""
    rows: list[OutsideCommand] = []
    commands = {pid: command for scope in scopes
                for pid, command in scan.scope_commands(scope, outside_scope_pids(scope, scan.processes)).items()}
    agents = {pid for pid, command in commands.items() if is_agent_command(command)}
    launchers = {ancestor for pid in agents for ancestor in scan.ancestors(pid)}
    launchers.update(pid for pid, command in commands.items() if is_session_launcher(command))
    allowed = {pid for pid, command in commands.items() if command and pid not in launchers}
    seen: set[int] = set()
    for pid in scan.parent_first(allowed):
        if pid in seen or is_outside_tree_wrapper(commands[pid]):
            continue
        tree = scan.command_tree(pid, launchers, seen)
        if scan.has_queue_work(tree, scan.admitted_scopes):
            continue
        root_process = scan.current_process(pid)
        if root_process is None or root_process.zombie:
            continue
        # Read the root first so a child it reaps during the scan cannot count twice.
        members = {pid}
        has_test = scan.for_table and outside_test_runner(commands[pid])
        live = root_process.ticks
        limit_ticks = live + root_process.reaped_ticks
        for child in tree[1:]:
            member = scan.current_process(child)
            if (member is not None and member.parent in members
                    and int(scan.processes[member.parent].start) <= int(member.start)):
                members.add(child)
                limit_ticks += member.ticks + member.reaped_ticks
                if not member.zombie:
                    live += member.ticks
                    if scan.for_table and not has_test:
                        has_test = outside_test_runner(scan.command(child))
        if scan.for_table and not has_test:
            continue
        seconds = (live + root_process.reaped_ticks) / scan.ticks_per_second
        over_limit = limit_ticks / scan.ticks_per_second > limit
        rows.append(scan.command_row(pid, commands[pid], seconds, live / scan.ticks_per_second,
                                     over_limit=over_limit))
    return rows


def cgroup_cpu_seconds(scope: Path) -> float | None:
    """Read the CPU time charged to a cgroup, or None when its cpu.stat cannot be read."""
    stat = scope / "cpu.stat"
    gate.check_memory_reading(stat)
    try:
        for line in stat.read_text().splitlines():
            key, _, value = line.partition(" ")
            if key == "usage_usec":
                return int(value) / 1_000_000
    except (OSError, ValueError):
        pass
    return None


def detached_cpu_seconds(scope: Path) -> float:
    """Read the CPU time charged to the detached scope."""
    seconds = cgroup_cpu_seconds(scope)
    return 0.0 if seconds is None else seconds


def local_cpu_records() -> Path | None:
    """The sccache compile records, or None until cargo sends its compiles through the recorder (List 661)."""
    home = Path.home()
    return rustc_cpu.records_folder(home) if rustc_cpu.wrapper_active(home) else None


def step_cpu_use(step: admission_records.RunningStep, records: Path) -> CpuUse | None:
    """The step scope's own CPU time plus the sccache compiles that the scope asked for."""
    if not isinstance(step.measured, admission_records.MeasuredMemory):
        return None
    source = step.measured.anonymous_source
    if not isinstance(source, admission_records.ScopeSource):
        return None
    seconds = cgroup_cpu_seconds(source.directory)
    if seconds is None:
        return None
    return {"seconds": seconds + rustc_cpu.recorded_seconds(records, rustc_cpu.scope_record_name(source.directory))}


def outside_detached_row(scope: Path, scan: OutsideQueueScan, limit: float) -> OutsideCommand | None:
    # Only CPU charged to the detached scope counts, even when a child has its own build scope.
    seconds = detached_cpu_seconds(scope)
    pids = outside_scope_pids(scope, scan.processes)
    if any(scope.is_relative_to(admitted) for admitted in scan.admitted_scopes):
        return None
    nested = {admitted for admitted in scan.admitted_scopes if admitted.is_relative_to(scope)}
    if scan.has_queue_work(pids, nested):
        return None
    commands = scan.scope_commands(scope, pids)
    if any(is_agent_command(command) or is_session_launcher(command) for command in commands.values()):
        return None
    if scan.for_table:
        test_trees = {ancestor for pid, command in commands.items()
                      if outside_test_runner(command) and (runner := scan.current_process(pid)) is not None
                      and not runner.zombie
                      for ancestor in scan.ancestors(pid)}
        commands = {pid: command for pid, command in commands.items() if pid in test_trees}
    for pid in sorted(commands, key=lambda item: (scan.processes[item].parent in pids, int(scan.processes[item].start))):
        if (not is_outside_tree_wrapper(commands[pid])
                and (process := scan.current_process(pid)) is not None and not process.zombie):
            return scan.command_row(pid, commands[pid], seconds, seconds, over_limit=seconds > limit)
    return None


def detached_command_scope(scope: Path) -> bool:
    """Match the launcher's command scope to its run slice."""
    match = COMMAND_SCOPE.fullmatch(scope.name)
    return match is not None and scope.parent.name == f"builds-detached-{match['number'].replace('-', '')}.slice"


def outside_commands(inputs: admission_records.QueueInputs, staff_members: FeedStaff, limit: float, *,
                     for_table: bool) -> list[OutsideCommand]:
    """Measure command trees in agent scopes and CPU use in detached scopes."""
    agents = gate.user_manager_cgroup() / "app.slice" / "app-agents.slice"
    builds = gate.builds_slice_cgroup()
    detached = builds / "builds-detached.slice"
    agent_scopes = sorted(path for path in tool_group_children(agents) if path.suffix == ".scope")
    detached_groups = tool_group_children(detached)
    detached_scopes = [path for path in detached_groups if path.suffix == ".scope"]
    detached_scopes.extend(scope for run in detached_groups if run.suffix == ".slice"
                           for scope in tool_group_children(run) if detached_command_scope(scope))
    if not agent_scopes and not detached_scopes:
        return []
    try:
        processes = outside_process_table()
    except OSError:
        return []
    scan = OutsideQueueScan(inputs, processes, staff_members, builds, for_table=for_table)
    rows = outside_agent_rows(agent_scopes, scan, limit)
    rows.extend(row for scope in sorted(detached_scopes) if (row := outside_detached_row(scope, scan, limit)) is not None)
    scan.find_owners(rows)
    return rows


def outside_queue_processes(inputs: admission_records.QueueInputs, staff_members: FeedStaff,
                            cpu: OutsideCpuReadings | None = None, *, sampled_at: float | None = None,
                            for_table: bool = False) -> list[OutsideQueueProcess]:
    limit = direct_test_time_limit_seconds()
    commands = outside_commands(inputs, staff_members, limit, for_table=for_table) if limit is not None else []
    if cpu is not None:
        cpu.update(commands, time.monotonic() if sampled_at is None else sampled_at)
    rows = [command.row for command in commands if command.over_limit]
    return sorted(rows, key=lambda row: (-row["cpu_seconds"], row["pid"]))


def live_outside_kill_targets(reads: kill_action.LiveReads) -> dict[str, kill_action.OutsideKillTarget | kill_action.ProcessTarget]:
    """Read the current outside rows and their registered owners."""
    limit = direct_test_time_limit_seconds()
    if limit is None or host_name() != LOCAL_TARGET:
        return {}
    local = gate_targets.local_gate_name()
    if local != LOCAL_TARGET:
        return {}
    members = reads.members
    commands = outside_commands(outside_queue_inputs(reads.view), FeedStaff(members), limit, for_table=True)
    targets: dict[str, kill_action.OutsideKillTarget | kill_action.ProcessTarget] = {}
    for command in commands:
        row, caller = command.row, command.caller
        if "kill_ref" not in row:
            continue
        candidate = kill_action.OutsideKillCandidate(row["pid"], row["start_time"], row["command"])
        if caller is None:
            targets[candidate.reference] = kill_action.ProcessTarget(candidate, kill_action.RowProcess(local), "Unknown")
            continue
        route = kill_action.outside_stop_route(candidate, caller.id)
        if not isinstance(route, kill_action.NoStopRoute):
            targets[candidate.reference] = kill_action.OutsideKillTarget(
                candidate, route, *kill_action.notice_recipient(members, caller))
    return targets


def outside_queue_inputs(reading: admission_records.QueueRead) -> admission_records.QueueInputs:
    """Include the published waiters and reservations granted after the admission pass."""
    explanation = reading.explanation
    inputs = explanation.decided_from
    occupancy = explanation.local_occupancy
    return replace(inputs, ordered=(*inputs.ordered, *reading.ordered),
                   reservations=occupancy.reservations if occupancy is not None else inputs.reservations)


class ToolGroupKind(Enum):
    PYTHON_TESTS = auto()
    OTHER = auto()
    UNMARKED = auto()


@dataclass(frozen=True)
class ToolGroup:
    members: set[int]
    children: list[Path]
    kind: ToolGroupKind = ToolGroupKind.OTHER


def empty_tool_subtree(path: Path, charge: Callable[[Path], int]) -> bool:
    events = path / "cgroup.events"
    gate.check_memory_reading(events)
    try:
        # Empty test scopes can still hold memory. Keep their charges in the split.
        return "populated 0" in events.read_text().splitlines() and charge(path) == 0
    except (OSError, ValueError, KeyError):
        return False


def detached_tool_groups(detached: Path, excluded: set[Path], charge: Callable[[Path], int]) -> dict[Path, ToolGroup]:
    groups: dict[Path, ToolGroup] = {}
    pending = [(detached, ToolGroupKind.UNMARKED)]
    while pending:
        path, kind = pending.pop()
        if path in excluded or empty_tool_subtree(path, charge):
            continue
        # The detached launcher sets the scope name before the command starts.
        if path.suffix == ".scope":
            if path.stem.startswith("detached-python-tests-"):
                kind = ToolGroupKind.PYTHON_TESTS
            elif path.stem.startswith("detached-other-"):
                kind = ToolGroupKind.OTHER
        children = tool_group_children(path)
        groups[path] = ToolGroup(tool_group_members(path), children, kind)
        pending.extend((child, kind) for child in children)
    return groups


def waiting_tool_group(pid: int, builds: Path, outside: set[Path], excluded: set[Path]) -> Path | None:
    try:
        membership = (PROC / str(pid) / "cgroup").read_text().splitlines()
    except OSError:
        return None
    for line in membership:
        if line.startswith("0::/"):
            path = CGROUP / line[4:]
            if (path.is_relative_to(builds) or any(path.is_relative_to(root) for root in outside)
                    ) and excluded.isdisjoint((*path.parents, path)):
                return path
    return None


def detached_test_processes(members: set[int], reader: ToolProcessReader) -> set[int]:
    """Inherit a test runner's classification within the detached cgroups."""
    classified: dict[int, bool] = {}
    for member in members:
        chain: list[int] = []
        seen: set[int] = set()
        pid = member
        while pid in members and pid not in classified and pid not in seen:
            if python_test_command(reader.command(pid)):
                classified[pid] = True
                break
            seen.add(pid)
            chain.append(pid)
            identity = reader.identity(pid)
            if identity is None:
                break
            pid = identity.parent
        classified.update(dict.fromkeys(chain, classified.get(pid, False)))
    return {pid for pid, is_test in classified.items() if is_test}


def proportional_tool_bytes(pid: int) -> int:
    """Read the process's proportional anonymous and shared memory."""
    try:
        lines = (PROC / str(pid) / "smaps_rollup").read_text().splitlines()
    except OSError:
        return 0
    counters: dict[str, int] = {}
    for line in lines:
        if line.startswith(("Pss_Anon:", "Pss_Shmem:")):
            counters.update(gate.kib_fields(line.split()))
    if "Pss_Anon" in counters and "Pss_Shmem" in counters:
        return counters["Pss_Anon"] + counters["Pss_Shmem"]
    return 0


@dataclass(frozen=True)
class ToolGroupRam:
    python_tests_bytes: int = 0
    waiting_runs_bytes: int = 0


def shares_within_budget(budget: int, shares: ToolGroupRam, measured: int) -> ToolGroupRam:
    # Process shares and cgroup charges can differ across scopes or when processes move.
    # Divide the charge by all measured shares if they exceed the charge.
    if measured > budget:
        return ToolGroupRam(
            python_tests_bytes=shares.python_tests_bytes * budget // measured,
            waiting_runs_bytes=shares.waiting_runs_bytes * budget // measured)
    return shares


def split_tool_groups(builds: Path, outside: set[Path], excluded: set[Path], charged: set[int],
                      waiters: Sequence[admission_records.RankedWaiter]) -> dict[Path, ToolGroupRam]:
    """Read detached scopes and the specific cgroups of waiting wrappers."""
    reader = ToolProcessReader()
    waiting = waiting_tool_processes(waiters, reader)
    detached = builds / "builds-detached.slice"
    charges: dict[Path, int] = {}

    def charge(path: Path) -> int:
        if path not in charges:
            charges[path] = swap_backed_bytes(path)
        return charges[path]

    groups = detached_tool_groups(detached, excluded, charge)
    members = {pid for group in groups.values() for pid in group.members}
    non_tests = waiting.queued | waiting.wrappers | charged
    unmarked_members = {pid for group in groups.values() if group.kind is ToolGroupKind.UNMARKED for pid in group.members}
    tests = detached_test_processes(unmarked_members - non_tests, reader)
    for pid in waiting.wrappers - charged - members:
        path = waiting_tool_group(pid, builds, outside, excluded)
        if path is not None and path not in groups:
            groups[path] = ToolGroup(tool_group_members(path), tool_group_children(path))

    result: dict[Path, ToolGroupRam] = {}
    for path, group in groups.items():
        members = group.members
        group_tests: set[int] = set()
        if group.kind is ToolGroupKind.PYTHON_TESTS:
            group_tests = members - non_tests
        elif group.kind is ToolGroupKind.UNMARKED:
            group_tests = members & tests
        group_wrappers = (members & waiting.wrappers) - charged
        # For an unmarked group, estimate that all direct memory belongs to tests only if every live member qualifies.
        whole_test_scope = group_tests == members and (bool(members) or group.kind is ToolGroupKind.PYTHON_TESTS)
        if not (whole_test_scope or group_tests or group_wrappers):
            continue
        try:
            direct = charge(path) - sum(charge(child) for child in group.children)
        except (OSError, ValueError, KeyError):
            continue
        if direct <= 0:
            continue
        if whole_test_scope:
            result[path] = ToolGroupRam(python_tests_bytes=direct)
        elif group_wrappers == members:
            result[path] = ToolGroupRam(waiting_runs_bytes=direct)
        else:
            use = {pid: proportional_tool_bytes(pid) for pid in members}
            shares = ToolGroupRam(python_tests_bytes=sum(use[pid] for pid in group_tests),
                                  waiting_runs_bytes=sum(use[pid] for pid in group_wrappers))
            result[path] = shares_within_budget(direct, shares, sum(use.values()))
    return result


def build_tool_ram(running: Sequence[admission_records.RunningStep], queued_use: int,
                   waiters: Sequence[admission_records.RankedWaiter] = ()) -> BuildToolRam:
    """Split the existing tool budget after the queue and service charges."""
    builds = gate.builds_slice_cgroup()
    rust_analyzer = sccache = named_inside = 0
    outside: dict[Path, int] = {}
    excluded = {builds / "sccache.service"}
    charged: set[int] = set()
    for step in running:
        memory = step.measured
        if isinstance(memory, admission_records.MeasuredMemory) and admission_records.running_has_reservation(step):
            source = memory.anonymous_source
            if isinstance(source, admission_records.ScopeSource):
                excluded.add(source.directory)
                charged.update(source.members)
            elif isinstance(source, admission_records.ProcessSource):
                charged.update(item.pid for item in source.processes)
        if isinstance(memory, admission_records.CompilerServiceMemory):
            path = builds / "sccache.service"
        elif (isinstance(memory, admission_records.UnownedSliceMemory) and memory.cgroup
              and not memory.diagnostic and not gate.detached_tool_memory(memory, builds)):
            path = Path(memory.cgroup)
            if not isinstance(admission_records.recorded_service_state(memory), NotServiceSlice):
                excluded.add(path)
                if path.is_relative_to(builds):
                    named_inside += gate.ci_cap_use((memory,))
                continue
        else:
            continue
        try:
            amount = swap_backed_bytes(path)
        except (OSError, ValueError, KeyError):
            # The group ended after the capture: it holds no RAM now.
            continue
        inside = path.is_relative_to(builds)
        if isinstance(memory, admission_records.CompilerServiceMemory):
            # Each step's compilers count in that step's queued use, not in the compiler cache.
            jobs = sum(job.use.bytes for job in memory.jobs if isinstance(job.use, admission_records.AnonymousRunUse))
            amount = max(0, amount - jobs)
            sccache += amount
        elif step.step == SWAP_NAMES["between"]:
            # The queued hold counts the run between steps.
            excluded.add(path)
        elif isinstance(memory.activity, ScopeProcesses) and memory.activity.program == RUST_ANALYZER:
            rust_analyzer += amount
            excluded.add(path)
        elif not inside:
            outside[path] = outside.get(path, 0) + amount
            continue
        else:
            continue
        named_inside += amount if inside else 0
    try:
        slice_bytes = swap_backed_bytes(builds)
    except (OSError, ValueError, KeyError):
        slice_bytes = queued_use + named_inside
    inside_tools = max(0, slice_bytes - queued_use - named_inside)
    other = inside_tools + sum(outside.values())
    if not other:
        return BuildToolRam(rust_analyzer, sccache, other)
    outward_roots = gate.owned_scope_roots(outside, Path("/"))
    groups = split_tool_groups(builds, outward_roots, excluded, charged, waiters)
    inside = [amount for path, amount in groups.items() if path.is_relative_to(builds)]
    tests = sum(amount.python_tests_bytes for amount in inside)
    wrappers = sum(amount.waiting_runs_bytes for amount in inside)
    shares = shares_within_budget(inside_tools, ToolGroupRam(tests, wrappers), tests + wrappers)
    python_tests, waiting_runs = shares.python_tests_bytes, shares.waiting_runs_bytes
    for root in outward_roots:
        wrappers = sum(amount.waiting_runs_bytes for path, amount in groups.items() if path.is_relative_to(root))
        shares = shares_within_budget(outside[root], ToolGroupRam(waiting_runs_bytes=wrappers), wrappers)
        waiting_runs += shares.waiting_runs_bytes
    return BuildToolRam(rust_analyzer, sccache, other - python_tests - waiting_runs, python_tests, waiting_runs)


def queue_tool_ram(room: admission_records.MemoryRoom, inputs: admission_records.QueueInputs,
                   waiters: Sequence[admission_records.RankedWaiter]) -> BuildToolRam:
    """Read build tools with the queued charges from the same pass."""
    running = inputs.running
    reserved = (step for step in running if admission_records.running_has_reservation(step))
    steps = {gate.reservation_owner(reservation, step): (step, reservation)
             for step, reservation in zip(reserved, inputs.reservations, strict=True)}
    ci = gate.ci_readings(step.measured for step in running)
    ci_owners = external_ci_owners(ci, steps, gate.builds_slice_cgroup())
    queued_ci = sum(hold.memory.use.bytes for hold in room.runs if hold.memory.owner in ci_owners
                    and isinstance(hold.memory.use, admission_records.AnonymousRunUse))
    return build_tool_ram(running, room.used - queued_ci, waiters)


def known_bytes(value: RamReading) -> int:
    return value if isinstance(value, int) else 0


def ram_blocks(room: admission_records.MemoryRoom, tools: BuildToolRam, capture_time: float,
               program_rows: int, ci_services: Sequence[CIRunnerServiceRam] = ()) -> RamBlocks:
    """Give each bar block one amount: covered reserves, program RAM, the kernel, the cache and the rest.

    Build tools, queued builds, reserved memory and free memory add to the queue cap.
    """
    available, safety, swap, build = room.available, room.safety, room.agent_swap_demand, room.kept
    safety_covered = room.safety_covered
    swap_covered = room.swap_covered
    build_covered = room.build_covered
    agents = slice_program_bytes(gate.agents_memory())
    desktop = slice_program_bytes(gate.desktop_memory())
    values = meminfo_bytes()
    kernel, cache = kernel_ram(values), cache_reading(values)
    ranked = sorted(((name, amount) for name, amount in other_programs().items() if amount > 0),
                    key=lambda item: item[1], reverse=True)
    smaller = ranked[program_rows:]
    other_programs_bytes = sum(amount for _, amount in ranked)
    service_shares, unassigned_ci = ci_service_shares(ci_services, room.ci_use)
    other_tools = tools.other + unassigned_ci
    build_tools = tools.bytes + room.ci_use
    total: RamReading = (room.total if isinstance(room.total, int)
                         else admission_records.ReadingUnavailable("total RAM is not recorded"))
    named = (room.used + build_tools + known_bytes(agents) + known_bytes(desktop) + other_programs_bytes
             + known_bytes(kernel.total) + known_bytes(cache))
    unattributed = total - available - named if isinstance(total, int) else 0
    readings = ((RAM_NAMES["agents"], agents), (RAM_NAMES["desktop"], desktop),
                (RAM_NAMES["kernel"], kernel.total), (RAM_NAMES["cache"], cache))
    missing = [f"{name}: {value.reason}" for name, value in readings
               if isinstance(value, admission_records.ReadingUnavailable)]
    return {
        "capture_time": capture_time, "attribution_read_at": time.time(),
        "total_bytes": total, "available_bytes": available,
        "safety_target_bytes": safety, "swap_target_bytes": swap, "build_target_bytes": build,
        "room_bytes": room.room, "shortfall_bytes": room.shortfall,
        "safety_covered_bytes": safety_covered, "swap_covered_bytes": swap_covered, "build_covered_bytes": build_covered,
        "safety_missing_bytes": safety - safety_covered, "swap_missing_bytes": swap - swap_covered,
        "build_missing_bytes": build - build_covered,
        "queued_builds_bytes": room.used, "build_tools_bytes": build_tools, "rust_analyzer_bytes": tools.rust_analyzer,
        "sccache_bytes": tools.sccache, "python_tests_bytes": tools.python_tests, "waiting_runs_bytes": tools.waiting_runs,
        "other_build_tools_bytes": other_tools, "ci_services": service_shares,
        "cap_bytes": room.build_cap_bytes(tools.bytes),
        "agents_bytes": agents, "desktop_bytes": desktop, "desktop_protection_bytes": gate.desktop_guarantee(),
        "programs": [{"id": name.lower(), "name": name, "bytes": amount} for name, amount in ranked[:program_rows]],
        "other_programs_bytes": other_programs_bytes,
        "smaller_programs_bytes": sum(amount for _, amount in smaller), "smaller_program_count": len(smaller),
        "kernel_bytes": kernel.total, "compressed_swap_bytes": kernel.compressed_swap,
        "kernel_structures_bytes": kernel.structures, "kernel_counters_bytes": kernel.counters,
        "kernel_no_counter_bytes": min(kernel.no_counter, max(0, unattributed)), "cache_bytes": cache,
        "unattributed_bytes": unattributed, "missing": missing,
        "agreement": "disagree" if unattributed < 0 or known_bytes(cache) < 0 else "agree",
    }


def memory_status(explanation: admission_records.QueueExplanation, room: admission_records.MemoryRoom,
                  active_local_builds: int) -> MemoryStatus:
    """Give the one reason the next start waits, from the recorded admission result."""
    head = explanation.head
    pressure = explanation.decided_from.pressure
    check = head.room if isinstance(head, admission_records.HeadExplanation) else admission_records.RoomCheck(
        0, room.room, True, basis=admission_records.Fits())
    code: MemoryStatusCode = "none"
    if (isinstance(pressure, admission_records.PressureUnavailable)
            or isinstance(head, admission_records.HeadExplanation)
            and isinstance(head.cause, (admission_records.ReadingUnavailable, admission_records.PressureUnavailable))):
        code = "unavailable"
    elif isinstance(pressure, admission_records.MemoryPressure):
        code = "pressure"
    elif room.room == 0:
        code = "shortfall" if room.shortfall > 0 else "no_room"
    elif isinstance(head, admission_records.HeadExplanation) and isinstance(head.cause, admission_records.GpuSlotWait):
        code = "gpu_slot"
    elif (active_local_builds == 1 and isinstance(head, admission_records.HeadExplanation)
          and isinstance(head.cause, admission_records.NeedsMemory) and not check.passes
          and explanation.line.fitting == 0):
        code = "one_running_memory_wait"
    return {"code": code, "active_local_build_count": active_local_builds,
            "next_need_bytes": check.need, "check_room_bytes": check.room}


def action_name(action: approved_moves.MoveRun | approved_moves.GrantMoves | approved_moves.RevokeGrant) -> str:
    return ("Move" if isinstance(action, approved_moves.MoveRun)
            else "Grant" if isinstance(action, approved_moves.GrantMoves) else "End of a grant")


def move_notices(directory: Path, zone: tzinfo, progress: approved_moves.MoveProgress) -> list[MoveNotice]:
    try:
        status = approved_moves.action_status(directory, progress)
    except (OSError, ValueError, TypeError) as error:
        print(f"builds: cannot read move records: {error}", file=sys.stderr)
        return []
    notices: list[MoveNotice] = []
    for entry in status:
        if isinstance(entry, approved_moves.ActionNotApplied):
            detail = f"Not applied: {entry.reason}"
        else:
            saved = datetime.fromtimestamp(entry.written_at, zone).strftime("%H:%M %Z")
            detail = f"{action_name(entry.action)} saved at {saved}, waiting for the queue"
        notices.append({"unit": entry.unit, "detail": detail})
    return notices


def approved_progress(directory: Path) -> approved_moves.MoveProgress:
    try:
        return approved_moves.move_progress(directory)
    except (OSError, ValueError, TypeError) as error:
        print(f"builds: cannot read applied moves: {error}", file=sys.stderr)
        return approved_moves.MoveProgress()


def approved_move_notes(progress: approved_moves.MoveProgress, zone: tzinfo, members: staff.StaffSnapshot
                        ) -> dict[str, ApprovedMoveNote]:
    """Name, for each moved run or kept place, who moved it and nate's words for the move."""
    notes: dict[str, ApprovedMoveNote] = {}
    for key, move in progress.moves.items():
        reference = move.agent or move.actor
        member = members.by_member_reference(reference) if reference else None
        by = (member.name if member is not None
              else "nate in a plain shell" if move.actor == admission_records.PLAIN_SHELL_ACTOR else move.actor)
        notes[key] = {"from_place": move.from_place, "to_place": move.to_place,
                      "at": datetime.fromtimestamp(move.at, zone).strftime("%H:%M %Z"), "by": by, "words": move.words,
                      "grant": isinstance(move.approval, approved_moves.GrantApproval)}
    return notes


@target_config.command_configuration()
def reading(configuration: FeedConfiguration | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT,
            report_version: str = "", holders: TokenHolders | TokenHoldersUnknown = NO_TOKEN_DUMP_YET,
            *, program_memory: program_memory_feed.ProgramMemoryFeed | None = None,
            staff_source: Callable[[], staff_names.StaffNames] = staff_names.read,
            ci_history: CIRunnerHistory | None = None,
            outside_cpu: OutsideCpuReadings | None = None,
            outside_sampled_at: float | None = None,
            step_cpu: StepCpuReadings | None = None,
            merge_archive: MergeArchive | None = None,
            ci_jobs_refresh: ci_runs.RunnerJobsRefresh | None = None) -> MemoryPage:
    started = time.perf_counter()
    if isinstance(configuration, conf.UseConfiguredValue):
        configuration = read_configuration()
    with conf.report_key_changes():
        registry = target_config.read_registry(repository_if_fixture_missing=True)
    switches = read_target_switches()
    names = read_step_names()
    staff_display = staff_source()
    admission = root() / "admission"
    with codec.snapshot_staff(staff_display.members):
        published = queue_snapshot.read_view_snapshot(admission)
    aws_prices = RunningAwsPrices(admission, time.time(), published.written_at)

    parsed = published.reading
    admission_records.warn_configuration_diagnostics(parsed.diagnostics)
    explanation = parsed.explanation
    captured = explanation.room
    host = explanation.decided_from.host
    if not isinstance(captured, admission_records.MemoryRoom) or not isinstance(host, admission_records.HostMemory):
        raise RuntimeError("recorded room unavailable")
    snapshots = target_availability.read_snapshots()
    mac_reading = queue_view.read_mac_builds()
    mac_machine = conf.read_or_repository("machines").words("mac.hosts")[0]
    machine = host_name()
    run_homes = {mac_machine: mac_reading.home, machine: str(Path.home())}
    with staff.supplied_snapshot(staff_display.members):
        labels = unit_labels.unit_labels_for(
            [*(step.session_id for step in (*parsed.view.running, *parsed.view.waiting)),
             *target_availability.holder_sessions(snapshots)], os.environ)
    members = FeedStaff(staff_display.members)
    zone = user_zone()
    applied_moves = approved_progress(admission)
    move_notes = approved_move_notes(applied_moves, zone, staff_display.members)
    routes = target_availability.MacRoutes(snapshots, labels, zone)
    if isinstance(snapshots, target_availability.SnapshotsUnreadable):
        mac_routes_by_target = {MAC_TARGET: routes}
    else:
        mac_routes_by_target = {snapshot.target.name: routes if routes.is_mac(snapshot.target.name)
                                else target_availability.MacRoutes((snapshot,), labels, zone)
                                for snapshot in snapshots if snapshot.target.platform == "macos"}
    ci_readings = gate.ci_readings(entry.step.measured for entry in explanation.running)
    ci_units = ci_runner_units(ci_readings)
    ci_runners = frozenset(ci_runner_name(unit) for unit in ci_units)
    process_starts = {row["pid"]: row["start_time"] for row in explanation.decided_from.reservations}
    process_starts.update((row["pid"], row["start_time"]) for _, row in parsed.ordered)

    def local_job(step: admission_records.RunningStep | admission_records.WaitingStep) -> StepJobReading:
        if isinstance(step.job, StepJob):
            return step.job
        start = process_starts.get(step.pid, "") if isinstance(step.pid, int) else ""
        return step_job(step.step, step.pid, PROC, start_time=start)

    runner_jobs = ci_runs.saved_answer()
    processes: dict[int, gate.ProcessIdentity] | None = None
    land_groups, land_waits, finished_merge_groups = _land_queue_views(merge_archive or MergeArchive(), members)

    @lru_cache(maxsize=None)
    def merge_run(pid: int | admission_records.PidNotRecorded, start: str = "") -> tuple[int, str] | None:
        nonlocal processes
        if not isinstance(pid, int) or not land_groups:
            return None
        if processes is None:
            try:
                processes = gate.process_table(PROC)
            except OSError:
                processes = {}
        return _process_land(processes, land_groups, pid, start)

    def merge_fields(pid: int | admission_records.PidNotRecorded, start: str = "") -> _MergeGroupFields:
        land = merge_run(pid, start)
        if land is None or isinstance(view := land_groups[land], _LandMatch):
            return {}
        return {"merge_group": view}

    def step_process(step: admission_records.RunningStep | admission_records.WaitingStep,
                     ) -> tuple[int | admission_records.PidNotRecorded, str]:
        if isinstance(step, admission_records.RunningStep) and isinstance(step.owner_run, LiveBuildRun):
            return step.owner_run.pid, step.owner_run.start_time
        if isinstance(step.run, LiveBuildRun):
            return step.run.pid, step.run.start_time
        return step.pid, process_starts.get(step.pid, "") if isinstance(step.pid, int) else ""

    def step_merge_fields(step: admission_records.RunningStep | admission_records.WaitingStep) -> _MergeGroupFields:
        return merge_fields(*step_process(step))

    def merge_kill_reference(pid: int | admission_records.PidNotRecorded, start: str) -> str:
        """Each part of a merge test has the one Kill of its merge run."""
        land = merge_run(pid, start)
        return kill_action.MergeTestCandidate(*land, held_id="").reference if land is not None else ""

    def shared_kill_reference(step: admission_records.RunningStep) -> str:
        """The Kill of the merge test or of the GitHub run that owns the row."""
        if reference := merge_kill_reference(*step_process(step)):
            return reference
        run = kill_action.ci_candidate(step, runner_jobs)
        return run.reference if isinstance(run, kill_action.CiRunCandidate) else ""

    def running_kill_reference(run: kill_action.KillCandidate, step: admission_records.RunningStep) -> str:
        nonlocal processes
        verify = isinstance(step.verify, admission_records.VerifyCall)
        try:
            if processes is None:
                processes = gate.process_table(PROC)
            target = (kill_action.queued_target if verify else kill_action.copies_command_target)(
                run, members.members, processes)
        except (OSError, ValueError):
            return ""
        if isinstance(target, kill_action.NoStopRoute):
            return "" if verify else run.reference
        return target.candidate.reference

    def verify_owner_kill_reference(run: LiveBuildRun, session: str) -> str:
        """Use the Verify owner when the step has no local holder."""
        nonlocal processes
        if machine != "natedev":
            return ""
        try:
            if processes is None:
                processes = gate.process_table(PROC)
            target = kill_action.verify_owner_target(run, session, members.members, processes)
        except (OSError, ValueError):
            return ""
        return "" if isinstance(target, kill_action.NoStopRoute) else target.candidate.reference

    def remote_verify_kill_reference(step: admission_records.RunningStep) -> str:
        owner = kill_action.remote_verify_owner(step, machine)
        return (verify_owner_kill_reference(owner.run, owner.session)
                if isinstance(owner, kill_action.RemoteVerifyOwner) else "")

    def gate_kill_reference(step: admission_records.RunningStep) -> str:
        """A test run row gets Kill when its copies.py run has a checked gate.py child (List 1010)."""
        nonlocal processes
        run = kill_action.gate_candidate(step, machine, names)
        if not isinstance(run, kill_action.GateRunCandidate):
            return ""
        try:
            if processes is None:
                processes = gate.process_table(PROC)
            target = kill_action.gate_target(run, members.members, processes)
        except (OSError, ValueError):
            return ""
        return target.candidate.reference if isinstance(target, kill_action.GateKillTarget) else ""

    def local_call_notes(step: admission_records.RunningStep | admission_records.WaitingStep) -> CallNotes:
        nonlocal processes
        if isinstance(step.verify, admission_records.VerifyCall):
            return call_notes(step.verify, step.step)
        if not isinstance(step.pid, int) or not (start := process_starts.get(step.pid)):
            return {}
        words = recorded_process_words(step.pid, start)
        verb = step.step.partition(" ")[0]
        if not words and (verb in parse.CARGO_BUILD_VERBS or verb in ("cargo", "cargo-nextest", "fmt")):
            if processes is None:
                processes = gate.process_table(PROC)
            children = gate.process_tree({step.pid: start}, processes) - {step.pid}
            for pid in sorted(children):
                words = recorded_process_words(pid, processes[pid].start)
                if words:
                    break
        return call_notes(step.verify, step.step, words)

    builds = gate.builds_slice_cgroup()
    leftovers: list[LeftoverScope] = []
    for step, memory, activity in queue_view.leftover_processes(parsed.view.running):
        if gate.detached_tool_memory(memory, builds):
            continue
        identity = labels.get(activity.session_id)
        label = public_owner_name(identity.session, activity.session_id) if identity is not None else ""
        owner = label or recorded_caller_name(activity.session_id, activity.session_name)
        scope_members: list[LeftoverProcess] = [
            {"pid": member.pid, "program": leftover_program(member.pid, member.program)} for member in activity.members]
        if not scope_members:
            scope_members = [{"pid": step.pid, "program": leftover_program(step.pid, activity.program)}]
        leftovers.append({"owner": owner, "age": queue_view.duration_text(explanation.now - activity.started_at)
                          if activity.started_at else "not recorded", "used": gib(memory.bytes), "members": scope_members})
    tokens = token_pool(captured.available, configuration.stevie_program)
    memory_paused = tokens["kind"] == "TokenPool" and tokens["paused"]
    by_owner: dict[str, tuple[admission_records.RunningStep, admission_records.Reservation]] = {}
    steps_by_owner: dict[str, list[admission_records.RunningStep]] = {}
    trace_reservations: program_memory_feed.ReservationsByOwner = {}
    reserved_steps = (entry for entry in explanation.running if admission_records.running_has_reservation(entry.step))
    reservations = tuple(zip(explanation.decided_from.reservations, reserved_steps, strict=True))
    for reservation, entry in reservations:
        owner = gate.reservation_owner(reservation, entry.step)
        by_owner[owner] = entry.step, reservation
        steps_by_owner.setdefault(owner, []).append(entry.step)
        if program_memory is not None:
            trace_reservations.setdefault(owner, []).append((reservation, entry))
    ci_services = ci_runner_service_ram(ci_units, reservations, ci_history)
    tools = queue_tool_ram(captured, explanation.decided_from, explanation.ordered)
    ram = ram_blocks(captured, tools, explanation.now, configuration.other_rows, ci_services)
    missing = captured.unavailable_runs
    cap = admission_records.CapUnavailable(missing) if missing else gib(ram["cap_bytes"])
    safety = gib(captured.safety)
    used = gib(captured.used)
    total = gib(host.total) if isinstance(host.total, int) else used + gib(captured.available)
    reserved = gib(sum(run.bytes for run in captured.runs))
    trace_owners: list[str | admission_records.RunningStep] = []
    trace_rows: list[list[RunRow | MacBuildRow]] = []
    held_slots = {admission_records.run_owner(slot.run.pid, slot.run.start_time): slot
                  for slot in sorted((gate.between_steps(state) for state in explanation.decided_from.slots
                                      if gate.slot_in_force(state, explanation.now)),
                                     key=lambda slot: (slot.order_time, slot.reservation))}
    held_run_rows: dict[str, RunRow] = {}
    walk: list[RunRow] = []
    cpu_records = local_cpu_records()
    step_seconds: dict[str, float] = {}
    step_rows: dict[str, RunRow] = {}
    for hold in captured.runs:
        preparation_target = ""
        plan: admission_records.StepPlan | admission_records.NoStepPlan = admission_records.NoStepPlan()
        running = by_owner.get(hold.memory.owner)
        if running is None:
            step = None
            ci_label = ""
            job = NotGateStep()
            slot = held_slots.get(hold.memory.owner)
            if slot is None or isinstance(slot.identity, admission_records.HoldPredatesStepFacts):
                # Older holds contribute to the RAM totals without a separate row.
                continue
            item = slot.identity.item or admission_records.MISSING_ITEM
            if isinstance(lifetime := slot.lifetime, admission_records.PlannedHold):
                plan = lifetime.plan
            if isinstance(slot.identity.job, StepJob):
                job = slot.identity.job
            labels_for_slot = members.ended_step_labels(slot.identity)
            caller = codec.resolve_queue_caller(stored_caller=slot.identity.caller_name,
                                                staff_caller=labels_for_slot.session)
            title_step = ended_step_name(slot.identity, names, caller)
            if isinstance(title_step, NoNamedStep):
                continue
            owner = StepPageOwner(labels_for_slot, caller,
                                  unit=staff_unit(labels_for_slot))
            display_name = title_step
            parts = (staff_names.text_parts(staff_names.StaffReference(owner.unit))
                     if isinstance(owner.unit, StaffUnitName) and owner.unit == display_name else [])
        else:
            step, reservation = running
            item = step.item or reservation.get("item") or admission_records.MISSING_ITEM
            ci_label = recorded_ci_label(step, ci_runners)
            job = NotGateStep() if ci_label else local_job(step)
            reservation_caller = reservation.get("queue_waiter", {}).get("session_name", reservation.get("session_name", ""))
            owner = step_page_owner(step, labels, ci_runners, members, machine, ci_label=ci_label,
                                    reservation_caller=reservation_caller)
            preparation_target = step.assignment_target
            shown = replace(step, step=job_step(job, step.step), unit=owner.labels.unit)
            named = local_step_name(shown, owner, names, labels, ci_label, job)
            if isinstance(named, NoNamedStep):
                continue
            title_step, display_name, parts = named.title, named.name, named.parts
        detail = owner.labels.unit if step is not None else SWAP_NAMES["between"]
        use = gib(hold.memory.use.bytes) if isinstance(hold.memory.use, admission_records.AnonymousRunUse) else hold.memory.use
        run = hold.memory.run
        pid = (step.run.pid if isinstance(step.run, LiveBuildRun) else step.pid) if step is not None else (
            run.pid if isinstance(run, LiveBuildRun) else admission_records.PidNotRecorded())
        row_labels = queue_row_labels(title_step, display_name, unit=owner.unit, ci_label=ci_label, caller=owner.caller)
        step_host = admission_records.execution_host(step, machine) if step is not None else machine
        step_home = run_homes.get(step_host, "")
        run_key = hashlib.sha256(hold.memory.owner.encode()).hexdigest()[:24]
        merge_notes: _MergeGroupFields = (step_merge_fields(step) if step is not None else
                                         merge_fields(run.pid, run.start_time) if isinstance(run, LiveBuildRun) else {})
        walk.append({**row_labels,
                     "item": item,
                     **merge_notes,
                     "run_key": run_key,
                     "name_parts": parts if staff_names.parts_text(parts) == display_name else staff_names.text_parts(display_name),
                     **owner.fields(ci_label=ci_label), "between_steps": step is None,
                     "state": "", "pid": pid, "detail": detail, "used": use,
                     "run_folder": run_folder(step.folder, step_home) if step is not None else RunFolderNotReported(),
                     "counted": use + gib(hold.bytes) if isinstance(use, float) else use, "reserved": gib(hold.bytes),
                     "started_at": step.started_at if step is not None else 0,
                     "progress": row_progress(steps_by_owner.get(hold.memory.owner, ()),
                                              progress.TOKEN_WAIT_REASON, memory_paused=memory_paused),
                     "queued": True, "keep_text": "", "group": "", "parts": [],
                     "need": gib(hold.memory.need), "need_part": need_in_next_part(steps_by_owner.get(hold.memory.owner, ())),
                     **(step_target_notes(step, routes)
                        if step is not None and not ci_label else NO_TARGET_NOTES),
                     **(local_call_notes(step) if step is not None else CallNotes()),
                     **(job_notes(job, names, step=step.step, verify=step.verify, ci=bool(ci_label))
                        if step is not None else job_notes(job, names, kind="between-steps"))})
        walk[-1].setdefault("target_providers", {})[machine] = "local"
        if isinstance(plan, admission_records.StepPlan):
            walk[-1]["next_step"] = min(plan.number + 1, plan.count)
            walk[-1]["step_count"] = plan.count
        if preparation_target:
            walk[-1]["preparation_target"] = preparation_target
        if (cpu_records is not None and step is not None and step_host == machine
                and (cpu := step_cpu_use(step, cpu_records)) is not None):
            walk[-1]["cpu"] = cpu
            cpu_key = f"{hold.memory.owner}@{step.started_at}"
            step_seconds[cpu_key] = cpu["seconds"]
            step_rows[cpu_key] = walk[-1]
        if running is not None:
            stop_candidate = kill_action.candidate(*running, machine, ci=bool(ci_label))
            if reference := shared_kill_reference(running[0]):
                walk[-1]["kill_ref"] = reference
            elif (isinstance(stop_candidate, kill_action.KillCandidate)
                    and (reference := running_kill_reference(stop_candidate, running[0]))):
                walk[-1]["kill_ref"] = reference
            # A test run on natedev stops through its copies.py run, as on AWS (List 1010 row c).
            elif reference := gate_kill_reference(running[0]):
                walk[-1]["kill_ref"] = reference
        elif isinstance(held := held_slots.get(hold.memory.owner), admission_records.BetweenStepsSlot):
            reference = merge_kill_reference(held.run.pid, held.run.start_time)
            if not reference and isinstance(held.identity, admission_records.EndedStepFacts) and isinstance(held.identity.staff_id, str):
                reference = verify_owner_kill_reference(
                    held.run, kill_action.staff_session(members.members, held.identity.staff_id))
            if reference:
                walk[-1]["kill_ref"] = reference
        if step is None:
            held_run_rows[hold.memory.owner] = walk[-1]
        if program_memory is not None:
            trace_owners.append(hold.memory.owner)
            trace_rows.append([walk[-1]])
    if step_cpu is not None:
        for key, share in step_cpu.update(step_seconds, time.monotonic() if outside_sampled_at is None else outside_sampled_at).items():
            step_rows[key]["cpu_share"] = {"now": share}
    groups: dict[str, list[RunRow]] = {}
    # One run has one row: a run that shows through its hold or its step needs no scope row (List 718).
    run_rows = {row["pid"] for row in walk if isinstance(row["pid"], int)}
    remote_groups: set[str] = set()
    hidden_hold_keys: set[str] = set()

    def replace_hold_with_remote_row(run: LiveBuildRun | NoLiveBuildRun, row: RunRow | MacBuildRow) -> None:
        if not isinstance(run, LiveBuildRun):
            return
        held = held_run_rows.get(admission_records.run_owner(run.pid, run.start_time))
        if held is None or (key := held.get("run_key")) is None:
            return
        hidden_hold_keys.add(key)
        if "kill_ref" not in row and (reference := held.get("kill_ref")):
            row["kill_ref"] = reference

    guest_placements: set[str] = set()
    guest_cleanup: list[str] = []
    guest_start_limit_seconds: float | None = None
    memory_now = time.time()
    for entry in explanation.running:
        step = entry.step
        memory = step.measured
        if (not isinstance(memory, (admission_records.RemoteMemoryUnavailable, admission_records.UnownedSliceMemory,
                                    admission_records.CompilerServiceMemory))
                or gate.detached_tool_memory(memory, builds)):
            continue
        owner = step_page_owner(step, labels, ci_runners, members, machine, ci_label=recorded_ci_label(step, ci_runners))
        identity = owner.labels
        shown_step = replace(step, unit=identity.unit)
        name, detail = "", identity.unit
        state = ""
        if isinstance(memory, admission_records.RemoteMemoryUnavailable):
            guest = step.confirmed_guest
            assigned_destination = next((row.destination for row in step.placement_candidates
                                         if row.destination.target == step.assignment_target), None)
            assigned_guest = (admission_state.is_mac_linux_guest(assigned_destination)
                              if assigned_destination is not None and assigned_destination.provider != "mac"
                              else placement.is_legacy_gate_guest_target(step.assignment_target))
            unconfirmed = guest is None and assigned_guest and step.started_at > 0
            guest_gate = guest is not None or unconfirmed
            scaler = None if guest_gate else assigned_scaler_run(step)
            hana_gpu = is_box_target(step.assignment_target or step.assignment_host)
            key = f"{placement.GUEST_GATE_REASON_LABEL}:{guest.attempt}" if guest else admission_records.execution_group(step, entry.owner)
            if key in remote_groups:
                continue
            job = NotGateStep() if guest_gate and not isinstance(step.job, StepJob) else local_job(step)
            remote_job_title = ""
            if guest_gate:
                guest_labels = replace(identity, unit=step.unit or identity.unit)
                owner = replace(owner, labels=guest_labels, unit=staff_unit(guest_labels))
                shown_step = replace(shown_step, step=job_step(job, step.step), unit=guest_labels.unit)
            elif scaler is None and not step.mac_placement and (job_name := assignment_job_name(step, job, names)):
                remote_job_title = job_name
                shown_step = replace(shown_step, what=job_name)
            named = local_step_name(shown_step, owner, names, labels, "",
                                    job if guest_gate or step.gate_targets is not None else NotGateStep())
            if isinstance(named, NoNamedStep):
                continue
            remote_groups.add(key)
            evidence = step.execution
            folder = RunFolderNotReported()
            if (guest and isinstance(evidence, execution_identity.ObservedExecution)
                    and isinstance(execution := evidence.identity, execution_identity.GuestExecution)
                    and execution.attempt == guest.attempt):
                folder = run_folder(execution.folder, execution.home)
            row_used = admission_records.RunUseUnavailable(memory.reason) if guest_gate else remote_used(step, memory.reason)
            row_vcpus: int | queue_view.UnknownCpuCount = queue_view.UnknownCpuCount()
            if guest and isinstance(guest.vcpus, int):
                row_vcpus = guest.vcpus
            elif (not guest_gate and isinstance(step.remote_use, remote_use.RemoteUse)
                  and isinstance(step.remote_use.vcpus, int)):
                row_vcpus = step.remote_use.vcpus
            row_labels = queue_row_labels(named.title, named.name, unit=owner.unit, caller=owner.caller)
            if remote_job_title and not row_labels["title"]["unit"]:
                row_labels["title"]["step"] = named.title
            call = call_notes(step.verify, step.step)
            remote_row: RunRow = {**row_labels,
                "item": step.item or admission_records.MISSING_ITEM,
                **step_merge_fields(step),
                "name_parts": named.parts if staff_names.parts_text(named.parts) == named.name else staff_names.text_parts(named.name),
                **owner.fields(),
                "state": ("running" if guest_gate or scaler is not None
                          or isinstance(step.execution, execution_identity.ObservedExecution) else "uncertain"),
                "pid": remote_pid(step), "detail": owner.labels.unit, "used": row_used,
                "counted": 0.0, "reserved": 0.0, "started_at": step.started_at,
                "progress": (cloud_row_progress(step.counter) if guest_gate or scaler is not None or hana_gpu
                             else row_progress((step,), progress.TOKEN_WAIT_REASON)),
                "queued": False, "keep_text": memory.reason, "group": "", "parts": [],
                "machine": placement.GUEST_GATE_REASON_LABEL if guest_gate else admission_records.execution_host(step, machine),
                "vcpus": row_vcpus,
                **call,
                **job_notes(job, names, step=step.step, verify=step.verify,
                            ci=step.unit in ci_runners)}
            if step.assignment_key:
                remote_row["key"] = step_key(remote_row, assignment_key=step.assignment_key)
            if step.step != HAND_MADE.step or not assigned_guest:
                remote_row["run_folder"] = folder
            if isinstance(step.remote_use, remote_use.RemoteUse) and isinstance(step.remote_use.region, str):
                remote_row["aws_region"] = step.remote_use.region
            if isinstance(step.remote_use, remote_use.RemoteUse) and isinstance(step.remote_use.spot, remote_use.SpotRetry):
                remote_row["machine_runs"] = machine_runs(step.remote_use.spot, zone)
            if ((hana_gpu or scaler is not None) and isinstance(step.remote_use, remote_use.RemoteUse)
                    and isinstance(step.remote_use.used, int)):
                remote_row["read_at"] = step.remote_use.at
            if placed := gate_placement_notes(step):
                remote_row["runs_on"] = placed["runs_on"]
                remote_row["targets"] = placed["targets"]
                remote_row["because"] = placed.get("because", "")
                if providers := placed.get("target_providers"):
                    remote_row["target_providers"] = providers
            if assigned_destination is not None:
                remote_row.setdefault("target_providers", {})[remote_row.get("machine", machine)] = assigned_destination.provider
            cleanup_unconfirmed = (guest_gate and isinstance(evidence, execution_identity.ExecutionEvidenceUnavailable)
                                   and evidence.reason == admission_state.GUEST_CLEANUP_UNCONFIRMED)
            if (guest or cleanup_unconfirmed) and step.mac_placement:
                guest_placements.add(step.mac_placement)
            if cleanup_unconfirmed:
                guest_cleanup.append(f"{named.name} · {admission_state.GUEST_CLEANUP_UNCONFIRMED}")
                replace_hold_with_remote_row(step.owner_run, remote_row)
                continue
            if guest:
                remote_row["guest_run"] = {"target": placement.GUEST_GATE_REASON_LABEL, "attempt": guest.attempt}
                sample = guest.memory
                if (isinstance(sample, admission_records.ConfirmedGuestMemory)
                        and admission_records.guest_memory_fresh(sample.read_at, memory_now)):
                    remote_row["used"] = gib(sample.resident_bytes)
                    remote_row["read_at"] = sample.read_at
                    if isinstance(sample.cpu, remote_use.BoxCpu):
                        remote_row["cpu_share"] = box_cpu_share(sample.cpu)
            elif scaler is not None:
                remote_row["scaler_run"] = scaler
                remote_row = {**remote_row, **aws_prices.scaler(step, scaler["target"])}
                if isinstance(step.remote_use, remote_use.RemoteUse) and isinstance(box_cpu := step.remote_use.cpu,
                                                                                  remote_use.BoxCpu):
                    remote_row["cpu_share"] = box_cpu_share(box_cpu)
                if placed is None:
                    scaler_only = RunsOn((scaler["target"],))
                    remote_row["runs_on"] = scaler_only.text()
                    remote_row["targets"] = list(scaler_only.targets)
            elif unconfirmed:
                if guest_start_limit_seconds is None:
                    report_timeout = conf.read("build_admission").number("query_timeout_seconds")
                    guest_start_limit_seconds = MAC_LINUX_TRANSFER_ALLOWANCE_SECONDS + report_timeout
                deadline = step.started_at + guest_start_limit_seconds
                remote_row["guest_unconfirmed"] = "starting" if published.written_at < deadline else "not confirmed"
            elif not step.mac_placement and (hana_gpu or step.started_at > 0
                    or isinstance(step.execution, execution_identity.ObservedExecution)):
                remote_row["assignment_target"] = step.assignment_target or step.assignment_host
                if remote_row["machine"] == "hana-gpu" or remote_row["assignment_target"] == "hana-gpu":
                    remote_row = {**remote_row, **aws_prices.gpu(step, zone)}
            if reference := (shared_kill_reference(step) or gate_kill_reference(step)
                             or remote_verify_kill_reference(step)):
                remote_row["kill_ref"] = reference
            if (remote_row.get("guest_run") or remote_row.get("guest_unconfirmed")
                    or remote_row.get("scaler_run") or remote_row.get("assignment_target")):
                replace_hold_with_remote_row(step.owner_run, remote_row)
            walk.append(remote_row)
            if program_memory is not None and step.trace_id and not step.mac_placement:
                trace_owners.append(step)
                trace_rows.append([remote_row])
            continue
        if isinstance(memory, admission_records.UnownedSliceMemory):
            if not isinstance(admission_records.recorded_service_state(memory), NotServiceSlice) or memory.diagnostic:
                continue
            if isinstance(memory.activity, ScopeProcesses) and isinstance(memory.activity.run, LiveBuildRun):
                # A live queue run between steps is the queue's own work, not an unowned process (List 718).
                if memory.activity.run.pid in run_rows:
                    continue
                walk.append(between_steps_run_row(step, memory, owner, names,
                                                  row_progress((step,), progress.TOKEN_WAIT_REASON,
                                                               memory_paused=memory_paused)))
                merge_notes = merge_fields(memory.activity.run.pid, memory.activity.run.start_time)
                if "merge_group" in merge_notes:
                    walk[-1]["merge_group"] = merge_notes["merge_group"]
                continue
            description = "Memory these processes hold. The queue did not start them."
            if isinstance(memory.activity, ScopeProcesses):
                name = leftover_program(step.pid, memory.activity.program)
        else:
            state = service_activity_text(memory, explanation.now)
            detail = f"sccache.service · {state}"
            description = "Memory the compiler cache holds. The queue does not start it."
        if isinstance(memory, admission_records.CompilerServiceMemory):
            cache_name = QueueRowName.fixed(QueueKind.COMPILER_CACHE)
            row_labels = queue_row_labels(cache_name, cache_name)
            kind = "compiler-cache"
        else:
            row_labels = process_row_labels(ProcessName(name))
            kind = "unowned-processes"
        row: RunRow = {**row_labels, **job_notes(NotGateStep(), names, kind=kind),
                       "item": admission_records.MISSING_ITEM,
                       "showrunner": "", "unit": "", "state": state, "pid": (step.run.pid if isinstance(step.run, LiveBuildRun) else step.pid), "detail": detail, "used": gib(memory.bytes),
                       "counted": 0.0, "reserved": 0.0, "started_at": step.started_at,
                       "age": queue_view.duration_text(explanation.now - step.started_at) if step.started_at else "not recorded",
                       "progress": row_progress((step,), progress.TOKEN_WAIT_REASON, memory_paused=memory_paused),
                       "queued": False, "keep_text": description, "group": "", "parts": []}
        if (isinstance(memory, admission_records.UnownedSliceMemory) and isinstance(memory.activity, ScopeProcesses)
                and memory.bytes < GIB // 2):
            program = row["name"]
            group = "Codex servers" if program in ("codex", "codex-real") else "unowned processes"
            row["detail"] = " · ".join(part for part in (detail, program) if part)
            row["detail_parts"] = staff_names.text_parts(
                staff_names.StaffReference(detail) if detail and detail != unit_labels.OWNER_NOT_RECORDED else "",
                " · " if detail and detail != unit_labels.OWNER_NOT_RECORDED and program else "", program)
            groups.setdefault(group, []).append(row)
        else:
            walk.append(row)
    walk.sort(key=lambda row: row["started_at"])
    for name, group_members in groups.items():
        amount = sum(row["used"] for row in group_members if isinstance(row["used"], float))
        group_name = ProcessName(f"{name} ({len(group_members)})")
        walk.append({**process_row_labels(group_name), "showrunner": "", "unit": "", "state": "", "pid": admission_records.PidNotRecorded(), "detail": "each under 0.5 GiB",
                     "item": admission_records.MISSING_ITEM,
                     **job_notes(NotGateStep(), names, kind="codex-servers" if name == "Codex servers" else "unowned-processes"),
                     "used": amount, "counted": 0.0, "reserved": 0.0, "started_at": 0,
                     "queued": False, "keep_text": "Memory these processes hold. The queue did not start them.",
                     "progress": {"kind": "NoProgress", "reason": "group has no admission counter"},
                     "group": name, "parts": [{"who": row["detail"],
                         "who_parts": row.get("detail_parts", staff_names.text_parts(row["detail"])), "pid": row["pid"],
                         "gib": row["used"], "age": row.get("age", ""), "started_at": row["started_at"]}
                         for row in sorted(group_members, key=lambda row: gib(row["used"]), reverse=True)
                         if isinstance(row["used"], float)]})
    vcpus = os.cpu_count()
    for row in walk:
        _ = row.setdefault("machine", machine)
        _ = row.setdefault("vcpus", vcpus if vcpus is not None else queue_view.UnknownCpuCount())
    # steve serves natedev builds; CI uses its own pool, and remote rows use no natedev tokens.
    token_rows = {row["pid"]: row for row in walk
                  if row.get("machine") == machine and isinstance(row["pid"], int)}
    if isinstance(holders, TokenHolders):
        counts = tokens_by_run(holders, set(token_rows))
        # steve lists each connected process, including holders of zero tokens.
        # A step without a line keeps the dash.
        for pid, held in counts.items():
            token_rows[pid]["tokens"] = held
    waiters: dict[int, MemoryWaitRow] = {}
    unnamed_targets: dict[int, tuple[str, ...]] = {}
    wait_reasons: dict[int, dict[str, str]] = {}
    waiting_hosts = waiting_machines(switches, snapshots, registry)
    held_places = parsed.numbered_held_places(gate.waiter_order)
    kept_positions = {place.position for place in held_places}
    waiting_position = 0
    checks = {row.waiter.pid: row.room for row in explanation.line.steps}
    if isinstance(explanation.head, admission_records.HeadExplanation):
        checks[explanation.head.waiter.pid] = explanation.head.room
    numbered_view = gate.numbered_waiting_view(parsed)
    numbered_waiters = numbered_view.view.waiting
    numbered_places = {(step.pid, step.since): place for place, step in enumerate(numbered_waiters, 1)}
    move_line = parsed.view.move_line
    move_members = ({member.row_id: member for member in move_line.members}
                    if isinstance(move_line, admission_records.QueueMoveLine) else {})
    kept_members = ({member.row_id: member for member in move_line.kept}
                    if isinstance(move_line, admission_records.QueueMoveLine) else {})
    matched_move_ids: set[str] = set()
    wait_reason_places: set[int] = set()
    blocker_places = numbered_view.blocker_places()
    for place, (waiter, order_since) in enumerate(parsed.waiting_with_order_times(), 1):
        numbered_place = numbered_places.get((waiter.pid, waiter.since), 0)
        floor_wait = numbered_place == 0
        check = checks.get(waiter.pid)
        need = check.need if check is not None else waiter.need
        free = (gib(max(0, check.room)) if check is not None else
                gib(waiter.reason.free) if isinstance(waiter.reason, admission_records.NeedsMemory) else gib(ram["room_bytes"]))
        ci_label = recorded_ci_label(waiter, ci_runners)
        owner = step_page_owner(waiter, labels, ci_runners, members, machine, ci_label=ci_label)
        identity = owner.labels
        waiter, excluded = waiting_hosts.display_step(waiter)
        targets = waiter.placement_targets
        if targets and waiter.placement_candidates:
            targets = placement.candidate_runs_on(waiter.placement_candidates)
        cause = waiter.reason.cause if isinstance(waiter.reason, admission_records.HeadAdmissionStatus) else waiter.reason
        target_text = " or ".join(targets)
        local_memory_reason = False
        if floor_wait and isinstance(cause, admission_records.NeedsMemory):
            reason = admission_client.memory_safety_floor_text(cause.reserve)
        elif isinstance(cause, admission_records.HomeHeld):
            reason = home_hold_reason(cause)
        elif isinstance(cause, placement.AllTargetsExcluded):
            reason = cause.text()
        elif targets:
            reason = f"waiting for {target_text}"
        elif isinstance(cause, admission_records.BehindHead):
            wait_reason_places.add(numbered_place)
            blocker = admission_records.behind_place(cause, numbered_waiters, follower_place=numbered_place,
                                                     blocker_places=blocker_places)
            if isinstance(blocker, admission_records.BlockerAtPlace):
                wait_reason_places.add(blocker.place)
            reason = admission_records.blocking_wait_phrase(waiter.reason, numbered_waiters, follower_place=numbered_place,
                                                            blocker_places=blocker_places)
        elif names_local_memory_wait(cause):
            reason = local_memory_wait_text(cause, gib(need), free)
            local_memory_reason = True
        else:
            reason = reason_phrase(waiter.reason, numbered_waiters)
        job = NotGateStep() if ci_label else local_job(waiter)
        shown_waiter = replace(waiter, step=job_step(job, waiter.step), unit=identity.unit)
        named = local_step_name(shown_waiter, owner, names, labels, ci_label, job)
        member = None
        row_id = ""
        if not floor_wait and place <= len(parsed.ordered):
            _, ordered_waiter = parsed.ordered[place - 1]
            if (ordered_waiter["pid"], ordered_waiter["since"]) == (waiter.pid, waiter.since):
                row_id = ordered_waiter.get("move_id", "")
                member = move_members.get(row_id)
        if member is not None:
            matched_move_ids.add(member.row_id)
        if not floor_wait:
            waiting_position += 1
            while waiting_position in kept_positions:
                waiting_position += 1
        if isinstance(named, NoNamedStep):
            if ci_label and not targets:
                unnamed_targets[place] = (machine,)
            elif isinstance(gate_route := gate_placement_route(waiter), GatePlacementRoute):
                unnamed_targets[place] = gate_route.targets
            else:
                unnamed_targets[place] = targets or step_runs_on(
                    waiter.route, routes, waiter.step, waiter.folder, waiter.package,
                    candidates=waiter.placement_candidates).targets
            unnamed_targets[place] = waiting_hosts.available(unnamed_targets[place], excluded).targets
            continue
        route = waiter.route
        note_routes = mac_routes_by_target.get(route.target, routes) if isinstance(route, target_config.PinnedTarget) else routes
        notes: TargetNotes = (gate_placement_notes(waiter) or {"runs_on": target_text, "targets": list(targets),
            "mac_text": ""}) if targets else (ci_target_notes(machine) if ci_label else step_target_notes(waiter, note_routes))
        available = waiting_hosts.available(notes["targets"], excluded)
        notes["targets"] = list(available.targets)
        notes["runs_on"] = available.text()
        if recorded_providers := notes.get("target_providers"):
            notes["target_providers"] = {key: provider for key, provider in recorded_providers.items()
                                         if key in available.targets}
        if not available.targets:
            reason = available.reason or notes.get("because") or reason
            notes["because"] = reason
            _ = notes.pop("because_parts", None)
            if available.off:
                notes["off_targets"] = list(available.off)
        elif targets and not isinstance(cause, (admission_records.HomeHeld, placement.AllTargetsExcluded)) and not floor_wait:
            reason = f"waiting for {available.text()}"
        wait_reasons[place] = machine_wait_reasons(waiter, notes, mac_routes_by_target, note_routes)
        call = local_call_notes(waiter)
        waiters[place] = {**queue_row_labels(named.title, named.name, unit=owner.unit, ci_label=ci_label, caller=owner.caller),
                        "item": waiter.item or admission_records.MISSING_ITEM,
                        **step_merge_fields(waiter),
                        "name_parts": named.parts if staff_names.parts_text(named.parts) == named.name else staff_names.text_parts(named.name),
                        **owner.fields(ci_label=ci_label),
                        "pid": (waiter.run.pid if isinstance(waiter.run, LiveBuildRun) else waiter.pid), "detail": "" if ci_label else identity.unit,
                        "need": gib(need), "since": waiter.since, "order_since": order_since,
                        "reason": reason,
                        # The walk's own room check decides "fits", so the page agrees with admission (List 1027).
                        "fits": not floor_wait and not targets and not isinstance(cause, admission_records.HomeHeld)
                                and (check.passes if check is not None else need <= captured.signed_room),
                        "place": 0 if floor_wait else waiting_position,
                        "machine_waits": [],
                        "free": free,
                        "why": reason if floor_wait else
                                "target" if targets and not isinstance(cause, admission_records.HomeHeld)
                                else wait_why(waiter.reason),
                        **call,
                        **notes,
                        **job_notes(job, names, step=waiter.step, verify=waiter.verify, ci=bool(ci_label))}
        if "hana-gpu" in (*notes["targets"], *notes.get("off_targets", ())) and (kind := aws_prices.waiting_hana_kind(waiter, row_id)) != "unavailable":
            waiters[place]["target_machine_kinds"] = {"hana-gpu": kind}
        if not available.targets:
            waiters[place]["show_reason"] = True
            if mac_only_route(route, note_routes):
                waiters[place]["why"] = "target"
        elif not waiting_hosts.restriction(placement.SCALER_GATE_REASON_LABEL) and (wait_lines := aws_first_lines(waiter)):
            waiters[place]["wait_lines"] = list(wait_lines)
        elif candidate_reasons := waiting_candidate_reasons(waiter):
            waiters[place]["candidate_reasons"] = candidate_reasons
            if local_memory_reason:
                waiters[place]["show_reason"] = True
        if local_memory_reason and available.targets and waiter.placement_candidates:
            waiters[place]["show_reason_in_tip"] = True
        if waiter.speculative_copy:
            waiters[place]["order_note"] = "Newest eligible copy starts first"
        elif waiter.took_place:
            waiters[place]["order_note"] = f"Took the place of its {waiter.took_place} run."
        if waiter.took_place == "failed" and order_since < waiter.since:
            waiters[place]["failed_run_since"] = order_since
        if isinstance(waiter.ci_job_start, admission_records.JobStart):
            waiters[place]["job_start"] = job_start_text(waiter.ci_job_start, explanation.now, zone)
        if member is not None:
            waiters[place]["move"] = member
            if (note := move_notes.get(member.row_id)) is not None:
                waiters[place]["approved_move"] = note
    for place, wait_row in waiters.items():
        step = parsed.view.waiting[place - 1]
        if numbered_places.get((step.pid, step.since), 0) in wait_reason_places:
            wait_row["show_reason"] = True
    work_rows: list[RunRow | CloudRunRow | MacBuildRow | MacReadingUnavailableRow] = list(walk)
    mac_status = queue_view.mac_reading_status(mac_reading, explanation.now)
    if ci_jobs_refresh is not None:
        ci_rows = [kill_action.ci_candidate(step, runner_jobs) for step in parsed.view.running]
        if not mac_status:
            ci_rows.extend(kill_action.mac_ci_candidate(build, runner_jobs) for build in mac_reading.builds)
        if any(isinstance(row, kill_action.CiRunMissing) for row in ci_rows):
            ci_jobs_refresh.update(time.monotonic())
    if mac_status:
        name = QueueRowName.fixed(QueueKind.MAC)
        work_rows.append({"kind": "mac-unavailable", "key": "mac-unavailable", **queue_row_labels(name, name), "unit": "—",
            **job_notes(NotGateStep(), names, kind="mac-unavailable"),
            "pid": admission_records.PidNotRecorded(), "machine": "mac", "started_at": 0,
            "read_at": mac_reading.read_at, "used": queue_view.MacMemoryUnavailable(),
            "stage": queue_view.MacStageUnavailable(), "vcpus": queue_view.MacJobsUnavailable(), "status": mac_status})
    else:
        with staff.supplied_snapshot(staff_display.members):
            mac_units = mac_build_units(mac_reading.builds, target_availability.mac_claims(snapshots))
        mac_charts: dict[str, list[RunRow | MacBuildRow]] = {}
        mac_steps = {step.mac_placement: step for step in parsed.view.running if step.mac_placement}
        call_ids = {build.pid: call_id for build in mac_reading.builds
                    if not kill_action.mac_ci(build) and build.gate_placement not in mac_steps
                    and (call_id := mac_verify_call_id(build))}
        verify_sources = mac_verify_sources(set(call_ids.values()))
        for build in mac_reading.builds:
            if build.gate_label is queue_view.MacGateLabel.PLACEMENT and build.gate_placement in guest_placements:
                continue
            placed = mac_steps.get(build.gate_placement) if build.gate_label is queue_view.MacGateLabel.PLACEMENT else None
            source = MacBuildSource(placed.folder, placed.session_id, machine) if placed is not None else (
                verify_sources.get(call_ids.get(build.pid, "")))
            verify_source_missing = source is None and build.pid in call_ids
            if source is not None:
                identity = members.labels_for(source.session, source.host or machine, Path(source.folder)) or unit_labels.UnitLabels("")
            elif verify_source_missing:
                identity = unit_labels.UnitLabels("")
            else:
                current = members.labels_for(build.session, mac_machine, Path(build.folder))
                identity = current if current is not None and public_owner_name(current.owner_text, build.session) else (
                    mac_units.get(build.pid) or current or unit_labels.UnitLabels(""))
            mac_row: MacBuildRow = mac_work_row(build, mac_reading, identity, names=names, placed_step=placed,
                                   source_folder=source.folder if source is not None else "",
                                   verify_source_missing=verify_source_missing,
                                   tooltip_owner=members.placement_tooltip_owner(placed) if placed is not None else None)
            ci_run = kill_action.mac_ci_candidate(build, runner_jobs)
            if isinstance(ci_run, kill_action.CiRunCandidate):
                mac_row["kill_ref"] = ci_run.reference
            elif (placed is not None and not kill_action.mac_ci(build)
                    and (reference := shared_kill_reference(placed) or remote_verify_kill_reference(placed))):
                mac_row["kill_ref"] = reference
            work_rows.append(mac_row)
            if placed is not None:
                if program_memory is not None and placed.trace_id and not kill_action.mac_ci(build):
                    if placed.trace_id not in mac_charts:
                        mac_charts[placed.trace_id] = []
                        trace_owners.append(placed)
                        trace_rows.append(mac_charts[placed.trace_id])
                    mac_charts[placed.trace_id].append(mac_row)
                merge_notes = step_merge_fields(placed)
                if "merge_group" in merge_notes:
                    mac_row["merge_group"] = merge_notes["merge_group"]
                replace_hold_with_remote_row(placed.owner_run, mac_row)
    if program_memory is not None:
        for index, reservation_id, view in program_memory.views(
                trace_owners, trace_reservations, explanation.now, host_name(), refreshed_at=memory_now):
            try:
                chart_path = program_memory_feed.write_chart(configuration.output_folder, reservation_id, view)
                for chart_row in trace_rows[index]:
                    chart_row["program_memory"] = chart_path
            except OSError as error:
                print(f"builds: cannot write a program memory chart: {error}", file=sys.stderr)
    # The held slot still contributes to memory totals (List 718).
    work_rows = [row for row in work_rows
                 if not row.get("between_steps") or row.get("run_key") not in hidden_hold_keys]
    work_rows.sort(key=lambda row: row["started_at"])
    model = queue_view.QueueModel(parsed, labels, names=names)
    cloud_slots_used = 0
    cloud_slots = 0
    cloud_waiters: dict[wire.Owner, CloudWaitRow] = {}
    if isinstance(parsed, wire.CloudQueueRead):
        cloud_slots = parsed.cloud_slots
        rows = queue_view.cloud_rows(model)
        with staff.supplied_snapshot(staff_display.members):
            cloud_labels = model.cloud_labels
        # The service count also holds runs on a scaler target, which have no cloud row.
        cloud_slots_used = max(parsed.cloud_slots_used, sum(isinstance(row.wait, admission_records.ReadyForAdmission)
            or isinstance(row.wait.state, ReservedCloudSlot) for row in rows))
        interval = queue_view.cloud_push_interval()
        for cloud in rows:
            information = queue_view.cloud_work(cloud, explanation.now, parsed.cloud_gate_stale_pushes, interval)
            recorded = cloud.identity
            member = members.labels_for(recorded.session_id, machine, Path(recorded.folder))
            current = member
            if current is None or not (staff_unit(current) or public_queue_text(current.owner_text)):
                resolved = cloud_labels.get(recorded.session_id)
                current = (resolved if resolved is not None
                           and public_owner_name(resolved.owner_text, recorded.session_id) else None)
            unit = staff_unit(current, missing="—") if current is not None else ""
            identity = current if current is not None else unit_labels.UnitLabels(
                recorded_caller_name(recorded.session_id, recorded.name))
            caller = codec.resolve_queue_caller(
                stored_caller=public_owner_name(recorded.name, recorded.session_id),
                staff_caller=member.session if member is not None else "")
            job = cloud.identity.job if isinstance(cloud.identity.job, StepJob) else step_job(
                cloud.identity.step, cloud.owner.pid, PROC, start_time=cloud.owner.start_time)
            step = job_step(job, cloud.identity.step)
            who = owner_name(current, "", caller)
            title_step = build_row_step(step, "", "", "", names, kind=QueueKind.AWS)
            if title_step == QueueKind.AWS.value and isinstance(program := QueueRowName.recorded_program(step), QueueRowName):
                title_step = program
            if step in GATE_STEPS and not isinstance(job, StepJob):
                # A gate job that the feed cannot read shows only its owner.
                title_step = display_name = QueueRowName.owned(who, "")
            else:
                display_name = QueueRowName.owned(who, title_step)
            parts = staff_names.row_parts(who, title_step, unit)
            stage = cloud_stage(cloud)
            chart_status = plain([queue_view.cloud_page_status(cloud, information)])
            status = chart_status if isinstance(cloud.wait, wire.CloudSlotWait) else " · ".join(filter(None, (
                information.state if information.state != "running" else "", queue_view.cloud_detail(cloud),
                information.modules if isinstance(cloud.counter, progress.ProgressCounter) else "", chart_status)))
            reported_stage = cloud.progress.stage if isinstance(cloud.progress, cloud_progress.CloudProgress) else ""
            activity = reported_stage or ("testing" if isinstance(cloud.counter, progress.ProgressCounter) else information.state)
            owner_arguments = live_process_arguments(PROC / str(cloud.owner.pid), cloud.owner.start_time)
            values: CloudWorkRow = {"kind": "cloud", **queue_row_labels(title_step, display_name, unit=unit, caller=caller),
                "item": recorded.item or admission_records.MISSING_ITEM,
                **merge_fields(cloud.owner.pid, cloud.owner.start_time),
                "name_parts": parts if staff_names.parts_text(parts) == display_name else staff_names.text_parts(display_name),
                **page_owner_labels(identity, unit=unit, caller=caller), "pid": cloud.owner.pid,
                **call_notes(cloud.identity.verify, cloud.identity.step,
                             () if isinstance(cloud.identity.verify, admission_records.VerifyCall)
                             or not isinstance(owner_arguments, list) else build_command_words(owner_arguments)),
                "detail": identity.unit, "machine": "" if isinstance(cloud.wait, wire.CloudSlotWait) else "aws",
                "vcpus": information.vcpus,
                "state": information.state, "status": status, "chart_status": chart_status,
                "activity": activity, "stage": stage,
                "location": queue_view.cloud_location(cloud.progress)
                    if isinstance(cloud.progress, cloud_progress.CloudProgress) else "",
                "failed_modules": information.failed_modules,
                "progress": cloud_row_progress(cloud.counter),
                "stale": isinstance(information.update, queue_view.CloudUpdateLate)
                         and not isinstance(cloud.wait, wire.CloudSlotWait),
                "late_age": queue_view.duration_text(information.update.seconds)
                    if isinstance(information.update, queue_view.CloudUpdateLate)
                    and not isinstance(cloud.wait, wire.CloudSlotWait) else "",
                **job_notes(job, names, step=cloud.identity.step, verify=cloud.identity.verify)}
            daily_limit = command_daily_limit(owner_arguments) if isinstance(owner_arguments, list) else None
            if isinstance(daily_limit, OutsideDailyLimit):
                values["outside_daily_limit"] = daily_limit.words
            gate_reasons = (gate_target_reasons(cloud.identity.gate_targets, (), ("aws",))
                if cloud.identity.gate_targets is not None or old_claude_gate(cloud.identity.step, cloud.identity.folder)
                else "")
            if gate_reasons:
                values["because"] = gate_reasons
            if isinstance(cloud.wait, wire.CloudSlotWait):
                cloud_targets = waiting_hosts.available((placement.SCALER_GATE_REASON_LABEL,), {})
                if not cloud_targets.targets:
                    values["chart_status"] = ""
                fallback = "" if waiting_hosts.restriction(LOCAL_TARGET) else "natedev when AWS cannot start"
                cloud_waiters[cloud.owner] = {**values, "since": cloud.since,
                    "reason": cloud_targets.reason or cloud.wait.text,
                    "show_reason": not cloud_targets.targets,
                    "runs_on": CLOUD_RUNS_ON if cloud_targets.targets else "",
                    "because": cloud_targets.reason or gate_reasons or fallback,
                    "targets": list(cloud_targets.targets), "machine_waits": []}
                if cloud_targets.off:
                    cloud_waiters[cloud.owner]["off_targets"] = list(cloud_targets.off)
            else:
                cloud_row: CloudRunRow = {**values, "started_at": cloud.started_at or cloud.since,
                                  "run_folder": RunFolderNotReported(),
                                  **aws_prices.legacy(cloud, owner_arguments if isinstance(owner_arguments, list) else ())}
                if isinstance(cloud.progress, cloud_progress.CloudProgress) and cloud.progress.region:
                    _ = cloud_row.setdefault("aws_region", cloud.progress.region)
                work_rows.append(cloud_row)
        work_rows.sort(key=lambda row: row["started_at"])
    waiting_rows: list[WaitRow | CloudWaitRow] = []
    target_places: Counter[str] = Counter()
    aws_slot_place = 0
    for entry in queue_view.waiting_builds(model):
        if isinstance(entry, wire.CloudRow):
            assert isinstance(entry.wait, wire.CloudSlotWait)
            cloud_wait = cloud_waiters.get(entry.owner)
            if cloud_wait is not None and not cloud_wait.get("targets"):
                waiting_rows.append(cloud_wait)
                continue
            if isinstance(entry.wait.state, ReservedCloudSlot):
                aws_wait = MachineWait(machine="aws", place=entry.wait.state, reason="launch")
            else:
                aws_slot_place += 1
                aws_wait = MachineWait(machine="aws", place=aws_slot_place, reason="AWS slot")
            if cloud_wait is not None:
                cloud_wait["machine_waits"].append(aws_wait)
                waiting_rows.append(cloud_wait)
            continue
        step = entry.step
        floor_wait = (step.pid, step.since) not in numbered_places
        if entry.position in unnamed_targets:
            target_places.update(target for target in unnamed_targets[entry.position]
                                 if not (floor_wait and target == LOCAL_TARGET))
            continue
        named_wait = waiters[entry.position]
        for target, wait_reason in wait_reasons[entry.position].items():
            if floor_wait and target == LOCAL_TARGET:
                machine_wait = MachineWait(machine=target, place=OutsideMemoryLine(), reason=named_wait["reason"])
            else:
                target_places[target] += 1
                machine_wait = MachineWait(machine=target, place=target_places[target], reason=wait_reason)
            named_wait["machine_waits"].append(machine_wait)
        waiting_rows.append(named_wait)
    head = explanation.head
    for waiting_row in waiting_rows:
        if not waiting_row.get("place"):
            continue
        if isinstance(head, admission_records.HeadExplanation):
            step = head.waiter
            head_pid = step.run.pid if isinstance(step.run, LiveBuildRun) else step.pid
            if (waiting_row["pid"], waiting_row["since"]) != (head_pid, step.since):
                continue
            if head.decision.state == "hold":
                waiting_row["head_room"] = head_room(head.room, explanation.room, ram)
        waiting_row["first_in_line"] = True
        break
    for wait_row in waiting_rows:
        wait_row["key"] = step_key(wait_row)
    providers = gate_targets.caller_gate_registry(registry)
    scalers = {target.name for target in providers if isinstance(target, target_config.ScalerTarget)}
    scalers.add(placement.SCALER_GATE_REASON_LABEL)
    places = local_machine_places(registry)
    guests = {target.name for target in providers if target_config.is_gate_guest(target)}
    for running_row in work_rows:
        if "key" not in running_row:
            running_row["key"] = step_key(running_row)
        if shown_in_running_table(running_row):
            host_label = running_row.get("machine") or LOCAL_TARGET
            if place := places.get(MAC_TARGET if host_label in guests else host_label):
                running_row["machine_place"] = place
            if (running_row.get("kind") == "cloud" or running_row.get("scaler_run")
                    or any(name in scalers or is_box_target(name)
                           for name in (host_label, running_row.get("assignment_target") or ""))):
                name = running_row.get("machine_name", "")
                if name == host_label or not EC2_INSTANCE_TYPE.fullmatch(name):
                    running_row["machine_name"] = "—"
            elif "machine_name" not in running_row:
                running_row["machine_name"] = host_label
    memory_waiting = len(waiting_rows)
    # Keep the claim row until a build row can show the merge icon.
    shown_groups = {group["id"] for row in work_rows if row.get("state") != "done" and (group := row.get("merge_group"))}
    shown_groups.update(group["id"] for row in waiting_rows if (group := row.get("merge_group")))
    waiting_rows.extend(row for row in land_waits
                        if (group := row.get("merge_group")) is None or group["id"] not in shown_groups)
    pressure = explanation.decided_from.pressure
    policy = explanation.policy.pressure
    # Without the recorded builds and CI swap, the page reads host swap now instead of failing.
    swap_host = (LIVE_HOST_SWAP if isinstance(host.build_and_ci_swap, admission_records.ReadingUnavailable)
                 else RecordedHostSwap(host.swap_total - host.swap_free, host.swap_total, host.build_and_ci_swap))
    swap = read_swap(parsed.view.running, labels, configuration.swap_rows, names, swap_host)
    if isinstance(swap, SwapUnavailable):
        raise RuntimeError(swap.reason)
    pressure_values = read_stalls()
    pressure_label = "none"
    if isinstance(pressure, admission_records.MemoryPressure):
        pressure_label = admission_records.pressure_text(pressure)
    elif isinstance(pressure, admission_records.PressureUnavailable):
        pressure_label = "unavailable: " + pressure.reason
    page: MemoryPage = {
        "colors": configuration.colors,
        "staff_names": staff_display.registry(), "unit_open": staff_display.unit_open(),
        "role_labels": staff_display.role_labels(),
        "ok": True, "read_at": published.written_at, "fresh_until": published.fresh_until,
        "render_seconds": 0.0, "total": total, "available": gib(captured.available),
        "cap": cap, "floor": safety,
        "cap_text": f"Cap unavailable because {cap_unavailable_reason(cap)}"
                    if isinstance(cap, admission_records.CapUnavailable) else "",
        "shortfall": gib(captured.shortfall), "used": used, "reserved": reserved,
        "taken": gib(ram["cap_bytes"] - captured.room), "room": gib(captured.room), "room_source": "free",
        "limit": "room and head protection", "ram": ram,
        "memory_status": memory_status(explanation, captured, len(by_owner)),
        "waiting": memory_waiting, "smallest_need": min((step.need / GIB for step in parsed.view.waiting
            if not step.placement_targets), default=0.0),
        "pressure": pressure_label,
        "swap": {"used_bytes": swap.used, "capacity_bytes": swap.total, "builds_ci_bytes": swap.builds_ci,
                 "outside_bytes": swap.used - swap.builds_ci,
                 "reserve_share_percent": explanation.policy.agent_swap_share_percent,
                 "swap_in_window_bytes": captured.returning_swap, "window_seconds": host.swap_in_window_seconds},
        "build_reserve": build_reserve_basis(captured, explanation.policy.build_reserve_share_percent),
        "walk": work_rows, "waiters": waiting_rows, "swap_by": swap.rows, "psi": pressure_values,
        "held_places": [held_place_row(place, zone, names, kept_members.get(admission_records.kept_id(place)),
                                       move_notes.get(admission_records.kept_id(place)))
                        for place in held_places],
        "move_notices": move_notices(admission, zone, applied_moves),
        "mac_idle_alert": "\n".join(text for text in (
            mac_idle.view_alert_line(time.time(), zone,
                block=mac_idle_alert.BlockText.OMITTED if routes.blocked() else mac_idle_alert.BlockText.SHOWN) or "",
            *guest_cleanup,
            *(f"Mac unplaced run: pid {run.pid}; {run.command}" for run in mac_reading.unplaced_runs)) if text),
        "targets": target_availability.availability_rows(snapshots, labels, zone),
        "local_targets": [target.name for target in providers
                          if isinstance(target, target_config.LocalTarget)],
        "cloud_slots_used": cloud_slots_used, "cloud_slots": cloud_slots,
        "tokens": tokens,
        "token_counts": holders.reason if isinstance(holders, TokenHoldersUnknown) else "",
        "limits": {"some": policy.some_avg10_limit, "full": policy.full_avg10_limit},
        "report_version": report_version,
        "swap_rows": configuration.swap_rows, "leftovers": leftovers,
        "outside_queue": outside_queue_processes(
            outside_queue_inputs(parsed), members, outside_cpu, sampled_at=outside_sampled_at, for_table=True),
    }
    for held in page["held_places"]:
        remaining = waiting_hosts.available(held["targets"], {})
        held["targets"] = remaining.targets
        if not remaining.targets and remaining.reason:
            held["reason"] = remaining.reason
            held["off_targets"] = list(remaining.off)
    # A row can also use the reason that the queue saved. The legend shows the same machines as the rows.
    page["off_targets"] = list(dict.fromkeys((*waiting_hosts.off_targets(),
        *(name for row in (*waiting_rows, *page["held_places"]) for name in row.get("off_targets") or []))))
    shown_move_ids = {row["move"].row_id for row in waiting_rows if "move" in row}
    if (any(move_members[row_id].movable for row_id in shown_move_ids)
            and matched_move_ids == move_members.keys()
            and isinstance(move_line, admission_records.QueueMoveLine)
            and move_line.kept_runs == tuple(place.failed_run for place in held_places)):
        page["move_revision"] = move_line.revision
        page["move_line"] = move_line
    if finished_merge_groups:
        page["finished_merge_groups"] = finished_merge_groups
    page["render_seconds"] = time.perf_counter() - started
    return page


def page_json(payload: MemoryPage | RetainedReading | PageUnavailable) -> str:
    """Preserve named unavailable readings at the JSON boundary."""
    return json.dumps(codec.snapshot_value(payload))


def notify_unplaced_mac_runs(reading: queue_view.MacBuildReading, notified: set[tuple[int, float]]) -> None:
    """Send the build queue duty holder one message with all new unplaced processes."""
    from scripts.buildlog import mac_idle

    if reading.error:
        return
    new_runs = tuple(run for run in reading.unplaced_runs if (run.pid, run.started_at) not in notified)
    if not new_runs:
        return
    text = "Mac runs have no queue placement:\n" + "\n".join(
        f"pid {run.pid}; {run.command}" for run in new_runs)
    text += "\nUse mac_queue_run.py for agent and SSH commands."
    keys = [f"mac-unplaced-{run.pid}-{run.started_at!r}" for run in new_runs]
    key = ";".join(keys)
    if mac_idle.notify_build_queue(text, identity=mac_idle.OutageMessage(int(new_runs[0].started_at), reading.read_at, key)):
        notified.update((run.pid, run.started_at) for run in new_runs)


def refresh_aws_costs(instant: int, previous: aws_costs.AwsCosts | None) -> aws_costs.AwsCosts:
    try:
        return aws_bill_categories.read_report(instant)
    except aws_costs.SPEND_READ_ERRORS as error:
        print(f"Builds: cannot read AWS costs: {error}", file=sys.stderr)
        return previous if previous is not None else aws_costs.empty_costs(instant)


def check_mac_builds(notified: set[tuple[int, float]]) -> None:
    """Read the Mac builds and send their alerts. This work needs no open page."""
    queue_view.refresh_mac_builds()
    mac_reading = queue_view.read_mac_builds()
    notify_unplaced_mac_runs(mac_reading, notified)


def wait_for_viewer(configuration: FeedConfiguration) -> None:
    """Wait one feed interval, or until a browser reads the page."""
    folder = configuration.output_folder
    with local_release_waiter(folder, folder) as changes:
        # Watch before the check, so a read between the two still ends the wait.
        changes.arm()
        if not viewer_present(folder):
            changes.wait(configuration.interval_seconds)


def main(argv: Sequence[str]) -> int:
    args = page_arguments(argv)
    if args.command == "link":
        return page_link()
    if args.command == "refresh-report":
        folder = configured_output_folder(conf.read("memory_feed"))
        write_text_atomic(folder / REPORT_REFRESH_REQUEST, os.urandom(16).hex() + "\n", new_file_mode=0o600)
        return 0
    configuration = read_configuration()
    with closing(ReportRefresh(configuration.history_days)) as reports:
        return run_feed(args, configuration, reports)


def run_feed(args: PageArguments, configuration: FeedConfiguration, reports: ReportRefresh) -> int:
    """Publish the page data while a browser reads it. The Mac check runs at all times."""
    program_memory = program_memory_feed.configured_feed()
    ci_history = CIRunnerHistory()
    outside_cpu = OutsideCpuReadings()
    step_cpu = StepCpuReadings()
    merge_archive = MergeArchive()
    ci_jobs_refresh = ci_runs.RunnerJobsRefresh()
    publish_page(configuration)
    target = configuration.output_folder / DATA_NAME
    last_good: MemoryPage | NoGoodReading = NoGoodReading()
    report_version = ""
    refresh_request = configuration.output_folder / REPORT_REFRESH_REQUEST
    last_refresh_request = ""
    next_report_at = 0.0
    schedule = scheduled_runs.ScheduledRuns()
    saved_history = configuration.output_folder / scheduled_runs.SAVED_HISTORY_NAME
    timeline = ""
    timeline_refresh = None
    timeline_due = False
    encoded = body = ""
    report_costs: aws_costs.AwsCosts | None = None
    cost_read: Future[aws_costs.AwsCosts] | None = None
    costs_due = False
    feed_names = staff_names.FeedStaffNames()
    next_mac_at = 0.0
    mac_check: Future[None] | None = None
    paused = False
    holders: TokenHolders | TokenHoldersUnknown = NO_TOKEN_DUMP_YET
    next_tokens_at = 0.0
    notified_mac_runs: set[tuple[int, float]] = set()
    while True:
        if installed_feed_code_version(args.code_root) != LOADED_FEED_CODE_VERSION:
            print("The installed feed code changed. Restart the feed.", file=sys.stderr)
            # A pending refresh changes the history, so the earlier save stays.
            if timeline_refresh is None or timeline_refresh.done():
                schedule.save(saved_history)
            return 1
        now = time.monotonic()
        if now >= next_mac_at and mac_check is None:
            mac_check = background_read.start(queue_view.refresh_mac_builds if args.once
                                              else partial(check_mac_builds, notified_mac_runs), "mac-builds-refresh")
            next_mac_at = now + queue_view.mac_activity_refresh_seconds()
        if mac_check is not None and (args.once or mac_check.done()):
            try:
                mac_check.result()
            except Exception as error:
                print(f"Mac builds: {error}", file=sys.stderr)
            mac_check = None
        if not args.once and not viewer_present(configuration.output_folder):
            paused = True
            wait_for_viewer(configuration)
            continue
        resumed, paused = paused, False
        if resumed:
            # A CPU share or a runner reading from before the pause is not a present number.
            ci_history, outside_cpu, step_cpu = CIRunnerHistory(), OutsideCpuReadings(), StepCpuReadings()
            next_tokens_at = now
        try:
            requested = refresh_request.read_text(encoding="utf-8")
        except FileNotFoundError:
            requested = ""
        # The first reading after a pause goes out before the report.
        refresh_report = not resumed and (now >= next_report_at or requested != last_refresh_request)
        if refresh_report:
            encoded, read_again = reports.current(scheduled=now >= next_report_at)
            costs_due = True
            last_refresh_request = requested
            if read_again:
                next_report_at = now + configuration.report_refresh_seconds
        # Keep each refresh due while its previous read is pending.
        timeline_due |= refresh_report
        if costs_due and cost_read is None:
            costs_due = False
            cost_read = background_read.start(partial(refresh_aws_costs, int(time.time()), report_costs), "aws-costs-refresh")
        if cost_read is not None and (args.once or cost_read.done()):
            report_costs = cost_read.result()
            cost_read = None
            refresh_report = True
        if refresh_report and report_costs is not None:
            body = with_aws_costs(encoded, report_costs)
        completed = None
        if timeline_refresh is not None and timeline_refresh.done():
            completed, timeline_refresh = timeline_refresh, None
        try:
            if timeline_due and timeline_refresh is None:
                timeline_due = False
                if args.once:
                    timeline = schedule_field(schedule.refresh(datetime.now(UTC)))
                else:
                    timeline_refresh = scheduled_runs.start_refresh(schedule, datetime.now(UTC), saved_history)
            if completed is None and timeline_refresh is not None and timeline_refresh.done():
                completed, timeline_refresh = timeline_refresh, None
            if completed is not None:
                timeline = schedule_field(completed.result())
                refresh_report = True
        except Exception as error:
            print(f"Scheduled runs: {error}", file=sys.stderr)
            timeline = schedule_field({"error": "Scheduled runs are unavailable."})
            refresh_report = True
        # The page keeps the last published report until the first cost read ends.
        if refresh_report and body:
            completed = None
            report = published_report(body, timeline)
            if report.version != report_version:
                # The report goes first, so memory.json never names a report that is not written.
                write_text_atomic(configuration.output_folder / REPORT_NAME, report.text, new_file_mode=0o644)
                report_version = report.version
            del report
        try:
            if now >= next_tokens_at:
                # Read the dump that the previous request wrote, then ask for the next one.
                holders = newest_token_holders(configuration.token_dump_seconds)
                refused = request_token_dump()
                if refused:
                    holders = TokenHoldersUnknown(refused)
                # Count from after the request, so slow reads before it never shorten the interval.
                # After a pause, read the new dump in the next pass.
                next_tokens_at = time.monotonic() + (configuration.interval_seconds if resumed
                                                     else configuration.token_dump_seconds)
            payload: MemoryPage | RetainedReading | PageUnavailable = reading(configuration, report_version, holders,
                staff_source=feed_names.read, program_memory=program_memory, ci_history=ci_history,
                outside_cpu=outside_cpu, outside_sampled_at=now,
                step_cpu=step_cpu, merge_archive=merge_archive,
                ci_jobs_refresh=None if args.once else ci_jobs_refresh)
            last_good = payload
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            if isinstance(last_good, NoGoodReading):
                payload = {"ok": False, "error": str(error), "read_at": time.time()}
            else:
                payload = {**last_good, "read_error": str(error), "error_at": time.time()}
                payload["walk"] = last_good["walk"].copy()
                for index, row in enumerate(payload["walk"]):
                    if ("counted" in row and row.get("guest_run") and "read_at" in row
                            and not admission_records.guest_memory_fresh(row["read_at"], payload["error_at"])):
                        expired: RunRow = {**row, "used": admission_records.RunUseUnavailable("remote memory is unavailable")}
                        _ = expired.pop("read_at")
                        _ = expired.pop("cpu_share", None)
                        payload["walk"][index] = expired
        write_text_atomic(target, page_json(payload), new_file_mode=0o644)
        # The charts go before the page data and are removed after it, so the data never names an absent file.
        program_memory_feed.remove_other_charts(configuration.output_folder, {
            row["program_memory"] for row in (payload["walk"] if "walk" in payload else ()) if "program_memory" in row})
        del payload
        if refresh_report:
            release_free_memory()
        if args.once:
            return 0
        time.sleep(configuration.interval_seconds)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
