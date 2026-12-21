"""Check the installed cargo-style and read tree inventories and blob names."""

from __future__ import annotations

from array import array
from collections.abc import Generator, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from functools import cache
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from threading import Lock
from typing import TYPE_CHECKING, BinaryIO, Literal, cast
import zlib

from scripts.style import style_config
from scripts.style.git_process import TreeEntry

if TYPE_CHECKING:
    from scripts.style import declarations, style_footprint


class ReaderError(RuntimeError):
    """The reader installation is incompatible or cannot provide the requested facts."""


class NameWordClass(Enum):
    """The character class of the caller's word search."""

    POSIX_ALNUM = "posix_alnum"
    ASCII = "ascii"


def names_word_class(locale: tuple[str, ...]) -> NameWordClass:
    """Select the word class from LC_ALL, LC_CTYPE, and LANG in priority order."""
    effective = next((value for value in locale if value), "C").lower().replace("-", "")
    return NameWordClass.POSIX_ALNUM if "utf8" in effective else NameWordClass.ASCII


@dataclass(frozen=True)
class TreeInventory:
    """The root tree and the complete inventory of one revision."""

    commit: str
    tree: str
    entries: dict[str, TreeEntry]


@dataclass(frozen=True)
class UnreadableNames:
    """The reason that a blob has no readable word set."""

    reason: str


class UnreadableReason(Enum):
    """The unavailable blob or token state reported by the reader."""

    MISSING_BLOB = "missing_blob"
    NOT_UTF8 = "not_utf8"
    TOKEN_SPANS = "token_spans"


@dataclass(frozen=True)
class UnreadableFact:
    """The blob or requested token reading is unavailable."""

    reason: UnreadableReason


@dataclass(frozen=True)
class CodeIdentity:
    """The SHA-256 identity of code tokens and inner documentation comments."""

    digest: bytes


@dataclass(frozen=True)
class NoCrateLibrary:
    """The module move has no library name outside its crate."""


@dataclass(frozen=True)
class ModuleMove:
    """One module move with its resolved crate context."""

    old: str
    new: str
    file_module: style_footprint.CrateModule
    parent: tuple[str, ...]
    library: str | NoCrateLibrary

    def wire(self) -> dict[str, object]:
        """Write the context expected by the reader's module query."""
        return {"old": self.old, "new": self.new,
                "file_module": {"crate": list(self.file_module)} if isinstance(self.file_module, tuple) else "outside_crate",
                "parent": list(self.parent),
                "library": {"name": self.library} if isinstance(self.library, str) else "none"}


@dataclass(frozen=True)
class ModuleQuery:
    """The module moves to inspect within one blob and file path."""

    blob: str
    path: str
    moves: tuple[ModuleMove, ...]

    def wire(self) -> dict[str, object]:
        """Write one query without reading source in Python."""
        return {"blob": self.blob, "path": self.path, "moves": [move.wire() for move in self.moves]}


class ModuleSiteRefusal(Enum):
    """The reader cannot prove a module move's reference sites."""

    NO_RENAMED_TEXT = "no_renamed_text"
    UNCERTAIN_MODULE_PATH = "uncertain_module_path"


class ModulePathForm(Enum):
    """A module path that is implicit or cannot be resolved."""

    DEFAULT = "default"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class ModuleDeclarationFact:
    """One module declaration in the reader's source order."""

    name: str
    scope: tuple[str, ...]
    path: str | ModulePathForm


@dataclass(frozen=True)
class ModuleScanFact:
    """The module declarations without a dependency on the scheduler."""

    declarations: tuple[ModuleDeclarationFact, ...]


