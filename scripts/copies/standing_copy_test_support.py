"""Shared fixtures for copies."""
from __future__ import annotations
from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import (
    AbstractContextManager, ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout,
)
import io
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from typing import ClassVar, TextIO, cast, override
from unittest import mock
from scripts.agents import detached_runs
from scripts.copies import copies
from scripts.build_queue import admission_client, admission_records as records, first_step
from scripts.lib.git_test_support import NO_DETACHED_MAINTENANCE
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.accounts import accounts
from scripts.direct import recorder_state
from scripts.lib import build_folders, conf, copy_record, git_files, nix_env, scratch
from scripts.lib.build_copies_test_support import private_copy_config
from scripts.lib.fork_test_support import ForkChild, ForkChildren
from scripts.lint import tmp_sweep
from scripts.lint.memory_test_support import ADMISSION_CONFIG_FIXTURE, write_config_fixture
from textwrap import dedent
from scripts.mac_test import offload
from scripts.lib.cargo_output_test_support import fake_cargo_output_roots
from scripts.production.cli_fixture import ImmutableGitSeed, invoke_cli
from scripts.production import delivery_store, staff
from scripts.production.staff_test_support import isolated_staff_file, fixture_member


SSH_SOURCE_TRUST = copies.SshSourceTrust(trusted_caller=offload.trusted_linux_source, trusted_root=nix_env.trusted_root,
                                        registered_worktree=nix_env.registered_worktree)


def hold_clone_leases(root: Path, owner: str, session: str, names: tuple[str, ...], ready: int, release: int) -> int:
    """Take real folder leases, report their paths, and hold them until the release input closes."""
    with ExitStack() as leases:
        paths: list[str] = []
        for name in names:
            if Path(name).is_absolute():
                checkout = Path(name)
                spec = build_folders.BuildFolderSpec(kind="legacy-stable", parent=checkout.parent,
                                                     suffix_length=0, purpose=checkout.name, owner=owner)
                path = leases.enter_context(build_folders.leased_build_folder(spec))
            else:
                spec = build_folders.BuildFolderSpec(kind="legacy-unique", parent=root, suffix_length=0,
                                                     suffix=copies.clone_owner_prefix(owner) + name, owner=owner)
                path = leases.enter_context(build_folders.leased_build_folder(spec))
                scratch.write_record(path, "gate:previous", time.time())
                copies.register_scratch_clone(path, copies.CloneSource.UNAPPROVED, owner=owner,
                                              repository="origin", session=session)
                copies.mark_mirror(path, owner, "origin", session)
                copies.record_clone_setup_lease(path)
            paths.append(str(path))
        with os.fdopen(ready, "w", encoding="utf-8") as output:
            print(json.dumps(paths), file=output, flush=True)
        with os.fdopen(release, encoding="utf-8") as stop:
            _ = stop.read(1)
    return 0


class LeaseMaker:
    """A forked lease maker with the input, output and wait of a Popen."""

    def __init__(self, child: ForkChild, stdin: TextIO, stdout: TextIO) -> None:
        self.child: ForkChild = child
        self.stdin: TextIO | None = stdin
        self.stdout: TextIO | None = stdout

    def wait(self, timeout: float) -> int:
        result = self.child.result(timeout)
        _ = sys.stderr.write(result.stderr)
        return result.returncode


