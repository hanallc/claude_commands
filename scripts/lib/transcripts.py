"""Find transcript folders and open plain and compressed transcripts."""
from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from stat import S_ISDIR
import json
import os
import pwd
import re
import subprocess
import sys
import tempfile
import time
from typing import IO, BinaryIO, TypedDict, cast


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
                    if S_ISDIR(path.stat().st_mode):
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


def codex_transcript_homes(extra_homes: Iterable[Path] = (), *, check_deadline: Callable[[], None] | None = None) -> list[Path]:
    """List transcript homes with the configured home first, without login filtering."""
    root = Path.home()
    numbered: list[Path] = []
    for home in root.glob(".codex*"):
        if check_deadline:
            check_deadline()
        if re.fullmatch(r"\.codex[0-9]+", home.name) and home.is_dir():
            numbered.append(home)
    numbered.sort(key=lambda home: int(home.name.removeprefix(".codex")))
    homes = [Path(configured).expanduser()] if (configured := os.environ.get("CODEX_HOME")) else []
    homes.extend(home.expanduser() for home in extra_homes)
    homes.extend((root / ".codex", *numbered))
    distinct: dict[Path, Path] = {}
    for home in homes:
        if check_deadline:
            check_deadline()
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


def _first_rollout_day(thread_id: str) -> str:
    """Allow the previous UTC day because Codex uses the local date."""
    if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{12}", thread_id):
        return ""
    milliseconds = int(thread_id[:13].replace("-", ""), 16)
    try:
        day = datetime.fromtimestamp(milliseconds / 1000, timezone.utc).date()
    except (ValueError, OverflowError, OSError):
        return ""
    return (day - timedelta(days=1)).strftime("%Y/%m/%d")


def _rollout_files(root: Path, threads: frozenset[str], check_deadline: Callable[[], None] | None = None) -> Generator[tuple[str, str]]:
    """Skip date folders that precede all requested threads."""
    first = min((_first_rollout_day(key) for key in threads), default="")
    for folder, children, names in os.walk(root):
        if check_deadline:
            check_deadline()
        if first and children:
            parts = Path(folder).relative_to(root).parts
            if len(parts) < 3:
                width = 4 if not parts else 2
                length = (4, 7, 10)[len(parts)]
                children[:] = [child for child in children if len(child) != width or not child.isdigit()
                               or first[:length] <= "/".join((*parts, child))]
        for name in names:
            if check_deadline:
                check_deadline()
            logical = name.removesuffix(".zst")
            if logical.endswith(".jsonl") and (not threads or logical.removesuffix(".jsonl")[-36:] in threads):
                yield folder, name


_ALL_THREADS: frozenset[str] = frozenset()


def transcript_stems(root: Path, threads: frozenset[str] = _ALL_THREADS) -> list[str]:
    """Name each matching plain or compressed transcript once."""
    return list(dict.fromkeys(name.removesuffix(".zst").removesuffix(".jsonl")
                              for _, name in _rollout_files(root, threads)))


def codex_rollouts(root: Path, thread_id: str, *, check_deadline: Callable[[], None] | None = None) -> Generator[Path]:
    """Prefer the plain copy of each matching rollout."""
    if check_deadline:
        check_deadline()
    if len(thread_id) != 36 and not check_deadline:
        yield from transcript_paths(root, f"**/*{thread_id}.jsonl")
        return
    threads = frozenset((thread_id,)) if len(thread_id) == 36 else _ALL_THREADS
    for folder, name in _rollout_files(root, threads, check_deadline):
        if not threads and not name.removesuffix(".zst").endswith(f"{thread_id}.jsonl"):
            continue
        path = Path(folder) / name
        if path.suffix != ".zst" or not uncompressed_path(path).exists():
            yield path


def distinct_files(paths: Iterable[Path]) -> list[Path]:
    """Merge aliases in a small list of transcript matches."""
    return sorted({path.resolve() for path in paths})


def in_account_projects(source: Path) -> bool:
    """Whether a resolved transcript is in a project folder of a Claude account in the password-file home."""
    projects = source.parent.parent
    account = projects.parent
    home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    return projects.name == "projects" and account.name.startswith(".claude") and account.parent == home


def in_codex_account_sessions(source: Path, thread: str) -> bool:
    """Whether a resolved path is the rollout of the thread in a Codex account in the password-file home."""
    home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    if not source.is_relative_to(home):
        return False
    folders = source.relative_to(home).parts[:-1]
    return (len(folders) == 5 and folders[0].startswith(".codex") and folders[1] == "sessions"
            and bool(thread) and source.name.startswith("rollout-") and source.name.endswith(f"-{thread}.jsonl"))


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


@dataclass(frozen=True)
class ByteRange:
    """A part of the plain text of a transcript, from the start of one line to the end of a line."""

    start: int = 0
    end: int = sys.maxsize


WHOLE_FILE = ByteRange()


def _lines_before(stream: IO[bytes], offset: int, end: int) -> Iterator[bytes]:
    """Yield each line that ends at or before the end. The stream is at the offset."""
    for line in stream:
        offset += len(line)
        if offset > end:
            return
        yield line


def compressed_transcript_lines(path: Path, *, offset: int = 0, end: int = sys.maxsize) -> Generator[bytes]:
    """Read compressed transcript lines in order through a pipe. An early end stops the decoder."""
    command = ["zstd", "-q", "-d", "-c"]
    with path.open("rb") as source, subprocess.Popen(
        command, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as decoder:
        assert decoder.stdout is not None
        with decoder.stdout:
            if offset:
                from scripts.lib import operation_deadline

                # Blocks skip the prefix at the speed of the decoder.
                output: IO[bytes] = decoder.stdout
                left = offset
                while left and (block := output.read(min(left, 1 << 20))):
                    operation_deadline.check()
                    left -= len(block)
            if end < sys.maxsize:
                yield from _lines_before(decoder.stdout, offset, end)
                return
            yield from decoder.stdout
        if status := decoder.wait():
            raise subprocess.CalledProcessError(status, command)


def transcript_lines(path: Path, *, offset: int = 0, end: int = sys.maxsize) -> Generator[bytes]:
    """Yield plain or compressed transcript lines without writing a file."""
    source = transcript_source(path)
    if source.suffix == ".zst":
        try:
            yield from compressed_transcript_lines(source, offset=offset, end=end)
        except subprocess.CalledProcessError as error:
            raise OSError(f"Cannot decompress transcript {source}: {error}") from error
        return
    with source.open("rb") as stream:
        if offset:
            _ = stream.seek(offset)
        yield from stream if end == sys.maxsize else _lines_before(stream, offset, end)


def transcript_lines_from_end(path: Path) -> Iterator[bytes]:
    """Read newest entries first without loading the whole conversation."""
    with open_transcript(path) as stream:
        offset = stream.seek(0, os.SEEK_END)
        pending = b""
        while offset:
            size = min(offset, 65536)
            offset -= size
            _ = stream.seek(offset)
            lines = (stream.read(size) + pending).split(b"\n")
            pending = lines[0]
            yield from reversed(lines[1:])
        if pending:
            yield pending


def compress_transcript(path: Path, output: BinaryIO) -> int:
    """Write zstd data and return its size without removing the transcript."""
    _ = subprocess.run(["zstd", "-q", "-c", "--", str(path)],
                       stdout=output, stderr=subprocess.PIPE, check=True)
    return output.tell()
