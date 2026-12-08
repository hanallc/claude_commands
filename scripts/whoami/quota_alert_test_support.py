"""Isolated account, registry and delivery fixtures for quota-alert tests."""

from __future__ import annotations

import io
import base64
import hashlib
import json
import os
import subprocess
import shutil
import sys
import tempfile
import unittest
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager, redirect_stderr
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import ClassVar, Literal, cast, override
from unittest import mock
from uuid import uuid4

from scripts.lib import conf
from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.message import session_send
from scripts.lib.test_models_registry import ExactRows, registry_text, write_registry
from scripts.whoami.credit_accounts_test_support import hold_credit_accounts, set_credits
from scripts.whoami.account_test_support import create_claude_account, store_usage


from scripts.whoami import quota_alert
from scripts.notify.push_texts import RenderedPush
from scripts.whoami import agent_accounts
from scripts.whoami.agent_accounts import ClaudeAccountsInUse, CodexHomeSource, Quota, Report
from scripts.whoami import agent_notes
from scripts.whoami import session_table
from scripts.whoami import note_file
from scripts.whoami import account
from scripts.whoami import usage_store
from scripts.whoami.agent_notes import local_reset
from scripts.whoami.note_file import read_note
from scripts.accounts import accounts, moves, next_moves, role_map, worker_names
from scripts.production import codex_hard_stop, showrunners
from scripts.production.codex_hard_stop_test_support import isolated_hard_stop
from scripts.production.staff_test_support import isolated_staff_file, fixture_member

from scripts.message import send
from scripts.notify.user_action import ActionRequired, UserAction, parse_user_action

Notes = list[quota_alert.AgentNote]

REGISTRY = registry_text({
    'assignments': ExactRows({'direct': 'codex', 'cli': 'claude',
                              'design_roles': 'codex   # a trailing comment'}),
    'direct.codex': ExactRows({'impl': 'gpt-6-sol:high'}),
    'direct.claude': ExactRows({'impl': 'opus:high'}),
    'cli.codex': ExactRows({}),
    'cli.claude': ExactRows({}),
    'design_roles.codex': ExactRows({'reviewer': 'gpt-6-sol:xhigh'}),
    'design_roles.claude': ExactRows({'reviewer': 'opus:max'}),
    'codex.agents': ExactRows({'gpt-6-sol': 'low,medium,high,xhigh,max'}),
    'claude.agents': ExactRows({'opus': 'low,medium,high,xhigh,max', 'sonnet': 'low,medium,high'}),
    'claude.families': ExactRows({'opus': 'opus', 'sonnet': 'sonnet'}),
})


def save_claude_move_target(label: str, left: float | None, at: datetime, *, fable: float = 80,
                            reset: datetime | None = None, five_hour: usage_store.StoredWindow | None = None) -> None:
    login = f"{label}@example.invalid"
    if not accounts.account_dir(label).is_dir():
        seed = Path.home() / ".claude.json"
        if not seed.exists():
            _ = seed.write_text("{}")
        create_claude_account(label, login)
    credentials = accounts.account_dir(label) / ".credentials.json"
    _ = credentials.write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "fixture", "expiresAt": int((at + timedelta(days=2)).timestamp() * 1000),
    }}))
    window_reset = (reset or at + timedelta(days=1)).isoformat()
    quota = usage_store.StoredUsage()
    if left is not None:
        quota["weekly"] = usage_store.StoredWindow(left=left, at=at.isoformat(), resets=window_reset)
        quota["weekly_fable"] = usage_store.StoredWindow(left=fable, at=at.isoformat(), resets=window_reset)
    if five_hour is not None:
        quota["five_hour"] = five_hour
    store_usage("Claude", login, quota)


def save_default_claude_workers_target(left: float, at: datetime) -> None:
    save_claude_move_target("claude4", left, at)
    role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude4", "fixture", at.isoformat(),
                                                  move_id="fixture-showrunners"))


REAL_RECIPIENTS = quota_alert.recipients
REAL_TELL_USER = quota_alert.tell_user
REAL_RELAY = quota_alert.relay
REAL_SWAP = accounts.swap
REAL_LAUNCH_WORKER_MOVES = cast(Callable[[str, str], None], getattr(accounts, "_launch_worker_moves"))
REFUSAL_ACTION = "At chatgpt.com/codex/settings/usage, add credits for account codex1."


def manual_role_name(role: str) -> str:
    return f"i1716-{uuid4().hex[:8]}-1-{role}"


def set_workers_move_to_claude(setting: Literal["on", "off"]) -> None:
    path = conf.path("accounts")
    assert path.resolve().is_relative_to(Path.home().resolve())
    _ = write_config_fixture(path, f"# one of: on, off\ncodex_workers.move_to_claude={setting}\n")


@contextmanager
def manual_quota_role(name: str) -> Generator[None]:
    with mock.patch.dict(os.environ, {"QUOTA_TEST_ROLE": name}):
        assert quota_alert.quota_test_role() == name
        path = conf.path("accounts")
        original = path.read_bytes()
        set_workers_move_to_claude("off")
        try:
            yield
        finally:
            _ = path.write_bytes(original)


