"""Compare the Python and Rust ticket writers on one private database.

A second pair can follow. Its one pass must match the first pass of the first pair.
Exit codes: 0 is equal, 3 is wait and try again, 9 is a different result of the second pair.
"""
from __future__ import annotations

import argparse
from collections.abc import Generator, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
import fcntl
import gzip
import hashlib
from itertools import zip_longest
import json
from mmap import mmap
import os
from pathlib import Path
import pwd
import re
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import cast
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1].parent
CAPTURES = Path("/build/cargo-liner/style/captures")
MEMORY = 16 << 30
DISK = 30_000_000_000
# The build disk must have this much free space before a copy starts. bob accepted 250 GiB for one run, Dec 25.
FREE = 250 << 30
SECONDS = 1200
BINARY = "cargo-style"
LIBRARY = "libcargo_style_ticket.so"
DATABASE = Path("state/cargo-liner/ledger.sqlite")
REPOS = ("cargo-liner", "nate_style", "hanadocs")
# Publication checks refuse a mount below a managed root, and cargo-style refuses a build folder below /tmp.
INSIDE = Path("/var/trial")
PUBLICATION = Path(".local/state/build-publication")
# This folder holds the home, programs and fixture checkout of the new pair.
NEW = Path("new")
DIFFERENCES = Path("differences.txt")
SKIPPED = Path("skipped.txt")
DIFFERENT = 9
TOOL = "ticket-live-trial"


@dataclass(frozen=True)
class Pair:
    python: str
    rust: str
    folder: Path
    binary: str
    library: str
    new: Pair | None = None

    def key(self) -> str:
        new = self.new.key() if self.new else ""
        return hashlib.sha256((self.python + self.binary + self.library + new).encode()).hexdigest()

    def arguments(self) -> list[str]:
        new = ["--new-pair", *self.new.arguments()] if self.new else []
        return [self.python, self.rust, str(self.folder), self.binary, self.library, *new]


def worker_command(pair: Pair) -> list[str]:
    return [sys.executable, "-m", "scripts.style.ticket_live_trial", "--live", "--admitted", *pair.arguments()]


def admit(pair: Pair) -> int:
    from scripts.build_queue import admission_records, admission_wire
    from scripts.build_queue.admission_client import AdmissionHoldCheck
    from scripts.build_queue.queue_place import QueuePlaceRefused, queue_place
    from scripts.production import gate

    sizing = admission_records.HistoryPeakSizing(MEMORY, admission_records.FirstProgramPeak(MEMORY), 0.0)
    hold = gate.BuildHoldWait()
    hold.wait_until_free()
    try:
        with queue_place("ticket-live-trial", ROOT, sizing=sizing,
                         before_check=AdmissionHoldCheck(hold.wait_until_free, hold.admits),
                         trace_sampling=admission_wire.ProcessTreeTraceSampling()) as place:
            hold.wait_until_free()
            # The queue place stops the worker. A "with" block of Popen would first wait for its end.
            return place.popen(worker_command(pair), cwd=ROOT, env=os.environ).wait()
    except QueuePlaceRefused as error:
        raise RuntimeError(f"Queue refused the trial. No copy started. {error}") from error


def pressure_ok(text: str) -> bool:
    values: dict[str, float] = {}
    for line in text.splitlines():
        match = re.fullmatch(r"(full|some) avg10=\S+ avg60=(\d+(?:\.\d+)?) .*", line)
        if match is None or match[1] in values:
            return False
        values[match[1]] = float(match[2])
    print("builds.slice avg60", values, flush=True)
    return values.get("full", 10) < 10 and values.get("some", 25) < 25


@contextmanager
def single_run(lock_path: Path, result: Path) -> Generator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BlockingIOError(f"Another live trial holds {lock_path}. No copy started") from error
        if result.exists():
            raise FileExistsError(f"Trial already finished. See {result}")
        yield


def traffic(path: Path, devices: set[str]) -> tuple[int, int]:
    from scripts.buildlog.cgroup_capture import parse_io

    text = path.read_text()
    if not text.strip():
        return 0, 0
    report = parse_io(text)
    if report["state"] != "measured":
        raise ValueError("Cannot measure scope traffic")
    selected = [row for row in report["devices"] if row["device"] in devices]
    read = written = 0
    for row in selected:
        if "rbytes" not in row or "wbytes" not in row:
            raise ValueError("Incomplete counters")
        read += row["rbytes"]
        written += row["wbytes"]
    return read, written


def budget(deadline: float, counts: tuple[int, int]) -> None:
    if time.monotonic() >= deadline:
        raise TimeoutError("Trial reached the time limit")
    if sum(counts) >= DISK:
        raise RuntimeError("Trial reached the disk limit")


def hold(source: Path, seconds: float) -> None:
    # This process owns the SQLite lock. No other descriptor can release it.
    start = time.monotonic()
    if seconds <= 0:
        raise ValueError("Expected a positive lock time")
    _ = signal.setitimer(signal.ITIMER_REAL, seconds)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        _ = db.execute("BEGIN")
        revision, = cast(tuple[int], db.execute("SELECT revision FROM ledger_revision").fetchone())
        if db.execute("pragma journal_mode").fetchone()[0] not in ("delete", "persist", "truncate"):
            raise ValueError("Expected a rollback journal")
        print(revision, start + seconds, flush=True)
        if os.read(0, 1) != b"1":
            raise RuntimeError("Copy stopped")
        db.rollback()
    _ = signal.setitimer(signal.ITIMER_REAL, 0)
    print("Longest source lock seconds", time.monotonic() - start, file=sys.stderr, flush=True)


@contextmanager
def locked(source: Path, seconds: float = 10) -> Generator[tuple[int, float]]:
    command = [sys.executable, "-I", __file__, "_hold", str(source.resolve()), str(seconds)]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as guard:
        assert guard.stdout is not None
        line = cast(bytes, guard.stdout.readline())
        if not line:
            raise RuntimeError("Cannot read the source revision")
        revision, deadline = line.split()
        yield int(revision), float(deadline)
        _ = guard.communicate(b"1")
        if guard.returncode:
            raise TimeoutError("Source read exceeded the lock limit")


