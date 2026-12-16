"""Read the session's assignment from its staff row."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import subprocess
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Generic, TypeVar, cast

from scripts.production.development_roles import is_test_kind

if TYPE_CHECKING:
    from scripts.production import staff

NO_READ_DEADLINE = 2**63 - 1
# The Codex footer names its account home here; statusline.sh keys the saved rows on it.
CODEX_HOME_VARIABLE = "STATUSLINE_CODEX_HOME"


class RenderSources:
    """The file versions and deadline that permit reuse of one render."""

    def __init__(self) -> None:
        self.stamps: dict[Path, str] = {}
        self.deadline: int = NO_READ_DEADLINE
        self.complete: bool = True

    def record(self, path: Path, stamp: str) -> None:
        self.complete &= self.stamps.setdefault(path.absolute(), stamp) == stamp

    def watch(self, path: Path) -> None:
        try:
            self.record(path, file_stamp(path))
        except (OSError, ValueError):
            self.complete = False

    def verified_absence(self, path: Path) -> bool:
        return self.stamps.get(path.absolute()) == "missing"

    def mark_incomplete(self) -> None:
        self.complete = False

    def merge(self, other: RenderSources) -> None:
        for path, stamp in other.stamps.items():
            self.record(path, stamp)
        self.deadline = min(self.deadline, other.deadline)
        self.complete &= other.complete


T = TypeVar("T")


@dataclass(frozen=True)
class RenderRead(Generic[T]):
    value: T
    sources: RenderSources


def assignment(record: staff.StaffSnapshot, session_id: str) -> tuple[str, str]:
    """Return the assignment text and its color role."""
    row = record.by_current_session(session_id)
    if row is None:
        return "unassigned", "unassigned"
    if is_test_kind(row.kind):
        return f"{row.name} {row.kind}", row.kind
    if row.kind == "showrunner":
        return f"{row.name} showrunner", "showrunner"
    if row.kind == "worker":
        return "worker", "worker"
    if row.kind == "producer":
        return f"{row.name} the producer", "producer"
    parent = record.parent_of(row)
    label = f"{row.name} unit"
    if parent is not None:
        label += f" for {parent.name}"
    return label, "unit-director"


def staff_record(text: str, sources: RenderSources | None = None) -> staff.StaffSnapshot:
    """Read staff rows without requiring each parent row in the display snapshot."""
    from scripts.production import staff

    try:
        value = cast(dict[str, object], json.loads(text))
        if value["schema"] not in (1, 2):
            raise ValueError("Unknown staff schema.")
        rows = value["rows"]
        if not isinstance(rows, list):
            raise ValueError("Staff rows must be a list.")
        return staff.StaffSnapshot(tuple(staff.StaffRow.from_json(row) for row in cast(list[object], rows)))
    except (ValueError, KeyError, TypeError, staff.StaffUnreadable):
        if sources is not None:
            sources.complete = False
        return staff.StaffSnapshot(())


def read_staff(path: Path) -> RenderRead[staff.StaffSnapshot]:
    sources = RenderSources()
    sources.watch(path)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        text = ""
    return RenderRead(staff_record(text, sources), sources)


def read_branch(payload: dict[str, object], pwd: str, role: str) -> RenderRead[str]:
    sources = RenderSources()
    return RenderRead(current_branch(payload, pwd, sources) if role in ("unit-director", "test_unit") else "", sources)


def read_adhoc(session_id: str, members: staff.StaffSnapshot) -> RenderRead[str]:
    """The review count of the session, named by the staff id in the record this render already read."""
    sources = RenderSources()
    value = ""
    if session_id and Path(session_id).name == session_id and not session_id.startswith("."):
        from scripts.statusline import adhoc_items

        row = members.by_current_session(session_id)
        try:
            path = adhoc_items.count_file(session_id if row is None else str(row.id))
        except ValueError:
            sources.complete = False
            return RenderRead(value, sources)
        sources.watch(path)
        try:
            value = adhoc_items.read_row(path)
        except FileNotFoundError:
            sources.record(path, "missing")
        except (OSError, ValueError):
            sources.complete = False
    return RenderRead(value, sources)


def current_branch(payload: dict[str, object], pwd: str, sources: RenderSources | None = None) -> str:
    """Read the branch from the repository that contains the displayed folder."""
    from scripts.lib import git_files

    workspace = cast(dict[str, object], payload.get("workspace") or {})
    folder = workspace.get("current_dir")
    if folder is None or folder is False:
        folder = payload.get("cwd")
    try:
        path = Path(str(folder or pwd))
        if sources is not None:
            sources.watch(path.expanduser())
            resolved = path.expanduser().resolve()
            if resolved.is_dir():
                for parent in (resolved, *resolved.parents):
                    marker = parent / ".git"
                    sources.watch(marker)
                    if marker.exists() or marker.is_symlink():
                        break
        checkout = git_files.locate(path)
        if sources is not None:
            for metadata, prefix in ((checkout.toplevel / ".git", "gitdir:"),
                                     (checkout.git_dir / "commondir", "")):
                sources.watch(metadata)
                if metadata.is_file():
                    try:
                        text = git_files._read_entry(metadata)  # pyright: ignore[reportPrivateUsage]
                        target = text.strip().removeprefix(prefix).strip()
                        sources.watch(metadata.parent / target)
                    except (OSError, git_files.GitFilesError):
                        sources.complete = False
            sources.watch(checkout.git_dir / "HEAD")
            if git_files.locate(path) != checkout:
                sources.complete = False
        head = git_files.head(checkout)
    except git_files.NotACheckout:
        return ""
    except (OSError, ValueError, RuntimeError):
        if sources is not None:
            sources.complete = False
        return ""
    if isinstance(head, git_files.OnBranch):
        return head.name
    return f"detached {head.commit[:7]}" if head.commit else ""


def stat_stamp(stat: os.stat_result) -> str:
    return f"{stat.st_dev}:{stat.st_ino}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"


def file_stamp(path: Path) -> str:
    try:
        return stat_stamp(path.stat())
    except FileNotFoundError:
        try:
            return stat_stamp(path.lstat())
        except FileNotFoundError:
            return "missing"


def state_directory() -> Path:
    return Path(os.environ.get("SHOWRUNNER_STATE_DIR") or Path.home() / ".local/state/showrunner")


@dataclass(frozen=True)
class ActionFields:
    other_count: str
    waiting_rebuilds: str
    refresh_due: bool


class FooterMode(Enum):
    LOCAL_READ_ONLY = auto()
    LOCAL_REFRESH = auto()
    REMOTE_REFRESH = auto()


def read_actions(*, remote: bool) -> RenderRead[ActionFields]:
    """Read the action fields for the Claude refresh callers."""
    return _read_actions(FooterMode.REMOTE_REFRESH if remote else FooterMode.LOCAL_REFRESH)


def _read_actions(mode: FooterMode, *, members: staff.StaffSnapshot | None = None) -> RenderRead[ActionFields]:
    from scripts.lib import conf
    from scripts.statusline import rebuild_row

    sources = RenderSources()
    config = conf.path("statusline")
    actions_count, waiting_rebuilds = "unavailable", ""
    refresh_due, deadline = False, 0
    try:
        from scripts.review_links import for_you

        if mode is FooterMode.REMOTE_REFRESH:
            actions = for_you.console_status_line_actions()
            sources.complete = isinstance(actions.other_count, int)
        else:
            if mode is FooterMode.LOCAL_READ_ONLY:
                snapshot = for_you.read_for_status_line(config, include_reasons=True, members=members, read_only=True)
            else:
                snapshot = for_you.read_for_status_line(config, include_reasons=True, watch=sources)
            actions = snapshot.status_line_actions()
            deadline = snapshot.comparison_deadline
            refresh_due = snapshot.comparison_refresh_due or 0 < deadline <= time.time()
            if mode is FooterMode.LOCAL_REFRESH:
                sources.complete &= not snapshot.unavailable and deadline > 0
                sources.deadline = deadline
        waiting_rebuilds = actions.rebuild_text()
        actions_count = f"{actions.other_count}+" if actions.partial else str(actions.other_count)
    except Exception:
        sources.complete = False
    if mode is not FooterMode.LOCAL_READ_ONLY and not deadline:
        refresh_due = refresh_due or rebuild_row._read_cache(config, time.time).refresh_due  # pyright: ignore[reportPrivateUsage]
    if refresh_due and mode is not FooterMode.REMOTE_REFRESH:
        actions_count = "unavailable"
        sources.complete = False
    return RenderRead(ActionFields(actions_count, waiting_rebuilds, refresh_due and mode is not FooterMode.LOCAL_READ_ONLY),
                      sources)


def watch_implementation(sources: RenderSources) -> None:
    scripts = Path(__file__).absolute().parents[1]
    for name in (
        "statusline/statusline.sh", "statusline/statusline.jq", "statusline/assignment.py",
        "statusline/rebuild_row.py", "statusline/adhoc_items.py",
        "review_links/for_you.py", "for_you/action.py", "rebuild/need.py", "production/staff.py",
        "direct/recorder_state.py", "lib/conf_reads.py", "lib/git_files.py",
        "lib/conf.py", "lib/user_zone.py", "lib/package_root.py",
    ):
        path = scripts / name
        sources.watch(path)
        sources.complete &= sources.stamps.get(path, "missing") != "missing"


def publish_render(target: Path, key: str, fields: dict[str, str], sources: RenderSources) -> None:
    """Publish the session fields and the exact file versions that produced them."""
    if (not sources.complete or not sources.stamps or not time.time() < sources.deadline < NO_READ_DEADLINE
            or any("\0" in value for value in fields.values())):
        return
    from datetime import datetime, timezone
    from scripts.lib import atomic_file

    def stat_time(nanoseconds: str) -> str:
        seconds, fraction = divmod(int(nanoseconds), 10**9)
        moment = datetime.fromtimestamp(seconds, timezone.utc)
        return f"{moment:%Y-%m-%d %H:%M:%S}.{fraction:09} +0000"

    rows: list[str] = []
    for path, stamp in sources.stamps.items():
        if any(separator in str(path) for separator in "\r\n\t"):
            return
        if stamp != "missing":
            device, inode, modified, changed = stamp.split(":")
            stamp = f"{device}:{inode}:{stat_time(modified)}:{stat_time(changed)}"
        rows.append(f"{path}\t{stamp}")
    content = "\n".join((key, str(sources.deadline), str(len(rows)), json.dumps(fields), *rows, ""))
    with atomic_file.prepared_replacement(target, content, mode=0o600) as temporary:
        if all(file_stamp(path) == stamp for path, stamp in sources.stamps.items()) and time.time() < sources.deadline:
            _ = temporary.replace(target)


@dataclass(frozen=True)
class SessionFooter:
    fields: dict[str, str]
    sources: RenderSources
    rebuild_refresh_due: bool


def read_codex_account(home: Path) -> RenderRead[str]:
    """The account label of a Codex home, with the files that decide it."""
    from scripts.lib import conf
    from scripts.whoami import note_file
    from scripts.whoami.agent_accounts import codex_home_role_label

    sources = RenderSources()
    sources.watch(home / "auth.json")
    sources.watch(conf.path("accounts"))
    try:
        notes = note_file.notes_dir()
        sources.watch(notes)
        for path in notes.glob("*.md"):
            sources.watch(path)
    except (OSError, ValueError, conf.Unusable):
        sources.mark_incomplete()
    return RenderRead(codex_home_role_label(home), sources)


def read_footer(payload: dict[str, object], pwd: str, file: Path, *, mode: FooterMode) -> SessionFooter:
    session_id = str(payload.get("session_id", ""))
    members = read_staff(file)
    label, role = assignment(members.value, session_id)
    branch = read_branch(payload, pwd, role)
    adhoc = read_adhoc(session_id, members.value)
    actions = _read_actions(mode, members=members.value)
    fields = dict(assignment=label, role=role, branch=branch.value, adhoc=adhoc.value,
                  for_you=actions.value.other_count, rebuild=actions.value.waiting_rebuilds)
    sources = members.sources
    for read_sources in (branch.sources, adhoc.sources, actions.sources):
        sources.merge(read_sources)
    if codex_home := os.environ.get(CODEX_HOME_VARIABLE, ""):
        account = read_codex_account(Path(codex_home))
        fields["codex_account"] = account.value
        sources.merge(account.sources)
    return SessionFooter(fields, sources, actions.value.refresh_due)


def render_cache_file(session_id: str) -> Path | None:
    """Give the cache file for a session ID that fits a file name."""
    safe_session = len(session_id) <= 128 and all(
        value.isascii() and (value.isalnum() or value in "-_") for value in session_id)
    # Save renders below counts to preserve the watched state directory's modification time.
    return state_directory() / "counts" / "statusline-render-v2" / f"s-{session_id}" if safe_session else None


def render_status(*, mode: FooterMode) -> None:
    payload = cast(dict[str, object], json.load(sys.stdin))
    file = Path(os.environ["STAFF_FILE"])
    session_id = str(payload.get("session_id", ""))
    key = os.environ.get("STATUSLINE_RENDER_KEY", "")
    sources = RenderSources()
    target = render_cache_file(session_id) if key and mode is FooterMode.LOCAL_REFRESH else None
    if target is not None:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            watch_implementation(sources)
        except OSError:
            sources.complete = False
    pwd = next((value for option, name, value in zip(sys.argv, sys.argv[1:], sys.argv[2:])
                if option == "--arg" and name == "pwd"), os.getcwd())
    footer = read_footer(payload, pwd, file, mode=mode)
    if footer.rebuild_refresh_due:
        from scripts.lib import conf
        from scripts.statusline import rebuild_row

        try:
            _ = subprocess.Popen(
                [sys.executable, "-I", str(Path(rebuild_row.__file__).resolve()), "refresh",
                 "--config", str(conf.path("statusline"))],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            pass
    if target is not None:
        from scripts.lib import conf

        sources.watch(conf.path("user_zone"))
    fields = footer.fields
    if target is not None:
        sources.merge(footer.sources)
        with suppress(OSError, ValueError, OverflowError):
            publish_render(target, key, fields, sources)
    arguments = [argument for name, value in fields.items() for argument in ("--arg", name, value)]
    os.execvp("jq", ["jq", "-n", "--argjson", "payload", json.dumps(payload), *arguments, *sys.argv[1:]])


def main() -> None:
    system = os.environ.get("STATUSLINE_SYSTEM") or os.uname().sysname
    render_status(mode=FooterMode.REMOTE_REFRESH if system == "Darwin" else FooterMode.LOCAL_REFRESH)


if __name__ == "__main__":
    main()