def seed_legacy_family_change(owner: agent_accounts.KnownCodexAccount, at: datetime,
                              kind: Literal["switch", "restoration"]) -> dict[str, dict[str, str]]:
    """Save the old quota state without running its family editor."""
    stamp = at.isoformat(timespec="seconds")
    fallback = {"at": stamp, "moved": ["direct", "design_roles"], "owner": {
        "home": str(owner.home), "login": owner.login, "label": owner.label,
    }}
    changes: dict[str, object] = {}
    if kind == "switch":
        changes["pending_switch"] = {"switch": fallback, "cause": "auto", "why": "auto: fixture-legacy-switch"}
    else:
        changes["switch"] = fallback
        changes["restoration_owed"] = {"routing": {
            "kind": "routed back", "at": stamp, "tool": "codex", "fallback_at": stamp,
            "owner": owner.label, "outcome": "restored", "restored": ["direct"], "kept": [], "failed": [],
        }, "notice": "Codex recovered: work moved back to Codex."}
    _ = quota_alert.STATE.write_text(json.dumps({"episodes": {}, **changes}))
    receipts: dict[str, dict[str, str]] = {}
    for change, state in changes.items():
        identity = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
        receipts[f"{change}:{identity}"] = {
            "kind": change, "identity": identity, "disposition": "closed under manual family selection",
        }
    return receipts


QuotaEntry = Literal["alert", "blocked", "refresh", "timer"]


def run_quota_entry(case: CodexZeroEpisodeFixture, host: str, entry: QuotaEntry, *, left: int = 0) -> subprocess.CompletedProcess[str]:
    """Run the CLI or timer in a new process with private state and fixture delivery."""
    assert Path.home() == case.root and os.environ.get("QUOTA_TEST_ROLE")
    checkout = Path(__file__).resolve().parents[2]
    peer_map = role_map.encode_role_map(role_map.read_authoritative_role_map())
    environment = {**os.environ, "CODEX_HOME": str(case.root / ".codex1")}
    program = "import sys; from scripts.whoami.quota_alert_test_support import quota_entry_case; quota_entry_case(sys.argv[1:])"
    return subprocess.run([str(checkout / "scripts/lib/py"), "-c", program, host, entry, case.now.isoformat(),
                           str(left), json.dumps(sorted(case.credits)), peer_map], cwd=checkout, env=environment,
                          text=True, capture_output=True, check=False, timeout=TEST_HANG_GUARD_SECS)


def quota_entry_case(arguments: list[str]) -> None:
    from scripts.accounts import refusal_watch
    from scripts.lib import live_settings, mac_wake
    from scripts.maintenance import agent_notes_job
    from scripts.whoami import codex_pacer, quota_state

    host, entry, observed, left, credits, peer_map = arguments
    source = CodexZeroEpisodeFixture()
    source.root = Path.home()
    source.now = datetime.fromisoformat(observed)
    readings = source.readings(source.now, left=int(left))
    reports = [checked.report for checked in readings.checked_homes]

    def deliver(push: RenderedPush) -> quota_alert.PushSent:
        print(f"phone {push.id}: {push.title}")
        return quota_alert.PushSent()

    def read_peer(command: tuple[str, ...], **_options: object) -> str:
        assert host == "mac", command
        match command:
            case ("role-map-read",):
                return peer_map
            case ("next-read",):
                return next_moves.read_next_move_log_text()
            case _:
                raise AssertionError(f"unexpected peer command {command}")

    with ExitStack() as scope:
        _ = scope.enter_context(isolated_hard_stop())
        _ = scope.enter_context(worker_mode_broadcasts())
        _ = scope.enter_context(mock.patch.object(role_map, "is_role_map_host", return_value=host == "natedev"))
        peer = scope.enter_context(mock.patch.object(role_map, "ssh_role_map", side_effect=read_peer))
        _ = scope.enter_context(mock.patch.object(quota_alert, "STATE", quota_state.state_path()))
        _ = scope.enter_context(mock.patch.object(quota_alert, "edit_registry", side_effect=AssertionError("quota edited the saved family")))
        _ = scope.enter_context(mock.patch.object(quota_alert, "tell_user", side_effect=deliver))
        _ = scope.enter_context(mock.patch.object(quota_alert, "relay", return_value=None))
        _ = scope.enter_context(mock.patch.object(note_file, "AGENTS_DIR", source.root))
        _ = scope.enter_context(mock.patch.object(agent_notes, "watch_usage", return_value=[]))
        _ = scope.enter_context(mock.patch.object(agent_notes, "mark_tier"))
        _ = scope.enter_context(mock.patch.object(agent_notes, "current_session", return_value=None))
        _ = scope.enter_context(mock.patch.object(refusal_watch, "run", return_value=[]))
        _ = scope.enter_context(mock.patch.object(codex_pacer, "tick"))
        _ = scope.enter_context(mock.patch.object(live_settings, "publish_waiting", return_value=[]))
        _ = scope.enter_context(mock.patch.object(mac_wake, "start", return_value=[]))
        _ = scope.enter_context(mock.patch.object(session_table, "live_sessions", return_value=session_table.ReadSessions({}, frozenset())))
        _ = scope.enter_context(mock.patch.object(agent_accounts, "prepare_codex_home", return_value=agent_accounts.CodexHomePrepared()))
        allowed_credits = frozenset(cast(list[str], json.loads(credits)))
        _ = scope.enter_context(mock.patch.object(agent_accounts, "codex_credit_accounts", return_value=allowed_credits))
        _ = scope.enter_context(mock.patch.object(accounts, "swap", side_effect=AssertionError("unexpected account move")))
        _ = scope.enter_context(mock.patch("socket.gethostname", return_value=host))
        workers_home = agent_accounts.observe_workers_home()
        assert workers_home == source.root / ".codex1", workers_home
        selection = accounts.claude_account_selection()
        signature = agent_notes.timer_usage_signature(selection, workers_home)
        usage_store.save_timer_usage(signature, reports, source.now)
        if host == "mac":
            assert peer.called
        else:
            peer.assert_not_called()
        if entry == "timer":
            sys.argv = ["agent_notes_job.py", "--part", "quota"]
            raise SystemExit(agent_notes_job.main())

        updated = agent_notes.UpdatedAgentNotes((), quota_alert.codex_alert_pass(workers_home, reports, source.now))
        _ = scope.enter_context(mock.patch.object(agent_notes, "update_alert_pass", return_value=updated))
        if entry == "blocked":
            sys.argv = ["agent_notes.py", "blocked", str(workers_home), "account1@example.invalid", "codex1", "--window", "weekly"]
            _ = scope.enter_context(mock.patch.object(quota_alert, "resolve_codex_readings", return_value=updated.codex_readings))
        else:
            sys.argv = ["agent_notes.py", "refresh"] if entry == "refresh" else ["agent_notes.py"]
        agent_notes.main()


