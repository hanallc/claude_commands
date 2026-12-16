"""Require Nate's Studio approval for new public names in Hana."""
from __future__ import annotations

from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass
from enum import StrEnum
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import subprocess
import tomllib
from typing import NotRequired, TypedDict, cast

from scripts.production.behavior_check import RustToken, rust_pairs, rust_tokens

MAIN_REF = "refs/heads/main"
START_FILE = Path(__file__).with_name("public_items_start.toml")
_HANA_URL = re.compile(
    r"(?:(?:https?|ssh|git)://(?:[^/@\s]+@)?(?:github\.com|ssh\.github\.com)(?::\d+)?/" +
    r"|(?:[^/@:\s]+@)?github\.com:)/*hanallc/hana(?:\.git)?/?",
    re.IGNORECASE,
)
_DECLARATIONS = frozenset(("fn", "struct", "enum", "trait", "type", "const", "static", "mod", "union"))
_TYPE_KINDS = frozenset(("struct", "enum", "type", "union"))
_EXCLUDED_FOLDERS = frozenset(("tests", "examples", "benches"))
_QUALIFIERS = frozenset(("async", "auto", "default", "safe", "unsafe"))
_RESTRICTED = frozenset(("crate", "super", "self"))
_POSSIBLE_PUBLIC = re.compile(rb"pub\b(?!\s*\(\s*(?:(?:crate|super|self)\s*\)|in\b))")
_LITERAL_START = re.compile(r'''(?<![\w#])(?:br|cr|r)#*"|"|'\\''')
_RUST_LIBRARY_TYPES = frozenset(("lib", "rlib", "dylib", "proc-macro"))
_MODULE_OR_USE = re.compile(rb"\bmod\b|\bpub\b[^;{]*\buse\b")
# A path of hidden module names. The empty path is reachable from outside the crate.
Hidden = tuple[str, ...]


class NoParent(StrEnum):
    TOP_LEVEL = ""


@dataclass(frozen=True, order=True)
class Declaration:
    kind: str
    name: str
    parent: str | NoParent = NoParent.TOP_LEVEL

    def text(self) -> str:
        name = f"{self.parent}::{self.name}" if self.parent else self.name
        return f"{self.kind} {name}"


@dataclass(frozen=True, order=True)
class PublicName:
    crate: str
    declaration: Declaration

    def text(self) -> str:
        return f"{self.crate} {self.declaration.text()}"


@dataclass(frozen=True, order=True)
class PublicItem:
    name: PublicName
    file: PurePosixPath


@dataclass(frozen=True)
class ApprovedPromotion:
    """Every new public name in this promotion has approval."""


@dataclass(frozen=True)
class OutsideHanaMain:
    """The destination is outside the scope of the check."""


@dataclass(frozen=True)
class WaitingPromotion:
    items: tuple[PublicItem, ...]

    def message(self) -> str:
        details = ", ".join(f"{item.name.crate} {item.file} {item.name.declaration.text()}" for item in self.items)
        return (f"Nate's approval is required for these public items. {details}\n"
                "Ask the producer of the item to open an Approval ask that names each item.")


class PublicCheckError(ValueError):
    """The check cannot confirm approval for the promotion."""


def _enter(hidden: Hidden, name: str, *, public: bool) -> Hidden:
    """Return the hidden path inside module `name`; a public module in a reachable scope stays reachable."""
    return () if not hidden and public else (*hidden, name)


@dataclass(frozen=True)
class ModuleFile:
    """One `mod name;` declaration, with the inline modules around it."""
    inline: tuple[tuple[str, bool], ...]
    name: str
    public: bool
    path: str


