#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""List idle entries and remove approved folders of ended sessions, ended work and retired runs.

A KEEP or bulk/KEEP file in a work folder gives the reason to keep the whole folder. The run keeps tmp/ as TMPDIR.
A retired unit run has a recorded owner with no staff row. The sweep lists the whole folder as one retired-unit-run row.
Open phases, staff run pointers, active workers, process use, recent changes and unsaved Git work keep the run.
Each kind needs its own proof and approval in remove mode.
The sweep also lists each whole folder of ended work (ended_work.py, List 5699) as one ended-work-folder row.
It finds the folder by its work.json and reads no folder name. An item must be Closed; other work needs a recorded end.
The row comes `work_folder.keep_days` days after that end, when nothing uses or keeps the folder.
`tmp_sweep.py --work <List item or id>` prints the same judgment for one piece of work and removes nothing.
Use three clean tmp sweep lists for `sweep.py prove ended-work-folder`.
Use three clean tmp sweep lists for `sweep.py prove retired-unit-run`.
The first-run review reads the normal tmp sweep list.

Agents leave shots, traces, gate copies and scratch builds in /tmp/claude and in
Claude Code's own /tmp/claude-<uid>/<project>/ folders, and nothing removed
them: on 2026-10-25 the two held 122 GiB and 86 GiB. The nightly job runs
`sweep.py --unused-folders --all-machines` on natedev once a day. It calls run_if_due,
which runs this sweep when its last run started RUN_INTERVAL_SECONDS (one hour) or more ago.
`sweep.py --floor-only` calls run_if_due too. No timer runs the sweep on the Mac.
It also lists idle hand folders that agents leave in the memory root (MEMORY_ROOT).
The published list goes into nate's approval of each kind (List 2858). sweep.row_kind gives
retired runs the kind `retired-unit-run` and folders of ended work the kind `ended-work-folder`.
The sweep judges each Astra review folder separately under `astra-review`.
Dataclass code uses `dataclass-code`. Only the scratch folder of an ended session that holds no file uses `scratch`.
Other rows have no removal kind.
The sweep sends no notice and asks nobody. Nobody removes a listed entry by hand.
`tmp_sweep.py [--dry-run]` runs it at once and sends no notice.
For hand cleanup use `tmp_sweep.py --plan <new-plan.json>` first; it lists every
candidate with keep/remove and a reason, writes the plan, and removes nothing.
This diagnostic plan requires evidence that the work ended.
The timed sweep keeps top-level /tmp/claude entries and direct unit/delegate run
folders without that end evidence until nothing in them changed for 7 days.
Files and links at the top level also wait 7 days. Tempfile-named entries and
invoke/verify logs keep their existing rules. Every process and ownership check
still applies; the log distinguishes an ended owner from the 7-day fallback.
The timed sweep checks the startup hook's dataclass code cache (scripts/lib/python_startup/sitecustomize.py).
It lists an entry after lint.conf `dataclass_code_days` days without a change.

