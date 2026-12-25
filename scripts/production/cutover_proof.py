"""Run the cutover proof on one fresh sealed copy."""

from __future__ import annotations

import io
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager, redirect_stderr
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from http.client import HTTPConnection
from itertools import zip_longest
from os.path import commonprefix
from pathlib import Path
from typing import cast, override
from unittest.mock import patch
from urllib.parse import urlsplit

from scripts.lib import conf, showrunner_state
from scripts.lib.process_lineage import caller_processes
from scripts.lib.process_stat import PROC_ROOT
from scripts.list_copy import box, manifest

# The browser helpers in inside.py require the checkout mount of the box.
PY = box.REAL_CODE / "scripts/lib/py"
PROOF = box.REAL_CODE / "scripts/production/cutover_proof.py"
if __name__ == "__main__":
    if not box.SEALED.is_dir():
        print("Run the proof with list_copy.py run.", file=sys.stderr)
        raise SystemExit(2)
    if Path(__file__).resolve() != PROOF:
        os.execv(PY, [str(PY), str(PROOF), *sys.argv[1:]])

from scripts.list_copy import inside
from scripts.message import session_send
from scripts.list_stop import admission, backup, list_stop
from scripts.list_stop.admission import StopRecord, StopState
from scripts.production import cutover, cutover_plan, followers, list_records, list_settings, not_before, the_list
from scripts.production.list_records import ItemState, ItemType, ListItem, QuestionItemKind

TOOL = (str(PY), str(PROOF))
# Each other reading has the name of its state.
BEFORE_STOP = "BEFORE_STOP"
# The change makes no write after this reading: at SIGKILL, or at SWITCHED in a run with no kill.
CHANGE_END = "CHANGE_END"
AFTER_STOP = "AFTER_STOP"
ENTRIES = "entries.json"
SHOWN_PATHS = 40
SHOWN_CHARACTERS = 200


def checkout_revision() -> str:
    """Read the commit that box.make_checkouts creates for the installed scripts."""
    return subprocess.run(["git", "-C", str(box.INSTALLED), "rev-parse", "--verify", "HEAD^{commit}"],
                          capture_output=True, text=True, check=True).stdout.strip()


def check(name: str, action: Callable[[], bool]) -> None:
    started = time.monotonic()
    passed = False
    try:
        passed = action()
    finally:
        print(f"{'PASS' if passed else 'FAIL'} {name} ({time.monotonic() - started:.2f} s)", flush=True)
    if not passed:
        raise RuntimeError(name)


class IndependentServer(inside.PageServer):
    """Run the server under the init process of the box, outside the stop holder's family."""

    def __init__(self) -> None:
        super().__init__()
        self.cleanup: ExitStack = ExitStack()

    @staticmethod
    def terminate(descriptor: int) -> None:
        try:
            signal.pidfd_send_signal(descriptor, signal.SIGKILL)
            _ = select.select([descriptor], [], [])
        except ProcessLookupError:
            pass
        finally:
            os.close(descriptor)

    @override
    def stop(self) -> None:
        self.cleanup.close()

    @override
    def start(self) -> None:
        # The shell exits before we check the server. Only its PID goes to stdout.
        command = ["/bin/sh", "-c", '"$@" >&2 & echo $!', "server", str(inside.PY), str(inside.SERVER)]
        with self.log.open("ab") as log:
            pid = int(subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log,
                                     start_new_session=True, check=True).stdout)
        descriptor = os.pidfd_open(pid)
        _ = self.cleanup.callback(self.terminate, descriptor)
        try:
            ancestors = {entry.pid for entry in caller_processes(PROC_ROOT, pid)} - {pid}
            holders = set(admission.holders(showrunner_state.state_root()))
            independent = 1 in ancestors and ancestors.isdisjoint(holders | {os.getpid()})
            print(f"{'PASS' if independent else 'FAIL'} server {pid}, ancestors {sorted(ancestors)}, "
                  + f"stop holders {sorted(holders)}", file=sys.stderr, flush=True)
            if not independent:
                raise RuntimeError("The server needs an independent parent.")
            deadline = time.monotonic() + conf.read(manifest.CONFIG).number("server_start_seconds")
            while True:
                try:
                    _ = self.page("/console/loaded-revision")
                    return
                except OSError:
                    if time.monotonic() >= deadline or select.select([descriptor], [], [], 0.2)[0]:
                        raise
        except Exception:
            self.stop()
            print(self.log.read_text(errors="replace")[-4000:], file=sys.stderr)
            raise

    def page(self, path: str) -> bytes:
        limit = conf.read("review_links").whole("page_request_timeout_seconds")
        connection = HTTPConnection(urlsplit(self.address).netloc, timeout=limit)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            data = response.read()
            if response.status == 503:
                raise ConnectionError(f"HTTP 503 for {path}")
            if response.status != 200 or not data:
                raise RuntimeError(f"HTTP {response.status} for {path} with {len(data)} bytes")
            return data
        except OSError as error:
            raise ConnectionError(f"Cannot read {path}. {error}") from error
        finally:
            connection.close()