class RustDeclarations:
    """Read written declarations from Rust tokens."""

    def __init__(self, tokens: list[RustToken]) -> None:
        self.words: list[str] = [token.words for token in tokens]
        self.pairs: dict[int, int] = rust_pairs(tokens)

    def _attributes(self, start: int) -> int:
        while self.words[start:start + 1] == ["#"]:
            bracket = start + (2 if self.words[start + 1:start + 2] == ["!"] else 1)
            if bracket not in self.pairs:
                break
            start = self.pairs[bracket] + 1
        return start

    def _visibility(self, start: int) -> tuple[bool, int]:
        if self.words[start:start + 1] != ["pub"]:
            return False, start
        group = start + 1
        close = self.pairs.get(group, group)
        if close > group + 1 and self.words[group] == "(":
            word = self.words[group + 1]
            if word == "in" or (close == group + 2 and word in _RESTRICTED):
                return False, close + 1
        return True, group

    def _after_angles(self, start: int, end: int) -> int:
        depth = 1
        index = start + 1
        while index < end:
            word = self.words[index]
            if word == "<":
                depth += 1
            elif word == ">" and self.words[index - 1] != "-":
                depth -= 1
                if depth == 0:
                    return index + 1
            index = self.pairs.get(index, index) + 1
        return start + 1

    def _boundary(self, start: int, end: int, stops: tuple[str, ...], *, angles: bool = False) -> int:
        index = start
        while index < end and self.words[index] not in stops:
            if angles and self.words[index] == "<":
                index = self._after_angles(index, end)
            else:
                index = self.pairs.get(index, index) + 1
        return index

    def _fields(self, start: int, end: int, parent: str, *, named: bool) -> Iterator[Declaration]:
        field_number = 0
        while start < end:
            public, field = self._visibility(self._attributes(start))
            stop = self._boundary(field, end, (",",), angles=True)
            if public and field < stop:
                name = self.words[field] if named else str(field_number)
                yield Declaration("field", name.removeprefix("r#"), parent)
            start = stop + 1
            field_number += 1

    def _use_names(self, start: int, end: int, prefix: str = "") -> Iterator[str]:
        while start < end:
            stop = self._boundary(start, end, (",",))
            group = self._boundary(start, stop, ("{", "as"))
            path = prefix + "".join(self.words[start:group]).replace("r#", "")
            if group < stop:
                if self.words[group] == "{" and group in self.pairs:
                    yield from self._use_names(group + 1, self.pairs[group], path)
                elif group + 1 < stop and self.words[group + 1] != "_":
                    yield self.words[group + 1].removeprefix("r#")
            elif path:
                yield path if path.endswith("*") else path.removesuffix("::self").rsplit("::", 1)[-1]
            start = stop + 1

    def _use_sources(self, start: int, end: int, owner: str = "") -> Iterator[tuple[str, bool]]:
        """Yield each name a `pub use` exposes: the source name, the alias, or a glob module (True)."""
        while start < end:
            stop = self._boundary(start, end, (",",))
            group = self._boundary(start, stop, ("{", "as"))
            segments = [part for part in "".join(self.words[start:group]).replace("r#", "").split("::") if part]
            last = segments[-1] if segments else owner
            if group < stop and self.words[group] == "{" and group in self.pairs:
                yield from self._use_sources(group + 1, self.pairs[group], last)
            else:
                before = segments[-2] if len(segments) > 1 else owner
                if last == "*":
                    yield before, True
                elif last:
                    yield (before if last == "self" else last), False
                if group + 1 < stop and self.words[group] == "as" and self.words[group + 1] != "_":
                    yield self.words[group + 1].removeprefix("r#"), False
            start = stop + 1

    def _path_attribute(self, start: int, end: int) -> str:
        for index in range(start, end - 4):
            if (self.words[index:index + 3] == ["#", "[", "path"] and self.words[index + 3] == "="
                    and (literal := self.words[index + 4]).startswith('"') and literal.endswith('"')):
                return literal[1:-1]
        return ""

    def modules(self, start: int, end: int, inline: tuple[tuple[str, bool], ...] = ()
                ) -> Iterator[ModuleFile | tuple[str, bool]]:
        """Yield each `mod name;` declaration and each name that a `pub use` exposes."""
        while start < end:
            attributes = start
            public, item = self._visibility(self._attributes(start))
            item = self._kind(item, end)
            if item >= end:
                break
            kind = self.words[item]
            if kind in ("use", "type", "const", "static"):
                stop = self._boundary(item + 1, end, (";",))
                if public and kind == "use":
                    yield from self._use_sources(item + 1, stop)
            else:
                stop = self._boundary(item, end, ("{", ";"), angles=True)
                name = self.words[item + 1].removeprefix("r#") if kind == "mod" and item + 1 < end else ""
                if name and stop < end and self.words[stop] == ";":
                    yield ModuleFile(inline, name, public, self._path_attribute(attributes, item))
                if stop in self.pairs and self.words[stop] == "{":
                    if name:
                        yield from self.modules(stop + 1, self.pairs[stop], (*inline, (name, public)))
                    stop = self.pairs[stop]
            start = stop + 1

    def _impl_parent(self, start: int, end: int) -> str | NoParent:
        if start < end and self.words[start] == "<":
            start = self._after_angles(start, end)
        while self.words[start:start + 1] == ["("] and start in self.pairs:
            end = self.pairs[start]
            start += 1
        parent: str | NoParent = NoParent.TOP_LEVEL
        while start < end:
            word = self.words[start]
            if word == "where":
                break
            if word == "for":
                return NoParent.TOP_LEVEL
            if word == "<":
                start = self._after_angles(start, end)
                continue
            if word.removeprefix("r#").isidentifier():
                parent = word.removeprefix("r#")
            start = self.pairs.get(start, start) + 1
        return parent

    def _kind(self, start: int, end: int) -> int:
        while start < end:
            word = self.words[start]
            following = self.words[start + 1:start + 2]
            if word in _QUALIFIERS or (word == "const" and following
                                      and following[0] in _QUALIFIERS | {"fn", "extern"}):
                start += 1
            elif word == "extern":
                abi = start + 1 + int(bool(following and following[0].startswith('"')))
                if self.words[abi:abi + 1] == ["fn"]:
                    return abi
                break
            else:
                break
        return start

    def scan(self, start: int, end: int, parent: str | NoParent = NoParent.TOP_LEVEL) -> Iterator[Declaration]:
        return (declaration for declaration, _, _ in self.scoped(start, end, parent))

    def scoped(self, start: int, end: int, parent: str | NoParent = NoParent.TOP_LEVEL,
               hidden: Hidden = ()) -> Iterator[tuple[Declaration, Hidden, str | NoParent]]:
        """Read each declaration with the hidden module path that holds it and the type of its impl."""
        while start < end:
            public, item = self._visibility(self._attributes(start))
            item = self._kind(item, end)
            if item >= end:
                break
            kind = self.words[item]
            name_at = item + (2 if kind == "static" and self.words[item + 1:item + 2] == ["mut"] else 1)
            name = self.words[name_at].removeprefix("r#") if name_at < end else ""
            if kind in ("use", "type", "const", "static"):
                stop = self._boundary(item + 1, end, (";",))
                if public and kind == "use":
                    yield from ((Declaration("use", alias), hidden, parent) for alias in self._use_names(item + 1, stop))
                elif public and name.isidentifier():
                    yield Declaration(kind, name), hidden, parent
            else:
                stop = self._boundary(item, end, ("{", ";"), angles=True)
                if public and kind in _DECLARATIONS and name.isidentifier():
                    yield (Declaration("method", name, parent) if kind == "fn" and parent else Declaration(kind, name)), hidden, parent
                if kind == "struct":
                    after_name = name_at + 1
                    if self.words[after_name:after_name + 1] == ["<"]:
                        after_name = self._after_angles(after_name, stop)
                    if after_name in self.pairs and self.words[after_name] == "(":
                        yield from ((field, hidden, parent) for field in
                                    self._fields(after_name + 1, self.pairs[after_name], name, named=False))
                if stop in self.pairs and self.words[stop] == "{":
                    close = self.pairs[stop]
                    if kind in ("struct", "union"):
                        yield from ((field, hidden, parent) for field in self._fields(stop + 1, close, name, named=True))
                    elif kind == "mod":
                        yield from self.scoped(stop + 1, close, hidden=_enter(hidden, name, public=public))
                    elif kind == "extern":
                        yield from self.scoped(stop + 1, close, hidden=hidden)
                    elif kind == "impl" and (owner := self._impl_parent(item + 1, stop)):
                        yield from self.scoped(stop + 1, close, owner, hidden)
                    stop = close
            start = stop + 1


