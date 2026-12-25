"""Change the List model under a List stop. Keep the stop until release or restore."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shlex
import subprocess
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, is_dataclass, replace
from datetime import datetime
from enum import Enum
from http.client import HTTPConnection
from pathlib import Path
from typing import Protocol, cast

from scripts.lib import conf, machines, ssh_command
from scripts.lib.atomic_file import write_text_atomic
from scripts.list_copy import manifest
from scripts.list_stop.admission import StopState
from scripts.list_stop.list_stop import ListStop, list_stop, saved_stop
from scripts.mac_test import mac_transport
from scripts.production import cutover_plan, list_records, list_settings, owner_work, record_store, staff, the_list
from scripts.production.cutover_plan import ChangeReason, PlannedChange
from scripts.production.list_records import ItemState, ListItem, UnassignedOwner
from scripts.review_links import go_check, page_frame, review_link

_TOOL = "~/.claude/scripts/lib/py ~/.claude/scripts/production/cutover.py"
_STATUS = "~/.claude/scripts/lib/py ~/.claude/scripts/list_stop/list_stop.py status"
_PARTS = ("Drain", "Backup", "Change", "Check", "Switch and restart", "Read checks")


@dataclass(frozen=True)
class MachineFacts:
    machine: str
    checkout: str
    loaded: str
    started: str
    open_files: tuple[str, ...] = ()


class PageNotReadyError(ConnectionError):
    """The server gave a timeout or HTTP 503. A later read can pass."""


class Programs(Protocol):
    def restart(self) -> None: ...
    def facts(self) -> Sequence[MachineFacts]: ...
    def check_pages(self) -> str: ...


def _start_deadline() -> float:
    return time.monotonic() + conf.read(manifest.CONFIG).number("server_start_seconds")


def _wait_for_page(page: Callable[[str], bytes], path: str, deadline: float) -> str:
    while True:
        try:
            return page(path).decode()
        except PageNotReadyError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


def check_pages(page: Callable[[str], bytes]) -> str:
    deadline = _start_deadline()
    while True:
        body = _wait_for_page(page, page_frame.STUDIO_PAGE_PATH, deadline)
        match = re.search(r"<p data-list-source-failure[^>]*>([^<]*)", body)
        if not match or time.monotonic() >= deadline:
            break
        time.sleep(0.2)
    _ = _wait_for_page(page, page_frame.STUDIO_PAGE_PATH + "?org-chart=1", deadline)
    return html.unescape(match.group(1)).strip() if match else ""


def _page(path: str) -> bytes:
    return read_page(go_check.server_address(), path)


def read_page(address: tuple[str, int], path: str) -> bytes:
    host, port = address
    connection = HTTPConnection(host, port, timeout=conf.read("review_links").whole("page_request_timeout_seconds"))
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        body = response.read()
    except OSError as error:
        kind = PageNotReadyError if isinstance(error, TimeoutError) else ConnectionError
        raise kind(f"Cannot read {host}{path}. {error}") from error
    finally:
        connection.close()
    if response.status == 503:
        raise PageNotReadyError(f"{host}{path} returned HTTP 503.")
    if response.status != 200 or not body:
        raise RuntimeError(f"{host}{path} returned HTTP {response.status} and {len(body)} bytes.")
    return body


def _command(*args: str) -> str:
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, text=True).stdout.strip()


def _open_files() -> tuple[str, ...]:
    server = _command("systemctl", "--user", "show", "review-links", "--property=MainPID", "--value")
    root = record_store.state_root().resolve()
    found: list[str] = []
    for process in Path("/proc").iterdir():
        if not process.name.isdigit() or process.name in (server, str(os.getpid())):
            continue
        try:
            for descriptor in (process / "fd").iterdir():
                try:
                    target = descriptor.readlink()
                except OSError:
                    continue
                if target.is_relative_to(root):
                    name = (process / "comm").read_text().strip()
                    found.append(f"{name} (PID {process.name}) holds {target}")
        except (PermissionError, FileNotFoundError, ProcessLookupError):
            continue
    return tuple(sorted(found))


def local_facts(machine: str) -> MachineFacts:
    """Read the server of this machine. The console address names the natedev server, also on the Mac."""
    port = conf.read("review_links").whole("server_port")
    checkout = _command("git", "-C", str(Path.home() / ".claude"), "rev-parse", "HEAD")
    deadline = _start_deadline()
    while True:
        try:
            server = review_link.tailscale_ip(), port
            data = list_records.json_fields(cast(object, json.loads(read_page(server, "/console/loaded-revision"))))
            break
        except (OSError, subprocess.SubprocessError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)
    return MachineFacts(machine, checkout, str(data["revision"] or data["reason"]), str(data["started"]))


def _mac(command: str) -> str:
    """Run the command on the Mac. SSH to the Mac ends with 0 also after a failure, so the Mac prints the exit code."""
    result = mac_transport.run_mac_command(
        (), command, lambda argv: ssh_command.run(argv[-1], host="mac", ssh_program="ssh"), final_marker=True)
    if isinstance(result, str):
        raise RuntimeError(result)
    if isinstance(result, mac_transport.MacCommandUnconfirmed):
        raise RuntimeError(f"The Mac gave no exit code. {result.stderr.strip()}".strip())
    if result.status:
        raise RuntimeError(f"Mac command failed with exit code {result.status}. {result.stderr.strip()}".strip())
    return result.output


class LivePrograms:
    def restart(self) -> None:
        failures: list[str] = []
        try:
            _ = _command("systemctl", "--user", "restart", "review-links")
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            failures.append(f"Local restart failed. {error}")
        try:
            _ = _mac("launchctl kickstart -k gui/$(id -u)/org.nixos.review-links")
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            failures.append(f"Mac restart failed. {error}")
        if failures:
            raise RuntimeError(" ".join(failures))

    def facts(self) -> Sequence[MachineFacts]:
        local = replace(local_facts(machines.this_machine()), open_files=_open_files())
        code = ("import json, dataclasses; from scripts.production.cutover import local_facts; "
                "print(json.dumps(dataclasses.asdict(local_facts('Mac'))))")
        remote = _mac("cd ~/.claude && scripts/lib/py -c " + shlex.quote(code))
        data = cast(dict[str, str], json.loads(remote))
        return local, MachineFacts("Mac", data["checkout"], data["loaded"], data["started"])

    def check_pages(self) -> str:
        return check_pages(_page)


def _value(value: object) -> object:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.name
    if isinstance(value, frozenset):
        return sorted(cast(frozenset[str], value))
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    return str(value)


def _plan_entry(change: PlannedChange) -> dict[str, object]:
    differences: dict[str, object] = {}
    for attribute in fields(ListItem):
        old = cast(object, getattr(change.before, attribute.name))
        new = cast(object, getattr(change.after, attribute.name))
        if old != new:
            differences[attribute.name] = {"old": old, "new": new}
    return {"number": change.before.number, "title": change.before.title,
            "reasons": [reason.name for reason in change.reasons], "fields": differences}


def _show_facts(facts: Sequence[MachineFacts]) -> list[str]:
    lines: list[str] = []
    for row in facts:
        lines.append(f"- {row.machine} runs {row.loaded} since {row.started}. The checkout is {row.checkout}.")
        lines.extend(f"  - {entry}" for entry in row.open_files)
    return lines


@dataclass
class Report:
    folder: Path
    revision: str
    started: float
    times: dict[str, float] = field(default_factory=dict)
    changes: tuple[PlannedChange, ...] = ()
    faults: list[str] = field(default_factory=list)
    facts: Sequence[MachineFacts] = ()
    restored: Sequence[MachineFacts] = ()
    notice: str = ""

    @contextmanager
    def measure(self, part: str) -> Generator[None]:
        start = time.monotonic()
        try:
            yield
        finally:
            self.times[part] = time.monotonic() - start

    def text(self) -> str:
        lines = ["# List cutover", "", f"Revision {self.revision}", "", "## Changes"]
        for reason in ChangeReason:
            count = sum(reason in change.reasons for change in self.changes)
            lines.append(f"- {reason.name} | {count}")
        lines.extend(["", "## Items that lose Blocked"])
        items = sorted((change.before for change in self.changes if ChangeReason.LINK_MARK in change.reasons),
                       key=lambda item: item.number)
        for item in items:
            step = " ".join(item.next_step.split()) or "None."
            links = ", ".join(map(str, the_list.after_numbers(item)))
            lines.append(f"- Item {item.number} | {item.title} | After: {links} | Next step: {step}")
        if not items:
            lines.append("None.")
        lines.extend(["", "The save writes no files outside the List stores."])
        lines.extend(["", "## Faults", *([f"- {fault}" for fault in self.faults] or ["None."]), "", "## Programs"])
        lines.extend(_show_facts(self.facts))
        if self.notice:
            lines.extend(["", "## List page notice", self.notice])
        if self.restored:
            lines.extend(["", "## Programs after restore", *_show_facts(self.restored)])
        lines.extend(["", "## Time"])
        for part in _PARTS:
            duration = f"{self.times[part]:.3f} s" if part in self.times else "Did not start"
            lines.append(f"- {part} | {duration}")
        for part, seconds in self.times.items():
            if part not in _PARTS:
                lines.append(f"- {part} | {seconds:.3f} s")
        lines.append(f"- Total stop so far | {time.time() - self.started:.3f} s")
        return "\n".join(lines) + "\n"

    def publish(self) -> None:
        text = self.text()
        write_text_atomic(self.folder / "report.md", text)
        print(text, end="")


def _scan() -> tuple[list_records.ScannedListRow, ...]:
    def unreadable(keeper: staff.StaffId, identity: str) -> bool:
        raise list_records.ListError(f"Cannot read {list_records.item_store(keeper).path(identity)}.")

    return list_records.scan_list_records(require_root=True, skip_unreadable=unreadable)


def _read_checks(before: Sequence[ListItem], report: Report, programs: Programs) -> None:
    owners = {item.owner for item in before if item.state not in (ItemState.CLOSED, ItemState.DELIVERED)
              and not isinstance(item.owner, UnassignedOwner)}
    for owner, result in owner_work.read_many(owners).by_owner.items():
        if isinstance(result, owner_work.UnreadableOrder):
            raise ValueError(f"Cannot read the queue order for {owner}. {result.error}") from result.error
    report.notice = programs.check_pages()
    actual = {row.item.number: row.item.state for row in _scan()}
    expected = {item.number: item.state for item in before if item.state in (ItemState.WORKING, ItemState.QUEUED)}
    for change in report.changes:
        if change.after.state is ItemState.QUEUED:
            expected[change.after.number] = ItemState.QUEUED
    for number, state in expected.items():
        if actual.get(number) is not state:
            raise ValueError(f"L{number} must be {state.value}.")
    for number, state in actual.items():
        if state is ItemState.QUEUED and number not in expected:
            raise ValueError(f"L{number} entered the queue outside the plan.")


def _change(stop: ListStop, report: Report, programs: Programs) -> None:
    with report.measure("Backup"):
        stop.back_up(())
    with report.measure("Change"):
        rows = _scan()
        before = tuple(row.item for row in rows)
        keepers = {row.item.number: row.keeper for row in rows}
        report.changes = cutover_plan.plan_changes(before, the_list.now())
        plan = [_plan_entry(change) for change in report.changes]
        write_text_atomic(report.folder / "plan.json", json.dumps(plan, default=_value, indent=2, ensure_ascii=False) + "\n")
        stop.start_change()
        for change in report.changes:
            store = list_records.item_store(keepers[change.before.number])
            with store.locked():
                the_list.save_item(store, change.after)
    with report.measure("Check"):
        stop.start_check()
        after = tuple(row.item for row in _scan())
        faults = cutover_plan.faults(before, report.changes, after)
        if faults:
            raise ValueError("\n".join(f"L{fault.number} {fault.kind.name}" for fault in faults))
    with report.measure("Switch and restart"):
        list_settings.write_model(list_records.folder(staff.list_keeper_id()), list_settings.Model.NEW)
        stop.switch()
        programs.restart()
        report.facts = programs.facts()
        for machine in report.facts:
            if machine.checkout != report.revision or machine.loaded != report.revision:
                raise ValueError(f"{machine.machine} has a different revision.")
    with report.measure("Read checks"):
        _read_checks(before, report, programs)


def _recover(stop: ListStop, report: Report, programs: Programs, *, restart: bool) -> None:
    with report.measure("Restore"):
        stop.recover()
    if restart:
        with report.measure("Restart after restore"):
            programs.restart()
            report.restored = programs.facts()


def run(revision: str, report: Path, programs: Programs) -> int:
    result = Report(report.resolve(), revision, time.time())
    start = time.monotonic()
    try:
        result.folder.mkdir(parents=True, exist_ok=True)
        with list_stop(f"Cutover {result.started} {revision} {result.folder}") as stop:
            result.times["Drain"] = time.monotonic() - start
            try:
                _change(stop, result, programs)
                result.publish()
            except Exception as error:
                result.faults.append(str(error))
                try:
                    restart = stop.record.state in (StopState.SWITCHED, StopState.RESTORING)
                    _recover(stop, result, programs, restart=restart)
                except Exception as recovery_error:
                    result.faults.append(str(recovery_error))
                result.publish()
    except Exception as error:
        _ = result.times.setdefault("Drain", time.monotonic() - start)
        result.faults.append(str(error))
        print(result.text(), end="")
    if result.faults:
        print(_STATUS)
        return 1
    print(f"To restore, run {_TOOL} restore")
    print(f"To release, run {_TOOL} release")
    return 0


def _finish(action: str, operation: Callable[[ListStop, Report], None]) -> int:
    start = time.monotonic()
    try:
        with saved_stop() as stop:
            name = stop.record.name
            if name.startswith("Cutover "):
                _, started, revision, folder = name.split(" ", 3)
                report = Report(Path(folder), revision, float(started))
            else:
                report = Report(stop.record.backup.parent, name, time.time())
            previous = stop.record.state
            try:
                operation(stop, report)
            except Exception as error:
                report.faults.append(str(error))
        lines = [f"\n## {action}", f"Revision {report.revision}", f"The List state is {stop.record.state}.", *report.faults]
        if previous is StopState.RELEASED and action == "Restore":
            lines.append("The List was already released. There was no data to give back.")
        lines.extend(_show_facts(report.restored))
        lines.extend(f"- {part} | {seconds:.3f} s" for part, seconds in report.times.items())
        lines.append(f"- {action} command | {time.monotonic() - start:.3f} s")
        lines.append(f"- Total stop | {time.time() - report.started:.3f} s")
        text = "\n".join(lines) + "\n"
        print(text, end="")
        if name.startswith("Cutover "):
            with (report.folder / "report.md").open("a", encoding="utf-8") as stream:
                _ = stream.write(text)
        return int(bool(report.faults))
    except Exception as error:
        print(error)
        return 1
    finally:
        print(_STATUS)


def release() -> int:
    return _finish("Release", lambda stop, report: stop.release())


def restore(programs: Programs) -> int:
    return _finish("Restore", lambda stop, report: _recover(stop, report, programs, restart=True))


def main(arguments: Sequence[str] | None = None, *, programs: Programs | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    change = commands.add_parser("run")
    _ = change.add_argument("--revision", required=True)
    _ = change.add_argument("--report", required=True, type=Path)
    _ = commands.add_parser("release")
    _ = commands.add_parser("restore")
    args = parser.parse_args(arguments)
    command = cast(str, args.command)
    if command == "release":
        return release()
    live = LivePrograms() if programs is None else programs
    if command == "restore":
        return restore(live)
    return run(cast(str, args.revision), cast(Path, args.report), live)


if __name__ == "__main__":
    raise SystemExit(main())
