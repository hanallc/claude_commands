"""Compare the same part of two Builds pages with one private queue reading."""
from __future__ import annotations

import argparse
from collections.abc import Generator, Mapping, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import fcntl
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from types import FrameType
from typing import Literal, cast, override
from urllib.parse import parse_qs, urlsplit
import uuid

from scripts.lib.process_group import send_process_group
from scripts.lib.process_stop import scope_memory_args

ROOT = Path(__file__).resolve().parents[2]
PAGE = "scripts/build_queue/memory_live.html"
# The program and shared files that make the Builds page from its template.
PAGE_CODE = (PAGE, "scripts/build_queue/memory_feed.py", "scripts/review_links/page_frame.py",
             "scripts/review_links/console_theme.py", "scripts/review_links/setting_controls.py")
SIDES = ("before", "after")
Failure = Literal["page absent", "part absent on this side", "memory limit", "stopped", "render failed"]


@dataclass(frozen=True)
class Picture:
    path: str


@dataclass(frozen=True)
class NoPicture:
    reason: Failure


@dataclass(frozen=True)
class ReadyPair:
    before: Picture
    after: Picture
    state: Literal["ready"] = field(default="ready", init=False)


@dataclass(frozen=True)
class FailedComparison:
    before: NoPicture
    after: NoPicture
    state: Literal["failed"] = field(default="failed", init=False)


type Result = ReadyPair | FailedComparison


def failure(reason: Failure, side: str = "") -> FailedComparison:
    # A failure on one side cancels publication of the other picture.
    return FailedComparison(NoPicture("stopped" if side == "after" else reason),
                            NoPicture("stopped" if side == "before" else reason))


class Options(argparse.Namespace):
    branch: str = ""
    page: str = ""
    part: str = ""
    out: str = ""
    data: str = ""
    click: list[str] = []
    hover: str = ""
    width: int = 1440
    height: int = 1200


def options(argv: Sequence[str]) -> Options:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("branch", "part", "out"):
        _ = parser.add_argument("--" + name, required=True)
    _ = parser.add_argument("--page", choices=("builds",), required=True)
    _ = parser.add_argument("--data", default="")
    _ = parser.add_argument("--click", action="append", default=[])
    _ = parser.add_argument("--hover", default="")
    _ = parser.add_argument("--width", type=int, default=Options.width)
    _ = parser.add_argument("--height", type=int, default=Options.height)
    return parser.parse_args(argv, namespace=Options())


@dataclass(frozen=True)
class Reading:
    memory: bytes
    report: bytes
    read_at: float
    kill: bytes
    charts: Mapping[str, bytes]


def chart_files(*folders: Path) -> dict[str, bytes]:
    """Read the program memory charts. A later folder replaces the files of an earlier one."""
    from scripts.build_queue.memory_files import CHART_FOLDER

    charts: dict[str, bytes] = {}
    for folder in folders:
        for path in (folder / CHART_FOLDER).glob("*.json"):
            # The feed can remove the chart of an ended run during this read. A chart that is not readable stops no picture.
            with suppress(OSError):
                charts[f"/{CHART_FOLDER}/{path.name}"] = path.read_bytes()
    return charts


def read_data(memory: bytes, report: bytes, charts: Mapping[str, bytes]) -> Reading:
    data = cast(dict[str, object], json.loads(memory))
    stamp = data["read_at"]
    if not isinstance(stamp, (float, int)) or not math.isfinite(stamp):
        raise ValueError("memory.json needs a finite read_at")
    offers: dict[str, object] = {}
    outside: list[str] = []
    for key in ("walk", "outside_queue"):
        for row in cast(list[dict[str, object]], data.get(key, [])):
            ref = row.get("kill_ref")
            if isinstance(ref, str) and ref:
                offers[ref] = dict(handle=ref, pid=row.get("pid"), started_by=row.get("unit", ""),
                                   recipient_name="", step=row.get("command" if key == "outside_queue" else "name", ""),
                                   message="Preview only")
                if key == "outside_queue":
                    outside.append(ref)
    kill = dict(token="preview", listed=list(offers), offers=offers, outside=outside, results=[], refresh_seconds=60)
    return Reading(memory, report, stamp, json.dumps(kill).encode(), charts)


