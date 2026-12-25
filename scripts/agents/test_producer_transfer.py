"""A producer transfer gives the role to the calling conversation of either family."""
from __future__ import annotations

import io
import os
import time
import unittest
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from contextvars import Context
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, cast
from unittest.mock import Mock, patch
from uuid import uuid4

from scripts.accounts import accounts
from scripts.agents import pane_record, producer_transfer, remote, restart, shutdown, stop_resume
from scripts.agents.test_stop_resume import ProducerAdmissionWorld, producer_first_fixture
from scripts.herdr import herdr, pane_launch
from scripts.lib import build_folders, models_registry, folder_publication
from scripts.lib.socket_test_support import shared_socket_directory
from scripts.lib.test_models_registry import claude_catalog_environment, write_registry
from scripts.lint.memory_test_support import write_config_fixture, write_private_build_roots
from scripts.production import staff
from scripts.production.staff_test_support import fixture_list_producer, fixture_member, fixture_runtime_id

OLD_PANE = "w1:p7"
OLD_SESSION = staff.native_id(fixture_runtime_id("previous-dwight"))


class TransferFixture:
    """One live caller in its pane, and the calls that reach outside the transfer."""

    def __init__(self, world: ProducerAdmissionWorld) -> None:
        self.world: ProducerAdmissionWorld = world
        self.steps: list[str] = []
        self.old_panes: list[str] = [OLD_PANE]
        self.stops: bool = True
        self.closes: bool = True
        self.locked_at_restart: bool = False

    @property
    def registry(self) -> Path:
        return self.world.case.root / "configuration/models.conf"

    @property
    def staff_file(self) -> Path:
        return self.world.case.root / "staff.json"

    def state(self) -> tuple[bytes, bytes]:
        """The staff record and the registry: a refused or repeated transfer leaves both unchanged."""
        return (self.staff_file.read_bytes() if self.staff_file.exists() else b"", self.registry.read_bytes())

    def row_panes(self, rows: list[staff.StaffRow], client: herdr.Herdr) -> list[tuple[staff.StaffRow, str]]:
        del client
        self.steps.append("panes")
        return [(rows[0], pane) for pane in self.old_panes]

    def stop_row(self, row: staff.StaffRow, client: herdr.Herdr) -> bool:
        del client
        self.steps.append(f"stop {row.current_session}")
        return self.stops

    def close(self, pane: str, *, terminal: str = "") -> bool:
        del terminal
        self.steps.append(f"close {pane}")
        if self.closes:
            self.old_panes.remove(pane)
        return self.closes

    def title(self, row: str) -> bool:
        owner = staff.initial_snapshot().by_id(staff.StaffId(row))
        assert owner is not None
        self.steps.append(f"title {owner.name}")
        return True

    def restart(self, *, stop_all: bool, only: tuple[str, ...], why: str) -> int:
        row = staff.initial_snapshot().by_id(staff.StaffId(only[0]))
        assert stop_all and row is not None and f"transfer {row.name}" in why
        self.locked_at_restart = "STAFF_ROW_FD_" + row.id in os.environ
        self.steps.append(f"restart {row.current_session}")
        return 0

    def producer(self, session: str = OLD_SESSION, *, name: str = "dwight") -> staff.StaffRow:
        return fixture_member("producer", name=name, runtime_id=session,
                              doc=staff.LiveDoc(remote.local_machine(), self.world.folder / "current.md"))

    def transfer(self, name: str = "dwight") -> str:
        output = io.StringIO()
        with redirect_stdout(output):
            code = producer_transfer.transfer(name)
        assert code == 0
        return output.getvalue()


@contextmanager
def transfer_fixture(kind: Literal["claude", "codex"], settings: str) -> Generator[TransferFixture]:
    with producer_first_fixture(kind) as world, ExitStack() as scope:
        case = world.case
        fixture = TransferFixture(world)
        case.set_test_accounts()
        _ = write_registry(fixture.registry, {'roles': {'producer': settings}}, update=True)
        world.active = True
        world.environment = {"HERDR_SESSION": "agents", "HERDR_PANE_ID": world.pane,
                             "CLAUDE_CONFIG_DIR" if kind == "claude" else "CODEX_HOME": str(world.home)}
        case.client.rows.append({"pane_id": world.pane, "terminal_id": "caller-terminal", "tab_id": "caller-tab",
                                 "workspace_id": "w1", "label": "caller",
                                 "agent_session": {"kind": "id", "value": world.identity}})
        case.client.native_ids[world.pane] = world.identity
        if kind == "codex":
            cast(Mock, herdr.codex_conversations).return_value = herdr.CodexConversations({world.identity: (456,)}, ())
        for boundary in (patch.object(staff, "runtime_id", return_value=world.identity),
                         patch.dict(os.environ, {"HERDR_PANE_ID": world.pane}),
                         patch.object(restart, "row_panes", side_effect=fixture.row_panes),
                         patch.object(restart, "stop_row", side_effect=fixture.stop_row),
                         patch.object(case.client, "close_retained_pane", side_effect=fixture.close),
                         patch.object(case.client, "retitle_row", side_effect=fixture.title),
                         patch.object(restart, "restart", side_effect=fixture.restart)):
            _ = cast(object, scope.enter_context(boundary))
        yield fixture


