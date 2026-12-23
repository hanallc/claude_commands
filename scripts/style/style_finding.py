"""Decode cargo-style finding proofs for the Python ledger and proposal commands."""

from __future__ import annotations

import json
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from scripts.style import approved_renames, declarations, rules, style_reader
from scripts.style.style_reader import json_integer as number, json_list, json_object, json_text as text


_RENAME_SCHEMA = 5
_DECLARATION_SCHEMA = 7


@dataclass(frozen=True)
class NoSyncedTip:
    """The ledger has no sync row."""


@dataclass(frozen=True)
class FindingReplies:
    """The ledger state and ordered proofs in one Rust reply."""

    tip: str | NoSyncedTip
    revision: object
    rows: tuple[dict[str, object], ...]


def _read_rows(repo: Path, database: Path, ids: Sequence[str],
               schema: int, arguments: Sequence[str]) -> FindingReplies:
    try:
        command = [str(style_reader.reader_binary()), "finding", "--repo", str(repo),
                   "--ledger", str(database), "--rename-policy",
                   str(Path(approved_renames.__file__).with_name("rename_policy.toml")), *arguments, *ids]
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
        if result.returncode:
            raise style_reader.ReaderError(result.stderr.strip() or f"cargo style finding exited {result.returncode}")
        reply = json_object(cast(object, json.loads(result.stdout)))
        if reply["schema"] != schema:
            raise ValueError(f"expected finding schema {schema}, got {reply['schema']!r}")
        return _decode(reply, ids)
    except (KeyError, OSError, ValueError) as error:
        raise style_reader.ReaderError(f"cannot read cargo style finding proofs: {error}") from error


def _decode(reply: dict[str, object], ids: Sequence[str]) -> FindingReplies:
    observed = json_object(reply["observed"])
    rows = tuple(map(json_object, json_list(reply["findings"])))
    if tuple(row["id"] for row in rows) != tuple(ids):
        raise ValueError("finding reply IDs differ from the request")
    tip = observed["synced_tip"]
    return FindingReplies(NoSyncedTip() if tip is None else text(tip), observed["ledger_revision"], rows)


def rename_proofs(repo: Path, database: Path, identity: str | Sequence[str], target: str, *,
                  ticket: Callable[..., dict[str, object]] | None = None) -> FindingReplies:
    """Read the rename proofs for the requested findings at one target."""
    ids = (identity,) if isinstance(identity, str) else tuple(identity)
    if ticket is not None:
        policy = Path(approved_renames.__file__).with_name("rename_policy.toml")
        return _decode(ticket("rename_proofs", ids=ids, commit=target, policy=str(policy)), ids)
    return _read_rows(repo, database, ids, _RENAME_SCHEMA, ("--rename-only", "--rename-target", target))


def rename_refusal(row: Mapping[str, object]) -> approved_renames.OuterBindingBlocked | approved_renames.OuterBindingUnproved:
    reason, line, source = text(row["reason"]), number(row["line"]), text(row["text"])
    if row["status"] == "blocked":
        return approved_renames.OuterBindingBlocked(reason, text(row["name"]), line, source)
    return approved_renames.OuterBindingUnproved(reason, line, source)


def applied_check(value: object) -> approved_renames.AppliedCheck:
    row = json_object(value)
    match row["status"]:
        case "applied_in_code":
            if "inline_module" in row:
                inline = json_object(row["inline_module"])
                pair = json_object(inline["pair"])
                return approved_renames.AppliedInlineModuleRename(
                    approved_renames.ApprovedRename(tuple(map(text, json_list(pair["qualifier"]))),
                                                    text(pair["parent"]), text(pair["old"]), text(pair["new"])),
                    tuple(map(text, json_list(inline["parent_modules"]))),
                )
            return approved_renames.AppliedInCode()
        case "not_applied":
            return approved_renames.RenameNotApplied(text(row["path"]))
        case "no_applied_check":
            return approved_renames.NoAppliedCheck(text(row["kind"]))
        case "blocked" | "unproved":
            return rename_refusal(row)
        case status:
            raise style_reader.ReaderError(f"cargo style finding returned unknown applied evidence {status!r}")


