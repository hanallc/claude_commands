"""Exercise production lifecycle steps in disposable git repositories."""

from __future__ import annotations

from scripts.agents import remote

import json
import math
import os
import re
import subprocess
import sys
import tempfile
import shutil
import unittest
from pathlib import Path
from collections.abc import Callable
from typing import ClassVar, cast, override
from unittest import mock

from scripts.production import fake_unit_host
from scripts.production import production_lifecycle
from scripts.production import showrunners, staff, unit_config
from scripts.production import unit_lookup
from scripts.production import session_records_test_support
from scripts.production import tidy_wrapped
from scripts.production.cli_fixture import invoke_cli
from scripts.direct import phase_table
from scripts.lib.process_failure import failure_detail


SCRIPT = Path(__file__).with_name("production_lifecycle.py")


def phase_table_in_process(command: Callable[..., str]) -> Callable[..., str]:
    """Run the phase table archive as its CLI does, without a new interpreter for each wrap."""
    def run(step: str, cwd: Path, *args: str) -> str:
        if args[1:2] != (str(production_lifecycle.PHASE_TABLE),):
            return command(step, cwd, *args)
        result = invoke_cli(phase_table, phase_table.main, list(args[2:]), dict(os.environ), cwd)
        if result.returncode:
            raise production_lifecycle.LifecycleStop(
                step, "failed", f"{' '.join(args)}: {failure_detail(result)}")
        return result.stdout.strip()
    return run
# Only an interpreter can run the showrunners.py stub, so it stays Python and records any call.
INTERPRETER_STUB = '''import os
import sys
from pathlib import Path

with (Path(os.environ["LIFECYCLE_TEST_STATE"]) / "calls").open("a") as output:
    output.write(Path(sys.argv[0]).name + " " + " ".join(sys.argv[1:]) + "\\n")
'''
# The executable stubs record the same calls without a Python start for each call.
SHELL_STUB = '''#!/bin/sh
state=$LIFECYCLE_TEST_STATE
name=${0##*/}
if [ "$name" = cargo-berth ]; then
    printf '%s %s cwd=%s\\n' "$name" "$*" "$(pwd -P)" >> "$state/calls"
else
    printf '%s %s\\n' "$name" "$*" >> "$state/calls"
fi
case $name in
ssh)
    if [ -e "$state/mac-rc" ]; then printf 'rc=%s\\n' "$(cat "$state/mac-rc")"; else echo rc=0; fi
    exit 0 ;;
cargo-berth)
    if [ "$1" = board ]; then
        if [ -e "$state/reservations.json" ]; then
            cat "$state/reservations.json"; echo
        else
            echo '{"output_contract_version": 1, "verb": "board", "status": "unconfigured", "payload": {"kind": "no_facts"}}'
        fi
        if [ -e "$state/board-exit" ]; then exit "$(cat "$state/board-exit")"; fi
        exit 4
    fi
    exit 0 ;;
zsh)
    if [ "$1" = "$HOME/.claude/scripts/message/notifier.sh" ]; then exec "$@"; fi ;;
notifier.sh)
    if [ "$1" = remove ]; then rm -rf "$state/notifier/$2"; fi
    exit 0 ;;
py) exit 0 ;;
esac
exit 99
'''
# The message sender showrunners.py reads: nothing real is sent.
SEND = '''import json, os, sys
with open(os.environ["TEST_SENT"], "a") as handle:
    handle.write(json.dumps(sys.argv[1:]) + "\\n")
'''


from scripts.production.staff_test_support import fixture_member, StaffTestCase
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lint.memory_test_support import config_environment

