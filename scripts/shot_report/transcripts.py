"""Read screenshot and related tool calls from Claude and Codex transcripts."""

from __future__ import annotations

import fcntl
import sqlite3
from itertools import batched, groupby
from contextlib import ExitStack, closing, contextmanager
import json
import ast
import math
import os
import pickle
import pickletools
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Generator, Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import BinaryIO, Callable, Literal, NamedTuple, Protocol, cast, override

from scripts.lib import conf
from scripts.lib.transcripts import open_transcript, transcript_paths, uncompressed_path

Agent = Literal["Claude", "Codex"]
CallKind = Literal["shot", "other"]
ProjectAttribution = Literal["repository", "scratchpad", "last_path", "removed_worktree", "scratchpad_target_missing"]
DEFAULT_SCRATCHPAD_ROOTS = (Path("/tmp"), Path("/private/tmp"))
type ParsedToolEventCategory = Literal[
    "builds_and_app_launches", "other_brp", "file_reads_searches_and_edits", "other_tool_calls",
]

_BUILD_OR_LAUNCH = re.compile(
    r"(?:^|[\s/])(?:cargo\s+(?:build|run|test)|(?:just|make)\s+(?:build|run|launch)|" +
    r"brp_launch|hana(?:\.py)?\s+(?:run|launch)|bevy(?:_app)?\s+(?:run|launch))\b",
    re.IGNORECASE,
)
_FILE_COMMAND = re.compile(
    r"(?:^|[;&|]\s*)(?:rg|grep|fd|find|cat|sed|head|tail|less|wc|ls|tree|" +
    r"apply_patch|git\s+(?:diff|status|show)|(?:cp|mv|touch|mkdir|tee)\b)",
    re.IGNORECASE,
)
_BRP_METHOD_NAME = re.compile(
    r"\b(?:world\.|bevy/|brp_extras/)|(?<![\w/.-])hana/[A-Za-z_][\w-]*(?![\w/.-])"
)


def parsed_tool_event_category(name: str, command: str) -> ParsedToolEventCategory:
    """Classify the non-episode-specific purpose of one parsed tool call."""
    lowered_name = name.lower()
    if "brp_launch" in lowered_name or _BUILD_OR_LAUNCH.search(command):
        return "builds_and_app_launches"
    if "mcp__brp__" in lowered_name or _BRP_METHOD_NAME.search(command):
        return "other_brp"
    if (lowered_name.rsplit("__", 1)[-1] in {"read", "grep", "glob", "write", "edit", "apply_patch"}
            or _FILE_COMMAND.search(command)):
        return "file_reads_searches_and_edits"
    return "other_tool_calls"


@dataclass(frozen=True)
class NamedCaptureView:
    name: str


@dataclass(frozen=True)
class AdHocCaptureView:
    pass


CaptureView = NamedCaptureView | AdHocCaptureView


@dataclass(frozen=True)
class SelectedCaptureTarget:
    selector: str


@dataclass(frozen=True)
class UnspecifiedCaptureTarget:
    pass


CaptureTarget = SelectedCaptureTarget | UnspecifiedCaptureTarget


@dataclass(frozen=True)
class MeasuredFrameTime:
    milliseconds: float


@dataclass(frozen=True)
class UnavailableFrameTime:
    pass


CaptureFrameTime = MeasuredFrameTime | UnavailableFrameTime


@dataclass(frozen=True)
class SuccessfulCapture:
    image_paths: tuple[str, ...]
    view: CaptureView = AdHocCaptureView()
    target: CaptureTarget = UnspecifiedCaptureTarget()
    frame_time: CaptureFrameTime = UnavailableFrameTime()


@dataclass(frozen=True)
class FailedCapture:
    image_paths: tuple[str, ...]
    reason: str
    view: CaptureView = AdHocCaptureView()
    target: CaptureTarget = UnspecifiedCaptureTarget()


CaptureAttempt = SuccessfulCapture | FailedCapture


@dataclass(frozen=True)
class AttemptCountInferredFromImages:
    pass


@dataclass(frozen=True)
class ExactAttemptCountFromOrderedCaptures:
    pass


@dataclass(frozen=True)
class ExactOrderedCaptureAttempts:
    captures: tuple[CaptureAttempt, ...]


AttemptEvidence = AttemptCountInferredFromImages | ExactOrderedCaptureAttempts


@dataclass(frozen=True)
class MeasuredHanaShotDuration:
    milliseconds: float


@dataclass(frozen=True)
class HanaShotDurationUnavailable:
    pass


HanaShotDuration = MeasuredHanaShotDuration | HanaShotDurationUnavailable


@dataclass(frozen=True)
class IdentifiedSession:
    value: str


@dataclass(frozen=True)
class UnidentifiedSession:
    pass


SessionEvidence = IdentifiedSession | UnidentifiedSession


@dataclass(frozen=True)
class SuccessfulInvocation:
    time: datetime
    session: SessionEvidence
    attempts: tuple[CaptureAttempt, ...]
    identity: TimingRecordId
    source_host: str
    invocation_kind: Literal["shot", "views_check", "unknown"] = "unknown"
    raw: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class FailedInvocation:
    time: datetime
    session: SessionEvidence
    attempts: tuple[CaptureAttempt, ...]
    exit_code: int
    reason: str
    identity: TimingRecordId
    source_host: str
    invocation_kind: Literal["shot", "views_check", "unknown"] = "unknown"
    raw: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class OldSuccessInvocation:
    time: datetime
    identity: TimingRecordId
    source_host: str
    invocation_kind: Literal["shot", "views_check", "unknown"] = "unknown"
    raw: dict[str, object] = field(default_factory=dict)


InvocationRecord = SuccessfulInvocation | FailedInvocation | OldSuccessInvocation


@dataclass(frozen=True)
class TimingRecordId:
    source_host: str
    source_path: str
    byte_offset: int


@dataclass(frozen=True)
class AvailableTimingSource:
    path: Path
    source_host: str


@dataclass(frozen=True)
class UnavailableTimingSource:
    pass


TimingSource = AvailableTimingSource | UnavailableTimingSource


@dataclass(frozen=True)
class PersistentScanCache:
    path: Path


@dataclass(frozen=True)
class UncachedScan:
    pass


ScanCache = PersistentScanCache | UncachedScan
NO_TIMING_SOURCE = UnavailableTimingSource()
NO_SCAN_CACHE = UncachedScan()


@dataclass(frozen=True)
class ToolCall:
    start: datetime
    end: datetime
    session_id: str
    transcript_path: str
    agent: Agent
    project: str
    kind: CallKind
    source: str
    command: str = ""
    image_count: int = 0
    project_attribution: ProjectAttribution = "last_path"
    script_path: str = ""
    script_paths: tuple[str, ...] = ()
    cwd: str = ""
    image_paths: tuple[str, ...] = ()
    cited_image_paths: tuple[str, ...] = ()
    result_position: int = 0
    attempt_evidence: AttemptEvidence = AttemptCountInferredFromImages()
    source_host: str = "local"
    hana_shot_duration: HanaShotDuration = HanaShotDurationUnavailable()
    tool_use_id: str = ""


@dataclass(frozen=True)
class TranscriptToolEvent:
    """One tool call retained for episode timeline attribution."""

    start: datetime
    end: datetime
    session_id: str
    transcript_path: str
    agent: Agent
    name: str
    category: ParsedToolEventCategory
    failed: bool
    source_host: str = "local"
    tool_use_id: str = ""
    unfinished: bool = False


