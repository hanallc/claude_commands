"""Fixture checks for the agents clone command."""
from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager, nullcontext, redirect_stderr
from datetime import datetime, timezone
from functools import cached_property
import io
import json
import os
import shutil
import time
from pathlib import Path
from typing import Literal, cast, final, override
from unittest.mock import ANY, Mock, call, patch

from scripts.accounts.test_role_map import set_fixture_test_route
from scripts.agents import code_mode, member_account, pane_record, remote, restart, shutdown, shutdown_record, stop_resume
from scripts.herdr import pane_reader, herdr, pane_launch
from scripts.lib import build_folders, conf, copy_record, models_registry, scratch, session_folder
from scripts.lib.test_models_registry import write_registry
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.message import process_identity, roster, send, sessions
from scripts.message.codex_test_support import write_codex_account
from scripts.message.review_hold import SessionMessageKind
from scripts.production import broadcast, staff
from scripts.production.staff_test_support import fixture_list_producer, StaffTestCase, create_staff_launch_claude_account
from scripts.review_links import review_submissions

SOURCE = "019b3a40-4250-7000-8000-000000000201"
FORK = "019b3a40-4250-7000-8000-000000000202"
PANE = "w1:p1"
FORK_PANE = "w1:p2"
THIRD = "019b3a40-4250-7000-8000-000000000203"


