#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Load and validate global and repository style rule metadata."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import re
import threading
import fnmatch
import json
import posixpath
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal, TypedDict, cast, final

from scripts.lib import git_files

from scripts.style import _rule_request, style_rules
from scripts.style.git_process import CheckCouldNotRun
from scripts.style.style_reader import ReaderError, json_list, json_object, json_text
from scripts.style._rule_family import Family as Family
from scripts.style.candidate_generators import CandidatesSpec

Tier = Literal["A", "B", "C", "D", "E"]
InputScope = Literal["file", "crate", "manifest"]
RuleOrigin = Literal["global", "local"]


@dataclass(frozen=True)
class NotStyleUnit:
    """The unit id does not name a style family."""


def style_family(unit: str) -> Family | NotStyleUnit:
    families: tuple[Family, ...] = ("names", "values", "types", "modules")
    for family in families:
        suffix = family
        if unit == suffix or unit.endswith("-" + suffix):
            return family
    return NotStyleUnit()


def pinned_family(text: str) -> Family | NotStyleUnit:
    """Read the family from pinned rule text."""
    match = re.search(r"(?m)^family:[ \t]*(names|values|types|modules)[ \t]*$", text)
    return cast(Family, match[1]) if match else NotStyleUnit()


# The ranked families, highest first. On each file a family's work waits while a family ranked above it has open work
# there. modules has no rank: structure blocking orders it.
FAMILY_RANKS: tuple[Family, ...] = ("types", "values", "names")


def ranked_above(family: Family) -> tuple[Family, ...]:
    """The families ranked above family, highest first; none for the top family or an unranked one."""
    return FAMILY_RANKS[:FAMILY_RANKS.index(family)] if family in FAMILY_RANKS else ()


@dataclass(frozen=True)
class RepoReach:
    """The rule governs the entire repository."""


@dataclass(frozen=True)
class MemberReach:
    member: str
    crate_dir: Path


@dataclass(frozen=True)
class WorkspaceMember:
    directory: str
    package_name: str


@dataclass(frozen=True)
class UserApproves:
    """The user answers each decision under the rule."""


@dataclass(frozen=True)
class AlwaysApproved:
    """The rule says `approval: always`: filing approves each new decision under it for the unit of its family."""
    family: Family


RuleApproval = UserApproves | AlwaysApproved


@dataclass(frozen=True)
class Rule:
    rule_id: str
    reach: RepoReach | MemberReach
    name: str
    path: Path
    tier: Tier | Literal["unclassified"]
    family: Family | None
    input_scope: InputScope
    mode_propose: bool
    candidates: CandidatesSpec | None
    pre_filter: str | None
    blob: str
    body_identity: str
    judgment_identity: str
    origin: RuleOrigin
    approval: RuleApproval


@final
class ValidatedRuleHistory:
    """Cache validated identities for one repository."""

    def __init__(self, repo: Path, repository: RuleRepositoryIdentity) -> None:
        self.identities: dict[tuple[str, RuleOrigin], str] = {}
        self.lock = threading.Lock()
        self._repo: Path = repo
        self._store: tuple[int, int] = repository.object_store_identity

    def _rust_identities(self, pins: list[str], rule: Rule) -> dict[str, str]:
        reply = _rule_request.read("rule_evaluation", evaluation="pins", path=str(rule.path), origin=rule.origin,
                                   root=str(self._repo), store=self._store, blobs=pins)
        return {pin: json_text(value) for pin, value in json_object(reply["identities"]).items()}

    def validated(self, pins: set[str], rule: Rule) -> dict[str, str]:
        with self.lock:
            missing = [pin for pin in pins if (pin, rule.origin) not in self.identities
                       and re.fullmatch(r"[0-9a-f]{40}", pin)]
            if missing:
                try:
                    values = self._rust_identities(missing, rule)
                except ReaderError:
                    return dict.fromkeys(pins, "")
                except (OSError, ValueError):
                    values = {}
                for pin in missing:
                    self.identities[pin, rule.origin] = values.get(pin, "")
            return {pin: self.identities.get((pin, rule.origin), "") for pin in pins}


@dataclass(frozen=True)
class RuleRepositoryIdentity:
    """The Git directory and object store currently installed at a rule repository."""

    common_dir: Path
    object_store_identity: tuple[int, int]

    @classmethod
    def at(cls, repo: Path) -> RuleRepositoryIdentity:
        try:
            common_dir = git_files.at(repo).common_dir
        except git_files.GitFilesError as error:
            raise OSError(str(error)) from error
        objects = (common_dir / "objects").resolve(strict=True)
        object_stat = objects.stat()
        return cls(common_dir, (object_stat.st_dev, object_stat.st_ino))


_RULE_BODIES: dict[RuleRepositoryIdentity, ValidatedRuleHistory] = {}
_RULE_BODIES_LOCK = threading.Lock()


