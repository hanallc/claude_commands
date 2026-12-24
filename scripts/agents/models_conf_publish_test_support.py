"""Shared fixtures for models conf publish tests."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import ClassVar, Literal, override
from unittest import mock
import configparser
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

from scripts.lib import live_settings, models_registry, registry_rows
from scripts.lib.in_process_test_support import call_main
from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import ExactRows, registry_text, write_registry


AGENTS = Path(__file__).resolve().parent


REPO = AGENTS.parents[1]


GIT = shutil.which("git") or "git"


PUBLISH_WAITING_ROWS = """import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts.lib import live_settings
live_settings.publish(Path.cwd(), wait=True)
"""


def publish_waiting_rows() -> None:
    """The work of PUBLISH_WAITING_ROWS in the test process."""
    _ = live_settings.publish(Path.cwd(), wait=True)


def save_worker_profile() -> int:
    """Apply the default role edit and report store errors as the registry command does."""
    # A new interpreter resolves DEFAULT_PATH from the fixture home.
    with mock.patch.object(models_registry, "DEFAULT_PATH", Path.home() / ".claude/config/models.conf"):
        try:
            base = models_registry.edit_base(os.environ)
            edit = registry_rows.RowChange("roles", "worker.implement.model", "worker.implement.model=codex:gpt-b:max")
            changes = models_registry.role_profile_changes(base.text, [edit])
            after = registry_rows.replay(base.text, changes, False)
            _ = models_registry.store_registry(base.path, base.text, after, "Save the fixture worker profile")
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            print(f"ERROR: {error}", file=sys.stderr)
            return 1
    return 0


def print_publish_pending() -> None:
    """The work of the publish_pending program in the test process.

    A new interpreter reads DEFAULT_PATH from the HOME of its environment, so the call reads it the same way.
    """
    with mock.patch.object(models_registry, "DEFAULT_PATH", Path("~/.claude/config/models.conf").expanduser()):
        print(models_registry.publish_pending(models_registry.registry_path()))


LIVE_REGISTRY = Path.home() / ".claude/config/models.conf"


DEFAULTS = registry_text({
    'codex.agents': ExactRows({'gpt-a': 'low,high,max', 'gpt-b': 'low,high,max'}),
    "roles": {
        "worker": "codex:gpt-a:high, claude:opus:high",
        "worker.implement": "codex:gpt-a:high, claude:opus:high",
        "worker.review": "codex:gpt-a:high, claude:opus:xhigh",
        "unit": "claude:opus:high",
        "showrunner": "claude:opus:high",
        "designer": "codex:gpt-a:high",
        "design_reviewer": "codex:gpt-a:high",
    },
    'service_tiers': {'worker': 'default'},
})


def require_isolated_registry(environment: dict[str, str]) -> None:
    configured = models_registry.registry_path(environment).resolve()
    if configured == LIVE_REGISTRY.resolve() and environment.get("MODELS_CONFIG_PUBLISH") != "0":
        raise AssertionError(f"test refused to publish the live registry: {configured}; set MODELS_CONFIG_PUBLISH=0")


def prepare_catalog(root: Path, environment: dict[str, str]) -> None:
    binaries = root / "catalog-bin"
    binaries.mkdir()
    claude = binaries / "claude"
    _ = claude.write_text("#!/bin/sh\nprintf '%s\\n' 'Usage: claude --help'\n")
    claude.chmod(0o755)
    environment["PATH"] = str(binaries) + os.pathsep + environment["PATH"]
    _ = Path(environment["CODEX_CONFIG_FILE"]).write_text('model = "gpt-a"\n')
    _ = Path(environment["CODEX_MODELS_CACHE_FILE"]).write_text(
        '{"models":[{"slug":"gpt-a","visibility":"list",'
        + '"supported_reasoning_levels":[{"effort":"high"},{"effort":"xhigh"}]},'
        + '{"slug":"gpt-new","visibility":"list","supported_reasoning_levels":[{"effort":"high"}]}]}')


class RegistryFixture(unittest.TestCase):
    root: Path = Path()
    home: Path = Path()
    registry: Path = Path()
    command_directory: Path = REPO
    environment: dict[str, str] = {}

    def set_up_registry(self, relative_path: str, *, publishing: bool = False) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="agents-registry-")))
        self.home = self.root / "home"
        self.home.mkdir()
        self.registry = self.root / relative_path
        self.registry.parent.mkdir(parents=True, exist_ok=True)
        _ = write_registry(self.registry, base_text=DEFAULTS)
        self.environment = {**os.environ, **interpreter_cache_environment(self.root / "cache"), "HOME": str(self.home),
                            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"), "CONF_DIR": str(self.registry.parent),
                            "MODELS_CONFIG_PUBLISH": "1" if publishing else "0",
                            "MODELS_CONFIG_TIER_ONLY": "1", "CODEX_CONFIG_FILE": str(self.root / "codex.toml"),
                            "CODEX_MODELS_CACHE_FILE": str(self.root / "models.json"),
                            "CODEX_CATALOG_SYNC_STATE_FILE": str(self.root / "catalog-state"),
                            "PYTHONPATH": str(REPO / "scripts/lib/python_startup"), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                            "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_NAME": "Registry Test",
                            "GIT_AUTHOR_EMAIL": "registry@example.invalid", "GIT_COMMITTER_NAME": "Registry Test",
                            "GIT_COMMITTER_EMAIL": "registry@example.invalid"}
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG", "GIT_CONFIG_COUNT"):
            _ = self.environment.pop(key, None)

    def command(self, *arguments: str, cwd: Path | None = None,
                input_text: str | None = None) -> subprocess.CompletedProcess[str]:
        self.assert_isolated_registry()
        return subprocess.run(arguments, cwd=cwd or self.command_directory, env=self.environment, text=True,
                              input=input_text, capture_output=True, check=False, timeout=TEST_HANG_GUARD_SECS)

    def in_process(self, main: Callable[[], object]) -> subprocess.CompletedProcess[str]:
        """Run the work of a `python -c` program in the test process, with the folder and environment of command."""
        self.assert_isolated_registry()
        return call_main(main, ["-c", str(REPO)], env=self.environment, cwd=self.command_directory)

    def assert_isolated_registry(self) -> None:
        require_isolated_registry(self.environment)
        configured = models_registry.registry_path(self.environment).resolve()
        self.assertTrue(configured.is_relative_to(self.root), "registry fixture escaped its temporary folder")

    def bash(self, operation: str, *arguments: str) -> subprocess.CompletedProcess[str]:
        return self.command("bash", "-c", 'source "$1"; shift; ' + operation,
                            "registry-test", str(AGENTS / "models_config.sh"), *arguments)

    def value(self, section: str, key: str) -> str:
        parser = configparser.ConfigParser(inline_comment_prefixes=("#",))
        _ = parser.read(self.registry)
        return parser[section][key]

    def assert_ok(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class RegistryPublishingFixture(RegistryFixture):
    checkout: Path = Path()
    competitor: Path = Path()
    remote: Path = Path()
    initial: ClassVar[str]
    publication_root: ClassVar[Path]
    publication_seed: ClassVar[Path]
    publication_environment: ClassVar[dict[str, str]]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        builder = cls(methodName="runTest")
        cls.addClassCleanup(builder.doCleanups)
        cls.initial = builder.build_publication_fixture()
        cls.publication_root = builder.root
        cls.publication_environment = dict(builder.environment)
        seed_root = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="agents-publication-seed-")))
        cls.publication_seed = seed_root / "case"
        _ = shutil.copytree(builder.root, cls.publication_seed, symlinks=True)
        shutil.rmtree(builder.root)

    @override
    def setUp(self) -> None:
        self.root: Path = self.publication_root
        self.addCleanup(shutil.rmtree, self.root)
        _ = shutil.copytree(self.publication_seed, self.root, symlinks=True)
        self.home: Path = self.root / "home"
        self.registry: Path = self.home / ".claude/config/models.conf"
        self.checkout = self.home / ".claude"
        self.command_directory: Path = self.checkout
        self.competitor = self.root / "competitor"
        self.remote = self.root / "origin.git"
        self.environment: dict[str, str] = dict(self.publication_environment)
        refreshed = self.command(GIT, "update-index", "--refresh")
        self.assertEqual(refreshed.returncode, 1, refreshed.stdout + refreshed.stderr)
        _ = self.git("update-index", "--refresh", cwd=self.competitor)

    def build_publication_fixture(self) -> str:
        self.set_up_registry("home/.claude/config/models.conf", publishing=True)
        self.checkout = self.home / ".claude"
        self.command_directory = self.checkout
        self.competitor = self.root / "competitor"
        self.remote = self.root / "origin.git"
        _ = (self.checkout / "dirty.txt").write_text("committed dirty base\n")
        _ = (self.checkout / "staged.txt").write_text("committed staged base\n")
        _ = self.git("init", "--bare", "--initial-branch=main", str(self.remote), cwd=self.root)
        _ = self.git("init", "--initial-branch=main")
        _ = self.git("add", "config/models.conf", "dirty.txt", "staged.txt")
        _ = self.git("commit", "-m", "fixture")
        _ = self.git("remote", "add", "origin", str(self.remote))
        _ = self.git("push", "--set-upstream", "origin", "main")
        _ = self.git("clone", str(self.remote), str(self.competitor), cwd=self.root)
        initial = self.git("rev-parse", "HEAD").strip()
        _ = (self.checkout / "dirty.txt").write_text("uncommitted dirty edit\n")
        _ = (self.checkout / "staged.txt").write_text("staged user edit\n")
        _ = self.git("add", "staged.txt")
        _ = (self.checkout / "staged.txt").write_text("staged user edit plus unstaged edit\n")
        return initial

    def git(self, *arguments: str, cwd: Path | None = None) -> str:
        result = self.command(GIT, *arguments, cwd=cwd)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def edit(self, operation: str = "") -> subprocess.CompletedProcess[str]:
        return self.bash(operation) if operation else self.in_process(save_worker_profile)

    def dirty_state(self) -> tuple[str, str, str]:
        return (self.git("diff", "--", "dirty.txt", "staged.txt"),
                self.git("diff", "--cached", "--", "dirty.txt", "staged.txt"),
                self.git("ls-files", "--stage", "dirty.txt", "staged.txt"))

    def assert_live_only(self, before: bytes) -> None:
        """A refused publication keeps the edited row live and changes no other row."""
        edits = registry_rows.changes(before.decode(), self.registry.read_text())
        self.assertEqual([(edit.key, edit.replacement) for edit in edits], [("worker.implement", "worker.implement=codex:gpt-b:max, claude:opus:high")])

    def assert_published(self, before: tuple[str, str, str], expected: str = "worker.implement=codex:gpt-b:max, claude:opus:high") -> None:
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.git("rev-parse", "origin/main").strip())
        self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main").strip(),
                         self.git("rev-parse", "HEAD").strip())
        self.assertEqual(self.git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines(),
                         ["config/models.conf"])
        self.assertTrue(self.git("log", "-1", "--format=%s").startswith("config(models): "))
        self.assertIn(expected, self.registry.read_text())
        self.assertEqual(self.dirty_state(), before)
        self.assertFalse(self.registry.with_name("agents.local.conf").exists())

    def assert_writer_publishes(self, operation: str, expected: str) -> None:
        before = self.dirty_state()
        result = self.edit(operation)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_published(before, expected)
        self.assertEqual(self.git("rev-list", "--count", f"{self.initial}..HEAD").strip(), "1")

    def publish_pending(self, *, started: bool = False) -> str:
        program = ("from scripts.lib import models_registry; "
                   + "print(models_registry.publish_pending(models_registry.registry_path()))")
        result = (self.command(sys.executable, "-c", program) if started
                  else self.in_process(print_publish_pending))
        self.assert_ok(result)
        return result.stdout.strip()

    def assert_obstructed_fast_forward_is_refused(self, obstruction: str, *, accepted_push: bool,
                                                directory_obstruction: bool = False) -> None:
        if accepted_push:
            program = '''
from scripts.lib import land_main, models_registry
land = land_main.land
def interrupted(*arguments, **keywords):
    _ = land(*arguments, **keywords)
    raise SystemExit(17)
land_main.land = interrupted
p = models_registry.registry_path()
text = p.read_text()
models_registry.store_registry(p, text, text.replace('worker.implement=codex:gpt-a:high, claude:opus:high', 'worker.implement=codex:gpt-b:max, claude:opus:high'), 'row edit')
'''
            interrupted = self.command(sys.executable, "-c", program)
            self.assertEqual(interrupted.returncode, 17, interrupted.stdout + interrupted.stderr)
            self.assertIn("worker.implement=codex:gpt-b:max, claude:opus:high", self.git("--git-dir", str(self.remote), "show", "main:config/models.conf"))
            self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.initial)
            _ = self.git("pull", "--ff-only", "origin", "main", cwd=self.competitor)

        remote_registry = self.competitor / "config/models.conf"
        _ = remote_registry.write_text(remote_registry.read_text().replace("worker.review=codex:gpt-a:high, claude:opus:xhigh", "worker.review=codex:gpt-b:low, claude:opus:xhigh"))
        local_obstruction = self.checkout / obstruction
        if obstruction != "dirty.txt":
            if directory_obstruction:
                local_obstruction = local_obstruction / "local-work.txt"
            local_obstruction.parent.mkdir(parents=True, exist_ok=True)
            _ = local_obstruction.write_text("untracked local work\n")
        remote_obstruction = self.competitor / obstruction
        remote_obstruction.parent.mkdir(parents=True, exist_ok=True)
        _ = remote_obstruction.write_text("peer work\n")
        _ = self.git("add", "config/models.conf", obstruction, cwd=self.competitor)
        _ = self.git("commit", "-m", "peer registry and file changes", cwd=self.competitor)
        _ = self.git("push", "origin", "main", cwd=self.competitor)

        head = self.git("rev-parse", "HEAD")
        index = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "index").strip())
        registry_bytes, index_bytes = self.registry.read_bytes(), index.read_bytes()
        obstruction_bytes = local_obstruction.read_bytes()
        refused = self.edit()
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("the rows are live; main does not have them yet: registry publication refused",
                      refused.stdout + refused.stderr)
        if accepted_push:
            # The interrupted edit already wrote the row live.
            self.assertEqual(self.registry.read_bytes(), registry_bytes)
        else:
            self.assert_live_only(registry_bytes)
        self.assertEqual(index.read_bytes(), index_bytes)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(local_obstruction.read_bytes(), obstruction_bytes)

    def commit_local_work(self) -> str:
        local_file = self.checkout / "local-commit.txt"
        _ = local_file.write_text("local history\n")
        _ = self.git("add", "local-commit.txt")
        _ = self.git("commit", "--only", "-m", "local work", "--", "local-commit.txt")
        return self.git("rev-parse", "HEAD").strip()

    def assert_unfinished_merge_is_refused(self, *, ahead: bool, unmerged: bool,
                                          merge_head_present: bool = True) -> None:
        if ahead:
            _ = self.commit_local_work()
        merge_head = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD").strip())
        if merge_head_present:
            _ = merge_head.write_text(self.initial + "\n")
        blob = self.git("rev-parse", "HEAD:dirty.txt").strip()
        merge_file = self.checkout / "merge-work.txt"
        _ = merge_file.write_text("resolved local work\n")
        if unmerged:
            result = self.command(GIT, "update-index", "--index-info",
                                  input_text="".join(f"100644 {blob} {stage}\tmerge-work.txt\n" for stage in (1, 2, 3)))
            self.assert_ok(result)
        else:
            _ = self.git("add", "merge-work.txt")
        index = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "index").strip())
        registry_bytes, index_bytes = self.registry.read_bytes(), index.read_bytes()
        head, remote = self.git("rev-parse", "HEAD"), self.git("--git-dir", str(self.remote), "rev-parse", "main")
        merge_bytes = merge_head.read_bytes() if merge_head_present else b""
        unmerged_entries = self.git("ls-files", "--unmerged")

        refused = self.edit()

        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("the rows are live; main does not have them yet: registry publication refused",
                      refused.stdout + refused.stderr)
        self.assert_live_only(registry_bytes)
        self.assertEqual(index.read_bytes(), index_bytes)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main"), remote)
        self.assertEqual(merge_head.exists(), merge_head_present)
        if merge_head_present:
            self.assertEqual(merge_head.read_bytes(), merge_bytes)
        self.assertEqual(self.git("ls-files", "--unmerged"), unmerged_entries)
        self.assertEqual(merge_file.read_text(), "resolved local work\n")

    def install_push_race(self, *, always_refuse: bool, obstruction: str = "",
                          unfinished_merge: bool = False,
                          accepted_merge: Literal["none", "merge_head", "unmerged_index"] = "none") -> Path:
        binaries = self.root / "bin"
        binaries.mkdir()
        count = self.root / "push-count"
        wrapper = binaries / "git-push-race.py"
        _ = wrapper.write_text('''#!/usr/bin/env python3
import os
import pathlib
import shutil
import subprocess
import sys
arguments = sys.argv[1:]
real = os.environ["TEST_REAL_GIT"]
def start_merge(git_dir, unmerged=False):
    if unmerged:
        blob = subprocess.check_output([real, "rev-parse", "HEAD:dirty.txt"], text=True).strip()
        entries = "".join(f"100644 {blob} {stage}\\tmerge-work.txt\\n" for stage in (1, 2, 3))
        subprocess.run([real, "update-index", "--index-info"], input=entries, text=True, check=True)
    else:
        head = subprocess.check_output([real, "rev-parse", "HEAD"], text=True)
        (git_dir / "MERGE_HEAD").write_text(head)
def snapshot_state(name, git_dir, counter):
    snapshot = counter.parent / name
    snapshot.mkdir()
    shutil.copyfile("config/models.conf", snapshot / "models.conf")
    shutil.copyfile(git_dir / "index", snapshot / "index")
    (snapshot / "HEAD").write_bytes(subprocess.check_output([real, "rev-parse", "HEAD"]))
def advance_peer(accepted=False):
    peer = pathlib.Path(os.environ["TEST_COMPETITOR"])
    if accepted:
        subprocess.run([real, "pull", "--ff-only", "origin", "main"], cwd=peer, check=True, capture_output=True)
    registry = peer / "config/models.conf"
    text = registry.read_text()
    if accepted:
        text = text.replace("worker.implement=codex:gpt-b:max, claude:opus:high", "worker.implement=codex:gpt-a:low, claude:opus:high")
    else:
        text = text.replace("worker.implement=codex:gpt-a:high, claude:opus:high", "worker.implement=codex:gpt-a:low, claude:opus:high").replace("worker.review=codex:gpt-a:high, claude:opus:xhigh", "worker.review=codex:gpt-b:low, claude:opus:xhigh")
    registry.write_text(text)
    paths = ["config/models.conf"]
    obstruction = os.environ["TEST_OBSTRUCTION"]
    if obstruction:
        (peer / obstruction).write_text("peer work\\n")
        paths.append(obstruction)
    subject = "config(models): later peer edit" if accepted else "concurrent row edits"
    for command in (["add", *paths], ["commit", "-m", subject], ["push", "origin", "main"]):
        subprocess.run([real, *command], cwd=peer, check=True, capture_output=True)
if "push" in arguments:
    counter = pathlib.Path(os.environ["TEST_PUSH_COUNT"])
    attempt = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(attempt))
    if attempt == 1:
        git_dir = pathlib.Path(subprocess.check_output([real, "rev-parse", "--absolute-git-dir"], text=True).strip())
        accepted_merge = os.environ["TEST_ACCEPTED_MERGE"]
        if accepted_merge != "none":
            subprocess.run([real, *arguments], check=True)
            start_merge(git_dir, unmerged=accepted_merge == "unmerged_index")
            snapshot_state("after-push", git_dir, counter)
            sys.exit(0)
        if os.environ["TEST_UNFINISHED_MERGE"] == "1":
            start_merge(git_dir)
        snapshot_state("before-retry", git_dir, counter)
    if os.environ.get("TEST_LOSE_ACK") == "1":
        result = subprocess.run([real, *arguments], check=False)
        if result.returncode == 0 and os.environ.get("TEST_ADVANCE_ACCEPTED") == "1":
            advance_peer(accepted=True)
        sys.exit(result.returncode or 1)
    if os.environ["TEST_REJECT_ALL"] == "1":
        print("! [rejected] main -> main (test remote refused push)", file=sys.stderr)
        sys.exit(1)
    if attempt == 1:
        advance_peer()
os.execv(real, [real, *arguments])
''')
        wrapper.chmod(0o755)
        # Only a push needs the race, so the other git calls start no Python process.
        stand_in = binaries / "git"
        _ = stand_in.write_text('#!/bin/bash\nfor argument in "$@"; do\n'
                                + f'  [[ "$argument" == push ]] && exec python3 {shlex.quote(str(wrapper))} "$@"\n'
                                + 'done\nexec "$TEST_REAL_GIT" "$@"\n')
        stand_in.chmod(0o755)
        self.environment.update(PATH=str(binaries) + os.pathsep + self.environment["PATH"],
                                TEST_REAL_GIT=GIT, TEST_PUSH_COUNT=str(count),
                                TEST_COMPETITOR=str(self.competitor), TEST_REJECT_ALL="1" if always_refuse else "0",
                                TEST_OBSTRUCTION=obstruction, TEST_UNFINISHED_MERGE="1" if unfinished_merge else "0",
                                TEST_ACCEPTED_MERGE=accepted_merge)
        return count

    def assert_accepted_push_preserves_local_merge(self, *, unmerged: bool) -> None:
        count = self.install_push_race(always_refuse=False,
                                       accepted_merge="unmerged_index" if unmerged else "merge_head")

        refused = self.edit()

        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn(f"{self.registry} is shared, but local reconciliation failed", refused.stderr)
        self.assertNotIn("registry publication refused", refused.stderr)
        self.assertEqual(count.read_text(), "1")
        snapshot = self.root / "after-push"
        index = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "index").strip())
        self.assertEqual(self.registry.read_bytes(), (snapshot / "models.conf").read_bytes())
        self.assertEqual(index.read_bytes(), (snapshot / "index").read_bytes())
        head = (snapshot / "HEAD").read_text()
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        remote = self.git("--git-dir", str(self.remote), "rev-parse", "main").strip()
        self.assertNotEqual(remote, head.strip())
        self.assertEqual(self.git("rev-parse", f"{remote}^"), head)
        self.assertEqual(self.git("diff-tree", "--no-commit-id", "--name-only", "-r", remote).splitlines(),
                         ["config/models.conf"])
        self.assertEqual(self.git("show", f"{remote}:config/models.conf").encode(),
                         (snapshot / "models.conf").read_bytes())
        self.assertIn("worker.implement=codex:gpt-b:max, claude:opus:high", self.git("show", f"{remote}:config/models.conf"))
        merge_head = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD").strip())
        self.assertEqual(merge_head.exists(), not unmerged)
        if unmerged:
            self.assertIn("merge-work.txt", self.git("ls-files", "--unmerged"))
        else:
            self.assertEqual(merge_head.read_text(), head)

    def assert_retry_refuses_before_rewriting(self, *, obstruction: str = "", unfinished_merge: bool = False,
                                            accepted: bool = False) -> None:
        if obstruction == "untracked.txt":
            _ = (self.checkout / obstruction).write_text("untracked local work\n")
        count = self.install_push_race(always_refuse=False, obstruction=obstruction,
                                       unfinished_merge=unfinished_merge)
        if accepted:
            self.environment.update(TEST_LOSE_ACK="1", TEST_ADVANCE_ACCEPTED="1")
        obstruction_bytes = (self.checkout / obstruction).read_bytes() if obstruction else b""
        head = self.git("rev-parse", "HEAD")

        refused = self.edit()

        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertEqual(count.read_text(), "1", refused.stdout + refused.stderr)
        expected = "is shared, but local reconciliation failed" if accepted else "is edited but not shared"
        self.assertIn(expected, refused.stdout + refused.stderr)
        self.assertNotIn("registry publication refused", refused.stdout + refused.stderr)
        snapshot = self.root / "before-retry"
        index = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "index").strip())
        self.assertEqual(self.registry.read_bytes(), (snapshot / "models.conf").read_bytes())
        self.assertEqual(index.read_bytes(), (snapshot / "index").read_bytes())
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", "main"),
                         self.git("rev-parse", "HEAD", cwd=self.competitor))
        if obstruction:
            self.assertEqual((self.checkout / obstruction).read_bytes(), obstruction_bytes)
        if unfinished_merge:
            merge_head = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD").strip())
            self.assertEqual(merge_head.read_text(), head)