def live_reading(folder: Path, interval_seconds: float) -> Reading:
    from scripts.build_queue.memory_feed import published_report

    path = folder / "memory.json"
    # One feed cycle can separate a new report from its version. Read again after each cycle, for two cycles.
    deadline = time.monotonic() + 2 * interval_seconds
    while True:
        memory = path.read_bytes()
        charts = chart_files(folder)
        data = cast(dict[str, object], json.loads(memory))
        version = data.get("report_version")
        named = [row.get("program_memory") for row in cast(list[dict[str, object]], data.get("walk", []))]
        # The feed can remove the chart of an ended run after this read of memory.json.
        charts_complete = all(f"/{name}" in charts for name in named if isinstance(name, str))
        report = (folder / "report.json").read_bytes()
        same_version = version == cast(dict[str, object], json.loads(path.read_bytes())).get("report_version")
        # The feed writes the new report before it publishes the new version.
        if charts_complete and same_version and (not version or version == published_report(report.decode(), "").version):
            return read_data(memory, report, charts)
        if time.monotonic() >= deadline:
            raise ValueError("The live report or a chart did not match the queue reading for two feed cycles.")
        time.sleep(interval_seconds)


def readings(data: str) -> tuple[Reading, Reading]:
    from scripts.build_queue.memory_files import configured_output_folder
    from scripts.lib import conf

    if not data:
        settings = conf.read("memory_feed")
        reading = live_reading(configured_output_folder(settings), settings.number("interval_seconds"))
        print("Data from one private copy of the published page.", flush=True)
        return reading, reading
    folder = Path(data)
    report = folder / "report.json"
    if all((folder / side / "memory.json").is_file() for side in SIDES):
        print("Data from separate before and after readings.", flush=True)
        if report.is_file():
            reports = [report.read_bytes()] * len(SIDES)
        else:
            reports = [(folder / side / "report.json").read_bytes() for side in SIDES]
        pair = [read_data((folder / side / "memory.json").read_bytes(), content, chart_files(folder, folder / side))
                for side, content in zip(SIDES, reports, strict=True)]
        if pair[0].read_at != pair[1].read_at:
            raise ValueError("The before and after read_at times differ.")
        return pair[0], pair[1]
    print("Data from one shared folder.", flush=True)
    shared_reading = read_data((folder / "memory.json").read_bytes(), report.read_bytes(), chart_files(folder))
    return shared_reading, shared_reading


@contextmanager
def serve(files: Mapping[str, bytes], logs: Mapping[str, bytes] | None = None) -> Generator[str]:
    """Serve only the private files. No request leaves this server."""
    class Handler(BaseHTTPRequestHandler):
        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_HEAD(self) -> None:
            self.send_file(False)

        def do_GET(self) -> None:
            self.send_file(True)

        def do_POST(self) -> None:
            self.send_error(405)

        def send_file(self, body: bool) -> None:
            request = urlsplit(self.path)
            path = request.path
            content = files.get(path)
            if logs and path == "/console/builds/scheduled-runs":
                timer = parse_qs(request.query).get("timer", [""])[0]
                content = logs.get(timer)
            if content is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8" if path.endswith(".html") else "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'self' data: 'unsafe-inline'; "
                             + "connect-src 'self'; form-action 'none'; base-uri 'none'; object-src 'none'")
            self.end_headers()
            if body:
                _ = self.wfile.write(content)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def git(repo: Path, *arguments: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *arguments], text=True, timeout=30,
                                   env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})