def fresh_worker_launch(registry: Path, name: str, host: str) -> subprocess.CompletedProcess[str]:
    """Admit a worker with the saved registry through the normal pane launcher."""
    checkout = Path(__file__).resolve().parents[2]
    program = "import sys; from scripts.whoami.quota_alert_test_support import launch_saved_worker; launch_saved_worker(*sys.argv[1:])"
    return subprocess.run([str(checkout / "scripts/lib/py"), "-c", program, str(registry), name, host],
                          cwd=checkout, text=True, capture_output=True, check=False, timeout=TEST_HANG_GUARD_SECS)


def launch_saved_worker(registry: str, name: str, host: str) -> None:
    from scripts.herdr import worker_panes
    from scripts.herdr.test_worker_panes import WorkerPaneTests
    from scripts.production import staff

    fixture = WorkerPaneTests()
    result_output = sys.stdout
    with ExitStack() as scope:
        _ = scope.callback(fixture.doCleanups)
        fixture.setUp()
        assert host in ("natedev", "mac")
        _ = scope.enter_context(fixture.machine(host))
        saved = Path(registry).read_bytes()
        _ = conf.path("models").write_bytes(saved)
        suffix = name.removesuffix("-impl")
        runner = fixture_member("showrunner", name=suffix + "-runner")
        worktree = fixture.root / "quota-worker"
        worktree.mkdir()
        parent = fixture_member("unit", name=suffix, parent=runner.id, worktree=staff.PresentWorktree(host, worktree))
        fixture.world.remove_pane("w1:p0")
        fixture.world.add(parent, "w1:p0")
        fixture.parent_id = parent.id
        opened = fixture.start(name)
        assert isinstance(opened, worker_panes.OpenWorker), opened
        assert opened.row.name == name
        (native, arguments, _), = fixture.world.requests
        backend = staff.backend(opened.row)
        assert isinstance(backend, (staff.ClaudeBackend, staff.CodexBackend)) and backend.family == native
        print(native, *arguments, sep="\n", file=result_output)


class WorkerModeRequests(list[list[str]]):
    """Notice requests; `stops` holds the requests that stop the Codex workers, `fyi` each producer copy."""

    def __init__(self) -> None:
        super().__init__()
        self.stops: list[list[str]] = []
        self.commands: list[list[str]] = []
        self.fyi: list[tuple[str, str]] = []
        self.account_cleanups: list[tuple[Path, str]] = []

    def finish_account_cleanups(self, result: int = 0) -> None:
        for home, token in self.account_cleanups:
            _ = quota_alert.run_weekly_zero_cleanup(home, token, lambda _workers: result)
        self.account_cleanups.clear()


    def record_command(self, arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        if "--no-block" in arguments:
            self.commands.append(arguments.copy())
            script = arguments.index("--") + 2
            if Path(arguments[script]).name == "send.py":
                self.fyi.append((arguments[arguments.index("--to") + 1], arguments[arguments.index("--text") + 1]))
            elif "--from" in arguments:
                self.append(arguments[arguments.index("--from"):])
            else:
                self.stops.append([Path(arguments[script]).name, *arguments[script + 1:]])
                environment = dict(argument.removeprefix("--setenv=").split("=", 1)
                                   for argument in arguments[:script] if argument.startswith("--setenv="))
                if token := environment.get(codex_hard_stop.CLEANUP_REQUEST_ENV):
                    self.account_cleanups.append((Path(environment[codex_hard_stop.CLEANUP_HOME_ENV]), token))
            return subprocess.CompletedProcess(arguments, 0, "", "")
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        return run(arguments, **options)


@contextmanager
def worker_mode_broadcasts() -> Generator[WorkerModeRequests]:
    """Record notice and worker stop requests without starting transient units."""
    sent = WorkerModeRequests()

    class NoticeProcesses:
        @staticmethod
        def run(arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            return sent.record_command(arguments, **options)

        def __getattr__(self, name: str) -> object:
            return cast(object, getattr(subprocess, name))

    with mock.patch.object(quota_alert, "subprocess", NoticeProcesses()):
        yield sent


def running(*names: str) -> list[quota_alert.Showrunner]:
    """Running showrunners called `names`, as their update timers and session records would give them."""
    return [quota_alert.Showrunner(session=name, socket=f"/{name}.sock", name=name,
                                   zone="America/Los_Angeles", doc="") for name in names]


def configured_recipients(config: quota_alert.Config, here: str | None = None) -> list[str]:
    del config
    return [name for name in ("natedev", "boss of bosses") if name != here]


def setUpModule() -> None:
    """Isolate the process table, time zone, and role map."""
    _ = unittest.enterModuleContext(isolated_hard_stop())
    _ = cast(object, unittest.enterModuleContext(mock.patch.dict(os.environ, {"USER_ZONE": "America/Los_Angeles"})))
    _ = os.environ.pop("QUOTA_TEST_ROLE", None)
    _ = unittest.enterModuleContext(mock.patch.object(role_map, "is_role_map_host", return_value=True))
    _ = unittest.enterModuleContext(mock.patch.object(role_map, "ssh_role_map", side_effect=AssertionError("unexpected ssh")))
    root = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory())).resolve()
    _ = unittest.enterModuleContext(mock.patch.object(showrunners, "NOTIFIER_STATE_DIR", root))


