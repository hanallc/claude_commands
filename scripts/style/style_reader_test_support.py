"""Serve fixed reader replies."""

import json
from pathlib import Path
import subprocess
import sys
from typing import cast

from scripts.style import _rule_request, refill_cells, refill_findings, refill_inputs, rules, style_ledger, style_reader


def fixed_reader(root: Path, fixture: str, *, version: str = "", calls: Path | None = None) -> Path:
    """Create a reader executable that serves the named reply fixture."""
    binary = root / "cargo-style"
    checkout = Path(__file__).resolve().parents[2]
    replies = Path(__file__).with_name("reader_replies") / f"{fixture}.json"
    record_call = (f"with open({str(calls)!r}, 'a') as log:\n    log.write('call\\n')\n" if calls else "")
    _ = binary.write_text(
        f"#!{sys.executable}\n"
        + "import sys\n"
        + f"sys.path.insert(0, {str(checkout)!r})\n"
        + "from scripts.style.style_reader_test_support import replay_reply\n"
        + record_call
        + f"replay_reply({str(replies)!r}, {version!r})\n"
    )
    binary.chmod(0o755)
    return binary


def replay_reply(fixture: str, version: str) -> None:
    """Print the recorded reply for the request."""
    if version and sys.argv[1:] == ["--version"]:
        print(version)
        return
    request = style_reader.json_object(cast(object, json.load(sys.stdin)))
    repository = style_reader.json_text(request.pop("repository"))
    if "blobs" in request:
        request["blobs"] = sorted(map(style_reader.json_text, style_reader.json_list(request["blobs"])))
    commits = tuple(map(style_reader.json_text, style_reader.json_list(request["commits"]))) if request.get("trees") else ()
    if commits:
        # Match tree requests by content because fixture commit IDs depend on the commit date.
        result = subprocess.run(["git", "-C", repository, "rev-parse", *(f"{commit}^{{tree}}" for commit in commits)],
                                capture_output=True, text=True, check=True)
        request["commits"] = result.stdout.splitlines()
    cases = style_reader.json_list(cast(object, json.loads(Path(fixture).read_text())))
    for case in map(style_reader.json_object, cases):
        if case["request"] == request:
            for index, row in enumerate(map(style_reader.json_object, style_reader.json_list(case["reply"]))):
                if commits:
                    row["commit"] = commits[index]
                print(json.dumps(row))
            return
    raise ValueError(f"No fixed reader reply for {request!r}.")


def listed_sites(ledger: style_ledger.Ledger, rule: str, crate: str | None = None) -> tuple[style_ledger.ListedSite, ...]:
    """Read the sites that the Rust writer stored at the current tip."""
    tip = ledger._synced_tip()  # pyright: ignore[reportPrivateUsage]
    writer = ledger._ticket_writer  # pyright: ignore[reportPrivateUsage]
    rows = style_ledger._decision(writer, "listed-sites", rule, tip.commit)  # pyright: ignore[reportPrivateUsage]
    return tuple(style_ledger.ListedSite(rule, path, tip.crate(path), line, text)
                 for path, line, text in cast(list[tuple[str, int, str]], rows) if crate is None or tip.crate(path) == crate)


def candidates(ledger: style_ledger.Ledger) -> tuple[style_ledger.RuleCandidate, ...]:
    connection = ledger._connection  # pyright: ignore[reportPrivateUsage]
    rows = cast(list[tuple[str, str, str, int, str, str]], connection.execute(
        "SELECT ticket,unit,path,line,idea,created_at FROM rule_candidates ORDER BY created_at,ticket,path,line,idea"
    ).fetchall())
    return tuple(style_ledger.RuleCandidate(*row) for row in rows)


def latest_held(ledger: style_ledger.Ledger) -> dict[tuple[str, str], str]:
    writer = ledger._ticket_writer  # pyright: ignore[reportPrivateUsage]
    rows = style_ledger._decision(writer, "record-latest-held")  # pyright: ignore[reportPrivateUsage]
    return {(rule, path): commit for rule, path, commit in cast(list[tuple[str, str, str]], rows)}


def last_kind(ledger: style_ledger.Ledger, unit: str) -> str | None:
    return cast(str | None, ledger._shared_read({"last_issued": str(ledger.unit_row(unit).id)}))  # pyright: ignore[reportPrivateUsage]


def judged(ledger: style_ledger.Ledger, finding: style_ledger.HeldFinding) -> style_ledger.JudgedCommit | style_ledger.NoJudgedCommit:
    writer = ledger._ticket_writer  # pyright: ignore[reportPrivateUsage]
    origin = cast(tuple[str, str] | None, style_ledger._decision(writer, "finding-origin", finding.ticket))  # pyright: ignore[reportPrivateUsage]
    judging = ((origin[0], origin[1]),) if origin else ()
    reply = ledger._anchor_read(writer, judging, "judgment")  # pyright: ignore[reportPrivateUsage]
    commit = style_reader.json_text(reply["commit"])
    return style_ledger.JudgedCommit(commit) if commit else style_ledger.NoJudgedCommit()