def snapshot(source: Path, destination: Path) -> None:
    size = source.stat().st_size
    available = next(int(line.split()[1]) * 1024 for line in Path("/proc/meminfo").read_text().splitlines()
                     if line.startswith("MemAvailable:"))
    if not size or available < size + 8_000_000_000:
        raise ValueError("Empty source or insufficient memory")
    block = 1 << 20
    blocks = (size + block - 1) // block
    with (os.fdopen(os.open(source, os.O_RDONLY | os.O_DIRECT), "rb", buffering=0) as src,
          mmap(-1, blocks * block) as buf, ThreadPoolExecutor(24) as pool):
        deadline = float("inf")

        def read(index: int) -> None:
            if time.monotonic() >= deadline:
                raise TimeoutError("Source read exceeded the lock limit")
            offset = index * block
            with memoryview(buf)[offset:offset + block] as target:
                if os.preadv(src.fileno(), [target], offset) != min(block, size - offset):
                    raise OSError("Short source read")

        count = min(480, blocks)
        sample = [i * blocks // count for i in range(count)]
        start = time.monotonic()
        _ = list(pool.map(read, sample))
        predicted = (time.monotonic() - start) * size / min(count * block, size)
        print("Predicted seconds", predicted, flush=True)
        if predicted > 7 or buf[18:20] != bytes((1, 1)):
            raise ValueError("Source too slow or wrong journal format")
        with locked(source) as (revision, deadline):
            info = os.fstat(src.fileno())
            if not os.path.samestat(info, source.stat()) or info.st_size != size:
                raise ValueError("Source changed during preflight")
            _ = list(pool.map(read, range(blocks)))
        with destination.open("xb", buffering=0) as dst, memoryview(buf)[:size] as data:
            for pos in range(0, size, block * 64):
                with data[pos:pos + block * 64] as chunk:
                    if dst.write(chunk) != len(chunk):
                        raise OSError("Short write")
    with closing(sqlite3.connect(destination)) as db:
        wal(db)
        if db.execute("select revision from ledger_revision").fetchone() != (revision,):
            raise ValueError("Copy revision differs")


def wal(db: sqlite3.Connection) -> None:
    assert db.execute("pragma journal_mode=wal").fetchone() == ("wal",)
    assert db.execute("pragma wal_checkpoint(truncate)").fetchone() == (0, 0, 0)


def box(folder: Path, *, source: bool = False, objects: bool = False, new: bool = False) -> list[str]:
    home = Path.home()
    tree = folder / NEW if new else folder
    args = ["bwrap", "--die-with-parent", "--unshare-all", "--unshare-net", "--ro-bind", "/", "/"]
    for path in ("/home", "/session", "/build", "/tmp", "/var", "/run/user", "/run/dbus"):
        args.extend(["--tmpfs", path])
    args.extend(["--dev", "/dev", "--proc", "/proc", "--bind", str(folder), str(INSIDE),
                 "--ro-bind", str(tree / "home"), str(home),
                 "--bind", str(folder / "publication"), str(home / PUBLICATION), "--chdir", str(INSIDE),
                 "--ro-bind", str(Path(__file__).resolve()), "/tmp/trial.py", "--clearenv"])
    if new:
        # The new pair uses the same paths as the first pair. Its answers and rows then contain the same paths.
        for name in ("bin", "checkout"):
            if (tree / name).is_dir():
                args.extend(["--ro-bind", str(tree / name), str(INSIDE / name)])
    if source:
        args.extend(["--ro-bind", str(home / ".local/state/style/cargo-liner"), "/tmp/source"])
    if objects:
        for repo in REPOS:
            args.extend(["--ro-bind", str(home / "rust" / repo / ".git/objects"), str(INSIDE / f"{repo}.git/objects")])
    env = dict(HOME=str(home), TMPDIR=str(INSIDE), LANG="C.UTF-8", PYTHONDONTWRITEBYTECODE="1",
               PATH=f"{INSIDE}/bin:/etc/profiles/per-user/{home.name}/bin:/run/current-system/sw/bin",
               STYLE_READER_BINARY=str(INSIDE / "bin" / BINARY), STYLE_LEDGER_STATE_DIR=str(INSIDE / "state"),
               STAFF_FILE=str(INSIDE / "staff.json"), XDG_CACHE_HOME=str(INSIDE / "cache"),
               CLAUDE_PYTHON=shutil.which("python3") or "python3")
    for key, value in env.items():
        args.extend(["--setenv", key, value])
    return args


def isolation() -> None:
    home = Path.home()
    for path in (home / ".local/state", home / ".claude"):
        if not path.is_dir() or os.access(path, os.W_OK):
            raise PermissionError(path)
    for path in (home / "rust", home / "worktrees", home / "rust/cargo-liner/.git/cargo-berth"):
        if path.exists():
            raise PermissionError(path)
    if [line.split(":")[0].strip() for line in Path("/proc/net/dev").read_text().splitlines()[2:]] != ["lo"]:
        raise PermissionError("Network isolation failed")
    print("Private home, repositories, board and network verified")


def prepare_pair(tree: Path, pair: Pair, live: bool) -> None:
    from scripts.production.gate import export_tree

    for name in (f"home/{PUBLICATION}", "home/.claude", "bin"):
        (tree / name).mkdir(parents=True)
    checkout = tree / "home/.claude" if live else tree / "checkout"
    checkout.mkdir(exist_ok=True)
    export_tree(ROOT, pair.python, checkout)
    for name, digest in ((BINARY, pair.binary), (LIBRARY, pair.library)):
        target = shutil.copy(pair.folder / name, tree / "bin")
        with Path(target).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"Wrong SHA-256 for {name}")
    if live:
        # The pinned checkout can lack the trial fixture.
        support = ROOT / "scripts/production/ticket_trial_test_support.py"
        _ = shutil.copy(support, checkout / "scripts/production")
        _ = shutil.copy(Path.home() / ".cargo/bin/cargo-berth", tree / "bin")


