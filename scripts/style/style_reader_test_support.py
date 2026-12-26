"""Serve fixed reader replies, read ledger rows, write refill cells and compare rule judgments."""

from collections.abc import Mapping
import json
from pathlib import Path
import subprocess
import sys
from typing import cast

from scripts.style import refill_cells, rules, style_ledger, style_reader
from scripts.style.approved_renames import OuterBindingBlocked, OuterBindingUnproved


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
    """Read the sites that the writer stored at the current tip."""
    tip = ledger._synced_tip()  # pyright: ignore[reportPrivateUsage]
    connection = ledger._connection  # pyright: ignore[reportPrivateUsage]
    rows = cast(list[tuple[str, int, str]], connection.execute(
        "SELECT path,line,text FROM listed_sites WHERE rule=? AND tip=? ORDER BY path,line,text", (rule, tip.commit)).fetchall())
    return tuple(style_ledger.ListedSite(rule, path, tip.crate(path), line, text)
                 for path, line, text in rows if crate is None or tip.crate(path) == crate)


def candidates(ledger: style_ledger.Ledger) -> tuple[style_ledger.RuleCandidate, ...]:
    connection = ledger._connection  # pyright: ignore[reportPrivateUsage]
    rows = cast(list[tuple[str, str, str, int, str, str]], connection.execute(
        "SELECT ticket,unit,path,line,idea,created_at FROM rule_candidates ORDER BY created_at,ticket,path,line,idea"
    ).fetchall())
    return tuple(style_ledger.RuleCandidate(*row) for row in rows)


def latest_held(ledger: style_ledger.Ledger) -> dict[tuple[str, str], str]:
    connection = ledger._connection  # pyright: ignore[reportPrivateUsage]
    rows = cast(list[tuple[str, str, str]], connection.execute(
        'SELECT j.rule,j.path,j."commit" FROM active_judgments j WHERE j.verdict=\'held\' '
        + "AND j.id=(SELECT latest.id FROM active_judgments latest WHERE latest.rule=j.rule AND latest.path=j.path "
        + "ORDER BY latest.recorded_at DESC,latest.id DESC LIMIT 1)").fetchall())
    return {(rule, path): commit for rule, path, commit in rows}


def last_kind(ledger: style_ledger.Ledger, unit: str) -> str | None:
    """Read the kind of the last ticket assigned to the unit. Ignore a predecessor of an assigned ticket."""
    connection = ledger._connection  # pyright: ignore[reportPrivateUsage]
    row = cast(tuple[str] | None, connection.execute(
        "SELECT kind FROM tickets WHERE unit=?1 AND branch<>'' AND id NOT IN ("
        + "SELECT p.predecessor FROM ticket_predecessors p JOIN tickets s ON s.id=p.ticket "
        + "WHERE s.unit=?1 AND s.branch<>'') ORDER BY updated_at DESC,CAST(id AS INTEGER) DESC LIMIT 1",
        (str(ledger.unit_row(unit).id),)).fetchone())
    return row[0] if row else None


def judged(ledger: style_ledger.Ledger, finding: style_ledger.HeldFinding) -> style_ledger.JudgedCommit | style_ledger.NoJudgedCommit:
    writer = ledger._ticket_writer  # pyright: ignore[reportPrivateUsage]
    connection = ledger._connection  # pyright: ignore[reportPrivateUsage]
    origin = cast(tuple[str, str] | None, connection.execute(
        "SELECT checkpoint,base FROM tickets WHERE id=?", (finding.ticket,)).fetchone())
    judging = (origin,) if origin else ()
    reply = ledger._anchor_read(writer, judging, "judgment")  # pyright: ignore[reportPrivateUsage]
    commit = style_reader.json_text(reply["commit"])
    return style_ledger.JudgedCommit(commit) if commit else style_ledger.NoJudgedCommit()


def held_row(ledger: style_ledger.Ledger, rule: str, path: str) -> style_ledger.NewestHeldJudgment | style_ledger.NoHeldJudgment:
    connection = ledger._connection  # pyright: ignore[reportPrivateUsage]
    row = cast(object, connection.execute(
        'SELECT id,rule,path,"commit",ticket,worker,rule_blob,input_scope,input_fingerprint,declared_scope,read_files,'
        + "(SELECT id FROM active_judgments WHERE rule=?1 AND path=?2 ORDER BY recorded_at DESC,id DESC LIMIT 1) "
        + "FROM active_judgments WHERE rule=?1 AND path=?2 AND verdict='held' ORDER BY recorded_at DESC,id DESC LIMIT 1",
        (rule, path)).fetchone())
    return ledger._held_row(row)  # pyright: ignore[reportPrivateUsage]


