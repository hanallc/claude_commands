"""Tests for the conversation file guard (List 922)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.hooks import transcript_guard
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

HOOK = Path(__file__).resolve().parent / "pre-tool-use-transcript-guard.py"
ACCOUNTS = ("", *(str(number) for number in range(1, 8)))
PROJECT = "-home-fixture"


class TranscriptGuardTests(unittest.TestCase):
    home: Path = Path()
    projects: Path = Path()
    folder: Path = Path()
    conversation: Path = Path()
    memory: Path = Path()

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="transcript-guard-"))).resolve()
        self.projects = self.home / ".claude/projects"
        self.folder = self.projects / PROJECT
        (self.folder / "memory").mkdir(parents=True)
        (self.folder / "session/subagents").mkdir(parents=True)
        self.conversation = self.folder / "session.jsonl"
        _ = self.conversation.write_text("{}\n")
        _ = (self.folder / "session/subagents/agent.jsonl").write_text("{}\n")
        self.memory = self.folder / "memory/note.md"
        _ = self.memory.write_text("note\n")
        for account in ACCOUNTS[1:]:
            (self.home / f".claude{account}").mkdir()
            (self.home / f".claude{account}/projects").symlink_to(self.projects)
        _ = self.enterContext(patch.object(transcript_guard, "HOME", self.home))

    def refusal(self, tool: str, cwd: Path | None = None, **tool_input: str) -> str:
        payload = {"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd or self.home)}
        return transcript_guard.refusal(json.dumps(payload))

    def bash(self, command: str, cwd: Path | None = None) -> str:
        return self.refusal("Bash", cwd, command=command)

    def test_file_tools_refuse_a_conversation_file_through_each_account_path(self) -> None:
        paths = [str(self.conversation), f"~/.claude/projects/{PROJECT}/session.jsonl",
                 f"~/.claude/projects/{PROJECT}/session/subagents/agent.jsonl"]
        paths += [str(self.home / f".claude{account}/projects/{PROJECT}/session.jsonl") for account in ACCOUNTS[1:]]
        for tool in ("Write", "Edit", "MultiEdit"):
            for path in paths:
                with self.subTest(tool=tool, path=path):
                    self.assertIn("conversation file", self.refusal(tool, file_path=path))

    def test_file_tools_allow_memory_and_other_files(self) -> None:
        for path in (str(self.memory), f"~/.claude3/projects/{PROJECT}/memory/new.md", str(self.home / "notes.jsonl")):
            with self.subTest(path=path):
                self.assertEqual(self.refusal("Write", file_path=path), "")

    def test_bash_refuses_each_change_to_a_conversation_file_or_its_folder(self) -> None:
        path = f"~/.claude/projects/{PROJECT}/session.jsonl"
        for command in (
            f"echo '{{}}' >> {path}",
            f"printf x > {self.home}/.claude5/projects/{PROJECT}/session.jsonl",
            f"echo x | tee -a {path}",
            f"mv {path} /tmp/moved.jsonl",
            f"mv {path} ~/.claude/projects/{PROJECT}/renamed.jsonl",
            f"rm -f {path}",
            f"truncate -s 0 {path}",
            f"mv ~/.claude/projects/{PROJECT} /tmp/moved-folder",
            f"mv ~/.claude7/projects/{PROJECT}/session /tmp/moved-session",
            f"rm -rf ~/.claude2/projects/{PROJECT}",
            f"cp /tmp/forged.jsonl ~/.claude/projects/{PROJECT}/",
            f"cp /tmp/forged ~/.claude/projects/{PROJECT}/session.jsonl",
            f"sed -i 's/a/b/' {path}",
            f"python3 -c \"open('{path}', 'a').write('x')\"",
            f"python3 - <<'EOF'\nfrom pathlib import Path\nPath('{path}').write_text('x')\nEOF",
            f"sh -c 'rm {path}'",
            f"find ~/.claude/projects -name '*.jsonl' -delete",
            f"dd if=/dev/null of={path}",
            "rm -rf ~/.claude",
            f"rm -rf {self.home}/.claude/",
        ):
            with self.subTest(command=command):
                self.assertNotEqual(self.bash(command), "")

    def test_bash_refuses_a_relative_path_inside_a_projects_folder(self) -> None:
        self.assertNotEqual(self.bash("echo x >> session.jsonl", cwd=self.folder), "")
        self.assertNotEqual(self.bash("mv session.jsonl old.jsonl", cwd=self.folder), "")

    def test_bash_refuses_a_write_through_a_link_to_the_projects_folder(self) -> None:
        link = self.home / "alias"
        link.symlink_to(self.projects)
        self.assertNotEqual(self.bash(f"echo x >> {link}/{PROJECT}/session.jsonl"), "")

    def test_bash_allows_reads_and_memory_writes(self) -> None:
        path = f"~/.claude/projects/{PROJECT}/session.jsonl"
        for command in (
            f"cat {path}",
            f"grep -c type {path} | head -3",
            f"python3 -c \"print(open('{path}').read())\"",
            f"python3 -c \"print(len(open('{path}').readlines()))\" > /tmp/count.txt",
            f"cp {path} /tmp/copy.jsonl",
            f"echo x > ~/.claude/projects/{PROJECT}/memory/note.md",
            f"rm ~/.claude/projects/{PROJECT}/memory/note.md",
            f"mv /tmp/note.md ~/.claude/projects/{PROJECT}/memory/",
            "echo x > /tmp/other.jsonl",
            "ls ~/.claude/projects",
            "rm -rf ~/.claude1/scratch",
            "rm ~/.claude/scripts/old.py",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.bash(command), "")

    def test_other_tools_and_unreadable_payloads_pass(self) -> None:
        self.assertEqual(self.refusal("Read", file_path=str(self.conversation)), "")
        self.assertEqual(transcript_guard.refusal("not json"), "")

    def test_hook_prints_a_deny_decision(self) -> None:
        payload = json.dumps({"tool_name": "Write", "cwd": str(self.home),
                              "tool_input": {"file_path": str(self.conversation), "content": "x"}})
        result = subprocess.run([sys.executable, str(HOOK)], input=payload, capture_output=True, text=True,
                                env={**os.environ, "HOME": str(self.home)}, timeout=TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        output = cast(dict[str, dict[str, str]], json.loads(result.stdout))
        self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")


if __name__ == "__main__":
    _ = unittest.main()