def prepare(folder: Path, pair: Pair, live: bool) -> None:
    prepare_pair(folder, pair, live)
    if pair.new:
        prepare_pair(folder / NEW, pair.new, live)
    for name in ("publication", "state/cargo-liner", "board"):
        (folder / name).mkdir(parents=True)
    if live:
        from scripts.production import staff

        real = Path.home()
        _ = (folder / "staff.original").write_text(staff.local_snapshot().encode())
        for file in (real / "rust/cargo-liner/.git/cargo-berth").iterdir():
            if file.is_file() and not file.is_symlink() and not file.name.endswith(".tmp"):
                _ = shutil.copy2(file, folder / "board")
        _ = shutil.copy(real / "rust/cargo-liner/docs/cargo-port/cargo-liner-production-live.md", folder / "doc")
        for repo in REPOS:
            src = real / "rust" / repo / ".git"
            dest = folder / f"{repo}.git"
            (dest / "objects").mkdir(parents=True)
            _ = shutil.copytree(src / "refs", dest / "refs")
            for name in ("HEAD", "packed-refs"):
                if (src / name).is_file():
                    _ = shutil.copy(src / name, dest)


def write_fixture(writer: str, following: str, repo: Path) -> list[str]:
    from scripts.style import style_ledger as ledger

    os.environ["STYLE_TEST_TICKET_SOURCE"] = writer
    with closing(ledger.Ledger(repo, DATABASE.resolve())) as first:
        active = first._ticket_writer is not None  # pyright: ignore[reportPrivateUsage]
        assert active == (writer == "rust"), (writer, active)
        first.ticket_assign("2125", "main")
    os.environ["STYLE_TEST_TICKET_SOURCE"] = following
    with closing(ledger.Ledger(repo, DATABASE.resolve())) as second:
        active = second._ticket_writer is not None  # pyright: ignore[reportPrivateUsage]
        assert active == (following == "rust"), (following, active)
        base = second.ticket_base("2125")
        second.record_berth_claim("2125", "01900000-0000-7000-8000-000000000001", repo)
        assigned = second.ticket_get("2125")
        assert assigned["state"] == "assigned", assigned
    tree = repo.parent / "sample-style-names"
    plan = tree / "docs/style-production/units/names-unit.md"
    header = plan.read_text()
    try:
        return ["assigned", base, *selection("names", tree, plan, "crates/alpha/src/lib.rs")]
    finally:
        _ = plan.write_text(header)


def stamp() -> str:
    """Give all passes of both pairs one time."""
    path = Path("stamp")
    if not path.exists():
        _ = path.write_text(time.strftime("%Y-%m-%dT%H:%M:%S.000000+00:00", time.gmtime()))
    return path.read_text()


@contextmanager
def fixture(new: bool = False) -> Generator[Path]:
    from scripts.lib.git_test_support import fixture_git_environment
    from scripts.style import style_plan_test_support as support
    from scripts.style.ledger_test_support import ticket_owner_id

    Case = support.StylePlanFixture
    make_folder = tempfile.mkdtemp

    def folder(suffix: str | None = None, prefix: str | None = None, dir: str | None = None) -> str:
        if prefix != "style-plan-fixture-":
            return make_folder(suffix, prefix, dir)
        path = Path("style-plan-fixture").resolve()
        path.mkdir(mode=0o700)
        return str(path)

    def environment(directory: Path) -> dict[str, str]:
        return {**fixture_git_environment(directory), "GIT_AUTHOR_DATE": stamp(), "GIT_COMMITTER_DATE": stamp()}

    # Each pair makes this fixture. One folder name and one time give the same paths and commit IDs.
    # The configuration check accepts this folder only below the temporary folder.
    # Keep the temporary folder in the sandbox.
    with (patch.object(tempfile, "mkdtemp", folder), patch.object(support, "fixture_git_environment", environment),
          patch.object(support, "fast_fixture_storage", nullcontext)):
        Case.setUpClass()
    case = Case("runTest")
    try:
        case.setUp()
        # Rust requires an existing capture root outside the temporary directory.
        (case.root / "build").mkdir(exist_ok=True)
        temporary = case.root / "temporary"
        temporary.mkdir(exist_ok=True)
        os.environ["TMPDIR"] = str(temporary)
        rule = case.rule("claims")
        if not new:
            case.sync()
            with closing(case.ledger()) as seed:
                for ticket, path in zip(TICKETS, (case.sources[0], case.sources[1], case.sources[0]), strict=True):
                    seed.ticket_add(ticket, ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])
            with closing(sqlite3.connect(seed.database)) as src, closing(sqlite3.connect(DATABASE)) as dst:
                src.backup(dst)
                wal(dst)
            (DATABASE.parent.parent / case.repo.name).symlink_to(DATABASE.parent.resolve())
        # Use the same pinned database for the planner and the direct writer calls.
        os.environ["STYLE_LEDGER_STATE_DIR"] = str(DATABASE.resolve().parent.parent)
        yield case.repo
    finally:
        case.tearDown()
        _ = case.doCleanups()
        Case.tearDownClass()
        Case.doClassCleanups()


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


UNIT = "cargo-liner-style"
TREE = Path("worktrees/cargo-liner") / UNIT / "worktree"
INTEGRATION = Path("worktrees/cargo-liner/cargo-liner-merges/integration")
REPO = Path("rust/cargo-liner")
PLAN = TREE / "plan.md"
TICKETS: tuple[str, ...] = ("2125", "2126", "2127")


