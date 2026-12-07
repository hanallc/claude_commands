"""Read native transcripts and index their history for a takeover."""
from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, dataclass
from enum import Enum
from hashlib import sha256
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import BinaryIO, Literal, Self, TypedDict, cast, final


class ContentBlock(TypedDict, total=False):
    type: str
    text: str
    id: str
    name: str
    input: dict[str, object]
    tool_use_id: str
    content: object
    is_error: bool


class TranscriptMessage(TypedDict, total=False):
    content: list[ContentBlock] | str


class TranscriptEntry(TypedDict, total=False):
    type: str
    timestamp: str
    message: TranscriptMessage
    isApiErrorMessage: bool
    cwd: str
    gitBranch: str
    toolDenialKind: str


def transcript_fields(line: bytes) -> dict[str, object] | None:
    """Read the fields of one transcript record."""
    try:
        value = cast(object, json.loads(line))
    except ValueError:
        return None
    return cast(dict[str, object], value) if isinstance(value, dict) else None


def transcript_entry(line: bytes) -> TranscriptEntry:
    """Read one Claude transcript record."""
    return cast(TranscriptEntry, cast(object, transcript_fields(line) or {}))


def blocks_of(entry: TranscriptEntry) -> list[ContentBlock]:
    message = entry.get("message")
    content: object = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    return [cast(ContentBlock, cast(object, block)) for block in cast(list[object], content) if isinstance(block, dict)]


def uncompressed_path(path: Path) -> Path:
    return path.with_suffix("") if path.suffix == ".zst" else path


def config_dirs() -> list[Path]:
    """List Claude config folders, including the configured override."""
    directories, _ = discover_claude_config_dirs()
    return directories


def discover_claude_config_dirs(*, check_deadline: Callable[[], None] | None = None
                               ) -> tuple[list[Path], OSError | RuntimeError | None]:
    """Return the readable Claude config folders and the first discovery error."""
    directories: set[Path] = set()
    first_error: OSError | RuntimeError | None = None
    opened = False
    try:
        with os.scandir(Path.home()) as entries:
            opened = True
            for entry in entries:
                if check_deadline is not None:
                    check_deadline()
                if not entry.name.startswith(".claude"):
                    continue
                path = Path(entry.path)
                try:
                    if stat.S_ISDIR(path.stat().st_mode):
                        directories.add(path)
                except FileNotFoundError:
                    continue
                except OSError as error:
                    first_error = first_error or error
    except (OSError, RuntimeError) as error:
        if opened or not isinstance(error, FileNotFoundError):
            first_error = first_error or error
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    if override:
        try:
            directories.add(Path(override).expanduser())
        except RuntimeError as error:
            first_error = first_error or error
    return sorted(directories), first_error


def codex_transcript_homes(extra_homes: Iterable[Path] = ()) -> list[Path]:
    """List transcript homes with the configured home first, without login filtering."""
    root = Path.home()
    numbered = sorted((home for home in root.glob(".codex*")
                       if re.fullmatch(r"\.codex[0-9]+", home.name) and home.is_dir()),
                      key=lambda home: int(home.name.removeprefix(".codex")))
    homes = [Path(configured).expanduser()] if (configured := os.environ.get("CODEX_HOME")) else []
    homes.extend(home.expanduser() for home in extra_homes)
    homes.extend((root / ".codex", *numbered))
    distinct: dict[Path, Path] = {}
    for home in homes:
        _ = distinct.setdefault(home.resolve(), home)
    return list(distinct.values())


def transcript_paths(root: Path, pattern: str = "**/*.jsonl") -> list[Path]:
    """Find each logical transcript once, with the plain file preferred."""
    found: dict[Path, Path] = {}
    for suffix in (".zst", ""):
        for path in root.glob(pattern + suffix):
            found[uncompressed_path(path)] = path
    return sorted(found.values(), key=str)


def claude_helper_transcripts(projects: Path, session_id: str) -> list[Path]:
    """Find helper transcripts within the main session's folders."""
    return transcript_paths(projects, f"*/{session_id}/subagents/agent-*.jsonl")


def claude_transcript_candidates(config_dir: Path, session_id: str) -> Generator[Path]:
    """Yield one logical path per project. Report directory read errors to the caller."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
        raise ValueError("invalid Claude session ID")
    opened = False
    try:
        with os.scandir(config_dir / "projects") as projects:
            opened = True
            for project in projects:
                yield Path(project.path) / f"{session_id}.jsonl"
    except FileNotFoundError as error:
        if not opened:
            raise
        raise OSError(f"Cannot read the projects folder for {config_dir}. {error}") from error


def transcript_stems(root: Path) -> list[str]:
    """Name each plain or compressed transcript under root once, without a path for each file."""
    stems: dict[str, None] = {}
    for _, _, names in os.walk(root):
        for name in names:
            if (logical := name.removesuffix(".zst")).endswith(".jsonl"):
                stems[logical.removesuffix(".jsonl")] = None
    return list(stems)


def distinct_files(paths: Iterable[Path]) -> list[Path]:
    """Merge aliases in a small list of transcript matches."""
    return sorted({path.resolve() for path in paths})


def in_account_projects(source: Path) -> bool:
    """Whether a resolved transcript is in a project folder of a Claude account in the password-file home."""
    projects = source.parent.parent
    account = projects.parent
    home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    return projects.name == "projects" and account.name.startswith(".claude") and account.parent == home


def transcript_source(path: Path) -> Path:
    if path.suffix == ".zst":
        return path
    try:
        _ = path.stat()
        return path
    except FileNotFoundError:
        pass
    compressed = path.with_suffix(path.suffix + ".zst")
    try:
        _ = compressed.stat()
        return compressed
    except FileNotFoundError:
        return path


def _decoder_command(source: Path | None = None) -> list[str]:
    command = ["zstd", "-q", "-d", "-c"]
    if source is not None:
        command.extend(("--", str(source)))
    return command


def decompress_transcript(source: Path | BinaryIO, output: BinaryIO, *, timeout: float | None = None) -> None:
    """Decode a compressed transcript to the caller's stream."""
    path = source if isinstance(source, Path) else None
    archive = None if isinstance(source, Path) else source
    _ = subprocess.run(_decoder_command(path), stdin=archive, stdout=output, stderr=subprocess.PIPE,
                       check=True, timeout=timeout)