@final
class CloneCommandTests(StaffTestCase):
    clone_scratch: Path = Path()
    folder: Path = Path()
    prepare: Mock = Mock()
    launch: Mock = Mock()
    native: Mock = Mock()
    remember: Mock = Mock()
    processes: Mock = Mock()
    place: Mock = Mock()
    visible: Mock = Mock()
    client_factory: Mock = Mock()
    conversation: Mock = Mock()
    publication: Mock = Mock()

    @cached_property
    def owner(self) -> staff.StaffRow:
        return staff.ensure("showrunner", name="alpha", runtime_id=SOURCE,
                            doc=staff.LiveDoc("natedev", self.root / "production.md"))

    @cached_property
    def client(self) -> herdr.Herdr:
        fake_herdr = Path(herdr.__file__).with_name("fake_herdr.py")
        with patch.dict(os.environ, {"HERDR_BIN": str(fake_herdr)}):
            return herdr.Herdr("fixture")

    @override
    def setUp(self) -> None:
        super().setUp()

        _ = self.enterContext(cast(AbstractContextManager[object], patch.dict(os.environ, {
            "CONF_DIR": str(Path(__file__).resolve().parents[2] / "config"),
            copy_record.ROOT_ENV: str(self.root / "scratch"),
            session_folder.ROOT_ENV: str(self.root / "session"),
        })))
        self.clone_scratch = self.enterContext(scratch.temporary_folder("clone-fixture"))
        self.folder = self.clone_scratch / "worktree"
        self.folder.mkdir()
        _ = self.owner
        self.client_factory = cast(Mock, self.enterContext(patch.object(herdr, "Herdr", return_value=self.client)))
        _ = self.enterContext(patch.object(herdr, "shared_session", return_value="shared"))
        _ = self.enterContext(patch.object(herdr, "reboot_lock", side_effect=nullcontext))
        _ = self.enterContext(patch.object(roster, "roster", return_value=roster.Roster([], [])))
        _ = self.enterContext(patch.object(sessions, "transcript_locations", return_value=[]))
        _ = self.enterContext(patch.object(self.client, "tab_sessions",
                              return_value=[herdr.TabSession(PANE, "alpha", "workspace", SOURCE)]))
        self.place = cast(Mock, self.enterContext(patch.object(pane_reader, "herdr_place_of", return_value=herdr.HerdrPlace("fixture", PANE))))
        self.processes = cast(Mock, self.enterContext(patch.object(sessions, "session_processes", return_value=sessions.SessionProcesses(()))))
        self.conversation = cast(Mock, self.enterContext(patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation())))
        self.visible = cast(Mock, self.enterContext(patch.object(self.client, "run")))
        _ = self.enterContext(patch.object(self.client, "read", return_value=""))
        _ = self.enterContext(patch.object(self.client, "command_terminal", return_value="fixture-terminal"))
        self.publication = cast(Mock, self.enterContext(patch.object(pane_record, "write", wraps=pane_record.write)))
        self.prepare = cast(Mock, self.enterContext(patch.object(herdr, "prepare_agent_environment",
                                                               side_effect=prepare_fixture_environment)))
        self.launch = cast(Mock, self.enterContext(patch.object(herdr, "launch_prepared_agent", return_value=
            herdr.ForkLaunched(FORK_PANE, herdr.PromptSubmissionNotRequired(), "fixture-terminal"))))

        def native_session(pane: str, _kind: str, _timeout: float) -> str:
            return SOURCE if pane == PANE else FORK

        self.native = cast(Mock, self.enterContext(patch.object(self.client, "native_session", side_effect=native_session)))
        self.remember = cast(Mock, self.enterContext(patch.object(self.client, "remember_row_tab")))
        _ = self.enterContext(patch.object(self.client, "close_terminal_pane", return_value=True))

    def source(self, kind: Literal["claude", "codex"], home: Path, args: list[str], *,
               footer: str = "", clone_home: Path | None = None, implicit_account: bool = False,
               clone_uses_explicit_account: bool = False, identity: str = SOURCE,
               fork_identity: str = FORK, fork_options: tuple[str, ...] = (), started: str = "source-start",
               environment: dict[str, str] | None = None) -> None:
        key = "CLAUDE_CONFIG_DIR" if kind == "claude" else "CODEX_HOME"
        account = {"HOME": str(home.parent)} if implicit_account else {key: str(home)}
        clone_account = {key: str(clone_home or home)} if clone_home or clone_uses_explicit_account else account
        origin = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), started, {**account, "STAFF_ID": SOURCE, **(environment or {})})
        fork = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(fork_identity), "fork-start", clone_account)

        def foreground_launch(pane: str, _kind: str) -> herdr.ForegroundLaunch:
            if pane == PANE:
                return herdr.ForegroundLaunch(origin, 42, str(self.folder), args)
            return herdr.ForegroundLaunch(fork, 43, str(self.folder), [kind, *fork_options])

        _ = self.enterContext(patch.object(self.client, "foreground_launch", side_effect=foreground_launch))
        cast(Mock, self.processes).return_value = sessions.SessionProcesses((42,) if kind == "claude" else ())
        cast(Mock, self.conversation).return_value = herdr.LiveConversation(kind, (42,))
        cast(Mock, self.visible).return_value = (f"───\n❯ \n───\n  {footer}" if kind == "claude" else f"› \n\n  {footer}")

    def assert_new_row(self, home: Path) -> None:
        record = staff.initial_snapshot()
        self.assertEqual(record.by_id(self.owner.id), self.owner)
        new = record.by_path("alpha-copy")
        assert new is not None
        self.assertEqual(new.id, FORK)
        self.assertEqual(new.current_session, FORK)
        self.assertEqual(new.kind, "session")
        self.assertIsInstance(new.parent, staff.StaffRoot)
        self.assertIsInstance(new.doc, staff.DocUnfilled)
        self.assertEqual(new.home, staff.SessionHome(home))
        self.assertIsInstance(new.worktree, staff.WorktreeUnfilled)
        self.assertEqual(new.launch_folder, staff.SessionLaunchFolder("natedev", self.folder))
        self.assertEqual(stop_resume.member_machine(new), "natedev")
        self.assertEqual(shutdown_record.row_folder(new, record), ("natedev", self.folder))
        cast(Mock, self.remember).assert_called_once_with(FORK, FORK_PANE)

    def launched_environment(self) -> herdr.PreparedAgentEnvironment:
        call = cast(Mock, self.launch).call_args
        assert call is not None
        return cast(herdr.PreparedAgentEnvironment, call.args[2])

    def clone_producer(self, *, profile: str = "claude:opus:high", sonnet_model: str = "sonnet"
                       ) -> tuple[staff.StaffRow, staff.StaffRow]:
        registry = self.root / "models.conf"
        _ = write_registry(registry, {
            'claude.families': {'sonnet': sonnet_model},
            'roles': {'producer': profile},
        })
        _ = self.enterContext(cast(AbstractContextManager[object], patch.dict(os.environ, {
            "MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0", "MODELS_CONFIG_TIER_ONLY": "1",
        })))
        document = self.root / "morty"
        document.mkdir()
        producer = staff.ensure("producer", name="morty", runtime_id=THIRD,
                                doc=staff.LiveDoc("natedev", document),
                                worktree=staff.PresentWorktree("natedev", self.folder))
        current = staff.native_id("019b3a40-4250-7000-8000-000000000204")
        producer = staff.update_current_session(producer.current_session, current)
        self.source("claude", self.clone_scratch / ".claude4", ["claude"], footer="Opus 4.8 high", identity=current)
        cast(Mock, self.client.tab_sessions).return_value = [herdr.TabSession(PANE, producer.name, "workspace", current)]

        def native_session(pane: str, _kind: str, _timeout: float) -> str:
            return current if pane == PANE else FORK

        cast(Mock, self.native).side_effect = native_session
        diagnostic = io.StringIO()
        with redirect_stderr(diagnostic):
            result = shutdown.main(["clone", producer.name, "morty-copy"])
        self.assertEqual(result, 0, diagnostic.getvalue())
        record = staff.initial_snapshot()
        clone = record.by_current_session(FORK)
        assert clone is not None
        return producer, clone

    def test_producer_clone_admits_a_separate_root_and_opens_for_new_actions(self) -> None:
        producer, clone = self.clone_producer()
        self.assertEqual((clone.id, clone.current_session, clone.kind, clone.name), (FORK, FORK, "producer", "morty-copy"))
        self.assertEqual(clone.clone_of, staff.ProducerClone(producer.id))
        self.assertEqual(clone.parent, staff.StaffRoot())
        self.assertEqual(clone.doc, staff.DocUnfilled())
        self.assertEqual(clone.worktree, staff.PresentWorktree("natedev", self.folder))
        self.assertEqual(clone.home, staff.SessionHome(self.clone_scratch / ".claude4"))
        record = staff.initial_snapshot()
        self.assertEqual(record.by_id(producer.id), producer)
        self.assertFalse(any(row.reports_to(clone.id) for row in record.rows))
        self.assertIsNotNone(pane_record.publication_for_session(FORK, record=record))
        cast(Mock, self.remember).assert_called_once_with(clone.id, FORK_PANE)
        launched = cast(Mock, self.launch).call_args
        assert launched is not None
        arguments = cast(list[str], launched.args[4])
        self.assertEqual(arguments[:3], ["--resume", producer.current_session, "--fork-session"])
        self.assertEqual(arguments[-1], "You are morty-copy, a clone of morty. "
                         + "Do not continue the ongoing work of morty. Do new actions that Nate gives you.")

    def test_producer_clone_resumes_by_name_with_the_producer_profile(self) -> None:
        _, clone = self.clone_producer()
        self.assert_producer_resume(clone.name, "opus", "high")

    def test_producer_clone_forks_and_resumes_with_the_producer_profile(self) -> None:
        _, clone = self.clone_producer(profile="claude:sonnet:medium", sonnet_model="claude-sonnet-4-6")
        launched = cast(Mock, self.launch).call_args
        assert launched is not None
        arguments = models_registry.claude_arguments(cast(list[str], launched.args[4]), self.launched_environment().env)
        self.assertEqual(arguments[arguments.index("--model") + 1], "claude-sonnet-4-6")
        self.assertEqual(arguments[arguments.index("--effort") + 1], "medium")
        self.assert_producer_resume(clone.name, "claude-sonnet-4-6", "medium")

    def test_codex_producer_clone_uses_the_same_model_arguments_on_fork_and_resume(self) -> None:
        producer = staff.ensure("producer", name="morty", runtime_id=THIRD,
                                worktree=staff.PresentWorktree("natedev", self.folder))
        registry = self.root / "models.conf"
        profile = "codex:gpt-test:high"
        saved_options = ("--sandbox", "read-only", "-c", 'notify=["/fixture/notify"]')
        with patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0",
                                     "MODELS_CONFIG_TIER_ONLY": "1"}):
            for index, tier in enumerate(("fast", "flex", ""), start=1):
                with self.subTest(tier=tier):
                    name = f"morty-copy-{index}"
                    identity = f"019b3a40-4250-7000-8000-00000000021{index}"
                    _ = write_registry(registry, {"roles": {"producer": profile},
                                                  "service_tiers": {"producer": tier or None}})
                    self.source("codex", self.clone_scratch / ".codex4", ["codex"], identity=producer.current_session,
                                fork_identity=identity, fork_options=("--model", "old-model", "-c",
                                    'model_reasoning_effort="low"', "-c", 'service_tier="default"', *saved_options))
                    cast(Mock, self.native).return_value = identity
                    cast(Mock, self.native).side_effect = None
                    cast(Mock, self.client.tab_sessions).return_value = [
                        herdr.TabSession(PANE, producer.name, "workspace", producer.current_session)]
                    self.assertEqual(shutdown.main(["clone", producer.name, name]), 0)
                    clone = staff.initial_snapshot().by_current_session(identity)
                    assert clone is not None
                    saved = pane_record.publication_for_session(identity)
                    assert saved is not None
                    launched = cast(Mock, self.launch).call_args
                    assert launched is not None
                    fork_arguments = cast(list[str], launched.args[4])
                    fork_settings = fork_arguments[2:fork_arguments.index("--")]
                    resume_arguments = stop_resume.resume_arguments(pane_record.resume_launch(saved.entry))
                    expected = ["--model", "gpt-test", "-c", 'model_reasoning_effort="high"']
                    if tier:
                        expected.extend(("-c", f'service_tier="{tier}"'))
                    self.assertEqual(resume_arguments, ["resume", identity, *expected, *saved_options])
                    self.assertEqual(restart.producer_launch(clone), ("codex", {}, ["resume", identity, *expected]))
                    self.assertEqual(restart.producer_resume(clone, saved.entry),
                                     ("codex", {}, ["resume", identity, *expected, *saved_options]))
                    self.assertEqual(fork_settings, expected)

    def test_only_a_test_role_checks_the_owner_before_fork(self) -> None:
        hold = build_folders.hold_checkout_publication
        for index, prefix in enumerate(("fixture-i1716-owner-5", "i1716-owner-5"), start=1):
            with self.subTest(prefix=prefix):
                source_name, clone_name = f"{prefix}-source", f"i1716-owner-{index}-clone"
                identity, moved, fork = (f"019b3a40-4250-7000-8000-0000000003{index}{suffix}" for suffix in "123")
                owner = staff.ensure("producer", name=source_name, runtime_id=identity,
                                     worktree=staff.PresentWorktree("natedev", self.folder))
                registry = write_registry(self.root / "models.conf", {
                    "roles": {"producer": "claude:opus:high", f"producer.{source_name}": "claude:opus:high"},
                })
                self.source("claude", self.clone_scratch / ".claude4", ["claude"], identity=identity, fork_identity=fork)
                cast(Mock, self.client.tab_sessions).return_value = [herdr.TabSession(PANE, source_name, "workspace", identity)]
                native = cast(Mock, self.native)
                native.side_effect = None
                native.return_value = fork
                launch = cast(Mock, self.launch)
                launch.reset_mock()
                changed = False

                @contextmanager
                def change_owner(*folders: Path) -> Generator[None]:
                    nonlocal changed
                    if not changed:
                        changed = True
                        _ = staff.update_current_session(owner.current_session, staff.native_id(moved))
                    with hold(*folders):
                        yield

                with (patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}),
                      patch.object(build_folders, "hold_checkout_publication", side_effect=change_owner),
                      redirect_stderr(io.StringIO()) as errors):
                    result = shutdown.main(["clone", source_name, clone_name])
                if prefix.startswith("fixture-"):
                    self.assertEqual(result, 0, errors.getvalue())
                    launch.assert_called_once()
                    clone = staff.initial_snapshot().by_current_session(fork)
                    assert clone is not None
                    self.assertEqual(clone.kind, "producer")
                    self.assertEqual(clone.clone_of, staff.ProducerClone(owner.id))
                else:
                    self.assertEqual(result, 2)
                    self.assertIn("producer owner changed before the fork", errors.getvalue())
                    launch.assert_not_called()
                    self.assertIsNone(staff.initial_snapshot().by_current_session(fork))

    def test_named_producer_fork_keeps_the_source_profile_and_the_clone_uses_its_own_row(self) -> None:
        cases: tuple[tuple[Literal["claude", "codex"], str, str, str, str, tuple[str, ...]], ...] = (
            ("codex", THIRD, FORK, "claude:opus:high", "codex:gpt-test:",
             ("--model", "gpt-test")),
            ("claude", "019b3a40-4250-7000-8000-000000000206", "019b3a40-4250-7000-8000-000000000205",
             "codex:gpt-test:medium",
             "claude:sonnet:high", ("--model", "sonnet", "--effort", "high")),
        )
        for family, origin, destination, default, override, options in cases:
            with self.subTest(family=family):
                self.check_named_producer_fork(family, origin, destination, default, override, options)

    def check_named_producer_fork(self, family: Literal["claude", "codex"], origin: str, destination: str,
                                  default: str, override: str, options: tuple[str, ...]) -> None:
        set_fixture_test_route(Path.home(), claude="claude4", codex="codex1")
        source_name = f"test-fork-source-{family}"
        clone_name = f"test-fork-clone-{family}"
        self.folder = self.clone_scratch / source_name
        self.folder.mkdir()
        producer = staff.ensure("test_producer", name=source_name, runtime_id=origin,
                                worktree=staff.PresentWorktree("natedev", self.folder))
        registry = self.root / "models.conf"
        profiles = {"producer": default, f"producer.{source_name}": override}
        if family == "codex":
            profiles[f"producer.{clone_name}"] = "codex:gpt-test:medium"
        _ = write_registry(registry, {"roles": profiles})
        before = registry.read_bytes()
        notes = Path.home() / "account-notes"
        _ = self.enterContext(cast(AbstractContextManager[object],
                                   patch.dict(os.environ, {"AGENT_NOTES_DIR": str(notes)})))
        if family == "codex":
            home = Path.home() / ".codex1"
            write_codex_account(home, notes, "codex1")
            source_home = self.clone_scratch / ".codex4"
        else:
            create_staff_launch_claude_account("claude4", "claude4@example.invalid")
            home = source_home = Path.home() / ".claude4"
        self.source(family, source_home, [family], identity=producer.current_session, fork_identity=destination,
                    clone_home=home, fork_options=options)
        cast(Mock, self.native).side_effect = None
        cast(Mock, self.native).return_value = destination
        cast(Mock, self.client.tab_sessions).return_value = [herdr.TabSession(PANE, source_name, "workspace", origin)]

        def native_process(pid: int, kind: Literal["claude", "codex"]) -> pane_reader.NativeAgentProcess:
            foreground = self.client.foreground_launch(FORK_PANE, kind)
            self.assertEqual(pid, foreground.pid)
            return pane_reader.NativeAgentProcess(foreground.process.identity, foreground.process.started,
                {**foreground.process.environment, "HERDR_PANE_ID": FORK_PANE, "HERDR_SESSION": self.client.session})

        def arguments(pid: int) -> list[str]:
            foreground = self.client.foreground_launch(FORK_PANE, family)
            self.assertEqual(pid, foreground.pid)
            return foreground.arguments

        with (patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_TIER_ONLY": "1"}),
              patch.object(pane_reader, "native_process", side_effect=native_process),
              patch.object(pane_record, "process_arguments", side_effect=arguments)):
            self.assertEqual(shutdown.main(["clone", source_name, clone_name]), 0)
            record = staff.initial_snapshot()
            clone = record.by_current_session(destination)
            assert clone is not None
            published = pane_record.publication_for_session(destination, record=record)
            assert published is not None
            self.assertEqual(clone.kind, "test_producer")
            self.assertEqual(clone.clone_of, staff.ProducerClone(producer.id))
            self.assertEqual(clone.home, staff.SessionHome(home))
            self.assertTrue(published.entry.get("producer_binding"))
            self.assertEqual(published.entry.get("profile_revision"), models_registry.launch_snapshot().revision)
            self.assertEqual(stop_resume.resume_arguments(pane_record.resume_launch(published.entry)),
                             ["resume", destination, "--model", "gpt-test", "-c", 'model_reasoning_effort="medium"'])
            launched = cast(Mock, self.launch).call_args
            assert launched is not None
            prepared = cast(herdr.PreparedAgentEnvironment, launched.args[2])
            self.assertEqual(prepared.env["CODEX_HOME" if family == "codex" else "CLAUDE_CONFIG_DIR"], str(home))
            argv = cast(list[str], launched.args[4])
            if family == "codex":
                self.assertEqual(argv[:5], ["fork", origin, *options, "--"])
            else:
                self.assertEqual(argv[:3], ["--resume", origin, "--fork-session"])
                self.assertEqual(argv[argv.index("--model"):argv.index("--effort") + 2], list(options))
            self.assert_named_clone_resume(clone, family)
        self.assertEqual(registry.read_bytes(), before)

    def assert_named_clone_resume(self, clone: staff.StaffRow, fork_family: Literal["claude", "codex"]) -> None:
        home = Path.home() / ".codex1"
        notes = self.root / "account-notes"
        write_codex_account(home, notes, "codex1")
        settings = ["--model", "gpt-test", "-c", 'model_reasoning_effort="medium"']
        with (patch.dict(os.environ, {"AGENT_NOTES_DIR": str(notes)}),
              patch.object(self.client, "panes", return_value=[]),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_watch_resume"), redirect_stderr(io.StringIO()) as errors):
            if fork_family == "codex":
                launch_mock = cast(Mock, self.launch)
                launch_mock.reset_mock()
                with (patch.object(self.client, "producer_row_tab", return_value=herdr.ExistingPane(FORK_PANE, "fixture-terminal")),
                      patch.object(self.client, "retitle", return_value=True), patch.object(self.client, "prompt")):
                    self.assertEqual(shutdown.main(["resume", clone.name]), 0, errors.getvalue())
                launch_mock.assert_called_once()
                launch = launch_mock.call_args
                assert launch is not None
                arguments = cast(tuple[object, ...], launch.args)
                prepared = cast(herdr.PreparedAgentEnvironment, arguments[2])
                self.assertEqual(prepared.env["CODEX_HOME"], str(home))
                self.assertEqual(arguments[3], "codex")
                self.assertEqual(cast(list[str], arguments[4])[4:], ["resume", clone.current_session, *settings])
            else:
                self.assert_clone_starts_in_codex(clone, home, settings, errors)

    def assert_clone_starts_in_codex(self, clone: staff.StaffRow, home: Path, settings: list[str], errors: io.StringIO) -> None:
        pane = "w1:p3"
        identity = staff.native_id("019b3a40-4250-7000-8000-000000000207")
        process = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "resume-start", {
            "CODEX_HOME": str(home), "HERDR_SESSION": self.client.session, "HERDR_PANE_ID": pane})

        def conversation(native: str, _kind: str = "") -> herdr.LiveConversation | herdr.StoppedConversation:
            if native == identity:
                return herdr.LiveConversation("codex", (45,))
            return herdr.StoppedConversation() if stop.called else herdr.LiveConversation("claude", (44,))

        def start(launch: restart.ProfileSwitchLaunch, selected: str, _client: herdr.Herdr, *,
                  started_at: datetime) -> restart.ProvedSwitchDestination:
            self.assertEqual((launch.settings.kind, launch.home.path), ("codex", home))
            self.assertEqual(launch.arguments[-len(settings):], tuple(settings))
            return restart.ProvedSwitchDestination(
                identity, selected, staff.NativeOwnerStart("codex", remote.local_machine(), started_at))

        with (patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning(clone.current_session)) as stop,
              patch.object(herdr, "read_conversation", side_effect=conversation),
              patch.object(self.client, "open_tab", return_value=pane),
              patch.object(self.client, "foreground_launch",
                           return_value=herdr.ForegroundLaunch(process, 45, str(self.folder), ["codex"])),
              patch.object(restart, "start_profile_destination", side_effect=start) as started,
              patch.object(restart, "resume_profile_work", return_value=herdr.PromptSubmitted(datetime.now(timezone.utc)))):
            self.assertEqual(shutdown.main(["resume", clone.name]), 0, errors.getvalue())
        stop.assert_called_once_with(clone.current_session, "claude")
        started.assert_called_once()
        self.assertEqual(started.call_args.args[1], pane)
        resumed = staff.by_id(clone.id)
        assert resumed is not None
        self.assertEqual((resumed.current_session, resumed.home, resumed.clone_of),
                         (identity, staff.SessionHome(home), clone.clone_of))
        self.assertEqual(resumed.doc, clone.doc)

    def assert_producer_resume(self, name: str, model: str, effort: str) -> None:
        home = Path.home() / ".claude2"
        create_staff_launch_claude_account("claude2", "clone-fixture@example.invalid")

        def start(tab: herdr.TabSession, entry: pane_launch.NativePaneLaunch, label: str, _message: str, *,
                  configuration: models_registry.LaunchModelConfiguration) -> sessions.LiveSessionProcess:
            self.assertEqual((tab.pane_id, tab.session_id, label), (FORK_PANE, FORK, "claude2"))
            self.assertEqual(entry["cwd"], str(self.folder))
            self.assertEqual(entry["environment"]["CLAUDE_CONFIG_DIR"], str(home))
            environment = configuration.environment({**os.environ, **entry["environment"]})
            arguments = models_registry.claude_arguments(
                stop_resume.resume_arguments(entry, configuration=configuration), environment)
            self.assertEqual(arguments[:2], ["--resume", FORK])
            self.assertEqual(arguments[arguments.index("--model") + 1], model)
            self.assertEqual(arguments[arguments.index("--effort") + 1], effort)
            return sessions.LiveSessionProcess(456)

        with (patch.object(self.client, "panes", return_value=[]),
              patch.object(self.client, "producer_row_tab", return_value=herdr.ExistingPane(FORK_PANE, "fixture-terminal")),
              patch.object(self.client, "retitle", return_value=True),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_resume_liveness", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_start_session", side_effect=start) as launch,
              patch.object(stop_resume, "_watch_resume")):
            diagnostic = io.StringIO()
            with redirect_stderr(diagnostic):
                result = shutdown.main(["resume", name])
            self.assertEqual(result, 0, diagnostic.getvalue())
        launch.assert_called_once()

    def test_producer_clone_rename_keeps_its_session_and_source(self) -> None:
        # The List producer fixture writes page.list.owner, so it needs a private copy of the configuration.
        settings = shutil.copytree(conf.directory(), self.root / "clone-config")
        _ = self.enterContext(cast(AbstractContextManager[object], patch.dict(os.environ, {"CONF_DIR": str(settings)})))
        _ = fixture_list_producer()
        _, clone = self.clone_producer()
        with patch.object(shutdown, "rename_repair_displays", return_value=True) as displays:
            diagnostic = io.StringIO()
            with redirect_stderr(diagnostic):
                result = shutdown.main(["rename", clone.name, "morty-new"])
            self.assertEqual(result, 0, diagnostic.getvalue())
        renamed = staff.initial_snapshot().by_id(clone.id)
        assert renamed is not None
        self.assertEqual((renamed.name, renamed.current_session, renamed.clone_of),
                         ("morty-new", clone.current_session, clone.clone_of))
        displays.assert_called_once_with(renamed)

    def test_producer_broadcast_delivers_to_the_source_and_its_clone(self) -> None:
        producer, clone = self.clone_producer()
        members = (self.owner, producer, clone)
        entries = [roster.RosterEntry("natedev", "claude", "freestanding", row.name, "idle",
                                      roster.Messageable(f"session:{row.current_session}"), str(self.folder),
                                      roster.NoShowrunner(), roster.NoDirector(), roster.NotAWorker(),
                                      session=roster.ClaudeSession(row.current_session)) for row in members]
        cast(Mock, roster.roster).return_value = roster.Roster(entries, [])
        with patch.object(broadcast, "_send", return_value=broadcast.SendAttempt("sent", "")) as deliver:
            self.assertEqual(broadcast.main(["--here", "--from", "nate", "--producers", "Review update."]), 0)
        message = "Review update.\n\nSent directly to producers on this machine; do not pass it on."
        self.assertCountEqual(deliver.call_args_list, [
            call(f"session:{producer.current_session}", "nate", message, SessionMessageKind.ORDINARY, "--here", "--broadcast-notice", ANY),
            call(f"session:{clone.current_session}", "nate", message, SessionMessageKind.ORDINARY, "--here", "--broadcast-notice", ANY),
        ])

    def test_new_item_offers_a_producer_clone(self) -> None:
        producer, clone = self.clone_producer()
        record = staff.initial_snapshot()
        options = review_submissions.new_item_routing("review", conf.read_or_repository("console"), record)
        self.assertEqual(options["recipients"], [
            {"id": row.id, "name": row.name, "proposal": True} for row in (producer, clone)
        ])
        self.assertEqual(review_submissions.selected_recipient(clone.id, record), clone)

    def test_clone_refuses_the_removed_as_option(self) -> None:
        diagnostic = io.StringIO()
        with redirect_stderr(diagnostic), self.assertRaises(SystemExit) as failure:
            _ = shutdown.main(["clone", "alpha", "--as", "alpha-copy"])
        self.assertEqual(failure.exception.code, 2)
        self.assertIn("unrecognized arguments: --as", diagnostic.getvalue())
        cast(Mock, self.launch).assert_not_called()

    def test_claude_clone_uses_live_settings_and_admits_an_ordinary_session(self) -> None:
        home = self.clone_scratch / ".claude4"
        unit = staff.ensure("unit", name="unit", parent=staff.ReportsTo(self.owner.id), runtime_id=THIRD,
                            worktree=staff.PresentWorktree("natedev", self.folder))
        self.source("claude", home, ["claude", "--model", "sonnet", "--effort", "low"], footer="Opus 4.8 xhigh")
        transcript = home / "projects" / "worktree" / f"{SOURCE}.jsonl"
        transcript.parent.mkdir(parents=True)
        data = json.dumps({"type": "assistant", "message": {"model": "fable"}, "effort": "high"}) + "\n"
        _ = transcript.write_text(data)
        self.assertEqual(shutdown.main(["clone", "alpha", "alpha-copy"]), 0)
        environment = {"CLAUDE_CONFIG_DIR": str(home)}
        cast(Mock, self.prepare).assert_called_once_with(str(self.folder), environment, ANY)
        prepared = self.launched_environment()
        self.assertEqual(prepared.env, environment)
        cast(Mock, self.launch).assert_called_once_with("fixture", herdr.ForkTab(PANE, "alpha-copy"),
            prepared, "claude",
            ["--resume", SOURCE, "--fork-session", "-n", "alpha-copy", "--remote-control", "alpha-copy",
             "--model", "claude-opus-4-8", "--effort", "xhigh", "--settings", '{"disableAgentView": true}', "--", ANY],
            herdr.NoOpeningPrompt(), 90_000, agent="alpha-copy", client=self.client)
        call = cast(Mock, self.launch).call_args
        assert call is not None
        prompt = cast(list[str], call.args[4])[-1]
        self.assertTrue(prompt.startswith("You are alpha-copy, a clone of alpha."))
        self.assertIn("Messages to alpha are for the source session.", prompt)
        self.assertEqual(transcript.read_text(), data)
        self.assert_new_row(home)
        snapshot = staff.initial_snapshot()
        new = snapshot.by_current_session(FORK)
        assert new is not None
        self.assertEqual(staff.active(snapshot, "producer"), ())
        self.assertEqual(snapshot.by_worktree("natedev", self.folder), unit)
        saved = pane_record.publication_for_session(FORK, record=snapshot)
        assert saved is not None
        self.assertEqual(saved.entry["pane_id"], FORK_PANE)
        selected = member_account.resume_account("claude", new)
        self.assertEqual(getattr(selected, "dir", None), home)
        cast(Mock, self.publication).assert_called_once()

    def test_a_claude_clone_keeps_the_code_mode_of_its_source(self) -> None:
        home = self.clone_scratch / ".claude4"
        self.source("claude", home, ["claude"], footer="Opus 4.8 high", environment={code_mode.CODE_MODE_ENV: "1"})
        with patch.object(code_mode, "ensure_launch") as prepared:
            self.assertEqual(shutdown.main(["clone", "alpha", "alpha-copy"]), 0)
        prepared.assert_called_once()
        self.assertEqual(self.launched_environment().env[code_mode.CODE_MODE_ENV], "1")

    def test_codex_clone_forks_the_native_id_with_current_settings_and_a_separate_row(self) -> None:
        home = self.clone_scratch / ".codex4"
        self.source("codex", home, ["codex", "--model", "gpt-5", "-c", 'model_reasoning_effort="low"'],
                    footer="GPT-5.6 Luna high | 1,000")
        home.mkdir()
        _ = (home / "models_cache.json").write_text(json.dumps({"models": [
            {"slug": "gpt-5.6-luna", "display_name": "GPT-5.6 Luna"}
        ]}))
        transcript = home / "sessions" / f"rollout-{SOURCE}.jsonl"
        transcript.parent.mkdir(parents=True)
        _ = transcript.write_text(json.dumps({"type": "turn_context", "payload": {
            "model": "gpt-6", "effort": "high"}}) + "\n")
        self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 0)
        prepared = self.launched_environment()
        self.assertEqual(prepared.env, {"CODEX_HOME": str(home)})
        cast(Mock, self.launch).assert_called_once_with("fixture", herdr.ForkTab(PANE, "alpha-copy"),
            prepared, "codex",
            ["fork", SOURCE, "--model", "gpt-5.6-luna", "-c", 'model_reasoning_effort="high"', "--", ANY],
            herdr.NoOpeningPrompt(), 90_000, agent="alpha-copy", client=self.client)
        self.assert_new_row(home)

    def test_codex_clone_passes_the_live_ultra_effort(self) -> None:
        self.source("codex", self.clone_scratch / ".codex", ["codex"], footer="gpt-6.1-sol ultra")
        self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 0)
        call = cast(Mock, self.launch).call_args
        assert call is not None
        self.assertIn('model_reasoning_effort="ultra"', cast(list[str], call.args[4]))

    def test_real_codex_clone_reads_the_footer_without_listing_panes(self) -> None:
        home = self.clone_scratch / ".codex"
        self.source("codex", home, ["codex"], footer=" gpt-6.1-sol high")
        with patch.object(self.client, "pane_row", side_effect=AssertionError("The footer listed the panes.")):
            self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 0)
        self.assert_new_row(home)

    def test_codex_clone_uses_the_current_rollout_when_the_footer_is_cut(self) -> None:
        home = self.clone_scratch / ".codex4"
        started = process_identity.process_start(os.getpid())
        assert started is not None
        self.source("codex", home, ["codex", "--model", "gpt-6-astra", "-c", 'model_reasoning_effort="low"'],
                    footer="alpha showrunner for a long project name |\n  ~/worktrees/fixture/alpha/worktree…",
                    started=started)
        transcript = home / "sessions" / f"rollout-{SOURCE}.jsonl"
        transcript.parent.mkdir(parents=True)
        at = datetime.now(timezone.utc).isoformat()
        rows = ({"type": "session_meta", "payload": {"id": SOURCE}},
                {"type": "turn_context", "payload": {"model": "gpt-6.2-sol", "effort": "high"}})
        _ = transcript.write_text("".join(json.dumps({**row, "timestamp": at}) + "\n" for row in rows))
        complete = transcript.read_text()
        _ = transcript.write_text(complete + '{"type":')
        with (patch.object(time, "sleep", side_effect=AssertionError("a live Codex clone waited")),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 2)
        self.assertIn("cannot prove the current model and effort", errors.getvalue())
        cast(Mock, self.launch).assert_not_called()
        _ = transcript.write_text(complete)
        self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 0)
        call = cast(Mock, self.launch).call_args
        assert call is not None
        self.assertEqual(cast(list[str], call.args[4])[2:6],
                         ["--model", "gpt-6.2-sol", "-c", 'model_reasoning_effort="high"'])
        self.assert_new_row(home)

    def test_clone_refuses_an_unknown_saved_name_and_names_the_native_id_route(self) -> None:
        self.source("claude", self.clone_scratch / ".claude", ["claude"], footer="Opus 4.8 high")
        diagnostic = io.StringIO()
        with redirect_stderr(diagnostic):
            self.assertEqual(shutdown.main(["clone", "only-a-tab-label", "alpha-copy"]), 2)
        self.assertIn("Use the native session ID", diagnostic.getvalue())
        cast(Mock, self.launch).assert_not_called()
        cast(Mock, self.client_factory).assert_not_called()

    def test_clone_resolves_saved_names_across_servers_and_refuses_ambiguity(self) -> None:
        home = self.clone_scratch / ".claude"
        self.source("claude", home, ["claude"], footer="Opus 4.8 high", identity=THIRD)
        cast(Mock, self.client.tab_sessions).return_value = [herdr.TabSession(PANE, "bob", "workspace", THIRD)]

        def native_session(pane: str, _kind: str, _timeout: float) -> str:
            return THIRD if pane == PANE else FORK

        cast(Mock, self.native).side_effect = native_session
        bob = pane_record.launch(PANE, THIRD, str(self.folder), {}, ["claude", "-n", "bob"])
        other = pane_record.launch(PANE, "019b3a40-4250-7000-8000-000000000204", str(self.folder), {},
                                   ["claude", "-n", "bob"])
        pane_record.write("fixture", bob)
        pane_record.write("second-server", other)
        diagnostic = io.StringIO()
        with redirect_stderr(diagnostic):
            self.assertEqual(shutdown.main(["clone", "bob", "alpha-copy"]), 2)
        self.assertIn("several saved sessions match", diagnostic.getvalue())
        cast(Mock, self.launch).assert_not_called()
        pane_record.record_path("second-server").unlink()
        self.assertEqual(shutdown.main(["clone", "bob", "alpha-copy"]), 0)
        call = cast(Mock, self.launch).call_args
        assert call is not None
        self.assertEqual(cast(list[str], call.args[4])[:3], ["--resume", THIRD, "--fork-session"])

    def test_clone_refuses_a_held_checkout_before_launch_or_admission(self) -> None:
        self.source("claude", self.clone_scratch / ".claude4", ["claude"], footer="Opus 4.8 high")
        with (patch.object(build_folders, "hold_checkout_publication",
                           side_effect=BlockingIOError("publication name is held")) as hold,
              redirect_stderr(io.StringIO()) as errors):
            self.assertNotEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 0)
        hold.assert_called_once_with(self.folder)
        self.assertIn("publication name is held", errors.getvalue())
        cast(Mock, self.launch).assert_not_called()
        self.assertEqual(staff.initial_snapshot().rows, (self.owner,))

    def test_clone_refuses_an_existing_staff_name_before_launch(self) -> None:
        self.assertEqual(shutdown.main(["clone", SOURCE, "ALPHA"]), 2)
        cast(Mock, self.launch).assert_not_called()
        self.assertEqual(staff.initial_snapshot().rows, (self.owner,))

    def test_clone_refuses_a_stopped_source_before_launch(self) -> None:
        with patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()):
            self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 2)
        cast(Mock, self.launch).assert_not_called()
        self.assertEqual(staff.initial_snapshot().rows, (self.owner,))

    def test_clone_refuses_to_attach_its_staff_row_to_the_source_id(self) -> None:
        self.source("claude", self.clone_scratch / ".claude4", ["claude"], footer="Opus 4.8 high")
        cast(Mock, self.native).side_effect = None
        cast(Mock, self.native).return_value = SOURCE
        self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 2)
        self.assertEqual(staff.initial_snapshot().rows, (self.owner,))
        cast(Mock, self.remember).assert_not_called()

    def test_clone_refuses_multiple_live_panes_for_one_claude_session(self) -> None:
        self.source("claude", self.clone_scratch / ".claude4", ["claude"], footer="Opus 4.8 high")
        cast(Mock, self.processes).return_value = sessions.SessionProcesses((42, 44))
        cast(Mock, self.place).side_effect = [herdr.HerdrPlace("fixture", PANE), herdr.HerdrPlace("fixture", "w1:p9")]
        self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 2)
        cast(Mock, self.launch).assert_not_called()

    def test_clone_uses_the_proved_server_instead_of_the_shared_server(self) -> None:
        self.source("claude", self.clone_scratch / ".claude4", ["claude"], footer="Opus 4.8 high")
        self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 0)
        cast(Mock, self.client_factory).assert_called_once_with("fixture")

    def test_clone_refuses_unproved_source_placement(self) -> None:
        self.source("claude", self.clone_scratch / ".claude4", ["claude"], footer="Opus 4.8 high")
        cast(Mock, self.place).return_value = pane_reader.UnprovedHerdrPlacement("cannot prove the source placement")
        self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 2)
        cast(Mock, self.client_factory).assert_not_called()
        cast(Mock, self.launch).assert_not_called()

    def test_clone_refuses_a_missing_live_effort_even_with_launch_flags(self) -> None:
        self.source("claude", self.clone_scratch / ".claude4", ["claude", "--effort", "high"], footer="Opus 4.8")
        diagnostic = io.StringIO()
        with redirect_stderr(diagnostic):
            self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 2)
        self.assertIn("cannot prove the current effort", diagnostic.getvalue())
        cast(Mock, self.launch).assert_not_called()

    def test_clone_restores_account_environment_and_checks_the_started_account(self) -> None:
        home = self.clone_scratch / ".claude4"
        wrong = self.clone_scratch / ".claude5"
        self.source("claude", home, ["claude"], footer="Opus 4.8 high", clone_home=wrong)
        cast(Mock, self.prepare).side_effect = None
        cast(Mock, self.prepare).return_value = herdr.PreparedAgentEnvironment(self.folder, {"CLAUDE_CONFIG_DIR": str(wrong)})
        self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 2)
        self.assertEqual(self.launched_environment().env["CLAUDE_CONFIG_DIR"], str(home))
        self.assertEqual(staff.initial_snapshot().rows, (self.owner,))
        cast(Mock, self.publication).assert_not_called()

    def test_clone_preserves_an_implicit_claude_account_after_environment_loading(self) -> None:
        home = self.clone_scratch / ".claude"
        self.source("claude", home, ["claude"], footer="Opus 4.8 high", implicit_account=True)
        cast(Mock, self.prepare).side_effect = None
        cast(Mock, self.prepare).return_value = herdr.PreparedAgentEnvironment(
            self.folder, {"HOME": "/another/home", "CLAUDE_CONFIG_DIR": str(home), "PATH": "/bin"})
        self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 0)
        prepared = self.launched_environment()
        self.assertEqual(prepared.env, {"HOME": str(home.parent), "PATH": "/bin"})
        self.assertIn("CLAUDE_CONFIG_DIR", prepared.unset_environment)
        self.assert_new_row(home)
        saved = pane_record.publication_for_session(FORK)
        assert saved is not None
        self.assertEqual(saved.entry.get("implicit_claude_home"), str(home.parent))

    def test_clone_refuses_an_explicit_account_for_an_implicit_source(self) -> None:
        home = self.clone_scratch / ".claude"
        self.source("claude", home, ["claude"], footer="Opus 4.8 high", implicit_account=True,
                    clone_uses_explicit_account=True)
        self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 2)
        self.assertEqual(staff.initial_snapshot().rows, (self.owner,))
        cast(Mock, self.publication).assert_not_called()
        cast(Mock, self.client.close_terminal_pane).assert_called_once_with(FORK_PANE, "fixture-terminal")

    def test_clone_refuses_reserved_message_addresses(self) -> None:
        for name in ("user", "USER", "staff:alpha", "session:alpha", "codex:alpha", "uds:alpha", "worker:alpha"):
            with self.subTest(name=name):
                self.assertEqual(shutdown.main(["clone", SOURCE, name]), 2)
        cast(Mock, self.launch).assert_not_called()

    def test_source_and_clone_names_resolve_to_separate_native_addresses(self) -> None:
        self.source("claude", self.clone_scratch / ".claude4", ["claude"], footer="Opus 4.8 high")
        self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 0)
        entries = [
            roster.RosterEntry("natedev", "claude", "freestanding", name, "idle",
                               roster.Messageable(f"session:{identity}"), str(self.folder),
                               roster.NoShowrunner(), roster.NoDirector(), roster.NotAWorker(),
                               session=roster.ClaudeSession(identity))
            for name, identity in (("alpha", SOURCE), ("alpha-copy", FORK))
        ]
        record = staff.initial_snapshot()
        for name, identity in (("alpha", SOURCE), ("alpha-copy", FORK)):
            result = send.resolve_recipient(name, send.LocalOnly(), roster.Roster(entries, []), membership=record)
            self.assertEqual(result, send.ClaudeRecipient(f"session:{identity}"))

    def test_clone_does_not_replace_a_row_admitted_during_launch(self) -> None:
        home = self.clone_scratch / ".claude4"
        self.source("claude", home, ["claude"], footer="Opus 4.8 high")

        def competing_writer(*_args: object, **_kwargs: object) -> herdr.AgentLaunched:
            _ = staff.create_session("Alpha-Copy", THIRD, staff.SessionLaunchFolder("natedev", self.folder),
                                     staff.SessionHome(home))
            return herdr.ForkLaunched(FORK_PANE, herdr.PromptSubmissionNotRequired(), "fixture-terminal")

        cast(Mock, self.launch).side_effect = competing_writer
        self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 2)
        record = staff.initial_snapshot()
        self.assertIsNotNone(record.by_current_session(THIRD))
        self.assertIsNone(record.by_current_session(FORK))
        cast(Mock, self.publication).assert_not_called()
        cast(Mock, self.client.close_terminal_pane).assert_called_once_with(FORK_PANE, "fixture-terminal")

    def test_staff_rejects_later_casefold_name_collisions_with_a_session(self) -> None:
        _ = staff.create_session("alpha-copy", FORK, staff.SessionLaunchFolder("natedev", self.folder),
                                 staff.SessionHome(self.clone_scratch / ".claude"))
        with self.assertRaisesRegex(staff.StaffRefused, "another staff row"):
            _ = staff.ensure("showrunner", name="Alpha-Copy", runtime_id=THIRD)
        with self.assertRaisesRegex(staff.StaffRefused, "another staff row"):
            _ = staff.rename(self.owner.id, "ALPHA-COPY")
        self.assertEqual(staff.initial_snapshot().by_id(self.owner.id), self.owner)

    def test_clone_removes_its_launch_and_terminal_when_staff_rejects_admission(self) -> None:
        self.source("claude", self.clone_scratch / ".claude", ["claude"], footer="Opus 4.8 high")
        with patch.object(staff, "create_session", side_effect=staff.StaffRefused("name taken")):
            self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 2)
        cast(Mock, self.publication).assert_called_once()
        self.assertIsNone(pane_record.publication_for_session(FORK))
        cast(Mock, self.client.close_terminal_pane).assert_called_once_with(FORK_PANE, "fixture-terminal")

    def test_clone_does_not_admit_staff_if_the_launch_cannot_be_saved(self) -> None:
        self.source("claude", self.clone_scratch / ".claude", ["claude"], footer="Opus 4.8 high")
        cast(Mock, self.publication).side_effect = OSError("launch file unavailable")
        self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 2)
        self.assertEqual(staff.initial_snapshot().rows, (self.owner,))
        cast(Mock, self.client.close_terminal_pane).assert_called_once_with(FORK_PANE, "fixture-terminal")

    def test_clone_recovers_a_managed_fork_after_the_staff_reply_is_lost(self) -> None:
        self.assert_clone_recovers_after_lost_reply(managed=True)

    def test_clone_recovers_an_unmanaged_fork_after_the_staff_reply_is_lost(self) -> None:
        self.assert_clone_recovers_after_lost_reply(managed=False)

    def test_clone_recovers_after_another_pane_write_converts_the_fork_record(self) -> None:
        self.assert_clone_recovers_after_lost_reply(managed=True, convert_pane=True)

    def assert_clone_recovers_after_lost_reply(self, *, managed: bool, convert_pane: bool = False) -> None:
        config = self.root / "clone-config"
        environment = config_environment(config)
        workspace = self.folder.parent if managed else self.root / "unrelated-worktrees"
        _ = write_config_fixture(config / "build_folders.conf", f"roots.workspace={workspace}\n")
        self.source("claude", self.clone_scratch / ".claude", ["claude"], footer="Opus 4.8 high")
        store = cast(Callable[..., None], getattr(staff, "_store"))

        def lose_reply(*args: object, **kwargs: object) -> None:
            store(*args, **kwargs)
            raise staff.StaffUnreadable("lost staff reply")

        diagnostic = io.StringIO()
        with patch.dict(os.environ, environment):
            with patch.object(staff, "_store", side_effect=lose_reply), redirect_stderr(diagnostic):
                self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 2)
            self.assertIn("staff admission is unconfirmed", diagnostic.getvalue())
            row = staff.initial_snapshot().by_current_session(FORK)
            assert row is not None
            if convert_pane:
                server = self.client.session
                self.assertEqual(pane_record.read_strict(server)[FORK_PANE].get("session_id"), FORK)
                pane_record.write(server, pane_record.launch("w1:p3", THIRD, str(self.folder), {}, ["claude"], kind="claude"))
                self.assertEqual(pane_record.read_strict(server)[FORK_PANE].get("staff_id"), row.id)
            names = build_folders.checkout_publication_names(self.folder)
            if managed:
                self.assertIn("remains unresolved", build_folders.publication_removal_use(names))
            else:
                self.assertEqual(names, ())
            with (patch.object(staff, "create_session", side_effect=AssertionError("retry tried to create the row")),
                  redirect_stderr(retry_errors := io.StringIO())):
                self.assertEqual(shutdown.main(["clone", SOURCE, "alpha-copy"]), 0, retry_errors.getvalue())
            self.assertEqual(staff.initial_snapshot().by_current_session(FORK), row)
            self.assertEqual(build_folders.publication_removal_use(names), "")
        self.assertIsNotNone(pane_record.publication_for_session(FORK))
        cast(Mock, self.launch).assert_called_once()
        cast(Mock, self.client.close_terminal_pane).assert_not_called()

    def test_create_session_validates_name_and_identity_on_the_staff_owner(self) -> None:
        with patch.object(staff, "is_owner", return_value=False):
            folder = staff.SessionLaunchFolder("mac", self.folder)
            home = staff.SessionHome(self.clone_scratch / ".claude4")
            row = staff.create_session("alpha-copy", FORK, folder, home)
            self.assertEqual(row.kind, "session")
            self.assertEqual(row.home, home)
            with self.assertRaisesRegex(staff.StaffRefused, "another staff row"):
                _ = staff.create_session("ALPHA-COPY", THIRD, folder, home)
            with self.assertRaisesRegex(staff.StaffRefused, "runtime identity"):
                _ = staff.create_session("another-name", FORK, folder, home)

    def test_probe_cleanup_removes_only_the_scratch_folder_after_failure(self) -> None:
        projects = self.clone_scratch / ".claude" / "projects"
        project = projects / "worktree"
        project.mkdir(parents=True)
        transcript = project / f"{SOURCE}.jsonl"
        _ = transcript.write_text("source transcript\n")

        with (patch.object(scratch, "remove", wraps=scratch.remove) as remove,
              self.assertRaisesRegex(ValueError, "probe failed"),
              scratch.temporary_folder("clone-probe") as probe):
            self.assertEqual(probe.parent, self.root / "scratch")
            fixture_projects = probe / ".claude" / "projects"
            fixture_projects.mkdir(parents=True)
            _ = (fixture_projects / f"{FORK}.jsonl").write_text("fork transcript\n")
            alias = probe / ".claude6"
            alias.mkdir()
            (alias / "projects").symlink_to(projects, target_is_directory=True)
            raise ValueError("probe failed")

        remove.assert_called_once_with(probe)
        self.assertFalse(probe.exists())
        self.assertEqual(list(projects.iterdir()), [project])
        self.assertEqual(list(project.iterdir()), [transcript])
        self.assertEqual(transcript.read_text(), "source transcript\n")


def prepare_fixture_environment(cwd: str, environment: dict[str, str],
                                unset: frozenset[str] = herdr.NO_ENVIRONMENT_REMOVALS) -> herdr.PreparedAgentEnvironment:
    return herdr.PreparedAgentEnvironment(Path(cwd), environment, unset)