An entry is one top-level file, folder or link under a root: /tmp/claude,
/tmp/claude/delegate, /tmp/claude/unit, or a -<project>/ folder of each /tmp/claude-<uid>
and /session/<name>/unit/tmp/claude-<uid> folder this user owns, or a scratch root of scripts/lib/scratch.py
(build_folders.conf roots.scratch, and /tmp/claude/scratch, which natedev used before /build),
where each task's folder is an entry. The sweep checks each entry after its deadline or
after `tmp_sweep.task_idle_seconds` seconds without a change.
If the entry passes the other checks, the sweep lists it for manual removal.
Each running session's temp root (SESSION_TEMP_ROOT/<session id>, its TMPDIR) stays.
A retired run includes its tmp/ folder. Other runs keep their tmp/ folders.
Run keep reasons keep the run folder. Its tmp/ entries use the 4 h and process-use rules.
A director or session worktree guard permits the same checks for closed phases. Open runs and open phases stay.
Unreadable ownership or phase state keeps the affected entries. Each session temp entry also uses the 4 h rule.
In a temp folder a folder's ctime is no change, since
systemd-tmpfiles-clean moves it each day when it sets the folder's times back. In a temp folder (/tmp, $TMPDIR
and the Mac's per-user temp folder) only a tempfile folder is an entry, the
name a tempfile maker gives (TEMPFILE_NAME: Rust's tempfile crate, mktemp and
Python's tempfile), which test runs leave behind, and a log file of an older
lint/invoke.sh (INVOKE_TEMP_NAME). A direct/verify.sh run folder (verify_temp_name()) is an entry
too. The sweep checks it for vetted manual removal after its named run ends. In /tmp alone (the
wide root) every other empty folder this user owns, also one that holds only folders, is an entry
too, whatever its name, and uses the configured folder removal age instead. A folder a system tool owns (SYSTEM_TEMP_NAMES,
SYSTEM_TEMP_PREFIXES; an empty EMPTY_PREFIXES one aside), another root and a
folder that holds one stay. A folder in /tmp that holds something stays,
because it can hold work. Roots are real paths on both machines.
The sweep lists an entry for vetted manual removal only if both conditions apply:

  * nothing in it changed for IDLE_SECONDS. A change is the newer of mtime and
    ctime (a `cp -a` copy keeps its mtime but sets ctime), over every file,
    folder and link inside it; the entry's own times do not count, except for a
    file, a link, or a folder with nothing in it;
  * no process has its working folder, an open file or a mapped file inside it
    (one /proc scan per run; where no /proc exists, one lsof scan).

These stay too: runs named by staff rows, runs with any worker not ended (including
paused workers), and runs using a live or paused session worktree. These runs also keep folders named by cwd in their
detached_runs/*.json records. Empty detached_runs files are not records. Pending files are not read.
A live or paused worker thread keeps its session temp parent. The sweep checks old temp entries inside it.
An unreadable worker record keeps scratch entries and top-level /tmp/claude entries, and names
the record in the log. Before the sweep lists an idle entry, a Git check searches
every folder level without following links. A dirty work tree, a stash, or a failed Git check keeps the entry.
Every own commit must be reachable from the main branch of a named remote, or master if that remote has no main.
For a file remote, use the source branch.
Ignore a file remote if its source, Git directories or object stores depend on the folder under review.
Git commands have a timeout and never fetch.
Timed and manual cleanup use the same checks. The roots stay.
Staff records each director's open run.
A run also stays when its ownership record identifies a running director.
The `unit_runs.director` reader resolves that owner through staff.
A session folder stays when its name identifies a running session.
The sweep uses `tmp_sweep.session_entry_min_mib` as the minimum entry size in its scratchpad/ and tasks/ folders.
A live session keeps smaller entries there. Reads do not change mtime.
Use three clean tmp sweep lists for `sweep.py prove scratch`.
A whole session scratch folder must have a full session id and stay idle for `tmp_sweep.task_idle_seconds`.
A folder that holds a file, a link or a socket at any depth gets no row of the kind `scratch` (List 748).
A running session keeps the folder. A staff row with that id or that current session keeps it too.
A worker or a process also keeps it.
A path in the vault, a List record, origin/main, memory, session state, a unit note or a queue keeps the folder.
The same reader checks Astra names and also reads repository documents for them (scratch_references.py, List 6591).
If the sweep cannot read these files, it keeps every session folder.
The sweep checks again under the removal locks and records each removal as `ended session scratch`.
Idle entries in a live scratchpad keep their session id and tier B or clone label. The sweep only lists them.
The sweep keeps entries when it cannot read the session record or the entry.
A change review verdict ends the scratch task and keeps its folder for vetted manual removal.
The sweep does not follow links.
If neither /proc nor lsof can show which processes use an entry, the sweep keeps it.

Each run saves its summary in LOG_NAME in the lint sweep state folder: the start and end time, the rows for each reason,
the total size and each error in full. A run that stopped early shows NOT_ENDED. A summary stays LOG_KEEP_SECONDS.
A run prints counts and errors; the removal list holds the paths. A dry run prints each path and saves no summary.
This sweep replaced the 24-hour session scratch step (2026-10-21) and covers the same folders.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass


import ctypes
import json
from importlib import import_module
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum
from errno import EACCES, ENOENT
from functools import cache
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, TypedDict, cast
from urllib.parse import unquote, urlparse

from scripts.lib import build_folders, checkout_safety, conf, copy_record, file_lock, git_files, removal_approval, removal_guard, removal_proof, scratch, session_folder, unit_runs
from scripts.lib.cargo_output import SWEEP_STATE_ENV, sweep_state_dir
from scripts.lib.conf import UseConfiguredValue  # noqa: E402
from scripts.lib.python_startup.sitecustomize import dataclass_code_root, dataclass_code_usable  # noqa: E402
from scripts.lib.user_zone import user_zone  # noqa: E402
from scripts.message import sessions  # noqa: E402
from scripts.agents import remote
from scripts.mac_test import nextest_log
from scripts.direct import phase_paths, phase_reservation, recorder_state, work_record
from scripts.lint import astra_sweep as astra_sweep
from scripts.lint import ended_work
from scripts.worktree import worktree_records

if TYPE_CHECKING:
    from scripts.lint import scratch_references
    from scripts.production import staff

GIB = 1 << 30
HOUR_SECONDS = 3600
IDLE_SECONDS = 4 * HOUR_SECONDS
RUN_INTERVAL_SECONDS = HOUR_SECONDS
LOG_KEEP_SECONDS = 7 * 24 * HOUR_SECONDS
TMP_ROOT = "/tmp/claude"
SYSTEM_TEMP_ROOT = "/tmp"
# Folders in memory (List 2673). Agents make hand folders here with mktemp, and no other cleanup lists them.
MEMORY_ROOT = "/dev/shm"
# Names that system libraries keep in memory: LTTng wait files and POSIX semaphores.
MEMORY_SYSTEM_PREFIXES = ("lttng-ust-wait-", "sem.")
# Older sessions left their temporary folders in the former session root.
SESSION_TEMP_ROOT = str(session_folder.FORMER_ROOT)
# A run and a session use this folder of their run folder.
RUN_TEMP_NAME = session_folder.TEMP
# Older starts left scratch in /tmp/claude-<uid>/<project>/<session id>/.
SESSION_SCRATCH_PREFIX = "claude-"
# natedev keeps session scratch in /session/<name>/unit/tmp/claude-<uid>, with the same layout below it.
# A session that started before List 5699 keeps it in /session/<name>/claude-<uid>.
SESSION_ROOT = "/session"
SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
IDLE_AND_UNUSED = "idle and unused"
PROC_DIR = "/proc"
NO_IGNORED_FDS: frozenset[int] = frozenset()
# Where no /proc exists (the Mac), one lsof scan lists what each process uses.
LSOF = ("lsof", "-n", "-P", "-w", "-F", "pcfan")
LSOF_TIMEOUT_SECONDS = 120
# lsof's fd names for a working folder and for mapped files (program text, memory maps).
LSOF_CWD = "cwd"
LSOF_MAPPED = ("txt", "mem")
WORKS_IN = "works in it"
SEALED_MOUNT = "has it mounted in a sealed program"
ROOTS_IN = "has its root in it"
MAPS_FILE = "maps a file in it"
HOLDS_FILE = "holds a file open in it"
WRITES_FILE = "holds a file open for writing in it"
# The kept reason when the Cargo output guard keeps a folder's external output.
# The folder names tempfile makers give by default: Rust's tempfile crate ".tmp" and 6 letters or
# digits, mktemp "tmp." and 8 to 10, Python's tempfile "tmp" and 8 lower-case letters, digits or "_".
# Test runs leave them behind in the temp folders (3,058 Rust ones in natedev /tmp since 2026-09-06;
# 3,917 mktemp and Python ones on 2026-10-26).
# Folders in /tmp that system tools own; the 7-day rule never judges them, except an empty one with
# an EMPTY_PREFIXES name: nix-shell and nix develop leave theirs (1,321 on natedev, 2026-10-27).
SYSTEM_TEMP_NAMES = frozenset({"claude", ".X11-unix", ".ICE-unix", ".XIM-unix", ".font-unix", ".Test-unix"})
SYSTEM_TEMP_PREFIXES = ("systemd-private-", "tmux-", "nix-", "ssh-", "claude-", "com.apple.", "powerlog")
EMPTY_PREFIXES = ("nix-",)
# The logs of older copies of lint/invoke.sh. The current script keeps its logs in the folder of
# the run (build_folders.py tool).
INVOKE_TEMP_NAME = re.compile(r"lint_invoke\.\d+\.\d+\.log|buildlog\.\d+\.\d+\.(?:log|peak|peak\.cgroup)")
TEMPFILE_NAME = re.compile(r"\.tmp[A-Za-z0-9]{6}|tmp\.[A-Za-z0-9]{8,10}|tmp" + build_folders.MKDTEMP_SUFFIX_PATTERN)
# direct/verify.sh's run folder (its copy folders sit inside it), named with the run's pid. Its EXIT
# trap removes it, but a killed run leaves it (47 hold and 6 copy folders in natedev /tmp, 2026-10-27).
# If the named run ended, list the eligible folder for vetted manual removal.
# A folder name without a PID uses the 4 h rule.
def verify_temp_name() -> re.Pattern[str]:
    """Read the current prefixes for verify run folders."""
    return re.compile(
        "(?:" + "|".join(re.escape(build_folders.FOLDER_PREFIXES[kind].split("{owner}")[0])
                        for kind in ("verify-hold", "verify-copy"))
        + r")(?:(\d+)\.)?(?:" + build_folders.LEGACY_MKTEMP_SUFFIX_PATTERN
        + "|" + build_folders.MKDTEMP_SUFFIX_PATTERN + ")")


VERIFY_SCRIPT = "verify.sh"
# ps prints elapsed time to the second, so a run's start can read up to this late.
START_SLACK_SECONDS = 2.0
# A folder in /tmp that holds only folders, however deep, is empty; a tree of more folders than this
# counts as holding something (155 nix-shell folders of empty folders on natedev, 2026-10-27).
EMPTY_TREE_FOLDERS = 1000
DARWIN_TEMP_NAME = "CS_DARWIN_USER_TEMP_DIR"
DELETED_SUFFIX = " (deleted)"
STATE_ENV = SWEEP_STATE_ENV
# The old tmp-sweep.jsonl holds the only record of the removals until 2026-11-19. No run writes it.
LOG_NAME = "tmp-sweep-summary.jsonl"
NOT_ENDED = "not ended"
STAMP_NAME = "tmp-sweep.stamp"
TARGET_DELETES_NAME = "target-deletes.json"
DRY_RUN_FLAG = "--dry-run"

ROOT = "a root"
SESSION_RUNS = "its session runs"
DIRECTOR_RUNS = "its unit director runs"
ROW_WAITS = "its change review row waits for a verdict"
NO_SESSIONS = "a session record cannot be read"
IN_USE = "a process uses it"
VERIFY_RUNS = "its verify.sh run is running"
RECENT = "changed in the last 4 h"
RECENT_WIDE = "changed in the last 7 days"
NO_END_RECENT = "no record proves its owner ended, and it changed in the last 7 days"
NO_END_OLD = "no record proves its owner ended; unchanged for 7 days and unused"
TASK_OPEN = "its task is open and it changed in the last 7 days"
SMALL_IN_LIVE_SESSION = "under 1 GiB in a running session's folder"
UNLISTED_REASONS = (RECENT, RECENT_WIDE, SMALL_IN_LIVE_SESSION, TASK_OPEN,
                    *(reason.value for reason in ended_work.WorkKeepReason if reason not in ended_work.FAULTS))
LIST_COPY = "no record proves that the run of this List copy ended"
UNREADABLE = "it cannot be read"
PHASE_OPEN = "its phase is open"
HOLDS_CLAIM = "it holds a file claim"
HOLDS_WORK = "a work folder in it stays"
WORKER_USES = "a live worker uses it"
UNSAVED_WORK = "it holds unsaved git work"
NOT_EMPTY = "the folder holds a file or too many folders"
GIT_TIMEOUT_SECONDS = 10
NO_PROC = "no /proc or lsof to show which processes use it"
PROCESS_SCAN_INCOMPLETE = "process use scan is incomplete"
# A task read can fail for a moment while the task exits or reuses a descriptor number, so a failed read
# is read again after a short pause; a task that ended by then uses nothing.
TASK_READS = 3
TASK_REREAD_SECONDS = 0.01
# A descriptor number that closes and opens again between the listing and the read is read again.
DESCRIPTOR_READS = 3


class ReviewEntry(TypedDict):
    path: str
    gib: float
    last_change: str
    reason: str


class FailedEntry(TypedDict):
    path: str
    error: str


class RunRecord(TypedDict):
    """The summary of one run. `ended` is NOT_ENDED until the run ends. `faults` names what the run could not judge and kept."""
    started: str
    ended: str
    pid: int
    removal_list: str
    rows: int
    rows_by_reason: dict[str, int]
    total_bytes: int
    total_gib: float
    failed: list[FailedEntry]
    faults: list[str]
    kept: dict[str, int]
    kept_paths: dict[str, list[str]]


# The report_fault lines of the current run.
_faults: list[str] = []


@dataclass(frozen=True)
class Limit:
    """An entry goes when nothing in it changed at or after `since`; `recent` is why it stays when
    something did. Without `folder_ctime`, a folder's ctime is no change."""
    since: float
    recent: str
    folder_ctime: bool = True


def report_unreadable_copy_folder(path: Path, error: OSError) -> None:
    report_fault(f"cannot read {path}: {error}")


@dataclass(frozen=True)
class Roots:
    """The folders whose top-level entries the sweep judges, by kind. In a temp folder only a
    tempfile folder (TEMPFILE_NAME) and an invoke.sh log (INVOKE_TEMP_NAME) are judged, and in a
    wide one an empty folder too."""
    plain: tuple[str, ...]
    runs: tuple[str, ...]
    projects: tuple[str, ...]
    temp: tuple[str, ...] = ()
    scratch: tuple[str, ...] = ()
    wide: tuple[str, ...] = ()
    sessions: tuple[str, ...] = ()
    copies: tuple[str, ...] = ()
    # Dataclass code cache roots; prune_dataclass_code judges each entry of each cache tag folder.
    dataclass_code: tuple[str, ...] = ()
    # Memory roots; only an entry this user owns, with no MEMORY_SYSTEM_PREFIXES name, is judged.
    memory: tuple[str, ...] = ()
    # The `unit` folder of each session: its temporary folder, and the run folder of a unit with no run level.
    # The work folders of that unit are beside it.
    units: tuple[str, ...] = ()
    verify_temp_name: re.Pattern[str] = field(default_factory=verify_temp_name, kw_only=True)

    def all(self) -> tuple[str, ...]:
        return (self.plain + self.runs + self.projects + self.temp + self.scratch + self.sessions + self.copies
                + self.memory)

    def entries(self, root: str, *,
        unreadable_copies: Callable[[Path, OSError], None] = report_unreadable_copy_folder,
    ) -> Iterator[os.DirEntry[str]]:
        """The entries of root the sweep judges, without retaining the directory."""
        build = copy_record.build_root()
        resolved = Path(root).resolve()
        archive = build_folders.archive_root()
        if build_folders.archive_path(resolved, build, archive):
            return
        if root in self.copies:
            for pair in scratch.legacy_copy_pairs(Path(root), unreadable=unreadable_copies):
                for entry in listing(str(pair), unreadable=unreadable_copies):
                    path = Path(entry.path)
                    copy = scratch.removal_target(path)
                    if copy is not None:
                        removal = scratch.checked_removal(copy)
                        if isinstance(removal, (copy_record.Registered, scratch.StaleRemoval)) or (
                                isinstance(removal, copy_record.NotRegistered) and not os.path.lexists(entry.path)):
                            continue
                    if not scratch.protected_build_path(path, archive):
                        yield entry
            return
        in_build_root = resolved.is_relative_to(build)
        for entry in listing(root):
            if in_build_root and scratch.protected_build_path(Path(entry.path), archive):
                continue
            if root in self.memory and not judged_memory(entry):
                continue
            if root not in self.temp or self.judged_temp(root, entry):
                yield entry

    def judged_temp(self, root: str, entry: os.DirEntry[str]) -> bool:
        try:
            if entry.is_symlink():
                return False
            if entry.is_file():
                return INVOKE_TEMP_NAME.fullmatch(entry.name) is not None
            return entry.is_dir() and (TEMPFILE_NAME.fullmatch(entry.name) is not None
                                       or self.verify_temp_name.fullmatch(entry.name) is not None
                                       or self.judged_empty(root, entry))
        except OSError:
            return False

    def is_wide(self, root: str, entry: os.DirEntry[str]) -> bool:
        """Whether entry uses the configured folder removal age: an empty folder in a wide root that is
        no tempfile folder."""
        name = entry.name
        return root in self.wide and not any(pattern.fullmatch(name) for pattern in (TEMPFILE_NAME, INVOKE_TEMP_NAME, self.verify_temp_name))

    def limit(self, root: str, entry: os.DirEntry[str], now: float, proc: str = PROC_DIR, *,
        lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
        scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    ) -> Limit:
        """Return the idle limit and the time fields used to assess the entry."""
        if isinstance(lint_settings, UseConfiguredValue):
            lint_settings = conf.read("lint")
        if isinstance(scratch_settings, UseConfiguredValue):
            scratch_settings = conf.read("scratch")
        verify = self.verify_temp_name.fullmatch(entry.name) if root in self.temp else None
        if verify is not None and verify.group(1):
            try:
                made = entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                made = now
            running = verify_running(int(verify.group(1)), made, now, proc)
            return Limit(float("-inf"), VERIFY_RUNS) if running else Limit(float("inf"), RECENT)
        if root in self.scratch:
            record = scratch.task_of(Path(entry.path), scratch_settings=scratch_settings,
                                     intent=scratch.RemovalIntentAccess.READ_ONLY)
            if isinstance(record, copy_record.Registered) and scratch.ended(record.task, now):
                return Limit(float("inf"), RECENT)
            if isinstance(record, copy_record.Registered):
                return Limit(now - lint_settings.whole("tmp_sweep.task_idle_seconds"), TASK_OPEN)
        if root in self.copies:
            if isinstance(scratch.checked_removal(Path(entry.path)), copy_record.Registered):
                return Limit(float("inf"), TASK_OPEN)
            record = scratch.task_of(Path(entry.path), scratch_settings=scratch_settings,
                                     intent=scratch.RemovalIntentAccess.READ_ONLY)
            landed = isinstance(record, copy_record.Registered) and record.task.startswith("landed:")
            return Limit(now - wide_idle_seconds(lint_settings=lint_settings) if landed else float("inf"), TASK_OPEN)
        # systemd-tmpfiles-clean sets each folder's times back after it reads it, which moves the
        # folder's ctime, so in a temp folder only a folder's mtime counts.
        if self.is_wide(root, entry):
            return Limit(now - wide_idle_seconds(lint_settings=lint_settings), RECENT_WIDE, folder_ctime=False)
        return Limit(now - IDLE_SECONDS, RECENT, folder_ctime=root not in self.temp)

    def judged_empty(self, root: str, entry: os.DirEntry[str]) -> bool:
        """An empty folder of a wide root that this user owns, that no system tool owns (an
        EMPTY_PREFIXES name aside), and that is no other root."""
        name = entry.name
        if root not in self.wide or name in SYSTEM_TEMP_NAMES or (
                name.startswith(SYSTEM_TEMP_PREFIXES) and not name.startswith(EMPTY_PREFIXES)):
            return False
        if not holds_no_file(entry.path):
            return False
        inside = os.path.join(entry.path, "")
        if any(other == entry.path or other.startswith(inside) for other in self.all()):
            return False
        try:
            return entry.stat(follow_symlinks=False).st_uid == os.getuid()
        except OSError:
            return False


@dataclass
class Sweep:
    review: list[ReviewEntry] = field(default_factory=list)
    failed: list[FailedEntry] = field(default_factory=list)
    kept: dict[str, list[str]] = field(default_factory=dict)
    review_bytes: int = 0

    def keep(self, path: str, reason: str) -> None:
        self.kept.setdefault(reason, []).append(path)


def default_roots(tmp_root: str = TMP_ROOT, run_roots: Sequence[str] | None = None,
                  session_roots: Sequence[str] | None = None, temp_roots: Sequence[str] | None = None,
                  scratch_roots: Sequence[str] | None = None, wide_roots: Sequence[str] | None = None,
                  session_temp_roots: Sequence[str] | None = None, memory_roots: Sequence[str] | None = None) -> Roots:
    """Each root by its real path; only the scratch and copies roots differ by host. Only the live /tmp root
    adds the dataclass code cache root. The Mac's /tmp is a link to
    /private/tmp, and lsof prints real paths. The wide root is /tmp alone: $TMPDIR and the Mac's
    temp folder hold app state, and macOS clears its own. Only the live /tmp root adds MEMORY_ROOT."""
    runs = tuple(str(root) for root in unit_runs.run_roots()) if run_roots is None else run_roots
    sessions_at = session_scratch_roots() if session_roots is None else session_roots
    projects = tuple(entry.path for root in sessions_at for entry in listing(os.path.realpath(root))
                     if entry.name.startswith("-") and entry.is_dir(follow_symlinks=False))
    temp = temp_folders() if temp_roots is None else temp_roots
    live = os.path.realpath(tmp_root) == os.path.realpath(TMP_ROOT)
    task_roots = ((str(copy_record.root()), str(copy_record.FORMER_ROOT)) if live else (str(copy_record.root()),)
                  ) if scratch_roots is None else scratch_roots
    temp_real = tuple(os.path.realpath(root) for root in temp)
    wide = (SYSTEM_TEMP_ROOT,) if wide_roots is None else wide_roots
    if session_temp_roots is None:
        former = str(session_folder.former_root()) if SESSION_TEMP_ROOT == str(session_folder.FORMER_ROOT) else SESSION_TEMP_ROOT
        session_temp_roots = (former,)
    copies = (copy_record.copies_root(), copy_record.FORMER_COPIES_ROOT) if live else (Path(tmp_root) / "copies",)
    memory = ((MEMORY_ROOT,) if live else ()) if memory_roots is None else memory_roots
    return Roots((os.path.realpath(tmp_root),), tuple(os.path.realpath(root) for root in runs), projects,
                 temp_real, tuple(dict.fromkeys(os.path.realpath(root) for root in task_roots if os.path.isdir(root))),
                 tuple(real for root in wide if (real := os.path.realpath(root)) in temp_real),
                 tuple(os.path.realpath(root) for root in session_temp_roots if os.path.isdir(root)),
                 tuple(dict.fromkeys(os.path.realpath(root) for root in copies)),
                 (dataclass_code_root(),) if live else (),
                 tuple(dict.fromkeys(real for root in memory if os.path.isdir(real := os.path.realpath(root)))),
                 tuple(os.path.realpath(unit) for unit in unit_runs.session_unit_folders()) if run_roots is None else ())


def judged_memory(entry: os.DirEntry[str]) -> bool:
    """An entry of a memory root that this user owns and that is no link.

    The names of system libraries and the parent of the test run folders do not count.
    """
    if entry.name == build_folders.TEST_RUNS_NAME or entry.name.startswith(MEMORY_SYSTEM_PREFIXES):
        return False
    try:
        return not entry.is_symlink() and entry.stat(follow_symlinks=False).st_uid == os.getuid()
    except OSError:
        return False


def session_scratch_roots() -> tuple[str, ...]:
    """Each claude-<uid> folder this user owns in /tmp, in /session/<name>/unit/tmp and in /session/<name>.
    A missing or unreadable parent holds none."""
    owned: list[str] = []
    sessions = [entry.path for entry in listing(SESSION_ROOT)]
    for parent in (SYSTEM_TEMP_ROOT, *sessions, *(str(session_folder.temp_folder(Path(path))) for path in sessions)):
        for entry in listing(parent):
            if not entry.name.startswith(SESSION_SCRATCH_PREFIX) or not entry.name[len(SESSION_SCRATCH_PREFIX):].isdigit():
                continue
            try:
                if entry.is_dir(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_uid == os.getuid():
                    owned.append(entry.path)
            except OSError:
                continue
    return tuple(owned)


def temp_folders() -> tuple[str, ...]:
    """/tmp, $TMPDIR and the Mac's per-user temp folder, each by its real path, once."""
    try:
        darwin = os.confstr(DARWIN_TEMP_NAME) or ""
    except (ValueError, OSError):
        darwin = ""
    candidates = (SYSTEM_TEMP_ROOT, os.environ.get("TMPDIR", ""), darwin)
    return tuple(dict.fromkeys(os.path.realpath(path) for path in candidates if path and os.path.isdir(path)))


def holds_no_file(folder: str) -> bool:
    """Whether folder holds only folders, however deep (or nothing). A link, a socket or a tree
    of more than EMPTY_TREE_FOLDERS folders holds something; links are never followed."""
    frontier = [folder]
    walked = 0
    while frontier:
        walked += 1
        if walked > EMPTY_TREE_FOLDERS:
            return False
        try:
            with os.scandir(frontier.pop()) as entries:
                for entry in entries:
                    if not entry.is_dir(follow_symlinks=False):
                        return False
                    frontier.append(entry.path)
        except OSError:
            return False
    return True


def process_start(pid: int, now: float, proc: str = PROC_DIR) -> tuple[float, list[str]] | None:
    """When pid started and its arguments, from proc, else from ps (the Mac); None when it is gone
    or cannot be read."""
    if os.path.isdir(proc):
        try:
            with open(os.path.join(proc, str(pid), "cmdline"), "rb") as handle:
                arguments = handle.read().decode(errors="replace").split("\0")
            with open(os.path.join(proc, str(pid), "stat"), encoding="utf-8") as handle:
                fields = handle.read().rpartition(")")[2].split()
            with open(os.path.join(proc, "stat"), encoding="utf-8") as handle:
                boot = next(int(line.split()[1]) for line in handle if line.startswith("btime "))
            return boot + int(fields[19]) / os.sysconf("SC_CLK_TCK"), arguments
        except (OSError, ValueError, IndexError, StopIteration):
            return None
    try:
        completed = subprocess.run(["ps", "-o", "etime=", "-o", "command=", "-p", str(pid)],
                                   capture_output=True, text=True, check=False, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    elapsed, _, command = completed.stdout.strip().partition(" ")
    seconds = elapsed_seconds(elapsed)
    return None if seconds is None else (now - seconds, command.split())


def elapsed_seconds(elapsed: str) -> int | None:
    """ps etime, [[dd-]hh:]mm:ss, in seconds."""
    days, _, clock = elapsed.rpartition("-")
    parts = clock.split(":")
    if not 2 <= len(parts) <= 3 or not all(part.isdigit() for part in parts) or (days and not days.isdigit()):
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds + int(days or 0) * 86400


def verify_running(pid: int, made: float, now: float, proc: str = PROC_DIR) -> bool:
    """Whether pid is a verify.sh run that started before made, the folder's mtime: a pid reused by
    another process, or by a later run, is not the run that made the folder."""
    started = process_start(pid, now, proc)
    if started is None:
        return False
    start, arguments = started
    return any(os.path.basename(argument) == VERIFY_SCRIPT for argument in arguments) and start <= made + START_SLACK_SECONDS


def listing(directory: str, *, unreadable: Callable[[Path, OSError], None] | None = None) -> Iterator[os.DirEntry[str]]:
    try:
        with os.scandir(directory) as entries:
            yield from entries
    except FileNotFoundError:
        return
    except OSError as error:
        if unreadable is not None:
            unreadable(Path(directory), error)


def running_session_ids() -> frozenset[str] | None:
    """The id of every session whose process runs; None when a session record cannot be read, since
    that session can be live."""
    registry = sessions.read_registry()
    if registry.unreadable:
        return None
    return frozenset(entry.record["sessionId"] for entry in registry.entries
                     if sessions.running_session(entry.record))


@dataclass(frozen=True)
class KernelHiddenProcess:
    """A live process that the kernel hides from the caller."""

    pid: int
    comm: str


@dataclass(frozen=True)
class CwdOnlyProcess:
    """A process that used a scanned folder only as its working directory."""

    start_ticks: int
    executable: str


@dataclass(frozen=True)
class ProcessUsesKnown:
    """Paths found during the scan and any unreadable processes."""
    paths: list[tuple[str, int, str]]
    unreadable_cwd_pids: tuple[int, ...] = ()
    unreadable_process_pids: tuple[int, ...] = ()
    kernel_hidden: tuple[KernelHiddenProcess, ...] = ()
    cwd_only_processes: dict[int, CwdOnlyProcess] = field(default_factory=dict)
    commands: dict[int, str] = field(default_factory=dict)
    # For each pid in unreadable_process_pids: the pid, its command name and why the read failed.
    incomplete_reasons: dict[int, str] = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class ProcessUsesUnavailable:
    """Process use cannot be checked; candidates must stay."""


@dataclass(frozen=True)
class ProcessUsesIncomplete(ProcessUsesUnavailable):
    """The proc table exists, but the scan could not finish."""


@dataclass(frozen=True)
class LsofScanFailed(ProcessUsesUnavailable):
    """The lsof scan did not supply complete process evidence."""

    reason: str


class UserProcessStatus(Enum):
    SKIP_PROCESS = "skip process"
    UNREADABLE = "unreadable"


@dataclass(frozen=True)
class LinuxProcessStat:
    state: str
    parent: int
    start_ticks: int


def linux_process_stat(path: str | Path) -> LinuxProcessStat:
    """Read the process state, parent, and start time in kernel clock ticks."""
    fields = (Path(path) / "stat").read_text(errors="replace").rpartition(")")[2].split()
    return LinuxProcessStat(fields[0], int(fields[1]), int(fields[19]))


def permitted_capabilities(status: Sequence[str]) -> int:
    for line in status:
        if line.startswith("CapPrm:"):
            value = line.removeprefix("CapPrm:").strip()
            if re.fullmatch(r"[0-9a-fA-F]+", value):
                return int(value, 16)
            break
    raise ValueError("missing or invalid CapPrm")


@dataclass(frozen=True)
class UserTask:
    path: str
    status: list[str]
    exited: bool
    owned_by_user: bool

    def has_other_threads(self) -> bool:
        return self.exited or not any(line.startswith("Threads:") and line.split() == ["Threads:", "1"]
                                      for line in self.status)


def _task_still_exists(path: str) -> bool:
    try:
        _ = os.stat(path, follow_symlinks=False)
    except (FileNotFoundError, ProcessLookupError):
        return False
    except OSError:
        pass
    return True


def _user_task(path: str, user: int) -> UserTask | UserProcessStatus:
    try:
        with open(os.path.join(path, "status"), encoding="ascii", errors="replace") as handle:
            status = handle.read().splitlines()
        users = next(line.split()[1:3] for line in status if line.startswith("Uid:"))
        state = next(line.split()[1] for line in status if line.startswith("State:"))
        if len(users) != 2 or not all(uid.isdecimal() for uid in users):
            return UserProcessStatus.UNREADABLE
        return UserTask(path, status, state in ("Z", "X"), str(user) in users)
    except (FileNotFoundError, ProcessLookupError):
        return UserProcessStatus.UNREADABLE if _task_still_exists(path) else UserProcessStatus.SKIP_PROCESS
    except (OSError, StopIteration, IndexError):
        return UserProcessStatus.UNREADABLE


def _thread_entries(leader: os.DirEntry[str]) -> Iterator[os.DirEntry[str] | UserProcessStatus]:
    try:
        with os.scandir(os.path.join(leader.path, "task")) as entries:
            for entry in entries:
                if entry.name.isdecimal() and entry.name != leader.name:
                    yield entry
    except (FileNotFoundError, ProcessLookupError):
        if _task_still_exists(leader.path):
            yield UserProcessStatus.UNREADABLE
    except OSError:
        yield UserProcessStatus.UNREADABLE


def kernel_hidden_process(path: str, pid: int, status: list[str], user: int, caller_capabilities: int
                          ) -> KernelHiddenProcess | UserProcessStatus:
    """Check the kernel exceptions after a path read returns EACCES."""
    try:
        if (permitted_capabilities(status) & ~caller_capabilities == 0
                and os.lstat(os.path.join(path, "cwd")).st_uid == user):
            return UserProcessStatus.UNREADABLE
        with open(os.path.join(path, "comm"), encoding="utf-8", errors="replace") as handle:
            comm = handle.read().rstrip("\n").replace("\n", "\\n")
        return KernelHiddenProcess(pid, comm)
    except FileNotFoundError:
        try:
            _ = os.stat(path, follow_symlinks=False)
        except FileNotFoundError:
            return UserProcessStatus.SKIP_PROCESS
        except OSError:
            pass
    except (OSError, ValueError):
        pass
    return UserProcessStatus.UNREADABLE


class MissingProcessData(Enum):
    DESCRIPTOR = "a file descriptor could not be read"
    PATH_VARIANTS = "a process path has too many newline escapes"
    TASK_LINK = "a task's working directory or root could not be read"


PATH_ESCAPE = b"\\012"


def proc_path_candidates(text: bytes) -> tuple[bytes, ...] | MissingProcessData:
    """Keep each possible spelling of one path from /proc."""
    escape = PATH_ESCAPE
    escape_count = text.count(escape)
    if escape_count > 4:
        return MissingProcessData.PATH_VARIANTS
    candidates: tuple[bytes, ...] = (text,)
    if escape_count:
        first, *parts = text.split(escape)
        candidates = (first,)
        for part in parts:
            candidates = tuple(path + separator + part for path in candidates for separator in (escape, b"\n"))
    suffix = os.fsencode(DELETED_SUFFIX)
    if text.endswith(suffix):
        return (*candidates, *(path.removesuffix(suffix) for path in candidates))
    return candidates


@dataclass(frozen=True)
class WorkerRemovalDescriptors:
    """Descriptors that the cleanup worker holds for its guarded removal."""

    pid: int
    numbers: frozenset[int]


class NoWorkerDescriptors(Enum):
    NONE = "no worker descriptors"


KCMP_FILES = 2
KCMP_FS = 3


@cache
def _kcmp_syscall() -> tuple[int, Callable[[int, int, int, int, int, int], int]] | None:
    number = {"x86_64": 312, "aarch64": 272}.get(os.uname().machine)
    if number is None:
        return None
    try:
        syscall = ctypes.CDLL(None, use_errno=True).syscall
    except (OSError, AttributeError):
        return None
    syscall.argtypes = [ctypes.c_long, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong]
    syscall.restype = ctypes.c_long
    return number, cast(Callable[[int, int, int, int, int, int], int], syscall)


def _shares_leader_paths(pid: int, tid: int) -> bool:
    """Check whether the leader and thread share the descriptor table and filesystem state."""
    kcmp = _kcmp_syscall()
    if kcmp is None:
        return False
    number, syscall = kcmp
    return syscall(number, pid, tid, KCMP_FILES, 0, 0) == 0 and syscall(number, pid, tid, KCMP_FS, 0, 0) == 0


def _shares_descriptor_table(pid: int, tid: int) -> bool:
    kcmp = _kcmp_syscall()
    if kcmp is None:
        return False
    number, syscall = kcmp
    return syscall(number, pid, tid, KCMP_FILES, 0, 0) == 0


def _read_process_paths(path: str, pid: int, prefix: tuple[bytes, ...], *, strict: bool,
                        ignored_fds: frozenset[int], found: list[tuple[str, int, str]],
                        unreadable: set[int], read_shared_paths: bool = True,
                        stop_after_first_use: bool = False,
                        classify_fd_access: bool = True) -> set[int | None | MissingProcessData]:
    read_errors: set[int | None | MissingProcessData] = set()
    process = os.fsencode(path)
    first_match = len(found)
    match_prefix = tuple(root.rstrip(b"/") + b"/" for root in prefix) if stop_after_first_use else prefix
    # A spelling that differs from the text has a newline in place of an escape, so a prefix with no
    # newline matches a spelling only when it starts the text itself. Most text then needs one check.
    plain_prefix = not any(b"\n" in root for root in prefix)
    find_prefix = re.compile(b"|".join(map(re.escape, prefix))).search

    def matching_paths(text: bytes) -> Iterator[str]:
        if plain_prefix and not text.startswith(prefix) and PATH_ESCAPE not in text:
            return
        candidates = proc_path_candidates(text)
        if isinstance(candidates, MissingProcessData):
            read_errors.add(candidates)
            return
        for candidate in candidates:
            if candidate.startswith(match_prefix) or (stop_after_first_use and candidate in prefix):
                yield os.fsdecode(candidate)

    try:
        cwd = os.readlink(os.path.join(process, b"cwd"))
    except FileNotFoundError:
        read_errors.add(MissingProcessData.TASK_LINK)
    except PermissionError as error:
        unreadable.add(pid)
        read_errors.add(error.errno)
    except OSError as error:
        read_errors.add(error.errno)
    else:
        found.extend((target, pid, WORKS_IN) for target in matching_paths(cwd))
        if stop_after_first_use and len(found) > first_match:
            return read_errors
    links = ((b"root", ROOTS_IN), (b"exe", MAPS_FILE)) if read_shared_paths else ((b"root", ROOTS_IN),)
    for name, how in links:
        try:
            target = os.readlink(os.path.join(process, name))
        except FileNotFoundError:
            read_errors.add(MissingProcessData.TASK_LINK if name == b"root" else ENOENT)
            continue
        except OSError as error:
            read_errors.add(error.errno)
            continue
        found.extend((name, pid, how) for name in matching_paths(target))
        if stop_after_first_use and len(found) > first_match:
            return read_errors
    fds = os.path.join(path, "fd")
    try:
        with os.scandir(fds) as descriptors:
            for fd in descriptors:
                if fd.name.isdecimal() and int(fd.name) in ignored_fds:
                    continue
                try:
                    target = _descriptor_target(fd.path)
                except OSError as error:
                    read_errors.add(error.errno)
                    continue
                if target is DescriptorClosed.CLOSED:
                    continue
                if isinstance(target, MissingProcessData):
                    read_errors.add(target)
                    continue
                matches = tuple(matching_paths(target))
                if not matches:
                    continue
                how = HOLDS_FILE
                if not strict and classify_fd_access:
                    try:
                        with open(os.path.join(path, "fdinfo", fd.name), encoding="utf-8") as info:
                            for line in info:
                                if line.startswith("flags:") and int(line.split()[1], 8) & os.O_ACCMODE in (os.O_WRONLY, os.O_RDWR):
                                    how = WRITES_FILE
                    except (OSError, ValueError):
                        pass
                found.extend((name, pid, how) for name in matches)
                if stop_after_first_use:
                    return read_errors
    except FileNotFoundError:
        read_errors.add(MissingProcessData.DESCRIPTOR)
    except OSError as error:
        read_errors.add(error.errno)
    if not read_shared_paths:
        return read_errors
    try:
        with open(os.path.join(path, "maps"), "rb") as handle:
            maps = handle.read()
        # One search of the whole file skips the line scan when no line can name a prefix.
        skip_maps = plain_prefix and PATH_ESCAPE not in maps and find_prefix(maps) is None
        for line in () if skip_maps else maps.split(b"\n"):
            if plain_prefix and PATH_ESCAPE not in line and find_prefix(line) is None:
                continue
            parts = line.split(maxsplit=5)
            if len(parts) != 6:
                continue
            found.extend((target, pid, MAPS_FILE) for target in matching_paths(parts[5]))
            if stop_after_first_use and len(found) > first_match:
                return read_errors
    except FileNotFoundError:
        read_errors.add(ENOENT)
    except OSError as error:
        read_errors.add(error.errno)
    return read_errors


class DescriptorClosed(Enum):
    CLOSED = "the descriptor closed"


def _descriptor_target(path: str) -> bytes | DescriptorClosed | MissingProcessData:
    """Read a descriptor link; a number that closed and opened again between two reads is read again."""
    for _ in range(DESCRIPTOR_READS):
        try:
            return os.readlink(os.fsencode(path))
        except FileNotFoundError:
            # A descriptor that closed after the listing holds nothing; a busy process such as kwin closes them often.
            if not os.path.lexists(path):
                return DescriptorClosed.CLOSED
    return MissingProcessData.DESCRIPTOR


def _read_failure(errors: set[int | None | MissingProcessData]) -> str:
    """Name the failed reads of one task."""
    names = {error.value if isinstance(error, MissingProcessData)
             else "an unknown read error" if error is None else os.strerror(error).lower() for error in errors}
    return "; ".join(sorted(names))


def _command_name(path: str) -> str:
    try:
        with open(os.path.join(path, "comm"), encoding="utf-8", errors="replace") as handle:
            return handle.read().rstrip("\n").replace("\n", "\\n")
    except OSError:
        return ""


def process_clear_beyond_cwd(process: Path, pid: int, folders: tuple[str, ...]) -> bool:
    """Check one process for other uses of the folders."""
    task = _user_task(str(process), os.geteuid())
    if not isinstance(task, UserTask) or not task.owned_by_user or task.has_other_threads():
        return False
    found: list[tuple[str, int, str]] = []
    errors = _read_process_paths(str(process), pid, tuple(map(os.fsencode, folders)), strict=True, ignored_fds=NO_IGNORED_FDS,
                                 found=found, unreadable=set())
    return not errors and not any(
        how != WORKS_IN and any(name == folder or name.startswith(folder + os.sep) for folder in folders)
        for name, _, how in found
    )


def _live_proc_table(proc: str) -> bool:
    if sys.platform == "linux" and proc.rstrip("/") == "/proc":
        with suppress(OSError):
            return os.readlink(os.path.join(proc, "self")) == str(os.getpid())
    return False


def process_paths(proc: str, prefix: str | tuple[str, ...], *,
                  require_readable_user_processes: bool = False,
                  user_processes_only: bool = False,
                  ignored_self_fds: frozenset[int] = NO_IGNORED_FDS,
                  worker_fds: WorkerRemovalDescriptors | NoWorkerDescriptors = NoWorkerDescriptors.NONE,
                  stop_after_first_use: bool = False,
                  classify_fd_access: bool = True,
                  read_runner_uses: Callable[[str, int], None] | None = None,
                  ) -> ProcessUsesKnown | ProcessUsesUnavailable:
    """Read matching paths from live processes and report incomplete reads.

    Read the leader before comparing its threads or reading their status.
    Ignore processes that end during the scan.
    Stop at the first confirmed use per process when the caller checks one folder.
    With user_processes_only, skip other users' processes as strict mode does, but keep the
    non-strict reads.
    """
    try:
        _ = os.stat(proc, follow_symlinks=False)
    except FileNotFoundError:
        return ProcessUsesUnavailable()
    except OSError:
        return ProcessUsesIncomplete()
    try:
        with os.scandir(proc) as entries:
            processes = list(entries)
    except OSError:
        return ProcessUsesIncomplete()
    live_proc = _live_proc_table(proc)
    strict = require_readable_user_processes
    owned_only = strict or user_processes_only

    @cache
    def caller_capabilities() -> int | None:
        try:
            with open(os.path.join(proc, "self", "status"), encoding="ascii", errors="replace") as handle:
                return permitted_capabilities(handle.read().splitlines())
        except (OSError, ValueError):
            return None

    if strict and caller_capabilities() is None:
        return ProcessUsesIncomplete()
    found: list[tuple[str, int, str]] = []
    path_prefix = tuple(map(os.fsencode, (prefix,) if isinstance(prefix, str) else prefix))
    mount_roots = tuple(Path(os.fsdecode(root)) for root in path_prefix)
    mounts = checkout_safety.SealedFolderScan(Path(proc))
    stop_after_first_use = stop_after_first_use and strict and len(path_prefix) == 1
    unreadable: set[int] = set()
    incomplete: set[int] = set()
    reasons: dict[int, str] = {}

    def keep_incomplete(pid: int, path: str, reason: str) -> None:
        incomplete.add(pid)
        name = _command_name(path)
        _ = reasons.setdefault(pid, f"pid {pid} ({name}): {reason}" if name else f"pid {pid}: {reason}")

    kernel_hidden: dict[int, KernelHiddenProcess] = {}
    cwd_only_processes: dict[int, CwdOnlyProcess] = {}
    user = os.geteuid()
    for entry in processes:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        ignored_fds = ignored_self_fds if pid == os.getpid() else NO_IGNORED_FDS
        if isinstance(worker_fds, WorkerRemovalDescriptors) and pid == worker_fds.pid:
            ignored_fds = ignored_fds | worker_fds.numbers
        leader = _user_task(entry.path, user)
        if leader is UserProcessStatus.UNREADABLE:
            keep_incomplete(pid, entry.path, "its status cannot be read")
        if not isinstance(leader, UserTask) or (owned_only and not leader.owned_by_user):
            continue
        if read_runner_uses is not None and not leader.exited:
            read_runner_uses(leader.path, pid)
        threaded = leader.has_other_threads()
        threads = _thread_entries(entry) if threaded else ()
        read_shared_paths = True
        compare_threads = False
        reported_mounts: set[Path] = set()
        for task in chain((leader,), threads):
            task_ignored_fds = ignored_fds
            if task is UserProcessStatus.UNREADABLE:
                keep_incomplete(pid, entry.path, "its thread list cannot be read")
                continue
            if isinstance(task, os.DirEntry):
                tid = int(task.name)
                if compare_threads and _shares_leader_paths(pid, tid):
                    continue
                if ignored_fds and (not live_proc or not _shares_descriptor_table(pid, tid)):
                    task_ignored_fds = NO_IGNORED_FDS
                thread_path = task.path
                task = _user_task(thread_path, user)
                if task is UserProcessStatus.UNREADABLE:
                    keep_incomplete(pid, thread_path, "a thread status cannot be read")
            if not isinstance(task, UserTask) or task.exited or (owned_only and not task.owned_by_user):
                continue
            before_mounts = len(found)
            try:
                for folder in mounts.for_process(Path(task.path)):
                    if folder not in reported_mounts and any(folder.is_relative_to(root) for root in mount_roots):
                        reported_mounts.add(folder)
                        found.append((str(folder), pid, SEALED_MOUNT))
                        if stop_after_first_use:
                            break
            except (OSError, ValueError):
                keep_incomplete(pid, task.path, "its mount table cannot be read")
            if stop_after_first_use and len(found) > before_mounts:
                break
            start_ticks = -1
            if strict and not threaded and not stop_after_first_use and len(found) == before_mounts:
                with suppress(OSError, ValueError, IndexError):
                    start_ticks = linux_process_stat(task.path).start_ticks
            first_path = len(found)
            read_errors: set[int | None | MissingProcessData] = set()
            task_unreadable: set[int] = set()
            for read in range(TASK_READS):
                del found[first_path:]
                task_unreadable = set()
                read_errors = _read_process_paths(task.path, pid, path_prefix, strict=strict, ignored_fds=task_ignored_fds,
                                                 found=found, unreadable=task_unreadable,
                                                 read_shared_paths=read_shared_paths,
                                                 stop_after_first_use=stop_after_first_use,
                                                 classify_fd_access=classify_fd_access)
                # A missing executable is no failure, and a missing task link is none in a process with one thread.
                # EACCES alone is the stable answer for a process that the kernel hides.
                failed = read_errors - {ENOENT} - (set() if threaded else {MissingProcessData.TASK_LINK})
                if not failed or failed == {EACCES} or read == TASK_READS - 1:
                    break
                time.sleep(TASK_REREAD_SECONDS)
                again = _user_task(task.path, user)
                if not isinstance(again, UserTask) or again.exited:
                    read_errors = set()
                    task_unreadable = set()
                    break
            unreadable |= task_unreadable
            if task is leader:
                compare_threads = live_proc and not read_errors and not ignored_fds
            read_shared_paths = False
            if (start_ticks >= 0 and not read_errors and len(found) == first_path + 1
                    and found[first_path][2] == WORKS_IN):
                with suppress(OSError, ValueError, IndexError):
                    executable = os.readlink(os.path.join(task.path, "exe"))
                    if linux_process_stat(task.path).start_ticks == start_ticks:
                        cwd_only_processes[pid] = CwdOnlyProcess(start_ticks, executable)
            read_errors.discard(ENOENT)
            if not threaded:
                read_errors.discard(MissingProcessData.TASK_LINK)
            missing = {MissingProcessData.DESCRIPTOR, MissingProcessData.TASK_LINK}
            if not read_errors.isdisjoint(missing):
                if not _task_still_exists(task.path):
                    read_errors.difference_update(missing)
            if read_errors:
                # A thread can hold a capability that its leader lacks, so the kernel can hide one thread alone.
                capabilities = caller_capabilities() if owned_only and read_errors == {EACCES} else None
                access = (kernel_hidden_process(task.path, pid, task.status, user, capabilities)
                          if capabilities is not None else UserProcessStatus.UNREADABLE)
                if isinstance(access, KernelHiddenProcess):
                    _ = kernel_hidden.setdefault(pid, access)
                elif access is UserProcessStatus.UNREADABLE:
                    keep_incomplete(pid, task.path, _read_failure(read_errors))
            if stop_after_first_use and len(found) > first_path:
                break
    return ProcessUsesKnown(found, tuple(sorted(unreadable)), tuple(sorted(incomplete)),
                            tuple(kernel_hidden.values()), cwd_only_processes, incomplete_reasons=reasons)


def lsof_paths(prefix: str | tuple[str, ...], *, require_complete: bool = False,
               ignored_self_fds: frozenset[int] = NO_IGNORED_FDS,
               same_user_only: bool = False) -> ProcessUsesKnown | ProcessUsesUnavailable:
    """Process paths from one lsof scan; unavailable when lsof cannot run or prints nothing."""
    try:
        command = tuple(arg for arg in LSOF if arg != "-w") if require_complete else LSOF
        if same_user_only:
            command = (*command, "-u", str(os.geteuid()))
        completed = subprocess.run(command, capture_output=True, text=True, errors="replace",
                                   timeout=LSOF_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return LsofScanFailed(f"cannot run lsof: {error}") if require_complete else ProcessUsesUnavailable()
    # lsof exits 1 when it cannot read some process; the lines it printed still hold.
    if require_complete:
        if completed.returncode:
            return LsofScanFailed(f"lsof exited {completed.returncode}")
        if completed.stderr:
            return LsofScanFailed(f"lsof reported a warning: {completed.stderr}")
        if not completed.stdout.endswith("\n"):
            return LsofScanFailed("lsof output is incomplete")
    elif completed.returncode not in (0, 1):
        return ProcessUsesUnavailable()
    if not completed.stdout:
        return ProcessUsesUnavailable()
    paths = parse_lsof(completed.stdout, prefix, ignored_self_fds=ignored_self_fds)
    commands = {int(match[1]): match[2] for match in re.finditer(r"^p([0-9]+)\nc([^\n]+)$",
                                                                 completed.stdout, re.MULTILINE)}
    return ProcessUsesKnown(paths, commands=commands)


def removal_process_paths(prefix: str, *, ignored_self_fds: frozenset[int] = NO_IGNORED_FDS,
                          read_runner_uses: Callable[[str, int], None] | None = None,
                          ) -> ProcessUsesKnown | ProcessUsesUnavailable:
    """Read process paths for build folder removal.

    Build folders belong to this user, so the Linux scan reads this user's processes only.
    The proc table hides the paths of system processes, so a scan of all users is never complete.
    """
    if sys.platform == "darwin":
        return lsof_paths(prefix, require_complete=True, ignored_self_fds=ignored_self_fds)
    return process_paths(PROC_DIR, prefix, user_processes_only=True, ignored_self_fds=ignored_self_fds,
                         classify_fd_access=False, read_runner_uses=read_runner_uses)


def process_uses_with_lsof(proc: str, prefix: str | tuple[str, ...]) -> ProcessUsesKnown | ProcessUsesUnavailable:
    """Read this user's processes. Use lsof only when the proc table is absent.

    The proc table hides the paths of system processes, so a scan of all users is never complete.
    A process that ends during the scan can refuse a read, so an incomplete scan repeats once.
    """
    uses = process_paths(proc, prefix, user_processes_only=True)
    if isinstance(uses, ProcessUsesKnown) and process_scan_failure(uses):
        uses = process_paths(proc, prefix, user_processes_only=True)
    if type(uses) is ProcessUsesUnavailable:
        return lsof_paths(prefix, require_complete=True)
    return uses


def process_scan_failure(uses: ProcessUsesKnown | ProcessUsesUnavailable) -> str:
    """Explain why the process scan cannot show which processes use a folder.

    A process with more capabilities than the caller does not count, as in worktree migration.
    Desktop services such as systemd and kwin are always such processes.
    """
    if isinstance(uses, LsofScanFailed):
        return uses.reason
    if isinstance(uses, ProcessUsesUnavailable):
        return PROCESS_SCAN_INCOMPLETE if isinstance(uses, ProcessUsesIncomplete) else NO_PROC
    hidden = {process.pid for process in uses.kernel_hidden}
    if uses.unreadable_process_pids or not hidden.issuperset(uses.unreadable_cwd_pids):
        return f"{PROCESS_SCAN_INCOMPLETE}: {_first_scan_failure(uses, hidden)}"
    return ""


def _first_scan_failure(uses: ProcessUsesKnown, hidden: Collection[int]) -> str:
    """Name the first process that the scan could not read, and the failed read."""
    pid = (*uses.unreadable_process_pids, *(pid for pid in uses.unreadable_cwd_pids if pid not in hidden))[0]
    return uses.incomplete_reasons.get(pid, f"pid {pid}: its working directory cannot be read")


def parse_lsof(text: str, prefix: str | tuple[str, ...], *,
               ignored_self_fds: frozenset[int] = NO_IGNORED_FDS) -> list[tuple[str, int, str]]:
    """Read each process path and its access from `lsof -F pfan` output."""
    found: list[tuple[str, int, str]] = []
    pid = 0
    how = ""
    for line in text.splitlines():
        field, value = line[:1], line[1:]
        if field == "p" and value.isdigit():
            pid = int(value)
        elif field == "f":
            how = WORKS_IN if value == LSOF_CWD else MAPS_FILE if value in LSOF_MAPPED else HOLDS_FILE
            if pid == os.getpid() and value.isdecimal() and int(value) in ignored_self_fds:
                how = ""
        elif field == "a" and value in ("w", "u") and how == HOLDS_FILE:
            how = WRITES_FILE
        elif field == "n" and pid and how and value.startswith(prefix):
            found.append((value, pid, how))
    return found


def entry_uses(paths: Sequence[tuple[str, int, str]], roots: Sequence[str]) -> dict[str, str]:
    """For each entry a process uses, under any root, how the first such process uses it."""
    uses: dict[str, str] = {}
    for path, pid, how in paths:
        if how == WRITES_FILE:
            how = HOLDS_FILE
        for root in roots:
            if path.startswith(root + os.sep):
                name = path[len(root) + 1:].split(os.sep, 1)[0]
                _ = uses.setdefault(os.path.join(root, name), f"pid {pid} {how}")
    return uses


def no_inspection(_entry: os.DirEntry[str], _info: os.stat_result) -> str:
    return ""


def last_change(path: str, limit: Limit, *, staged: bool = False,
                inspect: Callable[[os.DirEntry[str], os.stat_result], str] = no_inspection) -> tuple[float, int] | str:
    """The newest change inside path and its disk blocks, or why it stays: limit.recent when
    something changed at or after limit.since, UNREADABLE when a part of it could not be read. A
    folder's own times count only when it holds nothing. Symbolic links are never followed."""
    since, recent = limit.since, limit.recent
    try:
        top = os.lstat(path)
    except OSError:
        return UNREADABLE
    folder = stat.S_ISDIR(top.st_mode)
    # The rename changes the ctime of the staged folder.
    own = top.st_mtime if staged or (folder and not limit.folder_ctime) else max(top.st_mtime, top.st_ctime)
    if not folder:
        return recent if own >= since else (own, top.st_blocks * 512)
    newest = 0.0
    total = 0
    seen: set[tuple[int, int]] = set()
    frontier = [path]
    while frontier:
        try:
            with os.scandir(frontier.pop()) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    folder = stat.S_ISDIR(info.st_mode)
                    newest = max(newest, info.st_mtime, info.st_ctime if limit.folder_ctime or not folder else 0.0)
                    if newest >= since:
                        return recent
                    if inspect is not no_inspection and (reason := inspect(entry, info)):
                        return reason
                    if folder:
                        frontier.append(entry.path)
                    elif info.st_nlink <= 1:
                        total += info.st_blocks * 512
                    elif (info.st_dev, info.st_ino) not in seen:
                        # Only hard links need an identity retained across the scan.
                        seen.add((info.st_dev, info.st_ino))
                        total += info.st_blocks * 512
        except OSError:
            return UNREADABLE
    if not newest:
        return recent if own >= since else (own, 0)
    return newest, total


class RunKeepReason(Enum):
    OPEN_RUN = "a staff run pointer"
    UNENDED_WORKER = "a worker has not ended"
    SESSION_WORKTREE = "a live or paused session uses its worktree"
    UNREADABLE_RECORD = "a run ownership record cannot be read"
    DIRECTOR = DIRECTOR_RUNS


class MissingRecord(Enum):
    ABSENT = "record absent"


def record_object(path: Path) -> dict[str, object] | MissingRecord:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if path.is_symlink():
            raise ValueError(f"{path}: broken record link") from None
        return MissingRecord.ABSENT
    raw = cast(object, json.loads(text))
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected an object")
    return cast(dict[str, object], raw)


def record_entries(directory: Path) -> list[Path]:
    try:
        return list(directory.iterdir())
    except FileNotFoundError:
        if directory.is_symlink():
            raise ValueError(f"{directory}: broken record link") from None
        return []


@dataclass(frozen=True)
class SessionRunUse:
    worktrees: frozenset[str]


def session_run_use(live: frozenset[str]) -> SessionRunUse:
    """Read live registry working directories without consulting stale shutdown state."""
    registry = sessions.read_registry()
    if registry.unreadable:
        raise ValueError("session registry unreadable")
    worktrees: set[str] = set()
    for item in registry.entries:
        cwd = cast(object, item.details.get("cwd", ""))
        if not isinstance(cwd, str) or (cwd and not os.path.isabs(cwd)):
            raise ValueError("session cwd unreadable")
        if item.record["sessionId"] in live and cwd:
            worktrees.add(os.path.realpath(cwd))
    return SessionRunUse(frozenset(worktrees))


@dataclass(frozen=True)
class PaneRunUse:
    record: staff.StaffSnapshot
    parents: frozenset[staff.StaffId]
    active: frozenset[staff.StaffId]
    threads: dict[staff.StaffId, frozenset[str]]
    ended: frozenset[staff.StaffId] = frozenset()


@dataclass(frozen=True)
class PaneRunsUnreadable:
    reason: str


class ReadPaneRuns(Enum):
    CURRENT = "read the current pane workers"


def read_pane_runs() -> PaneRunUse | PaneRunsUnreadable:
    from scripts.production import staff

    try:
        return pane_run_use()
    except (staff.StaffUnreadable, OSError, ValueError) as error:
        return PaneRunsUnreadable(str(error))


def pane_run_use() -> PaneRunUse:
    from scripts.production import staff, session_staff

    record = staff.snapshot()
    parents = session_staff.pane_parents(record)
    active: set[staff.StaffId] = set()
    ended: set[staff.StaffId] = set()
    threads: dict[staff.StaffId, frozenset[str]] = {}
    if parents:
        from scripts.herdr import worker_panes

        for parent, observed in worker_panes.observe_parents(parents, record).items():
            identities: set[str] = set()
            if observed and all(isinstance(worker, (worker_panes.StoppedWorker, worker_panes.ClosedWorker)) for worker in observed):
                ended.add(parent)
            for worker in observed:
                if isinstance(worker, (worker_panes.OpenWorker, worker_panes.ProcessUnknownWorker, worker_panes.UncertainWorker)):
                    active.add(parent)
                    identities.add(worker.row.current_session)
                if isinstance(worker, (worker_panes.ProcessUnknownWorker, worker_panes.UncertainWorker)):
                    state = "unknown" if isinstance(worker, worker_panes.ProcessUnknownWorker) else "incomplete"
                    report_fault(f"{worker.row.name}: {state}: {worker.reason}")
            threads[parent] = frozenset(identities)
    return PaneRunUse(record, frozenset(row.id for row in parents), frozenset(active), threads, frozenset(ended))


def run_pane_owner(folder: Path, use: PaneRunUse) -> staff.StaffRow | unit_runs.RunOwnerUnrecorded | unit_runs.RunOwnerRetired:
    from scripts.production import staff

    state = record_object(folder / unit_runs.STATE_FILE)
    owner = unit_runs.recorded_run_owner(state, use.record) if isinstance(state, dict) else unit_runs.RunOwnerUnrecorded("run has no unit staff owner")
    if isinstance(owner, staff.StaffRow):
        location = owner.worktree
        if isinstance(location, (staff.PresentWorktree, staff.RemovedWorktree)) and location.machine != remote.local_machine():
            raise staff.StaffUnreadable(f"{folder}: {owner.name}: pane owner is on {location.machine}")
    return owner


def run_folder_guards(roots: Roots, live: frozenset[str] | None,
                      workers: PaneRunUse) -> tuple[dict[str, RunKeepReason], dict[str, str]]:
    from scripts.production import staff

    folders = [entry.path for root in roots.runs for entry in listing(root)
               if entry.is_dir(follow_symlinks=False)]
    folders.extend(roots.units)
    try:
        if live is None:
            raise ValueError("session registry unreadable")
        use = session_run_use(live)
        opened = {os.path.realpath(row.run.path) for row in workers.record.rows
                  if isinstance(row.run, staff.OpenRun)}
    except (OSError, UnicodeError, ValueError):
        return dict.fromkeys(folders, RunKeepReason.UNREADABLE_RECORD), {}
    retired: dict[str, str] = {}
    kept: dict[str, RunKeepReason] = {}
    for folder in folders:
        try:
            pane_owner = run_pane_owner(Path(folder), workers)
            if isinstance(pane_owner, staff.StaffRow) and pane_owner.id in workers.active:
                kept[folder] = RunKeepReason.UNENDED_WORKER
            # Read even when another reason keeps the folder, so errors are visible.
            state = record_object(Path(folder) / unit_runs.STATE_FILE)
            if not isinstance(state, MissingRecord):
                if state.get(unit_runs.OWNER_FIELD):
                    owner = unit_runs.recorded_run_owner(state, workers.record)
                    if isinstance(owner, unit_runs.RunOwnerRetired):
                        retired[folder] = owner.owner
                    if isinstance(owner, staff.StaffRow) and isinstance(owner.worktree, staff.PresentWorktree):
                        state = {**state, "working_dir": str(owner.worktree.path)}
                working = state.get("working_dir", "")
                if not isinstance(working, str):
                    raise ValueError("run worktree unreadable")
                if (working and os.path.realpath(working) in use.worktrees
                        and kept.get(folder) is not RunKeepReason.UNENDED_WORKER):
                    kept[folder] = RunKeepReason.SESSION_WORKTREE
            if os.path.realpath(folder) in opened:
                kept[folder] = RunKeepReason.OPEN_RUN
            if folder not in kept:
                director = unit_runs.director(Path(folder), record=workers.record)
                if director in live:
                    kept[folder] = RunKeepReason.DIRECTOR
            if not isinstance(state, MissingRecord) and state.get("history_file"):
                history = state["history_file"]
                if not isinstance(history, str):
                    raise ValueError("run history path unreadable")
                with Path(history).open(encoding="utf-8") as handle:
                    event = cast(object, json.loads(handle.readline()))
                if not isinstance(event, dict):
                    raise ValueError("run history unreadable")
        except (staff.StaffUnreadable, OSError, UnicodeError, ValueError) as error:
            report_fault(f"{folder}: {error}")
            kept[folder] = RunKeepReason.UNREADABLE_RECORD
    return kept, retired


@dataclass(frozen=True)
class WorkerUse:
    folders: frozenset[str]
    threads: frozenset[str]
    unreadable_records: tuple[str, ...]


def worker_use(guarded: dict[str, RunKeepReason], use: PaneRunUse) -> WorkerUse:
    """Read working folders and live thread ids only from runs that must stay."""
    from scripts.production import staff

    folders: set[str] = set()
    threads: set[str] = set()
    unreadable: list[str] = []

    for folder in guarded:
        state_path = Path(folder) / unit_runs.STATE_FILE
        try:
            owner = run_pane_owner(Path(folder), use)
            if isinstance(owner, staff.StaffRow):
                threads.update(use.threads.get(owner.id, ()))
        except (staff.StaffUnreadable, OSError, UnicodeError, ValueError) as error:
            report_fault(f"{state_path}: {error}")
            unreadable.append(str(state_path))
        runs_path = Path(folder) / "detached_runs"
        try:
            for path in record_entries(runs_path):
                if path.suffix != ".json":
                    continue
                try:
                    text = path.read_text(encoding="utf-8")
                    if not text:
                        continue
                    record = cast(object, json.loads(text))
                    if not isinstance(record, dict):
                        continue
                    fields = cast(dict[str, object], record)
                    if fields.get("status") != "running":
                        continue
                    cwd = fields.get("cwd", "")
                    if not isinstance(cwd, str) or (cwd and not os.path.isabs(cwd)):
                        raise ValueError("worker working folder unreadable")
                    if cwd:
                        folders.add(os.path.realpath(cwd))
                except (OSError, UnicodeError, ValueError):
                    unreadable.append(str(path))
        except (OSError, UnicodeError, ValueError):
            unreadable.append(str(runs_path))
    return WorkerUse(frozenset(folders), frozenset(threads), tuple(unreadable))


class GitWork(Enum):
    SAVED = "all git work is saved"
    UNSAVED = UNSAVED_WORK
    UNREADABLE = UNREADABLE


def checked_git(repo: Path, *arguments: str, source_objects: tuple[str, ...] = ()) -> str:
    """Read git state without optional locks or a network request."""
    environment = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1"}
    if source_objects:
        # Git accepts quoted paths in the alternate object directory list.
        paths = ['"' + path.replace('\\', '\\\\').replace('"', '\\"') + '"' for path in source_objects]
        if existing := environment.get("GIT_ALTERNATE_OBJECT_DIRECTORIES"):
            paths.append(existing)
        environment["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = os.pathsep.join(paths)
    result = subprocess.run(["git", "--no-replace-objects", "-c", "core.fsmonitor=false", "-C", str(repo), *arguments],
                            capture_output=True, check=False, timeout=GIT_TIMEOUT_SECONDS, env=environment)
    if result.returncode:
        raise ValueError(f"{repo}: git {arguments[0]} failed")
    return os.fsdecode(result.stdout)


def git_refs(repo: Path, *prefixes: str) -> dict[str, str]:
    rows = checked_git(repo, "for-each-ref", "--format=%(refname) %(objectname)", *prefixes)
    refs: dict[str, str] = {}
    for row in rows.split("\n")[:-1]:
        ref, oid = row.split(" ", 1)
        refs[ref] = oid
    return refs


class RemoteHistory(Enum):
    TRACKING_REFS = "use remote tracking refs"


def local_git_source(repo: Path, url: str) -> Path | RemoteHistory:
    """Resolve a file remote or use tracking refs for a network remote."""
    if url.startswith("file://"):
        parsed = urlparse(url)
        if parsed.netloc not in ("", "localhost"):
            return RemoteHistory.TRACKING_REFS
        url = unquote(parsed.path)
    elif ":" in url and not os.path.isabs(url):
        return RemoteHistory.TRACKING_REFS
    return repo / url


def main_tip(refs: dict[str, str], prefix: str) -> str:
    """Give the main tip, or the master tip when main is absent."""
    return refs.get(prefix + "main", refs.get(prefix + "master", ""))


def repo_git_work(repo: Path, removal_folder: Path) -> GitWork:
    """Check for a clean work tree, no stash, and all own commits on a remote main branch."""
    head_path = git_files.at(repo).git_dir / "HEAD"
    try:
        fd = os.open(head_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return GitWork.UNREADABLE
    with os.fdopen(fd, encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return GitWork.UNREADABLE
        head = stream.read().strip()
    if checked_git(repo, "rev-parse", "--show-prefix").strip():
        return GitWork.UNREADABLE
    if checked_git(repo, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none").strip():
        return GitWork.UNSAVED
    # Git status can omit changes to paths with these index flags.
    indexed = checked_git(repo, "ls-files", "-v", "-z")
    if any(entry and (entry[0].islower() or entry.startswith("S ")) for entry in indexed.split("\0")):
        return GitWork.UNSAVED
    refs = git_refs(repo)
    if "refs/stash" in refs:
        return GitWork.UNSAVED
    # Git cannot list an unborn HEAD. An empty branch has no commit to check.
    unborn = head.startswith("ref: refs/heads/") and head.removeprefix("ref: ") not in refs
    tips = [] if unborn else ["HEAD"]
    tips.extend(ref for ref in refs if ref.startswith("refs/heads/"))
    own_tags = {ref: oid for ref, oid in refs.items() if ref.startswith("refs/tags/")}
    source_objects: list[str] = []
    main: list[str] = []
    for remote in checked_git(repo, "remote").split("\n")[:-1]:
        url = checked_git(repo, "remote", "get-url", remote).rstrip("\n")
        storage = scratch.remote_storage(removal_folder, repo, remote, url, time.monotonic() + GIT_TIMEOUT_SECONDS)
        if isinstance(storage, scratch.RemoteInsideRemovalTree):
            continue
        if isinstance(storage, scratch.RemoteStorageUnproven):
            return GitWork.UNREADABLE
        source = local_git_source(repo, url)
        if isinstance(source, RemoteHistory):
            if tip := main_tip(refs, f"refs/remotes/{remote}/"):
                main.append(tip)
            continue
        try:
            _ = source.lstat()
        except FileNotFoundError:
            try:
                source = worktree_records.main_checkout_for_word(build_folders.repo_word(repo))
            except (worktree_records.Refused, RuntimeError):
                return GitWork.UNREADABLE
            clone = repo.resolve()
            if source.is_relative_to(clone) or clone.is_relative_to(source):
                return GitWork.UNREADABLE
            storage = scratch.remote_storage(removal_folder, repo, remote, str(source.absolute()),
                                             time.monotonic() + GIT_TIMEOUT_SECONDS)
            if isinstance(storage, scratch.RemoteInsideRemovalTree):
                continue
        if storage is not scratch.RemoteStorage.INDEPENDENT:
            return GitWork.UNREADABLE
        source = source.resolve(strict=True)
        if checked_git(source, "rev-parse", "--show-prefix").strip():
            return GitWork.UNREADABLE
        source_refs = git_refs(source, "refs/heads/main", "refs/heads/master", "refs/tags/")
        if tip := main_tip(source_refs, "refs/heads/"):
            main.append(tip)
            # The source can have commits that the clone has not fetched.
            source_objects.append(checked_git(source, "rev-parse", "--path-format=absolute", "--git-path",
                                              "objects").rstrip("\n"))
        for ref, oid in source_refs.items():
            if ref in own_tags and own_tags[ref] == oid:
                del own_tags[ref]
    tips.extend(own_tags)
    if not tips:
        return GitWork.SAVED
    remaining = checked_git(repo, "rev-list", "-n1", *tips, "--not", *main, source_objects=tuple(source_objects))
    return GitWork.UNSAVED if remaining.strip() else GitWork.SAVED


def git_folders(path: Path) -> Iterator[Path]:
    """Find Git folders at every level, including inside other worktrees."""
    if not stat.S_ISDIR(path.lstat().st_mode):
        return
    pending = [path]
    while pending:
        folder = pending.pop()
        with scratch.open_repository_folder(folder) as directory:
            try:
                marker = os.lstat(".git", dir_fd=directory)
            except FileNotFoundError:
                marker = None
            else:
                yield folder
            children: list[Path] = []
            with os.scandir(directory) as entries:
                for entry in entries:
                    if marker is not None and entry.name.lower() == ".git" and entry.inode() == marker.st_ino:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        children.append(folder / entry.name)
        pending.extend(reversed(children))


def git_checks(path: Path, verified_repos: tuple[Path, ...] = ()) -> Iterator[tuple[Path, GitWork]]:
    """Report each worktree so a caller can protect a specific removal path."""
    try:
        for repo in git_folders(path):
            if stat.S_ISLNK((repo / ".git").lstat().st_mode):
                yield repo, GitWork.UNREADABLE
            elif repo not in verified_repos:
                yield repo, repo_git_work(repo, path)
    except (OSError, UnicodeError, ValueError, subprocess.TimeoutExpired):
        yield path, GitWork.UNREADABLE


def git_work(path: Path, *, verified_repos: tuple[Path, ...] = ()) -> GitWork:
    """Check that each worktree has its work on a main branch."""
    for _, result in git_checks(path, verified_repos):
        if result is not GitWork.SAVED:
            return result
    return GitWork.SAVED


def when(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, user_zone()).strftime("%Y-%m-%d %H:%M")


def owner_reason(entry: os.DirEntry[str], root: str, roots: Roots, live: frozenset[str] | None,
                 *,
    record: staff.StaffSnapshot | PaneRunsUnreadable,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> str | None:
    """Why an entry stays whatever its age: it is a root, or a running session
    owns it by the entry's own record."""
    if entry.path in roots.all():
        return ROOT
    if root in roots.scratch:
        task = scratch.task_of(Path(entry.path), scratch_settings=scratch_settings,
                               intent=scratch.RemovalIntentAccess.READ_ONLY)
        if isinstance(task, copy_record.UnreadableRecord):
            return task.reason
        return ROW_WAITS if isinstance(task, copy_record.Registered) and task.task.startswith("row:") else None
    if root in roots.projects or root in roots.sessions:
        if live is None:
            return NO_SESSIONS
        return SESSION_RUNS if entry.name in live else None
    if root in roots.runs and entry.is_dir(follow_symlinks=False):
        if isinstance(record, PaneRunsUnreadable):
            return UNREADABLE
        director = unit_runs.director(Path(entry.path), record=record)
        if director and live is None:
            return NO_SESSIONS
        return DIRECTOR_RUNS if live is not None and director in live else None
    return None


def session_folders(roots: Roots, live: frozenset[str] | None) -> tuple[str, ...]:
    """Return the folders inside each running session folder."""
    if live is None:
        return ()
    return tuple(inner.path for project in roots.projects for session in listing(project)
                 if session.name in live and session.is_dir(follow_symlinks=False)
                 for inner in listing(session.path) if inner.is_dir(follow_symlinks=False))


def temp_parents(roots: Roots, live: frozenset[str] | None) -> tuple[str, ...]:
    """Each running session's temp root and each run folder's temp folder: the parent stays, and
    every entry in it is judged with the 4 h rule. Sessions run for weeks, so these entries are what
    goes; the parent goes only once its session or director stops."""
    sessions = () if live is None else tuple(
        entry.path for root in roots.sessions for entry in listing(root)
        if entry.name in live and entry.is_dir(follow_symlinks=False))
    runs = tuple(temp for root in roots.runs for entry in listing(root)
                 if entry.is_dir(follow_symlinks=False) and os.path.isdir(temp := os.path.join(entry.path, RUN_TEMP_NAME))
                 and not os.path.islink(temp))
    units = tuple(temp for unit in roots.units
                  if os.path.isdir(temp := os.path.join(unit, RUN_TEMP_NAME)) and not os.path.islink(temp))
    return sessions + runs + units


@dataclass(frozen=True)
class KeptEntry:
    path: str
    reason: str
    use: str = ""


@dataclass(frozen=True)
class RemovableEntry:
    path: str
    root: str
    newest: float
    size: int
    reason: str = IDLE_AND_UNUSED
    maker: removal_guard.ManualReviewEvidence = removal_guard.UnknownMaker.NO_EVIDENCE


class ClosedPhaseEntry(RemovableEntry):
    """The phase is closed under a director or session worktree guard."""


ENDED_SCRATCH_REASON = "ended session scratch folder"
ENDED_SCRATCH_RULE = removal_proof.RemovalProof(
    "scratch", "scratch-removal-proof.json", frozenset({ENDED_SCRATCH_REASON}))
RETIRED_RUN_REASON = "retired unit run"
RETIRED_RUN_RULE = removal_proof.RemovalProof(
    "retired-unit-run", "retired-unit-run-removal-proof.json", frozenset({RETIRED_RUN_REASON}))
ENDED_WORK_REASON = "ended work folder"
ENDED_WORK_RULE = removal_proof.RemovalProof(
    "ended-work-folder", "ended-work-folder-removal-proof.json", frozenset({ENDED_WORK_REASON}))


@dataclass(frozen=True, kw_only=True)
class RunData(RemovableEntry):
    identity: os.stat_result


@dataclass(frozen=True, kw_only=True)
class EndedAstraReview(RunData):
    """An idle Astra review that no reader needs."""
    keys: frozenset[str]


@dataclass(frozen=True, kw_only=True)
class EndedScratch(RunData):
    """The scratch folder of an ended session. It holds only folders."""
    session: str


@dataclass(frozen=True, kw_only=True)
class RetiredRun(RunData):
    owner: str


@dataclass(frozen=True, kw_only=True)
class EndedWorkFolder(RunData):
    """The whole folder of ended work."""
    work: ended_work.WorkFolder


def retired_run(path: Path, owner: str, now: float, paths: ProcessUsesKnown) -> KeptEntry | RunData:
    try:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or path.resolve(strict=True) != path or (path / unit_runs.STATE_FILE).is_symlink():
            return KeptEntry(str(path), UNREADABLE)
        state = recorder_state.read_state(path / unit_runs.STATE_FILE)
        if state.get(unit_runs.OWNER_FIELD) != owner:
            return KeptEntry(str(path), "the retired run owner changed")
        if recorder_state.open_phases(state):
            return KeptEntry(str(path), PHASE_OPEN)
        if state.get(recorder_state.OPEN_PHASES_KEY, []) != []:
            return KeptEntry(str(path), UNREADABLE)
    except (OSError, ValueError, recorder_state.OldRecorderState):
        return KeptEntry(str(path), UNREADABLE)
    idle = idle_run_data(path, now, paths)
    if isinstance(idle, KeptEntry):
        return idle
    return RetiredRun(str(path), str(path.parent), idle.newest, idle.size, RETIRED_RUN_REASON, identity=info, owner=owner)


def keep_marker(folder: Path, label: str) -> str:
    """Why a KEEP file keeps the folder, or an empty string. An unreadable marker raises."""
    try:
        if not stat.S_ISREG((folder / "KEEP").lstat().st_mode):
            raise ValueError(f"{folder}: KEEP is not a regular file")
        descriptor = os.open(folder / "KEEP", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return ""
    with os.fdopen(descriptor, "rb") as marker:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"{folder}: KEEP is not a regular file")
        reason = removal_guard.single_line(marker.read(4096).decode(errors="replace"))
    return f"{label}: {reason}" if reason else label


def work_keep_marker(folder: Path) -> str:
    """Why a KEEP file keeps a whole work folder, or an empty string. An unreadable marker raises."""
    return keep_marker(folder, "KEEP") or keep_marker(folder / "bulk", "bulk/KEEP")


@dataclass(frozen=True)
class IdleData:
    newest: float
    size: int


def idle_run_data(path: Path, now: float, paths: ProcessUsesKnown) -> KeptEntry | IdleData:
    """Check process use, recent changes and unsaved Git work."""
    name = str(path)
    if use := entry_uses(paths.paths, (str(path.parent),)).get(name):
        return KeptEntry(name, IN_USE, use)
    change = last_change(name, Limit(now - IDLE_SECONDS, RECENT))
    if isinstance(change, str):
        return KeptEntry(name, change)
    work = git_work(path)
    if work is not GitWork.SAVED:
        return KeptEntry(name, work.value)
    return IdleData(*change)


@dataclass(frozen=True)
class RunUse:
    """What keeps run folders, and the workers that use folders."""

    guarded: dict[str, RunKeepReason]
    retired: dict[str, str]
    workers: WorkerUse


def read_run_use(roots: Roots, live: frozenset[str] | None, panes: PaneRunUse | PaneRunsUnreadable) -> RunUse:
    from scripts.production import staff

    if isinstance(panes, PaneRunsUnreadable):
        raise staff.StaffUnreadable(panes.reason)
    guarded, retired = run_folder_guards(roots, live, panes)
    return RunUse(guarded, retired, worker_use(guarded, panes))


def work_folders(roots: Roots) -> Iterator[ended_work.WorkFolder]:
    """Each work folder with a record, in a run folder or beside a unit folder."""
    for root in roots.runs:
        for entry in listing(root):
            if entry.is_dir(follow_symlinks=False):
                yield from ended_work.run_work_folders(Path(entry.path))
    for unit in roots.units:
        yield from ended_work.unit_work_folders(Path(unit))


def work_use(work: ended_work.WorkFolder, use: RunUse) -> str:
    """Why an open phase, a worker, a running command or a file claim keeps a work folder."""
    guard = use.guarded.get(str(work.run))
    if guard in (RunKeepReason.UNENDED_WORKER, RunKeepReason.UNREADABLE_RECORD):
        return guard.value
    if any(Path(folder).is_relative_to(work.path) for folder in use.workers.folders):
        return WORKER_USES
    if use.workers.unreadable_records:
        return UNREADABLE
    record = work_record.read(work.path)
    if not isinstance(record, work_record.WorkRecord):
        return UNREADABLE
    phase = phase_paths.phase_directory_name(record.id)
    if phase in map(phase_paths.phase_directory_name, recorder_state.read_open_phase_ids(work.run)):
        return PHASE_OPEN
    return HOLDS_CLAIM if phase_reservation.holds_claim(work.path) else ""


def ended_work_folder(work: ended_work.WorkFolder, items: dict[str, ended_work.WorkEnd], kept_for: int, use: RunUse,
                      now: float, paths: ProcessUsesKnown) -> KeptEntry | RunData:
    """Judge the whole folder of one piece of work. The timed sweep, the command by hand and the removal use this rule."""
    path, name = work.path, str(work.path)
    if reason := ended_work.keep_reason(path, items, now, kept_for):
        return KeptEntry(name, reason.value)
    try:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or path.resolve(strict=True) != path:
            return KeptEntry(name, "the work folder is not a real directory")
        if kept := work_use(work, use) or work_keep_marker(path):
            return KeptEntry(name, kept)
        if any(isinstance(ended_work_folder(inner, items, kept_for, use, now, paths), KeptEntry)
               for inner in ended_work.inner_work_folders(work)):
            return KeptEntry(name, HOLDS_WORK)
    except (OSError, ValueError, recorder_state.OldRecorderState):
        return KeptEntry(name, UNREADABLE)
    idle = idle_run_data(path, now, paths)
    if isinstance(idle, KeptEntry):
        return idle
    return EndedWorkFolder(name, str(path.parent), idle.newest, idle.size, ENDED_WORK_REASON, identity=info, work=work)


def judge_work(works: Sequence[ended_work.WorkFolder], use: RunUse, now: float,
               paths: ProcessUsesKnown) -> Iterator[KeptEntry | RunData]:
    """Judge each work folder. A retired run goes as one folder, so its work folders get no row."""
    records = (work_record.read(folder.path) for work in works for folder in (work, *ended_work.inner_work_folders(work)))
    items = ended_work.item_ends(record.item for record in records
                                 if isinstance(record, work_record.WorkRecord) and record.item)
    kept_for = ended_work.keep_seconds()
    faults = {reason.value for reason in ended_work.FAULTS}
    for work in works:
        if str(work.run) in use.retired and work.path.is_relative_to(work.run):
            continue
        entry = ended_work_folder(work, items, kept_for, use, now, paths)
        if isinstance(entry, KeptEntry) and entry.reason in faults:
            report_fault(f"{entry.path}: {entry.reason}")
        yield entry


# finished_output uses the process and Git checks in this module.
class ScratchRemovalLog(Protocol):
    def record_sweep_removal(self, target: str, cause: Literal["ended session scratch"], bytes_freed: int,
                             extent: Literal["whole"], at: float) -> bool: ...


def scratch_staff_guard(session: str, record: staff.StaffSnapshot) -> str:
    """Why the staff record keeps the folder, or an empty string. A member keeps its staff id in a new conversation."""
    from scripts.production import staff

    if record.completeness is not staff.StaffCompleteness.COMPLETE:
        return "incomplete staff record"
    if any(row.current_session == session for row in record.all_rows):
        return "a staff row names this session"
    if any(row.id == session for row in record.all_rows):
        return "a staff row has this id"
    return ""


def ended_scratch(path: Path, newest: float, size: int, panes: PaneRunUse | PaneRunsUnreadable,
                  workers: WorkerUse, references: Callable[[], scratch_references.References]) -> KeptEntry | EndedScratch:
    """Check an idle session folder after the shared ownership and process checks."""
    if isinstance(panes, PaneRunsUnreadable) or workers.unreadable_records:
        return KeptEntry(str(path), UNREADABLE)
    if reason := scratch_staff_guard(path.name, panes.record):
        return KeptEntry(str(path), reason)
    try:
        identity = path.lstat()
        if not stat.S_ISDIR(identity.st_mode) or path.resolve(strict=True) != path:
            return KeptEntry(str(path), UNREADABLE)
    except OSError:
        return KeptEntry(str(path), UNREADABLE)
    if not holds_no_file(str(path)):
        return KeptEntry(str(path), NOT_EMPTY)
    if reason := references().keep_reason(path.name):
        return KeptEntry(str(path), reason)
    return EndedScratch(str(path), str(path.parent), newest, size, ENDED_SCRATCH_REASON,
                        identity=identity, session=path.name)


def read_references() -> scratch_references.References:
    """Find each session or Astra folder that a reference source names."""
    from scripts.lint import scratch_references

    found = scratch_references.read()
    if found.fault:
        report_fault(f"{found.fault}; keeping the folders of ended sessions and Astra reviews")
    return found


def astra_review(path: Path, since: float, uses: dict[str, str], panes: PaneRunUse | PaneRunsUnreadable,
                 workers: WorkerUse, saved: Callable[[], astra_sweep.ReviewPointers],
                 references: Callable[[], scratch_references.References]) -> KeptEntry | EndedAstraReview:
    name = str(path)
    if isinstance(panes, PaneRunsUnreadable) or workers.unreadable_records:
        return KeptEntry(name, UNREADABLE)
    if name in uses:
        return KeptEntry(name, IN_USE, uses[name])
    if any(Path(folder).is_relative_to(path) for folder in workers.folders):
        return KeptEntry(name, WORKER_USES)

    def inspect(entry: os.DirEntry[str], info: os.stat_result) -> str:
        if reason := astra_sweep.inspect(entry, info):
            return reason
        if entry.name == ".git":
            work = repo_git_work(Path(entry.path).parent, path)
            if work is not GitWork.SAVED:
                return work.value
        return ""

    try:
        identity = path.lstat()
        if reason := astra_sweep.folder_reason(path, identity):
            return KeptEntry(name, reason)
        own = max(identity.st_ctime, identity.st_mtime)
        if own >= since:
            return KeptEntry(name, RECENT_WIDE)
        change = last_change(name, Limit(since, RECENT_WIDE), inspect=inspect)
        if isinstance(change, str):
            return KeptEntry(name, change)
        pointers = saved()
        keys = astra_sweep.review_keys(path, pointers)
        if reason := astra_sweep.keep_reason(path, panes.record, pointers, keys) or references().keep_reason(path.name):
            return KeptEntry(name, reason)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, OverflowError, subprocess.TimeoutExpired) as error:
        return KeptEntry(name, UNREADABLE, removal_guard.single_line(error))
    newest, size = change
    return EndedAstraReview(name, str(path.parent), max(own, newest), size, astra_sweep.REASON, identity=identity, keys=keys)


class SweepScope(Enum):
    ALL = "all entries"


def judge_entries(roots: Roots, now: float, proc: str, *,
    scope: SweepScope | EndedScratch | EndedAstraReview = SweepScope.ALL,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    pane_use: PaneRunUse | PaneRunsUnreadable | ReadPaneRuns = ReadPaneRuns.CURRENT,
    inspection: scratch.RemoteInspection = scratch.RemoteInspection.LOCAL_ONLY,
    unreadable_copies: Callable[[Path, OSError], None] = report_unreadable_copy_folder,
) -> Iterator[KeptEntry | RemovableEntry]:
    """Apply the ownership, use and idle checks shared by timed and hand cleanup."""
    from scripts.production import staff

    if isinstance(scratch_settings, UseConfiguredValue):
        scratch_settings = conf.read("scratch")
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    if not roots.all():
        return
    # The scan keeps only paths under the roots' common folder (/tmp), which entry_uses then sorts.
    prefix = os.path.join(os.path.commonpath((*roots.all(), *(os.path.dirname(unit) for unit in roots.units))), "")
    astra = unit_runs.ASTRA_RUN_ROOT.parent.resolve() / unit_runs.ASTRA_RUN_ROOT.name
    paths = process_uses_with_lsof(proc, prefix)
    if failure := process_scan_failure(paths):
        for root in roots.all():
            for entry in roots.entries(root, unreadable_copies=unreadable_copies):
                if entry.path == str(astra) and entry.is_dir(follow_symlinks=False):
                    for review in listing(entry.path):
                        yield KeptEntry(review.path, failure)
                else:
                    yield KeptEntry(entry.path, failure)
        return
    assert isinstance(paths, ProcessUsesKnown)
    live = running_session_ids()
    inner = session_folders(roots, live)
    session_min_bytes = lint_settings.whole("tmp_sweep.session_entry_min_mib") << 20 if inner else 0
    try:
        pane_use = read_pane_runs() if isinstance(pane_use, ReadPaneRuns) else pane_use
        use = read_run_use(roots, live, pane_use)
    except (staff.StaffUnreadable, OSError, UnicodeError, ValueError) as error:
        report_fault(str(error))
        pane_use = PaneRunsUnreadable(str(error))
        folders = [entry.path for root in roots.runs for entry in listing(root)]
        use = RunUse(dict.fromkeys((*folders, *roots.units), RunKeepReason.UNREADABLE_RECORD), {},
                     WorkerUse(frozenset(), frozenset(), (str(staff.record_path()),)))
    guarded, retired, workers = use.guarded, use.retired, use.workers
    for path in workers.unreadable_records:
        report_fault(f"{path}: {UNREADABLE}; keeping scratch and top-level /tmp/claude entries")
    # The work record decides for the whole folder, so no other rule judges a folder that has one.
    recorded: set[str] = set()
    candidates = () if isinstance(scope, RunData) else tuple(work_folders(roots))
    for entry in judge_work(candidates, use, now, paths):
        recorded.add(entry.path)
        yield entry
    temp_live = None if live is None else live | workers.threads
    phase_parents: dict[str, list[str]] = {}
    unreadable_phases: set[str] = set()
    if live is not None:
        for folder, guard in guarded.items():
            if folder in retired or guard not in (RunKeepReason.SESSION_WORKTREE, RunKeepReason.DIRECTOR):
                continue
            phases = Path(folder) / phase_reservation.PHASES_DIR
            if not phases.is_dir() or phases.is_symlink():
                continue
            try:
                phase_parents[str(phases)] = [phase_reservation.phase_directory_name(phase)
                                             for phase in recorder_state.read_open_phase_ids(Path(folder))]
            except (OSError, ValueError):
                phase_parents[str(phases)] = []
                unreadable_phases.add(str(phases))
    temps = tuple(root for root in temp_parents(roots, temp_live) if os.path.dirname(root) not in retired)
    judged = roots.all() + inner + temps + tuple(phase_parents)
    pairs = tuple(str(pair) for root in roots.copies
                  for pair in scratch.legacy_copy_pairs(Path(root), unreadable=unreadable_copies))
    use_roots = (str(astra),) if isinstance(scope, EndedAstraReview) else judged + pairs + (str(astra),)
    uses = entry_uses(paths.paths, use_roots)
    # A temporary folder holds the Claude scratch tree whose project folders are roots.
    scratch_trees = frozenset(map(os.path.dirname, roots.projects))
    # Only the first candidate starts the read. The check before each removal reads the changed files again.
    references = cache(read_references)

    @cache
    def saved() -> astra_sweep.ReviewPointers:
        assert isinstance(pane_use, PaneRunUse)
        return astra_sweep.saved_reviews(pane_use.record, record_entries)

    if isinstance(scope, EndedAstraReview):
        if Path(scope.path).parent == astra and str(astra.parent) in roots.plain:
            yield astra_review(Path(scope.path), now - wide_idle_seconds(lint_settings=lint_settings), uses,
                               pane_use, workers, saved, references)
        return
    for root in judged:
        if isinstance(scope, EndedScratch) and root != scope.root:
            continue
        for entry in roots.entries(root, unreadable_copies=unreadable_copies):
            if isinstance(scope, EndedScratch) and entry.path != scope.path:
                continue
            if entry.path == str(astra):
                if not entry.is_dir(follow_symlinks=False) or root not in roots.plain:
                    yield KeptEntry(entry.path, ROOT)
                    continue
                since = now - wide_idle_seconds(lint_settings=lint_settings)
                for review in listing(entry.path, unreadable=unreadable_copies):
                    yield astra_review(Path(review.path), since, uses, pane_use, workers, saved, references)
                continue
            if entry.path in recorded:
                continue
            if scratch.LIST_COPY_NAME.fullmatch(entry.name):
                yield KeptEntry(entry.path, LIST_COPY)
                continue
            reason = owner_reason(entry, root, roots, temp_live,
                                  record=pane_use.record if isinstance(pane_use, PaneRunUse) else pane_use,
                                  scratch_settings=scratch_settings)
            if entry.path in scratch_trees:
                reason = ROOT
            landed_remote_check = False
            task_in_temp = root in temps and os.path.lexists(os.path.join(entry.path, copy_record.RECORD))
            if (root in roots.copies or task_in_temp) and reason is None:
                state = scratch.lifetime(Path(entry.path), now, scratch_settings=scratch_settings,
                                         intent=scratch.RemovalIntentAccess.READ_ONLY)
                landed_remote_check = isinstance(state, scratch.LandedRemoteCheckNeeded) and inspection is scratch.RemoteInspection.ADVERTISE
                if isinstance(state, scratch.Live) and not landed_remote_check:
                    reason = state.why
                elif isinstance(state, scratch.Unknown):
                    reason = state.reason
            if root in unreadable_phases:
                reason = UNREADABLE
            elif entry.name in phase_parents.get(root, []):
                reason = PHASE_OPEN
            # Eligible run entries still use the shared age, process and git checks.
            if reason != ROOT:
                # Resolve only the parents: a link inside a protected run is judged where it lies.
                path = os.path.join(os.path.realpath(os.path.dirname(entry.path)), entry.name)
                for folder, guard in guarded.items():
                    if (live is not None and (
                            root == os.path.join(folder, RUN_TEMP_NAME) and guard is not RunKeepReason.UNREADABLE_RECORD
                            or root == os.path.join(folder, phase_reservation.PHASES_DIR) and root in phase_parents)):
                        continue
                    if path == folder or path.startswith(folder + os.sep) or folder.startswith(path + os.sep):
                        reason = NO_SESSIONS if live is None else guard.value
                        break
                if any(path == folder or folder.startswith(path + os.sep) for folder in workers.folders):
                    reason = WORKER_USES
                elif workers.unreadable_records and root in roots.scratch + roots.plain and reason is None:
                    reason = UNREADABLE
            if root in roots.runs and entry.path in retired:
                if workers.unreadable_records and reason is None:
                    reason = UNREADABLE
                yield KeptEntry(entry.path, reason) if reason else retired_run(Path(entry.path), retired[entry.path], now, paths)
                continue
            if reason is None and root in phase_parents and entry.is_dir(follow_symlinks=False):
                try:
                    reason = work_keep_marker(Path(entry.path)) or None
                except (OSError, ValueError):
                    reason = UNREADABLE
            if reason is None and entry.path in uses:
                yield KeptEntry(entry.path, IN_USE, uses[entry.path])
                continue
            change = last_change(entry.path, roots.limit(root, entry, now, proc, lint_settings=lint_settings, scratch_settings=scratch_settings)) if reason is None else reason
            if isinstance(change, str):
                yield KeptEntry(entry.path, change)
                continue
            newest, size = change
            if root in inner and size < session_min_bytes:
                yield KeptEntry(entry.path, SMALL_IN_LIVE_SESSION)
                continue
            path = Path(entry.path)
            if (root in roots.projects + roots.sessions and SESSION_ID.fullmatch(entry.name)
                    and entry.is_dir(follow_symlinks=False)
                    and newest <= now - lint_settings.whole("tmp_sweep.task_idle_seconds")):
                yield ended_scratch(path, newest, size, pane_use, workers, references)
                continue
            if landed_remote_check:
                with scratch.judgment_lock(path) as idle:
                    if not idle:
                        yield KeptEntry(entry.path, IN_USE)
                        continue
                    work = scratch.check_removal_work(
                        path, scratch.ExpiredFolderRemoval(now), scratch_settings,
                        publication=scratch.RemovalAdvertisements(path, scratch_settings),
                        check=scratch.RemovalWorkCheck.LANDED,
                    )
                if isinstance(work, scratch.KeptFolder):
                    yield KeptEntry(entry.path, work.reason)
                    continue
            pending = root in roots.copies and isinstance(scratch.checked_removal(path), copy_record.Registered)
            git = (GitWork.SAVED if landed_remote_check or pending
                   or scratch.is_throwaway(path, intent=scratch.RemovalIntentAccess.READ_ONLY)
                   else git_work(path))
            if git is not GitWork.SAVED:
                yield KeptEntry(entry.path, git.value)
                continue
            if root in phase_parents:
                yield ClosedPhaseEntry(entry.path, root, newest, size, CleanupEndReason.CLOSED_PHASE.value)
                continue
            yield RemovableEntry(entry.path, root, newest, size, scratchpad_reason(
                inner, root, entry.path, newest, now, lint_settings.whole("tmp_sweep.task_idle_seconds")))


class ScratchpadTier(Enum):
    """The List 748 tier of a session folder entry idle for tmp_sweep.task_idle_seconds."""
    LIVE_SESSION = "B"
    CLONE = "clone"


def scratchpad_reason(inner: tuple[str, ...], root: str, path: str, newest: float, now: float,
                      task_idle_seconds: int) -> str:
    """Name the tier and session of an idle entry in a live scratchpad."""
    if newest > now - task_idle_seconds or root not in inner or os.path.basename(root) != "scratchpad":
        return IDLE_AND_UNUSED
    tier = ScratchpadTier.LIVE_SESSION
    session = os.path.basename(os.path.dirname(root))
    if holds_git(Path(path)):
        tier = ScratchpadTier.CLONE
    return f"{IDLE_AND_UNUSED} for 7 days; tier {tier.value}; session {session}"


def holds_git(path: Path) -> bool:
    """Count an unreadable folder as a possible Git worktree."""
    try:
        return any(git_folders(path))
    except OSError:
        return True


def remove_entry(entry: RemovableEntry, result: Sweep, dry_run: bool, *,
    plan: removal_guard.RemovalList | removal_guard.ListMode = removal_guard.ListMode.PRINT_ONLY,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> bool:
    if isinstance(scratch_settings, UseConfiguredValue):
        scratch_settings = conf.read("scratch")
    return remove_idle_entry(entry, result, dry_run, plan=plan, scratch_settings=scratch_settings)


def remove_idle_entry(entry: RemovableEntry, result: Sweep, dry_run: bool, *,
    plan: removal_guard.RemovalList | removal_guard.ListMode = removal_guard.ListMode.PRINT_ONLY,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> bool:
    """Keep this entry for manual review."""
    _ = scratch_settings
    path = Path(entry.path)
    if isinstance(entry, ClosedPhaseEntry) and (path.parent.is_symlink() or path.parent.resolve() != Path(entry.root)):
        result.keep(entry.path, "its phases parent changed")
        return False
    with scratch.judgment_lock(path) as idle:
        if not idle:
            result.keep(entry.path, IN_USE)
        else:
            if not dry_run and isinstance(plan, removal_guard.RemovalList):
                _ = plan.add_manual(removal_guard.Tool.TEMPORARY, path, Path(entry.root), entry.size, entry.reason)
            result.keep(entry.path, "manual review")
    return False


def live_entry_use(path: Path) -> str:
    """Return the process that uses an entry, or a reason the scan failed that names the process."""
    root = str(path.resolve())
    paths = process_uses_with_lsof(PROC_DIR, (root,))
    if failure := process_scan_failure(paths):
        return failure
    assert isinstance(paths, ProcessUsesKnown)
    return next((f"pid {pid} {how} {name}" for name, pid, how in paths.paths
                 if Path(name).is_relative_to(root) and (pid != os.getpid() or how == WORKS_IN)), "")


def retired_run_guard(entry: RetiredRun, roots: Roots) -> str:
    panes = read_pane_runs()
    if isinstance(panes, PaneRunsUnreadable):
        return UNREADABLE
    guards, retired = run_folder_guards(roots, running_session_ids(), panes)
    if entry.path in guards:
        return guards[entry.path].value
    if retired.get(entry.path) != entry.owner:
        return "the retired run owner changed"
    workers = worker_use(guards, panes)
    if workers.unreadable_records:
        return UNREADABLE
    if any(Path(folder).is_relative_to(entry.path) for folder in workers.folders):
        return WORKER_USES
    return ""


def current_work(entry: EndedWorkFolder, now: float, paths: ProcessUsesKnown, roots: Roots) -> KeptEntry | RunData:
    """Judge the folder again from new reads of its record, the List, the staff record and the config."""
    try:
        use = read_run_use(roots, running_session_ids(), read_pane_runs())
    except (OSError, UnicodeError, ValueError) as error:
        return KeptEntry(entry.path, removal_guard.single_line(error))
    return next(judge_work((entry.work,), use, now, paths), KeptEntry(entry.path, "its run has retired"))


def remove_run_data(entry: RetiredRun | EndedWorkFolder | EndedScratch | EndedAstraReview, now: float, proc: str, roots: Roots) -> str:
    """Return the reason to keep the folder, or an empty string after removal."""
    path = Path(entry.path)
    if isinstance(entry, EndedAstraReview):
        kind = removal_approval.RemovalKind.ASTRA_REVIEW
        rule = astra_sweep.RULE
        run = path
    elif isinstance(entry, EndedScratch):
        kind = removal_approval.RemovalKind.SCRATCH
        rule = ENDED_SCRATCH_RULE
        run = path
    elif isinstance(entry, RetiredRun):
        kind = removal_approval.RemovalKind.RETIRED_UNIT_RUN
        rule = RETIRED_RUN_RULE
        run = path
    else:
        kind = removal_approval.RemovalKind.ENDED_WORK_FOLDER
        rule = ENDED_WORK_RULE
        run = entry.work.run

    def permission_fault() -> str:
        if not rule.proved():
            return f"{entry.reason} needs the {rule.rule} proof record"
        return removal_approval.approval_fault(kind)

    if fault := permission_fault():
        return fault

    current_size = entry.size
    reviewed = entry

    def recheck(_tree: build_folders.CheckedRemovalTree) -> None:
        nonlocal current_size, reviewed
        if reason := scratch.borrower_reason(path):
            raise ValueError(reason)
        if isinstance(entry, (EndedScratch, EndedAstraReview)):
            entries = judge_entries(default_roots(), now, proc, scope=entry)
            current = next(entries, KeptEntry(entry.path, UNREADABLE))
            if not isinstance(current, (KeptEntry, type(entry))):
                raise ValueError(f"the {entry.reason} no longer qualifies")
        else:
            uses = process_uses_with_lsof(proc, (str(path),))
            if failure := process_scan_failure(uses):
                raise ValueError(failure)
            assert isinstance(uses, ProcessUsesKnown)
            if isinstance(entry, RetiredRun):
                if reason := retired_run_guard(entry, roots):
                    raise ValueError(reason)
                current = retired_run(path, entry.owner, now, uses)
            else:
                current = current_work(entry, now, uses, roots)
        if isinstance(current, KeptEntry):
            raise ValueError(current.reason)
        if isinstance(current, EndedAstraReview):
            reviewed = current
        current_size = current.size
        if not os.path.samestat(current.identity, entry.identity):
            raise ValueError(f"the {entry.reason} folder changed")
        if reason := permission_fault():
            raise ValueError(reason)
        if isinstance(entry, EndedScratch):
            live = running_session_ids()
            if live is None or entry.session in live:
                raise ValueError(NO_SESSIONS if live is None else SESSION_RUNS)

    removed_stage = ""

    def delete_checked(tree: build_folders.CheckedRemovalTree) -> None:
        from scripts.production import staff

        nonlocal removed_stage
        if isinstance(reviewed, EndedAstraReview):
            change = last_change(str(tree.path), Limit(now - wide_idle_seconds(), RECENT_WIDE),
                                 staged=True, inspect=astra_sweep.inspect)
            if isinstance(change, str):
                raise ValueError(change)
            if (change[0] > reviewed.newest or change[1] != reviewed.size
                    or tree.path.lstat().st_mtime_ns != reviewed.identity.st_mtime_ns):
                raise ValueError("the review changed during removal")
            if reason := astra_sweep.lock_reason(tree.path, reviewed.keys):
                raise ValueError(reason)
            tree.remove()
            removed_stage = tree.path.name
            return
        assert isinstance(entry, EndedScratch)
        if reason := scratch_staff_guard(entry.session, staff.authority_snapshot()):
            raise ValueError(reason)
        live = running_session_ids()
        if live is None or entry.session in live:
            raise ValueError(NO_SESSIONS if live is None else SESSION_RUNS)
        if not holds_no_file(str(tree.path)):
            raise ValueError(NOT_EMPTY)
        # A file that comes after the check stops the removal and stays.
        tree.remove(removable=build_folders.RemovableEntries.FOLDERS_ONLY)
        removed_stage = tree.path.name

    try:
        with build_folders.authorized_removal_parent(path, root=run.parent) as parent:
            if not build_folders.remove_build_folder(path, parent=parent, expected=entry.identity, wait=False,
                                                     temporary=False, transient_lock=True, before_stage=recheck,
                                                     delete=delete_checked if isinstance(entry, (EndedScratch, EndedAstraReview)) else None):
                if not removed_stage or parent.contains(path.name) or parent.contains(removed_stage):
                    return f"the {entry.reason} folder changed or is busy"
                # The tree is gone even if the stage lease cleanup failed.
                for suffix in (".lease.json", ".lock"):
                    if parent.contains(removed_stage + suffix):
                        message = f"tmp sweep: lease remains at {path.parent / (removed_stage + suffix)}"
                        print(message.encode(errors="backslashreplace").decode())
    except (OSError, ValueError) as error:
        return removal_guard.single_line(error)
    if isinstance(entry, EndedScratch):
        finished_output = cast(ScratchRemovalLog, cast(object, import_module("scripts.lib.finished_output")))
        _ = finished_output.record_sweep_removal(entry.path, "ended session scratch", current_size, "whole", time.time())
    print(f"tmp sweep: removed {path} ({entry.reason})".encode(errors="backslashreplace").decode())
    return ""


def sweep(dry_run: bool, roots: Roots, now: float, proc: str = PROC_DIR, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    plan: removal_guard.RemovalList | removal_guard.ListMode = removal_guard.ListMode.PRINT_ONLY,
) -> Sweep:
    """List idle entries. In remove mode, remove only folders with proof and approval."""
    result = Sweep()
    unreadable_paths: set[Path] = set()

    def unreadable_copies(path: Path, error: OSError) -> None:
        if path not in unreadable_paths:
            unreadable_paths.add(path)
            result.failed.append(FailedEntry(path=str(path), error=str(error)))

    pane_use = read_pane_runs()
    inspection = scratch.RemoteInspection.LOCAL_ONLY if dry_run else scratch.RemoteInspection.ADVERTISE
    for entry in timed_entries(roots, now, proc, lint_settings=lint_settings, scratch_settings=scratch_settings,
                               pane_use=pane_use, inspection=inspection, unreadable_copies=unreadable_copies):
        if isinstance(entry, KeptEntry):
            path = f"{entry.path}: {entry.use}" if entry.use else entry.path
            result.keep(path, entry.reason)
            continue
        path = Path(entry.path)
        try:
            with scratch.judgment_lock(path) as idle:
                if not idle:
                    result.keep(entry.path, IN_USE)
                    continue
                if isinstance(plan, removal_guard.RemovalList):
                    maker = (removal_guard.review_evidence(path)
                             if isinstance(entry.maker, removal_guard.UnknownMaker) else entry.maker)
                    _ = plan.add_manual(removal_guard.Tool.TEMPORARY, path, Path(entry.root), entry.size,
                                        entry.reason, maker)
            if (isinstance(entry, (RetiredRun, EndedWorkFolder, EndedScratch, EndedAstraReview)) and not dry_run and isinstance(plan, removal_guard.RemovalList)
                    and sys.platform == "linux" and conf.read_or_repository("build_folders").text("removal.mode") == "remove"):
                if not (reason := remove_run_data(entry, now, proc, roots)):
                    continue
                result.keep(entry.path, reason)
        except OSError as error:
            result.failed.append(FailedEntry(path=entry.path, error=str(error)))
            continue
        result.review_bytes += entry.size
        result.review.append(ReviewEntry(path=entry.path, gib=round(entry.size / GIB, 3),
                                           last_change=when(entry.newest), reason=entry.reason))
    return result


def prune_dataclass_code(root: str, now: float, days: int, result: Sweep, *,
                         plan: removal_guard.RemovalList | removal_guard.ListMode = removal_guard.ListMode.PRINT_ONLY) -> int:
    """List expired dataclass code entries."""
    if not dataclass_code_usable(root, os.getuid()):
        return 0
    archive = build_folders.archive_root()
    cache = Path(root).resolve()
    if build_folders.archive_path(cache, archive.parent, archive):
        return 0
    # Only a matching component can name the archive under a different build root.
    if any(part.casefold() == archive.name.casefold() for part in cache.parts):
        settings = conf.read_or_repository("build_folders", missing_keys_from_repository=True)
        if build_folders.archive_path(cache, build_folders.build_root(settings=settings).resolve(), archive):
            return 0
    count = 0
    for tag in listing(root):
        if not tag.is_dir(follow_symlinks=False) or not re.fullmatch(r"cpython-[0-9]+[a-z]*", tag.name):
            continue
        for entry in listing(tag.path):
            try:
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_mtime >= now - days * 86400:
                    continue
                if isinstance(plan, removal_guard.RemovalList):
                    _ = plan.add_manual(removal_guard.Tool.DATACLASS, Path(entry.path), Path(root),
                                        info.st_blocks * 512, "expired dataclass code")
                count += 1
            except OSError as error:
                result.failed.append(FailedEntry(path=entry.path, error=str(error)))
    return count


class CleanupEndReason(Enum):
    CLOSED_PHASE = "its phase is closed and its run has no open run pointer; idle and unused"
    WORKERS_ENDED = "all pane workers stopped or closed; idle and unused"
    WORK_ENDED = "its work ended; idle and unused"
    TASK_ENDED = "its scratch task ended; idle and unused"
    VERIFY_STOPPED = "its recorded verify.sh run stopped; idle and unused"


class CleanupKeepReason(Enum):
    NO_END = "no recorded end permits hand cleanup"
    UNREADABLE = "its end record cannot be read"


def cleanup_end_reason(entry: RemovableEntry, roots: Roots, now: float, proc: str, *,
    pane_use: PaneRunUse | PaneRunsUnreadable,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> CleanupEndReason | CleanupKeepReason:
    """Require end evidence as well as the timed sweep's checks."""
    from scripts.production import staff

    if isinstance(scratch_settings, UseConfiguredValue):
        scratch_settings = conf.read("scratch")
    if isinstance(entry, ClosedPhaseEntry):
        return CleanupEndReason.CLOSED_PHASE
    if isinstance(entry, EndedWorkFolder):
        return CleanupEndReason.WORK_ENDED
    try:
        for root in roots.runs:
            relative = Path(entry.path).relative_to(root) if Path(entry.path).is_relative_to(root) else Path()
            if relative.parts:
                run = Path(root) / relative.parts[0]
                if not removal_guard.is_real_directory(run):
                    continue
                if isinstance(pane_use, PaneRunsUnreadable):
                    return CleanupKeepReason.UNREADABLE
                owner = run_pane_owner(run, pane_use)
                if isinstance(owner, staff.StaffRow) and owner.id in pane_use.ended:
                    return CleanupEndReason.WORKERS_ENDED
        if entry.root in roots.scratch:
            record = scratch.task_of(Path(entry.path), scratch_settings=scratch_settings,
                                     intent=scratch.RemovalIntentAccess.READ_ONLY)
            if isinstance(record, copy_record.Registered) and scratch.ended(record.task, now):
                return CleanupEndReason.TASK_ENDED
        if entry.root in roots.copies:
            lifetime = scratch.lifetime(Path(entry.path), now, scratch_settings=scratch_settings,
                                        intent=scratch.RemovalIntentAccess.READ_ONLY)
            if isinstance(lifetime, scratch.Ended):
                return CleanupEndReason.TASK_ENDED
        verify = roots.verify_temp_name.fullmatch(Path(entry.path).name) if entry.root in roots.temp else None
        if verify is not None and verify.group(1):
            made = os.stat(entry.path, follow_symlinks=False).st_mtime
            if not verify_running(int(verify.group(1)), made, now, proc):
                return CleanupEndReason.VERIFY_STOPPED
    except (OSError, UnicodeError, ValueError):
        return CleanupKeepReason.UNREADABLE
    return CleanupKeepReason.NO_END


def timed_entries(roots: Roots, now: float, proc: str, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    pane_use: PaneRunUse | PaneRunsUnreadable | ReadPaneRuns = ReadPaneRuns.CURRENT,
    inspection: scratch.RemoteInspection = scratch.RemoteInspection.LOCAL_ONLY,
    unreadable_copies: Callable[[Path, OSError], None] = report_unreadable_copy_folder,
) -> Iterator[KeptEntry | RemovableEntry]:
    """Keep unrecorded work until the configured folder removal age after the other checks pass."""
    if isinstance(scratch_settings, UseConfiguredValue):
        scratch_settings = conf.read("scratch")
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    pane_use = read_pane_runs() if isinstance(pane_use, ReadPaneRuns) else pane_use
    for entry in judge_entries(roots, now, proc, lint_settings=lint_settings, scratch_settings=scratch_settings,
                               pane_use=pane_use, inspection=inspection, unreadable_copies=unreadable_copies):
        if isinstance(entry, (KeptEntry, RetiredRun)) or entry.root not in roots.plain + roots.runs:
            yield entry
            continue
        name = Path(entry.path).name
        if any(pattern.fullmatch(name) for pattern in (TEMPFILE_NAME, INVOKE_TEMP_NAME, roots.verify_temp_name)):
            yield entry
            continue
        ended = cleanup_end_reason(entry, roots, now, proc, pane_use=pane_use, scratch_settings=scratch_settings)
        if isinstance(ended, CleanupEndReason):
            yield replace(entry, reason=ended.value)
            continue
        if ended is CleanupKeepReason.UNREADABLE:
            yield KeptEntry(entry.path, ended.value)
            continue
        change = last_change(entry.path, Limit(now - wide_idle_seconds(lint_settings=lint_settings), NO_END_RECENT))
        if isinstance(change, str):
            yield KeptEntry(entry.path, change)
            continue
        newest, size = change
        yield replace(entry, newest=newest, size=size, reason=NO_END_OLD)


class PlanEntry(TypedDict):
    path: str
    action: str
    reason: str


@dataclass(frozen=True)
class CleanupRemoval:
    entry: RemovableEntry
    reason: CleanupEndReason


def cleanup_entries(roots: Roots, now: float, proc: str, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> list[KeptEntry | CleanupRemoval]:
    if isinstance(scratch_settings, UseConfiguredValue):
        scratch_settings = conf.read("scratch")
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    pane_use = read_pane_runs()
    result: list[KeptEntry | CleanupRemoval] = []
    for entry in judge_entries(roots, now, proc, lint_settings=lint_settings, scratch_settings=scratch_settings,
                               pane_use=pane_use):
        if isinstance(entry, KeptEntry):
            result.append(entry)
            continue
        reason = cleanup_end_reason(entry, roots, now, proc, pane_use=pane_use, scratch_settings=scratch_settings)
        if isinstance(reason, CleanupKeepReason):
            result.append(KeptEntry(entry.path, reason.value))
        else:
            result.append(CleanupRemoval(entry, reason))
    return result


def write_cleanup_plan(plan: Path, roots: Roots, now: float, proc: str, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> int:
    if isinstance(scratch_settings, UseConfiguredValue):
        scratch_settings = conf.read("scratch")
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    rows: list[PlanEntry] = []
    for entry in cleanup_entries(roots, now, proc, lint_settings=lint_settings, scratch_settings=scratch_settings):
        action = "keep" if isinstance(entry, KeptEntry) else "remove"
        reason = entry.reason if isinstance(entry, KeptEntry) else entry.reason.value
        path = entry.path if isinstance(entry, KeptEntry) else entry.entry.path
        rows.append(PlanEntry(path=path, action=action, reason=reason))
    # Preserve an existing diagnostic plan.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=plan.parent,
                                     prefix=f".{plan.name}.", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            _ = handle.write(json.dumps({"version": 1, "entries": rows}, indent=2) + "\n")
            handle.close()
            os.link(temporary, plan)
        except FileExistsError:
            raise FileExistsError(f"plan {plan} already exists; inspect it and remove it before making a new plan") from None
        finally:
            temporary.unlink(missing_ok=True)
    for row in rows:
        print(f"{row['action']} {row['path']}: {row['reason']}")
    print(f"tmp sweep: plan {plan}")
    return 0


def list_work(name: str, roots: Roots, now: float, proc: str) -> int:
    """Print whether each folder of the named work can go, by the rule of the timed sweep. Remove nothing."""
    works = [work for work in work_folders(roots) if work.is_named(name)]
    if not works:
        print(f"tmp sweep: no work folder names {name}", file=sys.stderr)
        return 1
    paths = process_uses_with_lsof(proc, tuple(str(work.path) for work in works))
    if failure := process_scan_failure(paths):
        print(f"tmp sweep: {failure}", file=sys.stderr)
        return 1
    assert isinstance(paths, ProcessUsesKnown)
    use = read_run_use(roots, running_session_ids(), read_pane_runs())
    for entry in judge_work(works, use, now, paths):
        if isinstance(entry, KeptEntry):
            print(f"keep {entry.path}: {entry.reason}" + (f": {entry.use}" if entry.use else ""))
        else:
            print(f"remove {entry.path}: {entry.reason} ({entry.size / GIB:.1f} GiB)")
    return 0


def planned_removals(plan: Path) -> list[str]:
    record = record_object(plan)
    if not isinstance(record, dict) or record.get("version") != 1 or not isinstance(record.get("entries"), list):
        raise ValueError("invalid cleanup plan")
    paths: list[str] = []
    for value in cast(list[object], record["entries"]):
        if not isinstance(value, dict):
            raise ValueError("invalid cleanup plan entry")
        row = cast(dict[str, object], value)
        path, action = row.get("path"), row.get("action")
        if not isinstance(path, str) or not os.path.isabs(path) or action not in ("keep", "remove"):
            raise ValueError("invalid cleanup plan path or action")
        if action == "remove" and path not in paths:
            paths.append(path)
    return paths


def wide_idle_seconds(*, lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> int:
    """Read the shared removal age for ordinary folders."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    return lint_settings.whole("folder_remove_after_seconds")


def state_dir() -> Path:
    return sweep_state_dir()


def report_fault(text: str) -> None:
    """Print a fault that keeps entries in place. The summary of the current run holds the same text."""
    print(f"tmp sweep: {text}", file=sys.stderr)
    _faults.append(text)


def log_path() -> Path:
    return state_dir() / LOG_NAME


def log_time(moment: float) -> str:
    return datetime.fromtimestamp(moment, user_zone()).isoformat(timespec="seconds")


def record(result: Sweep, started: float, ended: str, rows: Collection[removal_guard.ListedEntry] = (),
           removal_list: str = "", *,
           lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> RunRecord:
    """Record the listed rows and the kept entries by reason, each error, and tmp_sweep.log_sample paths for each keep reason."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    sample = lint_settings.whole("tmp_sweep.log_sample")
    total = sum(row.size for row in rows)
    return RunRecord(
        started=log_time(started),
        ended=ended,
        pid=os.getpid(),
        removal_list=removal_list,
        rows=len(rows),
        rows_by_reason=dict(sorted(Counter(row.reason for row in rows).items())),
        total_bytes=total,
        total_gib=round(total / GIB, 3),
        failed=result.failed,
        faults=list(_faults),
        kept={reason: len(paths) for reason, paths in sorted(result.kept.items())},
        kept_paths={reason: sorted(paths)[:sample] for reason, paths in sorted(result.kept.items())
                    if reason not in UNLISTED_REASONS},
    )


def save_record(path: Path, entry: RunRecord, now: float, *,
                lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> None:
    """Save the record of a run in place of its earlier record. Drop expired lines, then the oldest lines beyond tmp_sweep.log_max_mib."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    limit = lint_settings.whole("tmp_sweep.log_max_mib") << 20
    added = (json.dumps(entry, sort_keys=True) + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_name(f"{path.name}.lock")):
        # The first pass measures the lines that stay by age; the second writes the newest that fit.
        sizes: list[int] = []
        try:
            with path.open("rb") as source:
                sizes = [len(line.rstrip(b"\n")) + 1 if line_stays(line, entry, now - LOG_KEEP_SECONDS) else 0
                         for line in source]
        except FileNotFoundError:
            pass
        total, first = len(added), len(sizes)
        while first > 0 and total + sizes[first - 1] <= limit:
            first -= 1
            total += sizes[first]
        staged = path.with_name(f".{path.name}.{os.getpid()}")
        try:
            with staged.open("wb") as output:
                if first < len(sizes):
                    with path.open("rb") as source:
                        for number, line in enumerate(source):
                            if number >= first and sizes[number]:
                                _ = output.write(line.rstrip(b"\n") + b"\n")
                _ = output.write(added)
            _ = staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def line_stays(line: bytes, entry: RunRecord, cutoff: float) -> bool:
    """Tell if a log line is the record of another run that started at or after the cutoff."""
    try:
        parsed = cast(object, json.loads(line))
        if not isinstance(parsed, dict):
            return False
        saved = cast(dict[str, object], parsed)
        started = saved.get("started")
        if not isinstance(started, str) or datetime.fromisoformat(started).timestamp() < cutoff:
            return False
    except ValueError:
        return False
    return (started, saved.get("pid")) != (entry["started"], entry["pid"])


def summary(result: Sweep) -> str:
    """Summarize the review and keep reasons."""
    kept = "; ".join(f"{reason} {len(paths)}" for reason, paths in sorted(result.kept.items()))
    return (f"tmp sweep: review {len(result.review)} entries ({result.review_bytes / GIB:.1f} GiB),"
            + f" kept {sum(len(paths) for paths in result.kept.values())}: {kept or 'none'}")


def remove_expired_nextest_logs(root: Path, now: float, dry_run: bool, result: Sweep, *,
                               plan: removal_guard.RemovalList | removal_guard.ListMode = removal_guard.ListMode.PRINT_ONLY) -> None:
    """List expired Mac nextest logs for review."""
    _ = dry_run
    try:
        folder = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    except OSError as error:
        result.failed.append(FailedEntry(path=str(root), error=str(error)))
        return
    try:
        if os.fstat(folder).st_uid != os.getuid():
            return
        days = nextest_log.retention_days()
        cutoff = now - days * 24 * HOUR_SECONDS
        expired: dict[str, os.stat_result] = {}
        with os.scandir(folder) as entries:
            for entry in entries:
                if not nextest_log.LOG_NAME.fullmatch(entry.name):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                        and info.st_nlink == 1 and info.st_mtime < cutoff):
                    expired[entry.name] = info
        if not expired:
            return
        resolved = os.path.realpath(root)
        paths = lsof_paths(resolved + os.sep, require_complete=True)
        if not os.path.samestat(os.fstat(folder), os.stat(resolved, follow_symlinks=False)):
            return
        used = entry_uses(paths.paths, (resolved,)) if isinstance(paths, ProcessUsesKnown) else {}
        for name, info in expired.items():
            path = str(root / name)
            if isinstance(paths, ProcessUsesUnavailable):
                result.keep(path, NO_PROC)
                continue
            if os.path.join(resolved, name) in used:
                result.keep(path, IN_USE)
                continue
            try:
                with nextest_log.locked_log(folder, name, nextest_log.LogAccess.REMOVE) as descriptor:
                    current = os.fstat(descriptor)
                    if current != info or current.st_ctime_ns != info.st_ctime_ns:
                        result.keep(path, "the nextest log changed during the process scan")
                        continue
                    if isinstance(plan, removal_guard.RemovalList):
                        _ = plan.add_manual(removal_guard.Tool.NEXTEST, Path(path), root,
                                            info.st_blocks * 512, "expired Mac nextest log")
            except BlockingIOError:
                result.keep(path, IN_USE)
                continue
            except FileNotFoundError:
                continue
            except OSError as error:
                result.failed.append(FailedEntry(path=path, error=str(error)))
                continue
            size = info.st_blocks * 512
            result.review_bytes += size
            result.review.append(ReviewEntry(path=path, gib=round(size / GIB, 3),
                last_change=when(info.st_mtime), reason="expired Mac nextest log"))
    except (OSError, conf.Unusable) as error:
        result.failed.append(FailedEntry(path=str(root), error=str(error)))
    finally:
        os.close(folder)


def run(dry_run: bool, now: float | None = None, roots: Roots | None = None, proc: str = PROC_DIR, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> int:
    """Print the assessment and publish the removal list. Send no notice."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    moment = time.time() if now is None else now
    if dry_run:
        result = assess(True, moment, roots, proc, removal_guard.ListMode.PRINT_ONLY,
                        lint_settings=lint_settings, scratch_settings=scratch_settings)
        for entry in result.review:
            print(f"tmp sweep: review {entry['path']} ({entry['gib']:.1f} GiB), last changed {entry['last_change']}")
        return print_result(result)
    _faults.clear()
    plan = removal_guard.RemovalList(removal_guard.Tool.TEMPORARY)
    removal_list = ""
    unsaved = save_summary(Sweep(), moment, NOT_ENDED, lint_settings=lint_settings)
    try:
        result = assess(False, moment, roots, proc, plan, lint_settings=lint_settings, scratch_settings=scratch_settings)
        result.failed.extend(unsaved)
        try:
            removal_list = str(plan.publish())
            print(f"removal list: {removal_list}")
        except OSError as error:
            result.failed.append(FailedEntry(path="removal list", error=str(error)))
    except BaseException as error:
        stopped = Sweep(failed=[FailedEntry(path="temporary sweep", error=f"{type(error).__name__}: {error}")])
        _ = save_summary(stopped, moment, NOT_ENDED, plan.rows.values(), lint_settings=lint_settings)
        raise
    result.failed.extend(save_summary(result, moment, log_time(time.time()), plan.rows.values(), removal_list,
                                      lint_settings=lint_settings))
    # The journal drops lines when a run prints each listed path. The removal list holds the paths.
    for reason, count in sorted(Counter(row.reason for row in plan.rows.values()).items()):
        print(f"tmp sweep: listed {count}: {reason}")
    print(f"tmp sweep: summary file {log_path()}")
    return print_result(result)


def assess(dry_run: bool, now: float, roots: Roots | None, proc: str,
           plan: removal_guard.RemovalList | removal_guard.ListMode, *,
           lint_settings: conf.ConfigRead, scratch_settings: conf.ConfigRead | UseConfiguredValue) -> Sweep:
    """Assess each root and add the entries for review to the plan."""
    roots = roots or default_roots()
    result = Sweep()
    try:
        result = sweep(dry_run, roots, now, proc, lint_settings=lint_settings,
                       scratch_settings=scratch_settings, plan=plan)
        for root in roots.dataclass_code:
            count = prune_dataclass_code(root, now, lint_settings.whole("dataclass_code_days"), result, plan=plan)
            if count:
                print(f"tmp sweep: {count} expired dataclass code entries")
        if sys.platform == "darwin":
            remove_expired_nextest_logs(Path.home() / nextest_log.DIRECTORY, now, dry_run, result, plan=plan)
    except (OSError, conf.Unusable, removal_guard.Refused) as error:
        result.failed.append(FailedEntry(path="temporary sweep", error=str(error)))
    return result


def save_summary(result: Sweep, started: float, ended: str, rows: Collection[removal_guard.ListedEntry] = (),
                 removal_list: str = "", *, lint_settings: conf.ConfigRead) -> list[FailedEntry]:
    """Save the summary of a run, and return the failure when the file takes no record."""
    try:
        save_record(log_path(), record(result, started, ended, rows, removal_list, lint_settings=lint_settings),
                    started, lint_settings=lint_settings)
    except (OSError, conf.Unusable) as error:
        return [FailedEntry(path=str(log_path()), error=str(error))]
    return []


def print_result(result: Sweep) -> int:
    """Print each failure and the summary, and return the exit status."""
    for failure in result.failed:
        print(f"tmp sweep: could not assess {failure['path']}: {failure['error']}", file=sys.stderr)
    print(summary(result))
    return int(bool(result.failed))


@dataclass(frozen=True)
class CompletedSweepAssessment:
    """The sweep assessed its scope and returned this status."""

    status: int


@dataclass(frozen=True)
class SkippedSweepAssessment:
    """The sweep did not assess its scope."""

    @property
    def status(self) -> int:
        return 0


SweepAssessment = CompletedSweepAssessment | SkippedSweepAssessment


def run_if_due(dry_run: bool, now: float | None = None, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> SweepAssessment:
    """Assess only a due sweep: one each RUN_INTERVAL_SECONDS. Move the stamp before the attempt."""
    moment = time.time() if now is None else now
    stamp = state_dir() / STAMP_NAME
    if stamp_is_recent(stamp, moment, RUN_INTERVAL_SECONDS):
        return SkippedSweepAssessment()
    if not dry_run:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch()
        os.utime(stamp, (moment, moment))
    return CompletedSweepAssessment(run(dry_run, moment, lint_settings=lint_settings, scratch_settings=scratch_settings))


def stamp_is_recent(stamp: Path, moment: float, interval: float) -> bool:
    """Tell if the stamp moved less than interval seconds before moment."""
    try:
        return stamp.stat().st_mtime > moment - interval
    except FileNotFoundError:
        return False


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] in ("--plan", "--work"):
        try:
            if argv[0] == "--work":
                return list_work(argv[1], default_roots(), time.time(), PROC_DIR)
            return write_cleanup_plan(Path(argv[1]), default_roots(), time.time(), PROC_DIR)
        except (OSError, UnicodeError, ValueError) as error:
            print(f"tmp sweep: {error}", file=sys.stderr)
            return 1
    if any(arg != DRY_RUN_FLAG for arg in argv):
        print(f"usage: tmp_sweep.py [{DRY_RUN_FLAG}] | --plan <new-plan.json> | --work <List item or id>",
              file=sys.stderr)
        return 2
    return run(DRY_RUN_FLAG in argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