def page_at(repo: Path, commit: str, work: Path) -> bytes:
    """Make the page of a commit with the code of that commit."""
    template = git(repo, "show", f"{commit}:{PAGE}")
    if "__PAGE_FRAME_STYLE__" not in template:
        return template.encode()
    with tempfile.TemporaryDirectory(prefix="source-", dir=work) as folder:
        archive = Path(folder) / "source.tar"
        _ = git(repo, "archive", "--format=tar", "-o", str(archive), commit, "scripts", "config")
        source = Path(folder) / "source"
        with tarfile.open(archive) as files:
            files.extractall(source, filter="data")
        return subprocess.check_output([str(source / "scripts/lib/py"), "-c",
                                        "import sys; from scripts.build_queue.memory_feed import page_document; "
                                        + "_ = sys.stdout.write(page_document(3600))"], cwd=source, timeout=60)


def render(repo: Path, work: Path, args: Options) -> int:
    from scripts.review_links.page_chrome import PageChrome, ParentFolder, PartAbsent

    pages: list[bytes] = []
    commits: list[str] = []
    for index, ref in enumerate(("origin/main", args.branch)):
        try:
            commit = git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").strip()
            _ = git(repo, "cat-file", "-e", f"{commit}:{PAGE}")
        except subprocess.CalledProcessError:
            print(f"{SIDES[index]}: page absent at {ref}", file=sys.stderr)
            return 10 + index
        commits.append(commit)
        pages.append(page_at(repo, commit, work))
    if git(repo, "rev-list", "-1", f"{commits[1]}..{commits[0]}", "--", *PAGE_CODE).strip():
        print("The branch lacks changes to the Builds page code from origin/main.", flush=True)
    pair = readings(args.data)
    # Each context uses the same local URLs. Change the files only after Chrome closes the context.
    files: dict[str, bytes] = {}
    logs: dict[str, bytes] = {}
    if args.data:
        source = Path(args.data) / "scheduled-logs.json"
        if source.is_file():
            examples = cast(dict[str, list[object]], json.loads(source.read_bytes()))
            logs = {timer: json.dumps(dict(runs=runs, before=None)).encode() for timer, runs in examples.items()}
    with serve(files, logs) as url:
        flags = ("--no-first-run", "--disable-extensions", "--disable-sync",
                 "--proxy-server=" + url, "--proxy-bypass-list=<-loopback>;" + urlsplit(url).netloc)
        with closing(PageChrome("google-chrome", flags, owner=ParentFolder(work))) as browser:
            print("Chrome started", flush=True)
            for index, side in enumerate(SIDES):
                reading = pair[index]
                files.clear()
                files.update({"/memory_live.html": pages[index], "/memory.json": reading.memory,
                              "/report.json": reading.report, "/console/build-kill": reading.kill,
                              "/console/builds/queue-move": b'{"token":"preview","highlight_seconds":20}', **reading.charts})
                try:
                    png = browser.picture(url + "/memory_live.html", (args.width, args.height), reading.read_at,
                                          args.part, args.click, args.hover)
                except PartAbsent as error:
                    print(f"{side}: part absent on this side: {error}", file=sys.stderr)
                    return 12 + index
                _ = (work / (side + ".png")).write_bytes(png)
    return 0


def start_scope(unit: str, work: Path, repo: Path, args: Options, memory_gib: int) -> subprocess.Popen[bytes]:
    command = [str(ROOT / "scripts/lib/py"), "-c",
               "from scripts.review_links.console_shot import render_main; raise SystemExit(render_main())",
               str(work), str(repo), "--page", args.page, "--branch", args.branch, "--part", args.part,
               "--width", str(args.width), "--height", str(args.height), "--data", args.data,
               "--out", args.out, "--hover", args.hover, *(word for click in args.click for word in ("--click", click))]
    return subprocess.Popen(["systemd-run", "--user", "--scope", "--collect", "--quiet", "--expand-environment=no", "--unit=" + unit,
                             *scope_memory_args(memory_gib * 1024**3),
                             "--", *command], cwd=ROOT, start_new_session=True, env={**os.environ, "TMPDIR": str(work)})


class Stopped(Exception):
    """The parent received a stop signal."""


STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