def fixture_configuration(root: Path) -> dict[str, str]:
    """Set the private model, CLI and worker mode fixtures."""
    configuration = root / "config"
    if not (configuration / "models.conf").exists():
        _ = write_registry(configuration / "models.conf", base_text=REGISTRY)
    if not (configuration / "cli.conf").exists():
        write_quota_cli_fixture(configuration / "cli.conf")
    environment = config_environment(configuration)
    _ = write_config_fixture(configuration / "accounts.conf",
        "no_worker_mode_on=Codex workers have no capacity. Send no assign. Do your current work yourself: "
        + "write the code, run the tests and do the reviews directly. Keep to this rule until the workers-back notice arrives.\n"
        + "no_worker_mode_off=Codex workers are up again. Use workers again. This notice ends no-worker mode.\n"
        + "no_worker_mode_fyi=morty dwight\nusage_stale_minutes=10\nrefusal_reset_wait_minutes=20\n"
        + "half_point_pace_minutes=30\nhold_default_minutes=40\ncodex_workers.move_to_claude=on\n")
    return environment


def write_quota_cli_fixture(path: Path) -> None:
    """Supply model rows for both CLI families in quota tests."""
    _ = path.write_text(
        "merge_branch.codex.model=gpt-6-sol:high\ninteractive.codex.model=gpt-6-sol:high\n"
        + "merge_branch.claude.model=sonnet:high\ninteractive.claude.model=opus:max\n")


def select_fixture_registry(test: unittest.TestCase, root: Path) -> Path:
    """Select the fixture registry for both Python and shell readers."""
    _ = cast(object, test.enterContext(mock.patch.dict(os.environ, fixture_configuration(root))))
    return conf.path("models")