PREFILTER = (
    "mcp__brp__", "brp_extras/screenshot", "brp_extras_screenshot", "hana_shot.py shot",
    "grim ", "spectacle ", "screencapture ", "import -window",
    "import -display", "import -screen", "playwright", "browser_take_screenshot",
    "browser_screenshot", "take_screenshot", "world.", "bevy/", "hana/",
)
CODEX_PREFILTER = PREFILTER[:-3]
CLAUDE_CANDIDATE_BYTES = tuple(pattern.encode() for pattern in PREFILTER)
CODEX_CANDIDATE_BYTES = tuple(pattern.encode() for pattern in CODEX_PREFILTER)
RELATED_WRITE = (
    r"(?:\*\*\* (?:Add|Update) File:|cat\s*>{1,2}|tee\s+|\"name\"\s*:\s*\"Write\")" +
    r"[^\n]*(?:rpc|call|invoke|send_request|method|brp\.(?:sh|py)).{0,48}"
    + r"(?:world\.|bevy/|hana/|brp_extras/)"
)
RELATED_WRITE_BYTES = re.compile(RELATED_WRITE.encode())
BRP_SKIPS = (
    "brp_launch", "brp_shutdown", "brp_status", "brp_list", "read_log",
    "delete_logs", "list_logs", "type_guide", "registry_schema", "rpc_discover",
)
SHELL_NAMES = {"Bash", "exec_command", "functions.exec_command", "exec", "functions.exec", "shell_command"}
SHELL_SEPARATORS = {";", "&", "&&", "|", "||", "\n"}
TEXT_PROGRAMS = {"rg", "grep", "cat", "sed", "head", "tail", "find", "echo", "printf", "tee"}
SHELL_HINTS = (
    "brp_extras/", "brp_extras_", "world.", "bevy/", "hana/", "hana_shot.py",
    "playwright", "grim ", "spectacle ", "screencapture ", "import -",
)
HTML_SUFFIXES = {".html", ".htm", ".xhtml"}
NON_SCRIPT_SUFFIXES = {*HTML_SUFFIXES, ".md", ".rst", ".txt", ".rs", ".ron", ".json", ".toml", ".yaml", ".yml", ".log"}
CLAUDE_LINE_HINTS = (*SHELL_HINTS, "mcp__brp__", "browser", "take_screenshot")
CLAUDE_HINT = re.compile(b"|".join(re.escape(hint.encode()) for hint in CLAUDE_LINE_HINTS))
CODEX_HINT = re.compile(b"|".join(re.escape(hint.encode()) for hint in (*CLAUDE_LINE_HINTS, "apply_patch", "Write", "Edit")))
JS_COMMAND = re.compile(r"\bcmd\s*:\s*(\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)")
TOOL_RESULT_ID = re.compile(r'"tool_use_id"\s*:\s*"([^\"]+)"')
HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z_0-9]*)\1")
PNG_PATH = re.compile(r"(?<![A-Za-z0-9_./~:-])[A-Za-z0-9_./~:-]{1,512}\.png\b", re.IGNORECASE)
CITATION_SPACED_PATH = re.compile(r"(?:/|~/)[^\"'<>()[\]{}\r\n]*?\.png\b", re.IGNORECASE)
CODEX_THREAD_SUFFIX = re.compile(r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$", re.IGNORECASE)
TEXT_WRITE = re.compile(r"\.write_text\s*\(\s*(['\"])(.*?)\1", re.DOTALL)
BRP_METHOD = re.compile(r"[\"']?method[\"']?\s*:\s*[\"']([^\"']+)[\"']")
CODE_CALL = re.compile(r"\b(?:rpc|call|invoke|send_request)\s*\(\s*(['\"])([^'\"]+)\1")
SCRIPT_WRITE = re.compile(r"\b(?:cat\s*>{1,2}\s*|tee\s+)([^\s;]+)")
SCRIPT_HEREDOC_WRITE = re.compile(r"\b(?:cat\s*(>>?)\s*|tee\s+(-a\s+)?)([^\s;]+)")
SCREENSHOT_WORD = re.compile(
    r"brp_extras[/_]screenshot|hana_shot\.py\s+shot|\b(?:grim|spectacle|screencapture)\b|" +
    r"\bimport\s+-(?:window|display|screen)\b|\bplaywright\b[^\n;]*\bscreenshot\b",
    re.IGNORECASE,
)
INLINE_IMAGE_DATA = re.compile(r"data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=]+|[A-Za-z0-9+/]{1024,}={0,2}")


def _without_inline_image_data(value: str) -> str:
    return INLINE_IMAGE_DATA.sub("<image data omitted>", value)


def _compact_tool_input(value: object) -> object:
    if isinstance(value, str):
        return _without_inline_image_data(value)
    if isinstance(value, dict):
        return {key: _compact_tool_input(item) for key, item in cast(dict[object, object], value).items()}
    if isinstance(value, list):
        return [_compact_tool_input(item) for item in cast(list[object], value)]
    return value


def _script_bytes(text: str) -> bytes:
    # A transcript can contain half of a surrogate pair. SQLite text cannot.
    return text.encode("utf-8", "surrogatepass")


@dataclass(frozen=True)
class SavedScriptText:
    """The event file has the text. The state file has only this mark."""


@dataclass(frozen=True)
class ReadableScriptText:
    """The event file is open. Read the text only when a command uses the script."""

    db: sqlite3.Connection
    path: str

    def read(self) -> str:
        row = cast(tuple[bytes], self.db.execute("SELECT content FROM scripts WHERE path=?",
                                                 (_script_bytes(self.path),)).fetchone())
        return row[0].decode("utf-8", "surrogatepass")


@dataclass
class RememberedScript:
    text: str | SavedScriptText | ReadableScriptText
    classification_state: Literal["unread", "not_related", "shot", "other"] = "unread"
    source: str = ""
    screenshot_calls: int = 0
    selected_content: dict[tuple[str, ...], str] = field(default_factory=dict)

    def __setstate__(self, state: dict[str, object]) -> None:
        # Older states have the text itself.
        if "content" in state:
            state["text"] = state.pop("content")
        self.__dict__.update(state)

    @property
    def content(self) -> str:
        if isinstance(self.text, SavedScriptText):
            raise ValueError("The event file of the script text is not open")
        if isinstance(self.text, ReadableScriptText):
            self.text = self.text.read()
        return self.text


@dataclass(frozen=True)
class ScriptRun:
    kind: CallKind
    source: str
    path: str
    screenshot_calls: int
    paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScriptInvocation:
    path: str
    arguments: tuple[str, ...]
    cwd: str
    mode: Literal["execute", "source"] = "execute"


@dataclass(frozen=True)
class ShellFunction:
    name: str
    content: str
    start: int
    end: int


class TranscriptScan(list[ToolCall]):
    candidate_file_count: int
    bytes_read: int

    event_records: dict[str, EpisodeEvents]
    invocations: list[InvocationRecord]
    tool_events: list[TranscriptToolEvent]

    def __init__(self, calls: list[ToolCall], candidate_file_count: int, bytes_read: int,
                 invocations: list[InvocationRecord] | None = None,
                 tool_events: Iterable[TranscriptToolEvent] = ()) -> None:
        super().__init__(calls)
        self.candidate_file_count = candidate_file_count
        self.bytes_read = bytes_read
        self.invocations = invocations if invocations is not None else []
        self.event_records = {}
        self.tool_events = list(tool_events)


@dataclass(frozen=True)
class TranscriptEvidence:
    calls: list[ToolCall]
    citations: list[ImageCitation]
    tool_events: list[TranscriptToolEvent] = field(default_factory=list)


@dataclass(frozen=True)
class ImageCitation:
    position: int
    paths: tuple[str, ...]


@dataclass(frozen=True)
class ClaudeToolUseAwaitingResult:
    start: datetime
    session: str
    project: str
    attribution: ProjectAttribution
    kind: CallKind
    source: str
    command: str
    script_path: str
    script_calls: int
    script_paths: tuple[str, ...]
    cwd: str


@dataclass(frozen=True)
class CodexToolUseAwaitingResult:
    start: datetime
    kind: CallKind
    source: str
    command: str
    script_path: str
    script_calls: int
    script_paths: tuple[str, ...]
    cwd: str


@dataclass(frozen=True)
class ScriptWriteAwaitingResult:
    name: str
    value: object
    cwd: str


@dataclass(frozen=True)
class ClaudeToolEventAwaitingResult:
    start: datetime
    session: str
    name: str
    command: str


@dataclass(frozen=True)
class CodexToolEventAwaitingResult:
    start: datetime
    name: str
    command: str


@dataclass
class ClaudeTranscriptProgress:
    pending_uses: dict[str, ClaudeToolUseAwaitingResult] = field(default_factory=dict)
    pending_writes: dict[str, ScriptWriteAwaitingResult] = field(default_factory=dict)
    pending_citations: dict[str, tuple[str, ...]] = field(default_factory=dict)
    pending_tool_events: dict[str, ClaudeToolEventAwaitingResult] = field(default_factory=dict)
    remembered_scripts: dict[str, RememberedScript] = field(default_factory=dict)
    known_cwds: set[str] = field(default_factory=set)
    next_position: int = 0


@dataclass
class CodexTranscriptProgress:
    session: str
    project: str
    attribution: ProjectAttribution = "last_path"
    cwd: str = ""
    pending_uses: dict[str, CodexToolUseAwaitingResult] = field(default_factory=dict)
    pending_citations: dict[str, tuple[str, ...]] = field(default_factory=dict)
    pending_tool_events: dict[str, CodexToolEventAwaitingResult] = field(default_factory=dict)
    remembered_scripts: dict[str, RememberedScript] = field(default_factory=dict)
    next_position: int = 0


TranscriptProgress = ClaudeTranscriptProgress | CodexTranscriptProgress


@dataclass
class CachedTranscriptEvidence:
    agent: Agent
    source_host: str
    device: int
    inode: int
    cursor: int
    observed_size: int
    modified_ns: int
    evidence: TranscriptEvidence
    progress: TranscriptProgress
    candidate: bool


@dataclass
class CachedTimingEvidence:
    device: int
    inode: int
    cursor: int
    observed_size: int
    modified_ns: int
    records: list[InvocationRecord]


@dataclass
class CachedScanEvidence:
    format_version: int
    roots: tuple[str, str]
    files: dict[str, CachedTranscriptEvidence]
    timings: dict[tuple[str, str], CachedTimingEvidence]
    scratchpad_roots: tuple[Path, ...]


CACHE_FORMAT_VERSION = 9


@dataclass(frozen=True)
class LegacyReport:
    has_calls: bool


@dataclass(frozen=True)
class NoCalls:
    agent: Agent
    source_host: str


@dataclass(frozen=True)
class SavedReport:
    agent: Agent
    source_host: str
    evidence: TranscriptEvidence


def _checkpoint_report(entry: CachedTranscriptEvidence) -> NoCalls | SavedReport:
    if not entry.evidence.calls:
        return NoCalls(entry.agent, entry.source_host)
    return SavedReport(entry.agent, entry.source_host, replace(entry.evidence, tool_events=[]))


@dataclass(frozen=True)
class TranscriptCheckpoint:
    device: int
    inode: int
    observed_size: int
    modified_ns: int
    cursor: int
    candidate: bool
    record: str
    signature: tuple[int, int, int, int]
    report: LegacyReport | NoCalls | SavedReport

    def __setstate__(self, state: dict[str, object]) -> None:
        # Older indexes lack the agent and host, even if they include calls.
        if "has_calls" in state:
            state["report"] = LegacyReport(bool(state.pop("has_calls")))
        self.__dict__.update(state)


@dataclass
class ScanIndex:
    format_version: int
    roots: tuple[str, str]
    files: dict[str, TranscriptCheckpoint]
    timings: dict[tuple[str, str], CachedTimingEvidence]
    scratchpad_roots: tuple[Path, ...]


def _record_dir(cache: PersistentScanCache) -> Path:
    return cache.path.with_name(cache.path.name + ".records")


def release_cache_pages(fd: int, length: int = 0) -> None:
    """Let Linux reuse pages after a sequential cache read or write."""
    if sys.platform == "linux":
        try:
            os.posix_fadvise(fd, 0, length, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass


@contextmanager
def scan_lock(directory: Path) -> Generator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "transcript-store.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _time_key(stamp: datetime) -> int:
    utc = stamp.astimezone(timezone.utc)
    return ((utc.toordinal() * 86400 + utc.hour * 3600 + utc.minute * 60 + utc.second)
            * 1_000_000 + utc.microsecond)


def _signature(path: Path) -> tuple[int, int, int, int]:
    state = path.stat()
    events = path.with_suffix(".events").stat()
    return state.st_size, state.st_ctime_ns, events.st_size, events.st_ctime_ns


def _release_large_write(target: BinaryIO) -> None:
    if sys.platform == "linux" and target.tell() >= 1024 * 1024:
        target.flush()
        os.fdatasync(target.fileno())
        release_cache_pages(target.fileno())


class _RecordWriter:
    """Keep parser state separate from the ordered event index and the script texts."""

    def __init__(self, path: Path, db: sqlite3.Connection) -> None:
        self.path: Path = path
        self.db: sqlite3.Connection = db
        self.count: int = 0

    def add(self, event: TranscriptToolEvent) -> None:
        _ = self.db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?)", (
            _time_key(event.start), _time_key(event.end), event.name, event.tool_use_id,
            event.session_id, event.start.isoformat(), event.end.isoformat(),
            event.category, event.failed, event.unfinished,
        ))
        self.count += 1
        if self.count % 50_000 == 0:
            self.flush()

    def flush(self) -> None:
        self.db.commit()
        with self.path.with_suffix(".events").open("rb") as source:
            if sys.platform == "linux":
                os.fdatasync(source.fileno())
            release_cache_pages(source.fileno())

    def open_scripts(self, scripts: dict[str, RememberedScript]) -> None:
        for path, script in scripts.items():
            if isinstance(script.text, SavedScriptText):
                script.text = ReadableScriptText(self.db, path)

    def save_scripts(self, scripts: dict[str, RememberedScript]) -> None:
        """Write only the texts that changed. A text that is not in memory did not change."""
        kept = {_script_bytes(path) for path in scripts}
        saved = cast(list[tuple[bytes]], self.db.execute("SELECT path FROM scripts").fetchall())
        _ = self.db.executemany("DELETE FROM scripts WHERE path=?", [row for row in saved if row[0] not in kept])
        _ = self.db.executemany(
            "INSERT INTO scripts VALUES (?,?) ON CONFLICT(path) DO UPDATE SET content=excluded.content " +
            "WHERE scripts.content<>excluded.content",
            ((_script_bytes(path), _script_bytes(script.text)) for path, script in scripts.items()
             if isinstance(script.text, str)))

    def save(self, entry: CachedTranscriptEvidence) -> TranscriptCheckpoint:
        # Write the texts, then the state. The caller writes the index last. After a stop between
        # these writes, the index signature does not match, and the next run reads the transcript again.
        scripts = entry.progress.remembered_scripts
        self.save_scripts(scripts)
        self.flush()
        marked = {path: replace(script, text=SavedScriptText(), selected_content={})
                  for path, script in scripts.items()}
        with self.path.open("wb") as target:
            pickle.dump(replace(entry, evidence=replace(entry.evidence, tool_events=[]),
                                progress=replace(entry.progress, remembered_scripts=marked)), target, protocol=5)
            _release_large_write(target)
        return TranscriptCheckpoint(entry.device, entry.inode, entry.observed_size, entry.modified_ns,
                                    entry.cursor, entry.candidate, self.path.name,
                                    _signature(self.path), _checkpoint_report(entry))


@contextmanager
def _writer(cache: PersistentScanCache, record: str = "") -> Generator[_RecordWriter]:
    directory = _record_dir(cache)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not record:
        fd, record = tempfile.mkstemp(dir=directory, prefix="record-")
        os.close(fd)
    path = directory / record
    with closing(sqlite3.connect(path.with_suffix(".events"))) as db:
        _ = db.execute("PRAGMA cache_size=-1024")
        _ = db.execute("PRAGMA journal_mode=OFF")
        _ = db.execute("PRAGMA synchronous=OFF")
        _ = db.execute("CREATE TABLE IF NOT EXISTS scripts (path BLOB PRIMARY KEY, content BLOB)")
        if not path.stat().st_size:
            _ = db.executescript("""
                CREATE TABLE events (begin INTEGER, finish INTEGER, name TEXT, tool TEXT,
                    session TEXT, start_text TEXT, end_text TEXT, category TEXT, failed INTEGER, pending INTEGER);
                CREATE INDEX timeline ON events(session, begin, finish, name, tool);
                CREATE INDEX pending_results ON events(pending) WHERE pending=1;
            """)
        else:
            _ = db.execute("DELETE FROM events WHERE pending=1")
        yield _RecordWriter(path, db)


class _StoredEvent(NamedTuple):
    begin: int
    finish: int
    event: TranscriptToolEvent


@dataclass(frozen=True)
class EpisodeEvents:
    path: Path
    transcript: str
    agent: Agent
    host: str

    @property
    def signature(self) -> tuple[int, int, int, int]:
        return _signature(self.path)

    @contextmanager
    def windows(self) -> Generator[RecordWindows]:
        """Read SQLite once. Keep only one record's ordered blocks for overlapping splits."""
        with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, dir=str(self.path.parent)) as spool:
            yield RecordWindows(self._read("", ()), spool)

    def between(self, session: str, start: datetime, end: datetime) -> Iterator[TranscriptToolEvent]:
        condition = "WHERE session=? AND begin<? AND (finish>? OR pending=1)"
        for row in self._read(condition, (session, _time_key(end), _time_key(start))):
            yield row.event

    def all_events(self) -> Iterator[TranscriptToolEvent]:
        for row in self._read("", ()):
            yield row.event

    def _read(self, condition: str, params: tuple[object, ...]) -> Iterator[_StoredEvent]:
        path = self.path.with_suffix(".events")
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            query = ("SELECT begin,finish,start_text,end_text,session,name,category,failed,tool,pending FROM events "
                     + condition + " ORDER BY session,begin,finish,name,tool")
            rows = cast(Iterable[tuple[int, int, str, str, str, str, ParsedToolEventCategory, int, str, int]],
                        db.execute(query, params))
            for begin, finish, start, end, session, name, category, failed, tool, pending in rows:
                event = TranscriptToolEvent(datetime.fromisoformat(start), datetime.fromisoformat(end),
                                            session, self.transcript, self.agent, name, category, bool(failed),
                                            self.host, tool, bool(pending))
                yield _StoredEvent(begin, finish, event)
        with path.open("rb") as source:
            release_cache_pages(source.fileno())


@dataclass(frozen=True)
class _EventBlock:
    first: int
    latest_end: int
    offset: int


class RecordWindows:
    """Index bounded blocks by session. A pending event can affect every later window."""

    def __init__(self, events: Iterator[_StoredEvent], spool: tempfile.SpooledTemporaryFile[bytes]) -> None:
        self.spool: tempfile.SpooledTemporaryFile[bytes] = spool
        self.sessions: dict[str, list[_EventBlock]] = {}
        for session, group in groupby(events, key=lambda row: row.event.session_id):
            blocks = self.sessions[session] = []
            for batch in batched(group, 512):
                latest = max(sys.maxsize if row.event.unfinished else row.finish for row in batch)
                blocks.append(_EventBlock(batch[0].begin, latest, spool.tell()))
                pickle.dump(batch, spool, protocol=5)

    def between(self, session: str, start: datetime, end: datetime) -> Iterator[TranscriptToolEvent]:
        lower, upper = _time_key(start), _time_key(end)
        for block in self.sessions.get(session, ()):
            if block.first >= upper:
                break
            if block.latest_end <= lower:
                continue
            _ = self.spool.seek(block.offset)
            batch = cast(tuple[_StoredEvent, ...], pickle.load(self.spool))
            for row in batch:
                if row.begin >= upper:
                    return
                if row.event.unfinished or row.finish > lower:
                    yield row.event


def _restore(path: Path) -> CachedTranscriptEvidence:
    with path.open("rb") as source:
        entry = cast(CachedTranscriptEvidence, pickle.load(source))
        release_cache_pages(source.fileno())
        return entry


class _LegacyReader(Protocol):
    dispatch: dict[int, Callable[[_LegacyReader], None]]
    memo: dict[int, object]
    stack: list[object]

    def load(self) -> object: ...


class _BlockMemo(dict[int, object]):
    """Keep the pickle slot numbers when we release a block of objects."""

    block_size: int = 100_000
    count: int = 0

    def __init__(self, shared: set[int]) -> None:
        super().__init__()
        self.shared: set[int] = shared
        self.retained: dict[int, object] = {}

    @override
    def __len__(self) -> int:
        return self.count

    @override
    def __setitem__(self, key: int, value: object) -> None:
        if key != self.count:
            raise pickle.UnpicklingError("Expected consecutive memo slots")
        if key % self.block_size == 0:
            self.clear()
            self.update(self.retained)
        if key in self.shared:
            self.retained[key] = value
        super().__setitem__(key, value)
        self.count += 1