@dataclass(frozen=True)
class BlobFacts:
    """Compressed facts and compact token positions for one Rust blob."""

    archived_words: bytes
    archived_kinds: bytes
    token_starts: array[int]
    token_lines: array[int]
    archived_declarations: bytes
    archived_name_sites: bytes
    archived_modules: bytes | UnreadableFact
    code: CodeIdentity | UnreadableFact

    def tokens(self) -> tuple[style_footprint.TokenSpan, ...]:
        """Expand tokens for the current consumer without retaining them."""
        from scripts.style import style_footprint
        words = cast(list[str], json.loads(zlib.decompress(self.archived_words)))
        kinds = cast(list[Literal["identifier", "literal", "punctuation", "unknown"]],
                     json.loads(zlib.decompress(self.archived_kinds)))
        return tuple(style_footprint.TokenSpan(style_footprint.Token(word, kind), start, start + len(word))
                     for word, kind, start in zip(words, kinds, self.token_starts, strict=True))

    def declared_file(self, text: str) -> declarations.DeclaredFile:
        """Restore the existing declaration type from the reader's compact facts."""
        from scripts.style import declarations
        try:
            value = json_object(cast(object, json.loads(zlib.decompress(self.archived_declarations))))
            return declarations.decode_reader_fact(text, value, self.archived_words, self.archived_kinds,
                                                   self.token_starts, self.token_lines)
        except (KeyError, TypeError, ValueError) as error:
            raise ReaderError(f"the reader returned invalid declaration facts: {error}") from error

    def name_sites(self, file: declarations.DeclaredFile) -> tuple[declarations.NameSites | declarations.UnreadableBody, ...]:
        """Restore body name sites in the declaration order."""
        try:
            from scripts.style import declarations
            readings: list[declarations.NameSites | declarations.UnreadableBody] = []
            values = json_list(cast(object, json.loads(zlib.decompress(self.archived_name_sites))))
            for item, value in zip(file.declared_items, values, strict=True):
                readings.append(_name_site(value, declarations.item_body(file, item)))
            return tuple(readings)
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise ReaderError(f"the reader returned invalid name sites: {error}") from error

    def name_site(self, file: declarations.DeclaredFile, number: int,
                  body: declarations.ReadableBody) -> declarations.NameSites | declarations.UnreadableBody:
        """Read one item's name sites without expanding the other bodies."""
        try:
            values = json_list(cast(object, json.loads(zlib.decompress(self.archived_name_sites))))
            if len(values) != len(file.declared_items):
                raise ValueError("the reader returned different item and name site counts")
            return _name_site(values[number], body)
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise ReaderError(f"the reader returned invalid name sites: {error}") from error

    def module_scan(self) -> ModuleScanFact | UnreadableFact:
        """Decode module declarations without importing the refill scheduler."""
        try:
            if isinstance(self.archived_modules, UnreadableFact):
                return self.archived_modules
            value = json_object(cast(object, json.loads(zlib.decompress(self.archived_modules))))
            found: list[ModuleDeclarationFact] = []
            for entry in json_list(value["declarations"]):
                row = json_object(entry)
                path = row["path"]
                location = ModulePathForm(path) if isinstance(path, str) else json_text(json_object(path)["literal"])
                found.append(ModuleDeclarationFact(json_text(row["name"]),
                             tuple(json_text(name) for name in json_list(row["scope"])), location))
            return ModuleScanFact(tuple(found))
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise ReaderError(f"the reader returned invalid module declarations: {error}") from error


def _name_site(value: object, body: declarations.ReadableBody | declarations.UnreadableBody
               ) -> declarations.NameSites | declarations.UnreadableBody:
    from scripts.style import declarations

    if value == "unreadable" or isinstance(body, declarations.UnreadableBody):
        return declarations.UnreadableBody()
    sites = tuple((json_integer(pair[0]), json_integer(pair[1]))
                  for pair in (json_list(site) for site in json_list(json_object(value)["sites"])))
    return declarations.NameSites("\n".join(body.lines), sites)