def _crate_root(path: PurePosixPath) -> PurePosixPath:
    return PurePosixPath(*path.parts[:2])


def _library_source(path: PurePosixPath) -> bool:
    relative = path.relative_to(_crate_root(path))
    return bool(relative.parts and relative.parts[0] not in _EXCLUDED_FOLDERS
                and relative.parts[:2] != ("src", "bin")
                and relative not in (PurePosixPath("src/main.rs"), PurePosixPath("build.rs")))


def _changed_paths(git: Callable[..., str], base: str, tip: str) -> set[PurePosixPath]:
    rows = git("--no-replace-objects", "diff-tree", "-r", "--name-only", "-z", "--no-relative", "--no-renames",
               "--no-ext-diff", "--no-textconv", base, tip, "--", ":(top,glob)crates/*/**/*.rs",
               ":(top,glob,exclude)crates/*/tests/**", ":(top,glob,exclude)crates/*/examples/**",
               ":(top,glob,exclude)crates/*/benches/**", ":(top,glob,exclude)crates/*/src/bin/**")
    return {path for name in rows.split("\0") if name and _library_source(path := PurePosixPath(name))}


def _tree(git: Callable[..., str], revision: str, roots: set[PurePosixPath]) -> dict[PurePosixPath, str]:
    rows = git("--no-replace-objects", "ls-tree", "--full-tree", "-rz", revision,
               "--", *(f":(top,literal){root}" for root in sorted(roots)))
    blobs: dict[PurePosixPath, str] = {}
    for row in rows.split("\0"):
        info, _, path = row.partition("\t")
        metadata = info.split()
        if len(metadata) == 3 and metadata[0] in ("100644", "100755") and metadata[1] == "blob":
            blobs[PurePosixPath(path)] = metadata[2]
    return blobs


