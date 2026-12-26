"""Exercise delegate with local files and a simulated pane."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast, final, override
from unittest import TestCase, mock

from scripts.agents import remote
from scripts.herdr import pane_reader, herdr
from scripts.lib import prompt_ledger, script_prompts
from scripts.message import roster, session_records, sessions
from scripts.production import delegate, session_pane, staff
from scripts.production.test_prompt_record import absorbed_row, queued_row, typed_row


PRODUCER = staff.StaffId("7df7f833-123f-4142-975b-af95ba141552")
TARGET = staff.StaffId("08e037e2-5d86-4a36-800e-dc7158336582")
WORDS = "go check the Mac lane"
PLACE = herdr.HerdrPlace("agents", "w1:p2")
PRODUCER_ROW = staff.StaffRow(PRODUCER, "producer", "bob", staff.STAFF_ROOT, current_session=PRODUCER)
TARGET_ROW = staff.StaffRow(TARGET, "session", "builds", staff.STAFF_ROOT, current_session=TARGET)


@final
class DelegateTests(TestCase):
    home: Path = Path()
    config: Path = Path()
    settings: Path = Path()
    projects: Path = Path()
    ledger: Path = Path()
    use_path: Path = Path()
    entries: list[roster.RosterEntry] = []
    members: tuple[staff.StaffRow, ...] = (PRODUCER_ROW, TARGET_ROW)
    owner: staff.StaffId = TARGET
    status: herdr.AgentStatus = herdr.AgentStatus.IDLE
    interactive: bool = True
    codex: bool = False
    draft: str = ""
    commands: list[tuple[str, ...]] = []
    sent: list[tuple[str, ...]] = []

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.config = self.home / ".claude"
        self.config.mkdir()
        self.settings = self.config / "settings.json"
        _ = self.settings.write_text(json.dumps({"permissions": {"ask": delegate.DELEGATE_ASK_RULES}}))
        self.projects = self.config / "projects" / "fixture"
        self.projects.mkdir(parents=True)
        self.ledger = self.home / "ledger"
        self.ledger.mkdir()
        self.use_path = self.home / ".local/state/delegate/uses.jsonl"
        entry = roster.RosterEntry(
            machine="natedev", kind="claude", role="freestanding", name="builds", status="idle",
            reach=roster.Messageable(f"session:{TARGET}"), cwd=str(self.home), showrunner=roster.NoShowrunner(),
            director=roster.NoDirector(), assignment=roster.NotAWorker(), session=roster.ClaudeSession(TARGET),
        )
        self.entries = [entry]
        _ = self.enterContext(mock.patch.object(staff, "snapshot", new=lambda: staff.StaffSnapshot(self.members)))
        _ = self.enterContext(mock.patch.object(roster, "roster", return_value=roster.Roster(self.entries, [])))
        _ = self.enterContext(mock.patch.object(remote, "local_machine", return_value="natedev"))
        _ = self.enterContext(mock.patch.object(Path, "home", return_value=self.home))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "CLAUDE_CODE_SESSION_ID": PRODUCER, "CLAUDE_CONFIG_DIR": str(self.config), "CODEX_THREAD_ID": "",
            "CONVERSATION_PAUSE_STATE_DIR": str(self.home / "pause"),
        })))
        _ = self.enterContext(mock.patch.object(prompt_ledger, "directory", return_value=self.ledger))
        _ = self.enterContext(mock.patch.object(prompt_ledger, "match_seconds", return_value=10))
        self.prompt(f"Tell builds: {WORDS}.")

        record: session_records.SessionRecord = {
            "sessionId": TARGET, "pid": 123, "name": "builds", "messagingSocketPath": "/fixture.sock",
            "updatedAt": 1, "tmux": "", "formerNames": [],
        }
        registry = session_records.RegistryRead((session_records.RegistryObservation(record, {}),), ())
        _ = self.enterContext(mock.patch.object(sessions, "read_registry", return_value=registry))
        _ = self.enterContext(mock.patch.object(sessions, "live_session", return_value=True))
        _ = self.enterContext(mock.patch.object(pane_reader, "process_placement", return_value=PLACE))
        _ = self.enterContext(mock.patch.object(pane_reader.HerdrReader, "result", return_value={"process_info": {}}))
        _ = self.enterContext(mock.patch.object(
            pane_reader, "foreground_pane_owner", return_value=pane_reader.ProvedClaudeForeground(123, [], str(self.home))))
        process = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(TARGET), "start", {"HOME": str(self.home)})

        def pane_owner(*_: object) -> pane_reader.NativeAgentProcess:
            return replace(process, identity=pane_reader.PaneSessionReport(self.owner))

        def readiness(*_: object) -> herdr.WorkerReadiness:
            return {"interactive_ready": self.interactive, "agent_status": self.status}

        def run(_: herdr.Herdr, *args: str) -> str:
            return self.transport(*args)

        _ = self.enterContext(mock.patch.object(pane_reader, "read_foreground_pane_owner", new=pane_owner))
        _ = self.enterContext(mock.patch.object(herdr.Herdr, "native_pane_process", return_value=process))
        _ = self.enterContext(mock.patch.object(herdr.Herdr, "native_session", return_value=TARGET))
        _ = self.enterContext(mock.patch.object(herdr.Herdr, "command_terminal", return_value="terminal"))
        _ = self.enterContext(mock.patch.object(herdr.Herdr, "readiness", new=readiness))
        _ = self.enterContext(mock.patch.object(pane_reader.HerdrReader, "run", new=run))
        self.commands = []
        self.sent = []

    def prompt(self, text: str, *, typed: bool = True, session: str = PRODUCER) -> None:
        stamp = datetime.now(UTC)
        fields = {"type": "user", "origin": {"kind": "human"}, "turnOrigin": "human", "promptSource": "typed",
                  "timestamp": stamp.isoformat(), "message": {"role": "user", "content": text}}
        with (self.projects / f"{session}.jsonl").open("a") as stream:
            _ = stream.write(json.dumps(fields) + "\n")
        if typed:
            prompt_ledger.append(session, text, stamp, self.ledger)

    def transport(self, *args: str) -> str:
        self.commands.append(args)
        if args[:2] == ("pane", "read"):
            if self.codex:
                return f"Output\n  › {self.draft}\n\n  gpt-6.1-sol medium"
            return f"Output\n────────────────────\n❯ {self.draft}\n────────────────────\n"
        self.assertEqual(args[:3], ("agent", "prompt", PLACE.pane))
        self.sent.append(args)
        self.assertTrue(script_prompts.typed_by_script(PLACE.pane, args[3]))
        if self.codex:
            row = {"timestamp": datetime.now(UTC).isoformat(), "type": "event_msg",
                   "payload": {"type": "user_message", "message": args[3]}}
            transcript = self.home / ".codex/sessions" / f"fixture-{TARGET}.jsonl"
            transcript.parent.mkdir(parents=True)
            _ = transcript.write_text(json.dumps(row) + "\n")
        elif self.status == herdr.AgentStatus.WORKING:
            queued = {"type": "queue-operation", "operation": "enqueue", "content": args[3],
                      "sessionId": TARGET, "timestamp": datetime.now(UTC).isoformat()}
            with (self.projects / f"{TARGET}.jsonl").open("a") as stream:
                _ = stream.write(json.dumps(queued) + "\n")
        else:
            self.prompt(args[3], typed=False, session=TARGET)
        return ""

    def invoke(self, *, to: str = "builds", words: str = WORDS) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            result = delegate.main(["--to", to, "--words", words])
        return result, output.getvalue(), errors.getvalue()

    def use(self) -> dict[str, object]:
        row, = self.use_path.read_text().splitlines()
        return cast(dict[str, object], json.loads(row))

    def assert_refused(self, reason: str, *, to: str = "builds", words: str = WORDS) -> None:
        code, output, error = self.invoke(to=to, words=words)
        self.assertEqual((code, output, self.sent), (1, "", []), error)
        self.assertIn(reason, error)

    def test_a_unit_director_delivers_the_words(self) -> None:
        self.members = (replace(PRODUCER_ROW, kind="unit", name="merges"), TARGET_ROW)
        self.assertEqual(self.invoke(), (0, "delivered to builds\n", ""))
        self.assertEqual(self.use()["producer"], {"name": "merges", "session": PRODUCER, "pane": ""})

    def test_a_session_with_no_staff_row_delivers_the_words(self) -> None:
        self.members = (TARGET_ROW,)
        self.assertEqual(self.invoke(), (0, "delivered to builds\n", ""))
        self.assertEqual(self.use()["producer"], {"name": "", "session": PRODUCER, "pane": ""})

    def test_a_unit_director_still_needs_the_typed_words(self) -> None:
        self.members = (replace(PRODUCER_ROW, kind="unit"), TARGET_ROW)
        self.assert_refused(delegate.UNPROVED_WORDS, words="other words")

    def test_refuses_no_session_and_records_the_use(self) -> None:
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ""}):
            self.assert_refused("requires a Claude session")
        self.assertEqual(self.use()["outcome"], "refused: delegate requires a Claude session")
        self.assertEqual(self.use()["words"], WORDS)

    def test_refuses_codex_caller(self) -> None:
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": str(PRODUCER)}):
            self.assert_refused("Codex callers cannot use delegate")
        self.assertEqual(self.commands, [])

    def test_refuses_words_from_an_older_prompt(self) -> None:
        self.prompt("Tell builds: hold for me.")
        self.assert_refused(delegate.UNPROVED_WORDS)

    def test_refuses_older_ledger_entry_when_newer_typed_turn_has_no_record(self) -> None:
        self.prompt("Tell builds: hold for me.", typed=False)
        self.assert_refused(delegate.UNPROVED_WORDS)
        self.assertEqual(self.commands, [])

    def test_a_newer_queued_ledger_prompt_keeps_the_turn_words(self) -> None:
        path = self.projects / f"{PRODUCER}.jsonl"
        older = datetime.now(UTC) + timedelta(seconds=1)
        newer = older + timedelta(seconds=1)
        queued = f"Tell builds: {WORDS}."
        new_words = "check the Linux lane"
        latest = f"Tell builds: {new_words}."
        with path.open("a") as stream:
            _ = stream.write(json.dumps(queued_row(queued, older, "queued")) + "\n")
        with prompt_ledger.writing(self.ledger) as write:
            write(prompt_ledger.Entry(PRODUCER, latest, newer))
            write(prompt_ledger.Entry(PRODUCER, queued, older, "queued"))
        self.assertEqual(self.invoke(), (0, "delivered to builds\n", ""))

        with path.open("a") as stream:
            _ = stream.write(json.dumps(typed_row(latest, newer)) + "\n")
        self.assertEqual(self.invoke(words=new_words), (0, "delivered to builds\n", ""))
        self.sent = []
        self.assert_refused(delegate.UNPROVED_WORDS)

    def test_prompts_typed_while_delegate_runs_keep_the_turn_words(self) -> None:
        path = self.projects / f"{PRODUCER}.jsonl"
        initial = path.read_text()
        moment = datetime.now(UTC) + timedelta(seconds=1)
        fix = "why don't you fix delegate so it can handle line breaks"
        enqueue = {"type": "queue-operation", "operation": "enqueue", "content": fix,
                   "timestamp": moment.isoformat()}
        unreadable = {**queued_row(fix, moment, "queued"), "attachment": {
            "type": "queued_command", "origin": {"kind": "human"}, "humanTurn": True, "commandMode": "prompt",
        }}
        with prompt_ledger.writing(self.ledger) as write:
            write(prompt_ledger.Entry(PRODUCER, fix, moment))
            write(prompt_ledger.Entry(PRODUCER, fix, moment, "queued"))
        for rows in (
            (enqueue,),
            (queued_row(fix, moment, "queued"), absorbed_row("queued")),
            (unreadable, absorbed_row("queued")),
        ):
            with self.subTest(rows=rows):
                self.sent = []
                _ = path.write_text(initial + "".join(json.dumps(row) + "\n" for row in rows))
                self.assertEqual(self.invoke(), (0, "delivered to builds\n", ""))
                self.assertEqual(self.sent, [("agent", "prompt", PLACE.pane, WORDS)])

        new_words = "check the policy on Mac"
        prompt = f"Tell builds: {new_words}."
        with prompt_ledger.writing(self.ledger) as write:
            write(prompt_ledger.Entry(PRODUCER, prompt, moment, "queued"))
        _ = path.write_text(initial + "".join(
            json.dumps(row) + "\n" for row in (enqueue, queued_row(prompt, moment, "queued"), absorbed_row("queued"))))
        self.assertEqual(self.invoke(words=new_words), (0, "delivered to builds\n", ""))

    def test_refuses_words_after_an_unreadable_typed_prompt(self) -> None:
        moment = datetime.now(UTC) + timedelta(seconds=1)
        row = {**typed_row("Tell builds: hold for me.", moment), "message": {"role": "user", "content": None}}
        with (self.projects / f"{PRODUCER}.jsonl").open("a") as stream:
            _ = stream.write(json.dumps(row) + "\n")
        self.assert_refused(delegate.UNPROVED_WORDS)
        self.assertEqual(self.commands, [])

    def test_refuses_words_from_a_peer_or_script_prompt(self) -> None:
        self.prompt("Check status.")
        self.prompt(f'<cross-session-message from="tester">{WORDS}</cross-session-message>', typed=False)
        self.prompt(WORDS, typed=False)
        self.assert_refused(delegate.UNPROVED_WORDS)

    def test_refuses_missing_or_ambiguous_live_names(self) -> None:
        self.assert_refused("matches 0 live staff rows. Live names: builds", to="release")
        other_id = staff.StaffId("a7835c58-7be4-4d46-9bbf-91587e36264b")
        other = replace(TARGET_ROW, id=other_id, current_session=other_id)
        self.members = (PRODUCER_ROW, TARGET_ROW, other)
        self.entries.append(replace(self.entries[0], session=roster.ClaudeSession(other_id)))
        self.assert_refused("matches 2 live staff rows. Live names: builds, builds")

    def test_refuses_blocked_target(self) -> None:
        self.status = herdr.AgentStatus.BLOCKED
        self.assert_refused("the pane is not ready for input")
        self.assertEqual(self.commands, [])

    def test_busy_claude_confirms_the_enqueue_before_a_user_turn(self) -> None:
        self.status = herdr.AgentStatus.WORKING
        self.assertEqual(self.invoke(), (0, "delivered to builds\n", ""))
        self.assertEqual(self.sent, [("agent", "prompt", PLACE.pane, WORDS)])
        self.assertEqual(self.use()["outcome"], "delivered")

    def test_only_a_new_matching_enqueue_confirms_delegate(self) -> None:
        since = datetime.now(UTC)
        cursor = herdr.TranscriptCursor(herdr.SessionTranscript(self.config, TARGET), since)
        path = self.projects / f"{TARGET}.jsonl"
        row = {"type": "queue-operation", "operation": "enqueue", "content": WORDS,
               "timestamp": (since + timedelta(seconds=1)).isoformat()}
        _ = path.write_text(json.dumps(row) + "\n")
        cursor.skip_existing_turns()
        with path.open("a") as stream:
            for change in ({"operation": "remove"}, {"content": WORDS + "."}, {"sessionId": PRODUCER},
                           {"timestamp": since.isoformat()}, {"isSidechain": True}):
                _ = stream.write(json.dumps({**row, **change}) + "\n")
        self.assertIsInstance(cursor.submitted_prompt(WORDS, exact=True, accept_queue=True), herdr.PromptNotSubmitted)
        with path.open("a") as stream:
            _ = stream.write(json.dumps(row) + "\n")
        self.assertIsInstance(cursor.submitted_prompt(WORDS, exact=True), herdr.PromptNotSubmitted)
        self.assertIsInstance(cursor.submitted_prompt(WORDS, exact=True, accept_queue=True), herdr.PromptSubmitted)

    def test_refuses_a_busy_pane_that_cannot_accept_input(self) -> None:
        self.status = herdr.AgentStatus.WORKING
        self.interactive = False
        self.assert_refused("the pane is not ready for input")

    def test_refuses_unsent_composer_text(self) -> None:
        self.draft = "unfinished user input"
        self.assert_refused("has unsent text")

    def test_refuses_different_pane_owner(self) -> None:
        self.owner = PRODUCER
        self.assert_refused("the foreground Claude owner has a different session")
        self.assertEqual(self.commands, [])

    def test_types_exact_words_and_records_transcript_receipt(self) -> None:
        self.prompt(WORDS, typed=False, session=TARGET)
        self.prompt("This is an old target turn.", typed=False, session=TARGET)
        self.assertEqual(self.invoke(), (0, "delivered to builds\n", ""))
        self.assertEqual(self.sent, [("agent", "prompt", PLACE.pane, WORDS)])
        row = self.use()
        self.assertEqual(row["outcome"], "delivered")
        self.assertEqual(row["producer"], {"name": "bob", "session": PRODUCER, "pane": ""})
        self.assertEqual(row["target"], {"name": "builds", "session": TARGET, "pane": session_pane.where_place(PLACE)})
        self.assertEqual(row["words"], WORDS)

    def codex_target(self) -> None:
        self.entries[0] = replace(self.entries[0], kind="codex", thread=roster.CodexThread(TARGET),
                                  session=roster.NoClaudeSession(), pane=PLACE)
        self.codex = True

    def test_busy_codex_preserves_a_draft(self) -> None:
        self.codex_target()
        self.status = herdr.AgentStatus.WORKING
        self.draft = "unfinished user input"
        self.assert_refused("has unsent text")

    def test_codex_accepts_a_new_enqueue_without_a_user_turn(self) -> None:
        home = self.home / ".codex"
        transcript = home / "sessions" / f"fixture-{TARGET}.jsonl"
        transcript.parent.mkdir(parents=True)
        since = datetime.now(UTC)
        row = {"timestamp": since.isoformat(), "type": "queue-operation", "operation": "enqueue", "content": WORDS}
        _ = transcript.write_text(json.dumps(row) + "\n")
        self.assertFalse(delegate.codex_receipt(home, TARGET, WORDS, since))
        row["timestamp"] = (since + timedelta(seconds=1)).isoformat()
        with transcript.open("a") as stream:
            _ = stream.write(json.dumps(row) + "\n")
        self.assertTrue(delegate.codex_receipt(home, TARGET, WORDS, since))

    def test_busy_codex_confirms_a_new_user_message(self) -> None:
        self.status = herdr.AgentStatus.WORKING
        self.codex_target()
        self.assertEqual(self.invoke(), (0, "delivered to builds\n", ""))
        self.assertEqual(self.sent, [("agent", "prompt", PLACE.pane, WORDS)])
        self.assertEqual(self.use()["outcome"], "delivered")

    def test_confirms_a_codex_target_with_a_new_user_message(self) -> None:
        self.codex_target()
        self.assertEqual(self.invoke(), (0, "delivered to builds\n", ""))
        self.assertEqual(self.sent, [("agent", "prompt", PLACE.pane, WORDS)])
        self.assertEqual(self.use()["outcome"], "delivered")

    def test_matches_words_across_line_breaks_and_space_runs(self) -> None:
        self.assertEqual(self.invoke(words="go check\n    the Mac  lane"), (0, "delivered to builds\n", ""))
        self.prompt("Tell builds: go check\n  the Linux\tlane.")
        self.assertEqual(self.invoke(words="go check the Linux lane"), (0, "delivered to builds\n", ""))
        self.assertEqual(self.sent, [("agent", "prompt", PLACE.pane, WORDS),
                                     ("agent", "prompt", PLACE.pane, "go check the Linux lane")])

    def test_refuses_control_characters_and_empty_words(self) -> None:
        for words in ("go\x07check", " \n "):
            with self.subTest(words=words):
                self.assert_refused(delegate.BAD_WORDS, words=words)
        self.assertEqual(self.commands, [])

    def test_records_an_invalid_call_without_typing(self) -> None:
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(delegate.main(["--to", "builds"]), 1)
        self.assertIn("--words", errors.getvalue())
        self.assertEqual(self.commands, [])
        self.assertTrue(str(self.use()["outcome"]).startswith("refused: "))

    def test_refuses_missing_or_invalid_ask_rule(self) -> None:
        for settings in (None, "{", "{}",
                         json.dumps({"permissions": {"ask": delegate.DELEGATE_ASK_RULES[:-1]}}),
                         '{"permissions":{"ask":["Bash(*scripts/production/delegate.py*)"]}}', '{"permissions":{"ask":"Bash(*scripts/production/delegate.py*)"}}',
                         '{"permissions":{"ask":["Bash(*)"]}}'):
            with self.subTest(settings=settings):
                if settings is None:
                    self.settings.unlink()
                else:
                    _ = self.settings.write_text(settings)
                self.assert_refused(delegate.MISSING_RULE)
        self.assertEqual(self.commands, [])

    def test_refuses_target_on_other_machine(self) -> None:
        self.entries[0] = replace(self.entries[0], machine="mac")
        self.assert_refused("builds runs on mac; delegate types only on this machine")
        self.assertEqual(self.commands, [])