class SourceFactCache:
    """Share compact reader facts in one temporary database."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection: sqlite3.Connection = connection
        cache_size, = cast(tuple[int], connection.execute("PRAGMA cache_size").fetchone())
        page_size, = cast(tuple[int], connection.execute("PRAGMA page_size").fetchone())
        self.memory_budget: int = cache_size * page_size if cache_size > 0 else -cache_size * 1024
        _ = connection.execute("CREATE TABLE blob_facts (blob TEXT PRIMARY KEY, words BLOB, kinds BLOB, starts BLOB, "
                               + "lines BLOB, declarations BLOB, names BLOB, modules, code) WITHOUT ROWID")
        _ = connection.execute("CREATE TABLE declaration_facts (blob TEXT PRIMARY KEY, value) WITHOUT ROWID")
        _ = connection.execute("CREATE TABLE item_bodies (blob TEXT, item INTEGER, value BLOB, "
                               + "PRIMARY KEY (blob, item)) WITHOUT ROWID")

    def blob(self, blob: str) -> BlobFacts | None:
        row = cast(tuple[bytes, bytes, bytes, bytes, bytes, bytes, bytes | str, bytes | str] | None,
                   self.connection.execute("SELECT words,kinds,starts,lines,declarations,names,modules,code "
                                           + "FROM blob_facts WHERE blob=?", (blob,)).fetchone())
        if row is None:
            return None
        words, kinds, starts, lines, items, names, modules, code = row
        return BlobFacts(words, kinds, array("I", starts), array("I", lines), items, names,
                         UnreadableFact(UnreadableReason(modules)) if isinstance(modules, str) else modules,
                         UnreadableFact(UnreadableReason(code)) if isinstance(code, str) else CodeIdentity(code))

    def store_blob(self, blob: str, facts: BlobFacts) -> None:
        modules, code = facts.archived_modules, facts.code
        _ = self.connection.execute("INSERT OR IGNORE INTO blob_facts VALUES (?,?,?,?,?,?,?,?,?)",
                                    (blob, facts.archived_words, facts.archived_kinds, facts.token_starts.tobytes(),
                                     facts.token_lines.tobytes(), facts.archived_declarations, facts.archived_name_sites,
                                     modules.reason.value if isinstance(modules, UnreadableFact) else modules,
                                     code.reason.value if isinstance(code, UnreadableFact) else code.digest))

    def declarations(self, blob: str) -> bytes | UnreadableFact | None:
        row = cast(tuple[bytes | str] | None, self.connection.execute(
            "SELECT value FROM declaration_facts WHERE blob=?", (blob,)).fetchone())
        if row is not None:
            value = row[0]
            return UnreadableFact(UnreadableReason(value)) if isinstance(value, str) else value
        full = cast(tuple[bytes] | None, self.connection.execute(
            "SELECT declarations FROM blob_facts WHERE blob=?", (blob,)).fetchone())
        return full[0] if full is not None else None

    def store_declarations(self, blob: str, reading: bytes | UnreadableFact) -> None:
        if isinstance(reading, UnreadableFact) and reading.reason == UnreadableReason.MISSING_BLOB:
            return
        value = reading.reason.value if isinstance(reading, UnreadableFact) else reading
        _ = self.connection.execute("INSERT OR IGNORE INTO declaration_facts VALUES (?,?)", (blob, value))

    def body(self, key: tuple[str, int]) -> declarations.ReadableBody | declarations.UnreadableBody | None:
        from scripts.style import declarations

        row = cast(tuple[bytes | None] | None, self.connection.execute(
            "SELECT value FROM item_bodies WHERE blob=? AND item=?", key).fetchone())
        if row is None:
            return None
        if row[0] is None:
            return declarations.UnreadableBody()
        return declarations.ReadableBody(tuple(cast(list[str], json.loads(zlib.decompress(row[0])))))

    def store_body(self, key: tuple[str, int], body: declarations.ReadableBody | declarations.UnreadableBody) -> None:
        from scripts.style import declarations

        value = _archive(body.lines) if isinstance(body, declarations.ReadableBody) else None
        _ = self.connection.execute("INSERT OR IGNORE INTO item_bodies VALUES (?,?,?)", (*key, value))


def decode_declaration_archive(reading: bytes | UnreadableFact) -> tuple[declarations.DeclaredItem, ...] | UnreadableFact:
    """Decode the declaration metadata without loading source tokens."""
    from scripts.style import declarations

    if isinstance(reading, UnreadableFact):
        return reading
    try:
        return declarations.decode_reader_items(json_object(cast(object, json.loads(zlib.decompress(reading)))))
    except (KeyError, ValueError) as error:
        raise ReaderError(f"the reader returned invalid declaration facts: {error}") from error


def json_object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ReaderError("the reader returned a JSON value that is not an object")
    return cast(dict[str, object], value)


def json_text(value: object) -> str:
    if not isinstance(value, str):
        raise ReaderError("the reader returned a field that is not text")
    return value


def json_list(value: object) -> list[object]:
    if not isinstance(value, list):
        raise ReaderError("the reader returned a field that is not a list")
    return cast(list[object], value)


def json_integer(value: object) -> int:
    if not isinstance(value, int):
        raise ReaderError("the reader returned a field that is not an integer")
    return value


type ArchivedTokens = tuple[bytes, bytes, array[int], array[int]]
type TokenFields = tuple[str, str, int, int]

LARGE_FACT_LINE = 1_000_000
_TOKEN_FIELDS = frozenset({"value", "kind", "start", "line"})
_TOKEN_FACT = re.compile(rb'^\s*\{\s*"blob"\s*:\s*"[^"]+"\s*,\s*"fact"\s*:\s*"(?:tokens|declarations)"')


def _token_fields(token: dict[str, object]) -> TokenFields:
    return json_text(token["value"]), json_text(token["kind"]), json_integer(token["start"]), json_integer(token["line"])


def _archive_tokens(row: dict[str, object]) -> ArchivedTokens | UnreadableFact:
    if "unreadable" in row:
        return UnreadableFact(UnreadableReason(json_text(row["unreadable"])))
    words: list[str] = []
    kinds: list[str] = []
    starts = array("I")
    lines = array("I")
    for entry in json_list(row["value"]):
        word, kind, start, line = cast(TokenFields, entry) if isinstance(entry, tuple) else _token_fields(json_object(entry))
        words.append(word)
        kinds.append(kind)
        starts.append(start)
        lines.append(line)
    return _archive(words), _archive(kinds), starts, lines


def _blob_facts(tokens: ArchivedTokens | UnreadableFact,
                rows: dict[str, dict[str, object]]) -> BlobFacts | UnreadableFact:
    if isinstance(tokens, UnreadableFact):
        return tokens
    module = rows["module_scan"]
    code = rows["rust_code"]
    return BlobFacts(*tokens,
                     _archive(json_object(rows["declarations"]["value"])),
                     _archive(json_list(rows["name_sites"]["value"])),
                     UnreadableFact(UnreadableReason(json_text(module["unreadable"]))) if "unreadable" in module else _archive(json_object(module["value"])),
                     UnreadableFact(UnreadableReason(json_text(code["unreadable"]))) if "unreadable" in code
                     else CodeIdentity(bytes.fromhex(json_text(code["value"]))))


def _archive(value: object) -> bytes:
    """Compress a fact without retaining its decoded values."""
    return zlib.compress(json.dumps(value, ensure_ascii=True).encode(), level=1)


def _compact_token_fact(line: bytes) -> dict[str, object]:
    """Share token strings and store token fields in tuples for a large reply."""
    strings: dict[str, str] = {}

    def compact(fields: dict[str, object]) -> dict[str, object] | TokenFields:
        if fields.keys() == _TOKEN_FIELDS:
            word, kind, start, number = _token_fields(fields)
            return strings.setdefault(word, word), strings.setdefault(kind, kind), start, number
        return fields

    return json_object(cast(object, json.loads(line, object_hook=compact)))


def _reply_lines(output: BinaryIO) -> Iterator[dict[str, object]]:
    """Parse one reply line at a time."""
    for line in output:
        try:
            row = (_compact_token_fact(line) if len(line) >= LARGE_FACT_LINE and _TOKEN_FACT.match(line)
                   else json_object(cast(object, json.loads(line))))
            del line
            yield row
        except (ValueError, UnicodeError) as error:
            raise ReaderError(f"the reader returned an invalid JSON line: {error}") from error


SITES_SCHEMA = 2


@dataclass(frozen=True)
class ListedRuleSite:
    """One stored site of a listing rule, as `listed_sites` keeps it."""

    path: str
    line: int
    text: str


@dataclass(frozen=True)
class ListedRules:
    """The `cargo style sites --all` reply: the sites of every listing rule at one commit."""

    tip: str
    rule_pins: dict[str, str]
    sites: dict[str, tuple[ListedRuleSite, ...]]


def _listed_rules(line: str) -> ListedRules:
    try:
        reply = json_object(cast(object, json.loads(line)))
        if (schema := json_integer(reply["schema"])) != SITES_SCHEMA:
            raise ReaderError(f"cargo style sites replied with schema {schema}, not {SITES_SCHEMA}")
        observed = json_object(reply["observed"])
        if (revision := json_text(observed["ledger_revision"])) != "absent":
            raise ReaderError(f"cargo style sites observed ledger revision {revision}, not absent")
        pins = {rule: json_text(pin) for rule, pin in json_object(observed["rule_pins"]).items()}
        sites = {rule: tuple(ListedRuleSite(json_text(row["file"]), json_integer(row["line"]), json_text(row["text"]))
                             for row in map(json_object, json_list(rows)))
                 for rule, rows in json_object(reply["rules"]).items()}
        return ListedRules(json_text(observed["tip"]), pins, sites)
    except (KeyError, ValueError) as error:
        raise ReaderError(f"cargo style sites returned an invalid reply: {error}") from error


@dataclass(frozen=True)
class ReaderClient:
    """Execute one local binary without selecting or building another binary."""

    binary: Path

    def read_listed_rules(self, repository: Path, ledger: Path, checkout: Path, commit: str) -> ListedRules:
        """List the sites of every listing rule at `commit` with `cargo style sites --all`."""
        try:
            result = subprocess.run([str(self.binary), "sites", "--repo", str(repository), "--ledger", str(ledger),
                                     "--checkout", str(checkout), "--tip", commit, "--all"],
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
        except OSError as error:
            raise ReaderError(f"cannot start the reader at {self.binary}: {error}") from error
        if result.returncode != 0:
            detail = result.stderr.strip().splitlines()
            raise ReaderError(detail[-1] if detail else f"cargo style sites exited {result.returncode}")
        lines = result.stdout.splitlines()
        if len(lines) != 1:
            raise ReaderError(f"cargo style sites printed {len(lines)} reply lines, not 1")
        return _listed_rules(lines[0])

    @contextmanager
    def _request(self, repository: Path, **fields: object) -> Generator[Iterator[dict[str, object]]]:
        request: dict[str, object] = {"repository": str(repository), "commits": [], "facts": []}
        request.update(fields)
        # Files prevent request writes and stderr from blocking the reply stream.
        with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as errors:
            _ = source.write(json.dumps(request).encode())
            _ = source.seek(0)
            try:
                process = subprocess.Popen([str(self.binary)], stdin=source, stdout=subprocess.PIPE, stderr=errors)
            except OSError as error:
                raise ReaderError(f"cannot start the reader at {self.binary}: {error}") from error
            with process:
                output = cast(BinaryIO, process.stdout)
                try:
                    yield _reply_lines(output)
                finally:
                    # Drain replies after a consumer refuses a row, so the process can exit.
                    for line in output:
                        del line
                    status = process.wait()
                    if status:
                        _ = errors.seek(0)
                        raise ReaderError(f"reader exited {status}: {errors.read().decode(errors='replace').strip()}")

    def read_trees(self, repository: Path, commits: Sequence[str]) -> dict[str, TreeInventory]:
        """Read complete inventories, including directories, for the requested revisions."""
        inventories: dict[str, TreeInventory] = {}
        with self._request(repository, commits=list(commits), trees=True, extensions=[]) as rows:
            for row in rows:
                entries: dict[str, TreeEntry] = {}
                for value in json_list(row.get("entries")):
                    fields = tuple(json_text(field) for field in json_list(value))
                    if len(fields) != 4:
                        raise ReaderError("the reader returned a tree entry without four fields")
                    path, mode, kind, blob = fields
                    entries[path] = TreeEntry(mode, kind, blob)
                commit = json_text(row.get("commit"))
                inventories[commit] = TreeInventory(commit, json_text(row.get("tree")), entries)
        if set(inventories) != set(commits):
            raise ReaderError("the reader did not return every requested tree")
        return inventories

    def read_names(self, repository: Path, blobs: Sequence[str],
                   word_class: NameWordClass = NameWordClass.POSIX_ALNUM) -> dict[str, frozenset[str] | UnreadableNames]:
        """Read all search-domain blobs through one reader process."""
        names: dict[str, frozenset[str] | UnreadableNames] = {}
        with self._request(repository, blobs=list(blobs), facts=["names"], name_word_class=word_class.value) as rows:
            for row in rows:
                blob = json_text(row.get("blob"))
                if row.get("fact") != "names":
                    raise ReaderError("the reader returned a fact other than names")
                names[blob] = (UnreadableNames(json_text(row["unreadable"])) if "unreadable" in row
                               else frozenset(json_text(word) for word in json_list(row.get("value"))))
        if set(names) != set(blobs):
            raise ReaderError("the reader did not return every requested blob")
        return names

    def read_declaration_items(self, repository: Path, blobs: Sequence[str],
                               ) -> dict[str, tuple[declarations.DeclaredItem, ...] | UnreadableFact]:
        """Read only declaration metadata for these blobs."""
        return {blob: decode_declaration_archive(reading)
                for blob, reading in self.read_declaration_archives(repository, blobs).items()}

    def read_declaration_archives(self, repository: Path, blobs: Sequence[str]) -> dict[str, bytes | UnreadableFact]:
        """Read compact declaration metadata for these blobs."""
        readings: dict[str, bytes | UnreadableFact] = {}
        try:
            with self._request(repository, blobs=list(blobs), facts=["declarations"]) as rows:
                for row in rows:
                    blob = json_text(row["blob"])
                    if row.get("fact") != "declarations":
                        raise ReaderError("the reader returned a fact other than declarations")
                    readings[blob] = (UnreadableFact(UnreadableReason(json_text(row["unreadable"])))
                                      if "unreadable" in row else _archive(json_object(row["value"])))
            if set(readings) != set(blobs):
                raise ReaderError("the reader did not return every requested declaration")
            return readings
        except (KeyError, ValueError) as error:
            raise ReaderError(f"the reader returned invalid declaration facts: {error}") from error

    def read_blob_facts(self, repository: Path, blobs: Sequence[str], *,
                        commits: Sequence[str] = ()) -> dict[str, BlobFacts | UnreadableFact]:
        """Read all Rust facts for the supplied blobs and revisions through one process."""
        kinds = {"declarations", "name_sites", "module_scan", "rust_code"}
        try:
            grouped: dict[str, dict[str, dict[str, object]]] = {}
            tokens: dict[str, ArchivedTokens | UnreadableFact] = {}
            readings: dict[str, BlobFacts | UnreadableFact] = {}
            with self._request(repository, blobs=list(blobs), commits=list(commits), facts=sorted(kinds | {"tokens"})) as rows:
                for row in rows:
                    blob = json_text(row["blob"])
                    fact = json_text(row["fact"])
                    facts = grouped.setdefault(blob, {})
                    if fact == "tokens":
                        tokens[blob] = _archive_tokens(row)
                    else:
                        facts[fact] = row
                    del row
                    if blob in tokens and set(facts) == kinds:
                        readings[blob] = _blob_facts(tokens.pop(blob), facts)
                        del grouped[blob], facts
            if not set(blobs).issubset(readings) or grouped or tokens:
                raise ReaderError("the reader did not return every requested blob fact")
            return readings
        except (KeyError, ValueError) as error:
            raise ReaderError(f"the reader returned invalid blob facts: {error}") from error

    def read_code_identity(self, repository: Path, blob: str) -> CodeIdentity | UnreadableFact:
        """Request only the code identity of one blob."""
        try:
            with self._request(repository, blobs=[blob], facts=["rust_code"]) as reply:
                rows = tuple(reply)
            if len(rows) != 1 or rows[0].get("blob") != blob or rows[0].get("fact") != "rust_code":
                raise ReaderError(f"the reader did not return the code identity for {blob}")
            row = rows[0]
            if "unreadable" in row:
                return UnreadableFact(UnreadableReason(json_text(row["unreadable"])))
            return CodeIdentity(bytes.fromhex(json_text(row["value"])))
        except (KeyError, ValueError) as error:
            raise ReaderError(f"the reader returned an invalid code identity for {blob}: {error}") from error

    def read_module_sites(self, repository: Path, queries: Sequence[ModuleQuery]
                          ) -> dict[tuple[str, str], tuple[bool | ModuleSiteRefusal, ...] | UnreadableFact]:
        """Read every module query through one process."""
        try:
            results: dict[tuple[str, str], tuple[bool | ModuleSiteRefusal, ...] | UnreadableFact] = {}
            with self._request(repository, module_sites=[query.wire() for query in queries]) as rows:
                for row in rows:
                    key = (json_text(row["blob"]), json_text(row["path"]))
                    if "unreadable" in row:
                        results[key] = UnreadableFact(UnreadableReason(json_text(row["unreadable"])))
                    else:
                        values: list[bool | ModuleSiteRefusal] = []
                        for value in json_list(row["value"]):
                            if isinstance(value, str):
                                values.append(ModuleSiteRefusal(value))
                            else:
                                sites = json_object(value)["module_sites"]
                                if not isinstance(sites, bool):
                                    raise ReaderError("the reader returned module sites that are not boolean")
                                values.append(sites)
                        results[key] = tuple(values)
            if set(results) != {(query.blob, query.path) for query in queries}:
                raise ReaderError("the reader did not return every requested module query")
            return results
        except (KeyError, ValueError) as error:
            raise ReaderError(f"the reader returned invalid module sites: {error}") from error


class ReaderInstallFailure(Enum):
    """The installed cargo-style cannot meet the client's requirements."""

    MISSING_BINARY = "missing binary"
    OLDER_VERSION = "older version"
    DIFFERENT_PROTOCOL = "different protocol"
    UNREADABLE_VERSION = "unreadable version"


