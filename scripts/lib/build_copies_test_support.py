"""Give numbered copy tests private roots."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import os
import signal
import stat
import subprocess
import sys
from typing import cast
from unittest import TestCase, mock

from scripts.buildlog.store import host_name
from scripts.lib import build_folders, conf
from scripts.lib.git_test_support import commit_repository, fixture_git_environment, write_fixture_git_config
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint import memory_test_support
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.production import staff
from scripts.worktree import worktree_records, worktrees


@dataclass(frozen=True)
class CopyTestConfiguration:
    settings: Path
    machine: str
    environment: Mapping[str, str]


def fixture_live_build_root(test: TestCase, root: Path) -> Path:
    """Give the test a private home, configuration, and live build root."""
    home = root / "home"
    live = home / "build"
    config = home / ".claude" / "config"
    machine = "linux-guest"
    write_private_build_roots(config / "build_folders.conf", home, machine)
    _ = cast(object, test.enterContext(mock.patch("socket.gethostname", return_value=machine)))
    _ = cast(object, test.enterContext(mock.patch.dict(os.environ, {
        **config_environment(config),
        "HOME": str(home),
        build_folders.TEST_LIVE_BUILD_ROOT_ENV: str(live),
    })))
    return live


def write_private_build_roots(settings: Path, root: Path, machine: str) -> None:
    """Set a private build root for the fixture."""
    if not settings.exists():
        _ = write_config_fixture(settings)
    hosts = tuple(sorted({"natedev", conf.host_key_name(machine)}))
    memory_test_support.write_private_build_roots(settings, root / "build", hosts=hosts)


def private_copy_config(root: Path, *, configuration: Path | None = None) -> CopyTestConfiguration:
    """Give direct calls and child commands private roots without a caller session."""
    environment = config_environment(configuration if configuration is not None else root / "config")
    settings = Path(environment["CONF_DIR"]) / "build_folders.conf"
    machine = host_name()
    fixed = f"""# whole: 1..
names.suffix_length=8
# whole: 1..64
names.repository_key_length=8
names.suffix_characters=abcdefghijklmnopqrstuvwxyz0123456789_
roots.system=/tmp
roots.temporary={root / 'temporary'}
roots.workspace={root / 'workspaces'}
roots.session={root / 'session'}
roots.scratch={root / 'scratch'}
roots.copies={root / 'workspaces'}
roots.gate={root / 'gate'}
patterns.tool={{purpose}}{{suffix}}
patterns.named={{showrunner}}-{{unit}}/{{work}}-{{purpose}}
patterns.legacy-unique={{purpose}}{{suffix}}
patterns.legacy-stable={{purpose}}
patterns.editable={{repository}}-{{owner}}/{{purpose}}
patterns.temporary={{repository}}/{{owner}}-{{purpose}}-{{suffix}}
patterns.gate={{purpose}}-{{suffix}}
patterns.standing={{repository}}/{{owner}}-gate{{suffix}}
patterns.target={{purpose}}
patterns.scratch={{purpose}}-{{suffix}}
prefixes.queue-place=queue-place-
# range: 0.001..60
locks.probe_wait_seconds=0.25
# range: 0.001..1
locks.probe_retry_seconds=0.005
# whole: 1..
folders.unused_days=2"""
    fixed_lines = fixed.splitlines()
    keys = {line.partition("=")[0] for line in fixed_lines if "=" in line}
    replaced_prefixes = tuple(f"{key}." for key in keys if key != "roots.gate")
    lines = [line for line in settings.read_text().splitlines()
             if (key := line.partition("=")[0].strip()) not in keys and not key.startswith(replaced_prefixes)]
    lines.extend(fixed_lines)
    _ = settings.write_text("\n".join(lines) + "\n")
    write_private_build_roots(settings, root, machine)
    copies = settings.with_name("copies.conf")
    _ = write_config_fixture(copies, f"remote_registry={root / 'remote-mirrors'}\ngit_timeout_seconds=10\n")
    git_config = write_fixture_git_config(root)
    staff_file = root / "staff.json"
    if not staff_file.exists():
        _ = staff_file.write_text(staff.StaffSnapshot(()).encode())
    environment.update({
        "SCRATCH_ROOT": str(root / "scratch"),
        "SCRATCH_COPIES_ROOT": str(root / "workspaces"), "SCRATCH_HOLDS": str(root / "holds.json"),
        "SESSION_TEMP_ROOT": str(root / "session"), "SESSION_FORMER_ROOT": str(root / "former-session"),
        "CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": "", "CLAUDE_SESSION_FOLDER": "",
        "BUILDLOG_OWNER_STAFF_ID": "", "STAFF_FILE": str(staff_file),
        "GIT_CONFIG_GLOBAL": str(git_config), "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
    })
    return CopyTestConfiguration(settings, machine, environment)


def interrupt_copy_after_staging(path: Path) -> Path:
    """Stop a fixture removal just after it renames the numbered copy."""
    old_stages = set(path.parent.glob(".removing-*"))
    command = """
import os
from pathlib import Path
import signal
import sys
from unittest.mock import patch

from scripts.lib import build_copies, build_folders
from scripts.lint import tmp_sweep

path = Path(sys.argv[1])
rename = build_folders._rename_without_replacing

def stop_after_staging(directory, source, destination):
    rename(directory, source, destination)
    if source == path.name and destination.startswith(".removing-"):
        os.kill(os.getpid(), signal.SIGKILL)

