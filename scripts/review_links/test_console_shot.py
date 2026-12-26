"""Compare private page revisions with a private published reading."""
from __future__ import annotations

from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import signal
import struct
import subprocess
import tempfile
import threading
import time
from typing import TextIO, cast, override
import unittest
from unittest import mock
from urllib.parse import urlsplit
import zlib

from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.review_links import console_shot

PAGE = """<!doctype html><button onclick="document.querySelector('section').hidden=false">Show</button>
<section hidden><div id="first" class="sample"></div><div class="sample"></div></section>
<style>.sample {width:48px;height:12px;background:COLOR}</style>
<script>
let latest, reportVersion = null, queueAccess = null;
const pageRefresh = {async refresh() {
  latest = await (await fetch("memory.json")).json();
  const start = performance.now();
  let report;
  try {
    report = await (await fetch("report.json")).json();
    reportVersion = latest.report_version;
  } catch { return; }
  if (performance.now() !== start) throw Error("clock advanced");
  if (Date.now() !== latest.read_at * 1000 || latest.value !== report.value)
    throw Error("different readings");
  if (latest.read_at !== 123)
    document.querySelectorAll(".sample").forEach(node => node.style.background = "green");
  if (latest.move_revision) {
    const button = document.querySelector("button");
    button.disabled = true;
    queueAccess = {};
    fetch("/console/builds/queue-move").then(response => response.json()).then(access => {
      queueAccess = access;
      button.disabled = !access.token;
    });
  }
  if (latest.hold) await new Promise(() => {});
}};
</script>"""


def pixels(path: Path) -> tuple[tuple[int, int], bytes]:
    """Read the dimensions and first RGB pixel of Chrome's PNG."""
    data = path.read_bytes()
    width, height = struct.unpack_from(">II", data, 16)
    offset = 8
    compressed = bytearray()
    while offset < len(data):
        size = int.from_bytes(data[offset:offset + 4])
        if data[offset + 4:offset + 8] == b"IDAT":
            compressed.extend(data[offset + 8:offset + 8 + size])
        offset += size + 12
    return (width, height), zlib.decompress(compressed)[1:4]