@dataclass
class BoxPrograms:
    server: IndependentServer
    moved: bool = False
    notice: str = ""

    def restart(self) -> None:
        self.server.stop()
        self.server.start()

    def facts(self) -> tuple[cutover.MachineFacts, ...]:
        data = list_records.json_fields(cast(object, json.loads(self.server.page("/console/loaded-revision"))))
        checkout = "different-checkout" if self.moved else checkout_revision()
        return (cutover.MachineFacts("box", checkout, str(data["revision"]), str(data["started"])),)

    def check_pages(self) -> str:
        try:
            self.notice = cutover.check_pages(self.server.page)
        except (OSError, RuntimeError):
            print(self.server.log.read_text(errors="replace")[-4000:], file=sys.stderr)
            raise
        return self.notice


@dataclass(frozen=True)
class Reading:
    """The entries of each store at one time, and the folder that holds the bytes of each store."""
    entries: dict[str, backup.Entries]
    folder: Path

    def differences(self, other: Reading) -> list[tuple[str, str]]:
        """Give the store name and the path of each different entry."""
        return [(name, path) for name, old in self.entries.items()
                for path in sorted(old.keys() | other.entries[name].keys())
                if old.get(path) != other.entries[name].get(path)]


def save_reading(folder: Path) -> None:
    """Save the entries of the live stores and a copy of their bytes. Each process of the proof can read them."""
    folder.mkdir()
    stores = list_stop.read_settings().stores
    entries = {store.name: backup.scan(store) for store in stores}
    for store in stores:
        if entries[store.name]:
            box.copy_store(store, folder / store.name)
    _ = (folder / ENTRIES).write_text(json.dumps(entries), encoding="utf-8")


def saved_reading(folder: Path) -> Reading:
    """Read the saved entries. A missing reading raises an error."""
    return Reading(cast(dict[str, backup.Entries], json.loads((folder / ENTRIES).read_text(encoding="utf-8"))), folder)


@contextmanager
def readings_in_stop(folder: Path) -> Generator[None]:
    """Save the readings in this process while the List is stopped."""
    write = admission.write

    def read_and_write(record: StopRecord) -> None:
        if record.state is StopState.RELEASED:
            save_reading(folder / record.state.name)
        write(record)
        if record.state in (StopState.STOPPED, StopState.RESTORING):
            save_reading(folder / record.state.name)
        elif record.state is StopState.SWITCHED:
            save_reading(folder / CHANGE_END)

    with patch.object(admission, "write", read_and_write):
        yield