def setup_claims() -> None:
    from scripts.direct import phase_reservation as reservation
    from scripts.production.ticket_trial_test_support import setup_repositories

    setup_repositories(REPOS, REPO, TREE, UNIT, INTEGRATION)
    _ = (TREE / ".unit.toml").write_text('plan = "plan.md"\nresponsibilities = []\n')
    _ = PLAN.write_text("# Standing style\n> **Standing:** style_plan.py\n\n## Delegation Context\n\n"
                        + "- **Project:** cargo-liner\n- **Test:** verify.sh test [<package>]\n\n## Phases\n")
    _ = shutil.copytree("board", REPO / ".git/cargo-berth")
    _ = git(REPO, "switch", "--detach", "origin/main")
    _ = git(REPO, "branch", "-f", "main", "9e0ea8de0ef54a97e3889d2afb344c7410baa536")
    run = Path.cwd() / "run"
    with closing(sqlite3.connect(DATABASE)) as db, db:
        _ = db.execute("update tickets set state='checkpointed' where id='2126'")
        _ = db.execute("update tickets set state='assigned',checkpoint='' where id='2127'")
        for ticket in TICKETS:
            rid, checkpoint = cast(tuple[str, str], db.execute(
                "select reservation,checkpoint from ticket_berth_claims join tickets on ticket=id where id=?",
                (ticket,)).fetchone())
            if ticket == "2127":
                checkpoint = git(REPO, "rev-parse", UNIT)
            else:
                status = subprocess.run(["git", "-C", REPO, "merge-base", "--is-ancestor", checkpoint, "main"]).returncode
                assert status == int(ticket == "2126")
            phase = "t" + ticket
            folder = reservation.phase_directory(run, phase)
            folder.mkdir(parents=True)
            pending = dict(reservation_id=rid, coordination_run_id=rid, phase=phase, phase_start_head=checkpoint,
                           checkpoint_commit=checkpoint, held_for_ticket=ticket, worktree=str(TREE.resolve()))
            state = {"kind": reservation.PENDING, "phase": phase, reservation.PENDING_FIELD: pending}
            _ = (folder / reservation.STATE_FILE).write_text(json.dumps(state))
            _ = db.execute("update tickets set reservation_session_dir=?,reservation_phase=? where id=?",
                           (str(run), phase, ticket))
            _ = db.execute("update ticket_berth_claims set released=0,worktree=? where ticket=?", (str(TREE.resolve()), ticket))
            _ = db.execute("update ticket_berth_claim_work set directory=? where reservation=?", (str(folder), rid))
        _ = db.execute("update ledger_revision set revision=12345678")


def release(writer: str, following: str) -> list[str]:
    from scripts.style import style_ledger as ledger

    calls: list[tuple[str, str]] = []
    records: list[str] = []

    def observe(event: str, args: tuple[object, ...]) -> None:
        if event == "subprocess.Popen":
            name = Path(str(args[0])).name
            argv = cast(Sequence[str], args[1])
            if name == "cargo-berth" or "release-held" in argv:
                calls.append((name, argv[1]))

    sys.addaudithook(observe)
    os.environ["STYLE_TEST_TICKET_SOURCE"] = writer
    with ledger.open_ledger(TREE.resolve()) as first:
        active = first._ticket_writer is not None  # pyright: ignore[reportPrivateUsage]
        assert active == (writer == "rust"), (writer, active)
        for ticket, expected in (("2127", "assigned"), ("2126", "checkpointed")):
            try:
                unexpected = first.release_held_reservation(ticket)
            except ledger.LedgerError as error:
                assert expected in str(error), (ticket, error)
                records.append(str(error))
            else:
                raise AssertionError(f"Released {expected} ticket {ticket}: {unexpected!r}")
        held = first.release_held_reservation("2125")
        assert held and not held.still_held, held
        records.append(repr(held))
    os.environ["STYLE_TEST_TICKET_SOURCE"] = following
    with ledger.open_ledger(TREE.resolve()) as second:
        active = second._ticket_writer is not None  # pyright: ignore[reportPrivateUsage]
        assert active == (following == "rust"), (following, active)
        for ticket in TICKETS:
            releases = second.release_merged_reservations(ticket)
            assert len(releases) == int(ticket == "2125"), (ticket, releases)
            assert all(not item.still_held for item in releases), (ticket, releases)
            records.append(repr(releases))
    assert calls.count(("cargo-berth", "release")) == 1 and sum(name == "py" for name, _ in calls) == 1, calls
    records.append(repr(calls))
    return records


