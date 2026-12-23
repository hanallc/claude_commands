"""Serve fixed reader replies."""

import json
from pathlib import Path
import subprocess
import sys
from typing import cast

from scripts.style import style_ledger, style_reader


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
