"""Exercise waiting decisions in disposable production repositories."""

from __future__ import annotations

from scripts.copies.copies_test_support import copies_environment
from scripts.build_queue import first_step
from scripts.lib import build_folders

from scripts.production.fake_unit_host import labeled as labeled_host
from scripts.direct import progress_history

import fcntl
import io
import json
import multiprocessing
import os
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import traceback
import unittest
from collections.abc import Generator
from contextlib import ExitStack, contextmanager, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from multiprocessing.process import BaseProcess
from pathlib import Path
from typing import BinaryIO, ClassVar, TextIO, cast, final, override
from unittest import mock
from zoneinfo import ZoneInfo

from scripts.lib.socket_test_support import shared_socket_directory
from scripts.lib.fork_test_support import ForkChildren
from scripts.lib.git_exclude import ensure_excluded
from scripts.lib.atomic_file import write_text_atomic
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib.process_group import send_process_group
from scripts.production import add_unit
from scripts.production import merge_checkpoint
from scripts.production import production_doc, staff
from scripts.agents import pane_record
from scripts.agents.remote import local_machine
from scripts.production.staff_test_support import fixture_member, isolated_staff_file, showrunner_relationship, unit_membership
from scripts.production.fake_showrunner import write_timer
from scripts.production import waiting
from scripts.production.cli_fixture import invoke_cli, production_paths
from scripts.herdr import pane_reader, fake_herdr
from scripts.herdr.fake_herdr import CommandResponse
from scripts.production import fake_unit_host
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.message import sessions


# Script completion deadlines only bound hangs; startup can be slow under load.
SCRIPT = Path(__file__).with_name("waiting.py")
ALPHA = "alpha"
BETA = "beta"
GAMMA = "gamma"
PHASE = "Phase 2 of 3: panel labels stay clear"
PHASE_IDENTITY = "Phase 2"
BERTH_STUB = '''#!__PYTHON__
import os
from pathlib import Path
import sys

if sys.argv[1:] != ["board", "--json"]:
    raise SystemExit(99)
print(Path(os.environ["WAITING_TEST_BOARD"]).read_text(encoding="utf-8"))
raise SystemExit(int(os.environ.get("WAITING_TEST_BOARD_EXIT", "0")))
'''
NO_EXTERNAL_COMMAND = '''#!__PYTHON__
raise SystemExit(99)
'''
SEND_STUB = '''#!__PYTHON__
import json
import os
from pathlib import Path
import sys

with Path(os.environ["WAITING_TEST_SENDS"]).open("a", encoding="utf-8") as output:
    output.write(json.dumps(sys.argv[1:]) + "\\n")
'''
SEND_OUTCOME_STUB = '''#!__PYTHON__
import json
import os
from pathlib import Path
import sys

with Path(os.environ["WAITING_TEST_SENDS"]).open("a", encoding="utf-8") as output:
    output.write(json.dumps(sys.argv[1:]) + "\\n")
recipient = sys.argv[sys.argv.index("--to") + 1]
codes = {"alpha": 0, "beta": 1, "gamma": 3}
print(f"delivery outcome for {recipient}")
raise SystemExit(codes[recipient])
'''


def setUpModule() -> None:
    """The times these tests expect are Pacific; the user's zone setting must not change them."""
    unittest.enterModuleContext(mock.patch.dict(os.environ, {"USER_ZONE": "America/Los_Angeles"}))


class LiteralScratchCommandTests(unittest.TestCase):
    def test_only_literal_command_words_can_use_admission_before_the_slot(self) -> None:
        literal = ('bash verify.sh check sample', 'bash "verify.sh" check "sample package"',
                   "python3 gate.py --affected --repo scripts/production")
        shell = ('bash verify.sh check "$PKG"', 'bash verify.sh check ${PKG}',
                 'bash verify.sh check $(printf sample)', 'bash verify.sh check `printf sample`',
                 'bash verify.sh check sample*', 'bash verify.sh check sample?',
                 'bash verify.sh check [ab]', 'bash verify.sh check sample > output',
                 'bash verify.sh check sample < input', 'bash verify.sh check sample | cat',
                 'bash verify.sh check sample && true', 'bash verify.sh check sample; true',
                 'PKG=sample bash verify.sh check sample', 'bash verify.sh check ~',
                 'bash verify.sh check {sample,other}', 'bash verify.sh check sample # comment',
                 'bash verify.sh check sample\ntrue', 'bash verify.sh check "unterminated', '')
        for command in literal:
            with self.subTest(command=command):
                self.assertTrue(waiting.command_words_need_no_shell_processing(command))
        for command in shell:
            with self.subTest(command=command):
                self.assertFalse(waiting.command_words_need_no_shell_processing(command))


REAL_HERDR_RUN_PROGRAM = pane_reader.run_program