def selection(unit: str, tree: Path, phase_file: Path, overlap: str) -> list[str]:
    from scripts.production.proposal_issue import staff_reference
    from scripts.style import style_plan as plan

    owner = str(staff_reference(unit, "unit").id)
    branch = git(tree, "symbolic-ref", "HEAD")
    with closing(sqlite3.connect(DATABASE)) as db, db:
        tip, style = cast(tuple[str, str], db.execute("select tip,style_branch from sync where id=1").fetchone())
        if unit == UNIT:
            claims = db.execute("select ticket,released from ticket_berth_claims where ticket in ('2125','2126','2127') "
                                + "order by ticket").fetchall()
            assert claims == [("2125", 1), ("2126", 0), ("2127", 0)], claims
            filed = cast(tuple[int] | None, db.execute("select 1 from held_findings where state='filed'").fetchone())
            assert filed, "The trial copy contains no filed finding"
            assert style == "refs/heads/cargo-liner-merges-integration", style
            _ = git(REPO, "branch", "-f", "main", tip)
            _ = git(REPO, "switch", "main")
            _ = git(INTEGRATION, "switch", "-C", style.removeprefix("refs/heads/"), tip)
            _ = git(tree, "switch", "-C", unit, tip)
        # Withdrawal precedes the pipeline check. Do not reuse old rule pins or finding links.
        _ = db.execute("update tickets set state='dropped' where unit=? and state in ('queued','assigned','checkpointed') "
                       + "and id not in ('2126','2127')", (owner,))
        _ = db.execute("update held_findings set build_ticket='' where build_ticket in ('2126','2127') and state='filed'")
        _ = db.execute("delete from ticket_predecessors where ticket in ('2126','2127') or predecessor in ('2126','2127')")
        _ = db.execute("insert into ticket_predecessors values ('2127','2126')")
        # Both tickets start at the same tree. Only the shared source path matters.
        saved = json.dumps(dict(base=tip, paths=[[overlap, "source"]], moves=[], names=[], attributes=False, roots=[]))
        for ticket, state, checkpoint in (("2126", "checkpointed", tip), ("2127", "assigned", "")):
            _ = db.execute("update tickets set unit=?,state=?,branch=?,base=?,checkpoint=?,files=?,rule_blobs='{}',"
                           + "finding_ids='[]' where id=?", (owner, state, branch, tip, checkpoint, json.dumps([overlap]), ticket))
            _ = db.execute("insert into ticket_reservations values (?,?) on conflict(ticket) do update set plan=excluded.plan",
                           (ticket, saved))
    if unit != UNIT and os.environ["STYLE_TEST_TICKET_SOURCE"] == "python":
        # A saved branch that the private clone lacks stops the check before it compares paths.
        with closing(sqlite3.connect(DATABASE)) as db, db:
            _ = db.execute("update tickets set branch='refs/heads/missing' where id='2127'")
        refused = plan.next_phase(unit, phase_file.resolve(), tree.resolve())
        assert isinstance(refused, plan.WaitingForMerge) and "refs/heads/missing" in refused.reason, refused
        print("Missing branch", refused, flush=True)
        with closing(sqlite3.connect(DATABASE)) as db, db:
            _ = db.execute("update tickets set branch=? where id='2127'", (branch,))
    waiting = plan.next_phase(unit, phase_file.resolve(), tree.resolve())
    assert isinstance(waiting, plan.WaitingForMerge) and "overlap:" in waiting.reason and overlap in waiting.reason, waiting
    with closing(sqlite3.connect(DATABASE)) as db, db:
        for ticket, state in (("2126", "merged"), ("2127", "dropped")):
            _ = db.execute("update tickets set state=?,reservation_session_dir='',reservation_phase='' where id=?", (state, ticket))
        _ = db.execute("update ticket_berth_claims set released=1 where ticket in ('2125','2126','2127')")
        _ = db.execute("delete from ticket_predecessors where ticket='2127'")
        before = {key for key, in cast(list[tuple[str]], db.execute("select id from tickets").fetchall())}
        opened = db.execute("select id,state from tickets where unit=? and state in ('queued','assigned','checkpointed')",
                            (owner,)).fetchall()
        assert not opened, opened
    if unit == UNIT:
        # Supply fresh work in the private catalog even if the copied ledger covers every existing rule.
        rule = Path("rust/nate_style/rust/ticket-trial.md")
        with rule.open("x") as stream:
            _ = stream.write("---\ntier: C\nfamily: names\ninput_scope: file\n---\n# Read the source.\n")
    records = [repr(waiting)]
    selected = ""
    for expected in (plan.PhaseWritten, plan.Resumed):
        result = plan.next_phase(unit, phase_file.resolve(), tree.resolve())
        assert isinstance(result, expected), (expected.__name__, result)
        if not selected:
            selected = result.ticket_id
            assert selected not in before, result
        text = phase_file.read_text()
        assert result.ticket_id == selected and selected in text and "### Phase " in text, (result, selected, text)
        with closing(sqlite3.connect(DATABASE)) as db:
            fields = cast(tuple[str, str, str] | None, db.execute(
                "select rules,files,plan from tickets join ticket_reservations on ticket=id where id=? and state='assigned' and unit=?",
                (selected, owner)).fetchone())
            assert fields and all(json.loads(field) for field in fields), (result, fields)
            records.extend([repr(result), *fields, text])
    return records


def rows(db: sqlite3.Connection) -> Generator[str]:
    tables = [name for name, in cast(list[tuple[str]], db.execute(
        "select name from sqlite_master where type='table' order by name").fetchall())
        if name.startswith(("ticket", "held_finding")) or name == "pending_ticket_drops"]
    assert {"tickets", "ticket_berth_claims", "ticket_reservations", "held_findings"} <= set(tables)
    for table in tables:
        assert re.fullmatch("[a-z_0-9]+", table)
        keys = cast(list[tuple[str]], db.execute("select name from pragma_table_info(?) where pk>0 order by pk",
                                                 (table,)).fetchall())
        order = ",".join('"' + key.replace('"', '""') + '"' for key, in keys) or "rowid"
        yield table
        cursor = db.execute(f'select * from "{table}" order by {order}')
        for row in cast(Iterable[tuple[object, ...]], cursor):
            yield table + " " + repr(row)


def compare(expected: Path, actual: Path) -> None:
    with gzip.open(expected, "rt") as left, gzip.open(actual, "rt") as right:
        for number, (a, b) in enumerate(zip_longest(left, right, fillvalue=""), 1):
            if a != b:
                offset = next(i for i, (x, y) in enumerate(zip_longest(a, b)) if x != y)
                raise ValueError(f"Not equal. First difference at record {number}, column {offset + 1}. "
                                 + f"{a[offset:offset+80]!r} versus {b[offset:offset+80]!r}")