@dataclass(frozen=True)
class UnavailableReader:
    """The installation failure and its specific cause."""

    state: ReaderInstallFailure
    detail: str


@dataclass(frozen=True)
class CompatibleReader:
    """An installed binary with a checked crate version and protocol."""

    binary: Path
    version_line: str


type CrateVersion = tuple[int, int, int]


class ReaderSearch(Enum):
    """Find the installed reader when no explicit binary is selected."""

    PATH = "path"


_installation_lock = Lock()


def _reader_location() -> Path | ReaderSearch:
    """Distinguish an explicit reader from the normal PATH search."""
    selected = os.environ.get("STYLE_READER_BINARY")
    return Path(selected) if selected else ReaderSearch.PATH


def _crate_version(value: str) -> CrateVersion:
    """Parse the major, minor and patch integers of a crate version."""
    match = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)", value)
    if match is None:
        raise ValueError(f"invalid crate version {value!r}")
    return int(match[1]), int(match[2]), int(match[3])


def _inspect_reader_installation(location: Path | ReaderSearch) -> CompatibleReader | UnavailableReader:
    """Check the selected binary against the configured version and protocol."""
    selected = str(location) if isinstance(location, Path) else shutil.which("cargo-style")
    if selected is None:
        return UnavailableReader(ReaderInstallFailure.MISSING_BINARY, "cargo-style is not on PATH")
    binary = Path(selected)
    try:
        result = subprocess.run([str(binary), "--version"], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, check=False)
    except FileNotFoundError as error:
        return UnavailableReader(ReaderInstallFailure.MISSING_BINARY, str(error))
    except (OSError, UnicodeError) as error:
        return UnavailableReader(ReaderInstallFailure.UNREADABLE_VERSION, str(error))
    line = result.stdout.strip()
    if result.returncode:
        detail = f"{binary} --version exited {result.returncode}: {line!r}; {result.stderr.strip()}"
        return UnavailableReader(ReaderInstallFailure.UNREADABLE_VERSION, detail)
    return _compatible(binary, line, result.stderr.strip())