class ProducerTransferTests(unittest.TestCase):
    def test_transfer_refuses_a_held_checkout_before_stopping_the_producer(self) -> None:
        with transfer_fixture("claude", "claude:opus:high") as fixture:
            row = fixture.producer()
            folder = fixture.world.folder
            config = Path(os.environ["CONF_DIR"]) / "build_folders.conf"
            _ = write_config_fixture(config, f"roots.workspace={folder.parent}\n")
            before = pane_record.read("agents")
            with build_folders.hold_checkout_publication(folder):
                with self.assertRaises(build_folders.PublicationNameHeld):
                    _ = Context().run(producer_transfer.transfer, "dwight")
            self.assertEqual(staff.by_id(row.id), row)
            self.assertEqual(pane_record.read("agents"), before)
            self.assertEqual(fixture.steps, [])

    def test_transfer_recovers_the_former_names_after_the_staff_reply_is_lost(self) -> None:
        for managed in (True, False):
            with (self.subTest(managed=managed), transfer_fixture("claude", "claude:opus:high") as fixture,
                  ExitStack() as scope):
                world = fixture.world
                workspace, build = world.folder.parent, world.case.root / "build"
                if not managed:
                    # The private tree of the test run can hold the whole TMPDIR. The socket folder is outside it.
                    outside = Path(scope.enter_context(shared_socket_directory())).resolve()
                    workspace, build = outside / "worktrees", outside / "build"
                    account_home = world.case.root / "account-home"
                    account_home.mkdir()
                    environment = {key: "" for key in (build_folders.GATE_MODULE_TEMP_DIR,
                                   build_folders.GATE_MODULE_FOLDER_ENV, build_folders.TEST_LIVE_BUILD_ROOT_ENV)}
                    environment["HOME"] = str(account_home)
                    for context in (
                        patch.dict(os.environ, environment),
                        patch.object(folder_publication, "active_test_run_folder", return_value=None),
                        patch.object(folder_publication, "_publication_inherited_run", None),
                        patch.object(folder_publication, "pwd",
                                     SimpleNamespace(getpwuid=Mock(return_value=SimpleNamespace(pw_dir=str(account_home))))),
                        patch("scripts.lib.python_startup.runtime_test_proof.within_test_limit", return_value=False),
                    ):
                        _ = cast(object, scope.enter_context(context))
                old = workspace / "former"
                old.mkdir(parents=True)
                config = Path(os.environ["CONF_DIR"]) / "build_folders.conf"
                _ = write_config_fixture(config, f"roots.workspace={workspace}\n")
                write_private_build_roots(config, build)
                producer = fixture.producer()
                initial = staff.set_worktree(producer.id, staff.PresentWorktree(remote.local_machine(), old),
                                             expected=producer.worktree)
                former_names = build_folders.checkout_publication_names(old)
                self.assertEqual(bool(build_folders.checkout_publication_names(world.folder)), managed)
                store = cast(Callable[..., None], getattr(staff, "_store"))

                def lose_reply(*args: object, **kwargs: object) -> None:
                    store(*args, **kwargs)
                    raise staff.StaffUnreadable("lost staff reply")

                with (patch.object(staff, "_store", side_effect=lose_reply),
                      self.assertRaisesRegex(staff.StaffUnreadable, "lost staff reply")):
                    _ = fixture.transfer()
                moved = staff.authority_snapshot().by_id(initial.id)
                assert moved is not None
                self.assertEqual(moved.current_session, world.identity)
                self.assertIn("remains unresolved", build_folders.publication_removal_use(former_names))
                if not managed:
                    invalid = folder_publication.publication_state(()) / "pending" / "unrelated.json"
                    invalid.parent.mkdir(parents=True)
                    _ = invalid.write_text("invalid journal", encoding="utf-8")
                with patch.object(staff, "_store", side_effect=AssertionError("transfer wrote the row again")):
                    _ = fixture.transfer()
                self.assertEqual(staff.authority_snapshot().by_id(initial.id), moved)
                self.assertEqual(build_folders.publication_removal_use(former_names), "")
                self.assertEqual(fixture.steps.count(f"stop {OLD_SESSION}"), 1)

    def test_transfer_refuses_a_target_link_added_after_an_empty_hold(self) -> None:
        with transfer_fixture("claude", "claude:opus:high") as fixture:
            folder = fixture.world.folder
            config = Path(os.environ["CONF_DIR"]) / "build_folders.conf"
            _ = write_config_fixture(config, f"roots.workspace={fixture.world.case.root / 'other-worktrees'}\n")
            root = fixture.world.case.root / "build"
            write_private_build_roots(config, root)
            self.assertEqual(build_folders.build_root(), root)
            row = fixture.producer()
            output = root / "project/producer/new"
            output.mkdir(parents=True)
            self.assertEqual(build_folders.checkout_publication_names(folder), ())

            def stop(row: staff.StaffRow, client: herdr.Herdr) -> bool:
                (folder / "target").symlink_to(output, target_is_directory=True)
                return fixture.stop_row(row, client)

            with (patch.object(restart, "stop_row", side_effect=stop),
                  self.assertRaisesRegex(ValueError, "outside its outer hold")):
                _ = fixture.transfer()
            self.assertEqual(staff.by_id(row.id), row)
            self.assertEqual(fixture.steps, ["panes", f"stop {OLD_SESSION}", f"close {OLD_PANE}"])

    def test_a_producer_moves_to_a_session_of_the_profile_family(self) -> None:
        cases: tuple[tuple[Literal["claude", "codex"], str], ...] = (
            ("claude", "claude:opus:high"), ("codex", "codex:gpt-test:medium"))
        for kind, settings in cases:
            with self.subTest(to=kind), transfer_fixture(kind, settings) as fixture:
                world = fixture.world
                if kind == "claude":
                    row = fixture.producer()
                else:
                    # The Codex caller is the producer's first conversation: its id is the row id.
                    row = staff.transfer_producer(fixture.producer(world.identity).id, OLD_SESSION,
                        staff.SessionHome(world.case.root / ".claude9"),
                        staff.PresentWorktree(remote.local_machine(), world.case.root))
                with (patch.object(world.case.client, "pane_activity",
                                   side_effect=[herdr.PaneRunning(("python3",)), herdr.PaneAtShell()]) as activity,
                      patch.object(herdr, "time", Mock(wraps=time, monotonic=lambda: world.case.clock.elapsed,
                                                       sleep=world.case.advance))):
                    output = fixture.transfer()
                    self.assertEqual(activity.call_count, 2)
                    activity.assert_called_with(OLD_PANE)
                moved = replace(row, current_session=staff.native_id(world.identity), home=staff.SessionHome(world.home),
                                worktree=staff.PresentWorktree(remote.local_machine(), world.folder))
                self.assertEqual(staff.initial_snapshot().by_id(row.id), moved)
                self.assertEqual(fixture.steps, ["panes", f"stop {OLD_SESSION}", f"close {OLD_PANE}", "title dwight",
                                                 f"restart {world.identity}"])
                self.assertFalse(fixture.locked_at_restart)
                binding = pane_record.read("agents")[world.pane]
                self.assertEqual((binding.get("staff_id"), binding.get("producer_binding", False)), (row.id, True))
                self.assertNotIn("profile_revision", binding)
                resumed = restart.producer_resume(moved, binding)[2]
                if kind == "claude":
                    self.assertEqual(resumed[resumed.index("--remote-control") + 1], "dwight")
                else:
                    self.assertNotIn("--remote-control", resumed)
                self.assertEqual([tab["staff_id"] for space in herdr.saved_layout("agents")["workspaces"]
                                  for tab in space["tabs"]], [row.id])
                self.assertEqual(output, "dwight: the old conversation stopped; read it with: "
                                 + f"~/.claude/scripts/lib/py ~/.claude/scripts/agents/catch_up.py {OLD_SESSION}\n"
                                 + f"dwight: session {world.identity} holds the role; {settings}, folder {world.folder}\n")
                before = fixture.state()
                fixture.steps.clear()
                _ = fixture.transfer()
                self.assertEqual(fixture.steps, ["title dwight", f"restart {world.identity}"])
                self.assertEqual(fixture.state(), before)

        live_cases: tuple[tuple[Literal["claude", "codex"], str, str, list[str]], ...] = (
            ("codex", "codex:gpt-test:medium", "gpt-test medium", ["--model", "gpt-test", "-c", 'model_reasoning_effort="high"']),
            ("codex", "codex:gpt-test:", "gpt-test medium", ["--model", "gpt-test"]),
            ("claude", "claude:opus:", "Opus 4.6 medium", ["--model", "opus"]),
        )
        for kind, profile, footer, arguments in live_cases:
            with self.subTest(profile=profile), transfer_fixture(kind, "claude:opus:high") as fixture:
                world = fixture.world
                name = f"i1716-{uuid4().hex[:8]}-5-producer"
                row = fixture.producer(name=name)
                _ = write_registry(fixture.registry, {"roles": {f"producer.{name}": profile}}, update=True)
                world.arguments.append(arguments)
                catalog = claude_catalog_environment(world.home, {"opus": "claude-opus-4-6"}) if kind == "claude" else {}
                configuration = models_registry.launch_snapshot()
                with (patch.dict(os.environ, catalog), patch.object(world.case.client, "footer", return_value=(footer,))):
                    _ = fixture.transfer(name)
                moved = staff.by_id(row.id)
                assert moved is not None
                self.assertEqual(moved.current_session, world.identity)
                binding = pane_record.read("agents")[world.pane]
                self.assertTrue(binding.get("producer_binding"))
                self.assertEqual(binding.get("profile_revision"), configuration.revision)

    def test_a_refused_transfer_changes_nothing(self) -> None:
        other = accounts.NamedAccount("claude9", Path("/fixture/.claude9"))
        cases: tuple[tuple[str, str, list[str]], ...] = (
            ("member", "a staff member cannot take a producer role", []),
            ("absent", "no producer row", []),
            ("family", "producers use codex; this conversation uses claude", []),
            ("profile", "missing-agent", []),
            ("account", "agents move", []),
            ("pending", "producer admission is pending. Run agents resume dwight first", []),
            ("stop", "did not stop", ["panes", f"stop {OLD_SESSION}"]),
            ("close", "did not close", ["panes", f"stop {OLD_SESSION}", f"close {OLD_PANE}"]),
        )
        for case, reason, steps in cases:
            profile = {"family": "codex:gpt-test:high", "profile": "claude:missing-agent:high"}.get(case, "claude:opus:high")
            with self.subTest(case=case), transfer_fixture("claude", profile) as fixture:
                world = fixture.world
                if case != "absent":
                    _ = fixture.producer()
                if case == "member":
                    _ = fixture_member("producer", name="brain", runtime_id=world.identity)
                if case == "pending":
                    admission = stop_resume.producer_admission_record("dwight")
                    admission.parent.mkdir(parents=True, exist_ok=True)
                    _ = admission.write_text("{}")
                fixture.stops, fixture.closes = case != "stop", case != "close"
                before = fixture.state()
                with ExitStack() as scope:
                    if case == "account":
                        _ = scope.enter_context(patch.object(accounts, "role_account", return_value=other))
                    with self.assertRaisesRegex(ValueError, reason):
                        _ = fixture.transfer()
                self.assertEqual(fixture.steps, steps)
                self.assertEqual(fixture.state(), before)
                self.assertNotIn(world.pane, pane_record.read("agents"))

        for footer, stale_revision, reason in (
            ("Sonnet 4.6 high", False, "live profile does not match"),
            ("Opus 4.6 low", False, "live profile does not match"),
            ("Opus 4.6 high", True, "profile revision changed before transfer"),
        ):
            with (self.subTest(footer=footer, stale_revision=stale_revision),
                  transfer_fixture("claude", "claude:opus:high") as fixture):
                name = f"i1716-{uuid4().hex[:8]}-5-producer"
                _ = fixture.producer(name=name)
                _ = write_registry(fixture.registry, {"roles": {f"producer.{name}": "claude:opus:high"}}, update=True)
                world = fixture.world
                world.arguments.append(["--model", "opus", "--effort", "high"])
                catalog = claude_catalog_environment(world.home, {"opus": "claude-opus-4-6"})
                environment = models_registry.launch_snapshot().environment(catalog)
                if stale_revision:
                    _ = write_registry(fixture.registry, {'roles': {'producer': 'claude:sonnet:high'}},
                                       update=True)
                before = fixture.state()
                with (patch.dict(os.environ, environment),
                      patch.object(world.case.client, "footer", return_value=(footer,)),
                      self.assertRaisesRegex(ValueError, reason)):
                    _ = fixture.transfer(name)
                self.assertEqual(fixture.steps, [])
                self.assertEqual(fixture.state(), before)
                self.assertNotIn(fixture.world.pane, pane_record.read("agents"))

        with self.subTest(case="owner moved"), transfer_fixture("claude", "claude:opus:high") as fixture:
            prefix = f"i1716-{uuid4().hex[:8]}-1"
            name = f"{prefix}-producer"
            world = fixture.world
            machine = remote.local_machine()
            row = fixture_member("test_producer", name=name, runtime_id=fixture_runtime_id(f"{prefix}-original"),
                                 doc=staff.LiveDoc(machine, world.folder / "current.md"))
            started = datetime(2026, 12, 6, tzinfo=timezone.utc)
            original = staff.publish_owner(row, row.current_session, "claude", machine, started_at=started)
            successor = staff.native_id(fixture_runtime_id(f"{prefix}-successor"))
            published: list[staff.StaffRow] = []

            def stop_during_owner_change(stopping: staff.StaffRow, client: herdr.Herdr) -> bool:
                published.append(staff.publish_owner(original, successor, "claude", machine,
                                                     started_at=started + timedelta(minutes=1)))
                return fixture.stop_row(stopping, client)

            with (patch.object(restart, "stop_row", side_effect=stop_during_owner_change),
                  patch.object(restart, "restart", return_value=0) as restart_call,
                  patch.object(staff, "caller_identity", return_value=world.identity),
                  redirect_stdout(io.StringIO()),
                  self.assertRaisesRegex(staff.StaffRefused, "owner changed")):
                _ = producer_transfer.transfer(name)
            restart_call.assert_not_called()
            (competing_owner,) = published
            self.assertEqual(staff.by_id(row.id), competing_owner)
            self.assertEqual(fixture.steps, ["panes", f"stop {original.current_session}", f"close {OLD_PANE}"])
            self.assertNotIn(world.pane, pane_record.read("agents"))

    def test_transfer_refuses_the_reserved_suffix_before_stopping_the_producer(self) -> None:
        with transfer_fixture("claude", "claude:opus:high") as fixture:
            _ = fixture_list_producer()
            name = "dwight-unit"
            _ = staff.rename(fixture.producer().id, name)
            before = fixture.state()
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as error:
                code = shutdown.main(["transfer", name])
            self.assertEqual((code, output.getvalue(), error.getvalue()),
                             (2, "", "shutdown: StaffRefused: unit name 'dwight-unit' must not end in -unit\n"))
            self.assertEqual(fixture.state(), before)
            self.assertEqual(fixture.steps, [])

    def test_a_failed_transfer_completes_when_it_runs_again(self) -> None:
        for stage in ("close", "staff", "publication"):
            with self.subTest(stage=stage), transfer_fixture("claude", "claude:opus:high") as fixture:
                world = fixture.world
                row = fixture.producer()
                if stage == "close":
                    fixture.closes = False
                    boundary = nullcontext()
                elif stage == "staff":
                    boundary = patch.object(staff, "transfer_producer", side_effect=staff.StaffUnreadable("fixture write failure"))
                else:
                    boundary = patch.object(pane_launch, "write", side_effect=ValueError("fixture publication failure"))
                with boundary, self.assertRaises((ValueError, staff.StaffUnreadable)):
                    _ = fixture.transfer()
                self.assertNotIn(f"restart {world.identity}", fixture.steps)
                first = list(fixture.steps)
                fixture.steps.clear()
                fixture.closes = True
                _ = fixture.transfer()
                self.assertEqual(first + fixture.steps, {
                    "close": ["panes", f"stop {OLD_SESSION}", f"close {OLD_PANE}",
                              "panes", f"stop {OLD_SESSION}", f"close {OLD_PANE}", "title dwight", f"restart {world.identity}"],
                    "staff": ["panes", f"stop {OLD_SESSION}", f"close {OLD_PANE}",
                              "panes", f"stop {OLD_SESSION}", "title dwight", f"restart {world.identity}"],
                    "publication": ["panes", f"stop {OLD_SESSION}", f"close {OLD_PANE}", "title dwight", f"restart {world.identity}"],
                }[stage])
                moved = staff.initial_snapshot().by_id(row.id)
                assert moved is not None
                self.assertEqual(moved.current_session, world.identity)
                self.assertTrue(pane_record.read("agents")[world.pane].get("producer_binding", False))


if __name__ == "__main__":
    _ = unittest.main()