def differences(expected: Path, actual: Path) -> int:
    """Write each different line to a file, print the first lines, and return the count."""
    with (subprocess.Popen(["gzip", "-dc", expected], stdout=subprocess.PIPE) as left,
          subprocess.Popen(["gzip", "-dc", actual], stdout=subprocess.PIPE) as right, DIFFERENCES.open("xb") as report):
        assert left.stdout and right.stdout
        inputs = (left.stdout.fileno(), right.stdout.fileno())
        # The fixture replaces subprocess.run. subprocess.call stays the real function.
        code = subprocess.call(["diff", "--text", "--speed-large-files", *(f"/dev/fd/{item}" for item in inputs)],
                               pass_fds=inputs, stdout=report)
    if code not in (0, 1) or left.returncode or right.returncode:
        raise RuntimeError(f"Cannot compare the answers: {code}, {left.returncode}, {right.returncode}")
    count = 0
    shown: list[str] = []
    first: list[str] = []
    second: list[str] = []

    def show() -> None:
        for a, b in zip_longest(first, second, fillvalue=""):
            # A long row can differ after its first 400 characters. Show the row start and the different part.
            offset = len(os.path.commonprefix((a, b))) - 60
            for side, line in (("<", a), (">", b)):
                if line:
                    text = line if offset <= 80 else f"{line[:80]} [column {offset + 1}] {line[offset:]}"
                    shown.append(f"{side} {text}"[:400])
        first.clear()
        second.clear()

    with DIFFERENCES.open(newline="\n") as lines:
        for line in lines:
            side = {"<": first, ">": second}.get(line[0])
            if side is not None:
                count += 1
                if len(side) < 40:
                    side.append(line[2:].rstrip("\n"))
            elif line[0] != "-" and len(shown) < 40:
                show()
    show()
    if count:
        print(f"Different lines {count}. '<' is the first pass. '>' is the new pair.", *shown[:40], sep="\n", flush=True)
    return count


def pin_wal() -> None:
    with closing(sqlite3.connect(DATABASE)) as db:
        assert db.execute("pragma journal_mode").fetchone() == ("wal",)
        _ = db.execute("begin")
        print(revision(db), flush=True)
        signal.pause()


def revision(db: sqlite3.Connection) -> int:
    return cast(tuple[int], db.execute("select revision from ledger_revision").fetchone())[0]


def baseline() -> tuple[int, int, int, list[tuple[str, str]]]:
    info = DATABASE.stat()
    with closing(sqlite3.connect(DATABASE.resolve().as_uri() + "?immutable=1", uri=True)) as db:
        states = cast(list[tuple[str, str]], db.execute(
            "select id,state from tickets where id in ('2125','2126','2127') order by id").fetchall())
        assert len(states) == 3
        return info.st_size, info.st_mtime_ns, revision(db), states


def live_pass(writer: str, following: str) -> None:
    from scripts.style import style_ledger
    staff = Path("staff.original").read_text()
    for directory in ("rust", "worktrees"):
        staff = staff.replace(str(Path.home() / directory) + "/", str(Path.cwd() / directory) + "/")
    _ = Path("staff.json").write_text(staff)
    os.environ.update(GIT_AUTHOR_NAME="Fixture", GIT_COMMITTER_NAME="Fixture",
                      GIT_AUTHOR_EMAIL="fixture@example.invalid", GIT_COMMITTER_EMAIL="fixture@example.invalid",
                      # One time for all passes gives a source snapshot the same commit ID in each pass.
                      GIT_AUTHOR_DATE=stamp(), GIT_COMMITTER_DATE=stamp())
    setup_claims()
    with patch.object(style_ledger, "_now", return_value=stamp()):
        records = release(writer, following) + selection(UNIT, TREE, PLAN, "crates/cargo-port/src/main.rs")
    _ = Path("answers").write_text(json.dumps(records))


def answer(repo: Path | None, writer: str, following: str) -> Generator[str]:
    if repo is not None:
        from scripts.style import style_ledger
        with patch.object(style_ledger, "_now", return_value=stamp()):
            yield from map(json.dumps, write_fixture(writer, following, repo))
    else:
        _ = subprocess.run([sys.executable, "-I", __file__, "_pass", writer, following], check=True)
        yield from map(json.dumps, cast(list[str], json.loads(Path("answers").read_text())))
        with (REPO / ".git/cargo-berth/journal.ndjson").open() as log:
            for line in log:
                event = cast(dict[str, object], json.loads(line))
                del event["at"], event["event_id"]
                yield json.dumps(event, sort_keys=True)
    with closing(sqlite3.connect(DATABASE)) as db:
        yield from rows(db)
        if repo is not None:
            _, frames, copied = cast(tuple[int, int, int], db.execute("pragma wal_checkpoint(passive)").fetchone())
            assert frames > 0 and copied == 0


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def passes(repo: Path | None, new: bool = False) -> bool:
    """Run the passes of one pair. Return False if the new pair gives a different result."""
    # The test fixture changes HOME, but the sandbox mounts publication under the account home.
    published = Path(pwd.getpwuid(os.getuid()).pw_dir) / PUBLICATION
    assert published.resolve() == published and published.samefile("publication")
    _ = stamp()
    original = baseline()
    initial_hash = digest(DATABASE) if repo else ""
    first = Path("baseline.gz")
    logs = [Path(str(DATABASE) + suffix) for suffix in ("-wal", "-shm")]
    start_bytes = sandbox_bytes()
    equal = True
    # The new pair has only the Rust writer. It ignores the writer setting.
    for index, writer in ((5, "rust"),) if new else enumerate(("python", "rust", "rust", "python"), 1):
        before = sandbox_bytes()
        if index == 3:
            extra = sum(before) - sum(start_bytes) + 1_000_000_000
            # Keep traffic for the pass of the new pair.
            reserve = extra // 2 if NEW.is_dir() else 0
            if extra >= 5_000_000_000 or extra + reserve + sum(before) >= DISK:
                _ = SKIPPED.write_text("Passes 3 and 4 were skipped to protect the disk budget.")
                print(SKIPPED.read_text())
                break
        following = "python" if index == 3 else writer
        started = time.monotonic()
        print("Pass", index, *(("new",) if new else (writer, "then", following)), flush=True)
        for name in ("rust", "worktrees", "run", "cache", "publication"):
            Path(name).mkdir(exist_ok=True)
            assert not list(Path(name).iterdir())
        assert not any(path.exists() for path in logs)
        current = first if index == 1 else Path("current.gz")
        with subprocess.Popen([sys.executable, "-I", __file__, "_pin"], stdout=subprocess.PIPE) as guard:
            try:
                assert guard.stdout and int(cast(bytes, guard.stdout.readline())) == original[2]
                with gzip.open(current, "wt", compresslevel=1) as stream:
                    for line in answer(repo, writer, following):
                        print(line, file=stream)
                assert logs[0].stat().st_size > 32 and logs[1].exists()
                assert DATABASE.stat().st_mtime_ns == original[1]
                if repo:
                    assert digest(DATABASE) == initial_hash
            finally:
                guard.kill()
        assert guard.returncode == -signal.SIGKILL
        for log in logs:
            log.unlink()
        assert baseline() == original
        if repo:
            assert digest(DATABASE) == initial_hash
        if new:
            equal = not differences(first, current)
        elif index > 1:
            compare(first, current)
        for name in ("rust", "worktrees", "run", "cache"):
            shutil.rmtree(name)
        # The publication folder is a mount source. Remove only its contents.
        for state in Path("publication").iterdir():
            shutil.rmtree(state)
        read, written = sandbox_bytes()
        print("Baseline" if index == 1 else "Equal" if equal else "Different", "seconds", time.monotonic() - started,
              "read", read - before[0], "written", written - before[1], flush=True)
    if new:
        print("Equal. The new pair matches the first pass." if equal else "Different. A person must judge the new pair.",
              flush=True)
    else:
        print("Equal only in the completed passes." if SKIPPED.exists() else "Equal. All completed passes match Python.",
              flush=True)
    return equal


