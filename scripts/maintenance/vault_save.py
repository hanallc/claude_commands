"""Commit vault text and publish the reviewed first save."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TypedDict, cast

from scripts.alerts import switch
from scripts.lib import conf, land_main
from scripts.lib.atomic_file import write_bytes_atomic
from scripts.lib.main_push_lock import main_push_lock
from scripts.lib.user_zone import shown_time
from scripts.maintenance.vault_commit import VAULT_FSYNC, git_bytes
from scripts.production import duty_alert, staff
from scripts.production.unrouted_alert import send_message


TEXT_SUFFIXES = frozenset(".base .css .html .js .json .jsonl .md .patch .py .rs .sh .toml .tsv .txt .yaml".split())
TEXT_NAMES = frozenset((".gitignore", ".gitattributes", "Cargo.lock"))
NOTE_BACKUP = re.compile(r".*[.]md[.]backup-[0-9]{8}T[0-9]{12}", re.DOTALL)
OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
MEDIA_SUFFIXES = (
    "avif bmp gif heic heif ico jpeg jpg png svg tif tiff webp "
    "aac aiff flac m4a m4v mkv mov mp3 mp4 ogg opus wav webm"
).split()
OPERATIONS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer",
              "BISECT_START")
ORIGIN_MAIN = "refs/remotes/origin/main"
FIRST_SAVE_REF = "refs/vault-save/first-save"
SUBJECT = "vault: Save text files"
SCAN_FINDINGS_EXIT = 10
SCAN_REPORT_ERROR = "Cannot read the Gitleaks JSON report. Vault save stopped."
SCAN_REPORT_TEMPLATE = Path(__file__).with_name("vault_save_report.tmpl").resolve()
# Each Git call stops at vault_git_seconds. A clean filter starts one process for each path,
# so a Git call that names every selected path can pass that limit.
PATH_BATCH = 100
# The Vault save stopped row on the Alerts page (scripts/alerts/registry.py).
VAULT_SAVE_ALERT = 78
STOP_STATE = "vault-save-stop.json"


class SaveError(ValueError):
    pass


def install_producer_media_rules(folder: Path) -> None:
    path = folder / ".gitignore"
    if path.is_symlink():
        raise SaveError(f"{path}: the ignore file is a symlink")
    rules = ("# Ignore producer images and recordings.\n" + "".join(
        "*." + "".join(f"[{letter}{letter.upper()}]" for letter in suffix) + "\n"
        for suffix in MEDIA_SUFFIXES
    )).encode("ascii")
    try:
        current = path.read_bytes()
    except FileNotFoundError:
        current = b""
    if not current.endswith(rules):
        separator = b"\n" if current and not current.endswith(b"\n") else b""
        write_bytes_atomic(path, current + separator + rules)


def git(vault: Path, *args: str, input_data: bytes | None = None,
        env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    environment = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    _ = environment.pop("GIT_INDEX_FILE", None)
    if env is not None:
        environment.update(env)
    return git_bytes(str(vault), *args, input_data=input_data, env=environment)


def checked_bytes(vault: Path, *args: str, input_data: bytes | None = None, env: dict[str, str] | None = None) -> bytes:
    result = git(vault, *args, input_data=input_data, env=env)
    if result.returncode:
        detail = os.fsdecode(result.stderr or result.stdout).strip()
        raise SaveError(f"git {args[0]} failed" + (f": {detail}" if detail else ""))
    return result.stdout


def checked(vault: Path, *args: str, env: dict[str, str] | None = None) -> str:
    return os.fsdecode(checked_bytes(vault, *args, env=env))


def git_paths(vault: Path, *args: str) -> list[str]:
    return [os.fsdecode(name) for name in checked_bytes(vault, *args).split(b"\0")[:-1]]


def git_path(vault: Path, name: str) -> Path:
    return Path(checked(vault, "rev-parse", "--path-format=absolute", "--git-path", name).strip())


def writable(vault: Path) -> bool:
    branch = checked(vault, "branch", "--show-current").strip()
    git_dir = Path(checked(vault, "rev-parse", "--absolute-git-dir").strip())
    return branch == "main" and not any((git_dir / name).exists() for name in OPERATIONS)


def staged_paths(vault: Path, *, ignore_intent: bool = True) -> list[str]:
    intent = "--ita-invisible-in-index" if ignore_intent else "--ita-visible-in-index"
    return git_paths(vault, "diff", "--cached", intent, "--no-renames", "--ignore-submodules=none",
                     "--name-only", "-z", "HEAD")


def text_path(vault: Path, name: str, *, tracked: bool) -> bool:
    path = Path(name)
    if ".obsidian" in path.parts:
        return False
    if not (path.suffix.lower() in TEXT_SUFFIXES or path.name in TEXT_NAMES or NOTE_BACKUP.fullmatch(path.name)):
        return False
    try:
        return stat.S_ISREG((vault / path).lstat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return tracked


def selected_paths(vault: Path) -> tuple[list[str], list[str]]:
    changed = git_paths(vault, "diff", "--name-only", "--no-renames", "-z", "HEAD")
    new = git_paths(vault, "ls-files", "--others", "--exclude-standard", "-z")
    return ([name for name in changed if text_path(vault, name, tracked=True)],
            [name for name in new if text_path(vault, name, tracked=False)])


def with_paths(vault: Path, paths: list[str], *args: str, env: dict[str, str] | None = None) -> None:
    _ = checked_bytes(vault, *args, "--pathspec-from-file=-", "--pathspec-file-nul",
                      input_data=b"\0".join(map(os.fsencode, paths)) + b"\0", env=env)


def path_batches(paths: list[str]) -> list[list[str]]:
    return [paths[start:start + PATH_BATCH] for start in range(0, len(paths), PATH_BATCH)]


def add_paths(vault: Path, paths: list[str], *args: str, env: dict[str, str] | None = None) -> None:
    for batch in path_batches(paths):
        with_paths(vault, batch, "add", *args, env=env)


def mark_new(vault: Path, paths: list[str]) -> list[str]:
    """Mark new files with intent to add. Return the marked ones; a file deleted since the selection is left out."""
    marked: list[str] = []
    for batch in path_batches(paths):
        while batch:
            try:
                with_paths(vault, batch, "add", "--intent-to-add")
            except SaveError:
                present = [name for name in batch if text_path(vault, name, tracked=False)]
                if len(present) == len(batch):
                    raise
                batch = present
            else:
                marked += batch
                break
    return marked


def commit_batch(vault: Path, batch: list[str]) -> bool:
    """Commit the paths. False when none of them differs from HEAD any more, which git commit refuses."""
    try:
        with_paths(vault, batch, "commit", "--only", "-m", SUBJECT)
    except SaveError:
        if set(batch) & set(git_paths(vault, "diff", "--name-only", "--no-renames", "-z", "HEAD")):
            raise
        return False
    return True


def clear_intent(vault: Path, names: set[str]) -> None:
    """Remove the intent-to-add entries of these names; an entry with staged content stays."""
    intent = set(staged_paths(vault, ignore_intent=False)) - set(staged_paths(vault))
    for batch in path_batches(sorted(names & intent)):
        with_paths(vault, batch, "reset", "-q")


@dataclass(frozen=True)
class Stop:
    """Changed text that a run leaves uncommitted, and why."""
    reason: str
    count: int
    # The paths that a person must clear; empty when the reason is not a path.
    held: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return hashlib.sha256(json.dumps([self.reason, self.held]).encode()).hexdigest()


class StopState(TypedDict):
    since: str
    alerted: str


def read_stop(path: Path) -> StopState | None:
    try:
        record = cast(object, json.loads(path.read_bytes()))
    except FileNotFoundError:
        return None
    except ValueError:
        # A damaged record starts a new stop.
        return None
    if not isinstance(record, dict):
        return None
    fields = cast(dict[str, object], record)
    since, alerted = fields.get("since"), fields.get("alerted")
    if not isinstance(since, str) or not isinstance(alerted, str):
        return None
    return StopState(since=since, alerted=alerted)


def write_stop(path: Path, state: StopState) -> None:
    write_bytes_atomic(path, (json.dumps(state) + "\n").encode(), mode=0o600)


def stop_message(vault: Path, stop: Stop, since: str) -> str:
    lines = [f"Vault save stopped: {stop.count} changed text files in {vault} stay uncommitted.",
             f"Reason: {stop.reason}.",
             f"First stopped run: {shown_time(datetime.fromisoformat(since), labeled=True)}."]
    if stop.held:
        lines.append("Each path below has a staged change. Unstage it with "
                     + f"git -C {vault} restore --staged -- <path>; the file bytes stay. The next run saves it.")
        lines.extend(stop.held)
    return "\n".join(lines)


def alert_stop(vault: Path, stop: Stop, since: str) -> bool:
    """Send the stop to the vault-save-alerts duty holder. A fault is printed, never raised."""
    if not switch.allowed(VAULT_SAVE_ALERT):
        return False
    try:
        with conf.diagnostics(report=False):
            recipient = duty_alert.recipient(staff.Duty.VAULT_SAVE_ALERTS)
        send_message(recipient.address, Path(__file__).stem, recipient.message(stop_message(vault, stop, since)))
    except (OSError, RuntimeError, subprocess.SubprocessError, conf.Unusable, staff.StaffRefused) as error:
        print("Vault save alert failed: " + " ".join(str(error).splitlines()), file=sys.stderr)
        return False
    return True


def stopped(vault: Path, stop: Stop) -> int:
    """Fail the run. The second stopped run in a row alerts the duty holder, once for each reason and held set."""
    print(f"Vault save stopped: {stop.reason}. {stop.count} changed text files stay uncommitted.", file=sys.stderr)
    for name in stop.held:
        print(f"Staged: {name}", file=sys.stderr)
    path = git_path(vault, STOP_STATE)
    state = read_stop(path)
    if state is None:
        write_stop(path, StopState(since=datetime.now(timezone.utc).isoformat(), alerted=""))
    elif state["alerted"] != stop.key and alert_stop(vault, stop, state["since"]):
        write_stop(path, StopState(since=state["since"], alerted=stop.key))
    return 1


def save(vault: Path) -> int:
    with main_push_lock(vault, "vault-save", wait=False):
        ref = git(vault, "show-ref", "--verify", "--quiet", FIRST_SAVE_REF)
        if ref.returncode == 1:
            print("Vault save waits for the reviewed first save.")
            return 0
        if ref.returncode:
            raise SaveError("Git could not verify the reviewed first-save ref.")
        changed, new = selected_paths(vault)
        if not writable(vault):
            if changed or new:
                return stopped(vault, Stop("main is unavailable", len(changed) + len(new)))
            print("Vault save deferred while main is unavailable.")
            return 0
        # List 2584: a staged path stays staged and stops only itself; the other changed text is saved.
        staged = set(staged_paths(vault))
        held = tuple(name for name in changed if name in staged)
        base = checked(vault, "rev-parse", "HEAD").strip()
        # List 5918: a file can be deleted at any time. A new file is marked in the index only until its commit.
        unsaved = set(new)
        commits = 0
        try:
            paths = [name for name in changed if name not in staged] + mark_new(vault, new)
            for batch in path_batches(paths):
                if commit_batch(vault, batch):
                    commits += 1
                    unsaved.difference_update(batch)
        finally:
            if unsaved:
                clear_intent(vault, unsaved)
        if commits:
            # List 2584: commit --only hashes each path twice, once for the real index and once for the commit.
            # A write between the two leaves the real index older than HEAD. None of these paths was staged before.
            committed = set(paths)
            raced = [name for name in staged_paths(vault) if name in committed]
            for batch in path_batches(raced):
                with_paths(vault, batch, "reset", "-q")
            head = checked(vault, "rev-parse", "HEAD").strip()
            saved = git_paths(vault, "diff", "--name-only", "--no-renames", "-z", base, head)
            ending = "" if commits == 1 else f" {commits} commits ending at"
            print(f"Saved {len(saved)} paths in{ending} {head}.")
        elif not held:
            print("The vault has no text changes.")
        if held:
            return stopped(vault, Stop("the index has staged changes", len(held), held))
        git_path(vault, STOP_STATE).unlink(missing_ok=True)
    return 0


@dataclass(frozen=True)
class ReviewedPath:
    name: str
    mode: str
    blob: str
    source_hash: str


@dataclass(frozen=True)
class Review:
    base: str
    head: str
    files: tuple[ReviewedPath, ...]

    @classmethod
    def read(cls, path: Path, expected_hash: str) -> Review:
        try:
            data = path.read_bytes()
        except FileNotFoundError as error:
            raise SaveError("Run first-save scan and review its output first.") from error
        if hashlib.sha256(data).hexdigest() != expected_hash:
            raise SaveError("The manifest hash does not match the scanned manifest.")
        record = cast(dict[str, object], json.loads(data))
        base, head = record["base"], record["head"]
        if not (isinstance(base, str) and OBJECT_ID.fullmatch(base)
                and isinstance(head, str) and OBJECT_ID.fullmatch(head)):
            raise SaveError("The manifest contains invalid commit hashes.")
        files = tuple(
            ReviewedPath(entry["path"], entry["mode"], entry["blob"], entry["source_sha256"])
            for entry in cast(list[dict[str, str]], record["files"])
        )
        return cls(base, head, files)

    def write(self, path: Path) -> str:
        files = [{"path": entry.name, "mode": entry.mode, "blob": entry.blob, "source_sha256": entry.source_hash}
                 for entry in self.files]
        data = (json.dumps({"base": self.base, "head": self.head, "files": files}, indent=2) + "\n").encode()
        write_bytes_atomic(path, data, mode=0o600)
        return hashlib.sha256(data).hexdigest()

    def staged_blobs(self) -> dict[str, tuple[str, str]]:
        return {entry.name: (entry.mode, entry.blob) for entry in self.files}


def diff_blobs(vault: Path, *args: str, env: dict[str, str] | None = None) -> dict[str, tuple[str, str]]:
    data = checked_bytes(vault, "diff", "--raw", "--no-abbrev", "--no-renames", "--ignore-submodules=none",
                         "-z", *args, env=env)
    parts = data.split(b"\0")[:-1]
    blobs: dict[str, tuple[str, str]] = {}
    for header, name in zip(parts[::2], parts[1::2], strict=True):
        _, mode, _, blob, _ = header.split()
        blobs[os.fsdecode(name)] = (mode.decode("ascii"), blob.decode("ascii"))
    return blobs


def temporary_git_environment(vault: Path, folder: Path) -> dict[str, str]:
    objects = folder / "objects"
    objects.mkdir()
    alternate = str(git_path(vault, "objects")).replace("\\", "\\\\").replace('"', '\\"')
    return {
        "GIT_INDEX_FILE": str(folder / "index"),
        "GIT_OBJECT_DIRECTORY": str(objects),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": f'"{alternate}"',
    }


@contextmanager
def first_save_folder(vault: Path) -> Generator[Path]:
    """Use a private folder under the vault lock and remove any previous copy."""
    root = git_path(vault, "vault-save-work")
    with suppress(FileNotFoundError):
        shutil.rmtree(root)
    root.mkdir(mode=0o700)
    try:
        yield Path(tempfile.mkdtemp(dir=root))
    finally:
        shutil.rmtree(root)


@dataclass(frozen=True)
class SourceFile:
    mode: int
    data: bytes


def read_source(vault: Path, name: str) -> SourceFile | None:
    path = vault / name
    try:
        mode = path.lstat().st_mode
        if not stat.S_ISREG(mode):
            raise SaveError(f"{name!r} is no longer a regular file.")
        return SourceFile(mode, path.read_bytes())
    except (FileNotFoundError, NotADirectoryError):
        return None


def source_hash(data: bytes | None) -> str:
    return hashlib.sha256(data).hexdigest() if data is not None else ""


def copy_snapshot(vault: Path, folder: Path, blobs: dict[str, tuple[str, str]],
                  env: dict[str, str]) -> tuple[ReviewedPath, ...]:
    entries: list[ReviewedPath] = []
    filtered: dict[str, str] = {}
    folder.mkdir()
    for name, (mode, blob) in sorted(blobs.items()):
        file = read_source(vault, name)
        data = file.data if file is not None else None
        if mode == "000000":
            if data is not None:
                raise SaveError(f"{name!r} reappeared during the scan. Scan again.")
        elif mode in ("100644", "100755") and data is not None:
            source = folder / "files" / name
            source.parent.mkdir(parents=True, exist_ok=True)
            _ = source.write_bytes(data)
            raw_blob = f"blob {len(data)}\0".encode() + data
            algorithm = "sha256" if len(blob) == 64 else "sha1"
            if hashlib.new(algorithm, raw_blob).hexdigest() != blob:
                filtered[name] = blob
        else:
            raise SaveError(f"{name!r} changed type during the scan. Scan again.")
        entries.append(ReviewedPath(name, mode, blob, source_hash(data)))
    for name, data in zip(filtered, read_blobs(vault, list(filtered.values()), env), strict=True):
        staged = folder / "blobs" / name
        staged.parent.mkdir(parents=True, exist_ok=True)
        _ = staged.write_bytes(data)
    return tuple(entries)


def read_blobs(vault: Path, blobs: list[str], env: dict[str, str]) -> list[bytes]:
    """Read the blobs in one Git process, in the given order."""
    if not blobs:
        return []
    output = checked_bytes(vault, "cat-file", "--batch", input_data="".join(f"{blob}\n" for blob in blobs).encode(),
                           env=env)
    contents: list[bytes] = []
    position = 0
    for blob in blobs:
        end = output.find(b"\n", position)
        fields = output[position:end].decode("ascii").split() if end >= 0 else []
        if len(fields) != 3 or fields[0] != blob or fields[1] != "blob":
            raise SaveError(f"Git did not return the blob {blob}.")
        start = end + 1
        position = start + int(fields[2])
        if output[position:position + 1] != b"\n":
            raise SaveError(f"Git did not return the blob {blob}.")
        contents.append(output[start:position])
        position += 1
    if position != len(output):
        raise SaveError("Git returned more output than the requested blobs.")
    return contents


def ancestor(vault: Path, older: str, newer: str) -> bool:
    result = git(vault, "merge-base", "--is-ancestor", older, newer)
    if result.returncode not in (0, 1):
        raise SaveError("Git could not compare the first-save commits.")
    return result.returncode == 0


def fetch_main(vault: Path) -> str:
    _ = checked(vault, "fetch", "origin", f"refs/heads/main:{ORIGIN_MAIN}")
    return checked(vault, "rev-parse", ORIGIN_MAIN).strip()


@dataclass(frozen=True)
class GitleaksFindingLocation:
    file: str
    line: int
    rule_id: str

    @classmethod
    def from_report(cls, row: object) -> GitleaksFindingLocation:
        if not isinstance(row, dict):
            raise ValueError("Invalid Gitleaks finding.")
        fields = cast(dict[str, object], row)
        file, line, rule = fields.get("File"), fields.get("StartLine"), fields.get("RuleID")
        if (fields.keys() != {"File", "StartLine", "RuleID"}
                or not isinstance(file, str) or not file or type(line) is not int or line < 1
                or not isinstance(rule, str) or not rule):
            raise ValueError("Invalid Gitleaks finding location.")
        return cls(file, line, rule)


def scan_findings(report: bytes) -> list[GitleaksFindingLocation]:
    try:
        return [GitleaksFindingLocation.from_report(cast(object, json.loads(line)))
                for line in report.splitlines()]
    except (ValueError, RecursionError):
        raise SaveError(SCAN_REPORT_ERROR) from None


def scan_refusal(findings: list[GitleaksFindingLocation]) -> str:
    lines = [f"Gitleaks found a potential secret. Tell the {staff.Duty.VAULT_SAVE_ALERTS} duty holder the redacted finding."]
    for finding in findings:
        file = finding.file if finding.file.isprintable() else repr(finding.file)
        rule = finding.rule_id if finding.rule_id.isprintable() else repr(finding.rule_id)
        lines.append(f"{file}:{finding.line}: {rule}")
    return "\n".join(lines)


def scan(vault: Path, *args: str) -> None:
    result = subprocess.run(
        ["nix", "shell", "nixpkgs#gitleaks", "--command", "gitleaks", *args,
         "--redact=100", "--exit-code", str(SCAN_FINDINGS_EXIT),
         "--report-format", "template", "--report-template", str(SCAN_REPORT_TEMPLATE), "--report-path", "-"],
        cwd=vault, check=False, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    if result.returncode not in (0, SCAN_FINDINGS_EXIT):
        raise SaveError(f"Gitleaks failed with exit {result.returncode}.")
    findings = scan_findings(result.stdout)
    if result.returncode == SCAN_FINDINGS_EXIT and not findings:
        raise SaveError(SCAN_REPORT_ERROR)
    if result.returncode == SCAN_FINDINGS_EXIT or findings:
        raise SaveError(scan_refusal(findings))


def producer_folders(vault: Path, record: staff.StaffSnapshot) -> tuple[Path, ...]:
    """Name each producer document folder that staff places at the top of the vault."""
    root = vault.resolve()
    return tuple(sorted(row.doc.path for row in record.find(kind="producer")
                        if isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc))
                        and row.doc.path.parent.resolve() == root))


def scan_first_save(vault: Path, manifest: Path, producers: tuple[Path, ...]) -> None:
    with first_save_folder(vault) as folder:
        if staged_paths(vault, ignore_intent=False):
            raise SaveError("The index has staged changes. Clear them before scanning the first save.")
        manifest.unlink(missing_ok=True)
        manifest.with_suffix(".state").unlink(missing_ok=True)
        base = fetch_main(vault)
        head = checked(vault, "rev-parse", "HEAD").strip()
        if not ancestor(vault, base, head):
            raise SaveError("Reconcile local main with origin/main before scanning the first save.")
        for producer in producers:
            if producer.is_dir() and not producer.is_symlink():
                install_producer_media_rules(producer)
        changed, new = selected_paths(vault)
        paths = sorted(set(changed + new))
        if not paths:
            raise SaveError("The vault has no text changes to scan.")
        env = temporary_git_environment(vault, folder)
        _ = checked(vault, "read-tree", head, env=env)
        add_paths(vault, paths, "-A", env=env)
        blobs = diff_blobs(vault, "--cached", head, env=env)
        if set(blobs) != set(paths):
            raise SaveError("The selected paths changed during staging. Scan again.")
        snapshot = folder / "snapshot"
        files = copy_snapshot(vault, snapshot, blobs, env)
        summary = checked(vault, "diff", "--cached", "--stat", head, env=env).rstrip()
        scan(snapshot, "dir", ".")
        scan(vault, "git", f"--log-opts=--diff-merges=first-parent {base}..{head}", ".")
    if head != checked(vault, "rev-parse", "HEAD").strip():
        raise SaveError("Local main changed during the scan. Scan again.")
    digest = Review(base, head, files).write(manifest)
    print(f"Scanned {len(files)} paths.\n{summary}\nManifest {manifest}\nManifest hash {digest}")


def index_modes(vault: Path, env: dict[str, str]) -> dict[str, str]:
    modes: dict[str, str] = {}
    for entry in checked_bytes(vault, "ls-files", "--stage", "-z", env=env).split(b"\0")[:-1]:
        metadata, name = entry.split(b"\t", 1)
        modes[os.fsdecode(name)] = metadata.split()[0].decode("ascii")
    return modes


def verify_sources(vault: Path, review: Review, env: dict[str, str]) -> None:
    trust_mode = checked(vault, "config", "--type=bool", "--default=true", "--get", "core.filemode").strip() == "true"
    modes = {} if trust_mode else index_modes(vault, env)
    for entry in review.files:
        file = read_source(vault, entry.name)
        if source_hash(file.data if file is not None else None) != entry.source_hash:
            raise SaveError(f"{entry.name!r} changed after the scan. Scan again.")
        mode = "000000"
        if file is not None:
            if trust_mode:
                mode = "100755" if file.mode & stat.S_IXUSR else "100644"
            else:
                mode = modes.get(entry.name, "100644")
        if mode != entry.mode or (file is None and entry.blob != "0" * len(review.head)):
            raise SaveError(f"The mode or deletion for {entry.name!r} differs from the manifest. Scan again.")


def update_index(vault: Path, review: Review) -> None:
    entries = b"".join(
        f"{entry.mode} {entry.blob}\t".encode("ascii") + os.fsencode(entry.name) + b"\0"
        for entry in review.files
    )
    _ = checked_bytes(vault, "update-index", "-z", "--index-info", input_data=entries)


def create_reviewed_commit(vault: Path, review: Review) -> str:
    with first_save_folder(vault) as folder:
        env = temporary_git_environment(vault, folder)
        _ = checked(vault, "read-tree", review.head, env=env)
        verify_sources(vault, review, env)
        # The blob check proves that the batched adds staged the reviewed bytes.
        add_paths(vault, [entry.name for entry in review.files], "-A", env=env)
        staged = diff_blobs(vault, "--cached", review.head, env=env)
        reviewed = review.staged_blobs()
        for name in sorted(staged.keys() | reviewed.keys()):
            if staged.get(name) != reviewed.get(name):
                raise SaveError(f"The staged entry for {name!r} differs from the manifest. Scan again.")
        present = sorted({blob for mode, blob in reviewed.values() if mode != "000000"})
        if present:
            # Import only the checked blobs.
            hashes = "".join(f"{blob}\n" for blob in present)
            pack = checked_bytes(vault, "pack-objects", "--stdout", input_data=hashes.encode("ascii"), env=env)
            _ = checked_bytes(vault, "unpack-objects", input_data=pack)
        tree = checked(vault, "write-tree", env={"GIT_INDEX_FILE": env["GIT_INDEX_FILE"]}).strip()
    return checked(vault, "commit-tree", tree, "-p", review.head, "-m", SUBJECT).strip()


def read_commit_state(state: Path, manifest_hash: str) -> str | None:
    try:
        fields = state.read_text(encoding="ascii").split()
    except FileNotFoundError:
        return None
    if len(fields) != 2 or fields[0] != manifest_hash or not OBJECT_ID.fullmatch(fields[1]):
        raise SaveError("The first-save state does not match the manifest.")
    return fields[1]


def recover_reviewed_commit(vault: Path, review: Review, head: str, recorded: str | None) -> str:
    if recorded is None:
        # A stop after update-ref can leave main updated before the state file exists.
        revisions = checked(vault, "log", "--no-show-signature", "--no-decorate",
                            "--format=%H %P", "--ancestry-path", f"{review.head}..{head}")
    elif head == review.head or ancestor(vault, recorded, head):
        revisions = checked(vault, "rev-list", "--parents", "-n", "1", recorded)
    else:
        raise SaveError("Local main does not contain the recorded first-save commit.")

    reviewed = review.staged_blobs()
    for line in revisions.splitlines():
        commit, *parents = line.split()
        if parents == [review.head] and diff_blobs(vault, review.head, commit) == reviewed:
            if head != review.head:
                for name in diff_blobs(vault, commit, head):
                    if name in reviewed or any(str(parent) in reviewed for parent in Path(name).parents):
                        raise SaveError(f"{name!r} changed in local main after the first-save commit. Scan again.")
            return commit
    raise SaveError("Local main does not contain the reviewed commit. Scan again.")


def commit_first_save(vault: Path, manifest: Path, manifest_hash: str) -> None:
    review = Review.read(manifest, manifest_hash)
    state = manifest.with_suffix(".state")
    recorded = read_commit_state(state, manifest_hash)
    head = checked(vault, "rev-parse", "HEAD").strip()
    base = fetch_main(vault)
    if not ancestor(vault, review.base, base):
        raise SaveError("Origin main no longer contains the scanned base.")
    if recorded is None and head == review.head:
        if not ancestor(vault, base, review.head):
            raise SaveError("Origin main advanced outside the scanned history.")
        commit = create_reviewed_commit(vault, review)
    else:
        commit = recover_reviewed_commit(vault, review, head, recorded)
        if not (ancestor(vault, base, commit) or ancestor(vault, commit, base)):
            raise SaveError("Origin main diverged from the reviewed commit.")
    if head == review.head:
        _ = checked(vault, "update-ref", "refs/heads/main", commit, review.head)
    if recorded is None:
        write_bytes_atomic(state, f"{manifest_hash}\n{commit}\n".encode("ascii"), mode=0o600)
    # The reviewed entries match main after the ref update or recovery check.
    update_index(vault, review)
    landed = land_main.land(vault, commit, git_config=(VAULT_FSYNC,))
    if isinstance(landed.hook, land_main.HookFailed):
        print(land_main.hook_report(landed.hook), file=sys.stderr)
    if not ancestor(vault, commit, fetch_main(vault)):
        raise SaveError("Origin main does not contain the reviewed commit.")
    _ = checked(vault, "update-ref", FIRST_SAVE_REF, commit)
    manifest.unlink()
    state.unlink(missing_ok=True)
    print(f"Published the reviewed first save {commit}.")


class Arguments(argparse.Namespace):
    vault: Path | None = None
    command: str = ""
    action: str = ""
    manifest_hash: str = ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--vault", type=Path)
    modes = parser.add_subparsers(dest="command")
    first_save = modes.add_parser("first-save")
    actions = first_save.add_subparsers(dest="action", required=True)
    _ = actions.add_parser("scan")
    _ = actions.add_parser("commit").add_argument("manifest_hash")
    args = parser.parse_args(argv, namespace=Arguments())
    vault = (args.vault if args.vault is not None else Path.home() / "rust/hanadocs").resolve()
    try:
        root = Path(checked(vault, "rev-parse", "--show-toplevel").strip()).resolve()
        if vault != root:
            raise SaveError("Use the root of the vault checkout.")
        if args.command != "first-save":
            return save(vault)
        with main_push_lock(vault, "vault-first-save", wait=False):
            if not writable(vault):
                raise SaveError("Use the first save on main with no Git operation in progress.")
            manifest = git_path(vault, "vault-save-manifest.json")
            if args.action == "scan":
                scan_first_save(vault, manifest, producer_folders(vault, staff.snapshot()))
            else:
                commit_first_save(vault, manifest, args.manifest_hash)
        return 0
    except BlockingIOError:
        print("Vault save deferred because the vault lock is busy.", file=sys.stderr)
        return int(args.command == "first-save")
    except (OSError, ValueError, land_main.LandError, subprocess.TimeoutExpired) as error:
        print(f"Vault save failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
