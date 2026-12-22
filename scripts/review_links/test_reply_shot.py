"""Tests for the reply shot crop and transcript."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch

from scripts.lib import agent_program, session_folder
from scripts.review_links import reply_shot


class ReplyShotTests(unittest.TestCase):
    def test_the_rendered_session_starts_in_its_session_folder(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        sessions = root / "sessions"
        sessions.mkdir()
        markdown = root / "reply.md"
        _ = markdown.write_text("A test reply.")

        program = root / "claude"
        observed = root / "environment"
        _ = program.write_text(f"""#!{sys.executable}
import json, os
with open({str(observed)!r}, 'w') as output:
    json.dump(dict(os.environ), output)
""")
        program.chmod(0o700)
        real_start = subprocess.Popen

        def command(arguments: list[str], *, pass_fds: tuple[int, ...] = (), **options: object) -> Mock:
            if arguments[0] == "Xvfb":
                _ = os.write(pass_fds[0], b"77\n")
            elif arguments[0] == "xterm":
                with real_start(arguments[arguments.index("-e") + 1:], cwd=cast(Path, options["cwd"]),
                                env=cast(dict[str, str], options["env"])) as process:
                    self.assertEqual(process.wait(timeout=5), 0)
            return Mock()

        with (patch.dict(os.environ, {"SESSION_TEMP_ROOT": str(sessions)}),
              patch.object(agent_program, "resolve_program", return_value=str(program)),
              patch.object(subprocess, "Popen", side_effect=command) as start,
              patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "2.1.319", "")),
              patch.object(time, "sleep"),
              patch.object(reply_shot, "crop_to_content")):
            reply_shot.shot(markdown, 80, root / "shot.png")
        launch = next(call for call in start.call_args_list if call.args[0][0] == "xterm")
        environment = cast(dict[str, str], json.loads(observed.read_text()))
        folder = sessions / "cwd"
        self.assertEqual(environment["TMPDIR"], str(session_folder.temp_folder(folder)))
        self.assertEqual(environment["CLAUDE_SESSION_FOLDER"], folder.name)
        arguments = cast(list[str], launch.args[0])
        self.assertEqual(arguments[-2], "--resume")
        self.assertNotIn("--session-id", arguments)
        self.assertEqual(os.readlink(sessions / ".id" / arguments[-1]), folder.name)

    def test_lit_rows_read_one_mean_per_row(self) -> None:
        means = ("# ImageMagick pixel enumeration: 1,4,0,65535,gray\n"
                 + "0,0: (391)  #018701870187  gray(0.597271%)\n"
                 + "0,1: (0)  #000000000000  gray(0)\n"
                 + "0,2: (0)  #000000000000  gray(0)\n"
                 + "0,3: (217)  #00D900D900D9  gray(0.331765%)\n")
        self.assertEqual(reply_shot.lit_rows(means), [True, False, False, True])

    def test_the_shot_ends_at_the_first_tall_blank_band(self) -> None:
        reply = [True] * 5 + [False] * 3 + [True] * 4
        for lit, gap, expected in ((reply + [False] * 10 + [True], 4, 12), (reply + [False] * 10, 3, 5),
                                   (reply + [False] * 2, 4, None), ([False] * 6, 4, 0)):
            with self.subTest(gap=gap, expected=expected):
                self.assertEqual(reply_shot.content_height(lit, gap), expected)

    def test_transcript_holds_the_reply_as_the_assistant_text(self) -> None:
        lines = reply_shot.transcript("| a |", Path("/tmp/cwd"), "session", "2.1.319").splitlines()
        reply = cast(dict[str, dict[str, list[dict[str, str]]]], json.loads(lines[1]))
        self.assertEqual(len(lines), 2)
        self.assertEqual(reply["message"]["content"][0]["text"], "| a |")


if __name__ == "__main__":
    _ = unittest.main()
