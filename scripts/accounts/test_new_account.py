from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import cast, override
from unittest.mock import patch


from scripts.accounts import account_colors
from scripts.accounts.home_test_support import clear_notes_directory_cache, scratch_account_home, scratch_accounts_config
from scripts.accounts import accounts, new_account
from scripts.lib import conf_reads, main_publish
from scripts.whoami import agent_accounts
from scripts.whoami import note_file


def fixture_color_expectations(text: str) -> tuple[str, str, bytes]:
    account_colors: set[str] = set()
    role_colors: set[str] = set()
    account_lines: list[str] = []
    for line in text.splitlines(keepends=True):
        key, separator, value = line.split("#", 1)[0].strip().partition("=")
        key = key.strip()
        if separator and key.startswith(("account.", "role.")):
            if key.startswith("account."):
                account_colors.add(value.strip())
                account_lines.append(line)
            else:
                role_colors.add(value.strip())
    available = [color for color in new_account.STATUSLINE_PALETTE
                 if color not in new_account.STATUSLINE_EXCLUDED_COLORS and color not in account_colors]
    # Once distinct colors run out, new accounts may share the existing role colors.
    free = [color for color in available if color not in role_colors]
    free.extend(color for color in available if color in role_colors)
    return free[0], free[1], account_lines[-1].encode("utf-8")


# The tests own this config, so a new account in the shipped config/statusline.conf never changes them.
FIXTURE_STATUSLINE = b"""# role.<role-with-hyphens> and account.<label> set field colors.
role.showrunner=purple
role.unit-director=yellow
role.astra-designer=mauve
role.astra-reviewer=bright-green

account.claude1=brown
account.claude2=magenta
account.claude3=blue
account.claude4=orange
account.codex1=pink
account.codex2=teal

counts.questions=bright-red
level.ok=bright-green
tokens.warn=80
"""
FIRST_FREE_COLOR, SECOND_FREE_COLOR, LAST_FIXTURE_ACCOUNT_LINE = fixture_color_expectations(
    FIXTURE_STATUSLINE.decode("utf-8"))




SHELL_MODULE = ('      claude1 = "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py exec claude1";\n'
                + '      codex1 = "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py exec codex1";\n'
                + '      codex = "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py exec workers";\n'
                + '    };\n')


class FakeMac:
    """The Mac as the wizard reads it: logins, files after the last pull, and the command."""

    def __init__(self) -> None:
        self.login: str | None = None
        self.others: dict[str, str] = {"claude1": "one@example.invalid"}
        self.files: new_account.FilesReport = new_account.FilesReport(
            missing_settings=[["permissions.allow", "fixture"]], color=False, note=False, command=False)
        self.kinds: list[new_account.Kind] = []

    def report(self, kind: new_account.Kind, account: new_account.NewAccount) -> new_account.Report:
        self.kinds.append(kind)
        if kind == "folder":
            return new_account.FoldersReport(problems=[f"{account.folder} is missing"])
        if kind == "folders":
            return new_account.FoldersReport(problems=[])
        if kind == "login":
            return new_account.LoginReport(login=self.login, others=dict(self.others))
        return new_account.FilesReport(**self.files)


class NewAccountTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.home: Path = Path()
        self.notes: Path = Path()
        self.nixos: Path = Path()
        self.colors: Path = Path()
        self.mac: FakeMac = FakeMac()
        self.here_command: bool = False
        self.answers: list[tuple[str, Callable[[], None] | None]] = []
        self.said: list[str] = []
        self.ran: list[list[str]] = []
        self.published: list[str] = []
        self.nixos_commits: list[tuple[str, list[Path]]] = []
        self.new_login: str = "four@example.invalid"

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = root / "home"
        self.notes = root / "notes"
        self.nixos = root / "nixos"
        (self.home / ".claude").mkdir(parents=True)
        self.notes.mkdir()
        for module in new_account.SHELL_MODULES:
            (self.nixos / module).parent.mkdir(parents=True)
            _ = (self.nixos / module).write_text(SHELL_MODULE, encoding="utf-8")
        environment: object = cast(object, self.enterContext(scratch_account_home(self.home, {
            "AGENT_NOTES_DIR": str(self.notes), "PATH": os.defpath,
        }, clear=True)))
        del environment
        _ = (self.home / ".claude.json").write_text("{}", encoding="utf-8")
        _ = self.enterContext(patch.object(new_account, "nixos_repository", return_value=self.nixos))
        _ = self.enterContext(patch.object(new_account, "alias_live", side_effect=self.command_live))
        _ = self.enterContext(patch.object(sys, "platform", "linux"))
        _ = self.enterContext(patch.object(agent_accounts, "prepare_codex_home",
                                           return_value=agent_accounts.CodexHomePrepared()))
        _ = self.enterContext(patch.object(subprocess, "run", side_effect=AssertionError("no real process")))
        _ = self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError("no real process")))
        self.write_settings([])
        self.colors = self.home / ".claude/config/statusline.conf"
        self.colors.parent.mkdir(parents=True, exist_ok=True)
        _ = self.colors.write_bytes(FIXTURE_STATUSLINE)
        self.mac = FakeMac()

    def command_live(self, name: str) -> bool:
        del name
        return self.here_command

    def write_settings(self, folders: list[str]) -> None:
        settings = {
            "permissions": {"allow": [rule for folder in folders for rule in (
                f"Read({folder}/projects/**/tool-results/**)", f"Edit({folder}/**)")]},
            "sandbox": {"filesystem": {"allowWrite": folders}},
        }
        _ = (self.home / ".claude" / "settings.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

    def log_in(self, name: str, login: str) -> None:
        (self.home / f".{name}").mkdir(exist_ok=True)
        config = self.home / f".{name}" / ".claude.json"
        _ = config.write_text(json.dumps({"oauthAccount": {"emailAddress": login}}), encoding="utf-8")

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = new_account.main(list(argv))
        return code, stdout.getvalue(), stderr.getvalue()

    def ask(self, prompt: str) -> str:
        if not self.answers:
            raise AssertionError(f"unexpected question: {prompt}")
        answer, effect = self.answers.pop(0)
        self.said.append(prompt + answer)
        if effect is not None:
            effect()
        return answer

    def run_command(self, command: list[str]) -> int:
        self.ran.append(command)
        if command[-2:] == ["auth", "login"]:
            self.log_in(command[-4].removeprefix("CLAUDE_CONFIG_DIR=").rsplit("/", 1)[-1][1:], self.new_login)
        elif command == ["rebuild"]:
            self.here_command = True
        elif command == ["zsh", "-ic", "macrebuild"]:
            self.mac.files["command"] = True
        return 0

    def publish(self, message: str, write: Callable[[], list[Path]]) -> str:
        self.published.append(message)
        _ = write()
        here = new_account.local_report("files", new_account.parse_account("claude", message.split("(")[1].split(")")[0]))
        self.mac.files.update(missing_settings=cast(new_account.FilesReport, here)["missing_settings"],
                              color=cast(new_account.FilesReport, here)["color"])
        return "committed and pushed"

    def commit_nixos(self, message: str, repository: Path, paths: list[Path]) -> str:
        self.assertTrue(repository.is_dir())
        self.nixos_commits.append((message, paths))
        return "committed and pushed"

    def wizard(self, label: str, login: str | None = None, *, dry_run: bool = False) -> tuple[int, str]:
        tool = "codex" if label.startswith("codex") else "claude"
        effects = new_account.Effects(ask=self.ask, say=self.said.append, run=self.run_command,
                                      here=new_account.local_report, mac=self.mac.report,
                                      publish=self.publish, commit_nixos=self.commit_nixos)
        code = new_account.run_wizard(new_account.Wizard(new_account.parse_account(tool, label), login, effects, dry_run=dry_run))
        return code, "\n".join(self.said)

    def mac_logs_in(self) -> None:
        self.mac.login = self.new_login
        self.mac.files["note"] = True

    def full_claude_answers(self) -> None:
        self.answers = [("", None), ("", None), ("", self.mac_logs_in), ("y", None), ("y", None), ("", None), ("", None)]

    def test_parser_accepts_both_spellings_and_derives_the_note_filename(self) -> None:
        for name in ("claude4", "claude 4"):
            with self.subTest(name=name):
                parsed = new_account.parse_account("claude", name)
                self.assertEqual(parsed.label, "claude4")
                self.assertEqual(new_account.note_path(parsed), self.notes / "claude4.md")

    def test_note_step_waits_for_a_login_then_writes_the_supplied_identity(self) -> None:
        account = new_account.parse_account("claude", "claude4")

        pending = new_account.note_step(account, new_account.NoHomeLogin())

        self.assertFalse(pending.done)
        self.assertIn("claude4 needs its login", pending.text)
        self.assertEqual(list(self.notes.iterdir()), [])

        written = new_account.note_step(account, new_account.HomeLogin("four@example.invalid"))

        self.assertTrue(written.done, written.text)
        note = note_file.read_note(self.notes / "claude4.md")
        self.assertIsInstance(note, note_file.Note)
        assert isinstance(note, note_file.Note)
        self.assertEqual(note.get("login"), "four@example.invalid")

    def test_wizard_writes_the_numbered_note_when_only_a_spaced_file_exists(self) -> None:
        account = new_account.parse_account("claude", "claude 4")
        spaced = self.notes / "claude 4.md"
        old_text = "---\nlogin: old@example.invalid\n---\n"
        _ = spaced.write_text(old_text, encoding="utf-8")
        self.assertIsNone(new_account.note_login(account))

        step = new_account.note_step(account, new_account.HomeLogin("four@example.invalid"))

        self.assertTrue(step.done, step.text)
        self.assertEqual(new_account.note_login(account), "four@example.invalid")
        self.assertEqual(spaced.read_text(encoding="utf-8"), old_text)

    def test_a_login_another_note_holds_is_refused(self) -> None:
        _ = (self.notes / "claude1.md").write_text("---\nlogin: same@example.invalid\n---\n", encoding="utf-8")
        step = new_account.note_step(new_account.parse_account("claude", "claude4"),
                                     new_account.HomeLogin("SAME@example.invalid"))
        self.assertEqual(step, new_account.Step(False, "claude1.md already holds that login; one login, one account"))
        self.assertFalse((self.notes / "claude4.md").exists())

    def test_cli_refuses_another_type_no_number_or_no_terminal(self) -> None:
        for argv in (("claude", "codex3"), ("gemini1",), ("claude0",)):
            code, stdout, stderr = self.run_cli(*argv)
            self.assertEqual((code, stdout), (2, ""), argv)
            self.assertIn("new_account:", stderr)
        with patch.object(sys, "stdin", io.StringIO()):
            code, stdout, stderr = self.run_cli("claude4")
        self.assertEqual((code, stdout), (2, ""))
        self.assertIn("run it in a terminal on natedev", stderr)
        self.assertEqual(sorted(path.name for path in self.home.iterdir()), [".claude", ".claude.json"])

    def test_local_reports_print_one_machine_state_as_json(self) -> None:
        self.log_in("claude1", "one@example.invalid")
        code, stdout, _ = self.run_cli("local", "folders", "claude4")
        self.assertEqual((code, json.loads(stdout)), (0, {"problems": []}))
        self.log_in("claude4", "four@example.invalid")

        _, stdout, _ = self.run_cli("local", "login", "claude4")
        self.assertEqual(json.loads(stdout), {"login": "four@example.invalid", "others": {"claude1": "one@example.invalid"}})
        _, stdout, _ = self.run_cli("local", "files", "claude4")
        self.assertEqual(json.loads(stdout), {
            "missing_settings": [[where, entry] for where, entry in new_account.settings_entries(
                new_account.parse_account("claude", "claude4"))],
            "color": True, "note": False, "command": False})

    def test_claude_wizard_runs_ten_steps_on_both_machines(self) -> None:
        self.log_in("claude1", "one@example.invalid")
        self.full_claude_answers()

        code, out = self.wizard("claude4")

        self.assertEqual(code, 0, out)
        self.assertEqual([line[2:15].split()[1] for line in out.splitlines() if line.startswith("  ✓")],
                         [str(number) for number in range(1, 11)])
        self.assertIn("✓   3  Log in        natedev ~/.claude4 logged in as four@example.invalid (a new login)", out)
        self.assertIn('env -u CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CONFIG_DIR="$HOME/.claude4" claude auth login', out)
        self.assertIn("Mac ~/.claude4 logged in as four@example.invalid; no other login changed", out)
        self.assertIn("+ sandbox.filesystem.allowWrite   ~/.claude4", out)
        self.assertTrue(out.endswith("claude4 is ready. Hana console, Accounts shows its row."))
        # The fixture already colors claude4, so the Config step only checks.
        self.assertEqual(self.published, ["new-account(claude4): settings.json lines"])
        self.assertEqual(new_account.missing_settings(new_account.parse_account("claude", "claude4")), [])
        self.assertIn("✓   8  Config        footer color orange; committed and pushed", out)
        self.assertIn("login: four@example.invalid\n", (self.notes / "claude4.md").read_text(encoding="utf-8"))
        self.assertEqual(self.ran[1:], [["rebuild"], ["zsh", "-ic", "macrebuild"]])
        self.assertEqual([message for message, _ in self.nixos_commits], ["feat(shell): add the claude4 account command"])
        for module in new_account.SHELL_MODULES:
            text = (self.nixos / module).read_text(encoding="utf-8")
            self.assertIn('      claude1 = "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py exec claude1";\n'
                          + '      claude4 = "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py exec claude4";\n', text)
            self.assertIn('exec workers";\n      "new-account" = "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/new_account.py";\n', text)
        self.assertNotIn("one@example.invalid", out)

    def test_dry_run_reads_both_machines_and_asks_logs_in_and_writes_nothing(self) -> None:
        self.log_in("claude1", "one@example.invalid")

        code, out = self.wizard("claude4", dry_run=True)

        self.assertEqual(code, 0, out)
        self.assertIn("·   1  Folders       would make ~/.claude4 on natedev and the Mac", out)
        self.assertIn("·   3  Log in        would run `env -u CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CONFIG_DIR=", out)
        self.assertIn("·   7  Settings      would ask y/N for", out)
        self.assertIn("+ sandbox.filesystem.allowWrite   ~/.claude4", out)
        self.assertIn('claude4 = "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py exec claude4";', out)
        self.assertTrue(out.endswith("Dry run: no question, no login and no write. Run new-account claude4 to add it."))
        self.assertEqual((self.ran, self.published, self.nixos_commits), ([], [], []))
        self.assertFalse((self.home / ".claude4").exists())
        self.assertNotIn("folders", self.mac.kinds)

    def test_rerun_continues_at_the_first_open_step_without_repeating_done_steps(self) -> None:
        self.answers = [("", None), ("", None), ("", self.mac_logs_in), ("n", None)]
        code, out = self.wizard("claude4")
        self.assertEqual(code, 1)
        self.assertIn("Step 7 of 10. Run new-account claude4 again to continue here.", out)
        self.said.clear()
        self.answers = [("y", None), ("y", None), ("", None), ("", None)]

        code, out = self.wizard("claude4")

        self.assertEqual(code, 0, out)
        self.assertEqual(len([command for command in self.ran if command[-2:] == ["auth", "login"]]), 1)
        self.assertNotIn("Press Enter", out)

    def test_no_to_settings_leaves_the_file_and_stops_at_step_seven(self) -> None:
        self.answers = [("", None), ("", None), ("", self.mac_logs_in), ("n", None)]
        before = (self.home / ".claude/settings.json").read_bytes()

        code, out = self.wizard("claude4")

        self.assertEqual(code, 1)
        self.assertIn("settings.json is unchanged.", out)
        self.assertIn("Step 7 of 10.", out)
        self.assertIn("Each change to settings.json or nixos asks first.", out)
        self.assertEqual(self.published, [])
        self.assertEqual((self.home / ".claude/settings.json").read_bytes(), before)

    def test_no_to_nixos_leaves_the_modules_and_starts_no_rebuild(self) -> None:
        self.answers = [("", None), ("", None), ("", self.mac_logs_in), ("y", None), ("n", None)]

        code, out = self.wizard("claude4")

        self.assertEqual(code, 1)
        self.assertIn("nixos is unchanged.", out)
        self.assertEqual(self.nixos_commits, [])
        self.assertNotIn(["rebuild"], self.ran)
        self.assertEqual((self.nixos / new_account.SHELL_MODULES[0]).read_text(encoding="utf-8"), SHELL_MODULE)

    def test_a_login_another_home_holds_stops_with_the_logout_command(self) -> None:
        self.log_in("claude1", self.new_login)
        self.answers = [("", None)]

        code, out = self.wizard("claude4")

        self.assertEqual(code, 1)
        self.assertIn("~/.claude4 holds the claude1 login. Run `env CLAUDE_CONFIG_DIR=~/.claude4 claude auth logout`", out)
        self.assertIn("Step 3 of 10.", out)
        self.assertFalse((self.notes / "claude4.md").exists())

    def test_a_changed_login_in_another_home_stops_the_run(self) -> None:
        self.log_in("claude1", "one@example.invalid")

        def mac_login_moves_claude1() -> None:
            self.mac_logs_in()
            self.mac.others["claude1"] = "x@example.invalid"
        self.answers = [("", None), ("", None), ("", mac_login_moves_claude1)]

        code, out = self.wizard("claude4")

        self.assertEqual(code, 1)
        self.assertIn("the Mac claude1 login changed during this login; log in to it again", out)
        self.assertIn("Step 6 of 10.", out)

    def test_codex_wizard_runs_six_steps_from_its_login(self) -> None:
        logins: dict[str, str] = {}

        def codex_login(tool: str, home: Path) -> str | None:
            return logins.get(home.name) if tool == "codex" else None

        def codex_run(command: list[str]) -> int:
            self.ran.append(command)
            if command[-1] == "login":
                logins[".codex3"] = "three@example.invalid"
            elif command == ["rebuild"]:
                self.here_command = True
            elif command == ["zsh", "-ic", "macrebuild"]:
                self.mac.files["command"] = True
            return 0
        self.mac.others = {}
        self.answers = [("", None), ("", None), ("", lambda: setattr(self.mac, "login", "three@example.invalid")),
                        ("y", None), ("", None), ("", None)]
        self.mac.files["note"] = True
        with (patch.object(new_account, "_home_login", side_effect=codex_login),
              patch.object(accounts, "setup", return_value=[]), patch.object(accounts, "check", return_value=[]),
              patch.object(self, "run_command", side_effect=codex_run)):
            code, out = self.wizard("codex3", "three@example.invalid")

        self.assertEqual(code, 0, out)
        self.assertEqual(len([line for line in out.splitlines() if line.startswith("  ✓")]), 6)
        self.assertIn(["env", f"CODEX_HOME={self.home / '.codex3'}", "codex", "login"], self.ran)
        self.assertIn("a spare until accounts.py swap workers codex3", out)
        self.assertEqual(self.published, [])
        self.assertNotIn("settings.json needs", out)

    def test_codex_without_a_login_stops_at_its_note(self) -> None:
        code, out = self.wizard("codex3")
        self.assertEqual(code, 1)
        self.assertIn("name its login: new-account codex3 <login>", out)
        self.assertFalse((self.home / ".codex3").exists())

    def test_add_aliases_follows_each_kind_and_refuses_without_one(self) -> None:
        account = new_account.parse_account("codex", "codex3")
        added = new_account.add_aliases(SHELL_MODULE, account)
        assert added is not None
        self.assertIn('exec codex1";\n      codex3 = "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py exec codex3";\n', added)
        self.assertEqual(new_account.add_aliases(added, account), added)
        self.assertIsNone(new_account.add_aliases("    };\n", account))

    def test_write_settings_adds_only_the_missing_entries_in_two_space_json(self) -> None:
        self.write_settings(["~/.claude[0-9]*"])
        account = new_account.parse_account("claude", "claude4")

        _ = new_account.write_settings(account)

        text = (self.home / ".claude/settings.json").read_text(encoding="utf-8")
        saved = cast(dict[str, dict[str, object]], json.loads(text))
        self.assertEqual(text, json.dumps(saved, indent=2) + "\n")
        self.assertEqual(saved["permissions"]["allow"], ["Read(~/.claude[0-9]*/projects/**/tool-results/**)",
                                                         "Edit(~/.claude[0-9]*/**)"])
        self.assertEqual(saved["sandbox"]["filesystem"], {"allowWrite": ["~/.claude[0-9]*", "~/.claude4"]})

    def test_publish_main_readies_main_commits_the_written_files_pushes_and_pulls_the_mac(self) -> None:
        calls: list[str] = []
        written = self.home / ".claude/config/statusline.conf"

        def git(checkout: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
            del checkout
            calls.append(" ".join(arguments[:2]))
            return subprocess.CompletedProcess(list(arguments), 1 if arguments[0] == "diff" else 0, "", "")
        def step(name: str) -> Callable[[Path], tuple[bool, str]]:
            def record(checkout: Path) -> tuple[bool, str]:
                del checkout
                calls.append(name)
                return True, "pushed"
            return record
        with (patch.object(main_publish, "ready", side_effect=step("ready")),
              patch.object(main_publish, "git", side_effect=git),
              patch.object(main_publish, "push", side_effect=step("push")),
              patch.object(main_publish, "pull_mac", return_value=main_publish.MacPullFailed("asleep")),
              patch.object(main_publish, "queue_pull_only") as queued):
            result = new_account.publish_main("new-account(claude4): x", lambda: (calls.append("write"), [written])[1])

        self.assertEqual(calls, ["ready", "write", "diff --quiet", "commit -q", "push"])
        queued.assert_called_once_with("new-account", "asleep")
        self.assertEqual(result, "committed and pushed; the Mac pull waits (asleep)")
        self.assertTrue(new_account.COMMAND + "(" in main_publish.PUBLICATION_PREFIXES)

    def test_next_claude_account_gets_the_second_free_color_after_the_first_is_taken(self) -> None:
        before = self.colors.read_bytes()
        reads = self.home / "config-reads"
        _ = reads.write_text("")
        with conf_reads.record_reads(reads):
            first = new_account.statusline_color_step(new_account.parse_account("claude", "claude5"))
            second = new_account.statusline_color_step(new_account.parse_account("claude", "claude6"))
        self.assertEqual(reads.read_text().splitlines(), [self.colors.stem] * 2)

        self.assertTrue(first.done, first.text)
        self.assertTrue(second.done, second.text)
        self.assertEqual(first.text, f"status line color {FIRST_FREE_COLOR} for claude5")
        self.assertEqual(second.text, f"status line color {SECOND_FREE_COLOR} for claude6")
        self.assertEqual(self.colors.read_bytes(), before.replace(
            LAST_FIXTURE_ACCOUNT_LINE,
            LAST_FIXTURE_ACCOUNT_LINE + (f"account.claude5={FIRST_FREE_COLOR}\n"
                + f"account.claude6={SECOND_FREE_COLOR}\n").encode("utf-8"), 1))

    def test_adding_an_account_color_preserves_restrictive_config_permissions_under_a_looser_umask(self) -> None:
        before = self.colors.read_bytes()
        for mode in (0o640, 0o600):
            with self.subTest(mode=oct(mode)):
                _ = self.colors.write_bytes(before)
                self.colors.chmod(mode)
                previous_umask = os.umask(0o022)
                try:
                    step = new_account.statusline_color_step(new_account.parse_account("claude", "claude5"))
                finally:
                    _ = os.umask(previous_umask)

                self.assertTrue(step.done, step.text)
                self.assertIn(f"account.claude5={FIRST_FREE_COLOR}\n", self.colors.read_text(encoding="utf-8"))
                self.assertEqual(stat.S_IMODE(self.colors.stat().st_mode), mode)

    def test_existing_account_color_is_reported_without_rewriting_the_file(self) -> None:
        account = new_account.parse_account("claude", "claude5")
        first = new_account.statusline_color_step(account)
        before = self.colors.read_bytes()
        before_stat = self.colors.stat()

        with patch.object(os, "replace", wraps=os.replace) as replace:
            repeated = new_account.statusline_color_step(account)

        self.assertTrue(repeated.done, repeated.text)
        self.assertEqual(repeated.text, f"status line color {FIRST_FREE_COLOR} for claude5")
        self.assertEqual(repeated, first)
        self.assertEqual(self.colors.read_bytes(), before)
        self.assertEqual((self.colors.stat().st_ino, self.colors.stat().st_mtime_ns),
                         (before_stat.st_ino, before_stat.st_mtime_ns))
        replace.assert_not_called()

    def test_existing_hex_color_is_reported_as_written_without_rewriting_the_file(self) -> None:
        account = new_account.parse_account("claude", "claude5")
        for value in ("#a0522d", "#A0522D"):
            with self.subTest(value=value):
                before = f"# account.claude5=blue\naccount.claude5={value}\t# keep this comment\n".encode()
                _ = self.colors.write_bytes(before)
                before_stat = self.colors.stat()
                step = new_account.statusline_color_step(account)
                self.assertEqual(step, new_account.Step(True, f"status line color {value} for claude5"))
                self.assertEqual(self.colors.read_bytes(), before)
                self.assertEqual((self.colors.stat().st_ino, self.colors.stat().st_mtime_ns),
                                 (before_stat.st_ino, before_stat.st_mtime_ns))

    def test_new_account_avoids_hex_colors_that_match_palette_names(self) -> None:
        palette = [name for name in new_account.STATUSLINE_PALETTE
                   if name not in new_account.STATUSLINE_EXCLUDED_COLORS]
        for prefix in ("account", "role"):
            for index, name in enumerate(palette):
                with self.subTest(prefix=prefix, name=name):
                    occupied = [account_colors.account_color(color) for color in palette[:index + 1]]
                    self.assertTrue(all(isinstance(color, account_colors.AccountColor) for color in occupied))
                    text = "".join(f"{prefix}.fixture{number}={color.css.upper()} # occupied\n"
                                   for number, color in enumerate(occupied) if isinstance(color, account_colors.AccountColor))
                    _ = self.colors.write_text(text)
                    step = new_account.statusline_color_step(new_account.parse_account("claude", "claude5"))
                    expected = (palette[index + 1] if index + 1 < len(palette)
                                else palette[0] if prefix == "role" else "")
                    self.assertTrue(step.done, step.text)
                    if expected:
                        self.assertEqual(step.text, f"status line color {expected} for claude5")
                        self.assertEqual(self.colors.read_text(), text + f"account.claude5={expected}\n")
                    else:
                        self.assertIn("claude5 stays uncolored", step.text)
                        self.assertEqual(self.colors.read_text(), text)

    def test_exhausted_distinct_colors_fall_back_to_role_colors_then_leave_the_account_uncolored(self) -> None:
        _ = self.colors.write_text(
            "# Only the role color purple and three unused colors remain for accounts.\n"
            + "role.showrunner=purple\nrole.unit-director=yellow\n"
            + "account.claude1=blue\naccount.claude2=magenta\naccount.claude3=cyan\n"
            + "account.claude4=orange\naccount.claude10=pink\naccount.claude11=teal\naccount.claude12=brown\n"
            + "account.claude13=mauve\n",
            encoding="utf-8")
        for label, color in (("claude5", "bright-blue"), ("claude6", "bright-magenta"),
                             ("claude7", "bright-cyan"), ("claude8", "purple")):
            with self.subTest(label=label):
                step = new_account.statusline_color_step(new_account.parse_account("claude", label))
                self.assertTrue(step.done, step.text)
                self.assertEqual(step.text, f"status line color {color} for {label}")
                self.assertIn(f"account.{label}={color}\n", self.colors.read_text(encoding="utf-8"))
        before = self.colors.read_bytes()

        step = new_account.statusline_color_step(new_account.parse_account("claude", "claude9"))

        self.assertTrue(step.done, step.text)
        self.assertIn("claude9 stays uncolored", step.text)
        self.assertEqual(self.colors.read_bytes(), before)

    def test_missing_status_line_config_is_done_without_creating_a_file(self) -> None:
        self.colors.unlink()

        step = new_account.statusline_color_step(new_account.parse_account("claude", "claude5"))

        self.assertTrue(step.done, step.text)
        self.assertIn("claude5 stays uncolored", step.text)
        self.assertFalse(self.colors.exists())



class ShellModuleTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        _ = self.enterContext(scratch_accounts_config())

    def test_notes_root_uses_config_and_expands_the_scratch_home(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = Path(os.environ["CONF_DIR"]) / "accounts.conf"
            original = config.read_text()
            with patch.dict(os.environ, {"HOME": str(home)}):
                _ = os.environ.pop("AGENT_NOTES_DIR", None)
                self.assertEqual(new_account.notes_directory(), home / "rust/hanadocs/agents")
                _ = config.write_text(original.replace("notes_directory=~/rust/hanadocs/agents",
                    "notes_directory=~/custom-notes"))
                clear_notes_directory_cache()
                self.assertEqual(new_account.notes_directory(), home / "custom-notes")
                self.assertEqual(note_file.notes_dir(), home / "custom-notes")
                account = new_account.parse_account("claude", "claude4")
                self.assertTrue(new_account.note_step(account, new_account.HomeLogin("fixture")).done)
                self.assertEqual(note_file.note_path(account.label), new_account.note_path(account))
                self.assertEqual([note.label for note in note_file.read_notes()], [account.label])
                os.environ["AGENT_NOTES_DIR"] = str(home / "override-notes")
                self.assertEqual(new_account.notes_directory(), home / "override-notes")

    def test_nixos_repository_needs_both_modules_and_prefers_etc_then_home(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            system_repository, home = root / "system-repository", root / "home"
            config = Path(os.environ["CONF_DIR"]) / "accounts.conf"
            _ = config.write_text(config.read_text().replace(
                "nixos_repository_root=/etc/nixos", f"nixos_repository_root={system_repository}"))
            with patch.dict(os.environ, {"HOME": str(home)}):
                self.assertIsNone(new_account.nixos_repository())
                for repository in (home / "nixos", system_repository):
                    for module in new_account.SHELL_MODULES:
                        (repository / module).parent.mkdir(parents=True)
                        _ = (repository / module).write_text("# fixture\n")
                self.assertEqual(new_account.nixos_repository(), system_repository)
                (system_repository / new_account.SHELL_MODULES[1]).unlink()
                self.assertEqual(new_account.nixos_repository(), home / "nixos")



class NixosCommitTests(unittest.TestCase):
    """commit_nixos against a scratch repository and a scratch bare origin."""

    def git(self, repository: Path, *args: str) -> str:
        done = subprocess.run(["git", "-C", str(repository), *args], capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def repository(self, root: Path) -> tuple[Path, Path]:
        repository, origin, hooks = root / "nixos", root / "origin.git", root / "hooks"
        hooks.mkdir()
        _ = subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        _ = subprocess.run(["git", "init", "-q", "-b", "main", str(repository)], check=True)
        for key, value in (("user.name", "fixture"), ("user.email", "fixture@example.invalid"),
                           ("commit.gpgsign", "false"), ("core.hooksPath", str(hooks))):
            _ = self.git(repository, "config", key, value)
        module = repository / new_account.SHELL_MODULES[0]
        module.parent.mkdir(parents=True)
        _ = module.write_text("# fixture\n", encoding="utf-8")
        _ = self.git(repository, "add", ".")
        _ = self.git(repository, "commit", "-q", "-m", "fixture")
        _ = self.git(repository, "remote", "add", "origin", str(origin))
        _ = self.git(repository, "push", "-q", "origin", "main")
        return repository, module

    def test_a_failed_push_stops_and_the_rerun_pushes_the_kept_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repository, module = self.repository(root)
            _ = self.git(repository, "remote", "set-url", "origin", str(root / "missing.git"))
            _ = module.write_text("# fixture\nalias\n", encoding="utf-8")
            message = f"{new_account.NIXOS_SUBJECT}claude8 account command"
            with self.assertRaises(new_account.WizardStop) as stop:
                _ = new_account.commit_nixos(message, repository, [module])
            self.assertIn("nixos push:", str(stop.exception))
            self.assertIn("github-warmup", str(stop.exception))
            _ = self.git(repository, "remote", "set-url", "origin", str(root / "origin.git"))
            self.assertEqual(new_account.commit_nixos(message, repository, []), "committed and pushed")
            self.assertEqual(self.git(repository, "rev-parse", "HEAD"), self.git(root / "origin.git", "rev-parse", "main"))
            self.assertEqual(new_account.commit_nixos(message, repository, []), "origin has it")

    def test_another_unpushed_commit_stops_before_any_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repository, module = self.repository(Path(temporary))
            _ = self.git(repository, "commit", "-q", "--allow-empty", "-m", "other work")
            _ = module.write_text("# fixture\nalias\n", encoding="utf-8")
            with self.assertRaises(new_account.WizardStop) as stop:
                _ = new_account.commit_nixos(f"{new_account.NIXOS_SUBJECT}claude8 account command", repository, [module])
            self.assertIn("1 other commit", str(stop.exception))
            self.assertEqual(self.git(repository, "log", "-1", "--format=%s"), "other work")


if __name__ == "__main__":
    _ = unittest.main()
