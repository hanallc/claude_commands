"""Test the recorder commands and the FFmpeg scan."""

from __future__ import annotations

from scripts.lib.process_supervisor import launch as launch_process

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import cast, override


from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.screen_record.screen_record import MAX_SECONDS, ScanSettings, scan, torn_frames

SCRIPT = Path(__file__).with_name("screen_record.py")
HUNG_QUERY_ELAPSED_S = 9
REAL_TIMEOUT = shutil.which("timeout")
STUB_BODY = r'''
import json
import os
import signal
import sys
import time
from pathlib import Path

name = Path(sys.argv[0]).name
args = sys.argv[1:]
root = Path(os.environ["SCREEN_RECORD_TEST_ROOT"])
settings = json.loads((root / "settings.json").read_text())
with (root / "calls.jsonl").open("a") as log:
    log.write(json.dumps({"tool": name, "args": args}) + "\n")

if name == "xprop":
    if settings.get("xprop_hang_on") == args[0]:
        time.sleep(60)
    if args[0] == "-root":
        if settings.get("root_fail"):
            print("xprop: root query failed", file=sys.stderr)
            sys.exit(1)
        count_file = root / "root-count"
        count = int(count_file.read_text()) + 1 if count_file.exists() else 1
        count_file.write_text(str(count))
        if "root_output" in settings:
            print(settings["root_output"])
        elif count <= settings.get("empty_root_calls", 0):
            print("_NET_CLIENT_LIST:  not found.")
        else:
            ids = [window["id"] for window in settings.get("windows", [])]
            print("_NET_CLIENT_LIST(WINDOW): window id # " + ", ".join(ids))
    else:
        window = next((item for item in settings.get("windows", []) if item["id"] == args[1]), None)
        if window is None or window.get("title") is None:
            print("WM_NAME:  not found.")
        else:
            title = window["title"].replace("\\", "\\\\").replace('"', '\\"')
            print('WM_NAME(UTF8_STRING) = "' + title + '"')
elif name == "xwininfo":
    print(settings.get("tree", "xwininfo: Window id: 0x50d (the root window) (has no name)\n     0 children."))
elif name == "ffmpeg":
    if args[-1] == "-":
        for value in settings.get("mask", [0, 0, 0]):
            sys.stdout.buffer.write(b"P5\n3 1\n255\n" + bytes([value]) * 3)
        sys.exit(settings.get("scan_exit", 0))
    clip = Path(args[-1])
    if settings.get("inject_collision") and not clip.exists():
        clip.write_bytes(b"another recording")
        sys.exit(1)
    with clip.open("wb") as output:
        output.truncate(settings.get("file_size", 1000))
    if settings.get("hang"):
        if settings.get("ignore_term"):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(60)
    sys.exit(settings.get("ffmpeg_exit" if clip.suffix == ".mkv" else "encode_exit", 0))
elif name == "timeout":
    if settings.get("short"):
        args[1] = "1"
    if settings.get("short_kill_after"):
        args[0] = "--kill-after=1"
    executable = settings["real_timeout"]
    os.execv(executable, [executable, *args])
'''
# A shell xprop for the default window. It starts no Python process for each poll.
# It gives the same output and call log as STUB_BODY.
SHELL_XPROP = r'''#!/bin/sh
log='{"tool": "xprop", "args": ['
separator=''
for argument do
    log="$log$separator\"$argument\""
    separator=', '
done
printf '%s]}\n' "$log" >> "$SCREEN_RECORD_TEST_ROOT/calls.jsonl"
case $1 in
    -root) printf '%s\n' '_NET_CLIENT_LIST(WINDOW): window id # 0x2600006' ;;
    *) printf '%s\n' 'WM_NAME(UTF8_STRING) = "hana debug 15731"' ;;
esac
'''