def sandbox_bytes() -> tuple[int, int]:
    return traffic(Path("/tmp/scope-io"), set(os.environ["TRIAL_DEVICES"].split()))


def sandbox_main(action: str, new: bool = False) -> int:
    checkout = Path.cwd() / "checkout" if action == "_fixture" else Path.home() / ".claude"
    sys.path.insert(0, str(checkout))
    if action == "_pass":
        live_pass(sys.argv[2], sys.argv[3])
    elif action == "_pin":
        pin_wal()
    elif action == "_snapshot":
        snapshot(Path("/tmp/source/ledger.sqlite"), DATABASE)
    else:
        isolation()
        equal = True
        if action == "_fixture":
            with fixture(new) as repo:
                equal = passes(repo, new)
        elif action == "_compare":
            for name in ("rust", "worktrees"):
                ((NEW if new else Path()) / "home" / name).symlink_to(Path.cwd() / name)
            equal = passes(None, new)
        return 0 if equal else DIFFERENT
    return 0


def capture_parent() -> Path:
    # A cleanup can remove this folder when it is empty.
    CAPTURES.mkdir(mode=0o700, exist_ok=True)
    device = CAPTURES.stat().st_dev
    if device != Path("/build").stat().st_dev or device == Path("/").stat().st_dev:
        raise RuntimeError("The capture parent must use the build disk")
    return CAPTURES


class CaptureRefused(RuntimeError):
    """The capture folder has no place for a safe new copy."""


def remove_dead_copy(path: Path) -> bool:
    """Remove a copy only if its lock is free and its lease names an ended run of this program."""
    from scripts.lib import build_folders

    return build_folders.remove_build_folder(path, wait=False, prepare_locked=lambda lease: (
        lease.owner_state() is build_folders.LeaseOwnerState.ENDED
        and build_folders.leftover_lease_fields(path).get("purpose") == TOOL))


@contextmanager
def capture() -> Generator[Path]:
    from scripts.lib import build_folders

    parent = capture_parent()
    for path in parent.glob(TOOL + "*"):
        if path.is_dir() and not remove_dead_copy(path):
            raise CaptureRefused(f"{path} is in use, or its lease does not prove a dead copy of this program. No copy started")
    # The lease of an unfinished removal does not name its program. Do not remove such a folder here.
    for path in parent.glob(".removing-*"):
        if path.is_dir():
            raise CaptureRefused(f"{path} is an unfinished removal and can hold a dead copy. "
                                 + "No copy started. Check this folder if it stays")
    if sum(path.is_dir() for path in parent.iterdir()) >= 2:
        raise CaptureRefused(f"Two captures already exist in {parent}. No copy started")
    with build_folders.tool_folder(TOOL, parent) as folder:
        yield folder


@dataclass(frozen=True)
class Meter:
    path: Path
    devices: set[str]
    deadline: float

    def check(self) -> None:
        budget(self.deadline, traffic(self.path, self.devices))

    def stage(self, folder: Path, pair: Pair, live: bool) -> None:
        # The host also charges the archive, board and repository files to the trial.
        def check_stage(_signal: int, _frame: object) -> None:
            _ = signal.setitimer(signal.ITIMER_REAL, 0)
            self.check()
            _ = signal.setitimer(signal.ITIMER_REAL, 0.1)

        self.check()
        previous = signal.signal(signal.SIGALRM, check_stage)
        try:
            _ = signal.setitimer(signal.ITIMER_REAL, 0.1)
            prepare(folder, pair, live)
        finally:
            _ = signal.setitimer(signal.ITIMER_REAL, 0)
            _ = signal.signal(signal.SIGALRM, previous)

    def run(self, folder: Path, action: str, new: bool = False) -> bool:
        """Run one action. Return False if the new pair gives a different result."""
        from scripts.lib.process_group import stop_process_group

        self.check()
        command = box(folder, source=action == "_snapshot", objects=action == "_compare", new=new)
        command.extend(["--ro-bind", str(self.path), "/tmp/scope-io", "--setenv", "TRIAL_DEVICES",
                        " ".join(self.devices), "python3", "-I", "-B", "-u", "/tmp/trial.py", action, *(["new"] if new else [])])
        with subprocess.Popen(command, start_new_session=True) as child:
            try:
                descriptor = os.pidfd_open(child.pid)
                try:
                    while not select.select([descriptor], [], [], 0.05)[0]:
                        self.check()
                finally:
                    os.close(descriptor)
                self.check()
                code = child.wait()
                if code and not (new and code == DIFFERENT):
                    raise RuntimeError(f"Trial failed during {action}{' of the new pair' if new else ''}")
                return code == 0
            finally:
                if child.returncode is None:
                    stop_process_group(child)


