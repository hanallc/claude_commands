"""Check local branch tips in a temporary Git repository."""
from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest

from scripts.lib import merged_branch
from scripts.lib.git_test_support import fixture_git_environment


class MergedBranchTests(unittest.TestCase):
    def test_local_tip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            env = fixture_git_environment(repo)
            env["LC_ALL"] = "C"
            commands: list[str] = []

            def run(*arguments: str) -> subprocess.CompletedProcess[str]:
                commands.append(arguments[0])
                return subprocess.run(["git", *arguments], cwd=repo, env=env, capture_output=True, text=True)

            def git(*arguments: str) -> str:
                result = run(*arguments)
                result.check_returncode()
                return result.stdout.strip()

            _ = git("init", "-b", "main", "--ref-format=files")
            _ = git("commit", "--allow-empty", "-m", "initial")
            commit = git("rev-parse", "HEAD")
            _ = git("symbolic-ref", "refs/heads/alias", "refs/heads/main")
            second = git("commit-tree", "HEAD^{tree}", "-p", commit, "-m", "second")
            _ = git("branch", "group/topic", second)
            _ = git("branch", "refs/heads/x")
            _ = git("tag", "-a", "release", "-m", "release")
            corrupt = git("commit-tree", "HEAD^{tree}", "-p", second, "-m", "third")
            objects = repo / ".git/objects"
            loose = objects / corrupt[:2] / corrupt[2:]
            loose.chmod(0o600)
            _ = loose.write_bytes((objects / second[:2] / second[2:]).read_bytes())
            heads = repo / ".git/refs/heads"
            for name, contents in (
                ("blob", git("hash-object", "-w", "git-config")),
                ("tag", git("rev-parse", "refs/tags/release")),
                ("corrupt", corrupt),
                ("missing", "1" * len(commit)),
                ("damaged", "bad ref"),
                ("denied", commit),
            ):
                _ = (heads / name).write_text(contents + "\n")
            (heads / "empty").touch()
            (heads / "denied").chmod(0)
            _ = git("symbolic-ref", "refs/heads/dangling", "refs/heads/absent")

            for branch, expected, error in (
                ("main", commit, ""),
                ("alias", commit, ""),
                ("group/topic", second, ""),
                ("absent", "", ""),
                ("dangling", "", "dangling symref"),
                ("corrupt", "", "Needed a single revision"),
                ("missing", "", "Needed a single revision"),
                ("blob", "", "expected commit type, but the object dereferences to blob"),
                ("tag", commit, ""),
                ("damaged", "", "failed to look up reference: Invalid argument"),
                ("empty", "", "failed to look up reference: Invalid argument"),
                ("denied", "", "Permission denied"),
                ("group", "", ""),
                ("x", "", ""),
                ("x", second, ""),
            ):
                with self.subTest(branch=branch, expected=expected):
                    if branch == "x" and expected:
                        _ = git("branch", "x", second)
                    commands.clear()
                    ref = f"refs/heads/{branch}"
                    if error:
                        with self.assertRaisesRegex(OSError, error):
                            _ = merged_branch.local_tip(run, ref)
                    else:
                        self.assertEqual(merged_branch.local_tip(run, ref), expected)
                    if branch in ("main", "tag", "group/topic"):
                        self.assertEqual(commands, ["rev-parse"])
                    else:
                        self.assertEqual(commands[:2], ["rev-parse", "show-ref"])