def declaration(value: object) -> declarations.Declaration:
    """Decode a declaration in a finding reply."""
    item = json_object(value)
    owner = json_object(item["owner"])
    scope = (declarations.ImplOrTraitItem(text(owner["name"]))
             if owner["kind"] == "impl_or_trait_item" else declarations.ModuleItem())
    return declarations.Declaration(text(item["keyword"]), text(item["name"]), scope)


def _rule_snapshot(catalog: Sequence[rules.Rule], pins: Mapping[str, set[str]]) -> dict[str, object]:
    return {"rules": {rule.rule_id: {
        "tier": rule.tier, "family": rule.family, "blob": rule.blob,
        "surface": rule.candidates.surface if rule.candidates else None,
        "identities": {pin: identity or None for pin, identity in rules.historical_identities(
            pins.get(rule.rule_id, set()) | {rule.blob}, rule).items()},
    } for rule in catalog}}


def follow_proofs(repo: Path, database: Path, ids: Sequence[str], catalog: Sequence[rules.Rule],
                  pins: Mapping[str, set[str]], approved: Callable[[Path], bool], *,
                  recheck: Sequence[Path] = (),
                  outside: Callable[..., dict[str, object]] | None = None,
                  follow: Callable[[Path, Path, Sequence[str]], dict[str, object]] | None = None,
                  scope: Literal["rows", "batch"] = "rows",
                  changed: type[Exception] = style_reader.ReaderError) -> FindingReplies:
    """Read every declaration and request approval only for decisions that affect a proof."""
    with tempfile.TemporaryDirectory(prefix="style-finding-") as folder:
        rules_path = Path(folder) / "rules.json"
        approvals_path = Path(folder) / "approvals.json"
        _ = rules_path.write_text(json.dumps(_rule_snapshot(catalog, pins)), encoding="utf-8")
        if outside is not None:
            return _decode(outside("outside_rename", rules=str(rules_path), ids=ids), ids)
        decisions = {str(path): "approved" if approved(path) else "unanswered" for path in dict.fromkeys(recheck)}
        positions = tuple(range(len(ids)))
        snapshot: tuple[str | NoSyncedTip, object] | None = None
        rows: list[dict[str, object]] = []
        while True:
            _ = approvals_path.write_text(json.dumps({"decisions": decisions}), encoding="utf-8")
            pending = tuple(ids[index] for index in positions)
            if follow is None:
                reply = _read_rows(repo, database, pending, _DECLARATION_SCHEMA,
                                   ("--rules", str(rules_path), "--approvals", str(approvals_path)))
            else:
                reply = _decode(follow(rules_path, approvals_path, pending), pending)
            if snapshot is None:
                snapshot = (reply.tip, reply.revision)
                rows.extend(reply.rows)
            else:
                if snapshot != (reply.tip, reply.revision):
                    raise changed("the ledger changed between approval rounds; rerun")
                for index, row in zip(positions, reply.rows, strict=True):
                    rows[index] = row

            # Rust stops each dependent row at its first missing decision.
            waiting = {index: text(outcome["path"]) for index in positions
                       if "declaration" in rows[index]
                       and (outcome := json_object(rows[index]["declaration"]))["status"] == "approval_unobserved"}
            if not waiting:
                return FindingReplies(reply.tip, reply.revision, tuple(rows))
            for path in dict.fromkeys(waiting.values()):
                if path in decisions:
                    raise style_reader.ReaderError(f"cargo style finding did not observe the approval for {path}")
                decisions[path] = "approved" if approved(Path(path)) else "unanswered"
            if scope == "rows":
                positions = tuple(waiting)
