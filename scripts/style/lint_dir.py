"""The lint dir records that style_sync and lint_keeper share; lint_keeper imports only this and copies."""

from __future__ import annotations

import json
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, cast

from scripts.copies import copies
from scripts.production.production_doc import Refusal
from scripts.style import _rule_request, style_config, style_reader

OWNER_FILE = "owner.json"
# The verifier records its group before it starts verify.sh.
VERIFIER_FILE = "verifier.pgid"
# Publishes its group, then runs verify.sh only while the owner lives: a sweep that found the owner dead
# either reads the group (and keeps the dir) or this check stops the wrapper before verify.sh starts.
VERIFIER_WRAPPER = ('printf %s "$$" > "$1.part" && mv "$1.part" "$1" && kill -0 "$2" 2>/dev/null'
                    ' && shift 2 && exec "$@"')


def use_supervisor() -> bool:
    return style_config.ticket_source() is style_config.ReaderSource.RUST


def supervise(event: str, **facts: object) -> dict[str, object]:
    with _rule_request.session():
        reply = _rule_request.read("lint_supervision", event=event, **facts)
    if "refusal" in reply:
        reason = style_reader.json_text(reply["refusal"])
        if event in ("owner", "group"):
            raise ValueError(reason)
        raise Refusal(reason)
    return reply


def verifier_group(directory: Path) -> int:
    path = directory / VERIFIER_FILE
    if not use_supervisor():
        return int(path.read_text())
    reply = supervise("group", path=str(path))
    if reply.get("missing"):
        raise FileNotFoundError(path)
    if "invalid" in reply:
        return int(style_reader.json_text(reply["invalid"]))
    return style_reader.json_integer(reply["group"])


def lint_prefix() -> str:
    """Name the start of each style lint folder; its sweep finds stopped runs by it."""
    return "style-sync-lint-"


def git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *arguments], capture_output=True, text=True, check=False,
                            pass_fds=copies.COMMAND_LOCKS.get())
    if result.returncode:
        raise Refusal(result.stderr.strip() or f"git {' '.join(arguments)} failed")
    return result.stdout.strip()


@dataclass(frozen=True)
class OwnerRecord:
    """Who owns a lint dir, and the git dir its checkout is registered in."""
    owner: int
    repo: Path

    def write(self, directory: Path) -> None:
        """One rename replaces the record, so a sweep never reads half a pid."""
        part = directory / f"{OWNER_FILE}.part"
        _ = part.write_text(json.dumps({"owner": self.owner, "repo": str(self.repo)}))
        _ = part.replace(directory / OWNER_FILE)

    @staticmethod
    def read(directory: Path) -> OwnerRecord:
        if use_supervisor():
            record = supervise("owner", path=str(directory / OWNER_FILE))
            return OwnerRecord(cast(int, record["owner"]), Path(style_reader.json_text(record["repo"])))
        payload = cast(object, json.loads((directory / OWNER_FILE).read_text()))
        if not isinstance(payload, dict):
            raise ValueError("owner record is not an object")
        fields = cast(dict[str, object], payload)
        owner, repo = fields.get("owner"), fields.get("repo")
        if not (isinstance(owner, int) and owner > 0 and isinstance(repo, str)):
            raise ValueError("owner record fields are invalid")
        return OwnerRecord(owner, Path(repo))


def verifier_command(directory: Path, owner: int, *, verify: Path) -> list[str]:
    return ["sh", "-c", VERIFIER_WRAPPER, "sh", str(directory / VERIFIER_FILE), str(owner),
            "bash", str(verify), "lint", "--check", "--no-cache"]


class LintCompleted(TypedDict):
    status: int
    output: str
    rewritten: bool
    checkout: str


class LintPreparationFailed(TypedDict):
    error: str


def target_identity(path: Path) -> tuple[int, int]:
    """Identify a real target directory by device and inode."""
    status = path.lstat()
    if use_supervisor():
        _ = supervise("target", path=str(path), directory=stat.S_ISDIR(status.st_mode))
    elif not stat.S_ISDIR(status.st_mode):
        raise Refusal(f"{path}: expected a real target directory")
    return status.st_dev, status.st_ino
