"""Check worktree removal reports and the checks before reporting."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from typing import cast, override
from unittest.mock import patch

from scripts.agents import remote as staff_remote
from scripts.lib.fork_test_support import ForkChildren
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, isolated_staff_file
from scripts.production.test_production_doc import enrolled_document
from scripts.lib.py_floor_test_support import interpreter_cache_environment, seed_interpreter_cache
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.worktree import worktree_records, worktrees
from scripts.worktree.worktree_lifecycle_test_support import forked_worktrees


SCRIPTS = Path(__file__).resolve().parent
BRANCH = "unit-topic"


class DeletionRerunTests(unittest.TestCase):
    root: Path = Path()
    repo: Path = Path()
    worktree: Path = Path()
    output: Path = Path()
    environment: dict[str, str] = {}
    scripts: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "repo"
        self.worktree = self.root / "workspaces/repo/unit/topic"
        self.output = self.root / "build/repo/unit/topic"
        settings = self.root / "settings"
        settings.mkdir()
        _ = (settings / "build_folders.conf").write_text(
            f"roots.build={self.root / 'build'}\nroots.workspace={self.root / 'workspaces'}\n")
        self.scripts = self.root / "scripts/worktree_delete"
        self.scripts.mkdir(parents=True)
        nonce_dir = self.root / "confirmations"
        for name in ("record_confirmation.sh", "worktree_delete_validation.sh", "perform_deletion.sh"):
            _ = shutil.copyfile(SCRIPTS / name, self.scripts / name)
        _ = (self.scripts / "confirm_gate.sh").write_text((SCRIPTS / "confirm_gate.sh").read_text().replace(
            'WT_CONFIRM_DIR="/tmp/claude/worktree_delete"', f"WT_CONFIRM_DIR={shlex.quote(str(nonce_dir))}"))
        for name in ("lib", "worktree"):
            (self.scripts.parent / name).symlink_to(SCRIPTS.parent / name, target_is_directory=True)
        staff_file = self.root / "staff.json"
        _ = staff_file.write_text('{"schema": 2, "rows": []}')
        self.environment = {
            **fixture_git_environment(self.root),
            **interpreter_cache_environment(self.root / "cache"),
            "CONF_DIR": str(settings), "WORKTREES_STATE_DIR": str(self.root / "state"),
            "GIT_CONFIG_SYSTEM": os.devnull, "GIT_ALLOW_PROTOCOL": "file", "STAFF_FILE": str(staff_file),
        }
        remote = self.root / "repo.git"
        _ = self.git("init", "-q", "--bare", str(remote))
        _ = self.git("init", "-q", "--initial-branch=main", str(self.repo))
        _ = self.git("commit", "--allow-empty", "-qm", "fixture", directory=self.repo)
        _ = self.git("remote", "add", "origin", str(remote), directory=self.repo)
        _ = self.git("worktree", "add", "-qb", BRANCH, str(self.worktree), directory=self.repo)
        _ = self.git("push", "-q", "origin", "main", BRANCH, directory=self.repo)
        _ = self.git("remote", "set-head", "origin", "main", directory=self.repo)

        base = self.git("rev-parse", "HEAD", directory=self.repo)
        record = replace(worktrees.new_record(self.worktree, BRANCH, self.repo, base, "unit", "main"),
                         layout=worktree_records.RecordedWorktreeOutput("unit", "topic", self.output))
        with patch.dict(os.environ, {"WORKTREES_STATE_DIR": self.environment["WORKTREES_STATE_DIR"]}):
            worktrees.write_record(record)
        self.output.mkdir(parents=True)
        _ = (self.output / "artifact").write_text("keep\n")
        with (self.repo / ".git/info/exclude").open("a") as exclude:
            _ = exclude.write("/target\n")
        (self.worktree / "target").symlink_to(self.output)

    def git(self, *args: str, directory: Path | None = None) -> str:
        return subprocess.run(["git", *args], cwd=directory or self.root, env=self.environment,
                              capture_output=True, text=True, check=True,
                              timeout=TEST_HANG_GUARD_SECS).stdout.strip()

    def script(self, name: str, cwd: Path, *arguments: str | Path, check: bool = False) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(self.scripts / name), *map(str, arguments)],
                              cwd=cwd, env=self.environment, capture_output=True,
                              text=True, check=check, timeout=TEST_HANG_GUARD_SECS)

    def confirmed_preview(self, cwd: Path, path: Path) -> str:
        result = self.script("worktree_delete_validation.sh", cwd, path, check=True)
        fields = cast(dict[str, object], json.loads(result.stdout))
        preview_id = cast(str, fields["preview_id"])
        _ = self.script("record_confirmation.sh", cwd, preview_id, check=True)
        return preview_id

    def commit_topic(self) -> None:
        _ = (self.worktree / "code.txt").write_text("topic work\n")
        _ = self.git("add", "code.txt", directory=self.worktree)
        _ = self.git("commit", "-qm", "Change code.txt", directory=self.worktree)
        _ = self.git("push", "-q", "origin", BRANCH, directory=self.worktree)

    def assert_retained(self, result: subprocess.CompletedProcess[str], tip: str, *, origin: bool = True) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr.splitlines(), [
            f"kept for a manual removal list: {path} (worktrees, the checkout is selected for removal)"
            for path in (self.output, self.worktree)
        ])
        self.assertEqual((self.worktree / "target").readlink(), self.output)
        self.assertEqual((self.output / "artifact").read_text(), "keep\n")
        self.assertEqual(self.git("rev-parse", f"refs/heads/{BRANCH}", directory=self.repo), tip)
        if origin:
            self.assertEqual(self.git("ls-remote", "--heads", "origin", BRANCH, directory=self.repo),
                             f"{tip}\trefs/heads/{BRANCH}")

    def test_confirmed_removal_from_a_sibling_lists_both_folders(self) -> None:
        self.commit_topic()
        tip = self.git("rev-parse", "HEAD", directory=self.worktree)
        caller = self.root / "caller"
        _ = self.git("worktree", "add", "-qb", "caller", str(caller), directory=self.repo)
        relative = Path(os.path.relpath(self.worktree, caller))
        lock, lease = self.worktree.with_suffix(".lock"), self.worktree.with_suffix(".lease.json")
        lock.touch()
        _ = lease.write_text("{}\n")
        preview_id = self.confirmed_preview(caller, relative)

        result = self.script("perform_deletion.sh", caller, relative, BRANCH, preview_id)

        self.assert_retained(result, tip)
        self.assertEqual((self.worktree / "code.txt").read_text(), "topic work\n")
        self.assertTrue(lock.is_file())
        self.assertEqual(lease.read_text(), "{}\n")
        rerun = self.script("perform_deletion.sh", caller, relative, BRANCH)
        self.assertNotEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
        self.assertIn("no confirmation nonce", rerun.stdout)
        self.assertIn("work has not landed", rerun.stdout)
        self.assertNotIn("kept for a manual removal list", rerun.stderr)

    def test_landed_cleanup_lists_the_same_folders_on_a_rerun(self) -> None:
        self.commit_topic()
        tip = self.git("rev-parse", "HEAD", directory=self.worktree)
        _ = self.git("merge", "--ff-only", BRANCH, directory=self.repo)
        _ = self.git("push", "-q", "origin", "main", directory=self.repo)
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                self.assert_retained(self.script("perform_deletion.sh", self.repo, self.worktree, BRANCH), tip)

    def test_confirmed_removal_lists_the_folders_without_origin(self) -> None:
        tip = self.git("rev-parse", "HEAD", directory=self.worktree)
        _ = self.git("remote", "remove", "origin", directory=self.repo)
        preview_id = self.confirmed_preview(self.repo, self.worktree)
        self.assert_retained(self.script("perform_deletion.sh", self.repo, self.worktree,
                                         BRANCH, preview_id), tip, origin=False)

    def test_confirmed_removal_refuses_a_missing_checkout(self) -> None:
        tip = self.git("rev-parse", f"refs/heads/{BRANCH}", directory=self.repo)
        preview_id = self.confirmed_preview(self.repo, self.worktree)
        _ = self.git("worktree", "remove", str(self.worktree), directory=self.repo)

        result = self.script("perform_deletion.sh", self.repo, self.worktree, BRANCH, preview_id)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("No such file or directory", result.stderr)
        self.assertNotIn("kept for a manual removal list", result.stderr)
        self.assertEqual((self.output / "artifact").read_text(), "keep\n")
        self.assertEqual(self.git("rev-parse", f"refs/heads/{BRANCH}", directory=self.repo), tip)

    def test_confirmation_does_not_allow_removal_from_another_repository(self) -> None:
        preview_id = self.confirmed_preview(self.repo, self.worktree)
        other = self.root / "other"
        _ = self.git("clone", "-q", str(self.repo), str(other))
        _ = self.git("branch", BRANCH, directory=other)

        result = self.script("perform_deletion.sh", other, self.worktree, BRANCH, preview_id)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("the worktree belongs to a different repository", result.stderr)
        self.assertNotIn("kept for a manual removal list", result.stderr)
        self.assertTrue(self.worktree.is_dir())

    def test_branch_lookup_error_stops_before_reporting_folders(self) -> None:
        tip = self.git("rev-parse", "HEAD", directory=self.worktree)
        preview_id = self.confirmed_preview(self.repo, self.worktree)
        real_git = shutil.which("git")
        assert real_git is not None
        tools = self.root / "bin"
        tools.mkdir()
        shim = tools / "git"
        _ = shim.write_text(
            '#!/bin/sh\nif [ "$1" = show-ref ]; then\n'
            + "    echo 'fatal: injected branch lookup failure' >&2\n    exit 128\nfi\n"
            + f'exec {shlex.quote(real_git)} "$@"\n')
        shim.chmod(0o700)
        with patch.dict(self.environment, {"PATH": str(tools) + os.pathsep + self.environment["PATH"]}):
            result = self.script("perform_deletion.sh", self.repo, self.worktree, BRANCH, preview_id)
        self.assertEqual(result.returncode, 128, result.stdout + result.stderr)
        self.assertIn("fatal: injected branch lookup failure", result.stderr)
        self.assertNotIn("kept for a manual removal list", result.stderr)
        self.assertTrue(self.worktree.is_dir())
        self.assertEqual(self.git("ls-remote", "--heads", "origin", BRANCH, directory=self.repo),
                         f"{tip}\trefs/heads/{BRANCH}")


class ProtectedDeletionTests(unittest.TestCase):
    root: Path = Path()
    scripts: Path = Path()
    nonce_dir: Path = Path()
    command_fds: tuple[int, ...] = ()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        staff_file = self.root / "staff.json"
        _ = staff_file.write_text('{"schema": 2, "rows": []}')
        self.enterContext(isolated_staff_file(staff_file, {}))
        self.enterContext(patch.dict(os.environ, {
            **fixture_git_environment(self.root), "HOME": str(self.root), "GIT_CONFIG_SYSTEM": os.devnull,
            "WORKTREES_STATE_DIR": str(self.root / "worktrees-state"),
            "XDG_STATE_HOME": str(self.root / "state"), "GIT_ALLOW_PROTOCOL": "file",
        }, clear=True))
        source = Path(__file__).resolve().parent
        self.scripts = self.root / "scripts/worktree_delete"
        self.scripts.mkdir(parents=True)
        for name in ("record_confirmation.sh", "worktree_delete_validation.sh", "perform_deletion.sh"):
            _ = shutil.copyfile(source / name, self.scripts / name)
        self.nonce_dir = self.root / "confirmations"
        _ = (self.scripts / "confirm_gate.sh").write_text((source / "confirm_gate.sh").read_text().replace(
            'WT_CONFIRM_DIR="/tmp/claude/worktree_delete"', f"WT_CONFIRM_DIR={shlex.quote(str(self.nonce_dir))}"))
        for name in ("lib", "worktree"):
            (self.scripts.parent / name).symlink_to(source.parent / name, target_is_directory=True)

    def start_worktree_server(self) -> None:
        """The shell commands run in sequence and inherit the same standard input."""
        server, client = socket.socketpair()
        children = self.enterContext(ForkChildren())
        _ = self.enterContext(server)
        _ = self.enterContext(client)
        fd = client.fileno()
        # Multiprocessing replaces standard input with /dev/null.
        stdin = os.dup(0)
        self.addCleanup(os.close, stdin)

        def serve() -> int:
            _ = os.dup2(stdin, 0)
            sys.stdin = open(0, encoding="utf-8", closefd=False)
            packet = bytearray()
            while block := server.recv(65536):
                packet.extend(block)
                if not packet.endswith(b"\0\0"):
                    continue
                folder, mask, count, *fields = os.fsdecode(bytes(packet[:-2])).split("\0")
                packet.clear()
                argv = [value.removeprefix("arg:") for value in fields[:int(count)]]
                environment = dict(entry.split("=", 1) for entry in fields[int(count):])
                _ = os.umask(int(mask, 8))
                result = forked_worktrees(argv, Path(folder), environment, TEST_HANG_GUARD_SECS)
                server.sendall(f"{result.stdout}\0{result.stderr}\0{result.returncode}\0".encode())
            return 0

        reader = self.root / "worktree-command"
        _ = reader.write_text(rf"""#!/bin/bash