def held_row(ledger: style_ledger.Ledger, rule: str, path: str) -> style_ledger.NewestHeldJudgment | style_ledger.NoHeldJudgment:
    row = style_ledger._decision(ledger._ticket_writer, "finding-newest", rule, path)  # pyright: ignore[reportPrivateUsage]
    return ledger._held_row(row)  # pyright: ignore[reportPrivateUsage]


def withdrawal(ledger: style_ledger.Ledger, definitions: dict[str, rules.Rule]) -> style_ledger.Withdrawal:
    proof = ledger._withdrawal_proof(definitions)  # pyright: ignore[reportPrivateUsage]
    return ledger._withdrawal_rows(definitions, proof)  # pyright: ignore[reportPrivateUsage]


def repeated(ledger: style_ledger.Ledger, cells: tuple[style_ledger.Cell, ...], base: str) -> tuple[style_ledger.Cell, ...]:
    keys = [(cell.rule, cell.path) for cell in cells if cell.state == "stale"]
    history = style_ledger._decision(ledger._ticket_writer, "coverage", {"history": keys})  # pyright: ignore[reportPrivateUsage]
    result = ledger._ticket_coverage(history={"history": history, "query": {"repeated": base}})  # pyright: ignore[reportPrivateUsage]
    stale = tuple(cell for cell in cells if cell.state == "stale")
    return tuple(stale[i] for i in cast(list[int], result["repeated"]))


def stored_outcome(results: refill_findings.FindingResults, identity: str) -> refill_findings.StoredFindingProof | refill_inputs.UnstoredFact:
    fingerprint = refill_inputs.input_identity((refill_findings.FINDING_RESULT_VERSION, ()))
    row = cast(tuple[str, str, str] | None, results.facts.rust(
        "lookup-footprint-follow-outcome", results.key(identity, "synced"), fingerprint))
    if row is None:
        return refill_inputs.UnstoredFact()
    return refill_findings.StoredFindingProof(row[0], tuple(cast(list[str], json.loads(row[1]))),
                                              tuple((p, a) for p, a in cast(list[tuple[str, bool]], json.loads(row[2]))))


def line_totals(ledger: style_ledger.Ledger, tip: str, paths: tuple[str, ...]) -> dict[str, int]:
    """Exercise the Rust count reader and the extension on the test connection."""
    blobs = style_ledger.tree_entries(ledger.repo, tip)
    objects = {path: blobs[path].object for path in paths if path in blobs}
    store = str(ledger.git_common_directory(ledger.repo))
    facts = ledger._judgment_facts()  # pyright: ignore[reportPrivateUsage]
    counts, _, missing = cast(tuple[dict[str, int], list[str], list[str]], facts.rust(
        "lookup-counts", store, list(dict.fromkeys(objects.values())), ()))
    if missing:
        reply = _rule_request.read("line_counts", repo=str(ledger.repo), blobs=missing, cached=[])
        if "invalid_utf8" in reply:
            _ = bytes(cast(list[int], reply["invalid_utf8"])).decode()
        counts.update(cast(dict[str, int], reply["counts"]))
        with facts.publication():
            _ = facts.rust("save-counts", store, [(blob, counts[blob]) for blob in missing])
    for path in paths:
        if path not in objects:
            _ = style_ledger._git_bytes(ledger.repo, "show", f"{tip}:{path}")  # pyright: ignore[reportPrivateUsage]
    return {path: counts[blob] for path, blob in objects.items()}


def save_open_cells(cells: refill_cells.JudgmentCells, paths: tuple[str, ...], identity: str = "") -> None:
    facts = cells.facts
    versions = facts.source_versions()
    with facts.publication():
        for path in paths:
            key = json.dumps((facts.catalog, "rule", path, cells.view), separators=(",", ":"))
            values = {"consumer_key": key, "catalog": facts.catalog, "rule": "rule", "path": path,
                      "view": cells.view, "input_identity": identity or path, "state": "open", "verdict": "",
                      "dirty_version": 0, "objects": "[]", "crate": "alpha", "family": "names", "tier": "C", "tip_reads": ""}
            _ = facts.rust("save-cell", {"versions": versions, "values": values, "edges": []})


def cell_rows(cells: refill_cells.JudgmentCells, paths: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    facts = cells.facts
    keys = [json.dumps((facts.catalog, "rule", path, cells.view), separators=(",", ":")) for path in paths]
    if facts.connection.in_transaction:
        rows = [cast(list[str], facts.rust("lookup-cell", key)) for key in keys]
    else:
        batch = cast(dict[str, list[str]], facts.rust("lookup-cells", facts.catalog, cells.view, "rule", None))
        rows = [batch[key] for key in keys]
    cells.used.update(("rule", path) for path in paths)
    return tuple((row[1], row[2]) for row in rows)
