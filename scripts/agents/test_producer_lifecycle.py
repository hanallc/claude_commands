"""Test producer lifecycle commands with private records and a fake herdr."""
from __future__ import annotations

import fcntl
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, cast, override
from unittest.mock import Mock, patch

from scripts.production import list_records
from scripts.agents import cast as producer_cast
from scripts.agents import pane_record, producer_creation, producer_lifecycle, remote, restart, restart_support, shutdown, shutdown_record, stop_resume
from scripts.agents.test_stop_resume import ProducerAdmissionWorld, producer_first_fixture
from scripts.herdr import pane_reader, herdr, pane_launch
from scripts.lib import models_registry
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.script_envelope import script_prompt
from scripts.lib.test_models_registry import write_registry
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.message import review_hold, roster, sessions
from scripts.production import broadcast, staff, the_list, update_registration
from scripts.production.staff_test_support import (
    fixture_list_producer,
    fixture_member, fixture_runtime_id, legacy_producer_fixture, write_staff_launch_accounts,
)
from scripts.review_links import list_draft
from scripts.maintenance import vault_save
from scripts.worktree import worktree_links

SUBMIT_OPENING = herdr.Herdr.submit_opening_prompt
OLD_NAME_FILES = producer_lifecycle.old_name_files
OPENING_TEXT = {
    "claude": script_prompt("Read ~/rust/hanadocs/dwight/README.md, then run /producer:produce."),
    "codex": script_prompt("Read ~/rust/hanadocs/dwight/README.md, then run $producer-produce."),
}
ZERO_PANE_PROCESS_IDS: dict[str, object] = {
    "process_info": {"shell_pid": 0, "foreground_process_group_id": 0, "foreground_processes": []},
}
type Rollout = Literal["clean", "malformed", "malformed-only", "no-timestamp", "partial"]


@contextmanager
def opening_transcript(world: ProducerAdmissionWorld, sent: list[str], *,
                       rollout: Rollout = "clean") -> Generator[Path]:
    client = world.case.client
    path = (world.home / f"projects/producer/{world.identity}.jsonl" if world.kind == "claude"
            else world.home / f"sessions/2026/11/18/rollout-2026-11-18T00-00-00-{world.identity}.jsonl")

    def write_turn(pane: str, text: str) -> None:
        if pane != world.pane:
            raise AssertionError("unexpected opening prompt pane")
        if rollout in ("partial", "no-timestamp") and sent or rollout == "malformed-only" and len(sent) > 1:
            raise AssertionError("the opening prompt was already sent")
        sent.append(text)
        stamp = datetime.now(timezone.utc).isoformat()
        turn: dict[str, object]
        if world.kind == "claude":
            turn = {"type": "user", "timestamp": stamp, "message": {"content": text}}
        else:
            turn = {"type": "response_item", "timestamp": stamp, "payload": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}
        if rollout == "no-timestamp":
            _ = turn.pop("timestamp")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            if rollout == "malformed" or rollout == "malformed-only" and len(sent) == 1:
                _ = stream.write('{"type":broken}\n{"timestamp":"invalid"}\n')
            if rollout != "malformed-only" or len(sent) == 2:
                _ = stream.write(json.dumps(turn) + ("" if rollout == "partial" else "\n"))

    def submit(pane: str, opening: herdr.OpeningPrompt, since: datetime, timeout_ms: int) -> herdr.PromptSubmitOutcome:
        if rollout in ("partial", "malformed-only", "no-timestamp") and not sent:
            write_turn(pane, script_prompt(opening.text))
            return herdr.PromptNotSubmitted("fixture interrupted prompt verification")
        return SUBMIT_OPENING(client, pane, opening, since, timeout_ms)

    with (patch.object(client, "submit_opening_prompt", side_effect=submit),
          patch.object(client, "wait_for_prompt_input", return_value=herdr.PromptInputReady(idle=True)),
          patch.object(client, "composer", return_value=herdr.ComposerInput("")),
          patch.object(herdr, "prompt_recipient_process", return_value=herdr.PromptRecipientUnavailable("fixture")),
          patch.object(herdr, "check_target", return_value=True),
          patch.object(client, "_prompt", side_effect=write_turn)):
        yield path


def command(*arguments: str) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        code = shutdown.main(list(arguments))
    return code, output.getvalue(), errors.getvalue()


def retain_producer_pane(row: staff.StaffRow) -> None:
    entry: pane_launch.StaffPaneLaunch = {"pane_id": "producer-pane", "staff_id": row.id,
        "model": "fixture", "remote_control": False, "environment": {}, "flags_read": True, "written_at": "fixture-start"}
    pane_record.save("fixture", {entry["pane_id"]: entry})


class CreateProducerTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        # A creation tells the List producer; these tests do not check that notice.
        notice = patch.object(restart_support, "send_message", return_value={"kind": "sent"})
        _ = notice.start()
        self.addCleanup(notice.stop)

    def test_add_producer_writes_media_rules(self) -> None:
        with producer_first_fixture("claude") as world:
            root = world.folder.parent
            environment = fixture_git_environment(world.case.root)
            _ = subprocess.run(["git", "-C", str(root), "init", "-q"], env=environment, check=True)
            registry = world.case.root / "configuration/models.conf"
            _ = write_registry(registry, {'roles': {'producer': 'claude:fable:high'}}, update=True)
            ignore = world.folder / ".gitignore"
            _ = ignore.write_bytes(b"# Keep this user rule.\r\nprivate.md\r\n")
            with (patch.object(roster, "roster", return_value=roster.Roster([], [])),
                  opening_transcript(world, [])):
                code, _, errors = command("add-producer", "dwight", "--job", "Fixture job")
                self.assertEqual(code, 0, errors)
                first = ignore.read_bytes()
                self.assertEqual(command("add-producer", "dwight", "--job", "Fixture job")[0], 0)
            self.assertEqual(ignore.read_bytes(), first)
            self.assertTrue(first.startswith(b"# Keep this user rule.\r\nprivate.md\r\n"))
            result = subprocess.run(
                ["git", "-C", str(root), "check-ignore",
                 "dwight/nested/shot.PNG", "dwight/nested/demo.mp4", "outside/nested/demo.mp4", "dwight/note.md"],
                env=environment, check=True, text=True, capture_output=True,
            )
            self.assertEqual(result.stdout.splitlines(), ["dwight/nested/shot.PNG", "dwight/nested/demo.mp4"])

    def test_add_producer_tells_the_list_producer_once_per_key(self) -> None:
        keeper = staff.StaffId("00000000-0000-4000-8000-00000000c0de")
        sent: list[tuple[str, str, str, int, str | None]] = []

        def send(recipient: str, _summary: str, text: str, *, key: str = "", repeat_minutes: int = 0,
                 recipient_kind: str | None = None, **_options: object) -> restart_support.MessageSendOutcome:
            sent.append((recipient, text, key, repeat_minutes, recipient_kind))
            return {"kind": "sent"}

        with producer_first_fixture("claude") as world:
            registry = world.case.root / "configuration/models.conf"
            _ = write_registry(registry, {'roles': {'producer': 'claude:fable:high'}}, update=True)
            with (patch.object(roster, "roster", return_value=roster.Roster([], [])),
                  patch.object(staff, "list_keeper_id", return_value=keeper),
                  patch.object(restart_support, "send_message", side_effect=send),
                  opening_transcript(world, [])):
                code, _, errors = command("add-producer", "dwight")
                self.assertEqual(code, 0, errors)
                self.assertEqual(command("add-producer", "dwight")[0], 0)
            row = next(row for row in staff.initial_snapshot().rows if row.name == "dwight")
        notice = (keeper, f"Added producer dwight with staff ID {row.id}. Job is No job supplied.",
                  f"producer-added-{row.id}", 1440, "producer")
        self.assertEqual(sent, [notice, notice])

    def test_remote_creation_retry_uses_the_saved_name(self) -> None:
        with producer_first_fixture("claude") as world:
            registry = world.case.root / "configuration/models.conf"
            marker = producer_creation.Marker("fixture-creation-machine", "1" * 32)
            _ = write_registry(registry, {"producer_creations": {"dwight": marker.value()}}, update=True)
            with patch.object(remote, "this_machine", return_value="fixture-other-machine"):
                code, output, errors = command("add-producer", "Dwight")
            self.assertEqual((code, output), (2, ""))
            self.assertEqual(errors.splitlines(), [
                "shutdown: the creation record is on fixture-creation-machine. Run agents add-producer dwight there.",
            ])

    def test_create_uses_the_producer_profile_and_passes_only_its_opening_prompt(self) -> None:
        cases: tuple[tuple[Literal["claude", "codex"], str, str, Rollout], ...] = (
            ("claude", "claude:fable:high", "claude3", "clean"),
            ("codex", "codex:gpt-test:high", "codex1", "clean"),
            ("codex", "codex:gpt-test:high", "codex1", "malformed"),
            ("codex", "codex:gpt-test:high", "codex1", "malformed-only"),
            ("codex", "codex:gpt-test:high", "codex1", "no-timestamp"),
            ("codex", "codex:gpt-test:high", "codex1", "partial"),
        )
        for kind, profile, account, rollout in cases:
            with self.subTest(profile=profile, rollout=rollout), producer_first_fixture(kind) as world:
                registry = world.case.root / "configuration/models.conf"
                _ = write_registry(registry, {"roles": {"producer": profile}}, update=True)
                template = world.case.root / "template.md"
                _ = template.write_text("# {name}\n\n{job}\n")
                readme = world.folder / "README.md"
                readme.unlink()
                sent: list[str] = []
                with (patch.object(producer_lifecycle, "TEMPLATE", template),
                      patch.object(roster, "roster", return_value=roster.Roster([], [])),
                      opening_transcript(world, sent, rollout=rollout) as transcript):
                    add = ("add-producer", "dwight", "--job", "Plan the next work")
                    if rollout in ("partial", "malformed-only", "no-timestamp"):
                        self.assertIn("fixture interrupted prompt verification", command(*add)[2])
                    if rollout == "partial":
                        code, output, errors = command(*add)
                        self.assertEqual((code, output), (2, ""))
                        self.assertEqual([line for line in errors.splitlines() if line != "unchanged"],
                                         ["shutdown: the first turn is still being written"])
                        self.assertEqual(command("resume", "dwight", "--resend-opening-prompt")[0], 1)
                        self.assertEqual(staff.initial_snapshot().rows, ())
                        self.assertEqual(sent, [OPENING_TEXT[world.kind]])
                        with transcript.open("a", encoding="utf-8") as stream:
                            _ = stream.write("\n")
                    if rollout == "malformed-only":
                        code, _, errors = command("resume", "dwight")
                        self.assertEqual(code, 1, errors)
                        self.assertIn("Check the pane, then run agents resume dwight --resend-opening-prompt", errors)
                        self.assertEqual(sent, [OPENING_TEXT[world.kind]])
                        with patch.object(world.case.client, "composer", return_value=herdr.ComposerInput("draft")):
                            code, _, errors = command("resume", "dwight", "--resend-opening-prompt")
                        self.assertEqual(code, 1, errors)
                        self.assertIn("check that the destination pane is idle and its input is empty", errors)
                        self.assertEqual(sent, [OPENING_TEXT[world.kind]])
                        code, _, errors = command("resume", "dwight", "--resend-opening-prompt")
                        self.assertEqual(code, 0, errors)
                        self.assertEqual(command("resume", "dwight", "--resend-opening-prompt")[0], 1)
                    code, output, errors = command(*add)
                    self.assertEqual(code, 0, errors)
                    self.assertEqual(command(*add), (0, output, ""))
                row = staff.initial_snapshot().by_path("dwight")
                assert row is not None
                self.assertIn(f"staff {row.id}, account {account}, tab {world.pane}", output)
                self.assertNotIn("profile_revision", pane_record.read("agents")[world.pane])
                self.assertNotIn("producers", models_registry.parse_registry(registry.read_text()))
                model = profile.split(":")[1]
                self.assertEqual(world.arguments[-1][world.arguments[-1].index("--model") + 1], model)
                self.assertEqual(readme.read_text(), "# dwight\n\nPlan the next work\n")
                self.assertEqual(sent, [OPENING_TEXT[world.kind]] * (2 if rollout == "malformed-only" else 1))

    def test_adoption_records_the_proved_home_before_pane_publication(self) -> None:
        name = "i1716-adoption"
        for account_changes in (False, True):
            with self.subTest(account_changes=account_changes), producer_first_fixture("codex") as world:
                world.folder = world.folder.rename(world.folder.with_name(name))
                registry = world.case.root / "configuration/models.conf"
                _ = write_registry(registry, {"roles": {f"producer.{name}": "codex:gpt-test:"}}, update=True)
                configuration = models_registry.launch_snapshot()
                settings = models_registry.producer_launch_settings(name=name, configuration=configuration)
                _ = world.open_tab("agents", "producers", name, str(world.folder), {"CODEX_HOME": str(world.home)})
                world.record_start(world.pane, ["--model", settings.model])
                arguments = [world.kind, *world.arguments[-1]]
                process = pane_reader.native_process(456, world.kind)
                foreground = herdr.ForegroundLaunch(process, 456, str(world.folder), arguments)
                if account_changes:
                    # The publication reads the process again after the initial proof.
                    world.environment = {**world.environment, "CODEX_HOME": str(world.case.root / ".codex2")}

                def adopt() -> stop_resume.ClaudeUp:
                    return stop_resume.adopt_named_producer(
                        stop_resume.ProducerFirstStart(name, world.folder), world.identity, world.pane, world.case.client,
                        settings=settings, configured_home=world.home, configuration=configuration)

                with (patch.object(world.case.client, "foreground_launch", return_value=foreground),
                      patch.object(pane_record, "process_arguments", return_value=arguments),
                      redirect_stderr(io.StringIO()) as errors):
                    if account_changes:
                        with self.assertRaisesRegex(ValueError, "producer publication uses another account"):
                            _ = adopt()
                    else:
                        self.assertEqual(adopt().session_id, world.identity)
                        self.assertNotIn("session home is unknown", errors.getvalue())
                row = staff.initial_snapshot().by_current_session(world.identity)
                assert row is not None
                self.assertEqual(row.home, staff.SessionHome(world.home))

    def test_named_producer_admits_the_native_profile_without_changing_the_default(self) -> None:
        cases: tuple[tuple[Literal["claude", "codex"], str, str], ...] = (
            ("claude", "create", "sonnet"),
            ("codex", "create", "gpt-test"),
            ("codex", "adopt", "gpt-test"),
            ("codex", "adopt", "gpt-wrong"),
        )
        for family, case, model in cases:
            name = f"i1716-launch-5-{case}-{model}"
            with self.subTest(family=family, case=case, model=model), producer_first_fixture(family) as world:
                if family == "claude":
                    world.case.select_launch_account("producers", "claude4")
                else:
                    world.case.select_launch_account("workers", "codex2")
                world.case.set_test_accounts()
                world.folder = world.folder.rename(world.folder.with_name(name))
                registry = world.case.root / "configuration/models.conf"
                profile = "claude:sonnet:high" if family == "claude" else "codex:gpt-test:"
                _ = write_registry(registry, {"roles": {"producer": "claude:opus:high",
                                                         f"producer.{name}": profile}}, update=True)

                def native_arguments(pid: int) -> list[str]:
                    self.assertEqual(pid, 456)
                    return [world.kind, *world.arguments[-1]]

                def foreground(pane: str, kind: str) -> herdr.ForegroundLaunch:
                    self.assertEqual(pane, world.pane)
                    return herdr.ForegroundLaunch(pane_reader.native_process(456, kind), 456,
                                                   str(world.folder), native_arguments(456))

                if case == "adopt":
                    marker = producer_creation.Marker(remote.this_machine(), "1" * 32)
                    producer_creation.claim(name, marker)
                    producer_creation.write_record(producer_creation.record_path(name), {
                        "creation_id": marker.creation_id, "opening_confirmed": world.identity})
                    _ = world.open_tab("agents", "producers", name, str(world.folder), {"CODEX_HOME": str(world.home)})
                    world.record_start(world.pane, ["--model", model])
                    entry = pane_record.launch(world.pane, world.identity, str(world.folder), world.environment,
                                               [world.kind, *world.arguments[-1]], kind=world.kind)
                    entry["name"] = name
                    pane_record.write("agents", entry)
                expected_snapshot = models_registry.launch_snapshot()
                with (patch.object(roster, "roster", return_value=roster.Roster([], [])),
                      patch.object(world.case.client, "foreground_launch", side_effect=foreground),
                      patch.object(pane_record, "process_arguments", side_effect=native_arguments),
                      opening_transcript(world, [])):
                    before = pane_record.read("agents")
                    code, output, errors = (command("resume", name) if case == "adopt"
                                            else command("add-producer", name, "--job", "Fixture job"))
                row = staff.initial_snapshot().by_current_session(world.identity)
                if model == "gpt-wrong":
                    self.assertNotEqual(code, 0)
                    self.assertIn("Expected gpt-test:", errors)
                    self.assertIsNone(row)
                    self.assertEqual(pane_record.read("agents"), before)
                    continue
                self.assertEqual(code, 0, errors)
                assert row is not None
                if case == "create":
                    self.assertIn(f"staff {row.id}, account {world.home.name[1:]}, tab {world.pane}", output)
                self.assertEqual((row.kind, row.home), ("test_producer", staff.SessionHome(world.home)))
                home_key = "CLAUDE_CONFIG_DIR" if family == "claude" else "CODEX_HOME"
                self.assertEqual(world.environment[home_key], str(world.home))
                publication = pane_record.read("agents")[world.pane]
                self.assertTrue(publication.get("producer_binding"))
                captured = expected_snapshot if case == "adopt" else models_registry.launch_snapshot(world.environment)
                self.assertEqual(captured.path, registry)
                self.assertEqual(publication.get("profile_revision"), captured.revision)
                arguments, = world.arguments
                self.assertEqual(arguments[arguments.index("--model") + 1], model)
                self.assertFalse(any(option.startswith("model_reasoning_effort=") for option in arguments))
                self.assertEqual(models_registry.producer_launch_settings().kind, "claude")

    def test_create_retry_reuses_the_readme_and_reserved_tab(self) -> None:
        with producer_first_fixture("claude") as world:
            registry = world.case.root / "configuration/models.conf"
            _ = write_registry(registry, {'roles': {'producer': 'claude:sonnet:high'}}, update=True)
            template = world.case.root / "template.md"
            _ = template.write_text("# {name}\n{job}\n")
            readme = world.folder / "README.md"
            previous = readme.read_bytes(), readme.stat().st_mtime_ns
            sent: list[str] = []
            with (patch.object(producer_lifecycle, "TEMPLATE", template),
                  patch.object(roster, "roster", return_value=roster.Roster([], [])),
                  opening_transcript(world, sent)):
                path = producer_creation.record_path("dwight")
                legacy = {"job": "", "readme": "# dwight", "folder": str(world.folder)}
                producer_creation.write_record(path, legacy)
                before = registry.read_bytes()
                code, _, errors = command("add-producer", "dwight")
                self.assertEqual(code, 2, errors)
                self.assertIn("the creation record has no creation ID", errors)
                self.assertEqual(registry.read_bytes(), before)
                self.assertEqual(producer_creation.read_record(path), legacy)
                path.unlink()
                with patch.object(herdr, "start_agent", return_value=herdr.AgentNotStarted("fixture start failed")):
                    code, _, errors = command("add-producer", "dwight")
                self.assertNotEqual(code, 0)
                self.assertIn("fixture start failed", errors)
                self.assertEqual(staff.initial_snapshot().rows, ())
                source = remote.this_machine()
                claimed = models_registry.parse_registry(registry.read_text())
                saved = producer_creation.read_record(path)
                marker = producer_creation.marker_for(saved)
                self.assertEqual(claimed["producer_creations"], {"dwight": marker.value()})
                self.assertNotIn("producers", claimed)
                with self.assertRaisesRegex(staff.StaffRefused, "already has a creation marker"):
                    _ = staff.producer_creation_registry("claim", "dwight", marker.value())
                for rival in (producer_creation.Marker(source, "1" * 32), producer_creation.Marker("other", marker.creation_id)):
                    with self.subTest(rival=rival):
                        for action in ("claim", "finish"):
                            with self.assertRaisesRegex(staff.StaffRefused, f"the creation record is on {source}"):
                                _ = staff.producer_creation_registry(action, "dwight", rival.value())
                        self.assertEqual(models_registry.parse_registry(registry.read_text()), claimed)
                other_panes = world.case.root / "other-panes"
                with (patch.object(remote, "this_machine", return_value="fixture-other-machine"),
                      patch.object(pane_record, "RECORD_DIR", other_panes),
                      patch.dict(os.environ, {"HERDR_PANE_RECORD_DIR": str(other_panes)})):
                    self.assertFalse(producer_creation.record_path("dwight").exists())
                    code, output, errors = command("resume", "dwight")
                    self.assertEqual((code, output), (1, ""))
                    self.assertEqual(errors.splitlines(), [f"dwight: the creation record is on {source}. Run agents add-producer dwight there."])
                    self.assertEqual(staff.initial_snapshot().rows, ())
                    self.assertEqual(len(world.case.client.opened), 1)
                    self.assertEqual(sent, [])
                readme_copy = readme.rename(readme.with_suffix(".saved"))
                code, _, errors = command("resume", "dwight")
                self.assertEqual(code, 1, errors)
                self.assertIn("producer README is unavailable. Run agents add-producer dwight.", errors)
                self.assertEqual(len(world.case.client.opened), 1)
                _ = readme_copy.rename(readme)
                template.unlink()
                code, _, errors = command("resume", "dwight")
                self.assertEqual(code, 0, errors)
                self.assertEqual(sent, [OPENING_TEXT[world.kind]])
                completed = models_registry.parse_registry(registry.read_text())
                self.assertNotIn("dwight", completed.get("producer_creations", {}))
                written = registry.read_bytes(), registry.stat().st_mtime_ns
                for name in ("dwight", "Dwight"):
                    with self.subTest(delayed_claim=name), self.assertRaisesRegex(staff.StaffRefused, "a staff row already has this name"):
                        _ = staff.producer_creation_registry("claim", name, f"other:{'2' * 32}")
                code, output, errors = command("add-producer", "dwight")
                self.assertEqual(code, 0, errors)
                self.assertIn(world.identity, output)
            self.assertEqual((registry.read_bytes(), registry.stat().st_mtime_ns), written)
            self.assertEqual((readme.read_bytes(), readme.stat().st_mtime_ns), previous)
            self.assertEqual(len(world.case.client.opened), 1)
            self.assertEqual(sent, [OPENING_TEXT[world.kind]])

    def test_create_retry_uses_proof_from_the_existing_pane(self) -> None:
        with producer_first_fixture("claude") as world:
            registry = world.case.root / "configuration/models.conf"
            _ = write_registry(registry, {'roles': {'producer': 'claude:fable:high'}}, update=True)
            template = world.case.root / "template.md"
            _ = template.write_text("# {name}\n{job}\n")

            def submits_without_confirmation(pane: str, opening: herdr.OpeningPrompt, since: datetime,
                                             timeout_ms: int) -> herdr.PromptNotSubmitted:
                self.assertIsInstance(SUBMIT_OPENING(world.case.client, pane, opening, since, timeout_ms),
                                      herdr.PromptSubmitted)
                return herdr.PromptNotSubmitted("fixture did not confirm the prompt")

            sent: list[str] = []
            with (patch.object(producer_lifecycle, "TEMPLATE", template),
                  patch.object(roster, "roster", return_value=roster.Roster([], [])),
                  opening_transcript(world, sent)):
                with patch.object(world.case.client, "submit_opening_prompt", side_effect=submits_without_confirmation):
                    self.assertIn("did not confirm", command("add-producer", "dwight")[2])
                with patch.object(world.case.client, "submit_opening_prompt",
                                  side_effect=AssertionError("prompt was already present")):
                    code, output, errors = command("add-producer", "dwight")
                self.assertEqual(code, 0, errors)
                self.assertIn(world.identity, output)
                self.assertEqual(sent, [OPENING_TEXT[world.kind]])
                self.assertEqual(len(world.case.client.opened), 1)

    def test_create_retry_keeps_prompt_proof_if_staff_admission_stops(self) -> None:
        with producer_first_fixture("claude") as world:
            registry = world.case.root / "configuration/models.conf"
            _ = write_registry(registry, {'roles': {'producer': 'claude:fable:high'}}, update=True)
            sent: list[str] = []
            with (patch.object(roster, "roster", return_value=roster.Roster([], [])),
                  opening_transcript(world, sent) as transcript):
                with patch.object(staff, "ensure", side_effect=OSError("fixture interrupted staff admission")):
                    self.assertIn("interrupted staff admission", command("add-producer", "dwight")[2])
                    self.assertEqual(staff.initial_snapshot().rows, ())
                saved = stop_resume.producer_admission_record("dwight")
                self.assertIn(f'"opening_confirmed": "{world.identity}"', saved.read_text())
                transcript.unlink()
                world.active = False
                world.case.launched.discard(world.identity)
                with patch.object(world.case.client, "submit_opening_prompt",
                                  side_effect=AssertionError("the saved mark confirms the prompt")):
                    code, _, errors = command("add-producer", "dwight")
                self.assertEqual(code, 0, errors)
                self.assertEqual(sent, [OPENING_TEXT[world.kind]])
                self.assertEqual(world.arguments[-1][world.arguments[-1].index("--resume") + 1], world.identity)

    def test_create_retry_sends_the_missing_prompt_to_an_admitted_producer(self) -> None:
        with producer_first_fixture("claude") as world:
            registry = world.case.root / "configuration/models.conf"
            _ = write_registry(registry, {'roles': {'producer': 'claude:fable:high'}}, update=True)
            sent: list[str] = []
            with (patch.object(roster, "roster", return_value=roster.Roster([], [])),
                  opening_transcript(world, sent)):
                with patch.object(world.case.client, "submit_opening_prompt",
                                  return_value=herdr.PromptNotSubmitted("fixture did not send the prompt")):
                    self.assertIn("did not send", command("add-producer", "dwight")[2])
                configuration = models_registry.launch_snapshot()
                admitted = stop_resume.adopt_named_producer(
                    stop_resume.ProducerFirstStart("dwight", world.folder), world.identity, world.pane, world.case.client,
                    settings=models_registry.producer_launch_settings(name="dwight", configuration=configuration),
                    configured_home=world.home, configuration=configuration)
                self.assertEqual(sent, [])
                path = producer_creation.record_path("dwight")
                receipt = cast(dict[str, object], json.loads(path.read_text()))
                _ = path.write_text(json.dumps({**receipt, "staff": admitted.session_id,
                                                "account": admitted.account, "tab": admitted.pane_id}))
                result = command("add-producer", "dwight")
                self.assertEqual(result[0], 0, result[2])
                self.assertEqual(command("add-producer", "dwight"), (0, result[1], ""))
                self.assertEqual(sent, [OPENING_TEXT[world.kind]])
                self.assertEqual(len(world.case.client.opened), 1)