@contextmanager
def defer_stop() -> Generator[None]:
    """Let the parent finish a short operation before it handles a stop."""
    pending = False

    def record(signum: int, frame: FrameType | None) -> None:
        nonlocal pending
        del signum, frame
        pending = True

    previous = {sig: signal.signal(sig, record) for sig in STOP_SIGNALS}
    try:
        yield
    finally:
        # A second stop must not interrupt the cleanup of the first stop.
        for sig, handler in previous.items():
            _ = signal.signal(sig, signal.SIG_IGN if pending else handler)
    if pending:
        raise Stopped()


def run_scope(work: Path, repo: Path, args: Options, memory_gib: int) -> int:
    unit = "console-shot-" + uuid.uuid4().hex + ".scope"
    print(f"Scope {unit} in {work}", flush=True)
    process = None
    try:
        with defer_stop():
            process = start_scope(unit, work, repo, args, memory_gib)
        return process.wait()
    except BaseException:
        if process is None:
            raise
        try:
            _ = subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True, check=False, timeout=30)
        finally:
            try:
                send_process_group(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            _ = process.wait()
        raise


def publish(work: Path, folder: Path) -> ReadyPair:
    folder.mkdir(parents=True, exist_ok=True)
    paths = [folder / (side + ".png") for side in SIDES]
    directory = os.open(folder, os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        with tempfile.TemporaryDirectory(dir=folder) as staging:
            first, second = [Path(staging) / path.name for path in paths]
            for temporary in (first, second):
                _ = shutil.copyfile(work / temporary.name, temporary)
            backup = Path(staging) / "previous.png"
            if paths[0].exists() or paths[0].is_symlink():
                os.link(paths[0], backup, follow_symlinks=False)
            try:
                with defer_stop():
                    _ = first.replace(paths[0])
                    try:
                        _ = second.replace(paths[1])
                    except BaseException:
                        if backup.exists() or backup.is_symlink():
                            _ = backup.replace(paths[0])
                        else:
                            paths[0].unlink()
                        raise
            except Stopped:
                # Both pictures are in place, so the stop came too late to change the result.
                pass
    finally:
        os.close(directory)
    return ReadyPair(Picture(str(paths[0])), Picture(str(paths[1])))


def compare(args: Options, repo: Path) -> tuple[int, Result]:
    from scripts.lib import conf

    if args.data:
        args.data = str(Path(args.data).resolve())
    memory_gib = conf.read("detached_runs").whole("command.memory_max_gib")
    root = Path(conf.read(conf.repository_root() / "config/build_folders.conf").text("roots.system")).expanduser()
    with tempfile.TemporaryDirectory(prefix="page-", dir=root) as folder:
        work = Path(folder)
        status = run_scope(work, repo, args, memory_gib)
        if status == 0:
            return 0, publish(work, Path(args.out).resolve())
        if status in (10, 11):
            return 2, failure("page absent", SIDES[status - 10])
        if status in (12, 13):
            return 2, failure("part absent on this side", SIDES[status - 12])
        if status in (-signal.SIGKILL, 137):
            print(f"the render was killed, most likely at its {memory_gib} GiB memory limit", file=sys.stderr)
            return 1, failure("memory limit")
        return 1, failure("stopped" if status < 0 else "render failed")


def main(argv: Sequence[str], repo: Path = ROOT) -> int:
    def stop(signum: int, frame: FrameType | None) -> None:
        del frame
        # A second stop must not interrupt the cleanup of the first stop.
        for sig in STOP_SIGNALS:
            _ = signal.signal(sig, signal.SIG_IGN)
        raise Stopped(signum)

    for sig in STOP_SIGNALS:
        _ = signal.signal(sig, stop)
    try:
        code, result = compare(options(argv), repo)
    except Stopped:
        code, result = 1, failure("stopped")
    except SystemExit as error:
        if error.code == 0:
            return 0
        code, result = 2, failure("render failed")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        code, result = 1, failure("render failed")
    for side in (result.before, result.after):
        if isinstance(side, Picture):
            print(side.path)
    print(json.dumps(asdict(result)))
    return code


def render_main() -> int:
    try:
        return render(Path(sys.argv[2]), Path(sys.argv[1]), options(sys.argv[3:]))
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