@dataclass(frozen=True)
class Library:
    crate: str
    source: PurePosixPath
    other_targets: frozenset[PurePosixPath]
    root: PurePosixPath

    def contains(self, path: PurePosixPath) -> bool:
        return path.is_relative_to(self.source) and path not in self.other_targets


def _libraries(blob: Callable[[str], str], tree: dict[PurePosixPath, str],
               roots: set[PurePosixPath]) -> dict[PurePosixPath, Library]:
    libraries: dict[PurePosixPath, Library] = {}
    for root in roots:
        manifest_path = root / "Cargo.toml"
        if manifest_path not in tree:
            continue
        try:
            manifest = cast(dict[str, object], tomllib.loads(blob(tree[manifest_path])))
        except tomllib.TOMLDecodeError as error:
            raise PublicCheckError(f"Cannot read {manifest_path}. {error}") from error
        package = cast(dict[str, object], manifest.get("package", {}))
        lib = cast(dict[str, object], manifest.get("lib", {}))
        if "lib" not in manifest and package.get("autolib") is False:
            continue
        # A cdylib or staticlib alone gives no Rust crate, so no other crate can name its items.
        crate_types = lib.get("crate-type", lib.get("crate_type"))
        if (isinstance(crate_types, list) and crate_types
                and _RUST_LIBRARY_TYPES.isdisjoint(str(kind) for kind in cast(list[object], crate_types))):
            continue
        source = root / str(lib.get("path", "src/lib.rs"))
        if source not in tree:
            continue
        crate = str(lib.get("name", package.get("name", root.name))).replace("-", "_")
        other_targets = frozenset(
            root / path for kind in ("bin", "example", "test", "bench")
            for target in cast(list[dict[str, object]], manifest.get(kind, []))
            if isinstance(path := target.get("path"), str)
        )
        libraries[root] = Library(crate, source.parent, other_targets, source)
    return libraries


@dataclass(frozen=True)
class LibrarySource:
    crate: str
    blob_id: str


def _library_sources(paths: set[PurePosixPath], tree: dict[PurePosixPath, str], libraries: dict[PurePosixPath, Library]
                     ) -> dict[PurePosixPath, LibrarySource]:
    return {path: LibrarySource(library.crate, tree[path]) for path in paths if path in tree
            and (library := libraries.get(_crate_root(path))) and library.contains(path)}


def _common_prefix(left: str, right: str) -> int:
    low, high = 0, min(len(left), len(right)) + 1
    while low + 1 < high:
        middle = (low + high) // 2
        if left[low:middle] == right[low:middle]:
            low = middle
        else:
            high = middle
    return low


def _declarations(tokens: list[RustToken]) -> Iterator[Declaration]:
    source = RustDeclarations(tokens)
    return source.scan(0, len(source.words))