def _migrate(cache: PersistentScanCache, source: BinaryIO) -> ScanIndex:
    # Protocols 4 and 5 use MEMOIZE. Find references across blocks before we release any objects.
    shared: set[int] = set()
    count = 0
    interval = 16 * 1024 * 1024
    next_release = interval
    for opcode, arg, position in pickletools.genops(source):
        if position is not None and position >= next_release:
            release_cache_pages(source.fileno(), position)
            next_release = position + interval
        if opcode.name == "MEMOIZE":
            count += 1
        elif opcode.name in ("BINGET", "LONG_BINGET") and isinstance(arg, int):
            if arg // _BlockMemo.block_size < (count - 1) // _BlockMemo.block_size:
                shared.add(arg)
    release_cache_pages(source.fileno())
    _ = source.seek(0)
    # The C reader keeps all objects. The Python reader lets us replace each completed transcript.
    reader = cast(Callable[[BinaryIO], _LegacyReader], getattr(pickle, "_Unpickler"))(source)
    reader.memo = _BlockMemo(shared)
    build = reader.dispatch[pickle.BUILD[0]]

    next_release = interval
    records = ExitStack()
    writers: list[_RecordWriter] = []

    def writer() -> _RecordWriter:
        if not writers:
            writers.append(records.enter_context(_writer(cache)))
        return writers[0]

    def finish(state: _LegacyReader) -> None:
        nonlocal next_release
        build(state)
        entry = state.stack[-1]
        if isinstance(entry, CachedTranscriptEvidence):
            _refresh_script_uses(entry)
            state.stack[-1] = writer().save(entry)
            records.close()
            writers.clear()
            position = source.tell()
            if position >= next_release:
                release_cache_pages(source.fileno(), position)
                next_release = position + interval

    def append_batch(state: _LegacyReader, *, opcode: int) -> None:
        original[opcode](state)
        batch = state.stack[-1]
        if isinstance(batch, list) and batch and isinstance(batch[0], TranscriptToolEvent):
            for event in cast(list[TranscriptToolEvent], batch):
                writer().add(event)
            batch.clear()

    original = reader.dispatch
    reader.dispatch = {**original, pickle.BUILD[0]: finish,
                       pickle.APPEND[0]: partial(append_batch, opcode=pickle.APPEND[0]),
                       pickle.APPENDS[0]: partial(append_batch, opcode=pickle.APPENDS[0])}
    with records:
        legacy = reader.load()
    release_cache_pages(source.fileno())
    if not isinstance(legacy, CachedScanEvidence) or legacy.format_version != 7:
        raise pickle.UnpicklingError("Unknown transcript cache")
    files = cast(dict[str, TranscriptCheckpoint], cast(object, legacy.files))
    return ScanIndex(CACHE_FORMAT_VERSION, legacy.roots, files, legacy.timings,
                     getattr(legacy, "scratchpad_roots", DEFAULT_SCRATCHPAD_ROOTS))


def _load_cache(cache: PersistentScanCache, roots: tuple[str, str],
                scratchpad_roots: tuple[Path, ...]) -> ScanIndex:
    try:
        with cache.path.open("rb") as source:
            legacy = b"CachedScanEvidence" in source.peek(128)[:128]
            value = _migrate(cache, source) if legacy else cast(object, pickle.load(source))
            release_cache_pages(source.fileno())
        if (isinstance(value, ScanIndex) and value.format_version == CACHE_FORMAT_VERSION
                and value.roots == roots and value.scratchpad_roots == scratchpad_roots):
            if legacy:
                _save_cache(cache, value)
            return value
    except (EOFError, pickle.UnpicklingError, ValueError, AttributeError, ImportError, IndexError, FileNotFoundError):
        pass
    return ScanIndex(CACHE_FORMAT_VERSION, roots, {}, {}, scratchpad_roots)