set -eu
[[ "$1" == */worktree/worktrees.py ]] || exec {shlex.quote(sys.executable)} "$@"
# Remove the startup path that lib/py adds for a new interpreter.
if [[ "$PYTHONPATH" == *:* ]]; then export PYTHONPATH="${{PYTHONPATH#*:}}"; else unset PYTHONPATH; fi
{{
    printf '%s\0%s\0%s\0' "$PWD" "$(umask)" "$#"
    printf 'arg:%s\0' "$@"
    env -0
    printf '\0'
}} >&{fd}
IFS= read -r -d '' out <&{fd}
IFS= read -r -d '' err <&{fd}
IFS= read -r -d '' status <&{fd}
printf '%s' "$out"
printf '%s' "$err" >&2
exit "$status"
""")
        reader.chmod(0o700)
        _ = children.start(serve, close_fds=(fd,))
        server.close()
        self.command_fds = (fd,)
        seed_interpreter_cache(self.root / "cache", reader)

    def preview(self, checkout: Path, worktree: Path | str) -> dict[str, object]:
        result = subprocess.run(["bash", str(self.scripts / "worktree_delete_validation.sh"), str(worktree)],
                                cwd=checkout, pass_fds=self.command_fds, timeout=TEST_HANG_GUARD_SECS,
                                capture_output=True, text=True, check=True)
        return cast(dict[str, object], json.loads(result.stdout))

    def confirm(self, checkout: Path, preview_id: str) -> None:
        _ = subprocess.run(["bash", str(self.scripts / "record_confirmation.sh"), preview_id],
                           cwd=checkout, pass_fds=self.command_fds, timeout=TEST_HANG_GUARD_SECS,
                           capture_output=True, text=True, check=True)

    def confirmed_preview(self, checkout: Path, worktree: Path | str) -> str:
        preview_id = cast(str, self.preview(checkout, worktree)["preview_id"])
        self.confirm(checkout, preview_id)
        return preview_id

    def test_protected_integration_refs_during_validation_and_deletion(self) -> None:
        self.check_protected_integration_refs((
            ("local worktree", False, "protected production"),
            ("local worktree", True, "protected production"),
            ("local clone", False, ""),
            ("local clone", True, ""),
            ("missing staff record", True, "cannot read the staff record"),
            ("different basenames", False, ""),
        ))

    def test_protected_origin_refs_across_clones_and_unreadable_registrations(self) -> None:
        self.check_protected_integration_refs((
            ("unrelated repository with the same origin ref", True, ""),
            ("file and SSH access", True, ""),
            ("HTTPS and SSH access", True, ""),
            ("wrapped registration", True, ""),
            ("unresolved registration", True, ""),
            ("unresolved enrolled registration", True, ""),
        ))

    def check_protected_integration_refs(self, cases: tuple[tuple[str, bool, str], ...]) -> None:
        repo, origin, tree = self.root / "repo", self.root / "origin.git", self.root / "integration"
        _ = subprocess.run(["git", "init", "-qb", "main", str(repo)], check=True)
        _ = subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        _ = commit_repository(repo, "Fixture", allow_empty=True)

        def git(checkout: Path, *arguments: str) -> str:
            return subprocess.run(["git", "-C", str(checkout), *arguments],
                                  check=True, capture_output=True, text=True).stdout

        _ = git(repo, "remote", "add", "origin", str(origin))
        _ = git(repo, "worktree", "add", "-qb", "integration", str(tree))
        _ = git(repo, "push", "-q", "origin", "main", "integration")
        detached = self.root / "detached-production"
        _ = git(self.root, "clone", "-q", str(origin), str(detached))
        _ = git(detached, "switch", "--detach", "main")
        doc = repo / "fixture-production-live.md"
        enrolled_document(doc, tree)
        local = staff_remote.local_machine()
        owner = fixture_member("showrunner", name="fixture", doc=staff.LiveDoc(local, doc))
        other_origin = self.root / "other.git"
        _ = git(self.root, "clone", "-q", "--bare", str(origin), str(other_origin))
        alias = self.root / "alias.git"
        alias.symlink_to(origin)

        config = self.root / "machines"
        config.mkdir()
        _ = shutil.copyfile(Path(__file__).resolve().parents[2] / "config/machines.conf", config / "machines.conf")
        _ = write_config_fixture(config / "user_zone.conf")
        binaries = self.root / "bin"
        binaries.mkdir()
        self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(config),
                                                 "GIT_ALLOW_PROTOCOL": "file",
                                                 "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}"}))
        other_host = staff_remote.other_machine()
        claude = self.root / ".claude"
        claude.mkdir(exist_ok=True)
        (claude / "scripts").symlink_to(Path(__file__).resolve().parents[1], target_is_directory=True)
        ssh = binaries / "ssh"
        _ = ssh.write_text("#!/bin/sh\n"
                           + f'[ "$1" = -o ] && [ "$2" = BatchMode=yes ] && [ "$3" = {other_host} ] || exit 255\n'
                           + f'case "$4" in {shlex.quote(shlex.join(("cat", str(doc))))}|*" symbolic-ref --quiet HEAD")\n'
                           + '    exec sh -c "$4" ;;\n'
                           + '    *) exit 255 ;;\nesac\n')
        ssh.chmod(0o755)

        def attempt(checkout: Path, worktree: Path, script: str, *arguments: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["bash", str(self.scripts / script), str(worktree), *arguments], cwd=checkout,
                                  pass_fds=self.command_fds, timeout=TEST_HANG_GUARD_SECS,
                                  capture_output=True, text=True, check=False)

        pattern = ("for-each-ref", "--format=%(refname) %(objectname) %(symref)")
        protected_repos = (repo, origin, other_origin)
        protected_refs = tuple(git(folder, *pattern) for folder in protected_repos)
        self.assertNotIn("refs/remotes/origin/HEAD", protected_refs[0])
        staff_file = self.root / "staff.json"
        self.enterContext(patch.dict(os.environ, interpreter_cache_environment(self.root / "cache")))
        _ = os.environ.pop("CLAUDE_PYTHON", None)
        for index, (case, confirmed, refusal) in enumerate(cases):
            if index == 1:
                # Keep the first complete case on the real interpreter.
                self.start_worktree_server()
            with self.subTest(case=case, confirmed=confirmed), ExitStack() as restore:
                _ = restore.callback(staff_file.write_bytes, staff_file.read_bytes())
                _ = restore.callback(doc.write_bytes, doc.read_bytes())
                config = repo / ".git/config"
                _ = restore.callback(config.write_bytes, config.read_bytes())
                upstream = other_origin if case == "unrelated repository with the same origin ref" else origin
                host = other_host if upstream == other_origin or case == "unresolved enrolled registration" else local
                location = staff.WrappedDoc(host, doc) if case == "wrapped registration" else staff.LiveDoc(host, doc)
                _ = staff.set_doc(owner.id, location)
                unresolved_id = ""
                if case == "unresolved registration":
                    unresolved = detached / "production.md"
                    _ = unresolved.write_text("# Unresolved registration\n")
                    unresolved_id = str(fixture_member("showrunner", name="unresolved", doc=staff.LiveDoc(local, unresolved)).id)
                    retained_doc = repo / "retained.md"
                    _ = retained_doc.write_text("# Wrapped production\n")
                    _ = staff.set_doc(owner.id, staff.WrappedDoc(local, retained_doc))
                if case == "unresolved enrolled registration":
                    enrolled_document(doc, self.root / "missing-integration")
                    unresolved_id = str(owner.id)
                if case == "local worktree":
                    checkout, worktree = repo, tree
                else:
                    checkout, worktree = self.root / f"clone-{index}", self.root / f"tree-{index}"
                    _ = git(self.root, "clone", "-q", upstream.as_uri(), str(checkout))
                    _ = git(checkout, "worktree", "add", "-qb", "integration", str(worktree), "origin/integration")
                    if case == "different basenames":
                        _ = git(checkout, "remote", "set-url", "--push", "origin", str(alias))
                    if case == "HTTPS and SSH access":
                        _ = git(repo, "remote", "set-url", "--push", "origin", f"https://candidate{origin}")
                    if case in ("file and SSH access", "HTTPS and SSH access"):
                        _ = git(checkout, "remote", "set-url", "--push", "origin", f"ssh://candidate{origin}")
                staff_bytes = staff_file.read_bytes()
                protected_preview = ""
                if refusal and confirmed:
                    _ = staff.set_doc(owner.id, staff.WrappedDoc(local, doc))
                    protected_preview = self.confirmed_preview(checkout, worktree)
                    _ = staff_file.write_bytes(staff_bytes)
                if case == "missing staff record":
                    staff_file.unlink()
                refs_before_validation = git(checkout, *pattern)
                validation = attempt(checkout, worktree, "worktree_delete_validation.sh")
                self.assertEqual(git(checkout, *pattern), refs_before_validation)
                kept = bool(refusal)
                self.assertEqual(validation.returncode, int(kept), validation.stdout + validation.stderr)
                options = [protected_preview] if protected_preview else []
                if not kept:
                    fields = cast(dict[str, object], json.loads(validation.stdout))
                    preview_id = cast(str, fields["preview_id"])
                    options.append(preview_id)
                    if confirmed:
                        self.confirm(checkout, preview_id)
                    else:
                        options.append("--automatic")
                nonces = {path: path.read_bytes() for path in self.nonce_dir.glob("*")}
                result = attempt(checkout, worktree, "perform_deletion.sh", "integration", *options)
                self.assertEqual(result.returncode, int(kept), result.stdout + result.stderr)
                self.assertTrue(worktree.is_dir())
                if refusal:
                    self.assertIn(refusal, validation.stdout)
                    self.assertIn(refusal, result.stderr)
                    self.assertEqual({path: path.read_bytes() for path in self.nonce_dir.glob("*")}, nonces)
                    self.assertIn("refs/heads/integration", git(checkout, "show-ref"))
                else:
                    self.assertIn('"keep_origin": true', validation.stdout)
                    self.assertIn('"has_remote_branch": false', validation.stdout)
                    self.assertIn('"cleanup": true', validation.stdout)
                    self.assertIn("Kept origin ref refs/heads/integration", result.stdout)
                    if unresolved_id:
                        self.assertIn(unresolved_id, result.stdout)
                    self.assertIn("refs/heads/integration", git(checkout, "show-ref"))
                self.assertEqual(tuple(git(folder, *pattern) for folder in protected_repos), protected_refs)



if __name__ == "__main__":
    _ = unittest.main()
