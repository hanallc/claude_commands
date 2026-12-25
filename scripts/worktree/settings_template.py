"""Recognize an unchanged copy of the settings template in a finished worktree."""

from dataclasses import dataclass
from functools import cache
import os
from pathlib import Path
import stat
import subprocess

from scripts.buildlog.repository import checkout_git_environment
from scripts.lib.git_blob import git_blob_id
from scripts.worktree import worktree_records


SETTINGS_FILE = ".claude/settings.local.json"
TEMPLATE_FILE = "templates/settings_local.json"


@dataclass(frozen=True)
class TemplateVersions:
    blobs: frozenset[str]


@dataclass(frozen=True)
class TemplateHistoryUnreadable:
    """The history cannot prove that a file equals a template version."""


def template_copies(checkout: Path) -> tuple[str, ...]:
    """Name the settings file of the checkout if its bytes are a version of the template, else name nothing."""
    try:
        blob = git_blob_id(_settings_bytes(checkout))
        versions = template_versions(worktree_records.main_checkout_for_word("claude"))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, worktree_records.Refused):
        return ()
    return (SETTINGS_FILE,) if isinstance(versions, TemplateVersions) and blob in versions.blobs else ()


@cache
def template_versions(repository: Path) -> TemplateVersions | TemplateHistoryUnreadable:
    """Read the blob id of each template version one time for each run."""
    environment = {**checkout_git_environment(), "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1"}
    try:
        shallow = worktree_records.git(repository, "rev-parse", "--is-shallow-repository", environment=environment)
        if shallow.stdout.strip() != "false":
            return TemplateHistoryUnreadable()
        objects = worktree_records.git(repository, "rev-list", "--objects", "--full-history", "HEAD", "--",
                                       TEMPLATE_FILE, environment=environment).stdout
    except (OSError, ValueError, subprocess.SubprocessError, worktree_records.Refused):
        return TemplateHistoryUnreadable()
    rows = (line.partition(" ") for line in objects.splitlines())
    return TemplateVersions(frozenset(blob for blob, _, name in rows if name == TEMPLATE_FILE))


def _settings_bytes(checkout: Path) -> bytes:
    """Read the settings file. A link, also in place of its folder, raises OSError."""
    folder, name = os.path.split(SETTINGS_FILE)
    directory = os.open(checkout / folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    with open(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(f"{checkout / SETTINGS_FILE}: not a regular file")
        return source.read()