class QuotaReminderFixture(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root: Path = Path()
        self.now: datetime = datetime.now(timezone.utc).replace(microsecond=0)
        self.resets: str = local_reset(self.now + timedelta(days=2))
        self.failing: set[str] = set()
        self.sent: list[tuple[str, str]] = []
        self.push_errors: list[quota_alert.PushDelivery] = []
        self.pushed: list[tuple[str, str, quota_alert.Ask]] = []
        self.noted: list[RenderedPush] = []
        self.broadcasts: WorkerModeRequests = WorkerModeRequests()
        self.credits: set[str] = set()

    @override
    def setUp(self) -> None:
        self.root = self.fixture_root()
        self.credits = hold_credit_accounts(self)
        _ = self.enterContext(mock.patch("socket.gethostname", return_value=role_map.ROLE_MAP_HOST))
        self.broadcasts = self.enterContext(worker_mode_broadcasts())
        _ = self.enterContext(mock.patch.object(accounts, "_launch_worker_moves", return_value=None))
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        _ = (self.root / "staff.json").write_text('{"schema":2,"rows":[]}\n')
        _ = self.enterContext(mock.patch.object(session_table, "live_sessions", return_value=session_table.ReadSessions({}, frozenset())))
        _ = select_fixture_registry(self, self.root)
        environment_context = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.root), "AGENT_NOTES_DIR": str(self.root),
            "XDG_STATE_HOME": str(self.root / "state"),
        })))
        del environment_context
        self.prepare_files()
        _ = self.enterContext(mock.patch.object(accounts, "_launch_worker_moves", return_value=None))
        _ = self.enterContext(mock.patch.object(note_file, "AGENTS_DIR", self.root))
        _ = self.enterContext(mock.patch.object(agent_notes, "READINGS_LOG", self.root / "readings.jsonl"))
        for name, value in (("STATE", self.root / "state.json"), ("relay", self.relay),
                            ("tell_user", self.tell_user)):
            patcher = mock.patch.object(quota_alert, name, value)
            _ = patcher.start()
            self.addCleanup(patcher.stop)
        recipients_patch = mock.patch.object(quota_alert, "recipients", configured_recipients)
        _ = recipients_patch.start()
        self.addCleanup(recipients_patch.stop)
        # A fresh sync stamp and no Codex config keep models_config.sh from syncing the catalog into the fixture.
        synced = self.root / "catalog synced"
        for key, value in (("CODEX_CATALOG_SYNC_STATE_FILE", synced), ("CODEX_CONFIG_FILE", self.root / "absent"),
                           ("CODEX_MODELS_CACHE_FILE", self.root / "absent")):
            self.addCleanup(self.restore_environment, key, os.environ.get(key))
            os.environ[key] = str(value)

    def fixture_root(self) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name).resolve()

    def prepare_files(self) -> None:
        """Write the immutable starting account and registry documents."""
        state = worker_names.migrated_accounts_state(self.root)
        state.file.parent.mkdir(parents=True)
        _ = state.file.write_text(json.dumps({"workers": "codex1"}))
        _ = (self.root / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "someone@example.com"}}))
        codex_home = self.root / ".codex"
        codex_home.mkdir()
        claims = base64.urlsafe_b64encode(json.dumps({"email": "someone@example.com"}).encode()).decode().rstrip("=")
        _ = (codex_home / "auth.json").write_text(json.dumps({"tokens": {"id_token": f"header.{claims}.signature"}}))
        _ = (self.root / "config/showrunners.conf").write_text(("""# range: 0..
threshold_percent=1
# range: 0..
stall_minutes=5
faults_to=natedev
always=natedev
"""))
        _ = write_registry(self.root / "config/models.conf", base_text=REGISTRY)
        write_quota_cli_fixture(self.root / "config/cli.conf")
        (self.root / "catalog synced").touch()

    @staticmethod
    def restore_environment(key: str, value: str | None) -> None:
        if value is None:
            _ = os.environ.pop(key, None)
        else:
            os.environ[key] = value

    def relay(self, recipient: str, text: str, key: str | None) -> str | None:
        del key
        self.sent.append((recipient, text))
        return "not reachable" if recipient in self.failing else None

    def tell_user(self, push: RenderedPush) -> quota_alert.PushDelivery:
        """Record direct delivery so no test can reach send.py's real user channel."""
        self.assertNotIn("/", push.body)
        self.assertNotIn("@", push.body)
        if push.need == "note":
            self.noted.append(push)
            return self.push_errors.pop(0) if self.push_errors else quota_alert.PushSent()
        assert isinstance(push.action, ActionRequired)
        assert push.need in ("decision", "blocked")
        self.pushed.append((push.title, push.body, quota_alert.Ask(push.need, push.action.text)))
        return self.push_errors.pop(0) if self.push_errors else quota_alert.PushSent()

    def user_sends(self, deliver: Callable[[], object]) -> dict[str, tuple[str, UserAction]]:
        """Each user message the real tell_user sends during `deliver`, by title, as send.py's parser takes it.

        subprocess.run is faked, so nothing is sent; a command line send.py refuses fails the test with its reason.
        """
        commands: list[list[str]] = []

        def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, "SENT: to the user", "")

        with mock.patch.object(quota_alert, "tell_user", REAL_TELL_USER), mock.patch.object(subprocess, "run", run):
            _ = deliver()
        sends: dict[str, tuple[str, UserAction]] = {}
        for command in commands:
            self.assertEqual(command[:2], [sys.executable, str(session_send.SEND_SCRIPT)])
            with redirect_stderr(io.StringIO()) as refusal:
                try:
                    options = send.parse(command[2:])
                except SystemExit:
                    self.fail(f"send.py refused {command[2:]}: {refusal.getvalue().strip().splitlines()[-1]}")
            from scripts.notify.push_texts import render
            values = dict(value.split("=", 1) for value in command[command.index("--text-id") + 2:] if "=" in value)
            push = render(command[command.index("--text-id") + 1], **values)
            options = options._replace(summary=push.title, action=push.action)
            assert options.summary is not None and not isinstance(options.action, send.NoUserRecipient)
            if isinstance(options.action, ActionRequired):
                # Placeholder text such as "none" or "n/a" is refused.
                self.assertEqual(parse_user_action(options.action.text, no_action=False), options.action)
            sends[options.summary] = (options.need, options.action)
        return sends

    def recipients(self) -> list[str]:
        found = sorted(recipient for recipient, _ in self.sent)
        self.sent.clear()
        return found

    def note(self, name: str, state: str, left: str, resets: str | None = None, *,
             credit_balance: str | None = None, limit_reset_count: str | None = None,
             login: str = "someone@example.com") -> quota_alert.AgentNote:
        path = self.root / name
        extras = "".join(f"{key}: {value}\n" for key, value in (
            ("credit_balance", credit_balance), ("limit_reset_count", limit_reset_count)) if value is not None)
        _ = path.write_text(f"---\nlogin: {login}\nresets: {resets or self.resets}\n"
                            + f"role: {'worker' if state == 'active' and name.startswith('codex') else 'unit' if state == 'active' else '[]'}\nsessions: 0\nweekly_remaining_usage: {left}\n{extras}---\n")
        note = read_note(path)
        assert isinstance(note, note_file.Note)
        return note

    def alert_readings(self, notes: Notes, now: datetime) -> quota_alert.CodexAlertPassReadings:
        selected = next((note for note in notes if note.tool == "codex" and "worker" in note.get_list("role")), None)
        home = self.root / ".codex"
        workers = accounts.CodexWorkersAccount(label=selected.label if selected is not None else "~/.codex", home=home)
        if selected is None:
            return quota_alert.CodexAlertPassReadings(workers,
                agent_accounts.UnknownCodexAccount(home, "fixture has no selected Codex account"), ())
        account = agent_accounts.KnownCodexAccount(home, selected.get("login") or "someone@example.com",
                                               selected.label)
        left = selected.get("weekly_remaining_usage") or "null"
        reset = datetime.fromisoformat(selected.get("resets") or self.resets).astimezone(timezone.utc)
        live = Report("Codex", email=account.login, source=CodexHomeSource(home),
            quotas=[Quota("Weekly", 100 - float(left), reset)] if left != "null" else [],
            five_hour=Quota("5-hour", 0, reset), credit_balance=selected.get("credit_balance"))
        return quota_alert.CodexAlertPassReadings(workers, account,
            (quota_alert.CodexHomeReading(home, live, now),))

    def alert(self, notes: Notes, now: datetime | None = None, *,
              selection: ClaudeAccountsInUse | quota_alert.ReadCurrentClaudeSelection =
              quota_alert.READ_CURRENT_CLAUDE_SELECTION) -> list[str]:
        checked = now or self.now
        return quota_alert.alert(notes, checked, selection=selection,
                                  codex_readings=self.alert_readings(notes, checked))

    def block(self, notes: Notes, now: datetime | None = None, *,
              selection: quota_alert.CodexAlertPassReadings | quota_alert.ReadCurrentCodexReadings =
              quota_alert.READ_CURRENT_CODEX_READINGS) -> list[str]:
        checked = now or self.now
        readings = self.alert_readings(notes, checked) if isinstance(selection, quota_alert.ReadCurrentCodexReadings) else selection
        assert not isinstance(readings.selected_account, agent_accounts.NoWorkersHome)
        return quota_alert.blocked(notes, readings.selected_account, checked, selection=readings).lines

    def refresh(self, notes: Notes, here: str | None, now: datetime | None = None) -> list[str]:
        checked = now or self.now
        return quota_alert.refresh(notes, here, checked, codex_readings=self.alert_readings(notes, checked))

    def set_claude_activity(self, label: str) -> None:
        from scripts.message import sessions
        identity = accounts.account_identity(accounts.account_dir(label))
        assert isinstance(identity, agent_accounts.NumberedAccount)
        _ = self.enterContext(mock.patch.object(sessions, "live_sessions", return_value=[sessions.SessionRecord(
            pid=43210, sessionId="activity-fixture", name="live unit", messagingSocketPath="/fixture.sock",
            updatedAt=1, tmux="", formerNames=[])]))
        _ = self.enterContext(mock.patch.object(account, "account_of",
            return_value=account.Account("claude", identity.login, identity.label)))

    def configure_move_models(self, *, units: str = "opus") -> None:
        _ = write_registry(conf.path("models"), {
            "claude.agents": {"fable": "high"},
            "claude.families": {"opus": "opus", "fable": "fable"},
            "production.claude": {"director": f"{units}:high", "showrunner": "opus:high"},
            "roles": {"producer.model": "claude:opus:high"},
        }, update=True)

    def save_move_target(self, label: str, left: float | None, at: datetime, *, fable: float = 80,
                         reset: datetime | None = None, five_hour: usage_store.StoredWindow | None = None) -> None:
        save_claude_move_target(label, left, at, fable=fable, reset=reset, five_hour=five_hour)

    def configure_claude_roles(self) -> None:
        _ = (self.root / ".claude").mkdir(exist_ok=True)
        _ = (self.root / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": "showrunner@example.invalid"}}), encoding="utf-8",
        )
        for label, login in (("claude1", "spare@example.invalid"), ("claude2", "showrunner@example.invalid"), ("claude3", "unit@example.invalid")):
            create_claude_account(label, login)
        self.set_claude_activity("claude3")

    def assignments(self) -> dict[str, str]:
        return quota_alert.registry_assignments()

    def refuse(self) -> str:
        """Codex refused work for quota while codex1 is out of its week; the first log line."""
        return next(line for line in self.block([self.note("codex1.md", "active", "0")], self.now)
                    if line.startswith(("switched to claude", "switch to claude")))

    def routing_entries(self) -> list[dict[str, object]]:
        path = moves.store_file()
        if not path.exists():
            return []
        entries = [cast(dict[str, object], json.loads(line)) for line in path.read_text().splitlines()]
        return [entry for entry in entries if entry.get("kind") in
                ("routed to claude", "routed back", "routing not restored")]