class ConsoleShotTests(unittest.TestCase):
    repo: Path = Path()
    folder: Path = Path()
    out: Path = Path()
    branch: str = ""
    environment: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = root / "repo"
        self.folder = root / "published"
        self.folder.mkdir()
        self.out = root / "pictures"
        self.environment = {**fixture_git_environment(root), "CONF_DIR": str(root), "HOME": str(root)}
        _ = (root / "memory_feed.conf").write_text(f"output_folder={self.folder}\n# range: 1..60\ninterval_seconds=1\n")
        _ = (root / "detached_runs.conf").write_text("# whole: 1..\ncommand.memory_max_gib=8\n")
        _ = (self.folder / "report.json").write_text('{"value":12}')
        _ = (self.folder / "memory.json").write_text('{"value":12,"read_at":123}')
        _ = subprocess.run(["git", "init", "-q", str(self.repo)], check=True, env=self.environment)
        page = self.repo / console_shot.PAGE
        page.parent.mkdir(parents=True)
        _ = page.write_text(PAGE.replace("COLOR", "red"))
        main = commit_repository(self.repo, "before", env=self.environment)
        _ = subprocess.run(["git", "-C", str(self.repo), "update-ref", "refs/remotes/origin/main", main],
                           check=True, env=self.environment)
        _ = page.write_text(PAGE.replace("COLOR", "blue").replace('id="first"', 'id="second"'))
        self.branch = commit_repository(self.repo, "after", env=self.environment)

    def command(self, part: str) -> list[str]:
        return [str(console_shot.ROOT / "scripts/lib/py"), "-c",
                "from scripts.review_links.console_shot import main; import sys; from pathlib import Path; "
                + "sys.exit(main(sys.argv[2:],Path(sys.argv[1])))", str(self.repo),
                "--branch", self.branch, "--page", "builds", "--part", part, "--click", "button", "--out", str(self.out)]

    def compare(self, part: str, code: int) -> dict[str, object]:
        process = subprocess.run(self.command(part), capture_output=True, text=True, env=self.environment,
                                 timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, code, process.stdout + process.stderr)
        lines = process.stdout.splitlines()
        self.assertFalse(Path(lines[0].split()[-1]).exists())
        return cast(dict[str, object], json.loads(lines[-1]))

    def test_both_pages_draw_the_same_published_reading(self) -> None:
        def published() -> dict[str, tuple[bytes, int]]:
            return {file.name: (file.read_bytes(), file.stat().st_mtime_ns) for file in self.folder.iterdir()}

        original = published()
        result = self.compare(".sample", 0)
        before, after = self.out / "before.png", self.out / "after.png"
        self.assertEqual(result, {"state": "ready", "before": {"path": str(before)}, "after": {"path": str(after)}})
        self.assertEqual(pixels(before), ((48, 24), bytes((255, 0, 0))))
        self.assertEqual(pixels(after), ((48, 24), bytes((0, 0, 255))))
        self.assertEqual(published(), original)

    def test_both_pictures_keep_the_live_reading_when_the_feed_changes(self) -> None:
        from scripts.build_queue.memory_feed import published_report

        report = self.folder / "report.json"
        memory = self.folder / "memory.json"
        current = published_report('{"value":12}', "")
        previous = published_report('{"value":10}', "")

        def publish_during_read(change_version: bool) -> None:
            with report.open("w") as stream:
                report.unlink()
                _ = report.write_text(current.text)
                _ = memory.write_text(json.dumps(dict(value=12, read_at=123 if change_version else 124,
                                                      report_version=current.version, move_revision="move")))
                _ = stream.write(previous.text if change_version else current.text)

        for change in (False, True):
            with self.subTest(change_version=change):
                report.unlink()
                os.mkfifo(report)
                _ = memory.write_text(json.dumps(dict(value=10 if change else 12, read_at=122 if change else 123,
                                                      report_version=previous.version if change else current.version,
                                                      move_revision="move")))
                writer = threading.Thread(target=publish_during_read, args=(change,), daemon=True)
                writer.start()
                _ = self.compare(".sample", 0)
                writer.join(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(pixels(self.out / "before.png")[1], bytes((255, 0, 0)))
                self.assertEqual(pixels(self.out / "after.png")[1], bytes((0, 0, 255)))

    def test_shared_data_uses_one_read_of_each_file(self) -> None:
        for name in ("memory.json", "report.json"):
            path = self.folder / name
            data = path.read_bytes()
            path.unlink()
            reader, writer = os.pipe()
            self.addCleanup(os.close, reader)
            with os.fdopen(writer, "wb") as stream:
                _ = stream.write(data)
            path.symlink_to(f"/proc/self/fd/{reader}")
        before, after = console_shot.readings(str(self.folder))
        self.assertEqual(before, after)
        self.assertEqual((before.read_at, after.report), (123, b'{"value":12}'))

    def test_each_picture_gets_the_chart_files_of_its_own_reading(self) -> None:
        chart = "program_memory/run.json"
        for side in ("", *console_shot.SIDES):
            (self.folder / side / chart).parent.mkdir(parents=True)
            _ = (self.folder / side / chart).write_text(side)
        shared, _ = console_shot.readings(str(self.folder))
        self.assertEqual(shared.charts, {"/" + chart: b""})
        for side in console_shot.SIDES:
            _ = (self.folder / side / "memory.json").write_bytes((self.folder / "memory.json").read_bytes())
        before, after = console_shot.readings(str(self.folder))
        self.assertEqual((before.charts, after.charts), ({"/" + chart: b"before"}, {"/" + chart: b"after"}))

    def test_a_live_reading_with_an_absent_chart_is_read_again(self) -> None:
        memory = self.folder / "memory.json"
        _ = memory.write_text('{"read_at":123,"walk":[{"program_memory":"program_memory/ended.json"}]}')

        def next_cycle(_seconds: float) -> None:
            _ = memory.write_text('{"read_at":124,"walk":[]}')

        with mock.patch.object(time, "sleep", side_effect=next_cycle):
            self.assertEqual(console_shot.live_reading(self.folder, TEST_HANG_GUARD_SECS).read_at, 124)

    def test_each_page_uses_the_shared_code_of_its_own_commit(self) -> None:
        launcher = self.repo / "scripts/lib/py"
        launcher.parent.mkdir()
        _ = launcher.write_text('#!/bin/sh\nexec python3 "$@"\n')
        launcher.chmod(0o755)
        (self.repo / "config").mkdir()
        _ = (self.repo / "config/sample.conf").write_text("")
        _ = (self.repo / console_shot.PAGE).write_text("__PAGE_FRAME_STYLE__")
        program = self.repo / "scripts/build_queue/memory_feed.py"
        commits: list[str] = []
        for color in ("red", "blue"):
            _ = program.write_text(f"def page_document(seconds):\n    return '{color}'\n")
            commits.append(commit_repository(self.repo, color, env=self.environment))
        pages = [console_shot.page_at(self.repo, commit, self.folder) for commit in commits]
        self.assertEqual(pages, [b"red", b"blue"])

    def test_a_stop_after_both_replacements_keeps_the_ready_result(self) -> None:
        for name in ("before.png", "after.png"):
            _ = (self.folder / name).write_bytes(b"new")
        replace = Path.replace

        def stop_after_replace(source: Path, target: Path) -> Path:
            result = replace(source, target)
            if target.name == "after.png":
                signal.raise_signal(signal.SIGTERM)
            return result

        for sig in console_shot.STOP_SIGNALS:
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        with mock.patch.object(Path, "replace", stop_after_replace):
            result = console_shot.publish(self.folder, self.out)
        self.assertEqual(result.state, "ready")
        self.assertEqual((self.out / "after.png").read_bytes(), b"new")

    def test_failed_report_cancels_publication(self) -> None:
        _ = (self.folder / "report.json").write_text("{")
        result = self.compare(".sample", 1)
        self.assertEqual(result["before"], {"reason": "render failed"})
        self.assertEqual(list(self.out.glob("*.png")), [])

    def test_failed_replacement_preserves_previous_picture(self) -> None:
        self.out.mkdir()
        before = self.out / "before.png"
        _ = before.write_bytes(b"original")
        (self.out / "after.png").mkdir()
        for name in ("before.png", "after.png"):
            _ = (self.folder / name).write_bytes(b"replacement")
        with self.assertRaises(IsADirectoryError):
            _ = console_shot.publish(self.folder, self.out)
        self.assertEqual(before.read_bytes(), b"original")

    def test_missing_part_cancels_both_pictures(self) -> None:
        result = self.compare("#first", 2)
        self.assertEqual(result["after"], {"reason": "part absent on this side"})
        self.assertEqual(list(self.out.glob("*.png")), [])

    def test_post_cannot_change_the_local_reading(self) -> None:
        with console_shot.serve({"/memory.json": b"original"}) as url:
            with closing(HTTPConnection(urlsplit(url).netloc, timeout=TEST_HANG_GUARD_SECS)) as client:
                client.request("POST", "/memory.json", b"replacement")
                response = client.getresponse()
                self.assertEqual(response.status, 405)
                _ = response.read()
                client.request("GET", "/memory.json")
                self.assertEqual(client.getresponse().read(), b"original")

    def test_term_stops_the_scope_and_removes_the_private_folder(self) -> None:
        _ = (self.folder / "memory.json").write_text('{"value":12,"read_at":123,"hold":true}')
        with subprocess.Popen(self.command(".sample"), stdout=subprocess.PIPE, text=True, env=self.environment) as process:
            assert process.stdout is not None
            output = cast(TextIO, process.stdout)
            first = output.readline()
            _, unit, _, folder = first.split()
            self.assertIn("private copy", output.readline())
            self.assertEqual(output.readline().strip(), "Chrome started")
            self.assertTrue(any(Path(folder).glob("page-chrome-*/chrome.log")))
            process.terminate()
            rest, _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, 1)
            self.assertIn('"reason": "stopped"', rest)
        self.assertFalse(Path(folder).exists())
        status = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True)
        self.assertEqual(status.stdout.strip(), "inactive")