def _compatible(binary: Path, line: str, error: str) -> CompatibleReader | UnavailableReader:
    match = re.fullmatch(r"cargo-style (\S+) protocol ([0-9]+)", line)
    if match is None:
        detail = f"{binary} --version exited 0: {line!r}; {error}"
        return UnavailableReader(ReaderInstallFailure.UNREADABLE_VERSION, detail)
    try:
        version = _crate_version(match[1])
    except ValueError as failure:
        return UnavailableReader(ReaderInstallFailure.UNREADABLE_VERSION, str(failure))
    protocol = style_config.reader_protocol()
    if int(match[2]) != protocol:
        return UnavailableReader(ReaderInstallFailure.DIFFERENT_PROTOCOL,
                                 f"installed protocol {match[2]}; required protocol {protocol}")
    minimum = style_config.reader_minimum_version()
    if version < _crate_version(minimum):
        return UnavailableReader(ReaderInstallFailure.OLDER_VERSION,
                                 f"installed version {match[1]}; minimum version {minimum}")
    return CompatibleReader(binary, line)


@cache
def _reader_installation(location: Path | ReaderSearch) -> CompatibleReader | UnavailableReader:
    """Retain the selected installation's success or failure for this process."""
    return _inspect_reader_installation(location)


def _require_reader(installation: CompatibleReader | UnavailableReader) -> CompatibleReader:
    """Return the checked installation or name its failure and install command."""
    if isinstance(installation, UnavailableReader):
        raise ReaderError(f"cargo-style {installation.state.value}: {installation.detail}. "
                          + "Run scripts/install-cargo-style.sh in cargo-liner.")
    return installation