class SeededQuotaReminderFixture(QuotaReminderFixture):
    """Copy a class's account and registry seed to the same private path per test.

    Python alert logic and the real Bash registry editor remain unchanged. Other
    users of QuotaReminderFixture keep their original per-test construction.
    """

    seed: ClassVar[Path]
    case: ClassVar[Path]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        directory = tempfile.TemporaryDirectory(prefix="quota-reminder-test-")
        cls.addClassCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        cls.seed, cls.case = root / "seed", root / "case"
        cls.seed.mkdir()
        _ = cast(object, cls.enterClassContext(mock.patch.dict(os.environ, fixture_configuration(cls.seed))))
        builder = cls()
        builder.root = cls.seed
        QuotaReminderFixture.prepare_files(builder)

    @override
    def fixture_root(self) -> Path:
        _ = shutil.copytree(self.seed, self.case)
        self.addCleanup(shutil.rmtree, self.case)
        return self.case

    @override
    def prepare_files(self) -> None:
        # fixture_root has restored the class seed, including its sync stamp.
        pass


def complete_worker_moves(readings: quota_alert.CodexAlertPassReadings,
                          now: datetime) -> quota_alert.CodexAlertPassReadings:
    """Run the private detached move, then let the next pass consume its result."""
    _ = accounts.move_workers(role_map.read_role_map().workers, follow_role=True)
    return quota_alert.run_workers_next_moves(readings, now)