def check_scope(live: bool) -> Path:
    from scripts.build_queue import admission_client
    from scripts.lib.process_stop import cgroup_path

    scope = Path("/sys/fs/cgroup") / cgroup_path(os.getpid()).relative_to("/")
    if live:
        outer = admission_client.outer_reservation()
        if not isinstance(outer, admission_client.OuterReservation) or not admission_client.in_reservation(outer.reservation):
            raise PermissionError("A live trial requires a queue reservation")
        _ = subprocess.run(["systemctl", "--user", "set-property", "--runtime", scope.name,
                            "MemoryMax=16G", "MemorySwapMax=0"], check=True)
        if int((scope / "memory.max").read_text()) != MEMORY or int((scope / "memory.swap.max").read_text()):
            raise RuntimeError("Cannot set the memory and swap caps")
    elif not scope.name.startswith("detached-python-tests-"):
        raise PermissionError("Start the fixture with detached_runs.py start --kind python-tests")
    return scope


def encrypted_devices() -> set[str]:
    devices = {path.parents[1].name for path in Path("/sys/dev/block").glob("*/dm/name")
               if path.read_text().strip() in ("cryptroot", "build")}
    if len(devices) != 2:
        raise RuntimeError("Cannot identify both encrypted devices")
    return devices


def copy_allowed(folder: Path) -> bool:
    """Check the pressure and the free space directly before the ledger copy."""
    from scripts.buildlog.cgroup_capture import builds_path

    try:
        if not pressure_ok((builds_path() / "io.pressure").read_text()):
            print("The pressure rule stopped the trial. No copy started. Wait and try again.", flush=True)
            return False
        free = shutil.disk_usage(folder).free
    except OSError as error:
        print("Cannot read the pressure or the free space. No copy started.", error, flush=True)
        return False
    if free < FREE:
        print(f"The free space rule stopped the trial. {free} bytes are free and the rule needs {FREE}. "
              + "No copy started. Wait and try again.", flush=True)
        return False
    return True


def execute(pair: Pair, live: bool, result: Path) -> int:
    from scripts.lib.atomic_file import write_text_atomic

    scope = check_scope(live)
    devices = encrypted_devices()
    start = time.monotonic()
    meter = Meter(scope / "io.stat", devices, start + SECONDS)
    status = "Not started"
    started = False
    skipped = ""
    action = "_compare" if live else "_fixture"
    try:
        with capture() as folder:
            meter.stage(folder, pair, live)
            if live and not copy_allowed(folder):
                return 3
            status, started = "Stopped", True
            if live:
                _ = meter.run(folder, "_snapshot")
            _ = meter.run(folder, action)
            if (folder / SKIPPED).exists():
                skipped = " " + (folder / SKIPPED).read_text()
            equal = pair.new is None or meter.run(folder, action, new=True)
            if live and not equal:
                # The private folder goes away. A person reads the full list after the run.
                _ = shutil.copy(folder / DIFFERENCES, result.with_suffix(".differences.txt"))
        status = "Different" if not equal else "Equal only in the completed passes" if skipped else "Equal"
        return 0 if equal else DIFFERENT
    except CaptureRefused as error:
        print(error, flush=True)
        return 3
    finally:
        read, written = traffic(meter.path, devices)
        peak = int((scope / "memory.peak").read_text())
        summary = (f"{status}.{skipped} Read {read} bytes. Wrote {written} bytes. "
                   f"Peak memory {peak} bytes. Seconds {time.monotonic()-start:.3f}")
        print(summary, flush=True)
        # A refusal before the ledger copy does not use up the pair.
        if live and started:
            write_text_atomic(result, f"{pair}\n{summary}\n")


def read_pair(parser: argparse.ArgumentParser, values: Sequence[str], new: Pair | None = None) -> Pair:
    python, rust, folder, binary, library = values
    for value, width in ((python, 40), (rust, 40), (binary, 64), (library, 64)):
        if len(value) != width or not re.fullmatch("[a-f0-9]+", value):
            parser.error("Use full lowercase commit IDs and SHA-256 values")
    return Pair(python, rust, Path(folder).resolve(), binary, library, new)


def main() -> int:
    from scripts.lib.cancellation import exit_on_signal

    parser = argparse.ArgumentParser(description=__doc__)
    names = ("python_commit", "rust_commit", "build_folder", "binary_sha256", "library_sha256")
    for name in names:
        _ = parser.add_argument(name)
    _ = parser.add_argument("--new-pair", nargs=5, metavar=names, help="compare a second pair with the first pass")
    _ = parser.add_argument("--live", action="store_true")
    _ = parser.add_argument("--admitted", action="store_true", help=argparse.SUPPRESS)
    args = cast(dict[str, object], vars(parser.parse_args()))
    values = cast(list[str] | None, args["new_pair"])
    pair = read_pair(parser, [str(args[name]) for name in names], read_pair(parser, values) if values else None)
    print(pair, flush=True)
    state = Path.home() / ".local/state" / TOOL
    result = state / (pair.key() + ".txt")
    # A stop signal ends the block, so the run removes its copy.
    with exit_on_signal():
        if not args["live"]:
            return execute(pair, False, result)
        # All pairs share these locks. The request holds one while its worker holds the other.
        if args["admitted"]:
            with single_run(state / "live.lock", result):
                return execute(pair, True, result)
        with single_run(state / "request.lock", result):
            return admit(pair)


if __name__ == "__main__":
    if sys.argv[1:2] == ["_hold"]:
        hold(Path(sys.argv[2]), min(10.0, float(sys.argv[3])))
    elif __file__ == "/tmp/trial.py" and sys.argv[1].startswith("_"):
        sys.exit(sandbox_main(sys.argv[1], sys.argv[2:] == ["new"]))
    else:
        sys.exit(main())