def in_process_fake_herdr(argv: list[str], timeout: float = pane_reader.PROGRAM_TIMEOUT_SECONDS, *,
                          environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run the fake Herdr in this process; keep herdr's real environment filter and reply handling."""
    if Path(argv[0]) != Path(os.environ["HERDR_BIN"]):
        return REAL_HERDR_RUN_PROGRAM(argv, timeout, environment=environment)

    def execute(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        arguments = command[1:]
        return invoke_cli(fake_herdr, lambda: fake_herdr.main(arguments), arguments,
                          cast(dict[str, str], options["env"]), Path.cwd())

    with mock.patch.object(subprocess, "run", execute):
        return REAL_HERDR_RUN_PROGRAM(argv, timeout, environment=environment)


@final
class WaitingTests(unittest.TestCase):
    fixture_root: ClassVar[Path]
    fixture_seed: ClassVar[Path]
    fixture_environment: ClassVar[dict[str, str]]
    root: Path = Path()
    checkout: Path = Path()
    alpha: Path = Path()
    beta: Path = Path()
    doc: Path = Path()
    log: Path = Path()
    state: Path = Path()
    board: Path = Path()
    sends: Path = Path()
    origin: Path = Path()
    bin_path: Path = Path()
    env: dict[str, str] = {}
    host_pids: dict[str, int] = {}

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.fixture_root = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="waiting-"))) / "case"
        cls.fixture_seed = cls.fixture_root.with_name("seed")
        builder = cls()
        builder.bind_fixture(cls.fixture_root)
        builder.root.mkdir()
        builder.env = {**os.environ, "HOME": str(builder.root / "home"),
                       "XDG_CONFIG_HOME": str(builder.root / "config")}
        builder.build_git_trees()
        cls.fixture_environment = builder.prepare_fixture_environment()
        with builder.installed_fixture():
            fake_unit_host.write(os.environ, [
                labeled_host(unit, f"w{index}:p1", unit, production_name="showrunner-example")
                for index, unit in enumerate((ALPHA, BETA), start=1)])
            builder.board_ready()
            builder.production_doc()
            ensure_excluded(builder.checkout, "/.unit.toml")
            builder.write(builder.log, "# Production log — example\n\n### STATE\n")
        _ = cls.fixture_root.rename(cls.fixture_seed)

    def bind_fixture(self, root: Path) -> None:
        self.root = root
        self.checkout = self.root / "checkout"
        self.alpha = self.root / "alpha"
        self.beta = self.root / "beta"
        self.origin = self.root / "origin.git"
        self.doc = self.checkout / "docs/plans/example-production.md"
        self.log = self.checkout / "production.log"
        self.state = self.root / "state"
        self.board = self.root / "board.json"
        self.sends = self.root / "sends.jsonl"
        self.bin_path = self.root / "bin"

    def build_git_trees(self) -> None:
        _ = self.git("init", "--bare", str(self.origin), cwd=self.root)
        _ = self.git("init", "-b", "production", str(self.checkout), cwd=self.root)
        _ = self.git("config", "user.name", "Waiting Test")
        _ = self.git("config", "user.email", "waiting@example.invalid")
        _ = self.git("remote", "add", "origin", str(self.origin))
        self.write(self.checkout / "Cargo.toml", "[workspace]\n")
        self.write(self.checkout / "README.md", "base\n")
        self.write(self.checkout / "shared.txt", "base\n")
        self.write_production_doc()
        _ = self.git("add", ".")
        _ = self.git("commit", "-m", "initial production")
        _ = self.git("push", "-u", "origin", "production")
        _ = self.git("worktree", "add", "-b", "alpha-branch", str(self.alpha), "production")
        _ = self.git("worktree", "add", "-b", "beta-branch", str(self.beta), "production")

    def prepare_fixture_environment(self) -> dict[str, str]:
        """Prepare the files that each case receives before it opens sockets."""
        self.state.mkdir()
        self.bin_path.mkdir()
        berth = self.bin_path / "cargo-berth"
        _ = berth.write_text(BERTH_STUB.replace("__PYTHON__", sys.executable), encoding="utf-8")
        berth.chmod(0o755)
        for name in ("quota_alert.py", "quota", "claude", "systemd-run", "ssh", "nix"):
            stub = self.bin_path / name
            _ = stub.write_text(NO_EXTERNAL_COMMAND.replace("__PYTHON__", sys.executable), encoding="utf-8")
            stub.chmod(0o755)
        send = self.bin_path / "send.py"
        _ = send.write_text(SEND_STUB.replace("__PYTHON__", sys.executable), encoding="utf-8")
        send.chmod(0o755)
        home = self.root / "home"
        home.mkdir()
        (self.root / "sessions").mkdir()
        configuration = copies_environment(self.root)
        _ = write_config_fixture(Path(configuration["CONF_DIR"]) / "showrunners.conf",
                                 "threshold_percent=2\nstall_minutes=5\nfaults_to=showrunner-faults\nalways=quota-notices\n")
        self.write(self.root / "herdr-responses.json", json.dumps({
            "default": CommandResponse(stdout="", code=1),
        }))
        return {
            **configuration, "HOME": str(home),
            "NOTIFIER_STATE_DIR": str(self.root / "notifier"),
            "CODEX_HOME": str(home / "codex-fixture"),
            "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"),
            "SHUTDOWN_STATE_DIR": str(self.root / "shutdown"),
            "HERDR_BIN": str(SCRIPT.parents[1] / "herdr/fake_herdr.py"),
            "HERDR_PROC": str(self.root / "proc"),
            "HERDR_PLATFORM": "linux",
            "FAKE_HERDR_LOG": str(self.root / "herdr.jsonl"),
            "FAKE_HERDR_RESPONSES": str(self.root / "herdr-responses.json"),
        }

    @contextmanager
    def installed_fixture(self) -> Generator[None]:
        environment = self.fixture_environment.copy()
        with (isolated_staff_file(self.root / "staff.json", environment),
              mock.patch.dict(os.environ, environment), production_paths(environment),
              mock.patch.object(pane_record, "PROC", Path(environment["HERDR_PROC"]))):
            self.env = {**os.environ, "WAITING_TEST_BOARD": str(self.board),
                        "WAITING_TEST_BOARD_EXIT": "0", "WAITING_TEST_SENDS": str(self.sends),
                        "PATH": str(self.bin_path) + os.pathsep + os.environ.get("PATH", "")}
            yield

    @override
    def setUp(self) -> None:
        # Linked worktrees and staff locations name the original fixture paths.
        self.addCleanup(shutil.rmtree, self.fixture_root)
        _ = subprocess.run(["cp", "-Rp", str(self.fixture_seed), str(self.fixture_root)],
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        self.bind_fixture(self.fixture_root)
        _ = self.enterContext(self.installed_fixture())
        _ = self.enterContext(mock.patch.object(pane_reader, "run_program", in_process_fake_herdr))
        self.host_pids = {}
        for index, unit in enumerate((ALPHA, BETA), start=1):
            self.claude(unit, f"w{index}:p1")
        # Copied indexes must record the new file metadata.
        for checkout in (self.checkout, self.alpha, self.beta):
            _ = self.git("update-index", "--refresh", cwd=checkout)

    def write(self, path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(content, encoding="utf-8")

    def board_ready(self, overlaps: list[dict[str, object]] | None = None) -> None:
        self.write(self.board, json.dumps({
            "output_contract_version": 6,
            "verb": "board",
            "status": "board_ready",
            "exit_code": 0,
            "reservations": [],
            "blocked_by": [],
            "message": "The reservation board was read. Use `cargo-berth board --json` to inspect it.",
            "presentation": {"kind": "rendered_blocks", "blocks": []},
            "payload": {"kind": "board", "data": {
                "unresolved_overlaps": {"journal_position": {
                    "generation": 3, "journal_byte_offset": 2820,
                }, "entries": overlaps or []},
            }},
        }) + "\n")
        self.env["WAITING_TEST_BOARD_EXIT"] = "0"

    def unconfigured_board(self) -> None:
        self.write(self.board, json.dumps({
            "output_contract_version": 6,
            "verb": "board",
            "status": "unconfigured",
            "exit_code": 4,
            "reservations": [],
            "blocked_by": [],
            "message": "Cargo Berth is not configured for this repository.",
            "presentation": {"kind": "not_provided"},
            "payload": {"kind": "no_facts", "alerts": []},
        }) + "\n")
        self.env["WAITING_TEST_BOARD_EXIT"] = "4"

    def git(self, *args: str, cwd: Path | None = None) -> str:
        result = subprocess.run(["git", *args], cwd=cwd or self.checkout, env=self.env,
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, (args, result.stdout, result.stderr))
        return result.stdout.strip()

    def git_result(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], cwd=cwd or self.checkout, env=self.env,
                              capture_output=True, text=True, check=False)

    def refs(self, cwd: Path) -> str:
        return self.git("for-each-ref", "--format=%(refname) %(objectname)", cwd=cwd)

    def claude(self, name: str, pane: str, *, member: staff.StaffRow | None = None) -> None:
        """Record a live Claude called `name` in the fixture pane."""
        path = Path(self.enterContext(shared_socket_directory())) / f"claude-{pane.removeprefix("w").split(":")[0]}.sock"
        if not path.exists():
            held = socket.socket(socket.AF_UNIX)
            held.bind(str(path))
            held.listen(128)
            self.addCleanup(held.close)
        if pane not in self.host_pids:
            self.host_pids[pane] = fake_unit_host.live_pid(self)
        pid = self.host_pids[pane]
        process = Path(os.environ["HERDR_PROC"]) / str(pid) / "environ"
        if not process.exists():
            fake_unit_host.place_process(os.environ, pid, pane, exec_shell=True)
        if member is None:
            unit = (ALPHA, BETA, GAMMA)[int(pane[1:].split(":")[0]) - 1]
            member = unit_membership("showrunner-example", unit)
        self.write(self.root / "sessions" / f"{pid}.json", json.dumps({
            "pid": pid, "procStart": sessions.process_start(pid),
            "sessionId": member.current_session,
            "name": name, "messagingSocketPath": str(path), "updatedAt": 1, "tmux": "",
        }))

    def write_production_doc(self) -> None:
        self.write(self.doc, "\n".join((
            "# Production — example", "", "> **Status: PRODUCTION — running.** Example.",
            "", "## Production Context", "", "- **Merge branch:** `production`",
            "- **Showrunner session:** showrunner-example",
            "- **User zone:** America/Los_Angeles",
            "- **Updates:** every 15 minutes", "",
            "", "## Production rules", "", "- Merge each phase and push the merge branch.", "",
        )))

    def production_doc(self) -> None:
        self.write_production_doc()
        owner = showrunner_relationship("showrunner-example")
        _ = staff.set_doc(owner.id, staff.LiveDoc(local_machine(), self.doc))
        _ = write_timer(self.root / "notifier", owner.name, owner.id, "", self.doc)
        for unit, folder, plan in ((ALPHA, self.alpha, "alpha"), (BETA, self.beta, "beta")):
            row = unit_membership("showrunner-example", unit)
            _ = staff.set_worktree(row.id, staff.PresentWorktree(local_machine(), folder), expected=row.worktree)
            if folder.exists():
                write_text_atomic(folder / ".unit.toml", f'plan = "docs/{plan}.md"\nresponsibilities = []\n')

    def alpha_session(self, session: str) -> None:
        """The user renamed alpha's session: only the live session record says so."""
        self.claude(session, "w1:p1")

    def run_waiting(self, action: str, *args: str) -> subprocess.CompletedProcess[str]:
        arguments = [action, *args, "--production", "showrunner-example"]
        return invoke_cli(waiting, waiting.main, arguments, self.env, self.checkout, production_state=True)


    def commit(self, worktree: Path, relative: str, content: str) -> str:
        self.write(worktree / relative, content)
        _ = self.git("add", relative, cwd=worktree)
        _ = self.git("commit", "-m", f"change {relative}", cwd=worktree)
        return self.git("rev-parse", "HEAD", cwd=worktree)


    def worktrees(self) -> str:
        return self.git("worktree", "list", "--porcelain")


    def assert_scratch_clean(self, worktrees: str, unit_tip: str, merge_tip: str,
                             local_refs: str, origin_refs: str) -> None:
        parent = self.root / "build/origin/showrunner-example"
        slots = [parent / str(number) for number, exists in build_folders.copy_numbers(parent).items() if exists]
        expected = worktrees.split("\n\n")
        for slot in slots:
            expected.append(f"worktree {slot}\nHEAD {self.git('rev-parse', 'HEAD', cwd=slot)}\ndetached")
            self.assertEqual(build_folders.build_folder_state(slot), "free")
        self.assertCountEqual(self.worktrees().split("\n\n"), expected)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.alpha), unit_tip)
        self.assertEqual(self.git("rev-parse", "HEAD"), merge_tip)
        self.assertEqual(self.refs(self.checkout), local_refs)
        self.assertEqual(self.refs(self.origin), origin_refs)
        self.assertEqual(self.git("status", "--porcelain", cwd=self.alpha), "")
        self.assertEqual(self.git("status", "--porcelain"), "?? production.log")
        for checkout in (self.checkout, self.alpha):
            self.assertNotEqual(self.git_result("rev-parse", "-q", "--verify", "MERGE_HEAD",
                                                cwd=checkout).returncode, 0)


    def test_named_unit_refuses_retired_row(self) -> None:
        _ = staff.set_worktree(unit_membership("showrunner-example", ALPHA).id,
                               staff.RemovedWorktree(local_machine(), self.alpha), expected=unit_membership("showrunner-example", ALPHA).worktree)
        production = production_doc.read_production("showrunner-example")
        with self.assertRaisesRegex(waiting.WaitingFailure, f"unknown unit {ALPHA}"):
            _ = waiting.named_unit(production, ALPHA)

    def test_named_unit_uses_the_showrunners_role_family(self) -> None:
        production = production_doc.read_production("showrunner-example")
        owner = fixture_member("test_showrunner", name="i1716-waiting-showrunner")
        unit = fixture_member("test_unit", name="i1716-waiting-unit", parent=owner.id,
                              worktree=staff.PresentWorktree(local_machine(), self.checkout))
        test_pane = "w3:p1"
        fake_unit_host.write(os.environ, [
            labeled_host(ALPHA, "w1:p1", ALPHA, production_name=production.name),
            labeled_host(BETA, "w2:p1", BETA, production_name=production.name),
            fake_unit_host.HostedUnit("test-host", test_pane, {"CLAUDE_CODE_SESSION_ID": unit.current_session}),
        ])
        for pane, pid in self.host_pids.items():
            fake_unit_host.place_process(os.environ, pid, pane, exec_shell=True)
        session_name = "waiting-test-session"
        self.claude(session_name, test_pane, member=unit)
        test_production = replace(production.for_owner(owner), name=owner.name)
        self.assertEqual(waiting.named_unit(test_production, unit.name).staff_id, unit.id)
        selected = waiting.named_unit(test_production, session_name)
        self.assertEqual((selected.staff_id, selected.session, selected.pid),
                         (unit.id, session_name, self.host_pids[test_pane]))
        self.assertCountEqual([row.name for row in waiting.units_from_doc(production)], (ALPHA, BETA))
        with self.assertRaisesRegex(waiting.WaitingFailure, f"unknown unit {ALPHA}"):
            _ = waiting.named_unit(test_production, ALPHA)

    def push_scratch_branches(self) -> None:
        _ = self.git("push", "origin", "production")
        _ = self.git("push", "-u", "origin", "alpha-branch", cwd=self.alpha)

    def scratch_log(self, output: str) -> Path:
        found = re.search(r"\(([^\n()]*scratch-test-alpha-[^\n()]*\.log)\)", output)
        self.assertIsNotNone(found, output)
        path = Path(found.group(1)) if found else Path()
        self.assertTrue(path.is_file(), output)
        self.assertEqual(path.parent, self.state)
        return path

    def producer_launch_line(self, moment: datetime, *, session: str = ALPHA) -> str:
        production = production_doc.read_production("showrunner-example")
        producer_log = self.root / "launch-producer.log"
        _ = producer_log.unlink(missing_ok=True)
        request = add_unit.UnitLaunch(
            production=replace(production, log=producer_log),
            identity=add_unit.UnitIdentity(ALPHA, session),
            branch="alpha-branch",
            worktree=self.alpha,
            plan=add_unit.PlanGiven(self.root / "alpha-plan.md"),
            port=add_unit.OmittedCell(),
            session=add_unit.NewSession(),
            timeout=1.0,
        )
        with redirect_stdout(io.StringIO()):
            add_unit.record(request)
        produced = producer_log.read_text(encoding="utf-8").strip().partition(": ")[2]
        return f"- {moment:%H:%M %Z}: {produced}"

    def producer_merge_line(self, moment: datetime, unit_tip: str, merge_tip: str,
                            phase: str = "1") -> str:
        production = production_doc.read_production("showrunner-example")
        producer_log = self.root / "merge-producer.log"
        _ = producer_log.unlink(missing_ok=True)
        unit = merge_checkpoint.Unit(ALPHA, self.root / "alpha-plan.md", self.alpha,
                                     "alpha-branch", unit_membership("showrunner-example", ALPHA).id)
        request = merge_checkpoint.MergeRequest(
            replace(production, log=producer_log), unit, phase, unit_tip,
            merge_checkpoint.ShrinkCommit(), merge_checkpoint.ValidateAndPush(),
            production_doc.NoPromotion(), (), frozenset(), frozenset(), (unit,), self.root,
            (), merge_checkpoint.NoReviewTrial(), "", False, "", "", 0, 0, "",
        )
        with redirect_stdout(io.StringIO()):
            merge_checkpoint.record(request, merge_tip, "merge tests")
        produced = producer_log.read_text(encoding="utf-8").strip().partition(": ")[2]
        return f"- {moment:%H:%M %Z}: {produced}"

    def test_scratch_green_uses_detached_unit_tip_and_preserves_its_log(self) -> None:
        unit_tip = self.commit(self.alpha, "alpha.txt", "unit work\n")
        merge_tip = self.commit(self.checkout, "merged.txt", "merge branch work\n")
        _ = self.commit(self.beta, "other-unit.txt", "unmerged work\n")
        self.push_scratch_branches()
        before = self.worktrees()
        local_refs, origin_refs = self.refs(self.checkout), self.refs(self.origin)
        probe = "from pathlib import Path; assert Path('alpha.txt').exists(); assert Path('merged.txt').exists(); assert not Path('other-unit.txt').exists(); print('scratch green marker')"
        result = self.run_waiting("scratch-test", ALPHA, "--tests",
                                  f"{shlex.quote(sys.executable)} -c {shlex.quote(probe)}", "--state-dir", str(self.state))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("scratch-test: ok — green", result.stdout)
        log = self.scratch_log(result.stdout)
        self.assertIn("scratch green marker", log.read_text(encoding="utf-8"))
        self.assert_scratch_clean(before, unit_tip, merge_tip, local_refs, origin_refs)

    def test_scratch_shell_expansion_keeps_admission_inside_the_command(self) -> None:
        _ = self.commit(self.alpha, "verify.sh",
            'test "$1" = check && test "$2" = sample || exit 9\nprintf "expanded package: %s\\n" "$2"\n')
        self.push_scratch_branches()
        self.env["PKG"] = "sample"
        commands = ('bash verify.sh check "$PKG"',
                    'bash verify.sh check "$(printf sample)"',
                    'PKG=sample bash verify.sh check "$PKG"')
        with mock.patch.object(first_step, "admitted_run",
                side_effect=AssertionError("the shell command requested admission before expansion")) as admitted:
            for command in commands:
                with self.subTest(command=command):
                    result = self.run_waiting("scratch-test", ALPHA, "--tests", command,
                                              "--state-dir", str(self.state))
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("expanded package: sample", self.scratch_log(result.stdout).read_text())
            admitted.assert_not_called()

    def test_scratch_red_keeps_full_log_and_cleans_worktree_without_claiming_block(self) -> None:
        unit_tip = self.commit(self.alpha, "alpha.txt", "unit work\n")
        merge_tip = self.commit(self.checkout, "merged.txt", "merge branch work\n")
        self.push_scratch_branches()
        before = self.worktrees()
        local_refs, origin_refs = self.refs(self.checkout), self.refs(self.origin)
        probe = "import sys; print('red marker'); sys.exit(7)"
        result = self.run_waiting("scratch-test", ALPHA, "--tests",
                                  f"{shlex.quote(sys.executable)} -c {shlex.quote(probe)}", "--state-dir", str(self.state))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("scratch-test: failed — red:", result.stdout)
        self.assertNotIn("blocked", result.stdout.lower())
        self.assertIn("red marker", self.scratch_log(result.stdout).read_text(encoding="utf-8"))
        self.assert_scratch_clean(before, unit_tip, merge_tip, local_refs, origin_refs)

    def test_scratch_merge_conflict_cleans_worktree_without_running_tests(self) -> None:
        unit_tip = self.commit(self.alpha, "shared.txt", "alpha\n")
        merge_tip = self.commit(self.checkout, "shared.txt", "production\n")
        self.push_scratch_branches()
        before = self.worktrees()
        local_refs, origin_refs = self.refs(self.checkout), self.refs(self.origin)
        marker = self.root / "tests-ran"
        probe = f"from pathlib import Path; Path({str(marker)!r}).touch()"
        result = self.run_waiting("scratch-test", ALPHA, "--tests",
                                  f"{shlex.quote(sys.executable)} -c {shlex.quote(probe)}", "--state-dir", str(self.state))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("scratch-test: failed —", result.stdout)
        self.assertIn("conflict", result.stdout.lower())
        self.assertNotIn("red:", result.stdout)
        self.assertFalse(marker.exists())
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 1, result.stdout)
        self.assertTrue(lines[0].startswith("scratch-test: failed — merge conflict:"), result.stdout)
        conflict_log = self.scratch_log(result.stdout).read_text(encoding="utf-8")
        self.assertGreater(len(conflict_log.splitlines()), 1)
        self.assertIn("CONFLICT", conflict_log)
        self.assert_scratch_clean(before, unit_tip, merge_tip, local_refs, origin_refs)

    def test_scratch_unstartable_command_cleans_worktree_and_keeps_log(self) -> None:
        unit_tip = self.commit(self.alpha, "alpha.txt", "unit work\n")
        merge_tip = self.commit(self.checkout, "merged.txt", "merge branch work\n")
        self.push_scratch_branches()
        before = self.worktrees()
        local_refs, origin_refs = self.refs(self.checkout), self.refs(self.origin)
        result = self.run_waiting("scratch-test", ALPHA, "--tests",
                                  "command-that-does-not-exist-waiting-test", "--state-dir", str(self.state))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("scratch-test: failed —", result.stdout)
        self.assertNotIn("green", result.stdout)
        self.assertTrue(self.scratch_log(result.stdout).read_text(encoding="utf-8"))
        self.assert_scratch_clean(before, unit_tip, merge_tip, local_refs, origin_refs)

    def test_scratch_log_preserves_interleaved_stream_order_and_red_tail(self) -> None:
        _ = self.commit(self.alpha, "alpha.txt", "unit work\n")
        _ = self.commit(self.checkout, "merged.txt", "merge branch work\n")
        self.push_scratch_branches()
        probe = ("import sys; print('stdout first', flush=True); "
                 "print('stderr second', file=sys.stderr, flush=True); "
                 "print('stdout third', flush=True); sys.exit(7)")
        result = self.run_waiting("scratch-test", ALPHA, "--tests",
                                  f"{shlex.quote(sys.executable)} -c {shlex.quote(probe)}",
                                  "--state-dir", str(self.state))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        log_text = self.scratch_log(result.stdout).read_text(encoding="utf-8")
        self.assertLess(log_text.index("stdout first"), log_text.index("stderr second"))
        self.assertLess(log_text.index("stderr second"), log_text.index("stdout third"))
        verdict = next(line for line in result.stdout.splitlines() if line.startswith("scratch-test:"))
        self.assertLess(verdict.index("stdout first"), verdict.index("stderr second"))
        self.assertLess(verdict.index("stderr second"), verdict.index("stdout third"))

    def test_scratch_uses_no_worktree_cleanup_and_reuses_the_cache(self) -> None:
        _ = self.commit(self.alpha, "alpha.txt", "unit work\n")
        _ = self.commit(self.checkout, "merged.txt", "merge branch work\n")
        self.push_scratch_branches()
        real_git = shutil.which("git", path=os.environ.get("PATH"))
        self.assertIsNotNone(real_git)
        wrapper = self.bin_path / "git"
        self.write(wrapper, '''#!__PYTHON__
import os
import sys

arguments = sys.argv[1:]
if "worktree" in arguments and arguments[arguments.index("worktree") + 1] == "remove":
    print("cleanup refused by test wrapper", file=sys.stderr)
    raise SystemExit(9)
os.execv(os.environ["WAITING_TEST_REAL_GIT"], [os.environ["WAITING_TEST_REAL_GIT"], *arguments])
'''.replace("__PYTHON__", sys.executable))
        wrapper.chmod(0o755)
        self.env["WAITING_TEST_REAL_GIT"] = real_git or "git"
        observed = self.state / "checkout-paths"
        command = f"pwd -P >> {shlex.quote(str(observed))}; realpath target >> {shlex.quote(str(observed))}; printf 'green marker\\n'"
        result = self.run_waiting("scratch-test", ALPHA, "--tests", command,
                                  "--state-dir", str(self.state))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = [line for line in result.stdout.splitlines() if line.startswith("scratch-test:")]
        self.assertEqual(len(lines), 1, result.stdout)
        self.assertIn("ok — green", lines[0])
        result = self.run_waiting("scratch-test", ALPHA, "--tests", command,
                                  "--state-dir", str(self.state))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        paths = observed.read_text().splitlines()
        self.assertEqual(len(paths), 4)
        self.assertEqual(paths[0], paths[2])
        self.assertTrue(all(Path(paths[index]).exists() for index in (0, 2)))
        self.assertEqual({build_folders.build_folder_state(Path(paths[index])) for index in (0, 2)}, {"free"})
        self.assertEqual(paths[1], paths[3])
        self.assertTrue(Path(paths[1]).is_dir())

    def test_scratch_post_use_failure_preserves_green_and_red_verdicts(self) -> None:
        _ = self.commit(self.alpha, "alpha.txt", "unit work\n")
        _ = self.commit(self.checkout, "merged.txt", "merge branch work\n")
        self.push_scratch_branches()
        replace = os.replace
        for code, verdict in ((0, "ok — green"), (7, "failed — red")):
            with self.subTest(code=code):
                used = self.state / "gate-command-finished"
                used.unlink(missing_ok=True)

                def fail_after_use(source: str | Path, destination: str | Path, *,
                                   src_dir_fd: int | None = None, dst_dir_fd: int | None = None) -> None:
                    if str(destination).endswith(".lease.json") and used.exists():
                        raise OSError("lease release refused")
                    replace(source, destination, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

                with mock.patch.object(os, "replace", side_effect=fail_after_use):
                    result = self.run_waiting("scratch-test", ALPHA, "--tests",
                                              f"printf 'tests ran\\n'; touch {shlex.quote(str(used))}; exit {code}",
                                              "--state-dir", str(self.state))
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                lines = result.stdout.splitlines()
                self.assertEqual(len(lines), 2, result.stdout)
                self.assertIn(verdict, lines[0])
                self.assertTrue(lines[1].startswith("scratch-test: failed — post-use step:"), result.stdout)
                self.assertIn("lease release refused", lines[1])
                self.assertEqual(self.scratch_log(lines[0]).read_text(), "tests ran\n")

    def test_search_reports_other_unit_branch_and_uncommitted_worktree_sites(self) -> None:
        _ = self.commit(self.beta, "src/beta.py", "old_public_name()\n")
        self.write(self.beta / "src/draft.py", "old_public_name()\n")
        self.write(self.alpha / "alpha.txt", "old_public_name()\n")
        result = self.run_waiting("search", "old_public_name", "new_public_name")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("src/beta.py:1", result.stdout)
        self.assertIn("src/draft.py:1", result.stdout)
        self.assertIn(BETA, result.stdout)

    def test_eta_request_is_retried_when_output_stops_before_the_seen_mark(self) -> None:
        arguments = ("eta-request", ALPHA, "--phase", PHASE, "--state-dir", str(self.state))
        expected = self.run_waiting(*arguments)
        path = self.state / "eta_seen.json"
        expected_state = path.read_bytes()
        path.unlink()
        real_print = print

        def stop_request(*values: object, sep: str | None = None, end: str | None = "\n",
                         file: TextIO | None = None, flush: bool = False) -> None:
            if values and str(values[0]).startswith("request /unit:eta:"):
                raise RuntimeError("output stopped")
            real_print(*values, sep=sep, end=end, file=file, flush=flush)

        with mock.patch("builtins.print", side_effect=stop_request), self.assertRaises(RuntimeError):
            _ = self.run_waiting(*arguments)
        retried = self.run_waiting(*arguments)
        self.assertEqual(retried.stdout, expected.stdout)
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertEqual(path.read_bytes(), expected_state)

    def test_agenda_retries_items_when_output_stops_before_the_seen_mark(self) -> None:
        start = datetime.now(ZoneInfo("America/Los_Angeles")) - timedelta(hours=9)
        self.agenda_log(start)
        expected = self.run_waiting("agenda", "--state-dir", str(self.state))
        path = self.state / "agenda_seen.json"
        expected_state = path.read_bytes()
        path.unlink()
        real_print = print

        def stop_item(*values: object, sep: str | None = None, end: str | None = "\n",
                         file: TextIO | None = None, flush: bool = False) -> None:
            if values and str(values[0]).startswith(f"agenda: ok — {ALPHA}|"):
                raise RuntimeError("output stopped")
            real_print(*values, sep=sep, end=end, file=file, flush=flush)

        with mock.patch("builtins.print", side_effect=stop_item), self.assertRaises(RuntimeError):
            _ = self.run_waiting("agenda", "--state-dir", str(self.state))
        retried = self.run_waiting("agenda", "--state-dir", str(self.state))
        self.assertEqual(retried.stdout, expected.stdout)
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertEqual(path.read_bytes(), expected_state)

    def test_eta_request_records_requested_alone_once_per_phase(self) -> None:
        seen_path = self.state / "eta_seen.json"
        original = json.dumps({
            f"{unit_membership('showrunner-example', ALPHA).id}|{PHASE}": {
                "text": "ETA 14:00",
                "first_seen": "2026-10-07T01:00",
                "requested": False,
            },
        }, separators=(",", ":")) + "\n"
        self.write(seen_path, original)
        first = self.run_waiting("eta-request", ALPHA, "--phase", PHASE,
                                 "--state-dir", str(self.state))
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn(f"request /unit:eta: {ALPHA}", first.stdout)
        seen = cast(dict[str, dict[str, object]], json.loads(seen_path.read_text()))
        self.assertEqual(seen, {f"{unit_membership('showrunner-example', ALPHA).id}|{PHASE}": {"requested": True}})
        requested_bytes = seen_path.read_bytes()
        repeated = self.run_waiting("eta-request", ALPHA, "--phase", PHASE,
                                    "--state-dir", str(self.state))
        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        self.assertNotIn("request /unit:eta:", repeated.stdout)
        self.assertEqual(seen_path.read_bytes(), requested_bytes)
        next_phase = self.run_waiting("eta-request", ALPHA, "--phase", "Phase 3: edges align",
                                      "--state-dir", str(self.state))
        self.assertEqual(next_phase.returncode, 0, next_phase.stdout + next_phase.stderr)
        self.assertIn(f"request /unit:eta: {ALPHA}", next_phase.stdout)

    def eta_request_processes(self, phases: list[str]) -> list[subprocess.CompletedProcess[str]]:
        context = multiprocessing.get_context("fork")
        ready = context.Barrier(len(phases) + 1)
        processes: list[BaseProcess] = []
        outputs: list[tuple[TextIO, TextIO]] = []

        def request(phase: str, stdout: TextIO, stderr: TextIO) -> None:
            os.setpgid(0, 0)
            try:
                _ = ready.wait(timeout=TEST_HANG_GUARD_SECS)
                result = self.run_waiting("eta-request", ALPHA, "--phase", phase,
                                          "--state-dir", str(self.state))
            except BaseException:
                traceback.print_exc(file=stderr)
                stderr.flush()
                raise
            _ = stdout.write(result.stdout)
            _ = stderr.write(result.stderr)
            stdout.flush()
            stderr.flush()
            raise SystemExit(result.returncode)

        with ExitStack() as files:
            try:
                for phase in phases:
                    stdout = files.enter_context(tempfile.TemporaryFile(mode="w+"))
                    stderr = files.enter_context(tempfile.TemporaryFile(mode="w+"))
                    process = context.Process(target=request, args=(phase, stdout, stderr))
                    process.start()
                    processes.append(process)
                    outputs.append((stdout, stderr))
                _ = ready.wait(timeout=TEST_HANG_GUARD_SECS)
                results: list[subprocess.CompletedProcess[str]] = []
                for phase, process, (stdout, stderr) in zip(phases, processes, outputs):
                    process.join(timeout=TEST_HANG_GUARD_SECS)
                    status = process.exitcode
                    if status is None:
                        raise TimeoutError("The ETA request process did not finish.")
                    _ = stdout.seek(0)
                    _ = stderr.seek(0)
                    results.append(subprocess.CompletedProcess(
                        [str(SCRIPT), "eta-request", ALPHA, "--phase", phase],
                        status, stdout.read(), stderr.read()))
                return results
            finally:
                for process in processes:
                    try:
                        send_process_group(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.join(timeout=TEST_HANG_GUARD_SECS)
                    process.close()

    def test_parallel_eta_requests_for_different_phases_keep_every_record(self) -> None:
        phases = [f"Phase {number}: parallel record" for number in range(1, 13)]
        processes = self.eta_request_processes(phases)
        outputs = [(process.stdout, process.stderr) for process in processes]
        for process, (stdout, stderr) in zip(processes, outputs):
            self.assertEqual(process.returncode, 0, stdout + stderr)
        seen = cast(dict[str, object], json.loads((self.state / "eta_seen.json").read_text()))
        self.assertEqual(set(seen), {f"{unit_membership('showrunner-example', ALPHA).id}|{phase}" for phase in phases})
        self.assertFalse([path for path in self.state.iterdir() if path.suffix == ".tmp"])

    def test_parallel_eta_requests_for_one_phase_print_once(self) -> None:
        processes = self.eta_request_processes([PHASE for _ in range(12)])
        outputs = [(process.stdout, process.stderr) for process in processes]
        for process, (stdout, stderr) in zip(processes, outputs):
            self.assertEqual(process.returncode, 0, stdout + stderr)
        self.assertEqual(sum(stdout.count(f"request /unit:eta: {ALPHA}")
                             for stdout, _ in outputs), 1)
        seen = cast(dict[str, object], json.loads((self.state / "eta_seen.json").read_text()))
        self.assertEqual(seen, {f"{unit_membership('showrunner-example', ALPHA).id}|{PHASE}": {"requested": True}})

    def test_eta_request_waits_for_its_state_lock(self) -> None:
        for unrelated in (False, True):
            with self.subTest(unrelated=unrelated), ForkChildren() as children:
                (self.state / "eta_seen.json").unlink(missing_ok=True)
                records = self.state / "pane-records"
                if unrelated:
                    records.mkdir(exist_ok=True)
                    _ = (records / "agents.json").write_text("{}")
                self.env["HERDR_PANE_RECORD_DIR"] = str(records)
                lock_path = self.state / "eta_seen.json.lock"
                unrelated_path = records / ".publication.lock" if unrelated else self.state / "unused.lock"
                read_ready, write_ready = children.pipe()
                with lock_path.open("a+") as lock:
                    original = fcntl.flock
                    original(lock.fileno(), fcntl.LOCK_EX)
                    target = os.fstat(lock.fileno())
                    reported_unrelated = False

                    def observed_lock(fd: int | BinaryIO | TextIO, operation: int) -> None:
                        nonlocal reported_unrelated
                        identity = os.fstat(fd if isinstance(fd, int) else fd.fileno())
                        if operation == fcntl.LOCK_EX and os.path.samestat(identity, target):
                            try:
                                original(fd, operation | fcntl.LOCK_NB)
                            except BlockingIOError:
                                _ = os.write(write_ready, b"blocked")
                            else:
                                raise RuntimeError("expected the parent to hold the state lock")
                        original(fd, operation)
                        if (operation == fcntl.LOCK_EX and not reported_unrelated and unrelated_path.exists()
                                and os.path.samestat(identity, unrelated_path.stat())):
                            _ = os.write(write_ready, b"other!!")
                            reported_unrelated = True

                    def request() -> int:
                        with (mock.patch.object(fcntl, "flock", new=observed_lock),
                              mock.patch.object(pane_record, "RECORD_DIR", records),
                              mock.patch.object(pane_reader, "run_program", new=REAL_HERDR_RUN_PROGRAM)):
                            result = self.run_waiting("eta-request", ALPHA, "--phase", PHASE,
                                                      "--state-dir", str(self.state))
                        print(result.stdout, end="")
                        print(result.stderr, end="", file=sys.stderr)
                        return result.returncode

                    child = children.start(request, close_fds=(lock.fileno(),), pass_fds=(write_ready,))
                    readable, _, _ = select.select([read_ready], [], [], 300)
                    self.assertEqual(readable, [read_ready], "child never reached the held lock")
                    if unrelated:
                        self.assertEqual(os.read(read_ready, 7), b"other!!")
                    if os.read(read_ready, 7) != b"blocked":
                        result = child.result()
                        self.fail("child exited before observing the state lock: " + result.stdout + result.stderr)
                    self.assertTrue(child.is_alive())
                    original(lock.fileno(), fcntl.LOCK_UN)
                    result = child.result()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"request /unit:eta: {ALPHA}", result.stdout)

    def test_waits_accepts_unconfigured_berth_and_still_reports_log_waits(self) -> None:
        now = datetime(2026, 10, 14, 12, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
        opened = now - timedelta(minutes=72)
        cleared = now - timedelta(minutes=50)
        self.write(self.log, "\n".join((
            "# Production log — example",
            f"- {opened:%H:%M %Z}: block: {ALPHA} on {BETA} (files: shared.txt), clears ~{(opened + timedelta(minutes=20)):%H:%M}",
            f"- {cleared:%H:%M %Z}: block: {BETA} on {ALPHA} (code: API), clears ~{(cleared + timedelta(minutes=20)):%H:%M}",
            f"- {(cleared + timedelta(minutes=5)):%H:%M %Z}: block cleared: {BETA} on {ALPHA}", "",
        )))
        self.unconfigured_board()
        output = io.StringIO()
        clock = mock.Mock(wraps=datetime, now=mock.Mock(return_value=now))
        with mock.patch.dict(os.environ, self.env), \
             mock.patch.object(waiting, "datetime", clock), \
             mock.patch.object(sys, "argv", [str(SCRIPT), "waits", "--production", "showrunner-example"]), \
             redirect_stdout(output):
            code = waiting.main()
        self.assertEqual(code, 0, output.getvalue())
        self.assertIn("waits: ok — 1 open; berth not configured", output.getvalue())
        self.assertIn(f"{ALPHA} on {BETA}", output.getvalue())
        self.assertIn("open 72 minutes", output.getvalue())
        self.assertNotIn(f"{BETA} on {ALPHA}: open", output.getvalue())

    def test_waits_hide_retired_waiting_unit_but_keep_live_wait_on_it(self) -> None:
        _ = staff.set_worktree(unit_membership("showrunner-example", ALPHA).id,
                               staff.RemovedWorktree(local_machine(), self.alpha), expected=unit_membership("showrunner-example", ALPHA).worktree)
        now = datetime.now(ZoneInfo("America/Los_Angeles"))
        opened = now - timedelta(minutes=10)
        self.write(self.log, "\n".join((
            "# Production log — example",
            f"- {opened:%H:%M %Z}: block: {ALPHA} on {BETA} (files: shared.txt), clears ~23:00",
            f"- {opened:%H:%M %Z}: block: {BETA} on {ALPHA} (code: API), clears ~23:00",
            "",
        )))
        self.unconfigured_board()
        result = self.run_waiting("waits")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("waits: ok — 1 open; berth not configured", result.stdout)
        self.assertNotIn(f"{ALPHA} on {BETA}: open", result.stdout)
        self.assertIn(f"{BETA} on {ALPHA}: open", result.stdout)

    def test_waits_reads_unresolved_overlaps_from_board_payload(self) -> None:
        self.board_ready([{
            "declaration_event_id": "01a036fb-1629-7712-96b7-1699922daa50",
            "deferred": "01a036fb-1629-7712-96b7-1672b64a151f",
            "blocker": "01a036fa-b70a-7e72-89ae-0facf1976ed1",
            "scopes": [{"path": "crates/shared", "kind": "tree"},
                       {"path": "src/panel.py", "kind": "file"}],
            "reason": "the holder API must land first",
            "origin": "user_answer",
            "consequence": "both_integrations_held_until_sequence",
        }])
        result = self.run_waiting("waits")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("waits: ok — 0 open; 1 berth overlaps", result.stdout)
        self.assertIn("waits: ok — berth overlap: crates/shared, src/panel.py; blocker "
                      + "01a036fa-b70a-7e72-89ae-0facf1976ed1; the holder API must land first",
                      result.stdout)

    def test_waits_rejects_unknown_berth_status_and_non_json_output(self) -> None:
        cases = (
            (json.dumps({"status": "busy", "message": "the ledger is locked"}) + "\n", "4", "busy", "the ledger is locked"),
            ("not berth json\n", "1", "not berth json", ""),
        )
        for content, exit_code, expected, message in cases:
            with self.subTest(content=content):
                self.write(self.board, content)
                self.env["WAITING_TEST_BOARD_EXIT"] = exit_code
                result = self.run_waiting("waits")
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("waits: failed —", result.stdout)
                self.assertIn(expected, result.stdout)
                if message:
                    self.assertIn(message, result.stdout)
                self.assertNotIn("Traceback", result.stdout + result.stderr)

    def record_phase_event(self, moment: datetime, phase: str = "2", *, finished: bool = False) -> None:
        self.env["UNIT_HISTORY_DIR"] = str(self.root / "history")
        path = self.root / "history/runs/alpha.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        event = {"schema_version": 1, "event_type": "phase_finished" if finished else "phase_started",
                 "phase_id": phase, "working_dir": str(self.alpha), "timestamp_epoch": moment.timestamp()}
        with path.open("a", encoding="utf-8") as output:
            _ = output.write(json.dumps(event) + "\n")

    def agenda_log(self, start: datetime, *, wait: datetime | None = None) -> None:
        self.record_phase_event(start)
        events = [(start, self.producer_launch_line(start))]
        if wait is not None:
            events.append((wait, f"- {wait:%H:%M %Z}: block: {ALPHA} on {BETA} "
                                 + "(files: shared.txt), clears ~23:00"))
        self.write(self.log, "\n".join(("# Production log — example", *(line for _, line in sorted(events)), "")))

    def test_arbitrary_merge_subjects_preserve_merged_work_and_phase_start(self) -> None:
        from scripts.production.merge_checkpoint import MergedCheckpoint, merged_checkpoints
        from scripts.production.production_doc import read_production

        start = datetime.now(ZoneInfo("America/Los_Angeles")).replace(microsecond=0) - timedelta(hours=9)
        self.agenda_log(start)
        tip = self.commit(self.alpha, "alpha.txt", "completed work\n")
        with (self.root / "history/runs/alpha.jsonl").open("a") as output:
            _ = output.write(json.dumps({"schema_version": 1, "event_type": "checkpoint", "phase_id": "2",
                                         "working_dir": str(self.alpha), "checkpoint_commit": tip}) + "\n")
        for subject in ("Integrate completed work", "Merge unrelated words"):
            with self.subTest(subject=subject):
                if subject == "Integrate completed work":
                    _ = self.git("merge", "--no-ff", "-m", subject, "alpha-branch")
                else:
                    _ = self.git("commit", "--amend", "-m", subject)
                with mock.patch.dict(os.environ, self.env):
                    production = read_production("showrunner-example")
                    unit = next(row for row in waiting.units_from_doc(production) if row.name == ALPHA)
                    self.assertEqual(merged_checkpoints(production), (MergedCheckpoint(ALPHA, "2", tip),))
                    starts = progress_history.events_for_worktrees((unit.worktree,), frozenset({"phase_started"}))
                    self.assertEqual(waiting.current_phase(starts, unit), waiting.RecordedPhase("2", start))
                _ = (self.state / "agenda_seen.json").unlink(missing_ok=True)
                result = self.run_waiting("agenda", "--state-dir", str(self.state))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"{ALPHA}|{PHASE_IDENTITY}", result.stdout)

    def test_agenda_opens_phase_started_nine_hours_ago_only_once(self) -> None:
        start = datetime.now(ZoneInfo("America/Los_Angeles")) - timedelta(hours=9)
        self.log.unlink()
        self.record_phase_event(start)
        with mock.patch.object(progress_history, "events_for_worktrees",
                               wraps=progress_history.events_for_worktrees) as reads:
            first = self.run_waiting("agenda", "--state-dir", str(self.state))
        self.assertEqual(reads.call_count, 1)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(first.stdout.count(f"{ALPHA}|{PHASE_IDENTITY}"), 1)
        seen = cast(dict[str, object], json.loads((self.state / "agenda_seen.json").read_text()))
        self.assertIn(f"{ALPHA}|{PHASE_IDENTITY}", seen)
        repeated = self.run_waiting("agenda", "--state-dir", str(self.state))
        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        self.assertNotIn(f"{ALPHA}|{PHASE_IDENTITY}", repeated.stdout)


    def test_agenda_uses_the_recorded_phase_start_instead_of_git_commit_time(self) -> None:
        unit_tip = self.commit(self.alpha, "alpha.txt", "first phase\n")
        _ = self.git("merge", "--no-ff", "-m",
                     f"Merge {ALPHA} phase 1 ({unit_tip[:7]}) into production", "alpha-branch")
        merge_tip = self.git("rev-parse", "HEAD")
        old = datetime.now(ZoneInfo("America/Los_Angeles")) - timedelta(hours=9)
        self.record_phase_event(old)
        self.write(self.log, "\n".join((
            "# Production log — example",
            self.producer_merge_line(old, unit_tip, merge_tip),
            "",
        )))
        result = self.run_waiting("agenda", "--state-dir", str(self.state))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"{ALPHA}|{PHASE_IDENTITY}", result.stdout)

    def test_agenda_ignores_long_wait_when_phase_itself_is_short(self) -> None:
        start = datetime.now(ZoneInfo("America/Los_Angeles")) - timedelta(hours=1)
        old_wait = start - timedelta(hours=9)
        self.agenda_log(start, wait=old_wait)
        result = self.run_waiting("agenda", "--state-dir", str(self.state))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(f"{ALPHA}|{PHASE_IDENTITY}", result.stdout)
        self.assertFalse((self.state / "agenda_seen.json").exists())

    def test_agenda_uses_the_latest_unfinished_phase(self) -> None:
        now = datetime.now(ZoneInfo("America/Los_Angeles"))
        self.record_phase_event(now - timedelta(hours=10))
        self.record_phase_event(now - timedelta(hours=9), "3")
        self.record_phase_event(now - timedelta(hours=1), "3", finished=True)
        self.write(self.log, "### STATE\n" + f"{ALPHA}: Phase 3 of 3; last merged none; waits on none\n")
        result = self.run_waiting("agenda", "--state-dir", str(self.state))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"{ALPHA}|{PHASE_IDENTITY}", result.stdout)
        self.assertNotIn(f"{ALPHA}|Phase 3", result.stdout)
        (self.state / "agenda_seen.json").unlink()
        self.record_phase_event(now, finished=True)
        closed = self.run_waiting("agenda", "--state-dir", str(self.state))
        self.assertEqual(closed.returncode, 0, closed.stdout + closed.stderr)
        self.assertIn("agenda: ok — 0 new items", closed.stdout)
        self.assertFalse((self.state / "agenda_seen.json").exists())

    def test_agenda_keeps_a_phase_seen_with_its_old_label(self) -> None:
        now = datetime.now(ZoneInfo("America/Los_Angeles"))
        self.record_phase_event(now - timedelta(hours=9))
        self.write(self.state / "agenda_seen.json", json.dumps({f"{ALPHA}|Phase 2 of 3": True}))
        result = self.run_waiting("agenda", "--state-dir", str(self.state))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("agenda: ok — 0 new items", result.stdout)

    def test_log_timeline_spans_two_midnights_for_waits_and_first_phase(self) -> None:
        now = datetime.now(ZoneInfo("America/Los_Angeles")).replace(second=0, microsecond=0)
        moments = [now - timedelta(hours=hours) for hours in (50, 40, 26, 14, 2)]
        start = moments[0]
        self.record_phase_event(start)
        lines = [
            "# Production log — example",
            self.producer_launch_line(start),
            f"- {start:%H:%M %Z}: block: {ALPHA} on {BETA} (files: shared.txt), clears ~23:00",
            *(f"- {moment:%H:%M %Z}: tick marker {index}" for index, moment in enumerate(moments[1:], 1)),
            "",
        ]
        self.write(self.log, "\n".join(lines))
        output = io.StringIO()
        clock = mock.Mock(wraps=datetime, now=mock.Mock(return_value=now))
        with mock.patch.dict(os.environ, self.env), mock.patch.object(waiting, "datetime", clock), redirect_stdout(output):
            waiting.waits(production_doc.read_production("showrunner-example"))
        found = re.search(r"open (\d+) minutes", output.getvalue())
        self.assertIsNotNone(found, output.getvalue())
        age = int(found.group(1)) if found else 0
        self.assertEqual(age, 3000)
        agenda = self.run_waiting("agenda", "--state-dir", str(self.state))
        self.assertEqual(agenda.returncode, 0, agenda.stdout + agenda.stderr)
        self.assertIn(f"{ALPHA}|{PHASE_IDENTITY}", agenda.stdout)


    def test_removed_quota_subcommand_refuses_without_sending(self) -> None:
        result = self.run_waiting("quota", "--notice", "Codex usage exhausted", "--state-dir", str(self.state))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertFalse(self.sends.exists())
        self.assertEqual(list(self.state.glob("*quota*")), [])

    def test_agenda_uses_unit_records_without_the_merge_branch(self) -> None:
        start = datetime.now(ZoneInfo("America/Los_Angeles")) - timedelta(hours=9)
        self.agenda_log(start)
        self.write(self.doc, self.doc.read_text(encoding="utf-8").replace(
            "- **Merge branch:** `production`", "- **Merge branch:** `missing-merge-branch`"))
        result = self.run_waiting("agenda", "--state-dir", str(self.state))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"{ALPHA}|{PHASE_IDENTITY}", result.stdout)
        self.assertNotIn("Traceback", result.stdout + result.stderr)

    def test_showrunner_uses_one_state_directory_for_waiting_records(self) -> None:
        root = SCRIPT.parents[2]
        produce = (root / "commands/showrunner/produce.md").read_text(encoding="utf-8")
        self.assertIn("`WAITING_STATE_DIR` — `<STATE_DIR>/waiting_state`", produce)
        calls = cast(list[str], re.findall(r"`([^`]*scripts/production/waiting\.py[^`]*)`", produce))
        for action in ("scratch-test", "agenda", "eta-request"):
            matches = [call for call in calls if f"waiting.py {action}" in call]
            self.assertTrue(matches, action)
            self.assertTrue(all("--state-dir WAITING_STATE_DIR" in call for call in matches), action)

    def test_showrunner_says_an_unmeasured_eta_request_cannot_repeat(self) -> None:
        produce = (SCRIPT.parents[2] / "commands/showrunner/produce.md").read_text(encoding="utf-8")
        unmeasured = produce.split("**Unmeasured ETAs.**", 1)[1].split("- **No footer.**", 1)[0]
        self.assertNotIn("Ask again only if", unmeasured)
        self.assertIn("the command will not repeat the request", unmeasured)


    def test_agenda_contract_has_no_quota_hold_protocol(self) -> None:
        root = SCRIPT.parents[2]
        produce = (root / "commands/showrunner/produce.md").read_text()
        self.assertNotIn("<QuotaAlert>", produce)
        nested = " ".join(produce.split("- **Nested showrunners.**", 1)[1].split("- **What reaches the user:**", 1)[0].split())
        self.assertIn("never copy a lower showrunner's item into your own `open_for_user`", nested)
        self.assertIn("Do not send it to the root, which shows only its own production", nested)
        agenda = " ".join(produce.split("<Agenda>", 1)[1].split("</Agenda>", 1)[0].split())
        self.assertIn("`- HH:MM <zone>: agenda: <item>`", agenda)
        self.assertEqual(agenda.count("`For discussion with you`"), 1)
        self.assertIn("`- HH:MM <zone>: agenda closed: <item>: <what was decided>`", agenda)

if __name__ == "__main__":
    _ = unittest.main()