class ProducerLifecycleTests(unittest.TestCase):
    root: Path = Path()
    config: Path = Path()
    registry: Path = Path()
    old_name_calls: list[str] = []
    real_old_name_files: bool = False
    notice_texts: list[dict[broadcast.BroadcastGroup, str]] = []

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_staff_launch_accounts(self.root)
        self.config = self.root / "configuration"
        _ = write_config_fixture(self.config / "shutdown.conf", "stop_grace_seconds=2\nkill_grace_seconds=1\n")
        _ = write_config_fixture(self.config / "staff.conf", f"producer_folder_root={self.root / 'documents'}\n")
        self.registry = self.config / "models.conf"
        _ = write_registry(self.registry, {'roles': {'producer': 'claude:sonnet:high'}})
        _ = cast(object, self.enterContext(patch.dict(os.environ, {**config_environment(self.config),
            "HOME": str(self.root), "STAFF_FILE": str(self.root / "staff.json"),
            "SHOWRUNNER_STATE_DIR": str(self.root / "state"), "CONF_DIR": str(self.registry.parent),
            "MODELS_CONFIG_PUBLISH": "0", "MODELS_CONFIG_TIER_ONLY": "1"})))
        _ = cast(object, self.enterContext(patch.object(pane_record, "RECORD_DIR", self.root / "panes")))
        _ = cast(object, self.enterContext(patch.object(roster, "roster", return_value=roster.Roster([], []))))
        _ = cast(object, self.enterContext(patch.object(restart_support, "send_message",
            side_effect=AssertionError("fixture did not declare a message"))))
        # A new conversation ID starts a separate process that sends kept messages.
        _ = cast(object, self.enterContext(patch.object(review_hold, "_start_release")))
        _ = cast(object, self.enterContext(patch.object(remote, "local_machine", return_value="natedev")))
        self.old_name_calls, self.notice_texts = [], []
        self.real_old_name_files = False

        def files(name: str) -> tuple[str, ...]:
            self.old_name_calls.append(name)
            return OLD_NAME_FILES(name) if self.real_old_name_files else ()

        def notices(_sender: str, texts: Mapping[broadcast.BroadcastGroup, str], *, delivery_id: str) -> list[broadcast.Delivery]:
            self.assertTrue(delivery_id.startswith("producer-rename:"))
            self.notice_texts.append(dict(texts))
            return []

        _ = cast(object, self.enterContext(patch.object(producer_lifecycle, "old_name_files", side_effect=files)))
        _ = cast(object, self.enterContext(patch.object(broadcast, "broadcast", side_effect=notices)))

    def producer(self, name: str) -> staff.StaffRow:
        folder = self.root / "documents" / name
        folder.mkdir(parents=True, exist_ok=True)
        _ = (folder / "README.md").write_text(f"# {name}\n")
        return fixture_member("producer", name=name, doc=staff.LiveDoc("natedev", folder),
                              worktree=staff.PresentWorktree("natedev", folder))

    def list_producer(self) -> staff.StaffRow:
        """Make the fixture List producer: a producer row that console.conf names."""
        keeper = self.producer("morty")
        _ = write_config_fixture(self.config / "console.conf", f"page.list.owner={keeper.id}\n")
        return keeper

    def test_create_refuses_the_staff_row_live_name_and_missing_template(self) -> None:
        taken = fixture_member("showrunner", name="taken")
        before = self.registry.read_bytes()
        self.assertIn("staff row", command("add-producer", taken.name)[2])
        live = roster.RosterEntry("natedev", "claude", "freestanding", "live", "running",
            roster.Messageable("session:live"), "", roster.NoShowrunner(), roster.NoDirector(), roster.NotAWorker())
        with patch.object(roster, "roster", return_value=roster.Roster([live], [])):
            self.assertIn("live session", command("add-producer", "live")[2])
        missing = self.root / "absent-template"
        with patch.object(producer_lifecycle, "TEMPLATE", missing):
            self.assertIn(str(missing), command("add-producer", "new")[2])
        self.assertEqual(self.registry.read_bytes(), before)
        self.assertFalse((self.root / "documents").exists())

    def test_create_continues_when_a_machine_is_not_reached(self) -> None:
        unreached = roster.PeerNotReachedProblem("mac: not reached: ssh: connect to host mac: No route to host")
        taken = fixture_member("showrunner", name="taken")
        live = roster.RosterEntry("natedev", "claude", "freestanding", "live", "running",
            roster.Messageable("session:live"), "", roster.NoShowrunner(), roster.NoDirector(), roster.NotAWorker())
        with patch.object(roster, "roster", return_value=roster.Roster([live], [unreached])):
            self.assertIn("staff row", command("add-producer", taken.name)[2])
            self.assertIn("live session", command("add-producer", "live")[2])
            errors = io.StringIO()
            with redirect_stderr(errors):
                producer_lifecycle.require_free_name("free", staff.snapshot())
        self.assertIn("not checked on mac: not reached", errors.getvalue())
        with (patch.object(roster, "roster", return_value=roster.Roster([], ["Claude session records: cannot read x"])),
              self.assertRaisesRegex(ValueError, "cannot check live session names")):
            producer_lifecycle.require_free_name("free", staff.snapshot())

    def test_rename_and_retire_are_refused_while_page_list_owner_names_no_producer_row(self) -> None:
        row = self.producer("dwight")
        runner = fixture_member("showrunner", name="runner")
        unset = "page.list.owner in config/console.conf gives no List producer staff ID"
        cases = (("page.list.owner=\n", unset), ("page.list.owner=dwight\n", "'dwight' is not a staff ID"),
                 (f"page.list.owner={runner.id}\n", f"page.list.owner is {runner.id}, and no producer row has this ID."))
        for setting, cause in cases:
            _ = write_config_fixture(self.config / "console.conf", setting)
            for action, arguments in (("renamed", ("rename", row.name, "new")), ("retired", ("retire", row.name))):
                with self.subTest(setting=setting, action=action):
                    errors = command(*arguments)[2]
                    self.assertIn(f"No producer can be {action}: ", errors)
                    self.assertIn(cause, errors)

    def test_rename_test_producer_skips_broadcast(self) -> None:
        _ = self.list_producer()
        folder = self.root / "documents" / "dwight"
        folder.mkdir()
        old = fixture_member("test_producer", name="dwight", doc=staff.LiveDoc("natedev", folder),
                             worktree=staff.PresentWorktree("natedev", folder))
        with patch.object(shutdown, "rename_repair_displays", return_value=True):
            code, _, errors = command("rename", old.name, "new")
        self.assertEqual(code, 0, errors)
        row = staff.snapshot().by_id(old.id)
        assert row is not None
        self.assertEqual(row.name, "new")
        self.assertEqual(self.notice_texts, [])

    def test_rename_keeps_identity_and_moves_the_doc(self) -> None:
        old = self.producer("dwight")
        _ = self.list_producer()
        taken = fixture_member("showrunner", name="taken")
        self.assertIn("keep the List producer", command("rename", "morty", "new")[2])
        self.assertIn("another staff row", command("rename", old.name, taken.name)[2])
        for name in (old.name, "new"):
            with self.subTest(pending_admission=name):
                admission = stop_resume.producer_admission_record(name)
                admission.parent.mkdir(exist_ok=True)
                _ = admission.write_text("{}")
                before = self.registry.read_bytes()
                self.assertIn(f"Run agents resume {name} first", command("rename", old.name, "new")[2])
                self.assertEqual(self.registry.read_bytes(), before)
                self.assertEqual(staff.snapshot().by_id(old.id), old)
                self.assertFalse(producer_lifecycle.pending_rename(old.name))
                admission.unlink()
        with patch.object(shutdown, "rename_repair_displays", return_value=True) as displays:
            code, output, errors = command("rename", old.name, "new")
        self.assertEqual(code, 0, errors)
        row = staff.snapshot().by_id(old.id)
        assert row is not None
        moved = self.root / "documents/new"
        self.assertEqual((row.name, row.current_session, row.doc, row.worktree, row.former_names),
                         ("new", old.current_session, staff.LiveDoc("natedev", moved),
                          staff.PresentWorktree("natedev", moved), ("dwight",)))
        self.assertIn(str(moved), output)
        self.assertFalse((self.root / "documents/dwight").exists())
        self.assertEqual((moved / "README.md").read_text(), "# dwight\n")
        displays.assert_called_once_with(row)
        self.assertEqual(self.notice_texts, [{broadcast.AllRoles(): "dwight is now new"}])

        with (patch.object(sessions, "running_sessions", return_value=[]),
              patch.object(herdr, "shared_session", return_value="fixture"),
              patch.object(pane_reader.HerdrReader, "panes", side_effect=OSError("fixture pane read failed"))):
            self.assertIn("cannot read producer panes: fixture pane read failed", command("rename", row.name, "next")[2])
            self.assertTrue(producer_lifecycle.pending_rename(row.name))
        with patch.object(shutdown, "rename_repair_displays", return_value=True) as displays:
            self.assertEqual(command("rename", "next", "final")[0], 0)
            before = self.registry.read_bytes()
            self.assertIn("saved rename no longer matches its producer", command("rename", row.name, "next")[2])
            displays.assert_called_once()
        self.assertTrue(producer_lifecycle.pending_rename(row.name))
        self.assertEqual(self.registry.read_bytes(), before)
        self.assertIsNotNone(staff.snapshot().by_path("final"))

        source = self.producer("alpha")
        replacement = self.producer("gamma")
        pane = {"pane_id": "producer-pane", "terminal_id": "terminal"}
        retain_producer_pane(source)
        with (patch.object(sessions, "running_sessions", return_value=[]),
              patch.object(herdr, "shared_session", return_value="fixture"),
              patch.object(pane_reader.HerdrReader, "panes", return_value=[pane]),
              patch.object(herdr.Herdr, "scan_row_panes", return_value=herdr.RowPaneScan({}, []))):
            with patch.object(pane_reader.HerdrReader, "result", side_effect=OSError("fixture process read failed")):
                errors = command("rename", source.name, "beta")[2]
                self.assertIn("cannot read producer panes: producer-pane: fixture process read failed", errors)
                self.assertTrue(producer_lifecycle.pending_rename(source.name))
            with patch.object(pane_reader.HerdrReader, "result", return_value=ZERO_PANE_PROCESS_IDS):
                code, _, errors = command("rename", source.name, "beta")
                self.assertEqual(code, 2)
                self.assertIn("cannot read producer panes: producer-pane: expected positive pane process ids", errors)
                self.assertTrue(producer_lifecycle.pending_rename(source.name))
        with patch.object(shutdown, "rename_repair_displays", return_value=True):
            self.assertIn("another staff row", command("rename", replacement.name, source.name)[2])
            code, _, errors = command("rename", source.name, "beta")
        self.assertEqual(code, 0, errors)
        self.assertEqual(staff.snapshot().by_path("gamma"), replacement)
        beta = self.root / "documents/beta"
        self.assertEqual(staff.snapshot().by_path("beta"), replace(
            source, name="beta", doc=staff.LiveDoc("natedev", beta), worktree=staff.PresentWorktree("natedev", beta),
            former_names=("alpha",)))
        self.assertFalse(producer_lifecycle.pending_rename(source.name))

    def test_rename_resumes_the_same_conversation_in_the_new_folder(self) -> None:
        _ = fixture_list_producer()
        old = self.producer("dwight")
        folder, moved = self.root / "documents/dwight", self.root / "documents/new"
        projects = self.root / ".claude/projects"
        conversation = projects / worktree_links.project_folder(folder) / f"{old.current_session}.jsonl"
        conversation.parent.mkdir(parents=True)
        content = b'{"type":"user","message":{"content":"before the rename"}}\n'
        _ = conversation.write_bytes(content)
        live = [True]
        stops: list[bool] = []
        starts: list[staff.StaffRow] = []

        def members(rows: list[staff.StaffRow], _record: staff.StaffSnapshot) -> list[staff.StaffRow]:
            return rows if live[0] else []

        def stop(_row: staff.StaffRow, _client: herdr.Herdr) -> bool:
            stops.append(folder.exists() and conversation.exists())
            live[0] = False
            return True

        def start(row: staff.StaffRow, _record: staff.StaffSnapshot, _client: herdr.Herdr) -> str:
            starts.append(row)
            if len(starts) == 1:
                raise OSError("fixture start failed")
            live[0] = True
            return "pane"

        with (patch.object(restart, "live_members", side_effect=members),
              patch.object(restart, "stop_row", side_effect=stop),
              patch.object(restart, "start_row", side_effect=start),
              patch.object(worktree_links.TranscriptMoves, "require_idle"),
              patch.object(herdr, "shared_session", return_value="fixture"),
              patch.object(shutdown, "rename_repair_displays", return_value=True)):
            code, _, errors = command("rename", old.name, "new")
            self.assertEqual(code, 2)
            self.assertIn("fixture start failed", errors)
            self.assertTrue(producer_lifecycle.pending_rename(old.name))
            self.assertEqual(self.old_name_calls, [])
            code, output, errors = command("rename", old.name, "new")
        self.assertEqual(code, 0, errors)
        self.assertIn(str(moved), output)
        self.assertEqual(stops, [True])
        self.assertEqual(len(starts), 2)
        self.assertEqual({(row.id, row.current_session, row.worktree) for row in starts},
                         {(old.id, old.current_session, staff.PresentWorktree("natedev", moved))})
        resumed = projects / worktree_links.project_folder(moved) / f"{old.current_session}.jsonl"
        self.assertEqual(resumed.read_bytes(), content)
        self.assertFalse(conversation.parent.exists())
        self.assertFalse(producer_lifecycle.pending_rename(old.name))
        self.assertEqual(self.old_name_calls, ["dwight"])
        self.assertEqual(self.notice_texts, [{broadcast.AllRoles(): "dwight is now new"}])

    def test_vault_save_finds_the_moved_folder_from_staff(self) -> None:
        _ = fixture_list_producer()
        old = self.producer("dwight")
        with patch.object(shutdown, "rename_repair_displays", return_value=True):
            self.assertEqual(command("rename", old.name, "new")[0], 0)
        documents = self.root / "documents"
        folders = vault_save.producer_folders(documents, staff.snapshot())
        self.assertEqual(folders, (documents / "new",))
        vault_save.install_producer_media_rules(folders[0])
        self.assertIn("*.[pP][nN][gG]", (documents / "new/.gitignore").read_text())

    def test_rename_sends_the_old_name_files_and_changes_none(self) -> None:
        _ = fixture_list_producer()
        repository = self.root / "repository"
        repository.mkdir()
        files = {"named.md": "Ask dwight.\n", "joined.md": "dwightly and dwight_old\n", "other.md": "Ask morty.\n"}
        for name, text in files.items():
            _ = (repository / name).write_text(text)
        environment = fixture_git_environment(self.root)
        _ = subprocess.run(["git", "init", "-q"], cwd=repository, check=True, env=environment)
        _ = subprocess.run(["git", "add", "."], cwd=repository, check=True, env=environment)
        old = self.producer("dwight")
        sent: list[tuple[str, str, str]] = []

        def send(recipient: str, _summary: str, text: str, *, key: str, repeat_minutes: int) -> dict[str, str]:
            self.assertEqual(repeat_minutes, 1440)
            sent.append((recipient, text, key))
            return {"kind": "sent"}

        self.real_old_name_files = True
        with (patch.object(producer_lifecycle, "REPOSITORY", repository),
              patch.object(restart_support, "send_message", side_effect=send),
              patch.object(shutdown, "rename_repair_displays", return_value=True)):
            self.assertEqual(command("rename", old.name, "new")[0], 0)
        self.assertEqual(len(sent), 1)
        recipient, text, key = sent[0]
        self.assertEqual(recipient, f"session:{old.current_session}")
        self.assertIn("dwight is now new", text)
        self.assertEqual(text.splitlines()[1:-1], ["named.md"])
        self.assertTrue(key.startswith("producer-rename-files:"))
        for name, text in files.items():
            self.assertEqual((repository / name).read_text(), text)

    def test_a_self_rename_continues_in_a_detached_process(self) -> None:
        _ = fixture_list_producer()
        old = self.producer("dwight")
        folder, moved = self.root / "documents/dwight", self.root / "documents/new"
        live = [True]
        stops: list[str] = []

        def members(rows: list[staff.StaffRow], _record: staff.StaffSnapshot) -> list[staff.StaffRow]:
            return rows if live[0] else []

        def stop(_row: staff.StaffRow, _client: herdr.Herdr) -> bool:
            stops.append(os.environ.get("CLAUDE_CODE_SESSION_ID", ""))
            live[0] = False
            return True

        def start(_row: staff.StaffRow, _record: staff.StaffSnapshot, _client: herdr.Herdr) -> str:
            live[0] = True
            return "pane"

        log = self.root / "rename.log"
        with (patch.object(restart, "live_members", side_effect=members),
              patch.object(restart, "stop_row", side_effect=stop),
              patch.object(restart, "start_row", side_effect=start),
              patch.object(stop_resume, "detach", return_value=log) as detach,
              patch.object(worktree_links.TranscriptMoves, "require_idle"),
              patch.object(herdr, "shared_session", return_value="fixture"),
              patch.object(shutdown, "rename_repair_displays", return_value=True)):
            with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": str(old.current_session)}):
                code, output, errors = command("rename", old.name, "new")
            self.assertEqual(code, 0, errors)
            detach.assert_called_once_with(["rename", "dwight", "new"], "rename",
                                           program=producer_lifecycle.AGENTS_PROGRAM)
            self.assertIn(f"Log: {log}", output)
            self.assertEqual(stops, [])
            self.assertTrue(folder.exists())
            self.assertTrue(producer_lifecycle.pending_rename(old.name))
            # The detached process has no session id and writes its output to the log.
            with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ""}):
                saved = os.dup(1), os.dup(2)
                try:
                    code = shutdown.main(["rename", "--log", str(log), "--requester", "dwight", old.name, "new"])
                finally:
                    _ = sys.stdout.flush(), sys.stderr.flush()
                    _ = os.dup2(saved[0], 1), os.dup2(saved[1], 2)
                    os.close(saved[0])
                    os.close(saved[1])
        self.assertEqual(code, 0)
        self.assertTrue(log.exists())
        self.assertEqual(stops, [""])
        self.assertTrue(live[0])
        self.assertFalse(folder.exists())
        self.assertTrue(moved.exists())
        self.assertFalse(producer_lifecycle.pending_rename(old.name))
        detach.assert_called_once()

    def test_rename_changes_the_full_old_path_and_lists_the_other_links(self) -> None:
        _ = fixture_list_producer()
        old = self.producer("dwight")
        documents = self.root / "documents"
        files = {"index.md": "See dwight/README.md.\n", "full.md": f"Open {documents}/dwight/notes.md\n",
                 "other.md": "See subdwight/x, documents/dwight-2/x and dwight.md\n"}
        for name, text in files.items():
            _ = (documents / name).write_text(text)
        folder = documents / "dwight"
        moved = documents / "new"
        history = documents / "archive/history.md"
        history.parent.mkdir()
        _ = history.write_text("Ask dwight.\n")
        own = {"README.md": b"# dwight\n", "link.md": b"See dwight/x.\n", ".gitignore": b"ignored.md\n",
               "joined.md": b"dwight-2 dwight_old subdwight dwightly Dwight\n", "binary": b"\0dwight\n",
               "ignored.md": b"dwight\n"}
        for name, content in own.items():
            _ = (folder / name).write_bytes(content)
        # Track the link at its destination so both searches find it after the move.
        _ = folder.rename(moved)
        environment = fixture_git_environment(self.root)
        _ = subprocess.run(["git", "init", "-q"], cwd=documents, check=True, env=environment)
        _ = subprocess.run(["git", "add", "."], cwd=documents, check=True, env=environment)
        for setting, value in (("grep.fullName", "true"), ("submodule.recurse", "true"), ("color.grep", "always")):
            _ = subprocess.run(["git", "config", setting, value], cwd=documents, check=True, env=environment)
        _ = moved.rename(folder)
        (folder / "notes").mkdir()
        for name, content in (("notes/plan.md", b"dwight's plan\n"), ("file.md", b"dwight.md\n"), ("end.md", b"dwight.\n")):
            own[name] = content
            _ = (folder / name).write_bytes(content)
        added = documents / "added.txt"
        _ = added.write_bytes(b"dwight wrote ~/documents/dwight/a and documents/dwight/b.\r\n\xff documents/dwight/\r\ndwight")
        sent: list[str] = []

        def send(_recipient: str, _summary: str, text: str, *, key: str, repeat_minutes: int) -> dict[str, str]:
            self.assertEqual((key.startswith("producer-rename-files:"), repeat_minutes), (True, 1440))
            sent.append(text)
            return {"kind": "sent"}

        with (patch.object(restart_support, "send_message", side_effect=send),
              patch.object(shutdown, "rename_repair_displays", return_value=True)):
            with patch.object(producer_lifecycle, "_rewrite_file", side_effect=PermissionError("fixture")):
                code, _, errors = command("rename", old.name, "new")
            self.assertEqual(code, 2)
            self.assertIn(f"still have documents/dwight/:\n{added}\n{documents / 'full.md'}\nRun agents rename dwight new again.",
                          errors)
            self.assertTrue(producer_lifecycle.pending_rename(old.name))
            self.assertEqual(sent, ["\n".join((
                f"dwight is now new. These files in {moved} still name dwight:",
                "README.md", "end.md", "file.md", "link.md", "notes/plan.md",
                f"These tracked vault files link to {documents}/dwight/:",
                str(documents / "full.md"), str(documents / "index.md"),
                "Correct them in your own commit. Do not change a file that records history."))])
            sent.clear()
            code, output, errors = command("rename", old.name, "new")
        self.assertEqual((code, sent), (0, []), errors)
        self.assertIn("new: 3 vault lines have the new folder path", output)
        self.assertEqual(added.read_bytes(),
                         b"dwight wrote ~/documents/new/a and documents/new/b.\r\n\xff documents/new/\r\ndwight")
        self.assertEqual((documents / "full.md").read_text(), f"Open {documents}/new/notes.md\n")
        for name in ("index.md", "other.md"):
            self.assertEqual((documents / name).read_text(), files[name])
        self.assertEqual(history.read_text(), "Ask dwight.\n")
        for name, content in own.items():
            self.assertEqual((moved / name).read_bytes(), content)

    def test_retirement_records_a_kept_handoff_request(self) -> None:
        row = self.producer("dwight")
        _ = self.list_producer()
        with patch.object(restart_support, "send_message",
                          return_value=restart_support.MessageKept(kind="kept", reason="in a review")) as send:
            for _ in range(2):
                code, output, errors = command("retire", row.name)
                self.assertEqual((code, errors), (0, ""), output)
                self.assertIn("handoff.md exists", output)
            self.assertEqual(send.call_count, 1)

    def test_retirement_moves_the_duty_and_list_items_to_separate_members(self) -> None:
        row, keeper = self.producer("dwight"), self.producer("morty")
        list_recipient = self.producer("list-owner")
        runner = fixture_member("showrunner", name="show")
        cleaner = fixture_member("unit", name="cleaner", parent=runner.id)
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        _ = staff.move_duty(duty, row.id)
        _ = write_config_fixture(self.config / "console.conf", f"page.list.owner={keeper.id}\n")
        item = the_list.add(keeper.id, "Open work", owner=runner.id, source="fixture", changes={"producer": row.id})
        _ = (self.root / "documents/dwight/handoff.md").write_text("Open work.\n", encoding="utf-8")
        arguments = ("retire", row.name, "--to", list_recipient.name)
        before = staff.snapshot()
        with (patch.object(producer_lifecycle, "_machinery_stop") as stop,
              patch.object(staff, "require_stopped"),
              patch.object(restart_support, "send_message", return_value={"kind": "sent"}),
              patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("claude", (456,)))):
            code, _, errors = command(*arguments)
            self.assertEqual(code, 2, errors)
            self.assertIn(duty.value, errors)
            self.assertIn(f"unit show/{cleaner.name} ({cleaner.id})", errors)
            self.assertIn(f"agents retire {row.id} --to {list_recipient.name} --duty-to", errors)
            self.assertEqual(staff.snapshot(), before)
            self.assertEqual(list_records.load(keeper.id, item.id), item)
            stop.assert_not_called()
            code, output, errors = command(*arguments, "--duty-to", cleaner.name)
            self.assertEqual((code, output, errors), (0, "dwight: retired\n", ""))
            stop.assert_called_once_with(row)
        record = staff.snapshot()
        self.assertIsNone(record.by_id(row.id))
        self.assertEqual(staff.duty_holder(record, duty), replace(cleaner, duties=(duty,)))
        self.assertEqual(list_records.load(keeper.id, item.id).producer, list_recipient.id)

    def test_retirement_removes_only_the_admitted_cast_for_this_producer(self) -> None:
        keeper = self.list_producer()
        for match in ("started", "admitted", "resumed", "other"):
            with self.subTest(match=match):
                row = self.producer("dwight-" + match)
                journal = producer_creation.cast_path(row.name)
                settings = models_registry.LaunchSettings("codex", "gpt-test", "medium", "")
                target = producer_cast.Target("w1:p1", row.name, row.current_session, settings, self.root, "codex1")
                if match == "started":
                    target.record(journal, row.name, "", producer_cast.CastStage.STARTED)
                else:
                    stage = producer_cast.CastStage.ADMITTED if match == "admitted" else producer_cast.CastStage.RESUMED
                    owner = keeper.id if match == "other" else row.id
                    target.record(journal, row.name, "", producer_cast.StaffCast(stage, owner))
                saved = producer_creation.read_record(journal)
                if match in ("started", "admitted"):
                    replacement = staff.native_id(fixture_runtime_id("new conversation " + match))
                    _ = staff.update_current_session(row.current_session, replacement)
                _ = (self.root / "documents" / row.name / "handoff.md").write_text("No work.")
                with (patch.object(producer_lifecycle, "_machinery_stop"), patch.object(staff, "require_stopped"),
                      patch.object(restart_support, "send_message", return_value={"kind": "sent"})):
                    code, _, errors = command("retire", row.name)
                self.assertEqual(code, 0, errors)
                self.assertEqual(producer_creation.read_record(journal), saved if match == "other" else {})

    def test_retirement_requests_handoff_once_moves_open_items_and_removes_the_record(self) -> None:
        row, morty = self.producer("dwight"), self.producer("morty")
        owner = fixture_member("showrunner", name="show")
        destination = self.producer("director")
        _ = write_config_fixture(self.config / "console.conf", f"page.list.owner={morty.id}\n")
        opened = the_list.add(morty.id, "Open work", owner=owner.id, source="fixture", changes={"producer": row.id})
        closed = the_list.add(morty.id, "Closed work", owner=owner.id, source="fixture", changes={"producer": row.id})
        closed = the_list.close(morty.id, closed.id, "Done", source="fixture")
        self.assertIn("morty", command("retire", "morty")[2])
        self.assertIn("active producer", command("retire", row.name, "--to", owner.name)[2])
        admission = stop_resume.producer_admission_record(row.name)
        admission.parent.mkdir(exist_ok=True)
        _ = admission.write_text("{}")
        self.assertIn(f"Run agents resume {row.name} first", command("retire", row.name)[2])
        self.assertEqual(list_records.load(morty.id, opened.id), opened)
        self.assertEqual(staff.snapshot().by_path(row.name), row)
        admission.unlink()
        with patch.object(update_registration, "question_records_for_document", return_value=[object()]):
            self.assertIn("open questions", command("retire", row.name)[2])
        with patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()) as stopped:
            self.assertIn("live destination producer", command("retire", row.name, "--to", destination.name)[2])
            stopped.assert_called_once_with(destination.current_session)

        peer = roster.RosterEntry("mac", "codex", "freestanding", destination.name, "unknown",
            roster.Messageable(f"codex:{destination.current_session}"), "", roster.NoShowrunner(),
            roster.NoDirector(), roster.NotAWorker(), thread=roster.CodexThread(destination.current_session))

        def destination_on_peer(member: staff.StaffRow) -> str:
            return "mac" if member.id == destination.id else "natedev"

        with (patch.object(stop_resume, "member_machine", side_effect=destination_on_peer),
              patch.object(roster, "peer_roster", return_value=roster.Roster([peer], []))):
            self.assertIn("live destination producer", command("retire", row.name, "--to", destination.name)[2])

        during_stop: list[list_records.ListItem] = []
        after_move: list[list_records.ListItem] = []

        def stop_with_assignment(_row: staff.StaffRow, _client: herdr.Herdr) -> bool:
            if stop.call_count == 1:
                return False
            if stop.call_count == 2:
                during_stop.append(the_list.add(morty.id, "Assigned during stop", owner=owner.id,
                                                source="fixture", changes={"producer": row.id}))
            return True

        def send_with_assignment(*_arguments: object, **_options: object) -> restart_support.MessageSent:
            if not after_move:
                after_move.append(the_list.add(morty.id, "Assigned during notice", owner=owner.id,
                                               source="fixture", changes={"producer": row.id}))
            return {"kind": "sent"}

        pane: dict[str, object] = {"pane_id": "producer-pane", "terminal_id": "terminal"}
        with (patch.object(restart_support, "send_message", return_value={"kind": "sent"}) as send,
              patch.object(restart, "stop_row", side_effect=stop_with_assignment) as stop,
              patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("claude", (456,))),
              patch.object(pane_reader.HerdrReader, "panes", return_value=[pane]) as panes,
              patch.object(herdr.Herdr, "scan_row_panes", return_value=herdr.RowPaneScan({row.id: [pane]}, [])) as scan,
              patch.object(herdr, "shared_session", return_value="fixture"),
              patch.object(herdr.Herdr, "pane_activity", return_value=herdr.PaneAtShell()),
              patch.object(herdr.Herdr, "close_tab_confirmed", return_value=True) as close_tab,
              patch.object(shutdown_record, "remove_started") as forget,
              patch.object(staff, "require_stopped")):
            send.side_effect = RuntimeError("fixture refused the handoff notice")
            self.assertIn("refused the handoff notice", command("retire", row.name, "--to", destination.name)[2])
            send.side_effect = None
            with (patch.object(stop_resume, "member_machine", side_effect=destination_on_peer),
                  patch.object(roster, "peer_roster", return_value=roster.Roster([replace(peer, status="idle")], []))):
                for _ in range(2):
                    code, output, errors = command("retire", row.name, "--to", destination.name)
                    self.assertEqual(code, 0, errors)
                    self.assertIn("handoff.md", output)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args_list[0], send.call_args_list[1])
            self.assertEqual(staff.snapshot().by_path(row.name), row)
            self.assertEqual(list_records.load(morty.id, opened.id), opened)
            stop.assert_not_called()
            handoff = self.root / "documents/dwight/handoff.md"
            _ = handoff.write_text("Open work. Review the scope.\n")
            self.assertIn("conversation did not stop", command("retire", row.name, "--to", destination.name)[2])
            self.assertEqual(list_records.load(morty.id, opened.id), opened)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(staff.snapshot().by_path(row.name), row)
            retain_producer_pane(row)
            scan.return_value = herdr.RowPaneScan({}, [herdr.UnknownPane("producer-pane", "", "fixture unreadable")])
            with patch.object(pane_reader.HerdrReader, "result", side_effect=OSError("fixture process read failed")):
                self.assertIn("cannot read producer panes: producer-pane: fixture process read failed",
                              command("retire", row.name, "--to", destination.name)[2])
            with patch.object(pane_reader.HerdrReader, "result", return_value=ZERO_PANE_PROCESS_IDS):
                code, _, errors = command("retire", row.name, "--to", destination.name)
                self.assertEqual(code, 2)
                self.assertIn("cannot read producer panes: producer-pane: expected positive pane process ids", errors)
            stop.assert_called_once()
            close_tab.assert_not_called()
            replacement = staff.native_id(fixture_runtime_id("retirement replacement"))
            _ = staff.update_current_session(row.current_session, replacement)
            errors = command("retire", row.name, "--to", destination.name)[2]
            self.assertIn(f"retirement belongs to session {row.current_session}", errors)
            self.assertIn(f"Current session is {replacement}", errors)
            stop.assert_called_once()
            self.assertEqual(list_records.load(morty.id, opened.id), opened)
            _ = staff.update_current_session(replacement, row.current_session)

            scan.return_value = herdr.RowPaneScan({row.id: [pane]}, [])
            send.side_effect = RuntimeError("fixture refused the List notice")
            self.assertIn("refused the List notice", command("retire", row.name, "--to", destination.name)[2])
            before_retry = list_records.load(morty.id, opened.id)
            self.assertEqual(len(before_retry.log), len(opened.log) + 1)
            self.assertEqual(list_records.load(morty.id, during_stop[0].id), during_stop[0])
            close_tab.assert_called_once_with("producer-pane", target=row.current_session, terminal="terminal")
            forget.assert_called_once_with([row.id])

            panes.return_value = []
            scan.return_value = herdr.RowPaneScan({}, [])
            send.side_effect = send_with_assignment
            self.assertIn("new open items belong to the producer", command("retire", row.name, "--to", destination.name)[2])
            self.assertEqual(send.call_args_list[2], send.call_args_list[3])
            self.assertEqual(staff.snapshot().by_path(row.name), row)
            self.assertEqual(list_records.load(morty.id, during_stop[0].id).producer, destination.id)
            send.side_effect = None
            result = command("retire", row.name, "--to", destination.name)
            self.assertEqual(result[0], 0, result)
            self.assertEqual(list_records.load(morty.id, opened.id), before_retry)
            self.assertEqual(stop.call_count, 4)
            self.assertEqual(close_tab.call_count, 1)
            self.assertEqual(send.call_count, 6)
        retired = staff.snapshot()
        self.assertIsNone(retired.by_id(row.id))
        self.assertIsNone(retired.by_path(row.name))
        self.assertIsNone(retired.by_member_reference(row.id))
        self.assertIsNone(staff.local_by_current_session(row.current_session))
        self.assertIsInstance(sessions.staff_recipient(row.name, retired), sessions.StaffNameMissing)
        self.assertNotIn(row.name, {member.name for member in retired.find(kind="producer")})
        self.assertTrue(handoff.is_file())
        moved = list_records.load(morty.id, opened.id)
        self.assertEqual((moved.producer, moved.log[-1].source), (destination.id, "agents retire"))
        for late in (*during_stop, *after_move):
            moved_late = list_records.load(morty.id, late.id)
            self.assertEqual((moved_late.producer, moved_late.log[-1].source), (destination.id, "agents retire"))
        self.assertEqual(list_records.load(morty.id, closed.id), closed)
        self.assertIn("Closed work", the_list.table(morty.id, include_closed=True))


    def test_retirement_removes_an_old_producer_record_without_a_handoff(self) -> None:
        _ = fixture_list_producer()
        row = self.producer("dwight")
        marked = legacy_producer_fixture(row.id, "claude:sonnet:high")
        self.assertTrue(marked.awaits_legacy_removal)
        self.assertEqual(staff.snapshot().by_id(row.id), marked)
        with patch.object(stop_resume, "_resume_once") as launch:
            resumed = stop_resume.resume(row.name)
        self.assertEqual(resumed, stop_resume.ResumeFailed(
            row.name, f"{row.name}: old retirement record. Use agents retire {row.id} to remove the record."))
        launch.assert_not_called()
        with (patch.object(producer_lifecycle, "_machinery_stop") as stop,
              patch.object(staff, "require_stopped")):
            code, output, errors = command("retire", row.name)
        self.assertEqual((code, output, errors), (0, "dwight: retired\n", ""))
        stop.assert_called_once_with(marked)
        self.assertIsNone(staff.snapshot().by_id(row.id))

    def test_producer_retirement_retries_receipt_cleanup_after_staff_removal(self) -> None:
        _ = fixture_list_producer()
        row = self.producer("dwight")
        _ = legacy_producer_fixture(row.id, "claude:sonnet:high")
        receipts = pane_record.record_directory()
        receipt = receipts / f".producer-retire-{row.id}"
        handoff = receipts / f".producer-handoff-{row.id}"
        handoff.parent.mkdir(parents=True, exist_ok=True)
        _ = handoff.write_text("{}\n", encoding="utf-8")
        unlink = Path.unlink

        def fail_unlink(path: Path, missing_ok: bool = False) -> None:
            if path == handoff:
                raise PermissionError("fixture receipt unlink failed")
            unlink(path, missing_ok=missing_ok)

        with (patch.object(producer_lifecycle, "_machinery_stop"),
              patch.object(staff, "require_stopped"),
              patch.object(Path, "unlink", fail_unlink)):
            code, output, errors = command("retire", row.name)
        self.assertNotEqual(code, 0, output)
        self.assertIn("fixture receipt unlink failed", errors)
        self.assertIsNone(staff.snapshot().by_id(row.id))
        self.assertTrue(handoff.exists())
        self.assertTrue(receipt.exists())
        unrelated = receipts / ".producer-retire-unrelated"
        _ = unrelated.write_text("{broken", encoding="utf-8")
        self.assertEqual(command("retire", row.name), (0, "dwight: retired\n", ""))
        self.assertFalse(handoff.exists())
        self.assertFalse(receipt.exists())
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "{broken")


    def assert_retirement_cleans_up(self, row: staff.StaffRow) -> None:
        retain_producer_pane(row)
        creation = producer_creation.record_path(row.name)
        producer_creation.write_record(creation, {"staff": row.id, "opening_confirmed": row.current_session})
        locks = staff.record_path().parent / "rows"
        keys = (row.id, f"producer-first-{row.name}", f"producer-marker-{row.name.casefold()}")
        for key in keys:
            with staff.slot_operation(key, row.name):
                pass
        paths = (creation, *(locks / f"{key}.lock" for key in keys))
        self.assertTrue(all(path.is_file() for path in paths))
        self.assertIn("producer-pane", pane_record.read_strict("fixture"))

        pane = {"pane_id": "producer-pane", "terminal_id": "terminal"}
        with (patch.object(restart, "read_row_panes", return_value=[(row, "producer-pane")]),
              patch.object(restart, "stop_row", return_value=True) as stop,
              patch.object(herdr, "shared_session", return_value="fixture"),
              patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane),
              patch.object(herdr.Herdr, "pane_activity", return_value=herdr.PaneAtShell()),
              patch.object(herdr.Herdr, "close_tab_confirmed", return_value=True) as close_tab,
              patch.object(staff, "require_stopped"),
              patch.object(restart_support, "send_message", return_value={"kind": "sent"}) as send):
            code, output, errors = command("retire", row.name)

        self.assertEqual((code, output, errors), (0, f"{row.name}: retired\n", ""))
        send.assert_not_called()
        stop.assert_called_once()
        close_tab.assert_called_once_with("producer-pane", target=row.current_session, terminal="terminal")
        self.assertIsNone(staff.snapshot().by_id(row.id))
        self.assertNotIn("producer-pane", pane_record.read_strict("fixture"))
        for path in paths:
            self.assertFalse(path.exists(), str(path))

    def test_retirement_waits_for_the_wrapper_to_leave_the_foreground(self) -> None:
        source = self.list_producer()
        assert isinstance(source.worktree, staff.PresentWorktree)
        pane = {"pane_id": "producer-pane", "terminal_id": "terminal"}
        wrapper = {"process_info": {"shell_pid": 10, "foreground_process_group_id": 20,
                   "foreground_processes": [{"pid": 20, "name": "python3", "argv": ["python3", "relaunch.py"]}]}}
        shell: dict[str, object] = {"process_info": {"shell_pid": 10, "foreground_process_group_id": 10, "foreground_processes": []}}
        for name, delayed in (("dwight", True), ("jim", False)):
            row = producer_creation.admit_clone(name, fixture_runtime_id(name),
                staff.ProducerClone(source.id), source.worktree, staff.SessionHome(self.root / ".claude3"))
            elapsed = 0.0

            def advance(seconds: float) -> None:
                nonlocal elapsed
                elapsed += seconds

            with (patch.object(restart, "read_row_panes", return_value=[(row, "producer-pane")]),
                  patch.object(restart, "stop_row", return_value=True),
                  patch.object(herdr, "shared_session", return_value="fixture"),
                  patch.object(herdr.Herdr, "pane_row", return_value=pane),
                  patch.object(herdr.Herdr, "result", return_value=wrapper) as info,
                  patch.object(herdr, "_startup_processes", return_value=herdr.PaneAtShell()),
                  patch.object(herdr.Herdr, "_close_pane", return_value=True) as close,
                  patch.object(herdr.Herdr, "panes", return_value=[]),
                  patch.object(herdr, "time", Mock(monotonic=lambda: elapsed, sleep=advance)),
                  patch.object(staff, "require_stopped")):
                if delayed:
                    code, _, errors = command("retire", row.name)
                    self.assertEqual(code, 2, errors)
                    self.assertIn("producer-pane", errors)
                    self.assertIn("python3", errors)
                    self.assertEqual(elapsed, 3.0)
                    close.assert_not_called()
                    self.assertEqual(staff.snapshot().by_id(row.id), row)
                info.side_effect = [wrapper, wrapper, shell, shell] if delayed else [shell, shell]
                self.assertEqual(command("retire", row.name), (0, f"{name}: retired\n", ""))
                close.assert_called_once_with("producer-pane")
                if not delayed:
                    self.assertEqual(elapsed, 0.0)

    def test_producer_retirement_cleans_up_a_clone_without_a_handoff(self) -> None:
        source = self.list_producer()
        assert isinstance(source.worktree, staff.PresentWorktree)
        row = producer_creation.admit_clone("dwight", fixture_runtime_id("producer clone"),
            staff.ProducerClone(source.id), source.worktree, staff.SessionHome(self.root / ".claude3"))
        self.assertFalse((self.root / "documents/dwight").exists())
        self.assert_retirement_cleans_up(row)

    def test_clone_retirement_moves_open_list_items_without_a_handoff(self) -> None:
        source = self.producer("morty")
        destination = self.producer("director")
        owner = fixture_member("showrunner", name="show")
        assert isinstance(source.worktree, staff.PresentWorktree)
        row = producer_creation.admit_clone("dwight", fixture_runtime_id("clone with open work"),
            staff.ProducerClone(source.id), source.worktree, staff.SessionHome(self.root / ".claude3"))
        _ = write_config_fixture(self.config / "console.conf", f"page.list.owner={source.id}\n")
        item = the_list.add(source.id, "Open work", owner=owner.id, source="fixture", changes={"producer": row.id})

        with (patch.object(producer_lifecycle, "_machinery_stop"),
              patch.object(staff, "require_stopped"),
              patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("claude", (456,))),
              patch.object(restart_support, "send_message", return_value={"kind": "sent"}) as send):
            self.assertEqual(command("retire", row.name, "--to", destination.name), (0, "dwight: retired\n", ""))

        moved = list_records.load(source.id, item.id)
        self.assertEqual((moved.producer, moved.log[-1].source), (destination.id, "agents retire"))
        self.assertIsNone(staff.snapshot().by_id(row.id))
        self.assertFalse((self.root / "documents/dwight/handoff.md").exists())
        send.assert_called_once()

    def test_retirement_refuses_a_recursive_list_row_before_moving_other_rows(self) -> None:
        source = self.producer("morty")
        owner = fixture_member("showrunner", name="show")
        assert isinstance(source.worktree, staff.PresentWorktree)
        row = producer_creation.admit_clone("dwight", fixture_runtime_id("clone with damaged work"),
            staff.ProducerClone(source.id), source.worktree, staff.SessionHome(self.root / ".claude3"))
        _ = write_config_fixture(self.config / "console.conf", f"page.list.owner={source.id}\n")
        item = the_list.add(source.id, "Open work", owner=owner.id, source="fixture", changes={"producer": row.id})
        damaged = the_list.add(source.id, "Unreadable work", owner=owner.id, source="fixture", changes={})
        store = list_draft.list_records(source.id, list_records.ListError)
        fields, body = store.read(damaged.id)
        depth = 20_000
        fields["schedule"] = "[" * depth + "0" + "]" * depth
        store.write(damaged.id, fields, body)
        paths = (store.path(item.id), store.path(damaged.id))
        before = [path.read_bytes() for path in paths]

        with (patch.object(producer_lifecycle, "_machinery_stop") as stop,
              patch.object(staff, "require_stopped"),
              patch.object(restart_support, "send_message", return_value={"kind": "sent"}) as send):
            try:
                status, output, errors = command("retire", row.name)
            finally:
                for path, original in zip(paths, before, strict=True):
                    self.assertTrue(path.read_bytes() == original, f"{path.name} changed")
            stop.assert_not_called()
            send.assert_not_called()
        self.assertEqual((status, output), (2, ""))
        self.assertIn(damaged.id, errors)
        self.assertIsNotNone(staff.snapshot().by_id(row.id))

    def test_retirement_checks_for_list_damage_after_shutdown(self) -> None:
        source = self.producer("morty")
        owner = fixture_member("showrunner", name="show")
        assert isinstance(source.worktree, staff.PresentWorktree)
        row = producer_creation.admit_clone("dwight", fixture_runtime_id("clone with damage during stop"),
            staff.ProducerClone(source.id), source.worktree, staff.SessionHome(self.root / ".claude3"))
        _ = write_config_fixture(self.config / "console.conf", f"page.list.owner={source.id}\n")
        item = the_list.add(source.id, "Open work", owner=owner.id, source="fixture", changes={"producer": row.id})
        damaged = the_list.add(source.id, "Work damaged during stop", owner=owner.id, source="fixture", changes={})
        store = list_draft.list_records(source.id, list_records.ListError)
        path = store.path(item.id)
        before = path.read_bytes()

        def damage_list(_row: staff.StaffRow) -> None:
            _ = store.path(damaged.id).write_text("missing frontmatter\n", encoding="utf-8")

        with (patch.object(producer_lifecycle, "_machinery_stop", side_effect=damage_list) as stop,
              patch.object(staff, "require_stopped"),
              patch.object(restart_support, "send_message", return_value={"kind": "sent"}) as send):
            status, output, errors = command("retire", row.name)
        stop.assert_called_once_with(row)
        self.assertEqual(path.read_bytes(), before)
        send.assert_not_called()
        self.assertEqual((status, output), (2, ""))
        self.assertIn(damaged.id, errors)
        self.assertIsNotNone(staff.snapshot().by_id(row.id))

    def test_retirement_retry_checks_creation_ownership_under_the_add_slot(self) -> None:
        row = self.producer("dwight")
        with patch.object(staff, "require_stopped"):
            self.assertEqual(staff.retire(row.id), row)
        key = f"producer-first-{row.name}"
        lock_path = staff.record_path().parent / "rows" / f"{key}.lock"
        with staff.slot_operation(key, row.name):
            pass
        receipt = pane_record.record_directory() / f".producer-retire-{row.id}"
        creation = producer_creation.record_path(row.name)
        read = producer_creation.read_record

        def read_while_locked(path: Path) -> dict[str, object]:
            self.assertEqual(path, creation)
            with lock_path.open("rb") as lock, self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return read(path)

        replacement = {"staff": fixture_runtime_id("replacement producer")}
        for saved in ({"staff": row.id}, replacement, {"opening_confirmed": row.id},
                      {**replacement, "opening_confirmed": row.id}, {"opening_confirmed": replacement["staff"]}):
            with self.subTest(saved=saved):
                producer_creation.write_record(receipt, {"completed_row": row.to_json()})
                producer_creation.write_record(creation, saved)
                with patch.object(producer_creation, "read_record", side_effect=read_while_locked):
                    self.assertEqual(command("retire", row.id), (0, "dwight: retired\n", ""))
                self.assertEqual(read(creation), {} if saved.get("staff", saved.get("opening_confirmed")) == row.id else saved)
                self.assertFalse(receipt.exists())

    def retire_with_records(self, row: staff.StaffRow) -> tuple[int, str, str]:
        _ = (self.root / "documents" / row.name / "handoff.md").write_text("No work.")
        with patch.object(producer_lifecycle, "_machinery_stop"), patch.object(staff, "require_stopped"):
            return command("retire", row.name)

    def test_a_retired_name_starts_a_new_creation_after_the_add_stopped_early(self) -> None:
        _ = self.list_producer()
        row = self.producer("dwight")
        creation = producer_creation.record_path(row.name)
        # add-producer stopped after the opening prompt and before it saved the staff ID.
        producer_creation.write_record(creation, {"job": "old job", "readme": "# dwight",
            "folder": str(self.root / "documents/dwight"), "opening_since": datetime.now(timezone.utc).isoformat(),
            "creation_id": "1" * 32, "opening_confirmed": row.current_session})
        self.assertEqual(self.retire_with_records(row), (0, "dwight: retired\n", ""))
        with patch.object(stop_resume, "_locked_first_producer_resume",
                          return_value=stop_resume.ResumeFailed("dwight", "fixture reached the start")):
            errors = command("add-producer", "dwight", "--job", "new job")[2]
        self.assertIn("fixture reached the start", errors)
        self.assertEqual(producer_creation.read_record(creation)["job"], "new job")

    def test_retirement_after_a_rename_clears_the_records_of_the_old_name(self) -> None:
        _ = self.list_producer()
        old = self.producer("Dwight")
        with patch.object(shutdown, "rename_repair_displays", return_value=True):
            code, _, errors = command("rename", old.name, "new")
        self.assertEqual(code, 0, errors)
        row = staff.update_current_session(old.current_session, staff.native_id(fixture_runtime_id("next conversation")))
        self.assertNotEqual(row.id, row.current_session)
        records = (producer_creation.record_path(old.name), producer_creation.cast_path(old.name))
        for path in records:
            producer_creation.write_record(path, {"staff": row.id})
        directory = pane_record.record_directory()
        renames = [directory / f".producer-rename-{key}" for key in (old.name, row.id, row.current_session)]
        for path in renames:
            producer_creation.write_record(path, {"staff": row.id, "folder": str(self.root / "documents/new")})
        another = directory / ".producer-rename-new"
        producer_creation.write_record(another, {"staff": fixture_runtime_id("another producer")})
        locks = [staff.record_path().parent / "rows" / f"{key}.lock"
                 for key in ("producer-first-Dwight", "producer-first-new", "producer-marker-dwight", "producer-marker-new")]
        self.assertTrue(locks[0].is_file())
        with staff.slot_operation("producer-marker-dwight", old.name):
            pass
        self.assertEqual(self.retire_with_records(row), (0, "new: retired\n", ""))
        self.assertEqual([path for path in (*records, *renames, *locks) if path.exists()], [])
        self.assertTrue(another.is_file())

    def rename_that_stops_after_the_staff_row(self, old: staff.StaffRow, new: str) -> staff.StaffRow:
        with patch.object(shutdown, "rename_repair_displays", side_effect=OSError("fixture stop")):
            code, _, errors = command("rename", old.name, new)
        self.assertEqual(code, 2)
        self.assertIn("fixture stop", errors)
        row = staff.snapshot().by_id(old.id)
        assert row is not None
        self.assertEqual(row.name, new)
        self.assertTrue(producer_lifecycle.pending_rename(old.name))
        return row

    def assert_new_producer_renames(self, name: str, new: str, *, stopped: staff.StaffRow,
                                    kept: Sequence[Path] = ()) -> None:
        """Make a producer with the name of a stopped rename, and rename it through the command."""
        row = fixture_member("producer", name=name, runtime_id=fixture_runtime_id("new " + name),
                             doc=staff.LiveDoc("natedev", self.root / "documents" / name))
        (self.root / "documents" / name).mkdir()
        self.assertNotEqual(row.id, stopped.id)

        def panes(rows: list[staff.StaffRow], _client: herdr.Herdr) -> list[tuple[staff.StaffRow, str]]:
            return [(member, "new-producer-pane") for member in rows if member.id == row.id]

        with (patch.object(sessions, "running_sessions", return_value=[]),
              patch.object(restart, "live_members", return_value=[]),
              patch.object(restart, "read_row_panes", side_effect=panes),
              patch.object(herdr, "shared_session", return_value="fixture"),
              patch.object(herdr.Herdr, "retitle", return_value=True) as retitle):
            code, _, errors = command("rename", name, new)
        self.assertEqual((code, errors), (0, ""))
        renamed = staff.snapshot().by_id(row.id)
        assert renamed is not None
        self.assertEqual((renamed.name, renamed.doc), (new, staff.LiveDoc("natedev", self.root / "documents" / new)))
        retitle.assert_called_once_with("new-producer-pane", new)
        self.assertCountEqual(pane_record.record_directory().glob(".producer-rename-*"), kept)

    def test_a_new_producer_with_the_old_name_of_a_stopped_rename_can_be_renamed(self) -> None:
        _ = self.list_producer()
        row = self.rename_that_stops_after_the_staff_row(self.producer("dwight"), "new")
        self.assertIn("dwight: retry the rename to new", command("rename", "dwight", "next")[2])
        self.assertTrue(producer_lifecycle.pending_rename("dwight"))
        self.assertEqual(self.retire_with_records(row), (0, "new: retired\n", ""))
        self.assertFalse(producer_lifecycle.pending_rename("dwight"))
        self.assert_new_producer_renames("dwight", "next", stopped=row)

    def vault_file(self) -> Path:
        """Make the documents a vault with one file that has the full path of the folder dwight."""
        documents = self.root / "documents"
        file = documents / "plan.md"
        _ = file.write_text("Open ~/documents/dwight/notes.md\n")
        environment = fixture_git_environment(self.root)
        for arguments in (("init", "-q"), ("add", ".")):
            _ = subprocess.run(["git", *arguments], cwd=documents, check=True, env=environment)
        return file

    def test_retirement_completes_the_vault_lines_of_a_stopped_rename(self) -> None:
        _ = self.list_producer()
        dwight = self.producer("dwight")
        file = self.vault_file()
        row = self.rename_that_stops_after_the_staff_row(dwight, "new")
        self.assertEqual(file.read_text(), "Open ~/documents/dwight/notes.md\n")
        remove_row = staff.retire

        def remove_row_last(identity: staff.StaffId) -> staff.StaffRow | None:
            self.assertEqual(file.read_text(), "Open ~/documents/new/notes.md\n")
            self.assertFalse(producer_lifecycle.pending_rename("dwight"))
            return remove_row(identity)

        with patch.object(staff, "retire", side_effect=remove_row_last) as removed:
            self.assertEqual(self.retire_with_records(row),
                             (0, "new: 1 vault lines have the new folder path\nnew: retired\n", ""))
        removed.assert_called_once_with(row.id)
        self.assertIsNone(staff.snapshot().by_id(row.id))
        self.assert_new_producer_renames("dwight", "next", stopped=row)
        self.assertEqual(file.read_text(), "Open ~/documents/new/notes.md\n")

    def test_retirement_corrects_the_vault_lines_to_the_folder_of_a_later_rename(self) -> None:
        _ = self.list_producer()
        dwight = self.producer("dwight")
        file = self.vault_file()
        row = self.rename_that_stops_after_the_staff_row(dwight, "new")
        with patch.object(shutdown, "rename_repair_displays", return_value=True):
            code, _, errors = command("rename", "new", "next")
        self.assertEqual(code, 0, errors)
        self.assertTrue(producer_lifecycle.pending_rename("dwight"))
        self.assertEqual(file.read_text(), "Open ~/documents/dwight/notes.md\n")
        row = staff.snapshot().by_id(row.id)
        assert row is not None
        self.assertEqual(self.retire_with_records(row),
                         (0, "next: 1 vault lines have the new folder path\nnext: retired\n", ""))
        self.assertFalse(producer_lifecycle.pending_rename("dwight"))
        self.assertEqual(file.read_text(), "Open ~/documents/next/notes.md\n")

    def test_retirement_finds_a_stopped_rename_by_an_earlier_conversation(self) -> None:
        _ = self.list_producer()
        dwight = self.producer("dwight")
        file = self.vault_file()
        earlier = staff.native_id(fixture_runtime_id("earlier conversation"))
        _ = staff.update_current_session(dwight.current_session, earlier)
        with patch.object(shutdown, "rename_repair_displays", side_effect=OSError("fixture stop")):
            self.assertIn("fixture stop", command("rename", earlier, "new")[2])
        self.assertTrue(producer_lifecycle.pending_rename(earlier))
        row = staff.update_current_session(earlier, staff.native_id(fixture_runtime_id("next conversation")))
        self.assertNotIn(earlier, (row.id, row.current_session))
        self.assertEqual(self.retire_with_records(row),
                         (0, "new: 1 vault lines have the new folder path\nnew: retired\n", ""))
        self.assertFalse(producer_lifecycle.pending_rename(earlier))
        self.assertEqual(file.read_text(), "Open ~/documents/new/notes.md\n")

    def test_retirement_changes_no_vault_line_if_the_folder_did_not_move(self) -> None:
        _ = self.list_producer()
        row = self.producer("dwight")
        file = self.vault_file()
        with patch.object(producer_lifecycle, "_move_and_rename", side_effect=OSError("fixture stop")):
            self.assertIn("fixture stop", command("rename", "dwight", "new")[2])
        self.assertTrue(producer_lifecycle.pending_rename("dwight"))
        self.assertEqual(self.retire_with_records(row), (0, "dwight: retired\n", ""))
        self.assertFalse(producer_lifecycle.pending_rename("dwight"))
        self.assertEqual(file.read_text(), "Open ~/documents/dwight/notes.md\n")

    def rename_that_stops_before_the_staff_document(self) -> staff.StaffRow:
        """Stop a retirement after its handoff check, and then stop a rename after the folder move."""
        row = self.producer("dwight")
        _ = (self.root / "documents/dwight/handoff.md").write_text("No work.")
        with patch.object(producer_lifecycle, "_machinery_stop", side_effect=OSError("fixture stop")):
            self.assertIn("fixture stop", command("retire", "dwight")[2])
        with patch.object(staff, "set_doc", side_effect=OSError("fixture stop")):
            self.assertIn("fixture stop", command("rename", "dwight", "new")[2])
        self.assertTrue(producer_lifecycle.pending_rename("dwight"))
        self.assertFalse((self.root / "documents/dwight").exists())
        self.assertEqual(staff.snapshot().by_id(row.id), row)
        return row

    def test_retirement_uses_the_saved_folder_if_the_staff_document_did_not_change(self) -> None:
        _ = self.list_producer()
        row = self.rename_that_stops_before_the_staff_document()
        file = self.vault_file()
        with patch.object(producer_lifecycle, "_machinery_stop"), patch.object(staff, "require_stopped"):
            self.assertEqual(command("retire", row.id),
                             (0, "new: 1 vault lines have the new folder path\ndwight: retired\n", ""))
        self.assertFalse(producer_lifecycle.pending_rename("dwight"))
        self.assertEqual(file.read_text(), "Open ~/documents/new/notes.md\n")

    def test_retirement_prints_the_vault_files_if_no_folder_exists(self) -> None:
        _ = self.list_producer()
        row = self.rename_that_stops_before_the_staff_document()
        file = self.vault_file()
        _ = (self.root / "documents/new").rename(self.root / "documents/elsewhere")
        with patch.object(producer_lifecycle, "_machinery_stop"), patch.object(staff, "require_stopped"):
            self.assertEqual(command("retire", row.id), (0, "dwight: retired\n",
                "anomaly: dwight: the document folder is not certain. The stopped rename was from "
                + f"{self.root / 'documents/dwight'} to {self.root / 'documents/new'}. "
                + f"These vault files still have documents/dwight/: {file}\n"))
        self.assertFalse(producer_lifecycle.pending_rename("dwight"))
        self.assertEqual(file.read_text(), "Open ~/documents/dwight/notes.md\n")

    def test_retirement_changes_no_vault_line_if_the_handoff_makes_the_old_folder_again(self) -> None:
        _ = self.list_producer()
        row = self.producer("dwight")
        file = self.vault_file()
        old, new = self.root / "documents/dwight", self.root / "documents/new"
        with patch.object(staff, "set_doc", side_effect=OSError("fixture stop")):
            self.assertIn("fixture stop", command("rename", "dwight", "new")[2])
        self.assertTrue(new.is_dir())
        self.assertFalse(old.exists())
        handoff = old / "handoff.md"
        with patch.object(restart_support, "send_message", return_value={"kind": "sent"}) as send:
            self.assertEqual(command("retire", "dwight"),
                             (0, f"dwight: run agents retire again after {handoff} exists.\n", ""))
        send.assert_called_once()
        self.assertTrue(producer_lifecycle.pending_rename("dwight"))
        old.mkdir()
        _ = handoff.write_text("No work.")
        with patch.object(producer_lifecycle, "_machinery_stop"), patch.object(staff, "require_stopped"):
            self.assertEqual(command("retire", "dwight"), (0, "dwight: retired\n",
                f"anomaly: dwight: the document folder is not certain. The stopped rename was from {old} to {new}. "
                + f"These vault files still have documents/dwight/: {file}\n"))
        self.assertIsNone(staff.snapshot().by_id(row.id))
        self.assertFalse(producer_lifecycle.pending_rename("dwight"))
        self.assertEqual(file.read_text(), "Open ~/documents/dwight/notes.md\n")

    def test_a_failed_vault_step_keeps_the_producer_until_the_retry(self) -> None:
        _ = self.list_producer()
        dwight = self.producer("dwight")
        file = self.vault_file()
        row = self.rename_that_stops_after_the_staff_row(dwight, "new")
        settings = file.parent / ".git/config"
        valid = settings.read_bytes()

        def assert_retirement_fails(reason: str) -> None:
            code, output, errors = self.retire_with_records(row)
            self.assertEqual((code, output), (2, ""), errors)
            self.assertIn(reason, errors)
            self.assertIn(f"Run agents retire {row.id} again.", errors)
            self.assertEqual(staff.snapshot().by_id(row.id), row)
            with self.assertRaisesRegex(ValueError, "another staff row has this name"):
                producer_lifecycle.require_free_name("dwight", staff.snapshot())
            self.assertTrue(producer_lifecycle.pending_rename("dwight"))
            receipts = pane_record.record_directory()
            self.assertEqual(list(receipts.glob(".producer-retired-*")), [])
            self.assertNotIn("completed_row", producer_creation.read_record(receipts / f".producer-retire-{row.id}"))

        # git grep refuses this value. No other git command reads it.
        _ = settings.write_bytes(valid + b"[grep]\n\tthreads = -1\n")
        assert_retirement_fails(f"{file.parent}: git grep failed: ")
        _ = settings.write_bytes(valid)
        with patch.object(producer_lifecycle, "_rewrite_file", side_effect=PermissionError("fixture write")):
            assert_retirement_fails(f"These vault files still have documents/dwight/: {file}. ")
        with patch.object(producer_lifecycle, "_machinery_stop"), patch.object(staff, "require_stopped"):
            self.assertEqual(command("retire", row.id),
                             (0, "new: 1 vault lines have the new folder path\nnew: retired\n", ""))
        self.assertIsNone(staff.snapshot().by_id(row.id))
        self.assertFalse(producer_lifecycle.pending_rename("dwight"))
        self.assertEqual(file.read_text(), "Open ~/documents/new/notes.md\n")
        self.assertEqual(list(pane_record.record_directory().glob(".producer-retired-*")), [])

    def test_retirement_clears_a_damaged_record_only_from_a_free_name(self) -> None:
        _ = self.list_producer()
        for holder in ("nobody", "unreadable staff row", "new staff row", "open creation"):
            with self.subTest(holder=holder):
                row = self.producer("dwight-" + holder.replace(" ", "-"))
                paths = (producer_creation.record_path(row.name), producer_creation.cast_path(row.name),
                         producer_creation.clone_path(row.name),
                         pane_record.record_directory() / f".producer-rename-{row.name}")
                with patch.object(producer_lifecycle, "_forget_producer_creation", side_effect=OSError("fixture stop")):
                    self.assertIn("fixture stop", self.retire_with_records(row)[2])
                self.assertIsNone(staff.snapshot().by_id(row.id))
                for path in paths:
                    _ = path.write_text("{broken", encoding="utf-8")
                if holder == "new staff row":
                    _ = fixture_member("showrunner", name=row.name)
                elif holder == "open creation":
                    producer_creation.claim(row.name, producer_creation.Marker("other", "1" * 32))
                elif holder == "unreadable staff row":
                    incomplete = replace(staff.authority_snapshot(), completeness=staff.StaffCompleteness.INCOMPLETE)
                    with patch.object(staff, "authority_snapshot", return_value=incomplete):
                        code, output, errors = command("retire", row.id)
                    self.assertEqual((code, output), (2, ""), errors)
                    self.assertIn(f"incomplete staff record. Run agents retire {row.id} again.", errors)
                    self.assertEqual([path.exists() for path in paths], [True] * len(paths))
                    self.assertTrue(any(pane_record.record_directory().glob(".producer-retired-*")))
                code, output, errors = command("retire", row.id)
                kept = holder in ("new staff row", "open creation")
                self.assertEqual((code, output), (0, f"{row.name}: retired\n"), errors)
                self.assertEqual([path.exists() for path in paths], [kept] * len(paths))
                self.assertFalse(any(pane_record.record_directory().glob(".producer-retired-*")))
                self.assertEqual(len(errors.splitlines()), len(paths), errors)
                for path in paths:
                    self.assertIn(f"anomaly: {path}: " + ("kept a damaged record: the name is in use\n" if kept
                                                          else "removed a damaged record: "), errors)

    def test_a_damaged_rename_record_with_an_id_in_its_file_name_blocks_no_command(self) -> None:
        _ = self.list_producer()
        row = self.producer("dwight")
        row = staff.update_current_session(row.current_session, staff.native_id(fixture_runtime_id("next conversation")))
        self.assertNotEqual(row.id, row.current_session)
        paths = [pane_record.record_directory() / f".producer-rename-{key}" for key in (row.id, row.current_session)]
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text("{broken", encoding="utf-8")
        self.assertEqual(self.retire_with_records(row), (0, "dwight: retired\n", ""))
        self.assertEqual([path.read_text(encoding="utf-8") for path in paths], ["{broken", "{broken"])
        _ = (self.root / "documents/dwight").rename(self.root / "documents/retired")
        self.assert_new_producer_renames("dwight", "next", stopped=row, kept=paths)

    def test_retirement_keeps_the_rename_record_of_the_producer_that_had_its_conversation(self) -> None:
        _ = self.list_producer()
        first = self.producer("first")
        shared = staff.native_id(fixture_runtime_id("shared conversation"))
        _ = staff.update_current_session(first.current_session, shared)
        with patch.object(shutdown, "rename_repair_displays", side_effect=OSError("fixture stop")):
            self.assertIn("fixture stop", command("rename", shared, "first-new")[2])
        path = pane_record.record_directory() / f".producer-rename-{shared}"
        saved = path.read_text(encoding="utf-8")
        _ = staff.update_current_session(shared, staff.native_id(fixture_runtime_id("next conversation")))
        folder = self.root / "documents" / "second"
        folder.mkdir()
        second = fixture_member("producer", name="second", runtime_id=shared, doc=staff.LiveDoc("natedev", folder))
        self.assertEqual(second.id, shared)
        self.assertEqual(self.retire_with_records(second), (0, "second: retired\n", ""))
        self.assertIsNotNone(staff.snapshot().by_id(first.id))
        self.assertEqual(path.read_text(encoding="utf-8"), saved)

    def test_retirement_clears_the_saved_fork_of_an_unconfirmed_clone(self) -> None:
        source = self.list_producer()
        for native in ("own", "another"):
            with self.subTest(native=native):
                name = "Copy-" + native
                row = producer_creation.admit_clone(name, fixture_runtime_id(name), staff.ProducerClone(source.id),
                    staff.PresentWorktree("natedev", self.root), staff.SessionHome(self.root / ".claude3"))
                path = producer_creation.clone_path(name)
                saved: dict[str, object] = {"name": name, "native": row.id if native == "own" else fixture_runtime_id("fork")}
                producer_creation.write_record(path, saved)
                with patch.object(producer_lifecycle, "_machinery_stop"), patch.object(staff, "require_stopped"):
                    self.assertEqual(command("retire", name), (0, f"{name}: retired\n", ""))
                self.assertEqual(producer_creation.read_record(path), {} if native == "own" else saved)

    def test_retirement_continues_after_a_damaged_unrelated_pane_record(self) -> None:
        _ = fixture_list_producer()
        row = self.producer("dwight")
        _ = legacy_producer_fixture(row.id, "claude:sonnet:high")
        retain_producer_pane(row)
        damaged = pane_record.record_path("a-damaged")
        _ = damaged.write_text("{broken", encoding="utf-8")
        creation = producer_creation.record_path(row.name)
        producer_creation.write_record(creation, {"staff": row.id})
        with (patch.object(producer_lifecycle, "_machinery_stop"), patch.object(staff, "require_stopped")):
            code, output, errors = command("retire", row.name)

        self.assertEqual((code, output), (0, "dwight: retired\n"), errors)
        self.assertEqual(len(errors.splitlines()), 1)
        self.assertTrue(errors.startswith(f"anomaly: {damaged}: cannot read pane records:"), errors)
        self.assertEqual(damaged.read_text(encoding="utf-8"), "{broken")
        self.assertNotIn("producer-pane", pane_record.read_strict("fixture"))
        self.assertFalse(creation.exists())
        self.assertIsNone(staff.snapshot().by_id(row.id))

    def test_retirement_removes_only_private_test_producer_documents(self) -> None:
        _ = self.list_producer()
        root = self.root / "documents"
        for case in ("private", "no-handoff", "extra", "directory", "link", "outside", "nested", "shared", "worktree",
                     "alias", "pending", "relative", "creation", "cast", "clone", "retry"):
            with self.subTest(case=case):
                name = "i1716-" + case
                parent = self.root if case == "outside" else root / "group" if case == "nested" else root
                folder = parent / ("previous" if case == "pending" else name)
                if case == "alias":
                    folder.symlink_to(self.root / "target", target_is_directory=True)
                    folder.resolve().mkdir()
                else:
                    folder.mkdir(parents=True)
                for file in ("README.md", ".gitignore", "handoff.md"):
                    _ = (folder / file).write_text(file)
                if case == "no-handoff":
                    (folder / "handoff.md").unlink()
                elif case == "extra":
                    _ = (folder / "notes").write_text("keep")
                elif case == "directory":
                    (folder / "notes").mkdir()
                elif case == "link":
                    (folder / "README.md").unlink()
                    (folder / "README.md").symlink_to("handoff.md")
                elif case == "shared":
                    _ = fixture_member("producer", name="other", doc=staff.LiveDoc("natedev", folder / "other"))
                elif case == "worktree":
                    _ = fixture_member("producer", name="neighbour", worktree=staff.PresentWorktree("natedev", folder))
                elif case == "relative":
                    shared = root / "morty" / ".." / name
                    _ = fixture_member("producer", name="reader", doc=staff.LiveDoc("natedev", shared))
                elif case in ("creation", "cast"):
                    journal = producer_creation.record_path(name) if case == "creation" else producer_creation.cast_path(name)
                    producer_creation.write_record(journal, {"staff": "another"})
                elif case == "pending":
                    _ = stop_resume.producer_admission_record(folder.name).write_text("{}")
                before = set(folder.iterdir())
                row = fixture_member("test_producer", name=name, doc=staff.LiveDoc("natedev", folder),
                                     worktree=staff.PresentWorktree("natedev", self.root))
                if case == "clone":
                    _ = producer_creation.admit_clone("copy", fixture_runtime_id("copy"), staff.ProducerClone(row.id),
                        staff.PresentWorktree("natedev", self.root), staff.SessionHome(self.root / ".claude3"))
                receipt = pane_record.record_directory() / f".producer-retire-{row.id}"
                with patch.object(producer_lifecycle, "_machinery_stop"), patch.object(staff, "require_stopped"):
                    if case == "retry":
                        unlink = os.unlink

                        def interrupt(path: str | Path, *, dir_fd: int | None = None) -> None:
                            unlink(path, dir_fd=dir_fd)
                            if dir_fd is not None and path == ".gitignore":
                                raise OSError("interrupted removal")

                        with patch.object(os, "unlink", interrupt):
                            code, output, errors = command("retire", name)
                        self.assertNotEqual(code, 0, output)
                        self.assertIn(f"Run agents retire {row.id} again.", errors)
                        self.assertIn(str(folder), errors)
                        self.assertIn("interrupted removal", errors)
                        self.assertIsNone(staff.snapshot().by_id(row.id))
                        self.assertTrue(receipt.is_file())
                        self.assertFalse((folder / ".gitignore").exists())
                    with patch.object(restart_support, "send_message", return_value={"kind": "sent"}) as send:
                        code, output, errors = command("retire", name)
                    send.assert_not_called()
                self.assertEqual(code, 0, errors)
                self.assertIsNone(staff.snapshot().by_id(row.id))
                self.assertFalse(receipt.exists())
                self.assertFalse(list(receipt.parent.glob(".producer-retired-*")))
                if case in ("private", "no-handoff", "retry"):
                    self.assertFalse(folder.exists())
                else:
                    self.assertEqual(set(folder.iterdir()), before)
                    if case == "alias":
                        self.assertTrue(folder.is_symlink())
                self.assertIn(str(folder), output)

    def test_producer_retirement_cleans_up_after_the_handoff(self) -> None:
        _ = self.list_producer()
        row = self.producer("dwight")
        handoff = self.root / "documents/dwight/handoff.md"
        _ = handoff.write_text("No items.\n", encoding="utf-8")
        _ = (handoff.parent / ".gitignore").write_text("media/")
        from scripts.accounts import moves, role_map

        _ = write_registry(self.registry, {"roles": {"producer.dwight": "claude:opus:high"}})
        with (patch.object(role_map, "is_role_map_host", return_value=True),
              patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(self.registry)})):
            _ = moves.pin_member(row.id, "producers", "claude3", test_member=False)
            self.assert_retirement_cleans_up(row)
            self.assertNotIn("producer.dwight", models_registry.parse_registry(self.registry.read_text())["roles"])
            groups = cast(dict[str, dict[str, object]], json.loads(role_map.groups_file().read_text()))
            self.assertNotIn(row.id, groups[role_map.LIVE_MEMBER_PINS])
        self.assertTrue(handoff.is_file())
        self.assertEqual({path.name for path in handoff.parent.iterdir()}, {"README.md", ".gitignore", "handoff.md"})
