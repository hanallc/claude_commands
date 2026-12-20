"""Find phase files without loading reservation or worktree code."""
from pathlib import Path

PHASES_DIR = "phases"
WORKTREE_FILE = "worktree"


def phase_directory_name(phase: str) -> str:
    """Keep the same characters as the phase launchers."""
    name = "".join(character for character in phase if character.isalnum() or character in "._-")
    return "" if name in (".", "..") else name


def phase_directory(session_dir: Path, phase: str) -> Path:
    return session_dir / PHASES_DIR / phase_directory_name(phase)


def run_directory(directory: Path) -> Path:
    """Return the run folder that holds a phase folder."""
    return directory.parent.parent