class CodexZeroEpisodeFixture(unittest.TestCase):
    root: Path = Path()
    now: datetime = datetime.now(timezone.utc)

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.phone: mock.MagicMock = mock.MagicMock()
        self.relay: mock.MagicMock = mock.MagicMock()
        self.swap: mock.MagicMock = mock.MagicMock()
        self.credits: set[str] = set()
        self.broadcasts: WorkerModeRequests = WorkerModeRequests()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.broadcasts = self.enterContext(worker_mode_broadcasts())
        self.credits = hold_credit_accounts(self)
        _ = self.enterContext(mock.patch.object(accounts, "_launch_worker_moves", return_value=None))
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        _ = (self.root / "staff.json").write_text('{"schema":2,"rows":[]}\n')
        _ = fixture_member("producer", name="director")
        _ = fixture_member("showrunner", name="runner")
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        registry = select_fixture_registry(self, self.root)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **interpreter_cache_environment(self.root / "cache"), "HOME": str(self.root), "AGENT_NOTES_DIR": str(self.root), "USER_ZONE": "UTC",
            "XDG_STATE_HOME": str(self.root / "state"),
            "CODEX_CONFIG_FILE": str(self.root / "absent"), "CODEX_MODELS_CACHE_FILE": str(self.root / "absent"),
            "CODEX_CATALOG_SYNC_STATE_FILE": str(self.root / "synced"),
        })))
        (self.root / "synced").touch()
        _ = self.enterContext(mock.patch.object(note_file, "AGENTS_DIR", self.root))
        _ = self.enterContext(mock.patch.object(showrunners, "NOTIFIER_STATE_DIR", self.root / "notifier"))
        _ = self.enterContext(mock.patch.object(session_table, "live_sessions", return_value=session_table.ReadSessions({}, frozenset())))
        config = conf.path("showrunners")
        _ = config.write_text(("""# range: 0..
threshold_percent=1
# range: 0..
stall_minutes=5
faults_to=director
always=director
"""))
        _ = write_registry(registry, base_text=REGISTRY)
        write_quota_cli_fixture(registry.with_name("cli.conf"))
        quota_path = self.root / "state/quota_alert.json"
        quota_path.parent.mkdir(exist_ok=True)
        _ = self.enterContext(mock.patch.object(quota_alert, "STATE", quota_path))
        _ = self.enterContext(mock.patch.object(os, "uname", return_value=os.uname_result(
            ("Linux", "natedev", "fixture", "fixture", "x86_64"))))
        from scripts.whoami import run_out
        _ = self.enterContext(mock.patch.object(run_out, "READINGS_LOG", self.root / "readings.jsonl"))
        _ = self.enterContext(mock.patch.object(quota_alert, "showrunners_now", return_value=running("runner")))
        self.phone = self.enterContext(mock.patch.object(quota_alert, "tell_user", return_value=quota_alert.PushSent()))
        self.relay = self.enterContext(mock.patch.object(quota_alert, "relay", return_value=None))
        self.swap = self.enterContext(mock.patch.object(accounts, "swap", autospec=True, return_value=accounts.WorkersSwapStarted(())))
        _ = self.enterContext(mock.patch.object(agent_accounts, "prepare_codex_home", return_value=agent_accounts.CodexHomePrepared()))
        for number, folder in ((1, ".codex1"), (2, ".codex"), (3, ".codex3")):
            home = self.root / folder
            home.mkdir()
            claims = base64.urlsafe_b64encode(json.dumps({"email": f"account{number}@example.invalid"}).encode()).decode().rstrip("=")
            _ = (home / "auth.json").write_text(json.dumps({"tokens": {"id_token": f"header.{claims}.signature"}}))
            _ = self.note(number)
        accounts.set_role("workers", "codex1")

    def note(self, number: int, setting: str = "on", *, left: int = 0) -> quota_alert.AgentNote:
        path = self.root / f"codex{number}.md"
        _ = path.write_text(f"---\nlogin: account{number}@example.invalid\nrole: worker\nsessions: 0\n"
            + f"weekly_remaining_usage: {left}\ncredit_balance: 6370\n"
            + f"resets: {(self.now + timedelta(days=2)).isoformat()}\n---\n")
        if setting:
            set_credits(self.credits, f"codex{number}", setting)
        note = read_note(path)
        assert isinstance(note, note_file.Note)
        return note

    def finish_workers_move(self, *, succeeded: bool) -> None:
        request = next(entry for entry in reversed(moves.read_moves()) if entry["kind"] == "requested")
        common = moves.MoveCommon(at=request["at"], tool=request["tool"], subject=request["subject"],
                                  move_id=request["move_id"])
        if succeeded:
            moves.append_move(moves.ConfirmedMove(**common, kind="confirmed"))
        else:
            moves.append_move(moves.FailedMove(**common, kind="failed", reason="destination lost room"))

    def readings(self, now: datetime, *, selected: int = 1, left: int = 0,
                 balance: str | None = "6370", spare_left: int = 0,
                 spare_accounts: tuple[tuple[int, int, str], ...] = (),
                 spare_five_hour: tuple[tuple[int, int], ...] = ()) -> quota_alert.CodexAlertPassReadings:
        homes = {1: self.root / ".codex1", 2: self.root / ".codex", 3: self.root / ".codex3"}
        allowances = {number: (remaining, credits) for number, remaining, credits in spare_accounts}
        five_hour = dict(spare_five_hour)
        identity = agent_accounts.KnownCodexAccount(homes[selected], f"account{selected}@example.invalid", f"codex{selected}")
        reports = tuple(quota_alert.CodexHomeReading(home, Report("Codex",
            email=f"account{number}@example.invalid", source=CodexHomeSource(home),
            quotas=[Quota("Weekly", 100 - (left if number == selected else allowances.get(number, (spare_left, "0"))[0]),
                self.now + timedelta(days=number + 1))],
            five_hour=Quota("5-hour", 100 - five_hour.get(number, 100), now + timedelta(days=2)),
            credit_balance=balance if number == selected else allowances.get(number, (spare_left, "0"))[1]), now) for number, home in homes.items())
        return quota_alert.CodexAlertPassReadings(accounts.CodexWorkersAccount(identity.label, identity.home), identity, reports)

    def alert(self, now: datetime | None = None, *, selected: int = 1, left: int = 0,
              balance: str | None = "6370", spare_left: int = 0,
              spare_accounts: tuple[tuple[int, int, str], ...] = (),
              spare_five_hour: tuple[tuple[int, int], ...] = ()) -> list[str]:
        checked = now or self.now
        notes = [read_note(self.root / f"codex{number}.md") for number in (1, 2, 3)]
        lines = quota_alert.alert([note for note in notes if isinstance(note, note_file.Note)], checked,
            selection=ClaudeAccountsInUse(agent_accounts.UnreadableIdentity(Path.home() / ".claude", "fixture identity unavailable"), False, (), frozenset()),
            codex_readings=self.readings(checked, selected=selected, left=left, balance=balance,
                                        spare_left=spare_left, spare_accounts=spare_accounts,
                                        spare_five_hour=spare_five_hour))
        for call in self.phone.call_args_list:
            push = cast(RenderedPush, call.args[0])
            self.assertNotIn("default", (push.title + push.body).lower())
        for text in self.relayed_texts():
            self.assertNotIn("default", text.lower())
        return lines

    def stale_workers_target_readings(self, now: datetime) -> quota_alert.CodexAlertPassReadings:
        fresh = self.readings(now, left=0)
        checked = tuple(quota_alert.CodexHomeReading(home.home, home.report,
            self.now - timedelta(minutes=11) if home.home == self.root / ".codex3" else now)
            for home in fresh.checked_homes)
        stale = next(home for home in checked if home.home == self.root / ".codex3")
        usage_store.save([stale.report], stale.observed_at)
        return quota_alert.CodexAlertPassReadings(fresh.workers, fresh.selected_account, checked)

    def zero_pushes(self) -> list[RenderedPush]:
        return [push for call in self.phone.call_args_list
                if (push := cast(RenderedPush, call.args[0])).id != "quota.codex_next_move"]

    def select_units(self, label: str) -> None:
        """Write the role map's units selection."""
        path = role_map.groups_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"units": label}) + "\n", encoding="utf-8")

    def relayed_texts(self) -> list[str]:
        return [cast(str, call.args[1]) for call in self.relay.call_args_list]

    def history(self, balances: list[tuple[int, float]]) -> None:
        _ = (self.root / "readings.jsonl").write_text("".join(json.dumps({"account": "codex1",
            "at": (self.now + timedelta(minutes=minute)).isoformat(), "remaining": 0, "credits": value})
            + "\n" for minute, value in balances))

    def assert_queued_credits_wait_without_a_fallback_promise(self, target: str) -> None:
        head = next_moves.add_next_move("workers", 1, target)
        with mock.patch.object(quota_alert, "switch_to_claude", side_effect=AssertionError("queued credits routed work")):
            # An alternative target has no current reading, so the head cannot run.
            for minute in (0, 2):
                now = self.now + timedelta(minutes=minute)
                _ = quota_alert.alert([self.note(1), self.note(2), self.note(3)], now,
                    selection=ClaudeAccountsInUse(agent_accounts.UnreadableIdentity(
                        self.root / ".claude", "fixture identity unavailable"), False, (), frozenset()),
                    codex_readings=self.stale_workers_target_readings(now))
            push, = self.zero_pushes()
            self.assertEqual(push.id, "quota.paid_credits_queued")
            self.assertEqual(push.title, "codex1 uses credits until move: 6,370 left")
            self.assertEqual(push.body, "")
            from scripts.notify.push_texts import render
            self.assertEqual(push, render("quota.paid_credits_queued", **push.values))
            self.assertEqual(set(push.values), {"sender", "account", "machine", "credits", "refill", "credit_accounts"})
            self.assertEqual(push.values["credit_accounts"], "codex2 codex3 codex4")
            _ = self.note(1, "off")
            _ = self.alert(self.now + timedelta(minutes=4),
                spare_accounts=((3, 0, "0"),))
        self.swap.assert_not_called()
        self.assertFalse(any(row["kind"] == "requested" for row in moves.read_moves()))
        self.assertEqual(accounts.role_account("workers").label, "codex1")
        self.assertEqual(next_moves.read_next_moves(), (head,))