def _compare_sources(before: bytes, after: bytes) -> tuple[Iterator[Declaration], Iterator[Declaration]]:
    left = before.decode().removeprefix("\ufeff") if _POSSIBLE_PUBLIC.search(before) else ""
    right = after.decode().removeprefix("\ufeff") if _POSSIBLE_PUBLIC.search(after) else ""
    old_tokens = rust_tokens(left)
    shared = _common_prefix(left, right)
    index = bisect_left(old_tokens, shared, key=lambda token: token.offset) - 1
    if index <= 0:
        return _declarations(old_tokens), _declarations(rust_tokens(right))
    # Read the last shared token again. It can extend into changed text.
    cutoff = old_tokens[index].offset
    for opener in _LITERAL_START.finditer(left, 0, cutoff):
        start = opener.start()
        literal = bisect_left(old_tokens, start, hi=index, key=lambda token: token.offset)
        if old_tokens[literal].offset == start and old_tokens[literal].words in ('"', "'", "r", "br", "cr"):
            # A change can close a literal that did not end in the old source.
            index, cutoff = literal, start
            break
    return _declarations(old_tokens), _declarations(old_tokens[:index] + rust_tokens(right[cutoff:]))


def read_blobs(checkout: Path, identities: set[str], *, timeout: float | None,
               environment: dict[str, str] | None) -> dict[str, bytes]:
    """Read Git blobs in one process and preserve their exact bytes."""
    if not identities:
        return {}
    requested = sorted(identities)
    try:
        result = subprocess.run(
            ["git", "-C", str(checkout), "--no-replace-objects", "cat-file", "--batch"],
            input="".join(f"{identity}\n" for identity in requested).encode("ascii"),
            capture_output=True, check=False, timeout=timeout, env=environment,
        )
    except subprocess.TimeoutExpired as error:
        raise PublicCheckError(f"Git timed out reading public source after {error.timeout:g} seconds.") from error
    if result.returncode:
        raise PublicCheckError(result.stderr.decode(errors="replace").strip() or "Git could not read public source.")
    blobs: dict[str, bytes] = {}
    offset = 0
    for identity in requested:
        newline = result.stdout.find(b"\n", offset)
        fields = result.stdout[offset:newline].split() if newline >= 0 else []
        if len(fields) != 3 or fields[0] != identity.encode("ascii") or fields[1] != b"blob" or not fields[2].isdigit():
            raise PublicCheckError(f"Git could not read public source blob {identity}.")
        end = newline + 1 + int(fields[2])
        if result.stdout[end:end + 1] != b"\n":
            raise PublicCheckError(f"Git returned an incomplete public source blob {identity}.")
        blobs[identity] = result.stdout[newline + 1:end]
        offset = end + 1
    return blobs


@dataclass
class Reach:
    """Tell which declarations of one library other crates can name."""
    hidden: dict[PurePosixPath, Hidden]
    exposed: frozenset[str]
    globbed: frozenset[str]
    sources: dict[PurePosixPath, bytes]
    _public_types: frozenset[str] | None = None

    def public_types(self) -> frozenset[str]:
        """Name each public type in a reachable scope; an impl in a hidden module can add to it."""
        if self._public_types is None:
            self._public_types = frozenset(
                declaration.name for path, data in self.sources.items() if _POSSIBLE_PUBLIC.search(data)
                for declaration, hidden, owner in _scoped(data, self.hidden.get(path, ()))
                if not hidden and not declaration.parent and not owner and declaration.kind in _TYPE_KINDS | {"trait"})
        return self._public_types

    def counts(self, declaration: Declaration, scopes: Collection[tuple[Hidden, str | NoParent]]) -> bool:
        """Count a declaration that a path from outside the crate can reach; a member goes with its type."""
        if not scopes:
            return True
        for hidden, owner in scopes:
            if not hidden or not self.exposed.isdisjoint(hidden) or not self.globbed.isdisjoint(hidden):
                return True
            parent = declaration.parent or owner
            if (parent or declaration.name) in self.exposed or (parent and parent in self.public_types()):
                return True
        return False


def _scoped(data: bytes, hidden: Hidden) -> Iterator[tuple[Declaration, Hidden, str | NoParent]]:
    source = RustDeclarations(rust_tokens(data.decode().removeprefix("\ufeff")))
    return source.scoped(0, len(source.words), hidden=hidden)


