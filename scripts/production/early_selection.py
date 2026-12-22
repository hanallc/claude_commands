"""Select the test modules of an affected gate before the gate asks the queue for a place.

The gate reads the saved modules after the grant. It uses them only if the inputs of the selection are the same.
"""
from __future__ import annotations

from pathlib import Path
import sys

from scripts.build_queue.first_step import early_selection_file
from scripts.production import affected_modules, gate
from scripts.production.gate_modules import discover_test_modules


def save(repo: Path, assignment_file: Path) -> None:
    """Select from the clean checkout and save the modules beside the assignment file."""
    if affected_modules.dirty_paths(repo):
        return
    modules = discover_test_modules(repo)
    ledger = gate.PassedTreeLedger(repo, "tests-only", gate.head_test_tree(repo), sorted({suite for suite, _ in modules}))
    selection = affected_modules.select_affected(repo, ledger.certified_base(), [path for _, path in modules], set(),
                                                 state_dir=gate.gate_state_dir())
    if isinstance(selection, affected_modules.AffectedSelection):
        affected_modules.write_early_selection(early_selection_file(assignment_file), repo, selection)
        print(f"Selected {len(selection.modules)} of {len(modules)} modules before the place request", flush=True)


if __name__ == "__main__":
    save(Path(sys.argv[1]), Path(sys.argv[2]))