class CodexRerunFixture(CodexZeroEpisodeFixture):
    """Persist fake assignments while the real alert state and journal survive a stop."""

    @override
    def setUp(self) -> None:
        super().setUp()
        save_default_claude_workers_target(80, self.now)
        _ = (self.root / "rerun-assignments.json").write_text(json.dumps({
            "direct": "codex", "design_roles": "codex", "cli": "claude"}))
        _ = self.enterContext(mock.patch.object(quota_alert, "registry_assignments", side_effect=self.read_assignments))
        _ = self.enterContext(mock.patch.object(quota_alert, "edit_registry", side_effect=self.edit_assignments))
        _ = self.enterContext(mock.patch.object(accounts, "check_codex_target", return_value=
            accounts.SelectableCodexAccount(self.root / ".codex3", "account3@example.invalid", "codex3")))

    @override
    def note(self, number: int, setting: str = "off", *, left: int = 0) -> quota_alert.AgentNote:
        """Keep credits off so zero allowance tests a real fallback and its recovery."""
        return super().note(number, setting, left=left)

    @override
    def readings(self, now: datetime, *, selected: int = 1, left: int = 0,
                 balance: str | None = "6370", spare_left: int = 0,
                 spare_accounts: tuple[tuple[int, int, str], ...] = (),
                 spare_five_hour: tuple[tuple[int, int], ...] = ()) -> quota_alert.CodexAlertPassReadings:
        """Give recovery passes a current window after the original fixture window expires."""
        readings = super().readings(now, selected=selected, left=left, balance=balance, spare_left=spare_left,
                                    spare_accounts=spare_accounts, spare_five_hour=spare_five_hour)
        checked_homes: list[quota_alert.CodexHomeReading] = []
        for checked in readings.checked_homes:
            quotas = [replace(window, resets_at=now + timedelta(days=2))
                      if window.resets_at is not None and window.resets_at <= now else window
                      for window in checked.report.quotas]
            checked_homes.append(replace(checked, report=replace(checked.report, quotas=quotas)))
        return replace(readings, checked_homes=tuple(checked_homes))

    def read_assignments(self) -> dict[str, str]:
        return cast(dict[str, str], json.loads((self.root / "rerun-assignments.json").read_text()))

    def edit_assignments(self, editor: str, *arguments: str, checked_rows: str = "",
                         checked_default_account: str = "") -> str | None:
        del checked_rows, checked_default_account
        assignments = self.read_assignments()
        if editor == "agents_set_all_assignments":
            assignments = {key: arguments[0] if family in ("codex", "claude") else family
                           for key, family in assignments.items()}
        elif editor == "agents_set_assignment":
            assignments[arguments[0]] = arguments[1]
        else:
            raise AssertionError("unexpected registry editor")
        _ = (self.root / "rerun-assignments.json").write_text(json.dumps(assignments))
        return None
