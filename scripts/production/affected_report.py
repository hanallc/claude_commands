"""Replay affected test selection against two committed trees."""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from scripts.buildlog import index, store
from scripts.production import affected_modules as affected
from scripts.production.gate_modules import GateRefused, discover_test_modules
from scripts.test_times.gate_record import ModuleReadRecord


@dataclass(frozen=True)
class ReplayedSelection:
    head: str
    selection: affected.AffectedSelection


def replay(repo: Path, base: str, head: str, reads: Mapping[str, ModuleReadRecord]) -> ReplayedSelection:
    git_env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    git_env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    base = affected.git_output(repo, "rev-parse", "--verify", "--end-of-options", base + "^{commit}", env=git_env).strip()
    head = affected.git_output(repo, "rev-parse", "--verify", "--end-of-options", head + "^{commit}", env=git_env).strip()
    at = affected.git_output(repo, "show", "-s", "--format=%cI", base, env=git_env).strip()
    with TemporaryDirectory(prefix="affected-replay-") as directory:
        tree = Path(directory).resolve() / "head"
        _ = affected.git_output(repo, "clone", "--shared", "--no-checkout", "--", str(repo), str(tree), env=git_env)
        _ = affected.git_output(tree, "-c", "core.hooksPath=/dev/null", "checkout", "--detach", head, env=git_env)
        modules = [path for _, path in discover_test_modules(tree)]
        selection = affected.select_affected(tree, affected.CertifiedBase(base, at), modules, set(),
                                             explain=True, input_mode=affected.SelectionReplay(reads, repo, git_env))
        if isinstance(selection, affected.FullSuite):
            raise affected.GraphError(selection.reason)
        relative_selection = affected.AffectedSelection(
            selection.base, selection.changed_files, tuple(path.relative_to(tree) for path in selection.modules),
            selection.run, tuple(affected.ModuleSelectionEvidence(row.module.relative_to(tree), row.matches)
                                 for row in selection.evidence),
        )
        return ReplayedSelection(head, relative_selection)


def rank(groups: Iterable[set[str]]) -> dict[str, int]:
    counts = Counter(name for group in groups for name in group)
    return dict(sorted(counts.items(), key=lambda row: (-row[1], row[0])))


def report(replayed: ReplayedSelection, module: str, *, as_json: bool) -> str:
    selection = replayed.selection
    rows = selection.evidence
    kinds = rank({match.kind.value for match in row.matches} for row in rows)
    paths = rank({match.changed_path for match in row.matches} for row in rows)
    support = rank({match.source for match in row.matches if match.source.endswith("_test_support.py")}
                   for row in rows)
    wanted = module.removeprefix("./")
    matches = next((row.matches for row in rows
                    if wanted in (row.module.as_posix(), row.module.as_posix().removeprefix("scripts/"))), ())
    if as_json:
        return json.dumps({"base": selection.base.commit, "head": replayed.head, "changed_paths": selection.changed_files,
                           "selected_count": len(selection.modules),
                           "selected_modules": [path.as_posix() for path in selection.modules],
                           "evidence_counts": kinds, "support_files": support, "path_counts": paths,
                           "module": wanted, "matches": [asdict(match) for match in matches]}, indent=2)
    lines = [f"Base {selection.base.commit}", f"Head {replayed.head}", f"Selected {len(selection.modules)} modules",
             "Modules by evidence kind"]
    lines.extend(f"  {count:>4}  {kind}" for kind, count in kinds.items())
    lines.append("Top support files by modules selected")
    lines.extend(f"  {count:>4}  {name}" for name, count in list(support.items())[:10])
    lines.append("Top changed paths by modules selected")
    lines.extend(f"  {count:>4}  {path}" for path, count in list(paths.items())[:10])
    if wanted:
        lines.append(f"Evidence for {wanted}" if matches else f"Module {wanted} was not selected")
        for match in matches:
            detail = f" ({match.detail})" if match.detail else ""
            lines.append(f"  {match.kind.value}  {match.changed_path}  via {match.source}{detail}")
    return "\n".join(lines)


class Arguments(argparse.Namespace):
    base: str = ""
    head: str = ""
    repo: Path = Path(".")
    reads_index: Path | None = None
    reads_before: str | affected.NoCompletionCutoff = affected.NO_COMPLETION_CUTOFF
    module: str = ""
    json: bool = False


def main(argv: Sequence[str] = ()) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("base", help="Base commit used for selection")
    _ = parser.add_argument("head", help="Head commit used for selection")
    _ = parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Git repository")
    _ = parser.add_argument("--reads-index", type=Path, help="Build log index with full-run read records")
    _ = parser.add_argument("--reads-before", default=affected.NO_COMPLETION_CUTOFF,
                            help="Use full runs completed before this ISO time")
    _ = parser.add_argument("--module", default="", help="Show evidence for this module path")
    _ = parser.add_argument("--json", action="store_true", help="Write JSON")
    args = parser.parse_args(argv, namespace=Arguments())
    try:
        if isinstance(args.reads_before, str):
            cutoff = datetime.fromisoformat(args.reads_before)
            if cutoff.utcoffset() is None:
                raise ValueError("--reads-before needs a time zone offset")
            completed_before = affected.CompletedBefore(cutoff)
        else:
            completed_before = args.reads_before
        path = args.reads_index or index.read_path_in(store.root())
        with closing(sqlite3.connect(index.read_only_path_uri(path), uri=True)) as connection:
            reads = affected.full_run_reads(connection, completed_before=completed_before)
        selection = replay(args.repo.resolve(), args.base, args.head, reads)
        print(report(selection, args.module, as_json=args.json))
    except (affected.GraphError, GateRefused, OSError, sqlite3.Error, ValueError) as error:
        print(f"affected_report: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
