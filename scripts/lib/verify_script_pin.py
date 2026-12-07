"""Find the original checkout for a pinned Verify script."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from functools import cached_property
import os
from pathlib import Path
import stat
import sys


PIN_ENV = ("VERIFY_SCRIPT_PIN", "VERIFY_SCRIPT_REPO", "VERIFY_SCRIPT_COMMIT", "VERIFY_SCRIPT_PIN_IDENTITY")
VERIFY_ENTRY = Path("scripts/direct/verify.sh")


class UnpinnedVerify(Enum):
    NO_PIN = "no Verify script pin"


@dataclass(frozen=True)
class VerifyScriptPin:
    folder: Path
    repository: Path
    commit: str

    @cached_property
    def identity(self) -> tuple[int, int]:
        info = self.folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise OSError(f"{self.folder}: invalid Verify pin folder")
        return info.st_dev, info.st_ino

    def environment(self) -> dict[str, str]:
        device, inode = self.identity
        return dict(zip(PIN_ENV, (str(self.folder), str(self.repository), self.commit, f"{device}:{inode}"), strict=True))

    def take_detached_ownership(self) -> None:
        from scripts.lib.build_folders import detach_verify_pin

        detach_verify_pin(self.folder, self.identity)

    def report_retained(self, cause: str) -> None:
        print(f"kept for a manual removal list: {self.folder} (verify, {cause})", file=sys.stderr)

    def remove(self) -> None:
        """Remove the private script copy when its owner ends."""
        from scripts.lib.build_folders import remove_verify_pin

        try:
            remove_verify_pin(self.folder, 0, self.identity, phase="detached")
        except (OSError, ValueError) as error:
            if not isinstance(error, FileNotFoundError) or self.folder.exists():
                detail = error.strerror if isinstance(error, OSError) else None
                self.report_retained(f"cleanup lock or removal failed: {detail or error}")


def from_code_root(root: Path, environment: Mapping[str, str] = os.environ) -> VerifyScriptPin | UnpinnedVerify:
    """Use the pin if its source stamp matches the caller's paths and commit."""
    folder, repository, commit, identity = (environment.get(key, "") for key in PIN_ENV)
    if (folder and repository and commit and root == Path(folder)
            and root.name.startswith("verify-scripts.") and Path(repository).is_absolute()):
        expected = os.fsencode(repository) + b"\0" + os.fsencode(commit) + b"\0"
        try:
            pin = VerifyScriptPin(root, Path(repository), commit)
            device, inode = pin.identity
            if identity and identity != f"{device}:{inode}":
                return UnpinnedVerify.NO_PIN
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                info = os.fstat(directory)
                if (info.st_dev, info.st_ino) != (device, inode):
                    return UnpinnedVerify.NO_PIN
                marker = os.open(".verify-source", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(marker, "rb") as source:
                    info = os.fstat(marker)
                    if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                            and source.read(len(expected) + 1) == expected):
                        return pin
            finally:
                os.close(directory)
        except OSError:
            pass
    return UnpinnedVerify.NO_PIN