def ticket_batch_owner(ledger: style_ledger.Ledger, id: str) -> style_ledger.BatchOwner | style_ledger.UnbatchedTicket:
    connection = ledger._connection  # pyright: ignore[reportPrivateUsage]
    row = cast(tuple[str] | None, connection.execute(
        "SELECT batch FROM ticket_batch_owners WHERE ticket=?", (id,)).fetchone())
    return style_ledger.BatchOwner(row[0]) if row else style_ledger.UNBATCHED_TICKET


def bulk_release(ledger: style_ledger.Ledger, id: str,
                 reasons: Mapping[str, str | OuterBindingBlocked | OuterBindingUnproved], *,
                 keep_decisions: bool = False) -> tuple[style_ledger.BulkRefusal, ...]:
    """Send the Rust action bulk_release, which no command sends. Each finding keeps its filed or waived state."""
    entries: list[dict[str, object]] = []
    for identity, cause in reasons.items():
        if isinstance(cause, str):
            entries.append({"identity": identity, "reason": cause, "disposition": None})
        else:
            disposition = ledger._rust_disposition(cause)  # pyright: ignore[reportPrivateUsage]
            entries.append({"identity": identity, "reason": cause.reason, "disposition": disposition})
    return ledger._rust_release(  # pyright: ignore[reportPrivateUsage]
        id, "bulk_release", keep_decisions=keep_decisions, entries=entries)


def withdrawal(ledger: style_ledger.Ledger, definitions: dict[str, rules.Rule]) -> style_ledger.Withdrawal:
    proof = ledger._withdrawal_proof(definitions)  # pyright: ignore[reportPrivateUsage]
    return ledger._withdrawal_rows(definitions, proof)  # pyright: ignore[reportPrivateUsage]


def repeated(ledger: style_ledger.Ledger, cells: tuple[style_ledger.Cell, ...], base: str) -> tuple[style_ledger.Cell, ...]:
    keys = [(cell.rule, cell.path) for cell in cells if cell.state == "stale"]
    history = style_ledger._decision(ledger._ticket_writer, "coverage", {"history": keys})  # pyright: ignore[reportPrivateUsage]
    result = ledger._ticket_coverage(history={"history": history, "query": {"repeated": base}})  # pyright: ignore[reportPrivateUsage]
    stale = tuple(cell for cell in cells if cell.state == "stale")
    return tuple(stale[i] for i in cast(list[int], result["repeated"]))


def identity_at(pin: str, rule: rules.Rule) -> str:
    return rules.historical_identities({pin}, rule)[pin]


def same_judgment(pin: str, rule: rules.Rule, *, compared_blob: str = "") -> bool:
    other = compared_blob or rule.blob
    identities = rules.historical_identities({pin, other}, rule)
    return bool(identities[pin]) and identities[pin] == identities[other]


def _cell_key(cells: refill_cells.JudgmentCells, path: str) -> str:
    return json.dumps((cells.facts.catalog, "rule", path, cells.view), separators=(",", ":"))


def save_open_cells(cells: refill_cells.JudgmentCells, paths: tuple[str, ...]) -> None:
    facts = cells.facts
    with facts.publication():
        _ = facts.connection.executemany(
            "INSERT INTO refill_cells(consumer_key,catalog,rule,path,view,input_identity,state,verdict,dirty_version,"
            + "objects,crate,family,tier,tip_reads) VALUES (?,?,'rule',?,?,?,'open','',0,'[]','alpha','names','C','')",
            [(_cell_key(cells, path), facts.catalog, path, cells.view, path) for path in paths])


def cell_rows(cells: refill_cells.JudgmentCells, paths: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    rows = [cast(tuple[str, str], cells.facts.connection.execute(
        "SELECT state,verdict FROM refill_cells WHERE consumer_key=? AND dirty_version=0",
        (_cell_key(cells, path),)).fetchone()) for path in paths]
    cells.used.update(("rule", path) for path in paths)
    return tuple(rows)