def decompress_transcript_with_progress(source: Path, output: BinaryIO, stall_seconds: float) -> None:
    """Stop the decoder if the output does not grow within the limit."""
    command = _decoder_command(source)
    size = os.fstat(output.fileno()).st_size
    last_progress = time.monotonic()
    with tempfile.TemporaryFile() as errors, subprocess.Popen(command, stdout=output, stderr=errors) as decoder:
        while True:
            try:
                status = decoder.wait(timeout=min(1, stall_seconds))
            except subprocess.TimeoutExpired:
                current = os.fstat(output.fileno()).st_size
                now = time.monotonic()
                if current > size:
                    size = current
                    last_progress = now
                elif now - last_progress >= stall_seconds:
                    decoder.kill()
                    raise TimeoutError(f"The decoder produced no bytes in {stall_seconds:g} seconds.") from None
                continue
            if status:
                _ = errors.seek(0)
                raise subprocess.CalledProcessError(status, command, stderr=errors.read())
            return


@contextmanager
def open_transcript(path: Path, *, decode_timeout: float | None = None) -> Generator[BinaryIO]:
    """Keep decompression outside memory and permit existing readers to seek."""
    source = transcript_source(path)
    if source.suffix != ".zst":
        with source.open("rb") as stream:
            yield stream
        return
    try:
        storage = tempfile.TemporaryFile()
    except FileNotFoundError as error:
        raise OSError(f"Cannot create temporary storage for transcript {source}. {error}") from error
    with storage as stream:
        archive = source.open("rb")
        try:
            with archive:
                try:
                    decompress_transcript(archive, stream, timeout=decode_timeout)
                except FileNotFoundError as error:
                    raise OSError(f"Cannot start zstd for transcript {source}. {error}") from error
        except FileNotFoundError as error:
            raise OSError(f"Cannot close transcript {source}. {error}") from error
        except subprocess.TimeoutExpired as error:
            raise TimeoutError(f"{source}: transcript decode timed out") from error
        try:
            _ = stream.seek(0)
        except FileNotFoundError as error:
            raise OSError(f"Cannot rewind the decoded transcript {source}. {error}") from error
        yield stream