class ScreenRecordTests(unittest.TestCase):
    root: Path = Path()
    clips: Path = Path()
    config: Path = Path()
    stubs: Path = Path()
    settings: dict[str, object] = {}
    environment: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        self.assertIsNotNone(REAL_TIMEOUT)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clips = self.root / "clips"
        self.config = self.root / "config/screen_record.conf"
        _ = write_config_fixture(self.config, "# whole: 1..\nrecording.max_bytes=500000000\n"
                                 + "# whole: 1..\nretention.max_directory_bytes=2147483648\n"
                                 + "scan.dark_level=25\nscan.min_drop=12\nscan.min_lost_pixels=4\n")
        self.stubs = self.root / "stubs"
        self.stubs.mkdir()
        for name in ("xprop", "xwininfo", "timeout", "ffmpeg"):
            stub = self.stubs / name
            _ = stub.write_text("#!" + sys.executable + "\n" + STUB_BODY)
            stub.chmod(0o755)
        self.settings = {
            "real_timeout": REAL_TIMEOUT,
            "windows": [{"id": "0x2600006", "title": "hana debug 15731"}],
        }
        self.environment = {
            **os.environ,
            "HOME": str(self.root),
            "CONF_DIR": str(self.config.parent),
            "SCREEN_RECORD_DIR": str(self.clips),
            "SCREEN_RECORD_TEST_ROOT": str(self.root),
            "DISPLAY": ":99",
            "PATH": str(self.stubs),
        }

    def run_script(self, *arguments: str, deadline: float = 20,
                   no_tools: bool = False) -> subprocess.CompletedProcess[str]:
        _ = (self.root / "settings.json").write_text(json.dumps(self.settings))
        command = [sys.executable, str(SCRIPT), *arguments]
        # Only refusals that precede all tools can run without a guardian.
        if no_tools:
            return subprocess.run(command, env=self.environment, capture_output=True, text=True, timeout=deadline, check=False)
        if "xprop_hang_on" in self.settings:
            # Start the hung query with one second left. Keep the real subprocess timeout and cleanup.
            command = [sys.executable, "-c", f"""
import sys, time
from types import SimpleNamespace
sys.path.insert(0, sys.argv.pop(1))
from scripts.screen_record import screen_record
start = [time.monotonic() - {HUNG_QUERY_ELAPSED_S}]
screen_record.time = SimpleNamespace(time=time.time, sleep=time.sleep,
    monotonic=lambda: start.pop() if start else time.monotonic())
sys.exit(screen_record.main())
""", str(SCRIPT.parents[2]), *arguments]
        with launch_process(
            command,
            env=self.environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as process:
            try:
                stdout, stderr = process.communicate(timeout=deadline)
            except subprocess.TimeoutExpired:
                self.fail(f"screen recorder exceeded the {deadline} s test deadline")
            exit_code = process.returncode
            if exit_code is None:
                self.fail("screen recorder has no exit status")
            return subprocess.CompletedProcess(process.args, exit_code, stdout, stderr)

    def calls_for(self, tool: str) -> list[list[str]]:
        path = self.root / "calls.jsonl"
        if not path.exists():
            return []
        calls = [cast(dict[str, object], json.loads(line)) for line in path.read_text().splitlines()]
        return [cast(list[str], call["args"]) for call in calls if call["tool"] == tool]

    def assert_no_effects(self) -> None:
        self.assertFalse(self.clips.exists())
        self.assertFalse((self.root / "calls.jsonl").exists())

    def make_clip(self, name: str, size: int, days_old: int) -> Path:
        self.clips.mkdir(exist_ok=True)
        clip = self.clips / name
        with clip.open("wb") as output:
            _ = output.truncate(size)
        instant = time.time() - days_old * 86_400
        _ = os.utime(clip, (instant, instant))
        return clip

    def test_refusals_precede_tools_and_directory_creation(self) -> None:
        cases = (
            ((), "--seconds is required", "no default"),
            (("--seconds", "0"), "whole number from 1 to 60", "got '0'"),
            (("--seconds", "61"), "60 s ceiling", "no override"),
            (("--seconds", "abc"), "whole number from 1 to 60", "got 'abc'"),
            (("--seconds", "2.5"), "whole number from 1 to 60", "got '2.5'"),
        )
        for seconds, first, second in cases:
            with self.subTest(seconds=seconds):
                result = self.run_script("--window", "debug 15731", *seconds, no_tools=True)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(first, result.stderr)
                self.assertIn(second, result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1)
                self.assert_no_effects()
        for extra, message in (
            (("--window", ""), "--window needs a non-empty"),
            (("--window", "debug 15731", "--name", "../x"), "--name must match"),
        ):
            with self.subTest(extra=extra):
                result = self.run_script("--seconds", "2", *extra, no_tools=True)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(message, result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1)
                self.assert_no_effects()
        (self.stubs / "xprop").unlink()
        result = self.run_script("--window", "debug", "--seconds", "61", no_tools=True)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("60 s ceiling", result.stderr)
        self.assert_no_effects()
        result = self.run_script("--window", "debug", "--seconds", "2", "--force", no_tools=True)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assert_no_effects()

    def test_sixty_seconds_is_allowed_with_a_seventy_five_second_outer_limit(self) -> None:
        result = self.run_script("--window", "debug 15731", "--seconds", "60")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls_for("timeout")[0][:3], ["--kill-after=5", "75", "ffmpeg"])
        ffmpeg = self.calls_for("ffmpeg")[0]
        self.assertEqual(ffmpeg[ffmpeg.index("-t") + 1], "60")

    def test_torn_frames(self) -> None:
        clear = bytes(4)
        minimum = conf.read(self.config).whole("scan.min_lost_pixels")
        band = bytes([8, 0, 8, 16])
        clean = clear + clear
        top = band + clear
        bottom = clear + band
        cases: list[tuple[list[bytes], list[int]]] = [
            ([clean, clean, clean], []),
            ([clean, top, clean], [1]),
            ([top, clean, clean], [0]),
            ([clean, clean, bottom], [2]),
            ([clean, top, bottom, clean], [1, 2]),
            ([clean, bytes([24, 0, 0, 0]) + clear, clean], []),
            ([clean, bytes([32, 0, 0, 0]) + clear, clean], [1]),
            ([clean, bytes([0, 0, 0, 16, 16, 0, 0, 0]), clean], []),
            ([clean, bytes([255]) * 8, clean], [1]),
            ([top], []),
            ([top, bottom, top], [0, 1, 2]),
        ]
        for frames, expected in cases:
            with self.subTest(frames=frames):
                self.assertEqual(torn_frames(iter(frames), len(clear), minimum), (len(frames), expected))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is missing from PATH")
    def test_scan_replaces_a_single_band_and_keeps_a_sustained_dark_scene(self) -> None:
        source = self.root / "scene.mkv"
        settings = ScanSettings.from_config(conf.read(self.config))
        bright = bytes([36]) * (64 * 16)
        dark = bytes(len(bright))
        band = bright[:512] + bytes([24]) * 4 + bright[516:]
        _ = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-f", "rawvideo", "-pixel_format", "gray",
             "-video_size", "64x16", "-framerate", "60", "-i", "-", "-c:v", "ffv1", str(source)],
            input=bright + dark + dark + bright + band + bright, timeout=TEST_HANG_GUARD_SECS, check=True,
        )
        self.assertEqual(scan(source, MAX_SECONDS, settings), (6, [4]))

    def test_records_matching_window_with_required_ffmpeg_limits(self) -> None:
        self.settings["mask"] = [0, 16, 0]
        result = self.run_script("--window", "debug 15731", "--seconds", "5", "--name", "startup")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        clip = Path(result.stdout.strip())
        self.assertTrue(clip.exists())
        self.assertEqual(clip.parent, self.clips)
        self.assertRegex(clip.name, r"^startup-\d{8}T\d{6}Z\.mp4$")
        self.assertIn("recorded 5 s of 'hana debug 15731'", result.stderr)
        self.assertEqual(self.calls_for("timeout")[0][:3], ["--kill-after=5", "20", "ffmpeg"])
        self.assertEqual([call[1] for call in self.calls_for("timeout")], ["20", "20", "25"])
        ffmpeg, scan, encode = self.calls_for("ffmpeg")
        source = Path(ffmpeg[-1])
        self.assertEqual(source.parent, self.clips)
        self.assertTrue(source.name.startswith("."))
        self.assertEqual(source.suffix, ".mkv")
        self.assertEqual(list(self.clips.iterdir()), [clip])
        self.assertEqual(scan[5:7], ["-i", str(source)])
        self.assertIn("flags=area", scan[scan.index("-vf") + 1])
        self.assertEqual(scan[-1], "-")
        self.assertTrue(result.stderr.endswith("1 torn frame replaced: 1)\n"), result.stderr)
        expected = [
            "-f", "x11grab", "-framerate", "60", "-draw_mouse", "0",
            "-window_id", "39845894", "-i", ":99",
            "-t", "5", "-c:v", "ffv1", "-pix_fmt", "bgr0",
        ]
        self.assertEqual(encode[:5], ffmpeg[:5])
        self.assertEqual(encode[5:-1], [
            "-i", str(source), "-fs", "500000000", "-frames:v", "3", "-vf",
            "fps=60,crop=trunc(iw/2)*2:trunc(ih/2)*2,select='not(eq(n,1))',fps=60:start_time=0,tpad=stop_mode=clone:stop=1",
            "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
            "-crf", "18", "-pix_fmt", "yuv420p",
        ])
        self.assertEqual(ffmpeg[:5], ["-hide_banner", "-loglevel", "error", "-nostdin", "-y"])
        self.assertNotIn("-n", ffmpeg)
        self.assertEqual(ffmpeg[5:-1], expected)
        self.assertEqual(ffmpeg[ffmpeg.index("-draw_mouse") + 1], "0")
        self.assertLess(ffmpeg.index("-draw_mouse"), ffmpeg.index("-i"))
        self.assertEqual(encode[-1], str(clip))

    def test_same_label_runs_preserve_the_first_clip(self) -> None:
        first = self.run_script("--window", "debug", "--seconds", "2", "--name", "shared")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue(first.stderr.endswith("0 torn frames replaced)\n"), first.stderr)
        first_path = Path(first.stdout.strip())
        first_bytes = first_path.read_bytes()
        second = self.run_script("--window", "debug", "--seconds", "2", "--name", "shared")
        self.assertEqual(second.returncode, 0, second.stderr)
        second_path = Path(second.stdout.strip())
        self.assertNotEqual(second_path, first_path)
        self.assertEqual(first_path.read_bytes(), first_bytes)
        self.assertTrue(second_path.exists())
        if first_path.stem == second_path.stem.removesuffix("-2"):
            self.assertEqual(second_path.stem, first_path.stem + "-2")

    def test_existing_base_clip_survives_a_new_recording(self) -> None:
        self.clips.mkdir()
        existing: set[Path] = set()
        for offset in range(10):
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(time.time() + offset))
            base = self.clips / f"shared-{stamp}.mp4"
            _ = base.write_bytes(b"existing recording")
            existing.add(base)
        result = self.run_script("--window", "debug", "--seconds", "2", "--name", "shared")
        self.assertEqual(result.returncode, 0, result.stderr)
        clip = Path(result.stdout.strip())
        self.assertTrue(clip.name.endswith("-2.mp4"))
        base = clip.with_name(clip.name.removesuffix("-2.mp4") + ".mp4")
        self.assertIn(base, existing)
        self.assertEqual(base.read_bytes(), b"existing recording")
        self.assertIn("-y", self.calls_for("ffmpeg")[0])
        self.assertNotIn("-n", self.calls_for("ffmpeg")[0])

    def test_new_clip_path_is_reserved_before_ffmpeg_starts(self) -> None:
        self.settings["inject_collision"] = True
        result = self.run_script("--window", "debug", "--seconds", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(result.stdout.strip()).stat().st_size, 1000)
        self.assertIn("-y", self.calls_for("ffmpeg")[0])

    def test_polls_until_the_window_appears(self) -> None:
        self.settings["empty_root_calls"] = 3
        start = time.monotonic()
        result = self.run_script("--window", "debug 15731", "--seconds", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(time.monotonic() - start, 2)
        self.assertGreaterEqual(len([call for call in self.calls_for("xprop") if call[0] == "-root"]), 4)

    def assert_tree_window_records_with_required_limits(self, root_output: str) -> None:
        self.settings.update({
            "root_output": root_output,
            "windows": [],
            "tree": '''
xwininfo: Window id: 0x50d (the root window) (has no name)
  Root window id: 0x50d (the root window) (has no name)
  Parent window id: 0x0 (none)
     2 children:
     0x2600006 "hana debug 15731": ("hana" "hana")  1280x720+0+0  +0+0
        1 child:
        0x2800003 (has no name): ()  1x1+0+0  +0+0
''',
        })
        result = self.run_script("--window", "debug 15731", "--seconds", "5")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(Path(result.stdout.strip()).exists())
        self.assertIn("recorded 5 s of 'hana debug 15731'", result.stderr)
        self.assertEqual(self.calls_for("xwininfo"), [["-root", "-tree"]])
        self.assertEqual(self.calls_for("timeout")[0][:3], ["--kill-after=5", "20", "ffmpeg"])
        self.assertEqual(len(self.calls_for("ffmpeg")), 3)
        capture, _, encode = self.calls_for("ffmpeg")
        self.assertEqual(encode[encode.index("-vf") + 1], "fps=60,crop=trunc(iw/2)*2:trunc(ih/2)*2")
        for ffmpeg, option, value in (
            (capture, "-window_id", "39845894"), (capture, "-t", "5"), (encode, "-fs", "500000000"),
            (capture, "-f", "x11grab"), (capture, "-framerate", "60"), (capture, "-draw_mouse", "0"),
            (capture, "-c:v", "ffv1"), (capture, "-pix_fmt", "bgr0"),
            (encode, "-c:v", "libx264"), (encode, "-pix_fmt", "yuv420p"),
        ):
            self.assertEqual(ffmpeg[ffmpeg.index(option) + 1], value)

    def test_missing_client_list_records_the_matching_tree_window(self) -> None:
        self.assert_tree_window_records_with_required_limits("_NET_CLIENT_LIST:  not found.")

    def test_empty_client_list_records_the_matching_tree_window(self) -> None:
        self.assert_tree_window_records_with_required_limits("_NET_CLIENT_LIST(WINDOW): window id # ")

    def test_multiple_matching_tree_titles_stop_before_ffmpeg(self) -> None:
        self.settings.update({
            "root_output": "_NET_CLIENT_LIST:  not found.",
            "tree": '''
xwininfo: Window id: 0x50d (the root window) (has no name)
     2 children:
     0x2600006 "hana debug 15731": ("hana" "hana")  1280x720+0+0  +0+0
     0x2800003 "other debug 15731": ("other" "other")  1280x720+0+0  +0+0
''',
        })
        result = self.run_script("--window", "debug 15731", "--seconds", "2")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("2 windows match", result.stderr)
        self.assertIn("hana debug 15731", result.stderr)
        self.assertIn("other debug 15731", result.stderr)
        self.assertEqual(self.calls_for("ffmpeg"), [])

    def test_raw_quotes_in_a_tree_title_preserve_multiple_matches(self) -> None:
        self.settings.update({
            "root_output": "_NET_CLIENT_LIST:  not found.",
            "tree": '''
xwininfo: Window id: 0x50d (the root window) (has no name)
     2 children:
     0x2600006 "editor "draft" debug 15731": ("editor" "Editor")  1280x720+0+0  +0+0
     0x2800003 "other debug 15731": ("other" "other")  1280x720+0+0  +0+0
''',
        })
        result = self.run_script("--window", "debug 15731", "--seconds", "2")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("2 windows match", result.stderr)
        self.assertIn('editor "draft" debug 15731', result.stderr)
        self.assertEqual(self.calls_for("ffmpeg"), [])

    def test_recorded_tree_title_preserves_two_literal_backslashes(self) -> None:
        self.settings.update({
            "root_output": "_NET_CLIENT_LIST:  not found.",
            "tree": r'''
xwininfo: Window id: 0x50d (the root window) (has no name)
     1 child:
     0x2600006 "C:\\build debug 15731": ("editor" "Editor")  1280x720+0+0  +0+0
''',
        })
        result = self.run_script("--window", "debug 15731", "--seconds", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(r"recorded 2 s of 'C:\\build debug 15731'", result.stderr)
        self.assertEqual(len(self.calls_for("ffmpeg")), 3)

    def test_missing_xwininfo_is_required_only_for_the_fallback(self) -> None:
        (self.stubs / "xwininfo").unlink()
        result = self.run_script("--window", "debug 15731", "--seconds", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        recorded_calls = self.calls_for("ffmpeg")
        self.settings["root_output"] = "_NET_CLIENT_LIST:  not found."
        result = self.run_script("--window", "debug 15731", "--seconds", "2")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn("xwininfo", result.stderr)
        self.assertEqual(self.calls_for("ffmpeg"), recorded_calls)

    def test_multiple_matching_titles_stop_before_ffmpeg(self) -> None:
        self.settings["windows"] = [
            {"id": "0x2600006", "title": "hana debug 15731"},
            {"id": "0x2800003", "title": "other debug 15731"},
        ]
        result = self.run_script("--window", "debug 15731", "--seconds", "2")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("2 windows match", result.stderr)
        self.assertIn("hana debug 15731", result.stderr)
        self.assertIn("other debug 15731", result.stderr)
        self.assertEqual(self.calls_for("ffmpeg"), [])

    def test_no_matching_title_reports_titles_after_ten_seconds(self) -> None:
        # This lookup polls xprop for ten seconds, so a shell xprop saves hundreds of starts.
        _ = (self.stubs / "xprop").write_text(SHELL_XPROP)
        start = time.monotonic()
        result = self.run_script("--window", "absent title", "--seconds", "2")
        elapsed = time.monotonic() - start
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertGreaterEqual(elapsed, 9.5)
        self.assertLess(elapsed, 15)
        self.assertIn("after 10 s", result.stderr)
        self.assertIn("hana debug 15731", result.stderr)
        self.assertEqual(self.calls_for("ffmpeg"), [])

    def test_root_query_failure_stops_at_once(self) -> None:
        self.settings["root_fail"] = True
        start = time.monotonic()
        result = self.run_script("--window", "debug", "--seconds", "2")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertLess(time.monotonic() - start, 2)
        self.assertIn("root query failed", result.stderr)
        self.assertEqual(len(self.calls_for("xprop")), 1)
        self.assertEqual(self.calls_for("ffmpeg"), [])

    def test_hung_window_queries_end_within_lookup_limit(self) -> None:
        for query in ("-root", "-id"):
            with self.subTest(query=query):
                self.settings["xprop_hang_on"] = query
                start = time.monotonic()
                result = self.run_script("--window", "debug", "--seconds", "2", deadline=14)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertLess(time.monotonic() - start + HUNG_QUERY_ELAPSED_S, 12)
                self.assertEqual(self.calls_for("ffmpeg"), [])

    def test_refusal_values_with_newlines_produce_one_stderr_line(self) -> None:
        for arguments in (
            ("--window", "debug", "--seconds", "1\n2"),
            ("--window", "debug", "--seconds", "2", "--name", "a\nb"),
        ):
            with self.subTest(arguments=arguments):
                result = self.run_script(*arguments, no_tools=True)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                self.assert_no_effects()

    def test_missing_tool_and_display_are_reported(self) -> None:
        (self.stubs / "xprop").unlink()
        result = self.run_script("--window", "debug", "--seconds", "2", no_tools=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("missing on PATH: xprop", result.stderr)
        self.assertEqual(self.calls_for("ffmpeg"), [])
        _ = (self.stubs / "xprop").write_text("#!" + sys.executable + "\n" + STUB_BODY)
        (self.stubs / "xprop").chmod(0o755)
        del self.environment["DISPLAY"]
        result = self.run_script("--window", "debug", "--seconds", "2", no_tools=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("DISPLAY is not set", result.stderr)
        self.assertEqual(self.calls_for("ffmpeg"), [])

    def test_ffmpeg_failure_deletes_partial_clip(self) -> None:
        for stage, prefix in (("ffmpeg_exit", ""), ("scan_exit", "scan: "), ("encode_exit", "encode: ")):
            with self.subTest(stage=stage):
                self.settings[stage] = 1
                result = self.run_script("--window", "debug", "--seconds", "2")
                del self.settings[stage]
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn(prefix + "ffmpeg exited 1; partial clip deleted", result.stderr)
                self.assertEqual(list(self.clips.iterdir()), [])

    def test_file_cap_keeps_clip_and_reports_limit(self) -> None:
        for cap, label in ((500_000_000, "500 MB"), (2_000_000, "2 MB")):
            with self.subTest(cap=cap):
                _ = write_config_fixture(self.config, f"recording.max_bytes={cap}\n")
                self.settings["mask"] = [16, 0, 16]
                self.settings["file_size"] = cap + 1
                result = self.run_script("--window", "debug", "--seconds", "2")
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual(len(result.stdout.splitlines()), 1)
                self.assertEqual(Path(result.stdout.strip()).stat().st_size, cap + 1)
                self.assertIn(f"{label} file cap", result.stderr)
                self.assertIn("2 torn frames detected in the capture: 0, 2", result.stderr)
                ffmpeg = self.calls_for("ffmpeg")[-1]
                self.assertEqual(ffmpeg[ffmpeg.index("-fs") + 1], str(cap))

    def test_unusable_size_limit_preserves_existing_clips_and_refuses_to_record(self) -> None:
        old = self.make_clip("old.mp4", 100, 8)
        for key in ("recording.max_bytes", "retention.max_directory_bytes"):
            with self.subTest(key=key):
                _ = write_config_fixture(self.config, f"{key}=0\n")
                result = self.run_script("--window", "debug", "--seconds", "2", no_tools=True)
                _ = write_config_fixture(self.config, "recording.max_bytes=500000000\n"
                                         + "retention.max_directory_bytes=2147483648\n")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(key, result.stderr)
                self.assertIn("no usable committed value", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(list(self.clips.glob("*.mp4")), [old])
                self.assertEqual(self.calls_for("ffmpeg"), [])

    def test_outer_timeout_deletes_partial_clip(self) -> None:
        self.settings.update({"hang": True, "short": True})
        start = time.monotonic()
        result = self.run_script("--window", "debug", "--seconds", "2")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(self.calls_for("timeout")[0][:3], ["--kill-after=5", "17", "ffmpeg"])
        self.assertIn("outer timeout at 17 s", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(list(self.clips.iterdir()), [])

    def test_timeout_kill_step_signal_death_exits_like_137(self) -> None:
        self.settings["ffmpeg_exit"] = 137
        expected = self.run_script("--window", "debug", "--seconds", "2")
        self.assertEqual(expected.returncode, 3, expected.stderr)
        self.assertEqual(list(self.clips.iterdir()), [])

        self.settings.update({"hang": True, "ignore_term": True, "short": True, "short_kill_after": True})
        result = self.run_script("--window", "debug", "--seconds", "2")
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (expected.returncode, expected.stdout, expected.stderr))
        self.assertEqual(list(self.clips.iterdir()), [])

    def test_prunes_clips_older_than_seven_days(self) -> None:
        old = self.make_clip("old.mp4", 100, 8)
        recent = self.make_clip("recent.mp4", 100, 6)
        result = self.run_script("--window", "debug", "--seconds", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(Path(result.stdout.strip()).exists())
        self.assertIn("1 older than 7 days", result.stderr)

    def test_prunes_oldest_clips_until_under_two_gib(self) -> None:
        for gib, removed in ((2, 2), (1, 3)):
            with self.subTest(gib=gib):
                self.clips = self.root / f"clips-{gib}"
                self.environment["SCREEN_RECORD_DIR"] = str(self.clips)
                _ = write_config_fixture(self.config, f"retention.max_directory_bytes={gib * 1024**3}\n")
                clips = [self.make_clip(f"age-{age}.mp4", 700 * 1024 * 1024, age) for age in (4, 3, 2, 1)]
                result = self.run_script("--window", "debug", "--seconds", "2")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual([clip.exists() for clip in clips], [False] * removed + [True] * (4 - removed))
                self.assertTrue(Path(result.stdout.strip()).exists())
                self.assertIn(f"0 older than 7 days, {removed} to bring the directory under {gib} GiB", result.stderr)

    def test_age_prune_precedes_size_prune(self) -> None:
        old = self.make_clip("old.mp4", 1536 * 1024 * 1024, 8)
        current = [self.make_clip(f"current-{n}.mp4", 600 * 1024 * 1024, 1) for n in (1, 2)]
        result = self.run_script("--window", "debug", "--seconds", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old.exists())
        self.assertTrue(all(clip.exists() for clip in current))
        self.assertIn("1 older than 7 days, 0 to bring the directory under 2 GiB", result.stderr)

    def test_non_mp4_files_directories_and_symlinks_are_not_pruned(self) -> None:
        notes = self.make_clip("notes.txt", 3 * 1024 * 1024 * 1024, 30)
        directory = self.clips / "folder.mp4"
        directory.mkdir()
        outside = self.root / "outside.mp4"
        _ = outside.write_bytes(b"clip")
        link = self.clips / "old.mp4"
        link.symlink_to(outside)
        instant = time.time() - 30 * 86_400
        _ = os.utime(outside, (instant, instant))
        _ = os.utime(link, (instant, instant), follow_symlinks=False)
        result = self.run_script("--window", "debug", "--seconds", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(notes.exists())
        self.assertTrue(directory.is_dir())
        self.assertTrue(link.is_symlink())
        self.assertTrue(outside.exists())

    def test_pruning_runs_before_window_lookup(self) -> None:
        old = self.make_clip("old.mp4", 100, 8)
        recent = self.make_clip("recent.mp4", 100, 6)
        self.settings["root_fail"] = True
        result = self.run_script("--window", "debug", "--seconds", "2")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        self.assertIn("1 older than 7 days", result.stderr)
        self.assertEqual(self.calls_for("ffmpeg"), [])

    def test_default_directory_is_under_temporary_home(self) -> None:
        del self.environment["SCREEN_RECORD_DIR"]
        result = self.run_script("--window", "debug", "--seconds", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        clip = Path(result.stdout.strip())
        self.assertEqual(clip.parent, self.root / ".cache" / "screen-record")
        self.assertTrue(clip.exists())


if __name__ == "__main__":
    _ = unittest.main()