class LifecycleFixture(unittest.TestCase):
    staff: StaffTestCase = StaffTestCase()
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root: Path = Path()
        self.origin: Path = Path()
        self.checkout: Path = Path()
        self.alpha: Path = Path()
        self.beta: Path = Path()
        self.doc: Path = Path()
        self.log: Path = Path()
        self.state: Path = Path()
        self.home: Path = Path()
        self.phase_table_vault: Path = Path()
        self.env: dict[str, str] = {}

    fixture_root: ClassVar[Path]
    fixture_snapshot: ClassVar[Path]
    running_snapshot: ClassVar[Path]
    local_merges: ClassVar[Path]
    pushed_merges: ClassVar[Path]
    unit_tips: ClassVar[tuple[str, str]]
    fixture_env: ClassVar[dict[str, str]]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        folder = tempfile.TemporaryDirectory(prefix="lifecycle-test-")
        cls.addClassCleanup(folder.cleanup)
        cls.fixture_root = Path(folder.name).resolve() / "case"
        cls.fixture_root.mkdir()
        cls.fixture_snapshot = cls.fixture_root.with_name("snapshot")
        cls.running_snapshot = cls.fixture_root.with_name("running")
        cls.local_merges = cls.fixture_root.with_name("local-merges")
        cls.pushed_merges = cls.fixture_root.with_name("pushed-merges")
        builder = cls()
        builder.root = cls.fixture_root
        builder.build_fixture()
        cls.fixture_env = builder.env.copy()
        _ = shutil.copytree(cls.fixture_root, cls.fixture_snapshot)
        builder.build_running_repository()
        builder.save_repository(cls.running_snapshot)
        alpha, _ = builder.side_commit(builder.alpha, "alpha-branch", "alpha", "1")
        beta, _ = builder.side_commit(builder.beta, "beta-branch", "beta", "1")
        cls.unit_tips = alpha, beta
        builder.save_repository(cls.local_merges)
        _ = builder.git("push", "origin", "production")
        builder.save_repository(cls.pushed_merges)
        shutil.rmtree(cls.fixture_root)

    @override
    def setUp(self) -> None:
        labeled_sessions = unit_lookup.labeled_sessions
        self.staff = StaffTestCase()
        self.addCleanup(self.staff.doCleanups)
        self.staff.setUp()
        _ = self.enterContext(mock.patch.object(showrunners, "socket_for", self.socket_for))
        _ = self.enterContext(mock.patch.object(unit_lookup, "labeled_sessions", labeled_sessions))
        self.addCleanup(self.remove_fixture)
        _ = shutil.copytree(self.fixture_snapshot, self.fixture_root)
        self.root = self.fixture_root
        self.bind_fixture()
        self.env = self.fixture_env.copy()
        self.env["STAFF_FILE"] = str(self.staff.staff_file)
        self.env["HERDR_PANE_RECORD_DIR"] = str(self.staff.source_root / "panes")
        self.staff.register_production("example", self.doc)
        owner = fixture_member("showrunner", name="example", doc=staff.LiveDoc(remote.local_machine(), self.doc))
        self.write(self.state / "notifier" / f"showrunner-{owner.id}" / "conf",
                   f"TARGET=session:{owner.current_session}\nCHECK=production_check.sh {owner.id}\n")
        for name, folder in (("alpha", self.alpha), ("beta", self.beta)):
            _ = fixture_member("unit", name=name, parent=owner.id,
                               worktree=staff.PresentWorktree(remote.local_machine(), folder))

    def socket_for(self, target: str, *, deadline: float = math.inf) -> str | None:
        """Read the fixture session records as the sessions script does, without a process for each lookup."""
        del deadline  # Fixture records answer at once.
        return session_records_test_support.socket_path(self.state / "sessions", target)

    def remove_fixture(self) -> None:
        """Release the next fixture path before removal can fail."""
        with tempfile.TemporaryDirectory(prefix="finished-", dir=self.fixture_root.parent) as finished:
            _ = self.fixture_root.rename(finished)

    def bind_fixture(self) -> None:
        self.origin = self.root / "origin.git"
        self.checkout = self.root / "checkout"
        self.alpha = self.root / "alpha"
        self.beta = self.root / "beta"
        self.doc = self.checkout / "docs/plans/example-production.md"
        self.log = self.checkout / "production.log"
        self.state = self.root / "state"
        self.home = self.root / "home"
        self.phase_table_vault = self.root / "vault" / "showrunners"

    def build_fixture(self) -> None:
        self.bind_fixture()
        self.state.mkdir()
        self.home.mkdir()
        self.phase_table_vault.parent.mkdir()
        bin_path = self.root / "bin"
        bin_path.mkdir()
        for name in ("claude", "systemd-run", "ssh", "nix", "gh", "zsh", "cargo-berth"):
            self.stub(bin_path / name)
        for relative in (".claude/scripts/message/notifier.sh",
                         ".claude/scripts/production/showrunners.py",
                         ".claude/scripts/lib/py"):
            self.stub(self.home / relative)
        self.env = {**fixture_git_environment(self.root.parent), "HOME": str(self.home),
                    "LIFECYCLE_TEST_STATE": str(self.state), "GIT_CONFIG_SYSTEM": os.devnull,
                    "PATH": str(bin_path) + os.pathsep + os.environ.get("PATH", ""),
                    "CLAUDE_CODE_SESSION_ID": "test-showrunner",
                    "SHOWRUNNER_SESSION": "environment-showrunner",
                    "NOTIFIER_STATE_DIR": str(self.state / "notifier"),
                    "NOTIFIER_SESSIONS_DIR": str(self.state / "sessions"),
                    "PHASE_TABLE_VAULT": str(self.phase_table_vault),
                    "SHOWRUNNER_STATE_DIR": str(self.state / "showrunner"),
                    "SHOWRUNNERS_SESSIONS": session_records_test_support.__file__,
                    "SHOWRUNNERS_SEND": str(self.root / "send.py"), "TEST_SENT": str(self.state / "sent.jsonl")}
        self.env.update(fake_unit_host.environment(self.root))
        self.env.update(config_environment(self.root / "config"))
        self.write(self.root / "send.py", SEND)
        self.checkout.mkdir()
        _ = self.git("init", "--bare", str(self.origin), cwd=self.root)
        _ = self.git("init", "-b", "main", cwd=self.checkout)
        (self.checkout / ".git" / "cargo-berth").mkdir()
        _ = self.git("config", "user.name", "Lifecycle Test")
        _ = self.git("config", "user.email", "lifecycle@example.invalid")
        _ = self.git("remote", "add", "origin", str(self.origin))
        self.write(self.checkout / "README.md", "base\n")
        self.write(self.checkout / "docs/plans/alpha.md", "# Alpha plan\n")
        self.write(self.checkout / "docs/plans/beta.md", "# Beta plan\n")
        self.production_doc("planned")
        _ = self.git("add", ".")
        _ = self.git("commit", "-m", "initial production plan")
        _ = self.git("push", "-u", "origin", "main")

    def stub(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.name == "showrunners.py":
            self.write(path, INTERPRETER_STUB)
            path.chmod(0o644)
        else:
            self.write(path, SHELL_STUB)
            path.chmod(0o755)

    def write(self, path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(content, encoding="utf-8")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        process = subprocess.run(["git", *args], cwd=cwd or self.checkout, env=self.env,
                                 capture_output=True, text=True, check=False)
        self.assertEqual(process.returncode, 0, (args, process.stdout, process.stderr))
        return process.stdout.strip()

    def production_doc(self, status: str, *, promote: str = "", close_out: str = "") -> None:
        lines = [
            "# Production — example", "",
            f"> **Status: PRODUCTION — {status}.** Example production.",
            "", "## Production Context", "",
            "- **Merge branch:** `production`",
            "- **User zone:** America/Los_Angeles",
            "- **Updates:** every 15 minutes",
            "- **Push:** git",
        ]
        if promote:
            lines.append(f"- **Promote:** {promote}")
        lines.extend(["", "## Close-out", ""])
        if close_out:
            lines.append(close_out)
        lines.extend(["", "## Production rules", "", "- No CI, smoke launch, Mac run, or validate_and_push.sh."])
        self.write(self.doc, "\n".join(lines) + "\n")

    def build_running_repository(self) -> None:
        _ = self.git("switch", "-c", "production")
        self.production_doc("running")
        _ = self.git("add", str(self.doc))
        _ = self.git("commit", "-m", "production(example): plans for 2 units")
        _ = self.git("push", "-u", "origin", "production")
        _ = self.git("worktree", "add", "-b", "alpha-branch", str(self.alpha), "production")
        _ = self.git("worktree", "add", "-b", "beta-branch", str(self.beta), "production")
        _ = self.git("push", "origin", "alpha-branch", "beta-branch")
        with mock.patch.dict(os.environ, self.env, clear=True):
            for name, worktree in (("alpha", self.alpha), ("beta", self.beta)):
                _ = unit_config.write(worktree, unit_config.UnitConfig(
                    unit_config.PlanFile(Path(f"docs/plans/{name}.md")), unit_config.NoAppPort(), ()))

        common_dir = Path(self.git("rev-parse", "--git-common-dir"))
        with (self.checkout / common_dir / "info/exclude").open("a", encoding="utf-8") as output:
            _ = output.write("production.log\n")
        self.write(self.log, "# Production log — example\n\n### STATE\nold state\n")

    def save_case_state(self, snapshot: Path) -> None:
        # The subtest restores its own repository after it restores this state.
        def skip_repository(folder: str, _names: list[str]) -> set[str]:
            if Path(folder) != self.root:
                return set()
            return {self.origin.name, self.checkout.name, self.alpha.name, self.beta.name}

        _ = shutil.copytree(self.root, snapshot, ignore=skip_repository)

    def save_repository(self, snapshot: Path) -> None:
        for directory in (self.origin, self.checkout, self.alpha, self.beta):
            _ = shutil.copytree(directory, snapshot / directory.name)

    def running(self) -> None:
        self.restore_repository(self.running_snapshot)

    def restore_repository(self, snapshot: Path) -> None:
        # Git stores absolute paths. Restore each directory at its original path.
        for directory in (self.origin, self.checkout, self.alpha, self.beta):
            if directory.exists():
                shutil.rmtree(directory)
            _ = shutil.copytree(snapshot / directory.name, directory)
        runner = fixture_member("showrunner", name="example",
                              doc=staff.LiveDoc(remote.local_machine(), self.doc))
        for name, worktree in (("alpha", self.alpha), ("beta", self.beta)):
            row = fixture_member("unit", name=name, parent=runner.id,
                               worktree=staff.PresentWorktree(remote.local_machine(), worktree))
            self.staff.pane(f"fixture:{name}", session_id=row.id, environment={
                "SHOWRUNNER_UNIT": "example", "SHOWRUNNER_UNIT_ID": name,
            })
            _ = self.staff.session_transcript(row.id, worktree, home=self.home)

    def park_fixture_unit(self, name: str, worktree: Path, branch: str) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == name)
        with mock.patch.dict(os.environ, self.env, clear=True):
            _ = unit_config.park(row.id, worktree, unit_config.RetiredSession("2026-10-31", row.id))
            _ = staff.set_worktree(row.id, staff.RemovedWorktree(remote.local_machine(), worktree, staff.ParkedBranch(branch)),
                                   expected=row.worktree)

    def run_lifecycle(self, action: str, *extra: str) -> subprocess.CompletedProcess[str]:
        # Restore import-time state just as a fresh CLI would compute it.
        with mock.patch.object(tidy_wrapped, "STATE_DIR", self.state / "showrunner"), \
             mock.patch.object(tidy_wrapped, "NOTIFIER_STATE_DIR", self.state / "notifier"), \
             mock.patch.object(production_lifecycle, "command", phase_table_in_process(production_lifecycle.command)):
            return invoke_cli(production_lifecycle, production_lifecycle.main,
                              [action, "--production", "example", *extra],
                              self.env, self.checkout, production_state=True)

    def run_lifecycle_process(self, action: str, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(SCRIPT), action, "--production", "example",
                               *extra], cwd=self.checkout, env=self.env, capture_output=True,
                              text=True, check=False, timeout=TEST_HANG_GUARD_SECS)

    def assert_step(self, result: subprocess.CompletedProcess[str], state: str) -> None:
        self.assertRegex(result.stdout, rf"(?m)^[\w-]+: {state} — .+")
        self.assertEqual(result.returncode, 0 if state == "ok" else 2,
                         result.stdout + result.stderr)

    def assert_no_ci_skips(self, output: str) -> None:
        steps = cast(list[str], re.findall(r"(?m)^([\w-]+): ok — skipped: no CI$", output))
        for name in ("ci", "smoke", "mac"):
            self.assertTrue(any(name in step.lower() for step in steps), output)

    def side_commit(self, worktree: Path, branch: str, unit: str, phase: str,
                    *, shrink: bool = False) -> tuple[str, str]:
        relative = f"{unit}-{phase}{'-shrink' if shrink else ''}.txt"
        self.write(worktree / relative, relative + "\n")
        _ = self.git("add", relative, cwd=worktree)
        _ = self.git("commit", "-m", relative, cwd=worktree)
        commit = self.git("rev-parse", "HEAD", cwd=worktree)
        _ = self.git("push", "origin", branch, cwd=worktree)
        subject = f"Merge {unit} phase {phase}{' shrink' if shrink else ''} ({commit[:7]}) into production"
        _ = self.git("merge", "--no-ff", "-m", subject, branch)
        return commit, self.git("rev-parse", "HEAD")

    def merge_tip(self) -> str:
        self.write(self.checkout / "merge-only.txt", "merge\n")
        _ = self.git("add", "merge-only.txt")
        _ = self.git("commit", "-m", "merge work")
        _ = self.git("push", "origin", "production")
        return self.git("rev-parse", "HEAD")

    def promotion_checkout(self, name: str) -> Path:
        destination = self.root / name
        _ = self.git("clone", "-b", "main", str(self.origin), str(destination), cwd=self.root)
        _ = self.git("config", "user.name", "Lifecycle Test", cwd=destination)
        _ = self.git("config", "user.email", "lifecycle@example.invalid", cwd=destination)
        return destination

    def owner_id(self, production_name: str = "example") -> staff.StaffId:
        return next(row.id for row in staff.find(kind=staff.admission_kind("showrunner", production_name)) if row.name == production_name)

    def showrunner_doc(self, production_name: str) -> Path:
        return self.root / f"{production_name}-checkout" / f"{production_name}-production.md"

    def showrunner(self, production_name: str, *, live: bool = False) -> None:
        """Publish the private owner and its update timer."""
        doc = self.showrunner_doc(production_name)
        doc.parent.mkdir(exist_ok=True)
        _ = self.git("init", "-qb", "main", cwd=doc.parent)
        self.write(doc, f"# {production_name}\n")
        owners = [row for row in staff.find(kind=staff.admission_kind("showrunner", production_name)) if row.name == production_name]
        owner = (staff.set_doc(owners[0].id, staff.LiveDoc(remote.local_machine(), doc)) if owners
                 else fixture_member("showrunner", name=production_name, doc=staff.LiveDoc(remote.local_machine(), doc)))
        self.write(self.state / "notifier" / f"showrunner-{owner.id}" / "conf",
                   f"TARGET=session:{owner.current_session}\nCHECK=zsh /x/production_check.sh {owner.id}\n")
        if live:
            self.write(self.state / "sessions" / f"{os.getpid()}.json",
                       json.dumps({"pid": os.getpid(), "name": f"{production_name}-name", "sessionId": owner.current_session,
                                   "messagingSocketPath": str(self.root / f"{production_name}.sock")}))

    def reports_to(self, child: str, parent: str) -> Path:
        path = self.state / "showrunner" / self.owner_id(child) / "parent"
        self.write(path, parent + "\n")
        return path

    def sent(self) -> list[list[str]]:
        path = self.state / "sent.jsonl"
        if not path.exists():
            return []
        return [cast(list[str], json.loads(line)) for line in path.read_text(encoding="utf-8").splitlines()]

    def local_unit_merges(self) -> tuple[str, str]:
        """Both unit branches reached origin. The production merges remain local."""
        self.restore_repository(self.local_merges)
        return self.unit_tips

    def merged_units(self) -> None:
        self.restore_repository(self.pushed_merges)

    def calls(self) -> str:
        return (self.state / "calls").read_text() if (self.state / "calls").exists() else ""

    def write_phase_note(self, name: str, production: str, unit: str) -> Path:
        note = self.phase_table_vault / "showrunner" / f"{name}.md"
        self.write(
            note,
            "\n".join(
                (
                    "---",
                    "phase_table: true",
                    f"production: {production}",
                    f"unit: {unit}",
                    "---",
                    "",
                    f"# {name}",
                    "",
                )
            ),
        )
        return note