def compressed_transcript_lines(path: Path) -> Generator[bytes]:
    """Read compressed transcript lines in order through a pipe."""
    command = ["zstd", "-q", "-d", "-c"]
    with path.open("rb") as source, subprocess.Popen(
        command, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as decoder:
        assert decoder.stdout is not None
        with decoder.stdout:
            yield from decoder.stdout
        if status := decoder.wait():
            raise subprocess.CalledProcessError(status, command)


def transcript_lines(path: Path) -> Generator[bytes]:
    """Yield plain or compressed transcript lines without writing a file."""
    source = transcript_source(path)
    if source.suffix == ".zst":
        try:
            yield from compressed_transcript_lines(source)
        except subprocess.CalledProcessError as error:
            raise OSError(f"Cannot decompress transcript {source}: {error}") from error
        return
    with source.open("rb") as stream:
        yield from stream


def compress_transcript(path: Path, output: BinaryIO) -> int:
    """Write zstd data and return its size without removing the transcript."""
    _ = subprocess.run(["zstd", "-q", "-c", "--", str(path)],
                       stdout=output, stderr=subprocess.PIPE, check=True)
    return output.tell()


class TranscriptState(str, Enum):
    GROWING = "growing"
    SEALED = "sealed"


class FirstTranscript(Enum):
    NO_PREDECESSOR = "first transcript"


class FreshIndex(Enum):
    NO_PREFIX = "fresh index"


class ReleaseReference(Enum):
    CURRENT = "release the current reference"


class ReferenceSelection(Enum):
    ALL = "all history references"


class HistoryViewMode(Enum):
    TAKEOVER = "sealed takeover history"
    PRESTAGE = "growing history prefix"


class HistoryGap(OSError):
    """The required transcript bytes cannot be verified."""


class HistorySourceDeleted(HistoryGap):
    """A required source file is missing."""


@dataclass(frozen=True)
class ManifestId:
    host: str
    digest: str

    def __post_init__(self) -> None:
        if not self.host or not re.fullmatch(r"[0-9a-f]{64}", self.digest):
            raise ValueError("invalid history manifest ID")

    @classmethod
    def from_bytes(cls, data: bytes) -> Self:
        return cls(**cast(_ManifestIdFields, json.loads(data)))


@dataclass(frozen=True)
class TranscriptSource:
    host: str
    family: Literal["claude", "codex"]
    native_id: str
    path: Path

    def __post_init__(self) -> None:
        if (not self.host or self.family not in ("claude", "codex")
                or not re.fullmatch(r"[\w-]+", self.native_id) or not self.path.is_absolute()
                or uncompressed_path(self.path).suffix != ".jsonl"):
            raise ValueError(f"invalid transcript source {self.path}")
        object.__setattr__(self, "path", uncompressed_path(self.path))


@dataclass(frozen=True)
class TranscriptExtent:
    offset: int
    size: int
    digest: str

    def __post_init__(self) -> None:
        if self.offset < 0 or self.size <= 0 or not re.fullmatch(r"[0-9a-f]{64}", self.digest):
            raise ValueError("invalid transcript extent")

    def matches(self, data: bytes) -> bool:
        return len(data) == self.size and sha256(data).hexdigest() == self.digest


@dataclass(frozen=True)
class CompletePrefix:
    """The index contains every complete record through the given offset."""

    pending_bytes: int = 0
    pending_digest: str = ""

    def __post_init__(self) -> None:
        digest_valid = bool(re.fullmatch(r"[0-9a-f]{64}", self.pending_digest))
        if (self.pending_bytes < 0 or digest_valid != bool(self.pending_bytes)
                or (not self.pending_bytes and self.pending_digest)):
            raise ValueError("invalid observed transcript tail")


@dataclass(frozen=True)
class MissingTranscriptBytes:
    offset: int
    reason: str


@dataclass(frozen=True)
class SavedToolResult:
    """A Claude tool result with extents in the manifest transfer."""

    name: str
    record_offset: int
    start: int
    extents: tuple[TranscriptExtent, ...]

    def __post_init__(self) -> None:
        if not self.name or self.name in (".", "..") or Path(self.name).name != self.name:
            raise ValueError("invalid saved tool result name")

    def path(self, source: TranscriptSource) -> Path:
        return source.path.parent / source.native_id / "tool-results" / self.name


class NativeTranscriptPage(Enum):
    TRANSCRIPT = "native transcript"


class _ManifestIdFields(TypedDict):
    host: str
    digest: str


class _SourceFields(TypedDict):
    host: str
    family: Literal["claude", "codex"]
    native_id: str
    path: str


class _ExtentFields(TypedDict):
    offset: int
    size: int
    digest: str


class _PrefixFields(TypedDict):
    pending_bytes: int
    pending_digest: str


class _GapFields(TypedDict):
    offset: int
    reason: str


class _SavedResultFields(TypedDict):
    name: str
    record_offset: int
    start: int
    extents: list[_ExtentFields]


class _ManifestFields(TypedDict):
    source: _SourceFields
    state: str
    predecessor: _ManifestIdFields | Literal[False]
    extents: list[_ExtentFields]
    coverage: _PrefixFields | _GapFields
    observed_prefixes: list[_ManifestIdFields]
    tool_results: list[_SavedResultFields]


@dataclass(frozen=True)
class HistoryManifest:
    source: TranscriptSource
    state: TranscriptState
    predecessor: ManifestId | FirstTranscript
    extents: tuple[TranscriptExtent, ...]
    coverage: CompletePrefix | MissingTranscriptBytes
    observed_prefixes: tuple[ManifestId, ...] = ()
    tool_results: tuple[SavedToolResult, ...] = ()

    def to_bytes(self) -> bytes:
        predecessor = asdict(self.predecessor) if isinstance(self.predecessor, ManifestId) else False
        source = {**asdict(self.source), "path": str(self.source.path)}
        return json.dumps({
            "source": source, "state": self.state.value, "predecessor": predecessor,
            "extents": [asdict(extent) for extent in self.extents], "coverage": asdict(self.coverage),
            "observed_prefixes": [asdict(prefix) for prefix in self.observed_prefixes],
            "tool_results": [asdict(result) for result in self.tool_results],
        }, sort_keys=True, separators=(",", ":")).encode("utf-8")

    @classmethod
    def from_bytes(cls, data: bytes) -> Self:
        try:
            fields = cast(_ManifestFields, json.loads(data))
            source = fields["source"]
            location = TranscriptSource(source["host"], source["family"], source["native_id"], Path(source["path"]))
            predecessor = fields["predecessor"]
            extents = tuple(TranscriptExtent(**extent) for extent in fields["extents"])
            offset = 0
            for extent in extents:
                if extent.offset != offset:
                    raise ValueError("transcript extents are not contiguous")
                offset += extent.size
            state = TranscriptState(fields["state"])
            coverage = fields["coverage"]
            observed = (MissingTranscriptBytes(**coverage) if "reason" in coverage else
                        CompletePrefix(**coverage))
            if isinstance(observed, CompletePrefix) and (
                    state is TranscriptState.SEALED and (observed.pending_bytes or not extents)):
                raise ValueError("invalid transcript coverage")
            tool_results: list[SavedToolResult] = []
            names: set[str] = set()
            transcript_end = offset
            for result in fields["tool_results"]:
                saved = SavedToolResult(result["name"], result["record_offset"], result["start"],
                                        tuple(TranscriptExtent(**part) for part in result["extents"]))
                if (location.family != "claude" or saved.name in names or saved.start != offset
                        or not 0 <= saved.record_offset < transcript_end):
                    raise ValueError("invalid saved tool result")
                names.add(saved.name)
                for part in saved.extents:
                    if part.offset != offset:
                        raise ValueError("saved tool result extents are not contiguous")
                    offset += part.size
                tool_results.append(saved)
            return cls(location, state, FirstTranscript.NO_PREDECESSOR if predecessor is False else
                       ManifestId(**predecessor), extents, observed,
                       tuple(ManifestId(**item) for item in fields["observed_prefixes"]), tuple(tool_results))
        except (TypeError, KeyError, ValueError) as error:
            raise HistoryGap(f"invalid history manifest: {error}") from error

    @property
    def end(self) -> int:
        return self.extents[-1].offset + self.extents[-1].size if self.extents else 0

    def require_coverage(self) -> None:
        if isinstance(self.coverage, MissingTranscriptBytes):
            raise HistoryGap(f"{self.source.path} at byte {self.coverage.offset}: {self.coverage.reason}")

    def require_sealed(self) -> None:
        self.require_coverage()
        if self.state is TranscriptState.GROWING:
            raise HistoryGap(f"{self.source.path}: the source has an unsealed tail at byte {self.end}")


def _digest(data: bytes) -> str:
    return sha256(data).hexdigest()


@dataclass(frozen=True)
class HistoryPageLimits:
    page_bytes: int
    native_line_chars: int


def history_page_limits() -> HistoryPageLimits:
    from scripts.lib import conf

    settings = conf.read_or_repository("transcript_retention")
    return HistoryPageLimits(settings.whole("history_page_bytes"), settings.whole("native_line_chars"))


def _seal_extent(extents: list[TranscriptExtent], offset: int, data: bytes) -> int:
    extents.append(TranscriptExtent(offset, len(data), _digest(data)))
    return offset + len(data)


_SAVED_OUTPUT_PATH = re.compile(
    r"(?:Output too large[^\r\n]*?\.[ \t]*(?:\r?\n)?)?(?:Full output saved to:|Saved to:)[ \t]*([^\r\n]+)")


def _record_fields(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _record_parts(value: object) -> Iterator[dict[str, object]]:
    if isinstance(value, list):
        yield from (_record_fields(item) for item in cast(list[object], value))


def _persisted_output_paths(texts: Iterable[object]) -> Iterator[str]:
    opening, closing = "<persisted-output>", "</persisted-output>"
    for value in texts:
        if not isinstance(value, str):
            continue
        text = value.strip()
        if text.startswith(opening) and text.endswith(closing):
            body = text.removeprefix(opening).removesuffix(closing).strip()
            if match := _SAVED_OUTPUT_PATH.match(body):
                yield match[1]


def _saved_output_names(record: dict[str, object], source: TranscriptSource) -> Iterator[str]:
    if source.family != "claude" or record.get("type") != "user":
        return
    results = _record_parts(_record_fields(record.get("message")).get("content"))
    for result in results:
        if result.get("type") != "tool_result":
            continue
        content = result.get("content")
        texts = (content,) if isinstance(content, str) else tuple(
            item["text"] for item in _record_parts(content) if item.get("type") == "text" and "text" in item)
        metadata = _record_fields(record.get("toolUseResult"))
        paths = list(_persisted_output_paths(texts))
        if isinstance(saved_path := metadata.get("persistedOutputPath"), str):
            paths.append(saved_path)
        for value in paths:
            path = Path(value.strip())
            if path.parts[-3:-1] == (source.native_id, "tool-results"):
                yield path.name


def _scan_extents(stream: BinaryIO, size: int, extents: list[TranscriptExtent], offset: int,
                  state: TranscriptState, source: TranscriptSource,
                  saved_outputs: dict[str, int], page_bytes: int) -> CompletePrefix | MissingTranscriptBytes:
    page = bytearray()
    coverage: CompletePrefix | MissingTranscriptBytes = CompletePrefix()
    while stream.tell() < size:
        record_at = stream.tell()
        record = stream.readline(size - record_at)
        if not record:
            coverage = MissingTranscriptBytes(record_at, "the source became shorter during indexing")
            break
        if not record.endswith(b"\n"):
            coverage = (MissingTranscriptBytes(record_at, "torn transcript record") if state is TranscriptState.SEALED
                        else CompletePrefix(len(record), _digest(record)))
            break
        try:
            item = cast(object, json.loads(record))
            if not isinstance(item, dict):
                raise ValueError("expected a JSON object")
        except (ValueError, RecursionError):
            coverage = MissingTranscriptBytes(record_at, "invalid transcript record")
            break
        for name in _saved_output_names(cast(dict[str, object], item), source):
            _ = saved_outputs.setdefault(name, record_at)
        if len(page) + len(record) > page_bytes and page:
            offset = _seal_extent(extents, offset, bytes(page))
            page.clear()
        for start in range(0, len(record), page_bytes):
            chunk = record[start:start + page_bytes]
            if len(chunk) == page_bytes:
                offset = _seal_extent(extents, offset, chunk)
            else:
                page.extend(chunk)
    if page:
        _ = _seal_extent(extents, offset, bytes(page))
    if not extents and state is TranscriptState.SEALED and isinstance(coverage, CompletePrefix):
        return MissingTranscriptBytes(0, "the transcript is empty")
    return coverage


def _index_tool_results(source: TranscriptSource, offset: int, references: dict[str, int],
                        previous: tuple[SavedToolResult, ...], page_bytes: int) -> tuple[SavedToolResult, ...]:
    prior = {result.name: result for result in previous}
    indexed: list[SavedToolResult] = []
    for name, record_offset in references.items():
        result = SavedToolResult(name, record_offset, offset, ())
        extents: list[TranscriptExtent] = []
        try:
            path = _owned_tool_result(source, result)
            before = SourceVersion.read(path)
            with path.open("rb") as stream:
                if (old := prior.get(name)) is None:
                    while data := stream.read(page_bytes):
                        offset = _seal_extent(extents, offset, data)
                else:
                    for part in old.extents:
                        if not part.matches(stream.read(part.size)):
                            raise HistoryGap(f"saved tool result changed: {path}")
                        extents.append(TranscriptExtent(offset, part.size, part.digest))
                        offset += part.size
                    if stream.read(1):
                        raise HistoryGap(f"saved tool result changed: {path}")
            if before != SourceVersion.read(path):
                raise HistoryGap(f"saved tool result changed while indexing {path}")
        except OSError as error:
            raise HistoryGap(f"cannot index saved tool result at byte {record_offset}: {error}") from error
        indexed.append(SavedToolResult(name, record_offset, result.start, tuple(extents)))
    return tuple(indexed)


def _owned_tool_result(source: TranscriptSource, result: SavedToolResult) -> Path:
    path = result.path(source)
    resolved = path.resolve(strict=True)
    if resolved != source.path.parent.resolve() / source.native_id / "tool-results" / result.name:
        raise HistoryGap(f"saved tool result is outside its session: {path}")
    return resolved


def _verified_extents(stream: BinaryIO, path: Path, extents: tuple[TranscriptExtent, ...],
                      requested: set[int], *, base: int = 0, seek: bool = False) -> Iterator[bytes]:
    for extent in extents:
        if seek:
            _ = stream.seek(extent.offset - base)
        data = stream.read(extent.size)
        if not extent.matches(data):
            raise HistoryGap(f"{path} at byte {extent.offset - base}: transcript bytes differ")
        if extent.offset in requested:
            yield data


@dataclass(frozen=True)
class NativeHistoryPage:
    manifest: ManifestId
    extent: TranscriptExtent
    path: Path
    raw_path: Path
    read_digest: str
    content: SavedToolResult | NativeTranscriptPage = NativeTranscriptPage.TRANSCRIPT

    @property
    def source_offset(self) -> int:
        """Return the byte offset in the original transcript or saved tool result."""
        return self.extent.offset - self.content.start if isinstance(self.content, SavedToolResult) else self.extent.offset


@dataclass(frozen=True)
class StagedHistory:
    head: ManifestId
    inventory: Path
    pages: tuple[NativeHistoryPage, ...]
    mode: HistoryViewMode

    def proof_pages(self) -> tuple[NativeHistoryPage, ...]:
        """Select the first, middle and final pages without duplicates."""
        if self.mode is HistoryViewMode.PRESTAGE or not self.pages:
            return ()
        indices = dict.fromkeys((0, len(self.pages) // 2, len(self.pages) - 1))
        return tuple(self.pages[index] for index in indices)


# The source sends only the requested bytes in offset order.
ReadHistoryExtents = Callable[[ManifestId, tuple[TranscriptExtent, ...]], AbstractContextManager[BinaryIO]]
CheckRemoteHistorySource = Callable[[ManifestId], None]


def _remote_history_unavailable(identity: ManifestId, extents: tuple[TranscriptExtent, ...]
                                ) -> AbstractContextManager[BinaryIO]:
    raise HistoryGap(f"no transport for {len(extents)} requested pages on {identity.host}")


@final
class HistoryStore:
    """Keep immutable manifests and file views in a private state directory."""

    def __init__(self, root: Path, *, local_host: str = "") -> None:
        self.root = root.absolute()
        self.local_host = local_host

    @staticmethod
    def _account_root() -> Path:
        return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/transcript-history"

    @staticmethod
    def configured_root() -> Path:
        from scripts.lib import conf

        if "CONF_DIR" in os.environ and conf.path("transcript_retention").is_file():
            settings = conf.read("transcript_retention")
            if root := settings.value("test_history_root", str, default="", recover_invalid=False):
                return settings.source.parent.resolve() / root
        return HistoryStore._account_root()

    @property
    def uses_account_root(self) -> bool:
        return self.root == self._account_root()

    @property
    def host(self) -> str:
        if self.local_host:
            return self.local_host
        from scripts.lib.machines import this_machine

        return this_machine()

    @contextmanager
    def cleanup_lock(self) -> Generator[None]:
        """Serialize retention with publication and release of references."""
        from scripts.lib import file_lock

        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with file_lock.exclusive(self.root / "cleanup.lock"):
            yield

    def _manifest_path(self, identity: ManifestId) -> Path:
        return self.root / "manifests" / f"{identity.digest}.json"

    def load_manifest(self, identity: ManifestId) -> HistoryManifest:
        try:
            data = self._manifest_path(identity).read_bytes()
        except OSError as error:
            raise HistoryGap(f"cannot read history manifest {identity.digest}: {error}") from error
        if _digest(data) != identity.digest:
            raise HistoryGap(f"history manifest digest differs for {identity.digest}")
        manifest = HistoryManifest.from_bytes(data)
        if manifest.source.host != identity.host:
            raise HistoryGap(f"history manifest host differs for {identity.digest}")
        return manifest

    def import_manifest(self, identity: ManifestId, data: bytes) -> None:
        """Install a manifest received from a source host."""
        from scripts.lib.atomic_file import write_bytes_atomic

        if _digest(data) != identity.digest or HistoryManifest.from_bytes(data).source.host != identity.host:
            raise HistoryGap(f"received a different history manifest for {identity.digest}")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self._manifest_path(identity)
        if not path.is_file():
            write_bytes_atomic(path, data, mode=0o400)
        _ = self.load_manifest(identity)

    def index(self, source: TranscriptSource, *, state: TranscriptState,
              predecessor: ManifestId | FirstTranscript = FirstTranscript.NO_PREDECESSOR,
              prefix: ManifestId | FreshIndex = FreshIndex.NO_PREFIX) -> ManifestId:
        """Index the complete records in one observed prefix of a local transcript."""
        if source.host != self.host:
            raise ValueError(f"index the transcript on {source.host}")
        page_bytes = history_page_limits().page_bytes
        previous_extents: tuple[TranscriptExtent, ...] = ()
        previous_tail = CompletePrefix()
        previous_results: tuple[SavedToolResult, ...] = ()
        observed_prefixes: tuple[ManifestId, ...] = ()
        if isinstance(prefix, ManifestId):
            previous = self.load_manifest(prefix)
            if previous.source != source or previous.predecessor != predecessor or previous.state is not TranscriptState.GROWING:
                raise ValueError("the prefix belongs to a different or sealed transcript")
            previous.require_coverage()
            assert isinstance(previous.coverage, CompletePrefix)
            previous_tail = previous.coverage
            previous_extents = previous.extents
            previous_results = previous.tool_results
            observed_prefixes = (*previous.observed_prefixes, prefix)
        references = {result.name: result.record_offset for result in previous_results}
        tool_results: tuple[SavedToolResult, ...] = ()
        extents: list[TranscriptExtent] = list(previous_extents)
        offset = previous_extents[-1].offset + previous_extents[-1].size if previous_extents else 0
        with self.cleanup_lock():
            if isinstance(predecessor, ManifestId):
                self.load_manifest(predecessor).require_sealed()
            try:
                with open_transcript(source.path) as stream:
                    size = stream.seek(0, os.SEEK_END)
                    _ = stream.seek(0)
                    for extent in previous_extents:
                        if not extent.matches(stream.read(extent.size)):
                            offset = extent.offset
                            raise HistoryGap("the indexed prefix changed")
                    if previous_tail.pending_bytes:
                        observed = stream.read(previous_tail.pending_bytes)
                        if len(observed) != previous_tail.pending_bytes or _digest(observed) != previous_tail.pending_digest:
                            raise HistoryGap("the observed transcript tail is missing or changed")
                        _ = stream.seek(offset)
                    coverage = _scan_extents(stream, size, extents, offset, state, source, references, page_bytes)
                    observed_size = stream.seek(0, os.SEEK_END)
                    if observed_size < size or (state is TranscriptState.SEALED and observed_size != size):
                        coverage = MissingTranscriptBytes(size, "the source changed while sealing")
                if isinstance(coverage, CompletePrefix):
                    extent_end = extents[-1].offset + extents[-1].size if extents else 0
                    tool_results = _index_tool_results(source, extent_end, references, previous_results, page_bytes)
            except (OSError, subprocess.SubprocessError) as error:
                coverage = MissingTranscriptBytes(offset, str(error))
            manifest = HistoryManifest(source, state, predecessor, tuple(extents), coverage,
                                       observed_prefixes, tool_results)
            data = manifest.to_bytes()
            identity = ManifestId(source.host, _digest(data))
            self.import_manifest(identity, data)
            return identity

    def lineage(self, head: ManifestId) -> tuple[tuple[ManifestId, HistoryManifest], ...]:
        lineage: list[tuple[ManifestId, HistoryManifest]] = []
        seen: set[ManifestId] = set()
        current: ManifestId | FirstTranscript = head
        while isinstance(current, ManifestId):
            if current in seen:
                raise HistoryGap(f"history manifest cycle at {current.digest}")
            seen.add(current)
            manifest = self.load_manifest(current)
            lineage.append((current, manifest))
            current = manifest.predecessor
        return tuple(reversed(lineage))

    def _reference_path(self, member: str) -> Path:
        if not member:
            raise ValueError("a history reference requires a member or operation ID")
        return self.root / "references" / f"{_digest(member.encode('utf-8'))}.json"

    def require_reference(self, member: str, head: ManifestId) -> None:
        """Check the member reference while the caller holds the cleanup lock."""
        try:
            current = ManifestId.from_bytes(self._reference_path(member).read_bytes())
        except FileNotFoundError as error:
            raise HistoryGap(f"history reference is missing for {member}") from error
        if current != head:
            raise HistoryGap(f"history reference changed for {member}")

    def publish_reference(self, member: str, head: ManifestId) -> None:
        """Protect all original sources before a continuing member changes session."""
        from scripts.lib.atomic_file import write_bytes_atomic

        with self.cleanup_lock():
            lineage = self.lineage(head)
            path = self._reference_path(member)
            try:
                current = ManifestId.from_bytes(path.read_bytes())
            except FileNotFoundError:
                current = head
            if current != head and not any(current == identity or current in manifest.observed_prefixes
                                           for identity, manifest in lineage):
                raise HistoryGap(f"history reference for {member} has a newer or different head")
            if current != head and any(current in manifest.observed_prefixes and isinstance(
                    manifest.coverage, MissingTranscriptBytes) for _, manifest in lineage):
                raise HistoryGap(f"the new history reference for {member} has missing bytes")
            for identity, manifest in lineage:
                source = manifest.source
                if source.host == self.host and not transcript_source(source.path).is_file():
                    error = HistorySourceDeleted(f"required transcript is missing: {source.path}")
                    self._record_gap(identity, error)
                    self._invalidate_source(source, str(error))
                    raise error
            write_bytes_atomic(path, json.dumps(asdict(head)).encode("utf-8"), mode=0o600)

    def remove_reference(self, member: str, expected: ManifestId | ReleaseReference = ReleaseReference.CURRENT
                         ) -> None:
        """Release one reference and dispose of copies that no reference protects."""
        from scripts.lib.atomic_file import sync_folder

        with self.cleanup_lock():
            path = self._reference_path(member)
            try:
                current = ManifestId.from_bytes(path.read_bytes())
            except FileNotFoundError:
                return
            if isinstance(expected, ManifestId) and current != expected:
                raise HistoryGap(f"history reference changed for {member}")
            remaining = {manifest.source for _, manifest in self._referenced_manifests(skip=path)}
            for _, manifest in self.lineage(current):
                if manifest.source not in remaining:
                    self._invalidate_source(manifest.source, "the final history reference ended")
            path.unlink()
            sync_folder(path.parent)

    def _referenced_manifests(self, *, skip: Path | ReferenceSelection = ReferenceSelection.ALL
                              ) -> Iterator[tuple[ManifestId, HistoryManifest]]:
        for path in (self.root / "references").glob("*.json"):
            if path == skip:
                continue
            try:
                head = ManifestId.from_bytes(path.read_bytes())
            except FileNotFoundError:
                continue
            except (TypeError, ValueError, OSError) as error:
                raise HistoryGap(f"invalid history reference {path}: {error}") from error
            yield from self.lineage(head)

    def retained_sources(self) -> set[Path]:
        """Return local logical sources while the caller holds the cleanup lock."""
        return {manifest.source.path.resolve() for _, manifest in self._referenced_manifests()
                if manifest.source.host == self.host}

    def _view_heads(self) -> Iterator[tuple[Path, ManifestId]]:
        for path in (self.root / "views").glob("*/*.head"):
            if not path.parent.is_symlink() and not path.is_symlink():
                yield path.with_suffix(".jsonl"), ManifestId.from_bytes(path.read_bytes())

    def _invalidate_source(self, source: TranscriptSource, reason: str) -> None:
        from scripts.lib.atomic_file import sync_folder

        source_key = _source_key(source)
        for namespace in (self.root / "views").glob("*"):
            folder = namespace / source_key
            if not namespace.is_symlink() and not folder.is_symlink() and folder.is_dir():
                shutil.rmtree(folder)
                sync_folder(namespace)
        for inventory, head in self._view_heads():
            if any(manifest.source == source for _, manifest in self.lineage(head)):
                _write_inventory_gap(inventory, source, reason)

    def require_sources_present(self, identity: ManifestId) -> None:
        """Check for required files on their source host without transferring bytes."""
        manifest = self.load_manifest(identity)
        if manifest.source.host != self.host:
            raise ValueError(f"check the history source on {manifest.source.host}")
        self._require_local_sources(manifest)

    def _require_local_sources(self, manifest: HistoryManifest) -> None:
        source = manifest.source
        for path in (transcript_source(source.path), *(result.path(source) for result in manifest.tool_results)):
            try:
                if stat.S_ISREG(path.stat().st_mode):
                    continue
            except FileNotFoundError:
                pass
            raise HistorySourceDeleted(f"required history file is missing: {path}")

    def reconcile_deleted_views(self, check_remote: CheckRemoteHistorySource) -> None:
        """Remove staged bytes when a source or saved result was deleted."""
        if not (self.root / "views").is_dir():
            return
        with self.cleanup_lock():
            missing: dict[TranscriptSource, str] = {}
            checked: set[ManifestId] = set()
            for _, head in self._view_heads():
                for identity, manifest in self.lineage(head):
                    source = manifest.source
                    if identity in checked:
                        continue
                    checked.add(identity)
                    try:
                        if source.host == self.host:
                            self._require_local_sources(manifest)
                        else:
                            check_remote(identity)
                    except HistorySourceDeleted as error:
                        missing[source] = str(error)
                        self._record_gap(identity, error)
                    except (OSError, ValueError, subprocess.SubprocessError) as error:
                        print(f"cannot check history source on {source.host}: {error}", file=sys.stderr)
            for source, reason in missing.items():
                self._invalidate_source(source, reason)

    def verify_sources(self, head: ManifestId, transfer: ReadHistoryExtents) -> None:
        """Check all origin files while the caller holds the cleanup lock."""
        for identity, manifest in self.lineage(head):
            try:
                manifest.require_sealed()
                if identity.host == self.host:
                    for data in self.export_extents(identity, ()):
                        raise HistoryGap(f"unexpected history data from {identity.host}: {len(data)} bytes")
                else:
                    with transfer(identity, ()) as stream:
                        if stream.read(1):
                            raise HistoryGap(f"unexpected history data from {identity.host}")
            except HistorySourceDeleted as error:
                self._record_gap(identity, error)
                self._invalidate_source(manifest.source, str(error))
                raise

    def _record_gap(self, identity: ManifestId, error: BaseException) -> None:
        from scripts.lib.atomic_file import write_bytes_atomic

        data = json.dumps({"manifest": asdict(identity), "reason": str(error)}).encode("utf-8")
        write_bytes_atomic(self.root / "gaps" / f"{identity.digest}.json", data, mode=0o600)

    def export_extents(self, identity: ManifestId, offsets: Iterable[int]) -> Iterator[bytes]:
        """Verify the source and yield the selected pages in offset order."""
        manifest = self.load_manifest(identity)
        requested = set(offsets)
        all_extents = (*manifest.extents, *(part for result in manifest.tool_results for part in result.extents))
        if manifest.source.host != self.host or not requested <= {extent.offset for extent in all_extents}:
            raise ValueError("invalid history export request")
        try:
            manifest.require_coverage()
            yield from self._export_transcript(identity, manifest, requested)
            for result in manifest.tool_results:
                path = _owned_tool_result(manifest.source, result)
                before = SourceVersion.read(path)
                with path.open("rb") as stream:
                    yield from _verified_extents(stream, path, result.extents, requested, base=result.start)
                    if stream.read(1) or before != SourceVersion.read(path):
                        raise HistoryGap(f"saved tool result changed: {path}")
        except FileNotFoundError as error:
            self._record_gap(identity, error)
            raise HistorySourceDeleted(f"required history file is missing: {error}") from error
        except (OSError, subprocess.SubprocessError) as error:
            self._record_gap(identity, error)
            raise HistoryGap(f"cannot verify {manifest.source.path}: {error}") from error

    def _export_transcript(self, identity: ManifestId, manifest: HistoryManifest,
                           requested: set[int]) -> Iterator[bytes]:
        from scripts.lib.atomic_file import write_bytes_atomic

        source = transcript_source(manifest.source.path)
        before = SourceVersion.read(source)
        proof = self.root / "verified" / f"{identity.digest}.json"
        saved = json.dumps(asdict(before)).encode("ascii")
        try:
            already_verified = proof.read_bytes() == saved
        except FileNotFoundError:
            already_verified = False
        selected = tuple(extent for extent in manifest.extents if extent.offset in requested)
        if already_verified and not selected:
            return
        with open_transcript(source) as stream:
            extents = selected if already_verified else manifest.extents
            yield from _verified_extents(stream, source, extents, requested, seek=already_verified)
            if not already_verified and manifest.state is TranscriptState.SEALED and stream.read(1):
                raise HistoryGap(f"{source} at byte {manifest.end}: bytes follow the sealed tail")
        after = SourceVersion.read(source)
        if before != after:
            if manifest.state is TranscriptState.SEALED or not before.was_extended_to(after):
                raise HistoryGap(f"the transcript changed during export: {source}")
        elif not already_verified:
            write_bytes_atomic(proof, saved, mode=0o400)

    def _stage_transcript(self, root: Path, identity: ManifestId, manifest: HistoryManifest,
                          transfer: ReadHistoryExtents, limits: HistoryPageLimits) -> Iterator[NativeHistoryPage]:
        from scripts.lib.atomic_file import write_bytes_atomic

        content: dict[TranscriptExtent, SavedToolResult | NativeTranscriptPage] = {
            part: NativeTranscriptPage.TRANSCRIPT for part in manifest.extents
        }
        for result in manifest.tool_results:
            content.update(dict.fromkeys(result.extents, result))
        raw_paths = {extent: _page_path(root, manifest.source, extent, owner) for extent, owner in content.items()}
        missing = tuple(extent for extent, path in raw_paths.items()
                        if not path.is_file() or not extent.matches(path.read_bytes()))
        if identity.host == self.host:
            exported = self.export_extents(identity, (extent.offset for extent in missing))
            for extent, data in zip(missing, exported, strict=True):
                write_bytes_atomic(raw_paths[extent], data, mode=0o400)
        else:
            error = ""
            with transfer(identity, missing) as stream:
                for extent in missing:
                    data = stream.read(extent.size)
                    if not extent.matches(data):
                        error = f"{identity.host} at byte {extent.offset}: transferred bytes differ"
                        break
                    write_bytes_atomic(raw_paths[extent], data, mode=0o400)
                if stream.read(1) and not error:
                    error = f"{identity.host}: unexpected bytes after history transfer"
                if error:
                    # Read to EOF so the sender can report a missing source.
                    while stream.read(limits.page_bytes):
                        pass
            if error:
                raise HistoryGap(error)
        for extent, raw_path in raw_paths.items():
            data = raw_path.read_bytes()
            if not extent.matches(data):
                raise HistoryGap(f"{raw_path}: staged bytes differ")
            path, read_digest = _native_page(raw_path, data, limits.native_line_chars)
            yield NativeHistoryPage(identity, extent, path, raw_path, read_digest, content[extent])

    def stage(self, head: ManifestId, access: str, *, transfer: ReadHistoryExtents = _remote_history_unavailable,
              mode: HistoryViewMode = HistoryViewMode.TAKEOVER,
              ) -> StagedHistory:
        """Stage the complete lineage before giving a reader any page paths."""
        from scripts.lib.atomic_file import write_bytes_atomic

        if not access:
            raise ValueError("history staging requires an access ID")
        limits = history_page_limits()
        root = self.root / "views" / _digest(access.encode("utf-8"))
        inventory = root / f"{head.digest}.jsonl"
        pages: list[NativeHistoryPage] = []
        with self.cleanup_lock():
            lineage = self.lineage(head)
            write_bytes_atomic(inventory.with_suffix(".head"), json.dumps(asdict(head)).encode("utf-8"), mode=0o400)
            for identity, manifest in lineage:
                try:
                    if mode is HistoryViewMode.TAKEOVER or identity != head:
                        manifest.require_sealed()
                    pages.extend(self._stage_transcript(root, identity, manifest, transfer, limits))
                except HistorySourceDeleted as error:
                    self._record_gap(identity, error)
                    self._invalidate_source(manifest.source, str(error))
                    raise
                except (OSError, subprocess.SubprocessError) as error:
                    self._record_gap(identity, error)
                    _write_inventory_gap(inventory, manifest.source, str(error))
                    raise HistoryGap(f"cannot stage {manifest.source.path}: {error}") from error
            lines: list[str] = []
            sources = {identity: manifest.source for identity, manifest in lineage}
            for page in pages:
                source = sources[page.manifest]
                entry: dict[str, object] = {
                    "host": source.host, "family": source.family, "native_id": source.native_id,
                    "offset": page.source_offset, "size": page.extent.size, "digest": page.extent.digest,
                    "read_digest": page.read_digest, "path": str(page.path), "raw_path": str(page.raw_path),
                }
                if isinstance(page.content, SavedToolResult):
                    entry.update({"tool_result": page.content.name, "record_offset": page.content.record_offset})
                lines.append(json.dumps(entry))
            for _, manifest in lineage:
                for result in manifest.tool_results:
                    if result.extents:
                        continue
                    path = root / _source_key(manifest.source) / "empty" / result.name
                    write_bytes_atomic(path, b"", mode=0o400)
                    source = manifest.source
                    lines.append(json.dumps({
                        "host": source.host, "family": source.family, "native_id": source.native_id,
                        "offset": 0, "size": 0, "digest": _digest(b""), "read_digest": _digest(b""),
                        "path": str(path), "raw_path": str(path),
                        "tool_result": result.name, "record_offset": result.record_offset,
                    }))
            write_bytes_atomic(inventory, ("\n".join(lines) + "\n").encode("utf-8"), mode=0o400)
        return StagedHistory(head, inventory, tuple(pages), mode)


def _source_key(source: TranscriptSource) -> str:
    return _digest(json.dumps([source.host, source.family, source.native_id, str(source.path)]).encode("utf-8"))


def _page_path(root: Path, source: TranscriptSource, extent: TranscriptExtent,
               content: SavedToolResult | NativeTranscriptPage) -> Path:
    shard = _digest(str(extent.offset).encode("ascii"))[:2]
    folder = root / _source_key(source) / shard
    if isinstance(content, SavedToolResult):
        return folder / f"{extent.offset:020d}-{extent.digest}.result"
    return folder / f"{extent.offset:020d}-{extent.digest}.jsonl"


def _write_inventory_gap(inventory: Path, source: TranscriptSource, reason: str) -> None:
    from scripts.lib.atomic_file import write_bytes_atomic

    entry = {"host": source.host, "family": source.family, "native_id": source.native_id, "gap": reason}
    write_bytes_atomic(inventory, (json.dumps(entry) + "\n").encode("utf-8"), mode=0o400)


@dataclass(frozen=True)
class SourceVersion:
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int

    @classmethod
    def read(cls, path: Path) -> Self:
        status = path.stat()
        return cls(status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns)

    def was_extended_to(self, later: Self) -> bool:
        return (later.device, later.inode) == (self.device, self.inode) and later.size > self.size


def _native_page(raw_path: Path, data: bytes, line_chars: int) -> tuple[Path, str]:
    """Give native Read short lines and keep the original bytes in the raw page."""
    from scripts.lib.atomic_file import write_bytes_atomic

    text = data.decode("utf-8", errors="backslashreplace")
    lines = text.split("\n")
    if text.encode("utf-8") == data and all(len(line) <= line_chars for line in lines):
        return raw_path, _digest(data)
    rendered = "\n".join("\n".join(line[start:start + line_chars]
                                   for start in range(0, len(line), line_chars))
                         for line in lines).encode("utf-8")
    digest = _digest(rendered)
    path = raw_path.with_suffix(f".{digest}.txt")
    if not path.is_file() or path.read_bytes() != rendered:
        write_bytes_atomic(path, rendered, mode=0o400)
    return path, digest