def _save_cache(cache: PersistentScanCache, evidence: ScanIndex) -> None:
    cache.path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=f".{cache.path.name}.", dir=cache.path.parent)
    try:
        with os.fdopen(descriptor, "wb") as target:
            pickle.dump(evidence, target, protocol=pickle.HIGHEST_PROTOCOL)
            _release_large_write(target)
        os.replace(name, cache.path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _object(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return cast(dict[str, object], value)
    return {}


def _items(value: object) -> list[object]:
    if isinstance(value, list):
        return cast(list[object], value)
    return []


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def _stamp(value: object) -> datetime | None:
    stamp = _string(value)
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None


def _invocation_record(value: object, identity: TimingRecordId) -> InvocationRecord | None:
    record = _object(value)
    stamp = _stamp(record.get("time"))
    if stamp is None:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    status = record.get("status")
    source_host = identity.source_host
    kind_value = record.get("invocation_kind")
    kind: Literal["shot", "views_check", "unknown"] = (
        kind_value if kind_value in ("shot", "views_check") else "unknown"
    )
    if status is None:
        return OldSuccessInvocation(stamp, identity, source_host, kind, record)
    raw_session = _object(record.get("session"))
    if raw_session.get("state") == "present" and isinstance(raw_session.get("value"), str):
        session: SessionEvidence = IdentifiedSession(_string(raw_session.get("value")))
    elif raw_session.get("state") == "absent":
        session = UnidentifiedSession()
    else:
        return None
    raw_attempts = record.get("attempts")
    if not isinstance(raw_attempts, list):
        return None
    attempts: list[CaptureAttempt] = []
    for raw_attempt in cast(list[object], raw_attempts):
        attempt = _object(raw_attempt)
        view_value = attempt.get("view")
        view: CaptureView = NamedCaptureView(view_value) if isinstance(view_value, str) else AdHocCaptureView()
        raw_paths = attempt.get("image_paths")
        if not isinstance(raw_paths, list):
            return None
        path_items = cast(list[object], raw_paths)
        if not all(isinstance(path, str) for path in path_items):
            return None
        paths = tuple(cast(list[str], path_items))
        if attempt.get("status") == "success":
            target_value = attempt.get("target")
            target: CaptureTarget = (SelectedCaptureTarget(target_value)
                                     if isinstance(target_value, str) else UnspecifiedCaptureTarget())
            frame_value = attempt.get("frame_ms")
            frame: CaptureFrameTime = (MeasuredFrameTime(float(frame_value))
                                       if isinstance(frame_value, (int, float)) and not isinstance(frame_value, bool)
                                       else UnavailableFrameTime())
            attempts.append(SuccessfulCapture(paths, view, target, frame))
        elif attempt.get("status") == "failure" and isinstance(attempt.get("failure_reason"), str):
            target_value = attempt.get("target")
            target = (SelectedCaptureTarget(target_value)
                      if isinstance(target_value, str) else UnspecifiedCaptureTarget())
            attempts.append(FailedCapture(paths, _string(attempt.get("failure_reason")), view, target))
        else:
            return None
    if status == "success" and record.get("exit_code") == 0:
        return SuccessfulInvocation(stamp, session, tuple(attempts), identity, source_host, kind, record)
    exit_code = record.get("exit_code")
    reason = record.get("failure_reason")
    if status == "failure" and isinstance(exit_code, int) and not isinstance(exit_code, bool) and (
        isinstance(reason, str)
    ):
        return FailedInvocation(stamp, session, tuple(attempts), exit_code, reason, identity, source_host, kind, record)
    return None


def _timing_invocations(path: Path, source_host: str = "local", start: int = 0) -> tuple[list[InvocationRecord], int, int]:
    if not path.exists():
        return [], start, 0
    records: list[InvocationRecord] = []
    with open_transcript(path) as source:
        _ = source.seek(start)
        while line := source.readline():
            if not line.endswith(b"\n"):
                _ = source.seek(-len(line), os.SEEK_CUR)
                break
            position = source.tell() - len(line)
            try:
                raw = cast(object, json.loads(line))
            except json.JSONDecodeError:
                continue
            record = _invocation_record(raw, TimingRecordId(source_host, str(path), position))
            if record is not None:
                records.append(record)
        cursor = source.tell()
    return records, cursor, path.stat().st_size - start


def _recorded_calls(calls: list[ToolCall], records: list[InvocationRecord]) -> list[ToolCall]:
    updated = calls.copy()
    shot_calls = {index for index, call in enumerate(calls) if call.source == "hana_shot" and call.kind == "shot"}
    by_session: dict[str, set[int]] = {}
    for index in shot_calls:
        by_session.setdefault(calls[index].session_id, set()).add(index)
    matched: dict[int, list[SuccessfulInvocation | FailedInvocation]] = {}
    for record in sorted(records, key=lambda item: item.time):
        if isinstance(record, OldSuccessInvocation) or record.invocation_kind == "views_check":
            continue
        pool = ({index for index in shot_calls if calls[index].source_host == record.source_host}
                if isinstance(record.session, UnidentifiedSession)
                else by_session.get(record.session.value, set()))
        candidates = [index for index in pool if (
            calls[index].source_host == record.source_host and
            calls[index].start - timedelta(seconds=10) <= record.time <= calls[index].end + timedelta(seconds=10)
        )]
        if not candidates or isinstance(record.session, UnidentifiedSession) and len(candidates) != 1:
            continue
        index = min(candidates, key=lambda candidate: abs((calls[candidate].end - record.time).total_seconds()))
        matched.setdefault(index, []).append(record)
    for index, call_records in matched.items():
        call = updated[index]
        attempts = tuple(attempt for record in call_records for attempt in record.attempts)
        paths = tuple(dict.fromkeys((*call.image_paths, *(path for attempt in attempts for path in attempt.image_paths))))
        earlier = call.attempt_evidence.captures if isinstance(call.attempt_evidence, ExactOrderedCaptureAttempts) else ()
        duration_values: list[float] = []
        for record in call_records:
            duration_value = record.raw.get("total_ms")
            if (not isinstance(record, SuccessfulInvocation) or len(record.attempts) != 1
                    or not isinstance(duration_value, (int, float)) or isinstance(duration_value, bool)
                    or not math.isfinite(float(duration_value)) or float(duration_value) < 0):
                duration_values = []
                break
            duration_values.append(float(duration_value))
        duration: HanaShotDuration = (MeasuredHanaShotDuration(sum(duration_values))
                                      if duration_values else HanaShotDurationUnavailable())
        updated[index] = replace(
            call, image_paths=paths,
            attempt_evidence=ExactOrderedCaptureAttempts((*earlier, *attempts)),
            hana_shot_duration=duration,
        )
    return updated


def _candidate_files(root: Path) -> list[Path]:
    if not root.exists():
        return []
    args = ["rg", "-l", "-0", "--no-ignore", "--hidden", "--glob", "*.jsonl"]
    for pattern in PREFILTER:
        args.extend(("-F", "-e", pattern))
    result = subprocess.run([*args, str(root)], capture_output=True, check=False)
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr.decode(errors="replace"))
    return [Path(name.decode(errors="replace")) for name in result.stdout.split(b"\0") if name] + [
        path for path in transcript_paths(root) if path.suffix == ".zst" and _whole_file_candidate(path, "Claude")]


def _codex_candidate_files(root: Path) -> list[Path]:
    if not root.exists():
        return []
    args = ["rg", "-l", "-0", "--no-ignore", "--hidden", "--glob", "*.jsonl"]
    for pattern in CODEX_PREFILTER:
        args.extend(("-F", "-e", pattern))
    direct = subprocess.run([*args, str(root)], capture_output=True, check=False)
    related = subprocess.run(
        ["rg", "-l", "-0", "--pcre2", "--no-ignore", "--hidden", "--glob", "*.jsonl", "-e", RELATED_WRITE, str(root)],
        capture_output=True, check=False,
    )
    for result in (direct, related):
        if result.returncode not in (0, 1):
            raise RuntimeError(result.stderr.decode(errors="replace"))
    names = set(direct.stdout.split(b"\0")) | set(related.stdout.split(b"\0"))
    return [Path(name.decode(errors="replace")) for name in names if name] + [
        path for path in transcript_paths(root) if path.suffix == ".zst" and _whole_file_candidate(path, "Codex")]


def _claude_encoded(path: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def _scratchpad_project(cwd: str, known_cwds: set[str],
                        scratchpad_roots: tuple[Path, ...]) -> tuple[str, ProjectAttribution]:
    for root in scratchpad_roots:
        try:
            parts = Path(cwd).relative_to(root).parts
        except ValueError:
            continue
        if len(parts) < 3 or not parts[0].startswith("claude-") or parts[0] == "claude-":
            continue
        encoded = parts[1]
        if not encoded.startswith("-") or "scratchpad" not in parts[2:]:
            continue
        same_session = [name for name in known_cwds if _claude_encoded(Path(name)) == encoded]
        if same_session:
            project, _ = _repository_project(max(same_session, key=len))
            return project, "scratchpad"
        frontier = [Path("/")]
        best = Path("/")
        while frontier:
            path = frontier.pop()
            prefix = _claude_encoded(path)
            if len(prefix) > len(_claude_encoded(best)):
                best = path
            if prefix == encoded:
                project, _ = _repository_project(str(path))
                return project, "scratchpad"
            if not encoded.startswith(("" if path == Path("/") else prefix) + "-"):
                continue
            try:
                children = path.iterdir()
                frontier.extend(child for child in children if child.is_dir()
                                and encoded.startswith(_claude_encoded(child)))
            except OSError:
                continue
        remainder = encoded[len(_claude_encoded(best)):].strip("-")
        if remainder and best != Path("/"):
            parent_project, parent_attribution = _repository_project(str(best))
            if parent_attribution == "repository":
                return (parent_project + "-" + remainder, "scratchpad_target_missing")
        return (remainder or best.name, "scratchpad_target_missing")
    return "", "last_path"


def _project(cwd: str, cache: dict[str, tuple[str, ProjectAttribution]],
             known_cwds: set[str] | None = None, *,
             scratchpad_roots: tuple[Path, ...]) -> tuple[str, ProjectAttribution]:
    if cwd in cache:
        return cache[cwd]
    scratchpad = _scratchpad_project(cwd, known_cwds or set(), scratchpad_roots)
    if scratchpad[0]:
        cache[cwd] = scratchpad
        return cache[cwd]
    cache[cwd] = _repository_project(cwd)
    return cache[cwd]


def _repository_project(cwd: str) -> tuple[str, ProjectAttribution]:
    original = Path(cwd).expanduser()
    current = original
    while not current.exists() and current != current.parent:
        current = current.parent
    if current.exists():
        result = subprocess.run(
            ["git", "-C", str(current), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True, text=True, check=False,
        )
        if result.returncode == 0:
            common_dir = Path(result.stdout.strip()).resolve()
            repo = common_dir.parent if common_dir.name == ".git" else current
            return repo.name, "repository"
    return original.name or "unknown", "last_path"


def _exec_shell_commands(value: str) -> str:
    if "tools.exec_command" not in value:
        return ""
    commands: list[str] = []
    for match in JS_COMMAND.finditer(value):
        literal = match.group(1)
        if literal.startswith('"'):
            try:
                commands.append(_string(cast(object, json.loads(literal))))
            except json.JSONDecodeError:
                continue
        elif literal.startswith("'"):
            commands.append(literal[1:-1].replace("\\'", "'"))
        else:
            commands.append(literal[1:-1].replace("\\`", "`"))
    return "\n".join(commands)


def _shell_command(name: str, value: object) -> str:
    if name not in SHELL_NAMES:
        return ""
    if isinstance(value, str):
        return _exec_shell_commands(value) if name in {"exec", "functions.exec"} else value
    data = _object(value)
    command = _string(data.get("command")) or _string(data.get("cmd"))
    if command:
        return command
    # Codex's exec wrapper places shell commands inside its JavaScript input.
    nested = _string(data.get("input"))
    return _exec_shell_commands(nested) if name in {"exec", "functions.exec"} else nested


def _without_heredoc_bodies(command: str) -> str:
    if "<<" not in command:
        return command
    lines = command.splitlines(keepends=True)
    kept: list[str] = []
    delimiter = ""
    for line in lines:
        if delimiter:
            if line.strip() == delimiter:
                delimiter = ""
            else:
                continue
            continue
        kept.append(line)
        match = HEREDOC.search(line)
        if match:
            delimiter = match.group(2)
    return "".join(kept)


def _heredoc_executions(command: str) -> list[tuple[str, str]]:
    if "<<" not in command:
        return []
    lines = command.splitlines(keepends=True)
    executions: list[tuple[str, str]] = []
    for index, line in enumerate(lines):
        marker = HEREDOC.search(line)
        if marker is None:
            continue
        end = index + 1
        while end < len(lines) and lines[end].strip() != marker.group(2):
            end += 1
        if end == len(lines):
            continue
        opener = line[:marker.start()]
        body = "".join(lines[index + 1:end])
        opener_segments = _shell_segments(opener)
        program, _ = _program(opener_segments[-1]) if opener_segments else ("", [])
        if program in {"python", "python3", "python3.13"} or program.endswith((".py", "/python", "/python3")) or program.startswith("$") and "-" in opener_segments[-1]:
            executions.append(("python", body))
        elif program in {"bash", "sh", "zsh", "ssh"}:
            executions.append(("shell", body))
        elif program in {"cat", "tee"}:
            written = SCRIPT_WRITE.search(opener)
            if written is not None:
                path = written.group(1)
                rest = "".join(lines[end + 1:])
                script_name = Path(path).name
                run = re.search(
                    r"(?:^|[;&\n])\s*(?:(?:uv\s+run\s+(?:--with\s+\S+\s+)*)?"
                    + r"(?:[^\s;]*python(?:3(?:\.\d+)?)?|bash|sh|zsh|[^\s;]*py\d*\.sh)\s+(?:-[A-Za-z]+\s+)*)?"
                    + r"(?:[^\s;]*/)?" + re.escape(script_name) + r"(?:\s|$)", rest,
                )
                if run is not None:
                    executions.append(("python" if script_name.endswith(".py") else "shell", body))
                elif script_name.endswith(".py"):
                    stem = re.escape(Path(script_name).stem)
                    for imported in re.finditer(r"\bfrom\s+" + stem + r"\s+import\s+([A-Za-z_][A-Za-z_0-9]*)", rest):
                        function = imported.group(1)
                        if re.search(r"\bdef\s+" + function + r"\s*\(", body) and re.search(r"\b" + function + r"\s*\(", rest[imported.end():]):
                            executions.append(("python", body))
                            break
    return executions


def _skipped_brp_method(method: str) -> bool:
    normalized = method.replace("/", "_").replace(".", "_")
    if normalized.startswith("brp_extras_"):
        normalized = "brp_" + normalized.removeprefix("brp_extras_")
    return any(skip in normalized for skip in BRP_SKIPS)


def _shell_segments(command: str) -> list[list[str]]:
    shell_text = _without_heredoc_bodies(command).replace("\\\n", " ")
    lexer = shlex.shlex(shell_text, posix=True, punctuation_chars=";&|\n{}()")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    segments: list[list[str]] = []
    segment: list[str] = []
    try:
        for token in lexer:
            if token in SHELL_SEPARATORS or all(character in ";&|{}()" for character in token):
                if segment:
                    segments.append(segment)
                segment = []
            else:
                segment.append(token)
    except ValueError:
        return []
    if segment:
        segments.append(segment)
    return segments


def _backtick_commands(command: str) -> list[str]:
    nested: list[str] = []
    start = -1
    single_quoted = False
    escaped = False
    shell_text = _without_heredoc_bodies(command)
    for index, character in enumerate(shell_text):
        if escaped:
            escaped = False
        elif character == "\\":
            escaped = True
        elif character == "'":
            single_quoted = not single_quoted
        elif character == "`" and not single_quoted:
            if start < 0:
                start = index + 1
            else:
                nested.append(shell_text[start:index])
                start = -1
    return nested


def _program(tokens: list[str]) -> tuple[str, list[str]]:
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in {"do", "then", "else", "elif", "!", "time", "command", "exec", "env"}:
            index += 1
        elif token == "nice":
            index += 1
            if index < len(tokens) and tokens[index] in {"-n", "--adjustment"}:
                index += 2
            elif index < len(tokens) and re.fullmatch(r"-[0-9]+", tokens[index]):
                index += 1
        elif token == "timeout":
            index += 1
            while index < len(tokens) and tokens[index].startswith("-"):
                index += 1
            if index < len(tokens):
                index += 1
        elif re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*=.*", token):
            index += 1
        else:
            break
    if index >= len(tokens):
        return "", []
    name = Path(tokens[index]).name
    if name == "uv" and index + 2 < len(tokens) and tokens[index + 1] == "run":
        index += 2
        name = Path(tokens[index]).name
    return name, tokens[index:]


def _method_result(method: str, command: str) -> tuple[CallKind, str, str] | None:
    if method in {"brp_extras/screenshot", "brp_extras_screenshot"}:
        return ("shot", "bash_brp", command)
    if method and not _skipped_brp_method(method):
        return ("other", "bash_brp", command)
    return None


def _code_result(code: str, command: str) -> tuple[CallKind, str, str] | None:
    methods = [match.group(1) for match in BRP_METHOD.finditer(code)]
    methods.extend(match.group(2) for match in CODE_CALL.finditer(code))
    if "brp_extras/screenshot" in methods or "brp_extras_screenshot" in methods:
        return ("shot", "bash_brp", command)
    return next((found for method in methods if (found := _method_result(method, command)) is not None), None)


def _assigned_request_results(command: str) -> list[tuple[CallKind, str, str]]:
    results: list[tuple[CallKind, str, str]] = []
    for assigned in re.finditer(r"\b([A-Za-z_][A-Za-z_0-9]*)=(['\"])(.*?)\2", command, re.DOTALL):
        name = assigned.group(1)
        sent = re.search(r"\bcurl\b[\s\S]*?(?:-d|--data(?:-raw)?)\s+[\"']?\$" + name + r"\b", command[assigned.end():])
        if sent is None:
            continue
        for method in BRP_METHOD.finditer(assigned.group(3)):
            found = _method_result(method.group(1), command)
            if found is not None:
                results.append(found)
    return results


def _shell_classification(command: str) -> tuple[CallKind, str, str] | None:
    candidates = _assigned_request_results(command) if "curl" in command and "method" in command else []
    for language, body in _heredoc_executions(command):
        found = _code_result(body, command) if language == "python" else _shell_classification(body)
        if found is not None:
            candidates.append((found[0], found[1], command))
    if "`" in command:
        for inner in _backtick_commands(command):
            found = _shell_classification(inner)
            if found is not None:
                candidates.append((found[0], found[1], command))
    for tokens in _shell_segments(command):
        program, arguments = _program(tokens)
        if not program or program in TEXT_PROGRAMS or program == "cd":
            continue
        runner = program in {"python", "python3", "curl", "bash", "sh", "zsh", "ssh"} or program.endswith((".py", ".sh"))
        joined = " ".join(arguments)
        if program in {"bash", "sh", "zsh"} and "-c" in arguments:
            code_index = arguments.index("-c") + 1
            if code_index < len(arguments):
                found = _shell_classification(arguments[code_index])
                if found is not None:
                    candidates.append((found[0], found[1], command))
        if program in {"bash", "sh", "zsh"} and len(arguments) > 2:
            for argument in arguments[2:]:
                if re.match(r"(?:rpc|curl|python\d*|bash|\$[A-Za-z_])\s", argument):
                    found = _shell_classification(argument)
                    if found is not None:
                        candidates.append((found[0], found[1], command))
        if program == "ssh" and len(arguments) > 2:
            found = _shell_classification(arguments[-1])
            if found is not None:
                candidates.append((found[0], found[1], command))
        if runner and any("hana_shot.py" in token and index + 1 < len(arguments) and arguments[index + 1] == "shot"
                          for index, token in enumerate(arguments)):
            candidates.append(("shot", "hana_shot", command))
        if runner:
            if "method" in joined:
                for method in BRP_METHOD.finditer(joined):
                    found = _method_result(method.group(1), command)
                    if found is not None:
                        candidates.append(found)
            if program in {"python", "python3"} or program.endswith(".py") or "-c" in arguments:
                code = arguments[arguments.index("-c") + 1] if "-c" in arguments and arguments.index("-c") + 1 < len(arguments) else ""
                found = _code_result(code, command)
                if found is not None:
                    candidates.append(found)
        for token in arguments[1:]:
            if re.fullmatch(r"(?:brp_extras[/_][A-Za-z_]+|world\.[A-Za-z_]+|bevy/[A-Za-z_]+|hana/[A-Za-z_]+)", token):
                found = _method_result(token, command)
                if found is not None:
                    candidates.append(found)
        if program in {"grim", "spectacle", "screencapture"}:
            candidates.append(("shot", program, command))
        if program == "import" and any(flag in arguments for flag in ("-window", "-display", "-screen")):
            candidates.append(("shot", "import", command))
        if program in {"playwright", "npx", "python", "python3"} and "playwright" in joined.lower():
            if "screenshot" in joined.lower():
                candidates.append(("shot", "browser", command))
            if any(action in joined.lower() for action in ("navigate", "click", "fill", "hover", "press", "scroll", "snapshot")):
                candidates.append(("other", "browser", command))
    return max(candidates, key=lambda found: (found[0] == "shot", found[1] == "hana_shot"), default=None)


def _classify(name: str, value: object) -> tuple[CallKind, str, str] | None:
    command = _shell_command(name, value)
    if command and any(hint in command for hint in SHELL_HINTS):
        classified = _shell_classification(command)
        if classified is not None:
            return classified
    if name == "mcp__brp__brp_extras_screenshot":
        return ("shot", "mcp_brp", command)
    if name.startswith("mcp__brp__"):
        if any(skip in name for skip in BRP_SKIPS):
            return None
        return ("other", "brp", command)
    lower_name = name.lower()
    if "playwright" in lower_name or "browser" in lower_name:
        if "screenshot" in lower_name:
            return ("shot", "browser", command)
        if any(part in lower_name for part in ("navigate", "click", "type", "fill", "hover", "press", "scroll", "snapshot")):
            return ("other", "browser", command)
    return None


def _script_path(path: str, cwd: str) -> str:
    expanded = os.path.expanduser(path.strip("\"'"))
    return os.path.normpath(expanded if os.path.isabs(expanded) else os.path.join(cwd, expanded))


def _remember(path: str, content: str, scripts: dict[str, RememberedScript]) -> None:
    if Path(path).suffix.lower() in NON_SCRIPT_SUFFIXES:
        _ = scripts.pop(path, None)
        return
    content = _without_inline_image_data(content)
    old = scripts.get(path)
    if old is not None and old.source:
        previous_calls = tuple(line for line in old.content.splitlines() if any(hint in line for hint in SHELL_HINTS))
        current_calls = tuple(line for line in content.splitlines() if any(hint in line for hint in SHELL_HINTS))
        if previous_calls and previous_calls == current_calls:
            scripts[path] = RememberedScript(content, source=old.source)
            return
    if path.endswith(".py"):
        direct = _code_result(content, content)
    else:
        direct = _shell_classification(content) if any(hint in content for hint in SHELL_HINTS) else None
    names = (Path(name).name for name in scripts if name != path)
    if direct is not None or any(name in content for name in names):
        scripts[path] = RememberedScript(content, source=direct[1] if direct is not None else "")
    else:
        _ = scripts.pop(path, None)


def _heredoc_writes(command: str, cwd: str) -> list[tuple[str, str, bool]]:
    lines = command.splitlines(keepends=True)
    writes: list[tuple[str, str, bool]] = []
    current = cwd
    index = 0
    while index < len(lines):
        line = lines[index]
        marker = HEREDOC.search(line)
        prefix = line[:marker.start()] if marker else line
        for tokens in _shell_segments(prefix):
            program, arguments = _program(tokens)
            if program == "cd" and len(arguments) > 1:
                current = _script_path(arguments[1], current)
        if marker is None:
            index += 1
            continue
        target = SCRIPT_HEREDOC_WRITE.search(line[:marker.start()])
        if target is None:
            index += 1
            continue
        end = index + 1
        while end < len(lines) and lines[end].strip() != marker.group(2):
            end += 1
        if end == len(lines):
            index += 1
            continue
        path = _script_path(target.group(3), current)
        writes.append((path, "".join(lines[index + 1:end]), target.group(1) == ">>" or bool(target.group(2))))
        index = end + 1
    return writes


def _patch_changes(patch: str, cwd: str, scripts: dict[str, RememberedScript]) -> None:
    lines = patch.splitlines(keepends=True)
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        if not line.startswith(("*** Add File: ", "*** Update File: ", "*** Delete File: ")):
            index += 1
            continue
        action, raw_path = line[4:].split(": ", 1)
        path = _script_path(raw_path, cwd)
        index += 1
        body: list[str] = []
        while index < len(lines) and not lines[index].startswith("*** "):
            body.append(lines[index])
            index += 1
        if action == "Delete File":
            _ = scripts.pop(path, None)
        elif action == "Add File":
            _remember(path, "".join(part[1:] for part in body if part.startswith("+")), scripts)
        elif action == "Update File":
            old = scripts.get(path)
            content = old.content if old is not None else ""
            before: list[str] = []
            after: list[str] = []
            for part in [*body, "@@\n"]:
                if part.startswith("@@"):
                    if before:
                        previous = "".join(before)
                        replacement = "".join(after)
                        content = content.replace(previous, replacement, 1) if previous in content else content + replacement
                    before, after = [], []
                elif part.startswith("-"):
                    before.append(part[1:])
                elif part.startswith("+"):
                    after.append(part[1:])
                elif part.startswith(" "):
                    before.append(part[1:])
                    after.append(part[1:])
            _remember(path, content, scripts)


def _script_write_may_matter(name: str, value: object, cwd: str,
                             scripts: dict[str, RememberedScript]) -> bool:
    data = _object(value)
    path = _script_path(_string(data.get("file_path")), cwd)
    if name == "Edit":
        return path in scripts
    if name != "Write" or Path(path).suffix.lower() in NON_SCRIPT_SUFFIXES:
        return False
    if path in scripts:
        return True
    content = _string(data.get("content"))
    return any(hint in content for hint in SHELL_HINTS) or any(Path(saved).name in content for saved in scripts)


def _remember_tool(name: str, value: object, cwd: str, scripts: dict[str, RememberedScript]) -> None:
    data = _object(value)
    if name == "Write":
        path = _string(data.get("file_path"))
        if path:
            _remember(_script_path(path, cwd), _string(data.get("content")), scripts)
    elif name == "Edit":
        path = _script_path(_string(data.get("file_path")), cwd)
        previous = scripts.get(path)
        if previous is not None:
            old = _string(data.get("old_string"))
            new = _string(data.get("new_string"))
            content = previous.content.replace(old, new) if data.get("replace_all") else previous.content.replace(old, new, 1)
            _remember(path, content, scripts)
    elif name.endswith("apply_patch"):
        patch = _string(data.get("input")) if data else _string(value)
        if patch:
            _patch_changes(patch, cwd, scripts)
    else:
        command = _shell_command(name, value)
        if not command or "<<" not in command and "rm" not in command:
            return
        if "<<" in command:
            for path, body, append in _heredoc_writes(command, cwd):
                prior = scripts.get(path)
                _remember(path, (prior.content if prior is not None else "") + body if append else body, scripts)
        if "rm" not in command:
            return
        current = cwd
        for tokens in _shell_segments(command):
            program, arguments = _program(tokens)
            if program == "cd" and len(arguments) > 1:
                current = _script_path(arguments[1], current)
            elif program == "rm":
                for target in arguments[1:]:
                    if not target.startswith("-"):
                        _ = scripts.pop(_script_path(target, current), None)


def _running_invocations(command: str, cwd: str, scripts: dict[str, RememberedScript],
                         fallback_cwd: str = "") -> list[ScriptInvocation]:
    found: list[ScriptInvocation] = []
    current = cwd
    fallback = fallback_cwd
    removed: set[str] = set()
    for tokens in _shell_segments(command):
        program, arguments = _program(tokens)
        if program == "cd" and len(arguments) > 1:
            current = _script_path(arguments[1], current)
            if fallback:
                fallback = _script_path(arguments[1], fallback)
            continue
        if program == "rm":
            removed.update(_script_path(target, current) for target in arguments[1:] if not target.startswith("-"))
            continue
        if program in {"bash", "sh", "zsh"} and "-c" in arguments:
            index = arguments.index("-c") + 1
            if index < len(arguments):
                found.extend(_running_invocations(arguments[index], current, scripts, fallback))
        candidate = ""
        run_arguments: list[str] = []
        if program in {"python", "python3", "python3.13", "bash", "sh", "zsh", "source", "."}:
            for index, argument in enumerate(arguments[1:], 1):
                if argument.startswith("-"):
                    continue
                candidate = argument
                run_arguments = arguments[index + 1:]
                break
        elif arguments and (arguments[0].startswith(("./", "/", "../")) or _script_path(arguments[0], current) in scripts):
            candidate = arguments[0]
            run_arguments = arguments[1:]
        if candidate:
            path = _script_path(candidate, current)
            if path not in scripts and fallback:
                path = _script_path(candidate, fallback)
            if path in scripts and path not in removed:
                found.append(ScriptInvocation(path, tuple(run_arguments), current,
                                              "source" if program in {"source", "."} else "execute"))
    return found


def _python_invocations(content: str, cwd: str, script_dir: str,
                        scripts: dict[str, RememberedScript]) -> list[ScriptInvocation]:
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return []
    found: list[ScriptInvocation] = []
    vector_exec = {"os.execv", "os.execve", "os.execvp", "os.execvpe"}
    list_exec = {"os.execl", "os.execle", "os.execlp", "os.execlpe"}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        name = ast.unparse(node.func)
        if name not in {"subprocess.run", "subprocess.call", "subprocess.check_call", "subprocess.check_output",
                        "subprocess.Popen", "Popen", "os.system", *vector_exec, *list_exec}:
            continue
        try:
            if name in vector_exec and len(node.args) > 1:
                raw = cast(object, ast.literal_eval(node.args[1]))
            elif name in list_exec and len(node.args) > 1:
                raw = cast(object, [ast.literal_eval(arg) for arg in node.args[1:]
                                    if not isinstance(arg, ast.Dict)])
            else:
                raw = cast(object, ast.literal_eval(node.args[0]))
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            continue
        commands: list[str] = []
        if isinstance(raw, str):
            commands.append(raw)
        elif isinstance(raw, (list, tuple)):
            parts = list(cast(list[object] | tuple[object, ...], raw))
            if all(isinstance(item, str) for item in parts):
                commands.append(shlex.join([cast(str, item) for item in parts]))
        for command in commands:
            found.extend(_running_invocations(command, cwd, scripts, script_dir))
    return found


def _shell_functions(content: str) -> list[ShellFunction]:
    lines = content.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    functions: list[ShellFunction] = []
    index = 0
    while index < len(lines):
        opening = re.match(r"\s*(?:function\s+)?([A-Za-z_]\w*)\s*\(\)\s*\{", lines[index])
        if opening is None:
            index += 1
            continue
        end = index + 1
        if not lines[index].rstrip().endswith("}"):
            while end < len(lines) and lines[end].strip() != "}":
                end += 1
            end = min(end + 1, len(lines))
        functions.append(ShellFunction(opening.group(1), "".join(lines[index:end]), offsets[index], offsets[end]))
        index = end
    return functions


def _selected_content(content: str, path: str, arguments: tuple[str, ...], source_context: str = "") -> str:
    selected = arguments[0] if arguments else ""
    if path.endswith(".py"):
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return content
        option_values: dict[str, str] = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr != "add_argument":
                continue
            flags = [arg.value for arg in node.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
            if not flags or not flags[0].startswith("-"):
                continue
            destination = next((keyword.value.value for keyword in node.keywords
                                if keyword.arg == "dest" and isinstance(keyword.value, ast.Constant)
                                and isinstance(keyword.value.value, str)),
                               max(flags, key=len).lstrip("-").replace("-", "_"))
            for index, argument in enumerate(arguments):
                for flag in flags:
                    if argument == flag and index + 1 < len(arguments):
                        option_values[destination] = arguments[index + 1]
                    elif argument.startswith(flag + "="):
                        option_values[destination] = argument[len(flag) + 1:]
        command_aliases: set[str] = set()
        argument_lists: set[str] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            if ast.unparse(node.value) == "sys.argv[1:]":
                argument_lists.update(target.id for target in node.targets if isinstance(target, ast.Name))
            if ast.unparse(node.value) == "sys.argv[1]":
                command_aliases.update(target.id for target in node.targets if isinstance(target, ast.Name))
            if isinstance(node.value, ast.Tuple):
                for target in node.targets:
                    if isinstance(target, ast.Tuple):
                        command_aliases.update(name.id for name, value in zip(target.elts, node.value.elts)
                                               if isinstance(name, ast.Name) and ast.unparse(value) == "sys.argv[1]")
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(ast.unparse(node.value) == name + "[0]" for name in argument_lists):
                command_aliases.update(target.id for target in node.targets if isinstance(target, ast.Name))
        changed = False

        class ChooseBranch(ast.NodeTransformer):
            @override
            def visit_Expr(self, node: ast.Expr) -> ast.AST | list[ast.stmt]:
                nonlocal changed
                value = node.value
                if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                        and value.func.id in {"exec", "eval"} and value.args
                        and ast.unparse(value.args[0]) == "sys.argv[1]" and arguments):
                    try:
                        parsed = ast.parse(arguments[0])
                    except SyntaxError:
                        return node
                    changed = True
                    return parsed.body
                return self.generic_visit(node)

            @override
            def visit_If(self, node: ast.If) -> ast.AST | list[ast.stmt]:
                nonlocal changed
                test = node.test
                if not isinstance(test, ast.Compare) or len(test.comparators) != 1 or len(test.ops) != 1:
                    return self.generic_visit(node)
                operand = ast.unparse(test.left)
                if ("sys.argv[" not in operand and operand not in command_aliases
                        and not re.fullmatch(r"(?:args|parsed|namespace)\.[A-Za-z_]\w*", operand)):
                    return self.generic_visit(node)
                try:
                    wanted = cast(object, ast.literal_eval(test.comparators[0]))
                except (ValueError, TypeError):
                    return self.generic_visit(node)
                choice = selected
                position = re.fullmatch(r"sys\.argv\[(\d+)\]", operand)
                if position is not None:
                    offset = int(position.group(1)) - 1
                    choice = arguments[offset] if 0 <= offset < len(arguments) else ""
                elif operand.startswith(("args.", "parsed.", "namespace.")):
                    choice = option_values.get(operand.split(".", 1)[1], selected)
                matches = choice == wanted
                if isinstance(test.ops[0], ast.NotEq):
                    matches = not matches
                elif not isinstance(test.ops[0], ast.Eq):
                    return self.generic_visit(node)
                changed = True
                body = node.body if matches else node.orelse
                chosen: list[ast.stmt] = []
                for statement in body:
                    visited = cast(object, self.visit(statement))
                    if isinstance(visited, list):
                        chosen.extend(cast(list[ast.stmt], visited))
                    elif isinstance(visited, ast.stmt):
                        chosen.append(visited)
                return chosen

        transformed = cast(ast.Module | None, ChooseBranch().visit(tree))
        if transformed is None:
            return content
        functions = {node.name: node for node in transformed.body if isinstance(node, ast.FunctionDef)}
        runtime = [node for node in transformed.body if not isinstance(node, ast.FunctionDef)]
        decorated = [function for function in functions.values() if function.decorator_list]
        reachable: set[str] = set()
        pending = [node for statement in [*runtime, *decorated] for node in ast.walk(statement)]
        while pending:
            node = pending.pop()
            if not isinstance(node, ast.Name) or not isinstance(node.ctx, ast.Load):
                continue
            name = node.id
            if name in functions and name not in reachable:
                reachable.add(name)
                pending.extend(ast.walk(functions[name]))
        reachable.update(function.name for function in decorated)
        selected_tree = ast.Module(body=[*runtime, *(functions[name] for name in functions if name in reachable)],
                                   type_ignores=[])
        return ast.unparse(selected_tree) if changed or len(selected_tree.body) != len(tree.body) else content
    case = re.search(r"\bcase\s+['\"]?\$(\d+)['\"]?\s+in\s*(.*?)\besac\b", content, re.DOTALL)
    branch: re.Match[str] | None = None
    if case is not None:
        options = cast(list[tuple[str, str]], re.findall(r"(?:^|;;)\s*([^;\n)]+)\)\s*(.*?)(?=;;|$)", case.group(2), re.DOTALL))
        offset = int(case.group(1)) - 1
        choice = arguments[offset] if 0 <= offset < len(arguments) else ""
        body = next((body for label, body in options if choice in label.split("|")), "")
        content = content[:case.start()] + body + content[case.end():]
    else:
        branch = re.search(r"\bif\s+\[\[?\s*['\"]?\$(\d+)['\"]?\s*(?:=|==)\s*['\"]?([^\s'\"]+)['\"]?\s*\]\]?\s*;?\s*then\s*(.*?)\s*(?:else\s*(.*?))?\s*fi\b", content, re.DOTALL)
        if branch is not None:
            offset = int(branch.group(1)) - 1
            choice = arguments[offset] if 0 <= offset < len(arguments) else ""
            body = branch.group(3) if choice == branch.group(2) else branch.group(4) or ""
            content = content[:branch.start()] + body + content[branch.end():]
    if case is None and branch is None and not source_context:
        return content
    functions = _shell_functions(content)
    if not functions:
        return content
    outside = content
    for function in reversed(functions):
        outside = outside[:function.start] + "\n" + outside[function.end:]
    outside = "\n".join(line for line in outside.splitlines() if not line.lstrip().startswith("#"))
    active = outside + "\n" + source_context
    included: set[str] = set()
    while True:
        commands = {_program(tokens)[0] for tokens in _shell_segments(active)}
        newly_called = [function for function in functions if function.name not in included
                        and function.name in commands]
        if not newly_called:
            break
        for function in newly_called:
            included.add(function.name)
            active += "\n" + function.content
    return outside + "\n" + "\n".join(function.content for function in functions if function.name in included)


def _screenshot_calls(content: str, python: bool = False) -> int:
    if python:
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return 1
        count = 0
        functions = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}

        def visit(node: ast.AST, multiplier: int, active: frozenset[str]) -> None:
            nonlocal count
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for decorator in node.decorator_list:
                    visit(decorator, multiplier, active)
                if node.decorator_list:
                    for child in node.body:
                        visit(child, multiplier, active | {node.name})
                return
            if isinstance(node, ast.For):
                try:
                    values = cast(object, ast.literal_eval(node.iter))
                except (ValueError, TypeError):
                    values = None
                repeats = len(cast(list[object] | tuple[object, ...], values)) if isinstance(values, (list, tuple)) else 1
                if isinstance(node.iter, ast.Call) and isinstance(node.iter.func, ast.Name) and node.iter.func.id == "range":
                    try:
                        bounds = [cast(int, ast.literal_eval(arg)) for arg in node.iter.args]
                        if 1 <= len(bounds) <= 3 and all(type(bound) is int for bound in bounds):
                            repeats = len(range(*bounds))
                    except (ValueError, TypeError):
                        pass
                for child in node.body:
                    visit(child, multiplier * repeats, active)
                for child in node.orelse:
                    visit(child, multiplier, active)
                return
            if isinstance(node, ast.Call):
                code = ast.get_source_segment(content, node) or ""
                found = _code_result(code, code)
                if found is not None and found[0] == "shot":
                    count += multiplier
                    return
            if (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
                    and node.id in functions and node.id not in active):
                for child in functions[node.id].body:
                    visit(child, multiplier, active | {node.id})
                return
            for child in ast.iter_child_nodes(node):
                visit(child, multiplier, active)

        visit(tree, 1, frozenset())
        return count
    count = sum(_screenshot_calls(body, language == "python")
                for language, body in _heredoc_executions(content))
    loops: list[int] = []
    pending = 1
    shell_content = "\n".join(line.split(" #", 1)[0] for line in content.splitlines()
                              if not line.lstrip().startswith("#"))
    for tokens in _shell_segments(shell_content):
        if tokens[0] == "for" and "in" in tokens:
            values = tokens[tokens.index("in") + 1:]
            pending = len(values) if values and all(not value.startswith("$") for value in values) else 1
            continue
        if tokens[0] == "do":
            loops.append(pending)
            pending = 1
            tokens = tokens[1:]
        if tokens and tokens[0] == "done":
            if loops:
                _ = loops.pop()
            tokens = tokens[1:]
        if tokens and (found := _shell_classification(shlex.join(tokens))) is not None and found[0] == "shot":
            count += math.prod(loops)
    return max(1, count)


def _script_run(path: str, scripts: dict[str, RememberedScript], seen: set[str],
                arguments: tuple[str, ...] = (), cwd: str = "", source_context: str = "") -> ScriptRun | None:
    if path in seen:
        return None
    script = scripts.get(path)
    if script is None:
        return None
    seen.add(path)
    if script.classification_state == "unread":
        direct = None
        if any(hint in script.content for hint in SHELL_HINTS):
            direct = _code_result(script.content, script.content) if path.endswith(".py") else _shell_classification(script.content)
        if direct is None:
            script.classification_state = "not_related"
        else:
            script.classification_state = direct[0]
            script.source = direct[1]
            script.screenshot_calls = _screenshot_calls(script.content, path.endswith(".py")) if direct[0] == "shot" else 0
    key = arguments
    if source_context:
        selected = _selected_content(script.content, path, arguments, source_context)
    else:
        if key not in script.selected_content:
            script.selected_content[key] = _selected_content(script.content, path, arguments)
        selected = script.selected_content[key]
    if selected == script.content:
        direct = ((cast(CallKind, script.classification_state), script.source, selected)
                  if script.classification_state in {"shot", "other"} else None)
    else:
        direct = _code_result(selected, selected) if path.endswith(".py") else _shell_classification(selected)
    nested_invocations = (_python_invocations(selected, cwd or str(Path(path).parent), str(Path(path).parent), scripts)
                          if path.endswith(".py") else
                          _running_invocations(selected, cwd or str(Path(path).parent), scripts, str(Path(path).parent)))
    nested = [run for child in nested_invocations
              if (run := _script_run(child.path, scripts, seen.copy(), child.arguments, child.cwd,
                                     selected if child.mode == "source" else "")) is not None]
    candidates: list[tuple[CallKind, str]] = []
    if direct is not None:
        candidates.append((direct[0], direct[1]))
    candidates.extend((run.kind, run.source) for run in nested)
    if not candidates:
        return None
    kind, source = max(candidates, key=lambda item: (item[0] == "shot", item[1] == "hana_shot"))
    count = (script.screenshot_calls if selected == script.content else _screenshot_calls(selected, path.endswith(".py"))) if direct is not None and direct[0] == "shot" else 0
    count += sum(run.screenshot_calls for run in nested)
    return ScriptRun(kind, source, path, count, (path, *(child.path for child in nested)))


def _linked_run(command: str, cwd: str, scripts: dict[str, RememberedScript]) -> ScriptRun | None:
    matches = [
        run for invocation in _running_invocations(command, cwd, scripts)
        if (run := _script_run(invocation.path, scripts, set(), invocation.arguments, invocation.cwd,
                              command if invocation.mode == "source" else "")) is not None
    ]
    if not matches:
        return None
    preferred = max(matches, key=lambda run: (run.kind == "shot", run.source == "hana_shot"))
    return ScriptRun(preferred.kind, preferred.source, preferred.path,
                     sum(run.screenshot_calls for run in matches),
                     tuple(path for run in matches for path in run.paths))


def _classify_use(name: str, value: object, command: str, cwd: str,
                  scripts: dict[str, RememberedScript], script_names: tuple[str, ...],
                  ) -> tuple[tuple[CallKind, str, str] | None, ScriptRun | None]:
    linked = _linked_run(command, cwd, scripts) if command and any(n in command for n in script_names) else None
    classified = _classify(name, value)
    if linked is not None and (classified is None or linked.kind == "shot" and classified[0] != "shot"):
        classified = (linked.kind, linked.source, command)
    return classified, linked


def _refresh_script_uses(entry: CachedTranscriptEvidence) -> None:
    scripts = entry.progress.remembered_scripts
    excluded = {name for name in scripts if Path(name).suffix.lower() in NON_SCRIPT_SUFFIXES}
    for name in excluded:
        del scripts[name]
    progress = entry.progress
    if isinstance(progress, ClaudeTranscriptProgress):
        _refresh_pending(progress, progress.pending_uses, excluded)
    else:
        _refresh_pending(progress, progress.pending_uses, excluded)
    # Only the original transcript has the script versions at the time of each completed call.
    if any(Path(path).suffix.lower() in NON_SCRIPT_SUFFIXES for call in entry.evidence.calls
           for path in (call.script_path, *call.script_paths)):
        entry.inode = -1


def _refresh_pending[Use: (ClaudeToolUseAwaitingResult, CodexToolUseAwaitingResult)](
    progress: TranscriptProgress, pending: dict[str, Use], excluded: set[str],
) -> None:
    scripts = progress.remembered_scripts
    names = tuple(os.path.basename(path) for path in scripts)
    for key, use in list(pending.items()):
        if not use.script_path:
            continue
        if not excluded and not any(Path(path).suffix.lower() in NON_SCRIPT_SUFFIXES
                                    for path in (use.script_path, *use.script_paths)):
            continue
        event = progress.pending_tool_events.get(key)
        command = event.command if event is not None else use.command
        name = event.name if event is not None else "Bash"
        classified, linked = _classify_use(name, {"command": command}, command, use.cwd, scripts, names)
        if classified is None:
            del pending[key]
            continue
        kind, source, command = classified
        pending[key] = replace(use, kind=kind, source=source, command=command,
                               script_path=linked.path if linked else "",
                               script_calls=linked.screenshot_calls if linked else 0,
                               script_paths=linked.paths if linked else ())


def _result_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(_result_text(item) for item in cast(list[object], value))
    if not isinstance(value, dict):
        return ""
    data = _object(cast(object, value))
    return " ".join(_result_text(data.get(key)) for key in (
        "text", "content", "output", "path", "file_path", "image_path", "image_paths", "saved_to", "images",
    ))


def _paths(value: object) -> tuple[str, ...]:
    return tuple(dict.fromkeys(PNG_PATH.findall(_result_text(value))))


def _message_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(_message_text(item) for item in cast(list[object], value))
    data = _object(value)
    if not data:
        return ""
    return " ".join(_message_text(data.get(key)) for key in ("message", "summary", "content", "text"))


def _outgoing_tool_message(name: str, value: object, command: str) -> str:
    if name == "SendMessage" or name.endswith(".SendMessage"):
        return _message_text(value)
    if "send.py" not in command:
        return ""
    messages: list[str] = []
    for tokens in _shell_segments(command):
        program, arguments = _program(tokens)
        if program == "send.py":
            options = arguments[1:]
        elif program.startswith("python") and len(arguments) > 1 and Path(arguments[1]).name == "send.py":
            options = arguments[2:]
        else:
            continue
        for index, option in enumerate(options):
            if option == "--text" and index + 1 < len(options):
                messages.append(options[index + 1])
            elif option.startswith("--text="):
                messages.append(option.partition("=")[2])
    return " ".join(messages)


def _path_in_message(path: str, message: str) -> bool:
    start = message.find(path)
    while start >= 0:
        end = start + len(path)
        before = message[start - 1] if start else ""
        after = message[end] if end < len(message) else ""
        if (not before or before not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./~:-") and (
            not after or after not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./~:-"
        ):
            return True
        start = message.find(path, start + 1)
    return False


def _citation_paths(message: str) -> tuple[str, ...]:
    candidates = (*cast(list[str], CITATION_SPACED_PATH.findall(message)),
                  *cast(list[str], PNG_PATH.findall(message)))
    return tuple(dict.fromkeys(path for path in candidates if _path_in_message(path, message)))


def _cite(citations: list[ImageCitation], position: int, message: str) -> None:
    paths = _citation_paths(message)
    if paths:
        citations.append(ImageCitation(position, paths))


def _write_text(name: str, value: object) -> str:
    data = _object(value)
    if name in {"Write", "Edit", "MultiEdit"}:
        edits = " ".join(_string(_object(item).get("new_string")) for item in _items(data.get("edits")))
        return " ".join((_string(data.get("content")), _string(data.get("new_string")), edits))
    if "apply_patch" in name:
        patch = _string(value) or _string(data.get("input"))
        return "\n".join(line[1:] for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++"))
    command = _shell_command(name, value)
    if "*** Begin Patch" in command:
        return "\n".join(line[1:] for line in command.splitlines() if line.startswith("+") and not line.startswith("+++"))
    heredocs = _heredoc_writes(command, "") if "<<" in command else []
    if heredocs:
        return "\n".join(content for _, content, _ in heredocs)
    literal = TEXT_WRITE.search(command)
    if literal:
        return literal.group(2)
    if re.search(r"\b(?:echo|printf)\s+", command) and ">" in command:
        return command.split(">", 1)[0]
    if re.search(r"\b(?:echo|printf)\s+", command) and "| tee " in command:
        return command.split("| tee ", 1)[0]
    return ""


def _write_succeeded(output: object, is_error: object) -> bool:
    if is_error is True:
        return False
    result = _result_text(output).strip()
    if result.startswith(("Failed", "Error:")):
        return False
    return re.search(r"(?:exit code:|exited with code)\s*[1-9]\d*", result, re.IGNORECASE) is None


def _kept_calls(calls: list[ToolCall], citations: list[ImageCitation]) -> list[ToolCall]:
    ordered = sorted(enumerate(calls), key=lambda item: item[1].result_position)
    cited: dict[int, set[str]] = {}
    latest: dict[str, int] = {}
    next_call = 0
    for citation in sorted(citations, key=lambda item: item.position):
        while next_call < len(ordered) and ordered[next_call][1].result_position < citation.position:
            index, call = ordered[next_call]
            if call.kind == "shot":
                for path in call.image_paths:
                    latest[path] = index
            next_call += 1
        for path, index in latest.items():
            if path in citation.paths:
                cited.setdefault(index, set()).add(path)
    return [replace(call, cited_image_paths=tuple(path for path in call.image_paths
                                                   if path in cited.get(index, set())))
            for index, call in enumerate(calls)]


def _image_count(kind: CallKind, source: str, result: object, command: str, scripted_calls: int = 0) -> int:
    if kind != "shot":
        return 0
    if command or source == "hana_shot":
        paths = set(PNG_PATH.findall(_result_text(result)))
        if paths:
            return len(paths)
        return max(1, scripted_calls or _screenshot_calls(command))
    return 1


def _read_json(line: str) -> dict[str, object]:
    try:
        return _object(cast(object, json.loads(line)))
    except json.JSONDecodeError:
        return {}


def _matching_lines(path: Path, markers: tuple[bytes, ...]) -> Iterator[bytes]:
    with open_transcript(path) as source:
        consumed = 0
        for line in source:
            consumed += len(line)
            if consumed >= 16 * 1024 * 1024:
                release_cache_pages(source.fileno(), source.tell())
                consumed = 0
            if any(marker in line for marker in markers):
                yield line.rstrip(b"\n")


def _claude_calls(path: Path, projects: dict[str, tuple[str, ProjectAttribution]],
                  matched_lines: Iterable[bytes] | None = None,
                  progress: ClaudeTranscriptProgress | None = None, *,
                  scratchpad_roots: tuple[Path, ...], writer: _RecordWriter | None = None) -> TranscriptEvidence:
    state = progress if progress is not None else ClaudeTranscriptProgress()
    pending = state.pending_uses
    pending_writes = state.pending_writes
    known_cwds = state.known_cwds
    scripts = state.remembered_scripts
    script_names_text = tuple({os.path.basename(script_path) for script_path in scripts})
    calls: list[ToolCall] = []
    citations: list[ImageCitation] = []
    tool_events: list[TranscriptToolEvent] = []
    emit = tool_events.append if writer is None else writer.add
    pending_citation_writes = state.pending_citations
    pending_tool_events = state.pending_tool_events
    lines = matched_lines if matched_lines is not None else _matching_lines(path, (b'"tool_use"', b'"tool_result"', b'.png'))
    for position, line in enumerate(lines, state.next_position):
            state.next_position = position + 1
            if b'.png' in line and b'"tool_use"' not in line and b'"tool_result"' not in line:
                row = _read_json(line.decode("utf-8", errors="replace"))
                row_type = _string(row.get("type"))
                message = _object(row.get("message"))
                if row_type == "assistant":
                    content = message.get("content")
                    outgoing = (content if isinstance(content, str) else
                                " ".join(_string(_object(part).get("text")) for part in _items(content)
                                         if _object(part).get("type") == "text"))
                elif "checkpoint" in row_type or "checkpoint" in _string(row.get("subtype")) or (
                    "checkpoint" in _string(_object(row.get("data")).get("type"))
                ):
                    outgoing = _result_text(message) or _result_text(row.get("content"))
                else:
                    outgoing = ""
                if outgoing:
                    _cite(citations, position, outgoing)
                continue
            if b'"tool_use"' in line:
                pass
            elif (pending or pending_writes or pending_citation_writes or pending_tool_events) and b'"tool_result"' in line:
                if not any(use_id.encode() in line for use_id in (
                    *pending, *pending_writes, *pending_citation_writes, *pending_tool_events,
                )):
                    continue
            else:
                continue
            row = _read_json(line.decode("utf-8", errors="replace"))
            stamp = _stamp(row.get("timestamp"))
            if stamp is None:
                continue
            message = _object(row.get("message"))
            for raw_part in _items(message.get("content")):
                part = _object(raw_part)
                if row.get("type") == "assistant" and part.get("type") == "text":
                    _cite(citations, position, _string(part.get("text")))
                if part.get("type") == "tool_use":
                    name = _string(part.get("name"))
                    value = part.get("input")
                    command = _shell_command(name, value)
                    if b'.png' in line:
                        outgoing = _outgoing_tool_message(name, value, command)
                        if outgoing:
                            _cite(citations, position, outgoing)
                    cwd = _string(row.get("cwd"))
                    if cwd and "scratchpad" not in cwd:
                        known_cwds.add(cwd)
                    classified, linked = _classify_use(name, value, command, cwd, scripts, script_names_text)
                    use_id = _string(part.get("id"))
                    pending_tool_events[use_id] = ClaudeToolEventAwaitingResult(
                        stamp, _string(row.get("sessionId")) or path.stem, name,
                        _without_inline_image_data(command),
                    )
                    written = _write_text(name, value) if b'.png' in line else ""
                    references = _citation_paths(written) if written else ()
                    if references:
                        pending_citation_writes[use_id] = references
                    if name in {"Write", "Edit"}:
                        if _script_write_may_matter(name, value, cwd, scripts):
                            pending_writes[use_id] = ScriptWriteAwaitingResult(name, _compact_tool_input(value), cwd)
                    else:
                        _remember_tool(name, value, cwd, scripts)
                    if "<<" in command or name not in {"Write", "Edit"} and "rm" in command:
                        script_names_text = tuple({os.path.basename(script_path) for script_path in scripts})
                    if classified is None:
                        continue
                    kind, origin, classified_command = classified
                    project, attribution = _project(cwd, projects, known_cwds, scratchpad_roots=scratchpad_roots)
                    pending[use_id] = ClaudeToolUseAwaitingResult(
                        stamp, _string(row.get("sessionId")) or path.stem,
                        project, attribution, kind, origin, _without_inline_image_data(classified_command),
                        linked.path if linked is not None else "",
                        linked.screenshot_calls if linked is not None else 0,
                        linked.paths if linked is not None else (), cwd,
                    )
                elif part.get("type") == "tool_result":
                    use_id = _string(part.get("tool_use_id"))
                    tool_event = pending_tool_events.pop(use_id, None)
                    if tool_event is not None:
                        emit(TranscriptToolEvent(
                            tool_event.start, stamp, tool_event.session, str(path), "Claude",
                            tool_event.name, parsed_tool_event_category(tool_event.name, tool_event.command),
                            part.get("is_error") is True,
                            tool_use_id=use_id,
                        ))
                    references = pending_citation_writes.pop(use_id, ())
                    if references and _write_succeeded(part.get("content"), part.get("is_error")):
                        citations.append(ImageCitation(position, references))
                    write = pending_writes.pop(use_id, None)
                    if write is not None and part.get("is_error") is not True:
                        _remember_tool(write.name, write.value, write.cwd, scripts)
                        script_names_text = tuple({os.path.basename(script_path) for script_path in scripts})
                    use = pending.pop(use_id, None)
                    if use is None:
                        continue
                    calls.append(ToolCall(
                        use.start, stamp, use.session, str(path), "Claude", use.project, use.kind, use.source,
                        use.command, _image_count(use.kind, use.source, part.get("content"), use.command, use.script_calls),
                        use.attribution, use.script_path, use.script_paths, use.cwd,
                        _paths(part.get("content")) if use.kind == "shot" else (), (), position,
                        tool_use_id=use_id,
                    ))
    for use_id, event in pending_tool_events.items():
        emit(TranscriptToolEvent(
            event.start, event.start, event.session, str(path), "Claude", event.name,
            parsed_tool_event_category(event.name, event.command), False,
            tool_use_id=use_id, unfinished=True,
        ))
    return TranscriptEvidence(calls, citations, tool_events)


def _codex_calls(path: Path, projects: dict[str, tuple[str, ProjectAttribution]],
                 matched_lines: Iterable[bytes] | None = None,
                 progress: CodexTranscriptProgress | None = None, *,
                 scratchpad_roots: tuple[Path, ...], writer: _RecordWriter | None = None) -> TranscriptEvidence:
    thread_suffix = CODEX_THREAD_SUFFIX.search(path.stem)
    fallback_session = thread_suffix.group(1) if thread_suffix is not None else path.stem
    state = progress if progress is not None else CodexTranscriptProgress(fallback_session, path.parent.name)
    pending = state.pending_uses
    scripts = state.remembered_scripts
    script_names_text = tuple({os.path.basename(script_path) for script_path in scripts})
    calls: list[ToolCall] = []
    citations: list[ImageCitation] = []
    tool_events: list[TranscriptToolEvent] = []
    emit = tool_events.append if writer is None else writer.add
    pending_citation_writes = state.pending_citations
    pending_tool_events = state.pending_tool_events
    session = state.session
    project = state.project
    attribution = state.attribution
    cwd = state.cwd
    lines = matched_lines if matched_lines is not None else _matching_lines(path, (b'"session_meta"', b'"response_item"', b'.png'))
    for position, line in enumerate(lines, state.next_position):
            state.next_position = position + 1
            if b'"session_meta"' not in line and b'"response_item"' not in line:
                if b'.png' in line:
                    row = _read_json(line.decode("utf-8", errors="replace"))
                    payload = _object(row.get("payload"))
                    if row.get("type") == "event_msg" and _string(payload.get("type")) in {"agent_message", "checkpoint", "task_complete"}:
                        _cite(citations, position, _result_text(payload.get("message")))
                continue
            if b'"session_meta"' not in line:
                if b'"function_call_output"' in line or b'"custom_tool_call_output"' in line:
                    if not pending and not pending_citation_writes and not pending_tool_events or not any(
                        use_id.encode() in line for use_id in (*pending, *pending_citation_writes, *pending_tool_events)
                    ):
                        continue
                elif b'"message"' in line and b'.png' in line:
                    row = _read_json(line.decode("utf-8", errors="replace"))
                    payload = _object(row.get("payload"))
                    if payload.get("type") == "message" and payload.get("role") == "assistant":
                        _cite(citations, position, _result_text(payload.get("content")))
                    continue
                else:
                    pass
            row = _read_json(line.decode("utf-8", errors="replace"))
            stamp = _stamp(row.get("timestamp"))
            payload = _object(row.get("payload"))
            if row.get("type") == "session_meta":
                session = _string(payload.get("id")) or session
                cwd = _string(payload.get("cwd"))
                project, attribution = _project(cwd, projects, scratchpad_roots=scratchpad_roots)
                state.session, state.cwd, state.project, state.attribution = session, cwd, project, attribution
                continue
            if stamp is None or row.get("type") != "response_item":
                continue
            part_type = _string(payload.get("type"))
            if part_type in ("function_call", "custom_tool_call"):
                name = _string(payload.get("name"))
                raw_input = payload.get("arguments", payload.get("input"))
                if isinstance(raw_input, str) and raw_input.startswith("{"):
                    parsed = _read_json(raw_input)
                    raw_input = parsed if parsed else raw_input
                call_cwd = _string(_object(raw_input).get("workdir")) or cwd
                command = _shell_command(name, raw_input)
                use_id = _string(payload.get("call_id"))
                pending_tool_events[use_id] = CodexToolEventAwaitingResult(
                    stamp, name, _without_inline_image_data(command),
                )
                if b'.png' in line:
                    outgoing = _outgoing_tool_message(name, raw_input, command)
                    if outgoing:
                        _cite(citations, position, outgoing)
                classified, linked = _classify_use(name, raw_input, command, call_cwd, scripts, script_names_text)
                _remember_tool(name, raw_input, call_cwd, scripts)
                written = _write_text(name, raw_input) if b'.png' in line else ""
                references = _citation_paths(written) if written else ()
                if references:
                    pending_citation_writes[use_id] = references
                if name.endswith("apply_patch") or "<<" in command:
                    script_names_text = tuple({os.path.basename(script_path) for script_path in scripts})
                if classified is None:
                    continue
                kind, origin, classified_command = classified
                pending[use_id] = CodexToolUseAwaitingResult(
                    stamp, kind, origin, _without_inline_image_data(classified_command),
                    linked.path if linked is not None else "",
                    linked.screenshot_calls if linked is not None else 0,
                    linked.paths if linked is not None else (), call_cwd,
                )
            elif part_type in ("function_call_output", "custom_tool_call_output"):
                use_id = _string(payload.get("call_id"))
                tool_event = pending_tool_events.pop(use_id, None)
                if tool_event is not None:
                    emit(TranscriptToolEvent(
                        tool_event.start, stamp, session, str(path), "Codex", tool_event.name,
                        parsed_tool_event_category(tool_event.name, tool_event.command),
                        payload.get("is_error") is True, tool_use_id=use_id,
                    ))
                references = pending_citation_writes.pop(use_id, ())
                if references and _write_succeeded(payload.get("output"), payload.get("is_error")):
                    citations.append(ImageCitation(position, references))
                use = pending.pop(use_id, None)
                if use is None:
                    continue
                calls.append(ToolCall(
                    use.start, stamp, session, str(path), "Codex", project, use.kind, use.source,
                    use.command, _image_count(use.kind, use.source, payload.get("output"), use.command, use.script_calls),
                    attribution, use.script_path, use.script_paths, use.cwd,
                    _paths(payload.get("output")) if use.kind == "shot" else (), (), position,
                    tool_use_id=use_id,
                ))
    for use_id, event in pending_tool_events.items():
        emit(TranscriptToolEvent(
            event.start, event.start, session, str(path), "Codex", event.name,
            parsed_tool_event_category(event.name, event.command), False,
            tool_use_id=use_id, unfinished=True,
        ))
    return TranscriptEvidence(calls, citations, tool_events)


def _scan_file(file: tuple[Agent, Path], scratchpad_roots: tuple[Path, ...]) -> TranscriptEvidence:
    agent, path = file
    projects: dict[str, tuple[str, ProjectAttribution]] = {}
    lines = _matching_lines(path, _markers(agent))
    logical = uncompressed_path(path)
    return (_claude_calls(logical, projects, lines, scratchpad_roots=scratchpad_roots) if agent == "Claude"
            else _codex_calls(logical, projects, lines, scratchpad_roots=scratchpad_roots))


def _markers(agent: Agent) -> tuple[bytes, ...]:
    return ((b'"tool_use"', b'"tool_result"', b'.png') if agent == "Claude"
            else (b'"session_meta"', b'"response_item"', b'.png'))


def _has_candidate_hint(agent: Agent, line: bytes) -> bool:
    hints = CLAUDE_CANDIDATE_BYTES if agent == "Claude" else CODEX_CANDIDATE_BYTES
    return any(hint in line for hint in hints) or agent == "Codex" and RELATED_WRITE_BYTES.search(line) is not None


def _whole_file_candidate(path: Path, agent: Agent) -> bool:
    with open_transcript(path) as source:
        return any(_has_candidate_hint(agent, line) for line in source)


def _new_progress(agent: Agent, path: Path) -> TranscriptProgress:
    path = uncompressed_path(path)
    if agent == "Claude":
        return ClaudeTranscriptProgress()
    thread_suffix = CODEX_THREAD_SUFFIX.search(path.stem)
    session = thread_suffix.group(1) if thread_suffix is not None else path.stem
    return CodexTranscriptProgress(session, path.parent.name)


def _parse_lines(path: Path, agent: Agent, lines: Iterable[bytes],
                 progress: TranscriptProgress, scratchpad_roots: tuple[Path, ...],
                 writer: _RecordWriter) -> TranscriptEvidence:
    path = uncompressed_path(path)
    projects: dict[str, tuple[str, ProjectAttribution]] = {}
    if agent == "Claude" and isinstance(progress, ClaudeTranscriptProgress):
        return _claude_calls(path, projects, lines, progress, scratchpad_roots=scratchpad_roots, writer=writer)
    if agent == "Codex" and isinstance(progress, CodexTranscriptProgress):
        return _codex_calls(path, projects, lines, progress, scratchpad_roots=scratchpad_roots, writer=writer)
    raise ValueError("Transcript agent and parser progress disagree")


@dataclass
class TranscriptContentRead:
    cursor: int
    content_bytes: int = 0
    has_matching_line: bool = False


def _appended_lines(path: Path, agent: Agent, read: TranscriptContentRead) -> Iterator[bytes]:
    markers = _markers(agent)
    with open_transcript(path) as source:
        _ = source.seek(read.cursor)
        next_release = read.cursor + 16 * 1024 * 1024
        while line := source.readline():
            if source.tell() >= next_release:
                release_cache_pages(source.fileno(), source.tell())
                next_release = source.tell() + 16 * 1024 * 1024
            read.content_bytes += len(line)
            if not line.endswith(b"\n"):
                break
            read.cursor = source.tell()
            if any(marker in line for marker in markers):
                read.has_matching_line = True
                yield line.rstrip(b"\n")


def _appended_candidate(path: Path, agent: Agent, read: TranscriptContentRead) -> bool:
    with open_transcript(path) as source:
        _ = source.seek(read.cursor)
        next_release = read.cursor + 16 * 1024 * 1024
        while line := source.readline():
            if source.tell() >= next_release:
                release_cache_pages(source.fileno(), source.tell())
                next_release = source.tell() + 16 * 1024 * 1024
            read.content_bytes += len(line)
            if line.endswith(b"\n"):
                read.cursor = source.tell()
            if _has_candidate_hint(agent, line):
                return True
    return False


def _complete_cursor(path: Path, size: int) -> int:
    if size == 0:
        return 0
    with open_transcript(path) as source:
        _ = source.seek(size - 1)
        if source.read(1) == b"\n":
            return size
        _ = source.seek(max(0, size - 65_536))
        tail_start = source.tell()
        tail = source.read()
    last_newline = tail.rfind(b"\n")
    return tail_start + last_newline + 1 if last_newline >= 0 else 0


def _new_file_evidence(file: tuple[Agent, Path, str], scratchpad_roots: tuple[Path, ...],
                       writer: _RecordWriter, candidate: bool = True) -> CachedTranscriptEvidence:
    agent, path, source_host = file
    stat = path.stat()
    progress = _new_progress(agent, path)
    if not candidate:
        return CachedTranscriptEvidence(agent, source_host, stat.st_dev, stat.st_ino,
                                        _complete_cursor(path, stat.st_size), stat.st_size, stat.st_mtime_ns,
                                        TranscriptEvidence([], []), progress, False)
    complete = _complete_cursor(path, stat.st_size)
    if complete == stat.st_size and path.suffix != ".zst":
        lines = _matching_lines(path, _markers(agent))
        evidence = _parse_lines(path, agent, lines, progress, scratchpad_roots, writer)
        cursor = stat.st_size
    else:
        read = TranscriptContentRead(0)
        evidence = _parse_lines(path, agent, _appended_lines(path, agent, read), progress, scratchpad_roots, writer)
        cursor = read.cursor
    evidence = TranscriptEvidence(
        [replace(call, source_host=source_host) for call in evidence.calls], evidence.citations,
        [],
    )
    return CachedTranscriptEvidence(agent, source_host, stat.st_dev, stat.st_ino, cursor, stat.st_size,
                                    stat.st_mtime_ns, evidence, progress, True)


def _append_file_evidence(prior: CachedTranscriptEvidence, path: Path, stat: os.stat_result,
                          scratchpad_roots: tuple[Path, ...], writer: _RecordWriter) -> int:
    read = TranscriptContentRead(prior.cursor)
    writer.open_scripts(prior.progress.remembered_scripts)
    fresh = _parse_lines(path, prior.agent, _appended_lines(path, prior.agent, read), prior.progress, scratchpad_roots, writer)
    prior.evidence.calls.extend(replace(call, source_host=prior.source_host) for call in fresh.calls)
    prior.evidence.citations.extend(fresh.citations)
    prior.device, prior.inode = stat.st_dev, stat.st_ino
    prior.cursor, prior.observed_size, prior.modified_ns = read.cursor, stat.st_size, stat.st_mtime_ns
    prior.candidate = prior.candidate or read.has_matching_line
    return read.content_bytes


def _file_inventory(claude_root: Path, codex_root: Path) -> dict[str, tuple[Agent, Path, os.stat_result]]:
    inventory: dict[str, tuple[Agent, Path, os.stat_result]] = {}
    for agent, root in (("Claude", claude_root), ("Codex", codex_root)):
        for directory, _, names in os.walk(root):
            for name in names:
                if not name.endswith((".jsonl", ".jsonl.zst")):
                    continue
                path = Path(directory) / name
                if path.suffix == ".zst" and uncompressed_path(path).exists():
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                inventory[str(path)] = (cast(Agent, agent), path, stat)
    return inventory


def _archive_content_size_matches(path: Path, expected: int) -> bool:
    """Read frame sizes without decompression, including concatenated frames."""
    try:
        result = subprocess.run(["zstd", "--list", "-v", "--", str(path)],
                                capture_output=True, text=True, check=False)
    except OSError:
        return False
    size = re.search(r"^Decompressed Size: .* \((\d+) B\)$", result.stdout, re.MULTILINE)
    return result.returncode == 0 and size is not None and int(size[1]) == expected


def _joined_calls(evidence: Iterable[TranscriptEvidence], records: list[InvocationRecord]) -> list[ToolCall]:
    files = list(evidence)
    calls = [call for item in files for call in item.calls]
    calls = _recorded_calls(calls, records)
    offset = 0
    for item in files:
        count = len(item.calls)
        calls[offset:offset + count] = _kept_calls(calls[offset:offset + count], item.citations)
        offset += count
    live_names = {call.project for call in calls if call.project_attribution == "repository"}
    folded: list[ToolCall] = []
    for call in calls:
        if call.project_attribution in {"last_path", "scratchpad_target_missing"} and (
            call.project_attribution == "scratchpad_target_missing" or not Path(call.cwd).exists()
        ):
            matches = [name for name in live_names
                       if call.project == name or call.project.startswith(name + "-")
                       or call.project == re.sub(r"[^A-Za-z0-9]", "-", name)
                       or call.project.startswith(re.sub(r"[^A-Za-z0-9]", "-", name) + "-")]
            if matches:
                call = replace(call, project=max(matches, key=len), project_attribution="removed_worktree")
        folded.append(call)
    return sorted(folded, key=lambda call: (call.start, call.end, call.transcript_path,
                                            call.session_id, call.tool_use_id))


def _joined_tool_events(evidence: Iterable[TranscriptEvidence]) -> list[TranscriptToolEvent]:
    return sorted(
        (event for item in evidence for event in item.tool_events),
        key=lambda event: (event.start, event.end, event.transcript_path, event.session_id, event.tool_use_id),
    )


def _should_scan_in_parallel(total_bytes: int) -> bool:
    if total_bytes == 0:
        return False
    try:
        return total_bytes > conf.read("shot_report").whole("transcripts.parallel_scan_bytes")
    except conf.Unusable as error:
        print(f"shot_report: {error}. Scan transcripts in series.", file=sys.stderr)
        return False


def _new_checkpoint(task: tuple[Agent, Path, str], scratchpad_roots: tuple[Path, ...],
                    cache: PersistentScanCache, candidate: bool = True) -> TranscriptCheckpoint:
    with _writer(cache) as writer:
        return writer.save(_new_file_evidence(task, scratchpad_roots, writer, candidate))


def _cached_scan(claude_root: Path, codex_root: Path, timing_source: TimingSource,
                 cache: PersistentScanCache, source_host: str, scratchpad_roots: tuple[Path, ...],
                 defer_events: bool) -> TranscriptScan:
    roots = (str(claude_root), str(codex_root))
    saved = _load_cache(cache, roots, scratchpad_roots)
    inventory = _file_inventory(claude_root, codex_root)
    directory = _record_dir(cache)
    previous = {item.record for item in saved.files.values()}
    initial = not saved.files
    candidates: set[str] = ({str(path) for path in (*_candidate_files(claude_root), *_codex_candidate_files(codex_root))}
                            if initial else set())
    initial_results: dict[str, TranscriptCheckpoint] = {}
    if candidates:
        tasks: list[tuple[Agent, Path, str]] = [(inventory[name][0], inventory[name][1], source_host)
                                                for name in candidates if name in inventory]
        tasks.sort(key=lambda item: inventory[str(item[1])][2].st_size, reverse=True)
        if _should_scan_in_parallel(sum(inventory[str(path)][2].st_size for _, path, _ in tasks)):
            with ProcessPoolExecutor(max_workers=min(4, os.cpu_count() or 2)) as workers:
                parse_file = partial(_new_checkpoint, scratchpad_roots=scratchpad_roots, cache=cache)
                initial_results = dict(zip((str(path) for _, path, _ in tasks), workers.map(parse_file, tasks)))
        else:
            initial_results = {str(task[1]): _new_checkpoint(task, scratchpad_roots, cache) for task in tasks}
    renamed: dict[str, str] = {}
    for name, (_, path, stat) in inventory.items():
        if path.suffix != ".zst" or name in saved.files:
            continue
        logical = str(uncompressed_path(path))
        prior = saved.files.get(logical)
        if (prior is not None and prior.inode != -1 and prior.modified_ns == stat.st_mtime_ns
                and prior.cursor == prior.observed_size
                and _archive_content_size_matches(path, prior.observed_size)):
            saved.files[logical] = replace(prior, device=stat.st_dev, inode=stat.st_ino,
                                           observed_size=stat.st_size, modified_ns=stat.st_mtime_ns)
            renamed[logical] = name
    if renamed:
        saved.files = {renamed.get(name, name): prior for name, prior in saved.files.items()}
    changed = bool(renamed)
    # Count unique source byte offsets inspected in this run. Cold prefilter and parser
    # passes over the same file contribute its size once, even if both touch it.
    bytes_read = sum(stat.st_size for _, _, stat in inventory.values()) if initial else 0
    for name in set(saved.files) - set(inventory):
        del saved.files[name]
        changed = True
    for name, (agent, path, stat) in inventory.items():
        prior = saved.files.get(name)
        if prior is not None:
            try:
                if _signature(directory / prior.record) != prior.signature:
                    prior = None
            except OSError:
                prior = None
        if prior is not None and (prior.device, prior.inode, prior.observed_size) == (
            stat.st_dev, stat.st_ino, stat.st_size
        ):
            if prior.modified_ns == stat.st_mtime_ns:
                continue
            if path.suffix != ".zst":
                saved.files[name] = replace(prior, modified_ns=stat.st_mtime_ns)
                changed = True
                continue
        if (prior is not None and path.suffix != ".zst"
                and prior.device == stat.st_dev and prior.inode == stat.st_ino
                and stat.st_size > prior.observed_size):
            if prior.candidate:
                entry = _restore(directory / prior.record)
                with _writer(cache, prior.record) as writer:
                    bytes_read += _append_file_evidence(entry, path, stat, scratchpad_roots, writer)
                    saved.files[name] = writer.save(entry)
                del entry
            else:
                read = TranscriptContentRead(prior.cursor)
                if _appended_candidate(path, agent, read):
                    saved.files[name] = _new_checkpoint((agent, path, source_host), scratchpad_roots, cache)
                    bytes_read += stat.st_size
                else:
                    saved.files[name] = replace(prior, cursor=read.cursor, observed_size=stat.st_size,
                                                modified_ns=stat.st_mtime_ns)
                    bytes_read += read.content_bytes
        elif name in initial_results:
            saved.files[name] = initial_results[name]
        elif initial:
            saved.files[name] = _new_checkpoint((agent, path, source_host), scratchpad_roots, cache, False)
        else:
            saved.files[name] = _new_checkpoint((agent, path, source_host), scratchpad_roots, cache,
                                                   _whole_file_candidate(path, agent))
            bytes_read += stat.st_size
        changed = True
    if isinstance(timing_source, AvailableTimingSource):
        key = (timing_source.source_host, str(timing_source.path))
        prior_timing = saved.timings.get(key)
        if timing_source.path.exists():
            stat = timing_source.path.stat()
            if prior_timing is None or (prior_timing.device, prior_timing.inode, prior_timing.observed_size,
                                        prior_timing.modified_ns) != (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns):
                append = (prior_timing is not None and prior_timing.device == stat.st_dev
                          and prior_timing.inode == stat.st_ino and stat.st_size > prior_timing.cursor)
                start = prior_timing.cursor if append and prior_timing is not None else 0
                new_records, cursor, count = _timing_invocations(timing_source.path, timing_source.source_host, start)
                records = [*prior_timing.records, *new_records] if append and prior_timing is not None else new_records
                saved.timings[key] = CachedTimingEvidence(stat.st_dev, stat.st_ino, cursor, stat.st_size,
                                                          stat.st_mtime_ns, records)
                bytes_read += count
                changed = True
    records = [record for timing in saved.timings.values() for record in timing.records]
    evidence: list[TranscriptEvidence] = []
    event_records: dict[str, EpisodeEvents] = {}
    for name, item in saved.files.items():
        saved_report = item.report
        if defer_events or not item.candidate:
            if isinstance(saved_report, NoCalls) or (isinstance(saved_report, LegacyReport) and not saved_report.has_calls):
                continue
        record = directory / item.record
        if isinstance(saved_report, LegacyReport):
            saved_report = _checkpoint_report(_restore(record))
            saved.files[name] = replace(item, report=saved_report)
            changed = True
        report = saved_report.evidence if isinstance(saved_report, SavedReport) else TranscriptEvidence([], [])
        logical = str(uncompressed_path(Path(name)))
        events = EpisodeEvents(record, logical, saved_report.agent, saved_report.source_host)
        if defer_events:
            event_records[logical] = events
        else:
            report = replace(report, tool_events=list(events.all_events()))
        evidence.append(report)
    if changed:
        _save_cache(cache, saved)
        for obsolete in previous - {item.record for item in saved.files.values()}:
            (directory / obsolete).unlink(missing_ok=True)
            (directory / obsolete).with_suffix(".events").unlink(missing_ok=True)
    calls = _joined_calls(evidence, records)
    candidate_count = sum(item.candidate for item in saved.files.values())
    result = TranscriptScan(calls, candidate_count, bytes_read, records, _joined_tool_events(evidence))
    result.event_records = event_records
    return result


def scan_calls(claude_root: Path, codex_root: Path, timings_path: Path | TimingSource = NO_TIMING_SOURCE,
               cache: ScanCache = NO_SCAN_CACHE, source_host: str = "local",
               scratchpad_roots: tuple[Path, ...] = DEFAULT_SCRATCHPAD_ROOTS,
               *, defer_events: bool = False) -> TranscriptScan:
    """Read transcript evidence; a persistent cache reads only appended content.

    scratchpad_roots are the parents of Claude's per-user temporary folders.
    """
    timing_source = (AvailableTimingSource(timings_path, source_host) if isinstance(timings_path, Path)
                     else timings_path)
    if isinstance(cache, PersistentScanCache):
        if defer_events:
            # The report owns the lock until it finishes reading the event streams.
            return _cached_scan(claude_root, codex_root, timing_source, cache, source_host, scratchpad_roots, True)
        with scan_lock(cache.path.parent):
            return _cached_scan(claude_root, codex_root, timing_source, cache, source_host, scratchpad_roots, False)
    claude_files = _candidate_files(claude_root)
    codex_files = _codex_candidate_files(codex_root)
    files: list[tuple[Agent, Path]] = [*(('Claude', path) for path in claude_files), *(('Codex', path) for path in codex_files)]
    sized: list[tuple[int, Agent, Path]] = sorted(((path.stat().st_size, agent, path) for agent, path in files), reverse=True)
    ordered: list[tuple[Agent, Path]] = [(agent, path) for _, agent, path in sized]
    evidence: list[TranscriptEvidence] = []
    if _should_scan_in_parallel(sum(size for size, _, _ in sized)):
        with ProcessPoolExecutor(max_workers=min(4, os.cpu_count() or 2)) as workers:
            evidence.extend(workers.map(partial(_scan_file, scratchpad_roots=scratchpad_roots), ordered))
    else:
        for file in ordered:
            evidence.append(_scan_file(file, scratchpad_roots))
    evidence = [TranscriptEvidence(
        [replace(call, source_host=source_host) for call in item.calls], item.citations,
        [replace(event, source_host=source_host) for event in item.tool_events],
    ) for item in evidence]
    records = (_timing_invocations(timing_source.path, timing_source.source_host)[0]
               if isinstance(timing_source, AvailableTimingSource) else [])
    calls = _joined_calls(evidence, records)
    content_bytes = sum(size for size, _, _ in sized)
    if isinstance(timing_source, AvailableTimingSource) and timing_source.path.exists():
        content_bytes += timing_source.path.stat().st_size
    return TranscriptScan(calls, len(files), content_bytes, records, _joined_tool_events(evidence))


def survey_counts(calls: Iterable[ToolCall]) -> dict[str, tuple[int, int, int]]:
    groups: dict[str, tuple[int, set[str], set[str]]] = {}
    for call in calls:
        if call.kind != "shot":
            continue
        count, sessions, projects = groups.setdefault(call.source, (0, set(), set()))
        sessions.add(call.session_id)
        projects.add(call.project)
        groups[call.source] = (count + 1, sessions, projects)
    return {source: (count, len(sessions), len(projects)) for source, (count, sessions, projects) in groups.items()}