with (patch.object(build_folders, "_rename_without_replacing", stop_after_staging),
      patch.object(tmp_sweep, "removal_process_paths", return_value=tmp_sweep.ProcessUsesKnown([]))):
    build_copies.remove_numbered_copy(path)
"""
    checkout = Path(__file__).resolve().parents[2]
    stopped = subprocess.run([sys.executable, "-c", command, str(path)], cwd=checkout,
                             env={**os.environ, "PYTHONPATH": str(checkout)}, capture_output=True,
                             text=True, timeout=TEST_HANG_GUARD_SECS)
    if stopped.returncode != -signal.SIGKILL:
        raise AssertionError(stopped.stderr)
    stage, = (folder for folder in set(path.parent.glob(".removing-*")) - old_stages if folder.is_dir())
    return stage


def record_legacy_worktree(root: Path, checkout: Path, output: Path) -> worktree_records.WorktreeRecord:
    """Register a checkout outside the managed worktree layout."""
    repository = root / "assignment-repo"
    repository.mkdir()
    environment = fixture_git_environment(root)
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("remote", "add", "origin", "https://example.invalid/proof.git"),
    ):
        subprocess.run(["git", "-C", str(repository), *arguments], capture_output=True,
                       timeout=TEST_HANG_GUARD_SECS, env=environment).check_returncode()
    base = commit_repository(repository, "assignment", allow_empty=True, env=environment)
    subprocess.run(["git", "-C", str(repository), "worktree", "add", "-b", "legacy", str(checkout), base],
                   capture_output=True, timeout=TEST_HANG_GUARD_SECS, env=environment).check_returncode()
    record = worktree_records.WorktreeRecord(
        1, str(checkout), "legacy", str(repository), base, "main", output.parent.name, "2026-12-04T00:00:00+00:00",
        worktree_records.RecordedWorktreeOutput(output.parent.name, output.name, output),
    )
    worktrees.write_record(record)
    return record


def fixed_registration_snapshot(
    build: Path, source: Path, *records: Path,
) -> dict[Path, bytes | tuple[str, ...]]:
    """Record the fixed folders, registrations, and recovery records."""
    git = source / ".git"
    roots = (build, git / "worktrees", git / "mac-linux-worktree", git / "mac-smoke-worktree", *records)
    entries: dict[Path, bytes | tuple[str, ...]] = {}
    for root in roots:
        for entry in (root, *sorted(root.rglob("*"))):
            try:
                mode = entry.lstat().st_mode
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(mode):
                entries[entry] = ("link", str(entry.readlink()))
            elif stat.S_ISDIR(mode):
                entries[entry] = ("directory",)
            else:
                entries[entry] = entry.read_bytes()
    return entries


class FixedRegistrationKillPoint(Enum):
    """Select where to stop the first registration with KILL."""

    BEFORE_GIT = "before-git"
    DURING_RESCUE = "during-rescue"


def kill_fixed_registration(
    source: Path, checkout: Path, commit: str, environment: Mapping[str, str], point: FixedRegistrationKillPoint,
) -> None:
    """Leave the registration mark after KILL at the selected point."""
    program = """
import os
from pathlib import Path
import signal
import sys
from unittest.mock import patch

from scripts.lib import build_copies, build_folders, git_rescue

source, checkout = map(Path, sys.argv[1:3])
commit, point = sys.argv[3:5]
registration = (build_folders.FixedCheckoutRegistration.MAC_SMOKE if checkout.name == "mac"
                else build_folders.FixedCheckoutRegistration.MAC_LINUX)
checkout_source = build_folders.FixedCheckoutSource(source, registration)
run_rescue_git = git_rescue._git

def kill_before_git(*args):
    os.kill(os.getpid(), signal.SIGKILL)

def kill_during_rescue(folder, *words, **options):
    if words[0] == "update-ref":
        os.kill(os.getpid(), signal.SIGKILL)
    return run_rescue_git(folder, *words, **options)

stop = (patch.object(build_folders, "_register_fixed_build_checkout", side_effect=kill_before_git)
        if point == "before-git" else patch.object(git_rescue, "_git", side_effect=kill_during_rescue))
with build_folders.fixed_repository_build_folder(
    checkout.parent.name, machine=checkout.name, unit="first", checkout_source=checkout_source,
) as folder, stop:
    assert folder == checkout, (folder, checkout)
    (folder / "user-work").write_bytes(b"work before registration")
    (folder / "target").mkdir()
    (folder / "target/cache").write_bytes(b"Cargo output")
    build_copies.prepare_fixed_checkout(source, folder, commit, reserved=("target",), registration=registration)
"""
    tree = Path(__file__).resolve().parents[2]
    result = subprocess.run([sys.executable, "-c", program, str(source), str(checkout), commit, point.value],
                            cwd=tree, env=environment, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
    if result.returncode != -signal.SIGKILL:
        raise AssertionError(f"The registration worker did not die by KILL: {result.returncode}\n{result.stderr}")
    git_entry = checkout / ".git"
    if point is FixedRegistrationKillPoint.BEFORE_GIT:
        unexpected_entry = os.path.lexists(git_entry)
    else:
        unexpected_entry = not git_entry.is_file()
    if unexpected_entry:
        raise AssertionError(f"{checkout}: unexpected Git pointer after KILL at {point.value}")
