"""The git guard denies a new branch whose name origin holds at a commit that the start does not contain."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import TypedDict, cast, override

from scripts.hooks.git_guard import branch_refusal
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

HOOK = Path(__file__).with_name("pre-tool-use-git-guard.py")


class HookDecision(TypedDict):
    permissionDecision: str
    permissionDecisionReason: str


class HookResponse(TypedDict):
    hookSpecificOutput: HookDecision


class BranchNameTests(unittest.TestCase):
    root: Path = Path()
    clone: Path = Path()
    old_tip: str = ""
    environment: dict[str, str] = {}

    def git(self, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(self.clone), *arguments], check=True, capture_output=True,
                              text=True, env=self.environment, timeout=TEST_HANG_GUARD_SECS).stdout.strip()

    @override
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.environment = {**fixture_git_environment(self.root), "GIT_TERMINAL_PROMPT": "0"}
        origin = self.root / "origin.git"
        self.clone = self.root / "clone"
        for command in (["git", "init", "-q", "--bare", "--initial-branch=main", str(origin)],
                        ["git", "clone", "-q", str(origin), str(self.clone)]):
            _ = subprocess.run(command, check=True, capture_output=True, env=self.environment,
                               timeout=TEST_HANG_GUARD_SECS)
        _ = commit_repository(self.clone, "Start main", allow_empty=True, env=self.environment)
        # rca 261129-3: main took the old branch as a different commit, so main does not contain its tip.
        _ = self.git("checkout", "-q", "-b", "old")
        self.old_tip = commit_repository(self.clone, "Old branch work", allow_empty=True, env=self.environment)
        _ = self.git("push", "-q", "origin", "main", "old", "main:refs/heads/merged")
        _ = self.git("checkout", "-q", "main")
        _ = self.git("branch", "-q", "-D", "old")

    def refusal(self, command: str) -> str:
        return branch_refusal(command, self.clone)

    def test_the_report_command_is_refused(self) -> None:
        command = (f"W={self.clone}; git -C $W status --short | head; git -C $W fetch -q origin main && "
                   + "git -C $W checkout -q -b old origin/main && git -C $W log --oneline -1")
        refusal = branch_refusal(command, self.root)
        self.assertIn(f"branch old already exists on origin at {self.old_tip[:10]}", refusal)
        self.assertIn("Choose a name that is free on origin", refusal)

    def test_each_branch_form_is_refused(self) -> None:
        for command in (
            "git checkout -b old", "git checkout -qb old origin/main", "git checkout --orphan old",
            "git switch -c old origin/main", "git switch --create=old", "git branch old",
            "git branch -m main old", "git worktree add -b old ../tree",
            f"cd {self.root} && git -C clone switch -C old", f'export W="{self.clone}"; git -C "$W" branch old main',
        ):
            with self.subTest(command=command):
                self.assertIn("branch old already exists on origin", self.refusal(command))

    def test_free_names_continued_branches_and_other_commands_pass(self) -> None:
        for command in (
            "git checkout -b fresh", "git switch -c merged origin/main", "git checkout -b old origin/old",
            "git checkout old", "git branch", "git branch -d old", "git branch --list old",
            "git -C $UNSET checkout -b old", "env -C /elsewhere git checkout -b old", "echo git branch old",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.refusal(command), "")

    def test_an_origin_that_does_not_answer_allows_the_branch(self) -> None:
        _ = self.git("remote", "set-url", "origin", str(self.root / "missing.git"))
        self.assertEqual(self.refusal("git checkout -b old"), "")

    def test_the_hook_denies_the_branch(self) -> None:
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "git checkout -b old"},
                              "cwd": str(self.clone)})
        result = subprocess.run([sys.executable, str(HOOK)], input=payload, capture_output=True, text=True,
                                check=False, env=self.environment, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        decision = cast(HookResponse, json.loads(result.stdout))["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertTrue(decision["permissionDecisionReason"].startswith("Refused: branch old already exists on origin"))


if __name__ == "__main__":
    _ = unittest.main()