class StandingCopyFixture(unittest.TestCase):
    fixture_root: ClassVar[Path]
    fixture_seed: ClassVar[Path]
    copy_environment: ClassVar[Mapping[str, str]]
    base: Path = Path()
    source: Path = Path()
    gates: Path = Path()
    configuration: Path = Path()
    settings: dict[str, str] = {}
    head: str = ""
    published: str = ""
    owner_id: str = ""

    @classmethod
    @override
    def setUpClass(cls) -> None:
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="copies-fixture-"))).resolve()
        home = root / "home"
        home.mkdir()
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith("GIT_") and key != "UNIT_RUN_DIR"}
        environment.update({
            "HOME": str(home), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", **NO_DETACHED_MAINTENANCE,
            "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_NAME": "Gate Tests",
            "GIT_AUTHOR_EMAIL": "gate-tests@example.invalid", "GIT_COMMITTER_NAME": "Gate Tests",
            "GIT_COMMITTER_EMAIL": "gate-tests@example.invalid",
        })
        with mock.patch.dict(os.environ, environment, clear=True):
            source_seed = ImmutableGitSeed.create(
                root / "source-seed", "main", "Gate Tests", "gate-tests@example.invalid",
                {"Cargo.toml": "[workspace]\n", "tracked.txt": "published\n", "stable.txt": "unchanged\n",
                 ".gitignore": "target/\nignored.txt\n"},
            )
            builder = cls()
            _ = builder.git(source_seed.origin, "remote", "add", "origin", "https://example.invalid/checkout.git")
            cls.published = builder.git(source_seed.checkout, "rev-parse", "HEAD")
            _ = (source_seed.checkout / "tracked.txt").write_text("source HEAD\n")
            _ = builder.git(source_seed.checkout, "commit", "-qam", "unpushed source commit")
            cls.head = builder.git(source_seed.checkout, "rev-parse", "HEAD")

        cls.fixture_root = root / "case"
        cls.fixture_seed = root / "fixture-seed"
        cls.copy_environment = cls.build_fixture(cls.fixture_root)
        source_seed.copy_to(cls.fixture_root / "checkout", cls.fixture_root / "origin.git")
        _ = cls.fixture_root.rename(cls.fixture_seed)

    @staticmethod
    def build_fixture(base: Path) -> Mapping[str, str]:
        base.mkdir(mode=0o700)
        (base / "temporary").mkdir()
        copy_configuration = private_copy_config(base)
        configuration = Path(copy_configuration.environment["CONF_DIR"])
        home = base / "home"
        home.mkdir()
        _ = write_config_fixture(copy_configuration.settings, """\
locks.probe_wait_seconds=0.25
locks.probe_retry_seconds=1
names.repository_key_length=8
names.suffix_characters=abcdefghijklmnopqrstuvwxyz0123456789_
names.suffix_length=8
patterns.legacy-stable={purpose}
patterns.legacy-unique={purpose}{suffix}
patterns.scratch={purpose}-{suffix}
patterns.standing={repository}/{owner}-gate{suffix}
patterns.target={purpose}
patterns.tool={purpose}{suffix}
prefixes.admit-sock=admit-sock-
prefixes.copies-index=copies-index-
roots.temporary=${TMPDIR}/builds
""" + f"roots.system={base}\nroots.scratch={base / 'scratch'}\n"
            + f"roots.scratch.{conf.local_host_key_name()}={base / 'scratch'}\n")
        _ = write_config_fixture(configuration / "scratch.conf", f"""\
default_life_seconds=86400
record_lock_attempts=3
repo_depth=3
repo_skip=target node_modules .git
suffix_length=6
""")
        _ = write_config_fixture(configuration / "nix_env.conf", """\
command_timeout_seconds=600
trusted_home_folders=rust worktrees
trusted_home_prefix=.claude
""")
        _ = write_config_fixture(configuration / "lint.conf", "sweep_max_tree_depth=3\n")
        _ = write_config_fixture(configuration / "build_steps.conf", "names.integrate=integrate\n")
        _ = write_config_fixture(configuration / "build_targets.conf",
            "lanes.claude-aws.claude_commands=16\nlanes.natedev.hana.gpu_tests=2\n")
        _ = (configuration / "build_admission.conf").write_text("""\
# whole: 0..100
agent_swap_share_percent=20
# whole: 0..50
peak_history_share_percent=10
# whole: 1..
peak_hold_seconds.merge-gate=180
# whole: 1..
peak_hold_seconds.targeted-test=180
# range: 5e-324..1.6742321987285425e299
program_first_peak_gib.targeted-test=4
# range: 0..
progress_profile_sweep_seconds=0.05
# whole: 1..86400
remote_start_hold_seconds=1200
# range: 5e-324..
source_check_seconds=1
""" + ADMISSION_CONFIG_FIXTURE.read_text())
        return copy_configuration.environment

    @override
    def setUp(self) -> None:
        _ = self.enterContext(fake_cargo_output_roots(children=True))
        self.base = self.fixture_root
        self.base.mkdir(mode=0o700)
        self.addCleanup(shutil.rmtree, self.base)
        # The configuration and Git remote name this path. Each test gets private files.
        _ = subprocess.run(["cp", "-a", "--", f"{self.fixture_seed}/.", str(self.base)], check=True)
        temporary = self.base / "temporary"
        _ = self.enterContext(mock.patch.object(tempfile, "tempdir", str(temporary)))
        if sys.platform == "linux":
            proc = self.base / "copy-proc"
            proc.mkdir()
            _ = self.enterContext(mock.patch.object(tmp_sweep, "PROC_DIR", str(proc)))
        home = self.base / "home"
        self.configuration = Path(self.copy_environment["CONF_DIR"]) / "copies.conf"
        self.settings = {"owner.verify": "verify",
                         "remote_registry": str(self.base / "remote-mirrors"),
                         "git_timeout_seconds": "10",
                         "guard_timeout_seconds": "10", "guard_choice_limit": "32"}
        self.write_config(self.settings)
        # The test's gates lease their own Cargo cache.
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith(("GIT_", "COPIES_STEP_")) and key not in (
                           "UNIT_RUN_DIR", "UNIT_DETACHED_RECORD", "CARGO_BUILD_BUILD_DIR", "CARGO_TARGET_DIR", "COPIES_RUN_PID",
                           "BASH_ENV", admission_client.RESERVED_STEP_ENV)}
        environment.update({
            **self.copy_environment,
            "HOME": str(home),
            "HISTORY_DIR": str(self.base / "history"),
            "USER_ZONE": "UTC",
            "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_NAME": "Gate Tests",
            "GIT_AUTHOR_EMAIL": "gate-tests@example.invalid", "GIT_COMMITTER_NAME": "Gate Tests",
            "GIT_COMMITTER_EMAIL": "gate-tests@example.invalid",
            "SCRATCH_ROOT": str(self.base / "scratch"),
            "SCRATCH_HOLDS": str(self.base / "holds.json"),
            "SCRATCH_COPIES_ROOT": str(self.base / "workspaces"),
            # A child's fresh copy goes in the test folder, so a killed child leaves nothing outside it.
            "TMPDIR": str(temporary),
        })
        self.enterContext(mock.patch.dict(os.environ, environment, clear=True))
        self.enterContext(isolated_staff_file(self.base / "staff.json", {}))
        parent = fixture_member("showrunner", name="builds")
        owner = fixture_member("unit", name="copy-owner", parent=parent.id)
        self.owner_id = str(owner.id)
        os.environ["CODEX_THREAD_ID"] = ""
        os.environ["CLAUDE_CODE_SESSION_ID"] = owner.current_session
        self.source = self.base / "checkout"
        self.gates = self.base / "build/origin/copy-owner"

    def lease_machine(self) -> str:
        from scripts.buildlog.store import host_name

        return host_name()

    def write_config(self, settings: Mapping[str, str]) -> None:
        lines = ["[copies]"]
        for key, value in settings.items():
            if key == "git_timeout_seconds":
                lines.append("# range: 5e-324..")
            lines.append(f"{key}={value}")
        _ = self.configuration.write_text("\n".join(lines) + "\n")

    def git(self, path: Path, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(path), *arguments], capture_output=True,
                              text=True, check=True, timeout=10).stdout.strip()

    def publish_head(self, *checkouts: Path) -> None:
        """Put HEAD of each checkout, or of the source, on its origin/main. A hand removal keeps a copy of other commits."""
        for checkout in checkouts or (self.source,):
            _ = self.git(checkout, "update-ref", "refs/remotes/origin/main", "HEAD")

    def _check_vanished_registration(self, stage: str) -> None:
        linked = self.base / stage.replace(" ", "-")
        _ = self.git(self.source, "worktree", "add", "-q", "--detach", str(linked))
        checkout = git_files.at(linked)
        registration = checkout.git_dir
        scan = os.scandir
        copy_stat = shutil.copystat

        @contextmanager
        def scan_during_copy(path: str | os.PathLike[str] | int | None = None) -> Generator[Iterator[os.DirEntry[str]]]:
            directory = Path(path) if isinstance(path, (str, os.PathLike)) else None
            with scan(path) as entries:
                if directory == registration and stage == "after enumeration":
                    listed = list(entries)
                    shutil.rmtree(registration)
                    yield iter(listed)
                else:
                    yield entries

        def copy_stat_after_removal(source: str | os.PathLike[str], target: str | os.PathLike[str], *,
                                    follow_symlinks: bool = True) -> None:
            if Path(source) == registration and stage == "before metadata read":
                self.assertTrue((Path(target) / "HEAD").is_file())
                shutil.rmtree(registration)
            copy_stat(source, target, follow_symlinks=follow_symlinks)

        with (copies.live_worktree_capture() as capture,
              mock.patch.object(os, "scandir", new=scan_during_copy),
              mock.patch.object(shutil, "copystat", new=copy_stat_after_removal)):
            checkouts = capture.save_checkouts({self.source}, set(), self.base / "staff.json")
            mounts = {mount.live: mount.stored for mount in checkouts.mounts}
            saved = capture.root / "before" / mounts[checkout.common_dir]
            self.assertFalse(registration.exists())
            self.assertFalse((saved / registration.relative_to(checkout.common_dir)).exists())

    def _check_vanished_worktrees_directory(self, stage: str) -> None:
        linked = self.base / "linked"
        _ = self.git(self.source, "worktree", "add", "-q", "--detach", str(linked))
        common = git_files.at(linked).common_dir
        registrations = common / "worktrees"
        scan = os.scandir
        copy_stat = shutil.copystat

        def scan_during_capture(
            path: str | os.PathLike[str] | int | None = None,
        ) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
            directory = Path(path) if isinstance(path, (str, os.PathLike)) else None
            if ((stage == "before common enumeration" and directory == common)
                    or (stage == "at enumeration" and directory == registrations)):
                _ = self.git(self.source, "worktree", "remove", str(linked))
            return scan(path)

        def copy_stat_after_removal(source: str | os.PathLike[str], target: str | os.PathLike[str], *,
                                    follow_symlinks: bool = True) -> None:
            if Path(source) == registrations and stage == "before metadata read":
                self.assertTrue((Path(target) / linked.name / "HEAD").is_file())
                _ = self.git(self.source, "worktree", "remove", str(linked))
            copy_stat(source, target, follow_symlinks=follow_symlinks)

        with (copies.live_worktree_capture() as capture,
              mock.patch.object(os, "scandir", new=scan_during_capture),
              mock.patch.object(shutil, "copystat", new=copy_stat_after_removal)):
            checkouts = capture.save_checkouts({self.source}, set(), self.base / "staff.json")
            mounts = {mount.live: mount.stored for mount in checkouts.mounts}
            saved = capture.root / "before" / mounts[common]
            self.assertFalse(registrations.exists())
            self.assertFalse((saved / registrations.name).exists())
            self.assertEqual((saved / "HEAD").read_bytes(), (common / "HEAD").read_bytes())

    def cli(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return invoke_cli(copies, lambda: copies.main(list(arguments)), list(arguments),
                          dict(os.environ), self.base)

    def run_cli(self, *options: str, command: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
        return self.cli("run", "--repo", str(self.source),
                        "--commit", "HEAD", "--item", "L2467", *options, "--", *(command or ("true",)))

    def _open_item_phase(self) -> Path:
        run = self.base / "unit-run"
        run.mkdir()
        _ = (run / recorder_state.STATE_FILENAME).write_text(json.dumps({
            recorder_state.OPEN_PHASES_KEY: [{"id": "l2469p7", "status": "active"}],
        }))
        _ = staff.set_run(staff.StaffId(self.owner_id), staff.OpenRun(run))
        return run

    def _submit_item_fixture(self, *options: str, inherited: records.ItemRecord | None = None
                             ) -> tuple[subprocess.CompletedProcess[str], str]:
        saved = self.base / "submitted-item"
        environment = (copies.item_environment(inherited) if inherited is not None else
                       {admission_client.ITEM_ENV: "", admission_client.ITEM_SOURCE_ENV: ""})
        with mock.patch.dict(os.environ, environment):
            result = self.cli("run", "--repo", str(self.source), "--commit", self.head, *options,
                              "--", "sh", "-c", 'printf "%s %s" "$BUILDLOG_ITEM" "$BUILDLOG_ITEM_SOURCE" > "$1"',
                              "save-item", str(saved))
        return result, saved.read_text() if saved.exists() else ""

    def _save_delivery_item(self, source: str = "", merged: str = "") -> None:
        delivery_store.save(delivery_store.DeliveryRecord(source or self.head, "L2468",
            delivery_store.DeliveryKind.MERGE, merged or self.published, "main", (), (), None, "2026-12-09T00:00:00Z"))

    def _set_standing_items(self, **items: str) -> None:
        path = Path(self.copy_environment["CONF_DIR"]) / "build_admission.conf"
        with path.open("a") as config:
            for job, item in items.items():
                _ = config.write(f"\nitem.standing.{job}={item}\n")

    def _detached_item_run(self, run: Path, *command: str) -> Path:
        path = Path(self.copy_environment["CONF_DIR"]) / "detached_runs.conf"
        _ = write_config_fixture(path)
        with (mock.patch.dict(os.environ, {admission_client.ITEM_ENV: ""}),
              mock.patch.object(detached_runs, "caller_from_environment",
                                return_value=detached_runs.DirectorCaller("fixture", staff.StaffId(self.owner_id))),
              mock.patch.object(detached_runs, "_retry_failed_slice_stops"),
              mock.patch.object(detached_runs, "_launch_supervisor", return_value=mock.Mock(pid=1)) as launch,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(detached_runs.main(["start", "--session-dir", str(run), "--", *command]), 0,
                             errors.getvalue())
        return cast(Path, launch.call_args.args[0])

    def verify_admission_source(self, repo: Path) -> tuple[Path, int]:
        """Run a verify command_tree on repo. Give the admitted source and the count of new snapshots."""
        admitted = mock.Mock(spec=first_step.FirstStepAdmission)
        with (mock.patch.object(copies, "requested_source", wraps=copies.requested_source) as freeze,
              mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)) as admit):
            with copies.command_tree(self.owner_id, repo, copies.CommittedSource("HEAD"),
                                     ("bash", "verify.sh", "test", "fixture")) as tree:
                self.assertTrue(tree.is_dir())
        admit.assert_called_once()
        return cast(Path, admit.call_args.args[1]), freeze.call_count

    def lease(self, tree: Path) -> dict[str, object]:
        return cast(dict[str, object], json.loads(tree.with_name(tree.name + ".lease.json").read_text()))

    def snapshot(self, path: Path) -> dict[str, bytes]:
        return {str(entry.relative_to(path)): entry.read_bytes()
                for entry in path.rglob("*") if entry.is_file()}

    def incoming(self) -> str:
        _ = self.git(self.source, "switch", "-qc", "incoming")
        _ = (self.source / "incoming.txt").write_text("merged content\n")
        _ = self.git(self.source, "add", "incoming.txt")
        _ = self.git(self.source, "commit", "-qm", "incoming feature")
        commit = self.git(self.source, "rev-parse", "HEAD")
        _ = self.git(self.source, "switch", "-q", "main")
        return commit

    def forked(self, action: Callable[[], int]) -> subprocess.CompletedProcess[str]:
        """Run the action in a forked child, in place of a new Python with its imports."""
        with ForkChildren() as children:
            return children.start(action).result(TEST_HANG_GUARD_SECS)

    def forked_copies(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        def run_cli() -> int:
            sys.argv = [str(Path(copies.__file__).resolve()), *arguments]
            return copies.main(list(arguments))

        return self.forked(run_cli)

    def fresh_base(self) -> str:
        _ = self.git(self.source, "rm", "Cargo.toml")
        _ = self.git(self.source, "commit", "-qm", "remove the root build manifest")
        return self.git(self.source, "rev-parse", "HEAD")

    @contextmanager
    def clone_lease_fixture(self, root: Path, owner: str, session: str, setup: list[Path], *, second: bool
                            ) -> Generator[tuple[LeaseMaker, list[Path]]]:
        """Hold real folder leases until the fixture closes the maker's input."""
        names = tuple(map(str, setup)) if setup else ("old-clone-1", "old-clone-2") if second else ("old-clone",)
        ready_read, ready_write = os.pipe()
        release_read, release_write = os.pipe()
        with ForkChildren() as children, os.fdopen(ready_read, encoding="utf-8") as output, \
                os.fdopen(release_write, "w", encoding="utf-8") as release:
            try:
                # A forked maker has its own pid and start time, and needs no new Python with its imports.
                child = children.start(lambda: hold_clone_leases(root, owner, session, names, ready_write, release_read),
                                       close_fds=(ready_read, release_write), pass_fds=(ready_write, release_read))
            finally:
                os.close(ready_write)
                os.close(release_read)
            maker = LeaseMaker(child, release, output)
            assert maker.stdout is not None and maker.stdin is not None
            self.assertTrue(select.select([output], [], [], TEST_HANG_GUARD_SECS)[0],
                            "The maker did not report the leases.")
            line = output.readline()
            self.assertTrue(line, "The maker exited before it reported the leases.")
            paths = [Path(path) for path in cast(list[str], json.loads(line))]
            try:
                yield maker, paths
            finally:
                if not maker.stdin.closed:
                    maker.stdin.close()
                    self.assertEqual(maker.wait(timeout=TEST_HANG_GUARD_SECS), 0)

    def clone_trust_files(self, trusted_homes: tuple[int, ...] = (0, 1, 2)) -> tuple[Path, ...]:
        home = Path.home()
        (home / ".claude").mkdir(exist_ok=True)
        paths = [home / ".claude.json"]
        for number in (1, 2):
            account = home / f".claude{number}"
            account.mkdir(exist_ok=True)
            paths.append(account / ".claude.json")
        for index, path in enumerate(paths):
            _ = path.write_text(json.dumps({"keep": [1, 2], "projects": {
                str(self.source.resolve()): {"hasTrustDialogAccepted": index in trusted_homes, "keep": "source"},
                "/other": {"hasTrustDialogAccepted": False, "keep": [index, {"nested": True}]},
            }}))
            path.chmod(0o640)
        return tuple(paths)

    def trust_projects(self, path: Path) -> dict[str, dict[str, object]]:
        return cast(dict[str, dict[str, object]], accounts.read_json_object(path)["projects"])

    def assert_clone_trust(self, checkout: Path, paths: tuple[Path, ...]) -> None:
        key = str(checkout.resolve())
        record = scratch.task_of(checkout)
        assert isinstance(record, copy_record.Registered)
        self.assertEqual(record.fields["claude_trust_folder"], key)
        for path in paths:
            self.assertEqual(self.trust_projects(path)[key], {"hasTrustDialogAccepted": True})

    def add_clone_project_settings(self, checkout: Path, paths: tuple[Path, ...]) -> None:
        key = str(checkout.resolve())
        for path in paths:
            document = accounts.read_json_object(path)
            projects = cast(dict[str, dict[str, object]], document["projects"])
            projects[key].update({"keep": ["clone setting"], "lastCost": 1.5, "exampleFiles": ["tracked.txt"]})
            projects[key + "-neighbor"] = {"keep": "neighbor"}
            projects[key + "/child"] = {"hasTrustDialogAccepted": True}
            _ = path.write_text(json.dumps(document))

    def assert_clone_project_removed(self, checkout: Path, paths: tuple[Path, ...]) -> None:
        key = str(checkout.resolve())
        for path in paths:
            projects = self.trust_projects(path)
            self.assertNotIn(key, projects)
            self.assertEqual(projects[key + "-neighbor"], {"keep": "neighbor"})
            self.assertEqual(projects[key + "/child"], {"hasTrustDialogAccepted": True})
            self.assertIn("/other", projects)
            self.assertIn(str(self.source.resolve()), projects)

    def shared_source_commit(self) -> tuple[Path, str]:
        source = self.base / "shared-source"
        _ = self.git(self.base, "clone", "--shared", "-q", str(self.source), str(source))
        for key in ("user.name", "user.email"):
            _ = self.git(source, "config", key, self.git(self.source, "config", key))
        _ = self.git(source, "checkout", "-q", "--detach")
        _ = (source / "tracked.txt").write_text("shared source commit\n")
        _ = self.git(source, "commit", "-qam", "commit only in shared source")
        return source, self.git(source, "rev-parse", "HEAD")

    def symlink_scratch_root(self) -> Path:
        physical = self.base / "physical-scratch"
        physical.mkdir()
        alias = self.base / "scratch-alias"
        alias.symlink_to(physical, target_is_directory=True)
        os.environ["SCRATCH_ROOT"] = str(alias)
        info = self.base.stat()
        self.enterContext(build_folders.verified_guest_removal_root(self.base, (info.st_dev, info.st_ino)))
        return alias

    def commit_gate_script(self, program: str) -> str:
        script = self.source / "scripts/production/gate.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        _ = script.write_text(dedent(program))
        _ = self.git(self.source, "add", str(script))
        _ = self.git(self.source, "commit", "-qm", "Install the gate fixture")
        return self.git(self.source, "rev-parse", "HEAD")

    def commit_gate_validator(self) -> str:
        scripts = Path(__file__).resolve().parents[1]
        package = self.source / "scripts/__init__.py"
        package.parent.mkdir(exist_ok=True)
        _ = package.write_text(f"__path__.append({str(scripts)!r})\n")
        _ = self.git(self.source, "add", str(package))
        return self.commit_gate_script((scripts / "production/gate.py").read_text())

    def idle_gate_source(self) -> Path:
        with copies.standing(self.owner_id, self.source, copies.CommittedSource(self.head)) as gate:
            return gate