def reset_reader_cache() -> None:
    """Clear the process installation check for tests with a different environment."""
    with _installation_lock:
        _reader_installation.cache_clear()
        _ticket_programs.clear()
        _ticket_extensions.clear()


_ticket_programs: dict[Path, tuple[os.stat_result, str]] = {}
_ticket_extensions: dict[Path, str] = {}


def _check_ticket_program(binary: Path) -> None:
    state = binary.stat()
    previous = _ticket_programs.get(binary)
    if previous is not None and previous[0] == state:
        return
    check = subprocess.run([str(binary), "ticket", "--protocol", "--version"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
    build = _ticket_build(binary, check.stdout if not check.returncode else b"")
    _ticket_programs[binary] = (state, build)


def _ticket_build(binary: Path, answer: bytes) -> str:
    match = re.fullmatch(rb"([0-9]+) ([0-9a-f]{64})", answer.strip())
    if match is None or int(match[1]) != TICKET_PROTOCOL:
        raise ReaderError(f"{binary} does not support ticket protocol {TICKET_PROTOCOL}")
    build = match[2].decode()
    if _ticket_extensions.get(binary, build) != build:
        raise ReaderError(f"{binary} and the ticket extension come from different builds")
    return build


def _ticket_snapshot(action: str, repo: Path, database: Path, request: str) -> str:
    binary = reader_binary(use="extension")
    command = [str(binary), "ticket", "--protocol", "--version", action, "--repo", str(repo), "--ledger", str(database)]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        try:
            if child.stdout is None:
                raise ReaderError("missing ticket output")
            line = child.stdout.readline().decode().strip()
            _ = _require_reader(_compatible(binary, line, ""))
            answer = child.stdout.readline()
            with _installation_lock:
                _ = _ticket_build(binary, answer)
        except BaseException:
            child.kill()
            raise
        output, error = child.communicate(request.encode())
        if child.returncode:
            raise ReaderError(error.decode().strip() or f"ticket {action} exited {child.returncode}")
        return output.decode()


def reader_binary(*, use: Literal["reader", "ticket", "extension"] = "reader") -> Path:
    """Check the program when a command needs it. Locate the library without a process."""
    with _installation_lock:
        location = _reader_location()
        if use == "extension":
            selected = str(location) if isinstance(location, Path) else shutil.which("cargo-style")
            if selected is None:
                raise ReaderError("cargo-style is not on PATH")
            return Path(selected).resolve(strict=True)
        binary = _require_reader(_reader_installation(location)).binary
        if use == "ticket":
            binary = binary.resolve(strict=True)
            _check_ticket_program(binary)
        return binary


_command_binary: ContextVar[Path | None] = ContextVar("command_binary", default=None)


TICKET_PROTOCOL = 1


class TicketWriter:
    """Load the ticket extension once for the connection that owns the ledger transaction."""

    @staticmethod
    @contextmanager
    def command_reader() -> Generator[Path]:
        binary = reader_binary(use="ticket")
        token = _command_binary.set(binary)
        try:
            yield binary
        finally:
            _command_binary.reset(token)

    def __init__(self, connection: sqlite3.Connection, *, migrate: bool = False) -> None:
        self.connection: sqlite3.Connection = connection
        binary = _command_binary.get() or reader_binary(use="extension")
        suffix = ".dylib" if sys.platform == "darwin" else ".so"
        extension = binary.with_name("libcargo_style_ticket" + suffix)
        connection.enable_load_extension(True)
        try:
            connection.load_extension(str(extension), entrypoint="sqlite3_styleticket_init")
        finally:
            connection.enable_load_extension(False)
        refusal = f"{extension} does not support ticket protocol {TICKET_PROTOCOL}"
        try:
            protocol, build = cast(tuple[int, str], connection.execute(
                "SELECT style_ticket_protocol(), style_ticket_protocol('version')").fetchone())
        except sqlite3.OperationalError as error:
            raise ReaderError(refusal) from error
        if protocol != TICKET_PROTOCOL or not re.fullmatch(r"[0-9a-f]{64}", build):
            raise ReaderError(refusal)
        with _installation_lock:
            program = _ticket_programs.get(binary)
            if program is not None and program[1] != build:
                raise ReaderError(f"{binary} and the ticket extension come from different builds")
            _ticket_extensions[binary] = build

        if migrate and self._execute("schema", {}) != {"status": "applied"}:
            raise ReaderError("the ticket extension did not open the ledger schema")

    def write(self, action: str, request: dict[str, object] | tuple[str, ...]) -> dict[str, object]:
        return self._execute(action, request)

    def _execute(self, action: str, request: dict[str, object] | tuple[str, ...]) -> dict[str, object]:
        row = cast(tuple[object] | None, self.connection.execute(
            "SELECT style_ticket_write(?, ?)", (action, json.dumps(request))).fetchone())
        if row is None:
            raise ReaderError(f"cargo style ticket {action} returned no result")
        return json_object(cast(object, json.loads(json_text(row[0]))))


def reader_version_line() -> str:
    """Read the version line from the same installation check as reader_binary."""
    with _installation_lock:
        return _require_reader(_reader_installation(_reader_location())).version_line


def observe_reader_version_line() -> str:
    """Check the live installation without changing the cached execution prerequisite."""
    return _require_reader(_inspect_reader_installation(_reader_location())).version_line


class ReaderSelection(Enum):
    """Resolve the installed reader when no caller supplies a binary."""

    INSTALLED = "installed"


_client: ContextVar[ReaderClient | ReaderSelection] = ContextVar("style_reader_client", default=ReaderSelection.INSTALLED)


@contextmanager
def use_client(client: ReaderClient) -> Generator[None]:
    """Use a resolved binary for this caller and restore the previous selection afterward."""
    token = _client.set(client)
    try:
        yield
    finally:
        _client.reset(token)


def read_trees(repository: Path, commits: Sequence[str]) -> dict[str, TreeInventory]:
    """Read the requested trees with the selected client."""
    selected = _client.get()
    client = selected if isinstance(selected, ReaderClient) else ReaderClient(reader_binary())
    return client.read_trees(repository, commits)


def read_names(repository: Path, blobs: Sequence[str],
               word_class: NameWordClass = NameWordClass.POSIX_ALNUM) -> dict[str, frozenset[str] | UnreadableNames]:
    """Read the requested blob names with the selected client."""
    selected = _client.get()
    client = selected if isinstance(selected, ReaderClient) else ReaderClient(reader_binary())
    return client.read_names(repository, blobs, word_class)


def read_declaration_items(repository: Path, blobs: Sequence[str],
                           ) -> dict[str, tuple[declarations.DeclaredItem, ...] | UnreadableFact]:
    """Read declaration metadata with the selected client."""
    selected = _client.get()
    client = selected if isinstance(selected, ReaderClient) else ReaderClient(reader_binary())
    return client.read_declaration_items(repository, blobs)


def read_declaration_archives(repository: Path, blobs: Sequence[str]) -> dict[str, bytes | UnreadableFact]:
    """Read compact declaration metadata with the selected client."""
    selected = _client.get()
    client = selected if isinstance(selected, ReaderClient) else ReaderClient(reader_binary())
    return client.read_declaration_archives(repository, blobs)


def read_blob_facts(repository: Path, blobs: Sequence[str], *,
                    commits: Sequence[str] = ()) -> dict[str, BlobFacts | UnreadableFact]:
    """Read blob facts with the selected client."""
    selected = _client.get()
    client = selected if isinstance(selected, ReaderClient) else ReaderClient(reader_binary())
    return client.read_blob_facts(repository, blobs, commits=commits)


def read_code_identity(repository: Path, blob: str) -> CodeIdentity | UnreadableFact:
    """Read only the code identity of one blob with the selected client."""
    selected = _client.get()
    client = selected if isinstance(selected, ReaderClient) else ReaderClient(reader_binary())
    return client.read_code_identity(repository, blob)


def read_module_sites(repository: Path, queries: Sequence[ModuleQuery]
                      ) -> dict[tuple[str, str], tuple[bool | ModuleSiteRefusal, ...] | UnreadableFact]:
    """Read module queries with the selected client."""
    selected = _client.get()
    client = selected if isinstance(selected, ReaderClient) else ReaderClient(reader_binary())
    return client.read_module_sites(repository, queries)


def read_listed_rules(repository: Path, ledger: Path, checkout: Path, commit: str) -> ListedRules:
    """List the sites of every listing rule with the selected client."""
    selected = _client.get()
    client = selected if isinstance(selected, ReaderClient) else ReaderClient(reader_binary())
    return client.read_listed_rules(repository, ledger, checkout, commit)