def _validated_rule_history(repo: Path, repository: RuleRepositoryIdentity) -> ValidatedRuleHistory:
    with _RULE_BODIES_LOCK:
        if repository not in _RULE_BODIES:
            _RULE_BODIES[repository] = ValidatedRuleHistory(repo, repository)
        return _RULE_BODIES[repository]


def historical_identities(pins: set[str], rule: Rule) -> dict[str, str]:
    """Validate the old pins of one rule against the same object store."""
    result = dict.fromkeys(pins, "")
    if rule.blob in pins:
        result[rule.blob] = rule.judgment_identity
    old = pins - {rule.blob}
    if not old:
        return result
    repo = next((parent for parent in rule.path.parents if (parent / ".git").exists()), None)
    if repo is not None:
        try:
            repository = RuleRepositoryIdentity.at(repo)
            values = _validated_rule_history(repo, repository).validated(old, rule)
            if repository == RuleRepositoryIdentity.at(repo):
                result.update(values)
        except OSError:
            pass
    return result


class RuleValidationError(ValueError):
    """A named rule does not meet the metadata contract."""

    def __init__(self, path: Path, reason: str) -> None:
        super().__init__(f"{path}: {reason}")


def _table(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _workspace_match(directory: str, pattern: str) -> bool:
    def matches(parts: tuple[str, ...], patterns: tuple[str, ...]) -> bool:
        if not patterns:
            return not parts
        if patterns[0] == "**":
            return matches(parts, patterns[1:]) or bool(parts) and matches(parts[1:], patterns)
        return bool(parts) and fnmatch.fnmatchcase(parts[0], patterns[0]) and matches(parts[1:], patterns[1:])

    return matches(PurePosixPath(directory).parts, PurePosixPath(pattern).parts)


def workspace_members(manifests: dict[str, str]) -> tuple[WorkspaceMember, ...]:
    """Resolve explicit members and their recursive in-tree path dependencies.

    Manifest keys are repository-relative paths. Supplying text keeps working
    tree rule discovery and committed ledger snapshots on the same resolver.
    """
    root = _table(tomllib.loads(manifests.get("Cargo.toml", "")))
    workspace = _table(root.get("workspace"))
    patterns = tuple(value for value in cast(list[object], workspace.get("members", [])) if isinstance(value, str))
    exclusions = tuple(value for value in cast(list[object], workspace.get("exclude", [])) if isinstance(value, str))
    available = {str(PurePosixPath(path).parent): path for path in manifests}

    def excluded(directory: str) -> bool:
        parents = (directory, *(str(parent) for parent in PurePosixPath(directory).parents))
        return any(_workspace_match(parent, pattern) for parent in parents for pattern in exclusions)

    pending = [directory for directory in available if directory == "." or any(
        _workspace_match(directory, pattern) for pattern in patterns
    )]
    visited: set[str] = set()
    members: list[WorkspaceMember] = []
    inherited = _table(workspace.get("dependencies"))
    while pending:
        directory = pending.pop()
        if directory in visited or excluded(directory):
            continue
        visited.add(directory)
        manifest = _table(tomllib.loads(manifests[available[directory]]))
        name = _table(manifest.get("package")).get("name")
        if not isinstance(name, str):
            continue
        members.append(WorkspaceMember(directory, name))
        dependency_tables = [manifest, *(_table(target) for target in _table(manifest.get("target")).values())]
        for table in dependency_tables:
            for kind in ("dependencies", "dev-dependencies", "build-dependencies"):
                for dependency_name, value in _table(table.get(kind)).items():
                    dependency = _table(value)
                    base = directory
                    if dependency.get("workspace") is True:
                        dependency = _table(inherited.get(dependency_name))
                        base = "."
                    path = dependency.get("path")
                    if not isinstance(path, str) or PurePosixPath(path).is_absolute():
                        continue
                    dependency_dir = posixpath.normpath(posixpath.join(base, path))
                    if dependency_dir == ".." or dependency_dir.startswith("../"):
                        continue
                    if dependency_dir in available:
                        pending.append(dependency_dir)
    return tuple(sorted(members, key=lambda member: (-len(PurePosixPath(member.directory).parts), member.directory)))


def global_rule_paths() -> tuple[Path, ...]:
    """The file of each global rule, in name order. A rule's name is its file stem."""
    global_dir = style_rules.NATE_STYLE_DIR.resolve() / "rust"
    return tuple(path.resolve() for path in sorted(global_dir.glob("*.md")) if path.is_file())


def _catalog_rule(row: dict[str, object]) -> Rule:
    path = Path(json_text(row["path"]))
    member = row["member"]
    reach = RepoReach() if member is None else MemberReach(json_text(member), Path(json_text(row["directory"])))
    family = cast(Family | None, row["family"])
    approval = AlwaysApproved(family) if row["approval"] and family else UserApproves()
    candidates = None
    metadata = json_object(row["metadata"])
    _rule_request.remember(path, json_text(row["blob"]), metadata)
    block = json_object(metadata["fields"]).get("candidates")
    if block is not None:
        fields = style_rules.RuleFrontmatter(cast(style_rules.MetadataFields, json_object(block)))
        candidates = CandidatesSpec(
            kind=json_text(fields.fields["kind"]), origin=str(path),
            surface=cast(Literal["whole", "partial", "unclassified"], row["surface"]),
            uncovered=json_text(fields.fields.get("uncovered", "")), pattern=json_text(fields.fields.get("pattern", "")),
            exclude_pattern=json_text(fields.fields.get("exclude_pattern", "")),
            field_type_pattern=json_text(fields.fields.get("field_type_pattern", "")),
            globs=tuple(fields["globs"]), paths=tuple(fields["paths"]),
            paths_exempt=tuple(fields["paths_exempt"]), structs=tuple(fields["structs"]),
        )
    return Rule(json_text(row["rule_id"]), reach, json_text(row["name"]), path,
                cast(Tier | Literal["unclassified"], row["tier"]), family, cast(InputScope, row["input_scope"]),
                row["mode_propose"] is True, candidates, json_text(metadata["pre_filter"]) or None,
                json_text(row["blob"]), json_text(row["body_identity"]), json_text(row["judgment_identity"]),
                cast(RuleOrigin, row["origin"]), approval)


class Catalog(tuple[Rule, ...]):
    """Index the components that the reader selected for this checkout."""

    def __new__(cls, rows: list[dict[str, object]]) -> Catalog:
        catalog = super().__new__(cls, map(_catalog_rule, rows))
        catalog.classified = {}
        catalog.uncovered = {}
        for rule, row in zip(catalog, rows, strict=True):
            if rule.rule_id in catalog.classified:
                continue
            catalog.classified[rule.rule_id] = rule if row["classified"] else None
            if row["uncovered"] is not None:
                catalog.uncovered[json_text(row["uncovered"])] = rule
        return catalog

    classified: dict[str, Rule | None]
    uncovered: dict[str, Rule]


def selected_rules(reply: dict[str, object]) -> Catalog:
    if "invalid" in reply:
        raise RuleValidationError(Path(json_text(reply["path"])), json_text(reply["invalid"]))
    return Catalog([json_object(row) for row in json_list(reply["rules"])])


def load_rules(repo_root: Path | None, *, catalog: dict[str, object] | None = None) -> tuple[Rule, ...]:
    """Read every global rule, then root and member rules in a repository.

    Global rules predating classification metadata remain unclassified.
    Local rules and any declared classification metadata are validated.
    Use the loader's directory layout without its context-loading filters:
    this registry includes tool-enforced and Bevy rules for every repository.
    """
    global_root = style_rules.NATE_STYLE_DIR.resolve()
    try:
        reply = catalog if catalog is not None else _rule_request.read(
            "rule_catalog", global_root=str(global_root),
            repository=str(repo_root.expanduser().resolve()) if repo_root else None)
        return selected_rules(reply)
    except ReaderError as error:
        raise CheckCouldNotRun(f"style reader: {error}") from error


class RuleListing(TypedDict):
    rule_id: str
    name: str
    tier: Tier | Literal["unclassified"]
    family: Family | None
    input_scope: InputScope
    surface: Literal["whole", "partial", "unclassified"] | None


class ListArguments(argparse.Namespace):
    repo: str = ""
    json: bool = False


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    listing = subparsers.add_parser("list", help="List rule tiers, families, scopes and generator surfaces.")
    _ = listing.add_argument("--repo", default="", help="Include this repository's local rules.")
    _ = listing.add_argument("--json", action="store_true", help="Emit a JSON array.")
    args = parser.parse_args(namespace=ListArguments())
    try:
        rules = load_rules(Path(args.repo) if args.repo else None)
    except (CheckCouldNotRun, RuleValidationError, OSError) as error:
        parser.exit(2, f"rules: {error}\n")
    rows: list[RuleListing] = [
        {
            "rule_id": rule.rule_id,
            "name": rule.name,
            "tier": rule.tier,
            "family": rule.family,
            "input_scope": rule.input_scope,
            "surface": rule.candidates.surface if rule.candidates else None,
        }
        for rule in rules
    ]
    if args.json:
        print(json.dumps(rows, sort_keys=True))
    else:
        print("rule_id\tname\ttier\tfamily\tinput_scope\tsurface")
        for row in rows:
            print(f"{row['rule_id']}\t{row['name']}\t{row['tier']}\t{row['family'] or '-'}\t{row['input_scope']}\t{row['surface'] or '-'}")


if __name__ == "__main__":
    main()
