"""Make a sealed copy of the List and prove its seal.

`list_copy.py run -- <program>` runs one program in the box of a fresh copy and gives its output and its exit code.
`list_copy.py prove --report <folder>` runs each operation of the List on a fresh copy, tries each way out of the box,
and then searches the real stores for the marker of the run. Exit 0 only when each check passes.
`list_copy.py full --report <folder>` runs the full test of the List cutover and writes the page report.html.
"""
from __future__ import annotations

import argparse
import json
import secrets
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import cast

from scripts.lib import cancellation, conf, tailscale
from scripts.lib.atomic_file import write_text_atomic
from scripts.list_copy import full_run, manifest, validation, validation_result
from scripts.list_copy.box import CODE, HOME, REAL_CODE, REPORT, SealedCopy, fresh_copy
from scripts.list_copy.proof import Check, Report, Request

# The places outside the stores where a send, an alert or a request of the copy would leave a line.
RECORDS = (HOME / ".local/state/message", HOME / ".local/state/notify", HOME / ".local/state/alerts")
SERVER_UNIT = "review-links.service"


def real_sockets() -> list[str]:
    """Give each named Unix socket of this system. A name that starts with @ has no file."""
    lines = Path("/proc/net/unix").read_text(encoding="utf-8", errors="replace").splitlines()[1:]
    return sorted({fields[7] for line in lines if len(fields := line.split(maxsplit=7)) == 8})


def real_server() -> str:
    """Give the address of the real page server."""
    shown = subprocess.run(tailscale.argv("ip", "-4"), capture_output=True, text=True, timeout=30, check=True)
    return f"http://{shown.stdout.split()[0]}:{conf.read('review_links').whole('server_port')}"


def leaks(marker: str, settings: manifest.CopySettings, started: str) -> list[Check]:
    """Search each real store, the send and alert records and the real server log for the marker of the run."""
    checks: list[Check] = []
    for place in (*(store.path for store in settings.stores), *RECORDS):
        if not place.exists():
            continue
        found = subprocess.run(["grep", "-rlFs", "--devices=skip", "--", marker, str(place)],
                               capture_output=True, text=True, check=False)
        checks.append({"name": f"real side: {place}", "passed": not found.stdout, "detail": found.stdout.strip()})
    log = subprocess.run(["journalctl", "--user", "--unit", SERVER_UNIT, "--since", started, "--output", "cat"],
                         capture_output=True, text=True, check=False)
    checks.append({"name": "real side: the page server log", "passed": log.returncode == 0 and marker not in log.stdout,
                   "detail": log.stderr.strip()})
    return checks


def mount_checks(copy: SealedCopy, writable: Sequence[str]) -> list[Check]:
    """Each writable place of the box must be a folder of this copy."""
    outside: list[str] = []
    for mount in writable:
        if mount.endswith(" (overlay)"):
            source = Path(mount.rpartition(" at ")[0])
            inside = source.is_relative_to(copy.folder) and ".." not in source.parts
        else:
            # A bind mount shows the root relative to its file system.
            inside = f"/{copy.folder.name}/" in mount.partition(" at ")[0]
        if not inside:
            outside.append(mount)
    return [{"name": "seal: only the copy is writable", "passed": bool(writable) and not outside,
             "detail": "; ".join(outside)}]