def _reach(library: Library, tree: dict[PurePosixPath, str], blobs: Callable[[set[str]], dict[str, bytes]]) -> Reach:
    """Follow the module declarations from the library root; a file that no declaration reaches stays reachable."""
    files = [path for path in tree if path.suffix == ".rs" and library.contains(path)]
    data = blobs({tree[path] for path in files})
    sources = {path: data[tree[path]] for path in files}
    readers = {path: RustDeclarations(rust_tokens(text.decode().removeprefix("\ufeff")))
               for path, text in sources.items() if _MODULE_OR_USE.search(text)}
    hidden: dict[PurePosixPath, Hidden] = {library.root: ()}
    exposed: set[str] = set()
    globbed: set[str] = set()
    queue = [(library.root, library.root.parent)]
    while queue:
        path, folder = queue.pop()
        reader = readers.get(path)
        for found in reader.modules(0, len(reader.words)) if reader else ():
            if isinstance(found, tuple):
                (globbed if found[1] else exposed).add(found[0])
                continue
            scope, inner = hidden[path], folder
            for name, public in found.inline:
                scope, inner = _enter(scope, name, public=public), inner / name
            scope = _enter(scope, found.name, public=found.public)
            if found.path:
                base = inner if found.inline else path.parent
                candidates = [PurePosixPath(posixpath.normpath(base / found.path))]
            else:
                candidates = [inner / f"{found.name}.rs", inner / found.name / "mod.rs"]
            child = next((candidate for candidate in candidates if candidate in sources), None)
            if child is not None and (child not in hidden or (hidden[child] and not scope)):
                hidden[child] = scope
                own_folder = found.path or child.name == "mod.rs"
                queue.append((child, child.parent if own_folder else child.with_suffix("")))
    for path, reader in readers.items():
        if path not in hidden:
            for found in reader.modules(0, len(reader.words)):
                if isinstance(found, tuple):
                    (globbed if found[1] else exposed).add(found[0])
    return Reach(hidden, frozenset(exposed), frozenset(globbed), sources)


def _reachable(items: list[PublicItem], tree: dict[PurePosixPath, str], libraries: dict[PurePosixPath, Library],
               blobs: Callable[[set[str]], dict[str, bytes]]) -> list[PublicItem]:
    """Keep the new items that other crates can name."""
    reaches: dict[PurePosixPath, Reach] = {}
    scopes: dict[PurePosixPath, dict[Declaration, list[tuple[Hidden, str | NoParent]]]] = {}
    kept: list[PublicItem] = []
    for item in items:
        root = _crate_root(item.file)
        if root not in reaches:
            reaches[root] = _reach(libraries[root], tree, blobs)
        reach = reaches[root]
        if item.file not in scopes:
            found: dict[Declaration, list[tuple[Hidden, str | NoParent]]] = {}
            for declaration, hidden, owner in _scoped(reach.sources[item.file], reach.hidden.get(item.file, ())):
                found.setdefault(declaration, []).append((hidden, owner))
            scopes[item.file] = found
        if reach.counts(item.name.declaration, scopes[item.file].get(item.name.declaration, ())):
            kept.append(item)
    return kept


def _new_items(git: Callable[..., str], blobs: Callable[[set[str]], dict[str, bytes]],
               base: str, tip: str) -> tuple[PublicItem, ...]:
    paths = _changed_paths(git, base, tip)
    if not paths:
        return ()
    roots = {_crate_root(path) for path in paths}
    before, after = _tree(git, base, roots), _tree(git, tip, roots)

    manifests = blobs({tree[path] for root in roots for tree in (before, after) if (path := root / "Cargo.toml") in tree})
    old_libraries = _libraries(lambda identity: manifests[identity].decode(), before, roots)
    new_libraries = _libraries(lambda identity: manifests[identity].decode(), after, roots)
    old_sources = _library_sources(paths, before, old_libraries)
    new_sources = _library_sources(paths, after, new_libraries)
    changed = {path for path in old_sources.keys() | new_sources.keys() if old_sources.get(path) != new_sources.get(path)}
    sources = blobs({side[path].blob_id for path in changed for side in (old_sources, new_sources) if path in side})
    old: Counter[PublicItem] = Counter()
    new: Counter[PublicItem] = Counter()
    for path in changed:
        previous, current = old_sources.get(path), new_sources.get(path)
        old_names, new_names = _compare_sources(sources[previous.blob_id] if previous else b"",
                                                sources[current.blob_id] if current else b"")
        if previous:
            old.update(PublicItem(PublicName(previous.crate, name), path) for name in old_names)
        if current:
            new.update(PublicItem(PublicName(current.crate, name), path) for name in new_names)
    removed = Counter(item.name for item in (old - new).elements())
    added: list[PublicItem] = []
    for item in sorted((new - old).elements()):
        if removed[item.name]:
            removed[item.name] -= 1
        else:
            added.append(item)
    removed_types = Counter(name.crate for name in removed.elements() if name.declaration.kind in _TYPE_KINDS)
    waiting: list[PublicItem] = []
    for item in added:
        crate, declaration = item.name.crate, item.name.declaration
        if declaration.kind in _TYPE_KINDS and declaration.name.endswith("Error") and removed_types[crate]:
            removed_types[crate] -= 1
        else:
            waiting.append(item)
    return tuple(dict.fromkeys(_reachable(waiting, after, new_libraries, blobs) if waiting else ()))