def first_different_line(old: Path, new: Path) -> str:
    try:
        left, right = (path.read_bytes().decode().splitlines(keepends=True) for path in (old, new))
    except (OSError, UnicodeDecodeError) as error:
        return f"  no text to compare: {type(error).__name__}"
    for number, (before, after) in enumerate(zip_longest(left, right, fillvalue=""), 1):
        if before != after:
            # A record can be one long line. Start near its first different character.
            start = max(0, len(commonprefix((before, after))) - SHOWN_CHARACTERS // 4)
            old_text, new_text = (line[start:start + SHOWN_CHARACTERS] for line in (before, after))
            return f"  line {number} from character {start + 1}\n    old: {old_text!r}\n    new: {new_text!r}"
    return "  the kept bytes are the same"


def print_differences(part: str, old: Reading, new: Reading, paths: list[tuple[str, str]]) -> None:
    """Print which of the paths changed between two readings."""
    changed = set(old.differences(new))
    shown = [place for place in paths if place in changed]
    for name, path in shown[:SHOWN_PATHS]:
        before, after = old.entries[name].get(path), new.entries[name].get(path)
        if before is None or after is None:
            print(f"{part}: {name} {path} {'added' if before is None else 'removed'}")
            continue
        fields = [field for field, different in (("kind", before["kind"] != after["kind"]),
                                                 ("mode", before["mode"] != after["mode"]),
                                                 ("content", before["content"] != after["content"])) if different]
        print(f"{part}: {name} {path} changed: {', '.join(fields)}")
        if "content" in fields and before["kind"] == after["kind"] == "file":
            print(first_different_line(old.folder / name / path, new.folder / name / path))
    if len(shown) > SHOWN_PATHS:
        print(f"{part}: {len(shown) - SHOWN_PATHS} more paths")
    _ = sys.stdout.flush()


def same_data(folder: Path, recovery_start: StopState) -> bool:
    """Check that the restore gave back the data, and that no program wrote between the change and the recovery.

    The recovery starts at RESTORING, or at RELEASED when it must restore nothing.
    A difference outside the stop is for information only.
    """
    before, stopped, change_end, start, released, after = (saved_reading(folder / name) for name in (
        BEFORE_STOP, StopState.STOPPED.name, CHANGE_END, recovery_start.name, StopState.RELEASED.name, AFTER_STOP))
    paths = stopped.differences(released)
    writes = change_end.differences(start)
    print_differences("outside the stop, before it", before, stopped, before.differences(stopped))
    print_differences("in the complete stop", stopped, released, paths)
    print_differences("while the List was stopped, before the restore", change_end, start, writes)
    print_differences("in the restore", start, released, paths)
    print_differences("outside the stop, after it", released, after, released.differences(after))
    return not paths and not writes


def die(target: StopState, report: Path, readings: Path) -> int:
    write = admission.write

    def interrupt(record: StopRecord) -> None:
        if record.state is StopState.SWITCHED and target is StopState.RESTORING:
            raise OSError("Start recovery after the model write.")
        write(record)
        if record.state is StopState.STOPPED:
            save_reading(readings / record.state.name)
        if record.state is target:
            save_reading(readings / CHANGE_END)
            os.kill(os.getpid(), signal.SIGKILL)

    with patch.object(admission, "write", interrupt):
        return cutover.run(checkout_revision(), report, BoxPrograms(IndependentServer()))


def recoveries(model: Path, programs: BoxPrograms) -> None:
    for case in ("absent", "extra keys"):
        model.unlink(missing_ok=True)
        original = b'{"model":"old","extra":{"keep":true}}\n'
        if case == "extra keys":
            _ = model.write_bytes(original)
        for state in StopState:
            if state is not StopState.RELEASED:
                recovery(state, case, programs, lambda: (
                    not model.exists() if case == "absent" else model.read_bytes() == original))


def recovery(state: StopState, case: str, programs: BoxPrograms, model_is_same: Callable[[], bool]) -> None:
    report = box.REPORT / case / state.name
    with tempfile.TemporaryDirectory(prefix="proof-readings-") as name:
        folder = Path(name)
        save_reading(folder / BEFORE_STOP)
        started = time.monotonic()
        programs.server.start()
        result = subprocess.run([*TOOL, "die", state, str(report), name], check=False)
        record = admission.read()
        killed = result.returncode == -signal.SIGKILL and record is not None and record.state is state
        label = f"{state}, model file {case}"
        print(f"{'PASS' if killed else 'FAIL'} SIGKILL in {label} ({time.monotonic() - started:.2f} s)", flush=True)
        if not killed:
            raise RuntimeError(label)
        with readings_in_stop(folder):
            check(f"restore from {label}", lambda: cutover.restore(programs) == 0 and not admission.is_stopped())
        programs.server.stop()
        save_reading(folder / AFTER_STOP)
        # Do not read list_stop.NOTHING_CHANGED here. The proof must find a wrong state in it.
        start = StopState.RELEASED if state in (StopState.STOPPED, StopState.BACKED_UP) else StopState.RESTORING
        check(f"data after {label}", lambda: same_data(folder, start) and model_is_same())


def moved(programs: BoxPrograms) -> bool:
    programs.moved = True
    try:
        with tempfile.TemporaryDirectory(prefix="proof-readings-") as name:
            folder = Path(name)
            save_reading(folder / BEFORE_STOP)
            with readings_in_stop(folder):
                status = cutover.run(checkout_revision(), box.REPORT / "moved", programs)
            programs.server.stop()
            save_reading(folder / AFTER_STOP)
            same = same_data(folder, StopState.RESTORING)
        report = (box.REPORT / "moved/report.md").read_text()
        faults = report.partition("## Faults\n")[2].partition("\n## ")[0].strip()
        return (status == 1 and faults == "- box has a different revision." and "different-checkout" in report
                and not admission.is_stopped() and same)
    finally:
        programs.moved = False


def run_and_release() -> int:
    write = admission.write

    def start_reader(record: StopRecord) -> None:
        write(record)
        if record.state is StopState.STOPPED:
            print("Start the reader", flush=True)
            if input() != "waiting":
                raise RuntimeError("The reader did not wait.")

    programs = BoxPrograms(IndependentServer())
    with programs.server:
        with patch.object(admission, "write", start_reader):
            check("full run", lambda: cutover.run(checkout_revision(), box.REPORT / "full", programs) == 0
                  and admission.is_stopped())
        check("the List page has all records and rows",
              lambda: "List record" not in programs.notice and "List rows" not in programs.notice)
        check("release", lambda: cutover.release() == 0 and not admission.is_stopped())
    return 0


def waiting_reader(unit: inside.ScriptedRole, item: ListItem) -> bool:
    # Admission lets descendants of a lock holder continue. Start the commands as siblings.
    with subprocess.Popen([*TOOL, "full"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as tool:
        assert tool.stdout is not None and tool.stdin is not None
        if cast(str, tool.stdout.readline()).strip() != "Start the reader":
            return False
        command = [str(inside.PY), str(inside.LIST_TOOL), "queue", "--owner", unit.row.id, "--json"]
        with subprocess.Popen(command, env={**os.environ, "CLAUDE_CODE_SESSION_ID": unit.row.current_session},
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as reader:
            assert reader.stderr is not None
            waiting = "The List is stopped" in reader.stderr.readline()
            output, _ = tool.communicate("waiting\n" if waiting else "failed\n")
            print(output, end="")
            if tool.returncode:
                reader.kill()
                return False
            answer, errors = reader.communicate()
            if reader.returncode:
                raise RuntimeError(errors)
            rows = cast(dict[str, list[dict[str, object]]], json.loads(answer))["items"]
            return waiting and any(row["id"] == item.id and "action" in row and "reasons" in row for row in rows)


def records() -> dict[int, ListItem]:
    return {row.item.number: row.item for row in list_records.scan_list_records(require_root=True)}


def notices(producer: inside.ScriptedRole, unit: inside.ScriptedRole) -> None:
    keeper = producer.row.id
    store = list_records.item_store(keeper)
    since = list_settings.read_since(store.folder())
    assert isinstance(since, datetime)
    end = since - timedelta(minutes=1)
    with patch.object(the_list, "now", return_value=end - timedelta(minutes=1)):
        leader = the_list.add(keeper, "Prepare the proof", owner=unit.row.id, source="nate",
                              changes={"item_type": ItemType.BUG})
        link = list_records.ItemDependency(leader.number, list_records.AFTER_CONDITION)
        follower = the_list.add(keeper, "Read the proof", owner=unit.row.id, source="nate",
                                changes={"item_type": ItemType.BUG, "state": ItemState.QUEUED, "blocked_by": (link,)})
    leader = replace(leader, state=ItemState.CLOSED, closed=end, closing_words="The proof is ready.")
    with store.locked():
        the_list.save_item(store, leader)

    def old_wait() -> bool:
        errors = io.StringIO()
        with redirect_stderr(errors):
            the_list._start_follower(keeper, follower.number, since, new=True)  # pyright: ignore[reportPrivateUsage]
        if errors.getvalue():
            raise RuntimeError(errors.getvalue())
        return (followers.wait_end(follower, [list_records.load(keeper, leader.id)]) == end and not inside.outbox()
                and list_records.load(keeper, follower.id) == follower)

    def due_notice() -> bool:
        # fire_scheduled also sends the notices of the other items in the copy.
        copy_record = the_list._copy_records()  # pyright: ignore[reportPrivateUsage]
        with store.locked():
            the_list.save_item(store, replace(follower, not_before=since))
        for _ in range(2):
            _ = the_list._fire_scheduled_item(  # pyright: ignore[reportPrivateUsage]
                store, follower.id, the_list.now(), timedelta(minutes=2), copy_record)
        lines = inside.outbox()
        return (len(lines) == 1 and lines[0]["program"] == "send"
                and f"not-before:{follower.number}:{since.isoformat()}" in lines[0]["arguments"]
                and not_before.pending(list_records.load(keeper, follower.id)) is list_records.NoTimestamp.UNSET)

    check("an old wait sends nothing", old_wait)
    check("a due time sends one message", due_notice)


def proof() -> None:
    producer, unit = inside.proof_roles()
    keeper = producer.row.id
    store = list_records.item_store(keeper)
    admission.prepare()
    programs = BoxPrograms(IndependentServer())
    try:
        recoveries(store.folder() / list_settings.MODEL_FILE, programs)
        check("a different checkout restores the data", lambda: moved(programs))
    finally:
        programs.server.stop()
    question = the_list.add(keeper, "Which page should I read?", owner=unit.row.id, source="nate",
                            changes={"state": ItemState.NEW, "item_type": ItemType.QUESTION})
    with store.locked():
        the_list.save_item(store, replace(question, keyless_question_kind=QuestionItemKind.TO_NATE))
    _ = the_list.add(keeper, "Which chart should I read?", owner=unit.row.id, source="nate",
                     changes={"state": ItemState.WORKING, "item_type": ItemType.QUESTION})
    queued = the_list.add(keeper, "Check the page", owner=unit.row.id, source="nate",
                          changes={"state": ItemState.QUEUED, "item_type": ItemType.BUG})
    before = records()
    check("the waiting command uses the new model", lambda: waiting_reader(unit, queued))
    after = records()
    check("the model is on", lambda: list_settings.read_model(store.folder()) is list_settings.Model.NEW)
    check("Working Questions stay the same", lambda: all(after.get(n) == item for n, item in before.items()
          if item.state is ItemState.WORKING and list_records.is_question_type(item)))
    check("the New Question to nate is Working", lambda: before[question.number].state is ItemState.NEW
          and after[question.number].state is ItemState.WORKING)
    check("the second plan has no changes", lambda: not cutover_plan.plan_changes(after.values(), the_list.now()))
    check("the outbox is empty", lambda: not inside.outbox())
    notices(producer, unit)


def main() -> int:
    if sys.argv[1:2] == ["die"]:
        return die(StopState(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4]))
    if sys.argv[1:2] == ["full"]:
        return run_and_release()
    proof()
    return 0


if __name__ == "__main__":
    # Only the installed path has the outbox sender.
    with patch.object(session_send, "SEND_SCRIPT", box.INSTALLED / "scripts/message/send.py"):
        raise SystemExit(main())