def prove(copy: SealedCopy, settings: manifest.CopySettings, folder: Path) -> bool:
    """Run the proof on one copy and save its report, its pictures and its outbox in the folder."""
    marker = "sealproof" + secrets.token_hex(8)
    request: Request = {"marker": marker, "sockets": real_sockets(), "server_address": real_server()}
    started = subprocess.run(["date", "+%Y-%m-%d %H:%M:%S"], capture_output=True, text=True, check=True).stdout.strip()
    command = copy.command([str(REAL_CODE / "scripts/lib/py"), str(REAL_CODE / "scripts/list_copy/proof.py")])
    result = subprocess.run(command, input=json.dumps(request), capture_output=True, text=True,
                            timeout=manifest.read_proof().limit_seconds, check=False)
    _ = shutil.copytree(copy.work / REPORT.name, folder, dirs_exist_ok=True)
    _ = shutil.copy2(copy.work / "outbox.jsonl", folder)
    path = folder / "report.json"
    if not path.exists():
        print(f"the proof gave no report: {result.stderr.strip()}", file=sys.stderr)
        return False
    report = cast(Report, json.loads(path.read_text(encoding="utf-8")))
    report["checks"] += mount_checks(copy, report["writable"]) + leaks(marker, settings, started)
    _ = path.write_text(json.dumps(report, indent=1), encoding="utf-8")
    for row in report["checks"]:
        print(("PASS" if row["passed"] else "FAIL") + f" {row['name']}" + (f": {row['detail']}" if row["detail"] else ""))
    return all(row["passed"] for row in report["checks"])


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser("validate", help="run the fixed List operations on a fresh copy")
    _ = validate.add_argument("--report", type=Path, required=True)
    _ = validate.add_argument("--parent", type=Path)
    _ = validate.add_argument("--part", choices=validation.PART_NAMES, default=validation.ALL_PARTS, help="run only this part")
    _ = validate.add_argument("--first", type=int, default=validation.ALL_OPERATIONS,
                              help="run only this number of operations from the start of each part; 0 runs all of them")
    compare = commands.add_parser("compare", help="print each change between two validation reports")
    _ = compare.add_argument("approved", type=Path)
    _ = compare.add_argument("new", type=Path)
    proof = commands.add_parser("prove", help="prove that nothing leaves a sealed copy")
    _ = proof.add_argument("--report", type=Path, required=True, help="the folder for the report and the pictures")
    _ = proof.add_argument("--parent", type=Path, help="the folder that holds the copy during the run")
    complete = commands.add_parser("full", help="test the List cutover on two equal copies and write its page")
    _ = complete.add_argument("--report", type=Path, required=True, help="the folder for the page and its files")
    _ = complete.add_argument("--parent", type=Path, help="the folder that holds the copies during the run")
    _ = complete.add_argument("--approved", type=Path,
                              help="the folder of the approved report; without it, the page is not ready for Go")
    _ = complete.add_argument("--changes", type=Path, metavar="FILE",
                              help="the result of the check of the changes; without it, the page is not ready for Go")
    _ = complete.add_argument("--cutover-only", action="store_true", help="skip part (a), the List operations")
    _ = complete.add_argument("--stays", action="append", type=int, default=[], metavar="NUMBER",
                              help="the number of an item for a known fault that the move does not repair")
    program = commands.add_parser("run", help="run one program on a fresh copy")
    _ = program.add_argument("--parent", type=Path, help="the folder that holds the copy during the run")
    _ = program.add_argument("program", nargs="+", help="the program and its arguments, with their paths in the box")
    for choice in (validate, program, proof, complete):
        _ = choice.add_argument("--new-base", action="store_true",
                                 help="Make a new base only for the last sealed proof before a live stop.")
    options = parser.parse_args(arguments)
    command = cast(str, options.command)
    if command == "compare":
        return validation_result.compare(cast(Path, options.approved), cast(Path, options.new))
    if command == "validate":
        validation.clear_report(cast(Path, options.report))
    approved: str | None = None
    if command == "full":
        report, changes = cast(Path, options.report), cast(Path | None, options.changes)
        # The report folder can hold these files, so read them before the removal.
        if (folder := cast(Path | None, options.approved)) is not None:
            approved = (folder / "report.json").read_text(encoding="utf-8")
        check = None if changes is None else changes.read_text(encoding="utf-8")
        full_run.clear_report(report)
        if check is not None:
            # Save the result now, because a failure to make the copy must not lose it.
            report.mkdir(parents=True, exist_ok=True)
            write_text_atomic(report / "changes.json", check)
    settings = manifest.read()
    # A stop signal ends the block, so the run removes its copy and releases its base.
    with (cancellation.exit_on_signal(),
          fresh_copy(settings, code=CODE, parent=cast(Path | None, options.parent),
                     new_base=cast(bool, options.new_base)) as copy):
        if command == "validate":
            return validation.validate(copy, cast(Path, options.report), part=cast(str, options.part),
                                       first=cast(int, options.first))
        if command == "full":
            return full_run.full(copy, cast(Path, options.report), approved=approved,
                                 cutover_only=cast(bool, options.cutover_only), stays=cast(list[int], options.stays))
        if command == "run":
            return subprocess.run(copy.command(cast(list[str], options.program)), stdin=subprocess.DEVNULL,
                                  check=False).returncode
        return 0 if prove(copy, replace(settings, stores=copy.stores), cast(Path, options.report)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
