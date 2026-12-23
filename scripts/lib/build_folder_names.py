"""Validate names in the build folder layout."""

import re


BUILD_FOLDER_SIDECAR = re.compile(r"(.+)\.(?:lock|lease\.json(?:\.[0-9a-f]{16}\.tmp)?)")
UNIT_LOCKS = ".unit-locks"
CLAIM_LOCKS = ".build-claim-locks"


class InvalidFolderForm(ValueError):
    """A value cannot identify a folder in the build layout."""


def metadata_folder_name(name: str) -> str:
    """Return the folder name for a sidecar, or the unchanged name."""
    match = BUILD_FOLDER_SIDECAR.fullmatch(name)
    return match[1] if match else name


def check_build_folder_component(name: str) -> None:
    if name in (".", "..") or "/" in name or "\x00" in name:
        raise ValueError("a build folder name must be one path component")


def build_folder_component(name: str) -> str:
    if not name:
        raise InvalidFolderForm("a build folder name must not be empty")
    if metadata_folder_name(name) != name or name in (UNIT_LOCKS, CLAIM_LOCKS):
        raise InvalidFolderForm(f"{name!r} is reserved for build folder metadata")
    try:
        check_build_folder_component(name)
    except ValueError as error:
        raise InvalidFolderForm(str(error)) from error
    return name