class StartApprovalName(TypedDict):
    crate: str
    kind: str
    name: str
    parent: NotRequired[str]


def _start_approvals() -> frozenset[PublicName]:
    try:
        data = START_FILE.read_bytes()
    except OSError as error:
        raise PublicCheckError("Cannot read the public item start approvals.") from error
    rows = cast(list[StartApprovalName], tomllib.loads(data.decode())["approved"])
    return frozenset(PublicName(row["crate"], Declaration(row["kind"], row["name"], row.get("parent", NoParent.TOP_LEVEL)))
                     for row in rows)


def _approval_names(name: PublicName) -> set[str]:
    names = {name.text()}
    if name.declaration.kind == "use":
        names.update(PublicName(name.crate, Declaration(kind, name.declaration.name)).text() for kind in _DECLARATIONS)
    return names


def _studio_approvals(accepted_names: Collection[set[str]]) -> set[str]:
    """Read Studio approvals in a child process while the caller holds the push lock."""
    root = Path(__file__).resolve().parents[2]
    python = root / "scripts/lib/py"
    reader = root / "scripts/review_links/public_item_approvals.py"
    environment = os.environ.copy()
    # Let the child select its checkout from its own entry script.
    _ = environment.pop("VERIFY_PY_ENTRY", None)
    result = subprocess.run([str(python), "-P", str(reader)],
                            input=json.dumps([sorted(names) for names in accepted_names]),
                            env=environment, capture_output=True, encoding="utf-8", check=False)
    if result.returncode:
        detail = result.stderr.strip().rpartition("\n")[2]
        raise PublicCheckError(f"Cannot read Studio approvals. {detail or f'Exit status {result.returncode}.'}")
    try:
        value = cast(object, json.loads(result.stdout))
    except ValueError as error:
        raise PublicCheckError("Studio returned invalid approvals.") from error
    if not isinstance(value, list) or not all(isinstance(name, str) for name in cast(list[object], value)):
        raise PublicCheckError("Studio returned invalid approvals.")
    approved = set(cast(list[str], value))
    wanted = {name for names in accepted_names for name in names}
    if not approved <= wanted:
        raise PublicCheckError("Studio returned an approval for a name outside the request.")
    return approved


def check(git: Callable[..., str], blobs: Callable[[set[str]], dict[str, bytes]], ref: str, base: str, tip: str
          ) -> ApprovedPromotion | OutsideHanaMain | WaitingPromotion:
    """Find the public items that still need approval before the push."""
    if ref != MAIN_REF:
        return OutsideHanaMain()
    urls = git("remote", "get-url", "--push", "--all", "origin").splitlines()
    if not any(_HANA_URL.fullmatch(url) for url in urls):
        return OutsideHanaMain()
    start = {name.text() for name in _start_approvals()}
    pending: dict[PublicItem, set[str]] = {}
    for item in _new_items(git, blobs, base, tip):
        names = _approval_names(item.name)
        if names.isdisjoint(start):
            pending[item] = names
    approved: set[str] = _studio_approvals(pending.values()) if pending else set()
    waiting = tuple(item for item, names in pending.items() if names.isdisjoint(approved))
    return WaitingPromotion(waiting) if waiting else ApprovedPromotion()
