"""Give a test checkout an ignored copy of a committed settings template."""

from collections.abc import Callable
from pathlib import Path

from scripts.lib import git_files
from scripts.worktree import settings_template


def copy_settings_template(claude: Path, checkout: Path, git: Callable[..., object]) -> Path:
    """Commit a template in the ~/.claude folder of the test, and return the ignored copy in the checkout."""
    exclude = git_files.at(checkout).common_dir / "info/exclude"
    exclude.parent.mkdir(exist_ok=True)
    with exclude.open("a", encoding="utf-8") as output:
        _ = output.write(f"{settings_template.SETTINGS_FILE}\n")
    template, copy = claude / settings_template.TEMPLATE_FILE, checkout / settings_template.SETTINGS_FILE
    for path in (template, copy):
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text("template\n")
    _ = git(claude, "init", "-q", "--initial-branch=main")
    _ = git(claude, "remote", "add", "origin", "https://example.invalid/claude_commands.git")
    _ = git(claude, "add", settings_template.TEMPLATE_FILE)
    _ = git(claude, "commit", "-q", "-m", "Write the template")
    return copy
