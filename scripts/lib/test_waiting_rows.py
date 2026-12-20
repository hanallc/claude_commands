"""A checkout moves to a new main and keeps each live setting row that main does not have yet."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, redirect_stderr, redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path, PurePosixPath
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from threading import Event
from typing import cast, override
import unittest
from unittest import mock

from scripts.aws_target import aws_target
from scripts.lib import conf, conf_reads, live_settings, main_publish, main_sync, waiting_rows
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.git_test_support import NO_DETACHED_MAINTENANCE
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_main_publish import pending_rows
from scripts.lint.memory_test_support import write_config_fixture
from scripts.agents import remote
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, isolated_staff_file
from scripts.production.test_production_doc import enrolled_document

SETTINGS = "# whole: 1..\namount=2\n# whole: 1..\nlimit=5\n"
REGISTRY = "[roles]\nworker=codex:gpt-a:high\nworker.review=codex:gpt-a:high\n"
STATUSLINE = "account.claude1=brown\n"


class WaitingRowsTests(unittest.TestCase):
    root: Path = Path()
    checkout: Path = Path()
    peer: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="waiting-rows-")))
        environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        environment.update(HOME=str(self.root), XDG_STATE_HOME=str(self.root / "state"),
                           GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                           GIT_TERMINAL_PROMPT="0", GIT_AUTHOR_NAME="Rows Test", GIT_AUTHOR_EMAIL="rows@example.invalid",
                           GIT_COMMITTER_NAME="Rows Test", GIT_COMMITTER_EMAIL="rows@example.invalid")
        environment.update(NO_DETACHED_MAINTENANCE)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment, clear=True)))
        _ = os.environ.pop("MODELS_CONFIG_FILE", None)
        self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        origin = self.root / "origin.git"
        self.run_git(self.root, "init", "-q", "--bare", "-b", "main", str(origin))
        self.checkout, self.peer = self.root / "checkout", self.root / "peer"
        os.environ["CONF_DIR"] = str(self.checkout / "config")
        self.run_git(self.root, "clone", "-q", str(origin), str(self.checkout))
        (self.checkout / "config").mkdir()
        _ = (self.checkout / "config/example.conf").write_text(SETTINGS)
        _ = (self.checkout / "config/models.conf").write_text(REGISTRY)
        _ = (self.checkout / "config/statusline.conf").write_text(STATUSLINE)
        _ = write_config_fixture(self.checkout / "config/user_zone.conf")
        self.run_git(self.checkout, "add", ".")
        self.run_git(self.checkout, "commit", "-qm", "start")
        self.run_git(self.checkout, "push", "-q", "origin", "HEAD:main")
        self.run_git(self.root, "clone", "-q", str(origin), str(self.peer))

    def run_git(self, folder: Path, *arguments: str) -> None:
        _ = subprocess.run(["git", "-C", str(folder), *arguments], check=True, capture_output=True,
                           timeout=TEST_HANG_GUARD_SECS)

    def output(self, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(self.checkout), *arguments], check=True, capture_output=True,
                              text=True, timeout=TEST_HANG_GUARD_SECS).stdout

    def peer_change(self, path: str, old: str, new: str) -> str:
        file = self.peer / path
        _ = file.write_text(file.read_text().replace(old, new))
        self.run_git(self.peer, "commit", "-qam", f"peer {new}")
        self.run_git(self.peer, "push", "-q", "origin", "main")
        self.run_git(self.checkout, "fetch", "-q", "--no-write-fetch-head", "origin")
        return self.output("rev-parse", "origin/main").strip()

    def edit(self, path: str, old: str, new: str) -> None:
        file = self.checkout / path
        _ = file.write_text(file.read_text().replace(old, new))

    def legacy_receipt(self, value: str) -> None:
        journal = waiting_rows.journal_path()
        journal.parent.mkdir(parents=True, exist_ok=True)
        _ = journal.write_text(json.dumps([{
            "stem": "statusline", "key": "account.claude1", "value": value,
            "message": "", "publish_on_main": False,
        }]))

    def peer_order(self, stem: str, key: str, order: int) -> None:
        _ = (self.peer / waiting_rows.ORDER_PATH).write_text(json.dumps({stem: {key: order}}) + "\n")
        self.run_git(self.peer, "add", waiting_rows.ORDER_PATH)

    def test_cli_tier_creation_and_removal_survive_a_checkout_move(self) -> None:
        path = "config/cli.conf"
        cli = self.checkout / path
        _ = write_config_fixture(cli,
            "merge_branch.codex.model=gpt-a:high\ninteractive.codex.model=gpt-a:high\nhand_made.claude.role=units")
        removed = "interactive.codex.service_tier"
        created = "merge_branch.codex.service_tier"
        _ = cli.write_text(waiting_rows.cli_tier_text(cli.read_text(), removed, "fast", waiting_rows.SaveAction.SET))
        self.run_git(self.checkout, "add", path)
        self.run_git(self.checkout, "commit", "-qm", "Add the CLI configuration")
        self.run_git(self.checkout, "push", "-q", "origin", "main")
        self.run_git(self.peer, "pull", "-q", "--ff-only")
        _ = live_settings.stage_save(waiting_rows.WaitingChange("cli", created, "flex", "tune(cli): Create a tier"))
        _ = live_settings.stage_save(waiting_rows.WaitingChange(
            "cli", removed, "", "tune(cli): Remove a tier", action=waiting_rows.SaveAction.INHERIT))
        tip = self.peer_change(path, "hand_made.claude.role=units", "hand_made.claude.role=producers")
        waiting_rows.move_to(self.checkout, tip, fast_forward=True)
        text = cli.read_text()
        self.assertIn(f"{created}=flex", text)
        self.assertNotIn(removed, text)
        self.assertIn("hand_made.claude.role=producers", text)
        with mock.patch.object(live_settings, "pull_mac", return_value="mac: pulled"):
            _ = live_settings.publish(self.checkout, wait=True)
        self.assertEqual(self.output("show", f"origin/main:{path}"), text)

    def test_a_checkout_move_keeps_an_ignored_live_log_on_incoming_conflict(self) -> None:
        integration = self.root / "integration"
        self.run_git(self.checkout, "worktree", "add", "-qb", "integration", str(integration))
        doc = self.checkout / "fixture-production-live.md"
        enrolled_document(doc, integration)
        log = self.checkout / "live.log"
        _ = log.write_text("live log\n")
        _ = (self.checkout / ".git/info/exclude").write_text("/live.log\n")
        _ = fixture_member("showrunner", name="fixture", doc=staff.LiveDoc(remote.local_machine(), doc),
                           showrunner_log=staff.ShowrunnerLog(Path("live.log")))
        _ = (self.peer / "live.log").write_text("incoming log\n")
        self.run_git(self.peer, "add", "live.log")
        self.run_git(self.peer, "commit", "-qm", "Incoming log")
        self.run_git(self.peer, "push", "-q", "origin", "main")
        self.run_git(self.checkout, "fetch", "-q", "origin")
        head = self.output("rev-parse", "HEAD")
        index = (self.checkout / ".git/index").read_bytes()
        with self.assertRaisesRegex(OSError, "conflicts with incoming live.log"):
            waiting_rows.move_to(self.checkout, "origin/main", fast_forward=True)
        self.assertEqual(self.output("rev-parse", "HEAD"), head)
        self.assertEqual((self.checkout / ".git/index").read_bytes(), index)
        self.assertEqual(log.read_bytes(), b"live log\n")

    def test_replace_value_preserves_only_whitespace_comments(self) -> None:
        for original, expected in (
            ("account.claude1=brown\n", "account.claude1=#abcdef\n"),
            ("account.claude1=#123456\n", "account.claude1=#abcdef\n"),
            ("account.claude1=#123456 # comment\n", "account.claude1=#abcdef # comment\n"),
            ("account.claude1=#123456\t# comment\r\n", "account.claude1=#abcdef\t# comment\r\n"),
            (" account.claude1 =#123456  # note#fragment\n",
             " account.claude1 =#abcdef  # note#fragment\n"),
            ("account.claude1=  brown  # comment\n", "account.claude1=#abcdef  # comment\n"),
            ("account.claude1=part#fragment", "account.claude1=#abcdef"),
            ("account.claude1= # comment\n", "account.claude1=#abcdef # comment\n"),
        ):
            with self.subTest(original=original):
                source = "# heading\n" + original
                self.assertEqual(waiting_rows.replace_value(source, 1, "#abcdef"),
                                 "# heading\n" + expected)
                self.assertEqual(conf.settings(expected)["account.claude1"].value, "#abcdef")

    def test_a_waiting_value_stays_live_through_a_main_change_to_the_same_file(self) -> None:
        self.edit("config/example.conf", "amount=2", "amount=3")
        target = self.peer_change("config/example.conf", "limit=5", "limit=7")
        waiting_rows.move_to(self.checkout, "origin/main")
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), target)
        self.assertEqual((self.checkout / "config/example.conf").read_text(),
                         SETTINGS.replace("amount=2", "amount=3").replace("limit=5", "limit=7"))
        self.assertEqual(self.output("diff", "--cached", "--name-only", "HEAD"), "")
        self.assertEqual(self.output("diff", "--name-only", "HEAD"), "config/example.conf\n")

        path = "config/statusline.conf"
        self.edit(path, "brown", "#112233")
        self.legacy_receipt("#112233")
        target = self.peer_change(path, "brown", "#445566")
        waiting_rows.move_to(self.checkout, target)
        self.assertEqual((self.checkout / path).read_text(), "account.claude1=#445566\n")
        with pending_rows() as changes:
            self.assertEqual(changes, [])

    def test_an_advancing_pull_keeps_the_pending_values_inline_comment(self) -> None:
        relative = "config/example.conf"
        with mock.patch.dict(os.environ, {"LIVE_SETTINGS_SAVE_ORDER": "1"}):
            self.assertEqual(live_settings.main(["example", "amount", "3"]), 0)
        self.edit(relative, "amount=3", "amount=3 # local note")
        target = self.peer_change(relative, "limit=5", "limit=7")
        waiting_rows.move_to(self.checkout, target)
        self.assertEqual((self.checkout / relative).read_text(),
                         SETTINGS.replace("amount=2", "amount=3 # local note").replace("limit=5", "limit=7"))

    def test_a_pull_publishing_the_same_save_keeps_its_inline_comment(self) -> None:
        relative = "config/example.conf"
        with mock.patch.dict(os.environ, {"LIVE_SETTINGS_SAVE_ORDER": "1"}):
            self.assertEqual(live_settings.main(["example", "amount", "3"]), 0)
        self.edit(relative, "amount=3", "amount=3 # local note")
        self.peer_order("example", "amount", 1)
        target = self.peer_change(relative, "amount=2", "amount=3")
        waiting_rows.move_to(self.checkout, target)
        self.assertEqual((self.checkout / relative).read_text(), SETTINGS.replace("amount=2", "amount=3 # local note"))
        with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
            self.assertEqual(pending.accepted["example"]["amount"], waiting_rows.AcceptedOrder(1))

    def test_an_order_only_pull_replaces_a_migrated_receipt(self) -> None:
        relative = "config/example.conf"
        journal = waiting_rows.journal_path()
        journal.parent.mkdir(parents=True, exist_ok=True)
        _ = journal.write_text(json.dumps([{"stem": "example", "key": "amount", "value": "3",
                                            "message": "", "publish_on_main": False}]))
        self.edit(relative, "amount=2", "amount=3")
        waiting_rows.move_to(self.checkout, "HEAD")
        self.peer_order("example", "amount", 2)
        target = self.peer_change(relative, "amount=2", "amount=2")
        waiting_rows.move_to(self.checkout, target)
        self.assertEqual((self.checkout / relative).read_text(), SETTINGS)
        with waiting_rows.locked_journal(journal) as pending:
            self.assertEqual(pending.accepted["example"]["amount"], waiting_rows.AcceptedOrder(2))

    def test_next_move_rename_keeps_the_save_order_and_rejects_an_older_mac_write(self) -> None:
        journal = waiting_rows.journal_path()
        journal.parent.mkdir(parents=True, exist_ok=True)
        _ = journal.write_text(json.dumps({
            "last_order": 82, "register": {"accounts": {"next_move_percent": {"order": 82}}}, "changes": [],
        }))
        path = self.checkout / "config/accounts.conf"
        _ = write_config_fixture(path, "move.next_percent=0\n")
        before = path.read_text()
        with mock.patch.dict(os.environ, {"LIVE_SETTINGS_SAVE_ORDER": "81"}):
            self.assertEqual(live_settings.main(["accounts", "move.next_percent", "2.5"]), 0)
        self.assertEqual(path.read_text(), before)
        with waiting_rows.locked_journal(journal) as pending:
            self.assertEqual(pending.accepted["accounts"], {"move.next_percent": waiting_rows.AcceptedOrder(82)})

    def test_restart_delay_rename_keeps_the_pending_value_and_host_order(self) -> None:
        journal = waiting_rows.journal_path()
        journal.parent.mkdir(parents=True, exist_ok=True)
        old = "rate.restart_report_delay_minutes"
        current = "rate.restart_usage_report_delay_minutes"
        _ = journal.write_text(json.dumps({
            "last_order": 83,
            "register": {"accounts": {old + ".mac": {"order": 82}, old: {"order": 83, "value": "12"}}},
            "changes": [{"stem": "accounts", "key": old, "value": "12",
                         "message": "Set the restart delay", "save_order": 83}],
        }))
        with waiting_rows.locked_journal(journal) as pending:
            self.assertEqual(pending.accepted["accounts"], {
                current + ".mac": waiting_rows.AcceptedOrder(82),
                current: waiting_rows.AcceptedSave(83, "12"),
            })
            self.assertEqual(pending.changes, [waiting_rows.WaitingChange(
                "accounts", current, "12", "Set the restart delay", save_order=83)])
        self.assertNotIn(old, journal.read_text())

    def test_journal_read_renames_the_aws_refresh_keys(self) -> None:
        journal = waiting_rows.journal_path()
        journal.parent.mkdir(parents=True, exist_ok=True)
        _ = journal.write_text(json.dumps({
            "last_order": 109,
            "register": {"aws_target": {"refresh_interval_s": {"order": 108},
                                        "refresh_timeout_s": {"order": 109, "value": "45"}}},
            "changes": [{"stem": "aws_target", "key": "refresh_timeout_s", "value": "45",
                         "message": "Set the AWS refresh timeout", "save_order": 109}],
        }))
        with waiting_rows.locked_journal(journal) as pending:
            self.assertEqual(pending.accepted["aws_target"], {
                "account_refresh_interval_seconds": waiting_rows.AcceptedOrder(108),
                "account_refresh_timeout_seconds": waiting_rows.AcceptedSave(109, "45"),
            })
            self.assertEqual(pending.changes, [waiting_rows.WaitingChange(
                "aws_target", "account_refresh_timeout_seconds", "45", "Set the AWS refresh timeout", save_order=109)])
        saved = journal.read_text()
        self.assertNotIn('"refresh_interval_s"', saved)
        self.assertNotIn('"refresh_timeout_s"', saved)

    def test_restore_renames_the_pending_aws_refresh_row_in_place(self) -> None:
        relative = "config/aws_target.conf"
        settings = self.checkout / relative
        old = ("# Pause between refresh ticks.\n# whole: 1..\nrefresh_interval_s=60 # local note\n"
               "\n# whole: 1..\nrefresh_timeout_s=45\n")
        _ = settings.write_text(old)
        self.run_git(self.checkout, "add", relative)
        self.run_git(self.checkout, "commit", "-qm", "Add the old refresh settings")
        self.run_git(self.checkout, "push", "-q", "origin", "main")
        journal = waiting_rows.journal_path()
        journal.parent.mkdir(parents=True, exist_ok=True)
        _ = journal.write_text(json.dumps({
            "last_order": 109,
            "register": {"aws_target": {"refresh_interval_s": {"order": 109, "value": "55"}}},
            "changes": [{"stem": "aws_target", "key": "refresh_interval_s", "value": "55",
                         "message": "tune(aws_target): Set the refresh interval", "save_order": 109}],
        }))

        expected = old.replace("refresh_interval_s=60", "account_refresh_interval_seconds=55")
        for text in (old, old + "account_refresh_interval_seconds=55\n", expected):
            _ = settings.write_text(text)
            waiting_rows.restore_live(self.checkout)
            self.assertEqual(settings.read_text(), expected)

        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0))
        pause = mock.Mock()
        keep_running = iter((True, False))
        with mock.patch.object(aws_target, "refresh_switch_on", return_value=False):
            self.assertEqual(aws_target.serve(settings, self.root / "aws-state", run=run, pause=pause,
                keep_running=keep_running.__next__, code_version=lambda: "fixture"), 0)
        self.assertEqual(pause.call_args_list, [mock.call(1)] * 55)
        with mock.patch.object(live_settings, "pull_mac", return_value="mac: pulled"):
            self.assertEqual(live_settings.publish(self.checkout, wait=True), ["main: pushed", "mac: pulled"])
        self.assertEqual(settings.read_text(), expected)
        self.assertEqual(self.output("show", f"origin/main:{relative}"), expected)

    def test_a_newer_published_order_supersedes_an_old_save(self) -> None:
        _ = (self.peer / waiting_rows.ORDER_PATH).write_text(json.dumps({
            "example": {"AMOUNT": 5, "amount": 1},
        }))
        self.run_git(self.peer, "add", waiting_rows.ORDER_PATH)
        target = self.peer_change("config/example.conf", "amount=2", "amount=4")
        waiting_rows.move_to(self.checkout, target)
        journal = waiting_rows.journal_path()
        journal.parent.mkdir(parents=True, exist_ok=True)
        _ = journal.write_text(json.dumps({
            "last_order": 4,
            "register": {"example": {"AMOUNT": {"order": 3, "value": "3"},
                                     "LIMIT": {"order": 4}, "limit": {"order": 2}}},
            "changes": [
                {"stem": "example", "key": "AMOUNT", "value": "3",
                 "message": "tune(example): Save amount", "save_order": 3},
                {"stem": "example", "key": "amount", "value": "1",
                 "message": "tune(example): Older Save", "save_order": 1},
            ],
        }))
        with waiting_rows.locked_journal(journal) as pending:
            self.assertEqual(pending.order("example", "limit"), 4)
            self.assertEqual([(change.key, change.save_order) for change in pending.changes], [("amount", 3)])
            self.assertNotIn('"AMOUNT"', journal.read_text())
            self.assertNotIn('"LIMIT"', journal.read_text())
        self.edit("config/example.conf", "amount=4\n", "amount=4\nAMOUNT=3\n")
        with mock.patch.object(live_settings, "pull_mac", return_value="mac: pulled"):
            self.assertEqual(live_settings.publish(self.checkout, wait=True),
                             ["main: amount=3 has a newer live value; no commit", "main: origin has it", "mac: pulled"])
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), target)
        self.assertEqual((self.checkout / "config/example.conf").read_text(), SETTINGS.replace("amount=2", "amount=4"))

    def test_publication_recovers_the_legacy_row_appended_during_the_rename(self) -> None:
        relative = "config/example.conf"
        path = self.checkout / relative
        before = self.peer_change(relative, "amount=2", "AMOUNT=2")
        waiting_rows.move_to(self.checkout, before)
        journal = waiting_rows.journal_path()
        journal.parent.mkdir(parents=True, exist_ok=True)
        _ = journal.write_text(json.dumps({
            "last_order": 3, "register": {"example": {"AMOUNT": {"order": 3, "value": "3"}}},
            "changes": [{"stem": "example", "key": "AMOUNT", "value": "3",
                         "message": "tune(example): Save amount", "save_order": 3}],
        }))
        self.edit(relative, "AMOUNT=2", "AMOUNT=3 # local note")
        target = self.peer_change(relative, "AMOUNT=2", "amount=2")
        def old_setting_name(stem: str, key: str) -> tuple[str, str]:
            return stem, key

        # Use the old name handling while the mover installs the rename.
        with mock.patch.object(waiting_rows, "migrated_setting_name", old_setting_name):
            waiting_rows.move_to(self.checkout, target)
        self.assertEqual(path.read_text(), SETTINGS + "AMOUNT=3 # local note\n")
        self.edit(relative, "limit=5", "limit=8")
        with mock.patch.object(live_settings, "pull_mac", return_value="mac: pulled"):
            self.assertEqual(live_settings.publish(self.checkout, wait=True), ["main: pushed", "mac: pulled"])
        self.assertEqual(path.read_text(), SETTINGS.replace("amount=2", "amount=3 # local note").replace("limit=5", "limit=8"))
        self.assertEqual(self.output("show", f"origin/main:{relative}"), SETTINGS.replace("amount=2", "amount=3 # local note"))
        with pending_rows() as changes:
            self.assertEqual(changes, [])

    def test_two_legacy_saves_publish_with_the_first_rows_comment(self) -> None:
        relative = "config/example.conf"
        path = self.checkout / relative
        _ = path.write_text(SETTINGS + "AMOUNT=3 # local note\nLIMIT=8\n")
        journal = waiting_rows.journal_path()
        journal.parent.mkdir(parents=True, exist_ok=True)
        changes = [
            {"stem": "example", "key": "AMOUNT", "value": "3", "save_order": 3, "message": "tune(example): Save amount"},
            {"stem": "example", "key": "LIMIT", "value": "8", "save_order": 4, "message": "tune(example): Save limit"},
        ]
        _ = journal.write_text(json.dumps({"last_order": 4, "register": {}, "changes": changes}))

        with mock.patch.object(live_settings, "pull_mac", return_value="mac: pulled"):
            self.assertEqual(live_settings.publish(self.checkout, wait=True), ["main: pushed", "mac: pulled"])

        first = SETTINGS.replace("amount=2", "amount=3 # local note")
        both = first.replace("limit=5", "limit=8")
        self.assertEqual(self.output("show", f"origin/main^:{relative}"), first)
        self.assertEqual(self.output("show", f"origin/main:{relative}"), both)
        self.assertEqual(path.read_text(), both)
        self.assertEqual(self.output("status", "--porcelain"), "")
        with pending_rows() as pending:
            self.assertEqual(pending, [])

    def test_a_staged_setting_refuses_before_the_plan_is_written(self) -> None:
        relative = "config/example.conf"
        self.edit(relative, "limit=5", "limit=8")
        self.run_git(self.checkout, "add", relative)
        self.edit(relative, "limit=8", "limit=5")
        self.edit(relative, "amount=2", "amount=3")
        target = self.peer_change(relative, "limit=5", "limit=7")
        head = self.output("rev-parse", "HEAD")
        with self.assertRaisesRegex(OSError, f"staged settings prevent the move: {relative}"):
            waiting_rows.move_to(self.checkout, target)
        self.assertFalse(waiting_rows.move_marker(self.checkout).exists())
        self.assertEqual(self.output("rev-parse", "HEAD"), head)
        self.assertEqual(self.output("show", f":{relative}"), SETTINGS.replace("limit=5", "limit=8"))
        self.assertEqual((self.checkout / relative).read_text(), SETTINGS.replace("amount=2", "amount=3"))

    def test_a_save_cannot_enter_between_capture_and_restore(self) -> None:
        path = "config/statusline.conf"
        self.edit(path, STATUSLINE, "account.claude1=#112233\n")
        target = self.peer_change(path, STATUSLINE, STATUSLINE + "account.claude2=yellow\n")
        save_lock = waiting_rows.journal_path().with_suffix(".lock")
        save_lock.parent.mkdir(parents=True, exist_ok=True)
        give = waiting_rows.give

        def check_save_lock(checkout: Path, rows: waiting_rows.WaitingRows,
                            environment: dict[str, str] | None = None) -> None:
            with save_lock.open("a") as lock, self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            give(checkout, rows, environment)

        with mock.patch.object(waiting_rows, "give", check_save_lock):
            waiting_rows.move_to(self.checkout, target)
        self.assertEqual(live_settings.main(["statusline", "account.claude1", "#445566"]), 0)
        self.assertEqual((self.checkout / path).read_text(), "account.claude1=#445566\naccount.claude2=yellow\n")
        with pending_rows() as changes:
            self.assertEqual([change.value for change in changes], ["#445566"])
        target = self.peer_change(path, "brown", "#445566")
        waiting_rows.move_to(self.checkout, target)
        with pending_rows() as changes:
            self.assertEqual(changes, [])

    def test_the_registry_fast_forward_restores_a_save_after_its_check(self) -> None:
        path = "config/statusline.conf"
        self.edit(path, "brown", "#112233")
        target = self.peer_change(path, STATUSLINE, "account.claude1=#445566\naccount.claude2=yellow\n")
        with waiting_rows.locked_journal(waiting_rows.journal_path()) as journal:
            move = waiting_rows.move_target(self.checkout, target, journal, fast_forward=True)
            rows = waiting_rows.check_move(self.checkout, move, journal, registry_move=True)
            waiting_rows.apply_move(self.checkout, rows, journal)
        self.assertEqual(live_settings.main(["statusline", "account.claude1", "#667788"]), 0)
        self.assertEqual((self.checkout / path).read_text(), "account.claude1=#667788\naccount.claude2=yellow\n")
        target = self.peer_change(path, "#445566", "#667788")
        waiting_rows.move_to(self.checkout, target)
        with pending_rows() as changes:
            self.assertEqual(changes, [])

    def test_model_color_uses_the_selected_registry(self) -> None:
        registry = self.checkout / "config/models.conf"
        _ = registry.write_text("[codex.agents]\ngpt-6.2-sol=high\n")
        with mock.patch.object(conf_reads, "read_text", wraps=conf_reads.read_text) as read:
            self.assertTrue(waiting_rows.model_color_key("statusline", "model.gpt-6.2-sol"))
            read.assert_called_once_with(registry)
            read.reset_mock()
            registry.unlink()
            _ = waiting_rows.model_color_key("statusline", "model.gpt-6.2-sol")
            read.assert_called_once_with(Path(waiting_rows.__file__).resolve().parents[2] / "config/models.conf")
            read.reset_mock()
            with mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}):
                self.assertFalse(waiting_rows.model_color_key("statusline", "model.gpt-6.2-sol"))
            read.assert_called_once_with(registry)

    def test_new_model_colors_stay_live_through_a_main_change_to_statusline(self) -> None:
        catalog = self.root / ".claude/cache/model-catalog/fixture-cc.json"
        catalog.parent.mkdir(parents=True)
        _ = catalog.write_text(json.dumps({"catalog": {"config": {"models": [{"id": "claude-opus-5-5"}]}}}))
        path = "config/statusline.conf"
        published = "model.gpt-6.2-sol=#123456\n"
        pending = "model.claude-opus-5-5=#abcdef\n"
        with mock.patch.dict(os.environ, {"CONF_DIR": str(self.checkout / "config")}):
            self.assertEqual(live_settings.main(["statusline", "model.claude-opus-5-5", "#abcdef"]), 0)
        self.edit(path, STATUSLINE + pending, STATUSLINE + pending + published)
        catalog.unlink()
        target = self.peer_change(path, STATUSLINE, "account.claude1=yellow\n" + published)
        waiting_rows.move_to(self.checkout, "origin/main")
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), target)
        self.assertEqual((self.checkout / path).read_text(), "account.claude1=yellow\n" + published + pending)
        self.assertEqual(self.output("diff", "--cached", "--name-only", "HEAD"), "")

    def test_a_matching_new_model_color_without_a_receipt_allows_an_advancing_pull(self) -> None:
        path = "config/statusline.conf"
        with_color = STATUSLINE + "model.gpt-6.2-sol=#abcdef\n"
        self.edit(path, STATUSLINE, with_color)
        self.assertFalse(waiting_rows.journal_path().exists())
        target = self.peer_change(path, STATUSLINE, with_color)
        waiting_rows.move_to(self.checkout, target)
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), target)
        self.assertEqual((self.checkout / path).read_text(), with_color)
        self.assertEqual(self.output("diff", "HEAD", "--", path), "")

    def test_a_matching_mac_receipt_clears_on_a_repeat_pull(self) -> None:
        target = self.output("rev-parse", "HEAD").strip()
        self.legacy_receipt("brown")
        waiting_rows.move_to(self.checkout, target)
        with pending_rows() as changes:
            self.assertEqual(changes, [])

    def test_a_failed_restore_finishes_on_a_repeat_pull(self) -> None:
        path = "config/statusline.conf"
        with mock.patch.dict(os.environ, {"LIVE_SETTINGS_SAVE_ORDER": "1"}):
            self.assertEqual(live_settings.main(["statusline", "account.claude1", "#112233"]), 0)
        _ = (self.peer / waiting_rows.ORDER_PATH).write_text('{"statusline":{"account.claude1":2}}\n')
        self.run_git(self.peer, "add", waiting_rows.ORDER_PATH)
        target = self.peer_change(path, "brown", "#445566")

        def fail_restore(file: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if file == self.checkout / path:
                raise OSError("fixture restore failed")
            write_text_atomic(file, text, new_file_mode=new_file_mode)

        with mock.patch.object(waiting_rows, "write_text_atomic", fail_restore):
            with self.assertRaisesRegex(OSError, "fixture restore failed"):
                waiting_rows.move_to(self.checkout, target)
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), target)
        self.assertEqual((self.checkout / path).read_text(), "account.claude1=#112233\n")
        waiting_rows.move_to(self.checkout, target)
        self.assertEqual((self.checkout / path).read_text(), "account.claude1=#445566\n")
        with pending_rows() as changes:
            self.assertEqual(changes, [])

    def test_a_repeat_pull_adds_the_key_from_a_failed_restore(self) -> None:
        relative = "config/example.conf"
        path = self.checkout / relative
        with mock.patch.dict(os.environ, {"LIVE_SETTINGS_SAVE_ORDER": "1"}):
            self.assertEqual(live_settings.main(["example", "amount", "3"]), 0)
        target = self.peer_change(relative, SETTINGS, SETTINGS + "extra=8\n")

        def fail_restore(file: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if file == path:
                raise OSError("fixture restore failed")
            write_text_atomic(file, text, new_file_mode=new_file_mode)

        with mock.patch.object(waiting_rows, "write_text_atomic", fail_restore):
            with self.assertRaisesRegex(OSError, "fixture restore failed"):
                waiting_rows.move_to(self.checkout, target)
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), target)
        self.assertNotIn("extra", conf.settings(path.read_text()))
        waiting_rows.move_to(self.checkout, target)
        self.assertEqual(path.read_text(), SETTINGS.replace("amount=2", "amount=3") + "extra=8\n")
        with pending_rows() as changes:
            self.assertEqual([row.value for row in changes], ["3"])

    def test_a_current_pull_keeps_the_local_value_and_comment(self) -> None:
        relative = "config/example.conf"
        self.peer_order("example", "amount", 1)
        target = self.peer_change(relative, "amount=2", "amount=3")
        waiting_rows.move_to(self.checkout, target)
        expected = SETTINGS.replace("amount=2", "amount=3").replace("limit=5", "limit=7\n# local note")
        path = self.checkout / relative
        _ = path.write_text(expected)
        waiting_rows.move_to(self.checkout, target)
        self.assertEqual(path.read_text(), expected)

    def test_a_git_edit_at_the_same_order_reaches_existing_and_fresh_macs(self) -> None:
        relative = "config/example.conf"
        with mock.patch.dict(os.environ, {"LIVE_SETTINGS_SAVE_ORDER": "1"}):
            self.assertEqual(live_settings.main(["example", "amount", "3"]), 0)
        self.peer_order("example", "amount", 1)
        waiting_rows.move_to(self.checkout, self.peer_change(relative, "amount=2", "amount=3"))
        target = self.peer_change(relative, "amount=3", "amount=4")
        expected = SETTINGS.replace("amount=2", "amount=4")
        for checkout, state in ((self.checkout, "state"), (self.peer, "fresh-state")):
            with self.subTest(checkout=checkout), mock.patch.dict(os.environ, {
                "CONF_DIR": str(checkout / "config"), "XDG_STATE_HOME": str(self.root / state),
            }):
                waiting_rows.move_to(checkout, target)
                self.assertEqual((checkout / relative).read_text(), expected)
                with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
                    self.assertEqual(pending.accepted["example"]["amount"], waiting_rows.AcceptedOrder(1))

    def test_a_published_setting_follows_deletion_from_git(self) -> None:
        for stem, key, value, before, published, edited in (
            ("statusline", "model.gpt-6.2-sol", "#abcdef", STATUSLINE,
             STATUSLINE + "model.gpt-6.2-sol=#abcdef\n", "#506070"),
            ("example", "amount", "3", SETTINGS, SETTINGS.replace("amount=2", "amount=3"), "8"),
        ):
            with self.subTest(key=key):
                relative = f"config/{stem}.conf"
                row = f"{key}={value}\n"
                self.peer_order(stem, key, 1)
                start = self.peer_change(relative, before, published)
                waiting_rows.move_to(self.checkout, start)
                self.run_git(self.peer, "rm", waiting_rows.ORDER_PATH)
                removed = self.peer_change(relative, row, "")
                waiting_rows.move_to(self.checkout, removed)
                self.assertNotIn(key, conf.settings((self.checkout / relative).read_text()))
                with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
                    self.assertEqual(pending.accepted[stem][key], waiting_rows.AcceptedOrder(1))
                with mock.patch.dict(os.environ, {"LIVE_SETTINGS_SAVE_ORDER": "1"}):
                    self.assertEqual(live_settings.main([stem, key, value]), 0)
                self.assertNotIn(key, conf.settings((self.checkout / relative).read_text()))
                without = published.replace(row, "")
                new_row = f"{key}={edited}\n"
                restored = self.peer_change(relative, without, without + new_row)
                waiting_rows.move_to(self.checkout, restored)
                self.assertIn(new_row, (self.checkout / relative).read_text())

    def test_a_pending_value_survives_a_git_removal_until_its_order_publishes(self) -> None:
        relative = "config/example.conf"
        with mock.patch.dict(os.environ, {"LIVE_SETTINGS_SAVE_ORDER": "2"}):
            self.assertEqual(live_settings.main(["example", "amount", "3"]), 0)
        target = self.peer_change(relative, "amount=2\n", "")
        waiting_rows.move_to(self.checkout, target)
        with pending_rows() as changes:
            self.assertEqual([row.value for row in changes], ["3"])
        self.assertEqual(conf.settings((self.checkout / relative).read_text())["amount"].value, "3")
        self.peer_order("example", "amount", 2)
        published = self.peer_change(relative, "limit=5\n", "limit=5\namount=3\n")
        waiting_rows.move_to(self.checkout, published)
        with pending_rows() as changes:
            self.assertEqual(changes, [])
        self.assertEqual(self.output("status", "--porcelain"), "")

    def test_a_fresh_mac_rejects_an_older_save_for_a_deleted_color(self) -> None:
        path = "config/statusline.conf"
        key, value = "model.gpt-6.2-sol", "#abcdef"
        row = f"{key}={value}\n"
        self.peer_order("statusline", key, 1)
        _ = self.peer_change(path, STATUSLINE, STATUSLINE + row)
        self.peer_order("statusline", key, 2)
        target = self.peer_change(path, row, "")
        self.assertFalse(waiting_rows.journal_path().exists())
        waiting_rows.move_to(self.checkout, target)
        with mock.patch.dict(os.environ, {"LIVE_SETTINGS_SAVE_ORDER": "1"}):
            self.assertEqual(live_settings.main(["--accepted-model-color", "statusline", key, value]), 0)
        self.assertEqual((self.checkout / path).read_text(), STATUSLINE)
        with waiting_rows.locked_journal(waiting_rows.journal_path()) as journal:
            self.assertEqual(journal.accepted["statusline"][key], waiting_rows.AcceptedOrder(2))

    def test_a_checkout_move_waits_for_a_placement_reader(self) -> None:
        relative = "config/example.conf"
        target = self.peer_change(relative, "amount=2", "amount=3")
        head = self.output("rev-parse", "HEAD").strip()
        lock_path = waiting_rows.journal_path().with_name("checkout-move.lock")
        lock_path.parent.mkdir(parents=True)
        started = Event()

        def move() -> None:
            started.set()
            waiting_rows.move_to(self.checkout, target, fast_forward=True)

        with ThreadPoolExecutor(max_workers=1) as worker:
            with lock_path.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH)
                result = worker.submit(move)
                self.assertTrue(started.wait(timeout=TEST_HANG_GUARD_SECS))
                with self.assertRaises(TimeoutError):
                    result.result(timeout=1)
                self.assertEqual(self.output("rev-parse", "HEAD").strip(), head)
                self.assertEqual((self.checkout / relative).read_text(), SETTINGS)
            result.result(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), target)
        self.assertEqual((self.checkout / relative).read_text(), SETTINGS.replace("amount=2", "amount=3"))

    def test_a_move_keeps_filtered_settings_and_local_hook_groups(self) -> None:
        path = self.checkout / "settings.json"
        local = {"hooks": [{"command": "~/.claude/hooks/herdr-agent-state.sh"}]}
        old = {"hooks": [{"command": "before"}]}
        new = {"hooks": [{"command": "after"}]}
        base = {"tui": "fullscreen", "hooks": {"PreToolUse": [old]}}
        target = {"hooks": {"PreToolUse": [new]}, "tui": "fullscreen"}
        _ = (self.peer / "settings.json").write_text(json.dumps(base, indent=2) + "\n")
        self.run_git(self.peer, "add", "settings.json")
        self.run_git(self.peer, "commit", "-qm", "start settings")
        self.run_git(self.peer, "push", "origin", "main")
        self.run_git(self.checkout, "fetch", "origin")
        waiting_rows.move_to(self.checkout, "origin/main", fast_forward=True)
        scripts = self.checkout / "scripts/settings"
        scripts.mkdir(parents=True)
        for name in ("clean_settings_json.sh", "settings_local_keys.sh"):
            _ = shutil.copy(Path(__file__).parents[1] / "settings" / name, scripts)
        _ = (self.checkout / ".gitattributes").write_text("settings.json filter=claude-settings\n")
        self.run_git(self.checkout, "config", "filter.claude-settings.clean", "bash scripts/settings/clean_settings_json.sh")
        self.run_git(self.checkout, "config", "filter.claude-settings.required", "true")
        live = {"model": "local", "tui": "fullscreen", "hooks": {"PreToolUse": [old, local]}}
        _ = path.write_text(json.dumps(live, indent=2) + "\n")
        self.assertEqual(self.output("diff", "HEAD", "--", "settings.json"), "")
        tip = self.peer_change("settings.json", json.dumps(base, indent=2), json.dumps(target, indent=2))
        with redirect_stdout(io.StringIO()) as output:
            waiting_rows.move_to(self.checkout, tip, fast_forward=True)
        self.assertNotIn("settings: kept", output.getvalue())
        expected = {"hooks": {"PreToolUse": [new, local]}, "tui": "fullscreen", "model": "local"}
        self.assertEqual(path.read_text(), json.dumps(expected, indent=2) + "\n")
        self.assertEqual(self.output("diff", "HEAD", "--", "settings.json"), "")

    def test_a_move_keeps_invalid_live_settings_and_logs_a_notice(self) -> None:
        path = self.checkout / "settings.json"
        _ = path.write_text('{"enabled":false}\n')
        self.run_git(self.checkout, "add", "settings.json")
        self.run_git(self.checkout, "commit", "-qm", "add settings")
        self.run_git(self.checkout, "push", "origin", "main")
        self.run_git(self.peer, "pull", "--ff-only")
        live = b'{"enabled":'
        _ = path.write_bytes(live)
        target = self.peer_change("settings.json", "false", "true")
        with redirect_stdout(io.StringIO()) as output:
            waiting_rows.move_to(self.checkout, target, fast_forward=True)
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), target)
        self.assertEqual(path.read_bytes(), live)
        self.assertIn("settings: kept settings.json because a version has invalid JSON", output.getvalue())

    def test_a_failed_ref_update_leaves_the_move_ready_to_retry(self) -> None:
        path = self.checkout / "config/example.conf"
        settings = self.checkout / "settings.json"
        _ = settings.write_text('{"tui":"fullscreen","enabled":false}\n')
        self.run_git(self.checkout, "add", "settings.json")
        self.run_git(self.checkout, "commit", "-qm", "add settings")
        self.run_git(self.checkout, "push", "origin", "main")
        self.run_git(self.peer, "pull", "--ff-only")
        self.edit("settings.json", "fullscreen", "default")
        self.edit("settings.json", "false", "true")
        live = settings.read_bytes()
        _ = (self.peer / "settings.json").write_text('{"tui":"fullscreen","enabled":true}\n')
        target = self.peer_change("config/example.conf", "amount=2", "amount=3")
        head = self.output("rev-parse", "HEAD").strip()
        git = waiting_rows.git

        def fail_ref(checkout: Path, *arguments: str, input_text: str | None = None,
                     environment: dict[str, str] | None = None) -> str:
            if arguments[0] == "update-ref":
                self.assertEqual(path.read_text(), SETTINGS.replace("amount=2", "amount=3"))
                raise OSError("fixture ref update failed")
            return git(checkout, *arguments, input_text=input_text, environment=environment)

        with mock.patch.object(waiting_rows, "git", fail_ref):
            with self.assertRaisesRegex(OSError, "fixture ref update failed"):
                waiting_rows.move_to(self.checkout, target, fast_forward=True)
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), head)
        self.assertEqual(path.read_text(), SETTINGS)
        self.assertEqual(settings.read_bytes(), live)
        self.assertEqual(self.output("diff", "--cached"), "")
        waiting_rows.move_to(self.checkout, target, fast_forward=True)
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), target)
        self.assertEqual(path.read_text(), SETTINGS.replace("amount=2", "amount=3"))
        self.assertEqual(json.loads(settings.read_text()), {"tui": "default", "enabled": True})

    def test_a_stopped_move_recovers_the_settings_and_order_file_before_the_next_pull(self) -> None:
        relative = "config/example.conf"
        key = "amount"
        head = self.output("rev-parse", "HEAD").strip()
        self.peer_order("example", key, 1)
        first = SETTINGS.replace("amount=2", "amount=3\n# peer comment")
        target = self.peer_change(relative, SETTINGS, first)
        stopped = self.stop_move(target, "read-tree")
        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), head)
        self.assertEqual((self.checkout / relative).read_text(), first)
        self.assertIn(waiting_rows.ORDER_PATH, self.output("diff", "--cached", "--name-only"))
        self.peer_order("example", key, 2)
        second = SETTINGS.replace("amount=2", "amount=4")
        newest = self.peer_change(relative, first, second)
        waiting_rows.move_to(self.checkout, newest, fast_forward=True)
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), newest)
        self.assertEqual((self.checkout / relative).read_text(), second)
        self.assertEqual(self.output("status", "--porcelain"), "")
        self.assertFalse(waiting_rows.move_marker(self.checkout).exists())

    def stop_move(self, target: str, step: str) -> subprocess.CompletedProcess[bytes]:
        child = '''import os, signal, sys
from pathlib import Path
from scripts.lib import waiting_rows

git = waiting_rows.git
write = waiting_rows.write_text_atomic
step = sys.argv[2]
marker_writes = 0
def stop_at_git(checkout, *args, **kwargs):
    if args[:3] == ("read-tree", "-m", "-u") and not kwargs.get("environment") and step == "give":
        os.kill(os.getpid(), signal.SIGKILL)
    if args[0] == "update-ref" and step == "read-tree":
        os.kill(os.getpid(), signal.SIGKILL)
    result = git(checkout, *args, **kwargs)
    if args[0] == "update-ref" and step == "update-ref":
        os.kill(os.getpid(), signal.SIGKILL)
    return result

def stop_at_write(path, text, **kwargs):
    global marker_writes
    write(path, text, **kwargs)
    if path.name == "waiting-rows.move":
        marker_writes += 1
        if step == "marker" or (step == "before-give" and marker_writes == 2):
            os.kill(os.getpid(), signal.SIGKILL)

waiting_rows.git = stop_at_git
waiting_rows.write_text_atomic = stop_at_write
waiting_rows.move_to(Path.cwd(), sys.argv[1], fast_forward=True)
'''
        return subprocess.run([sys.executable, "-c", child, target, step], cwd=self.checkout, capture_output=True,
                              env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])},
                              check=False, timeout=TEST_HANG_GUARD_SECS)

    def test_a_stop_after_update_ref_restores_the_unregistered_value_and_incoming_key(self) -> None:
        relative = "config/example.conf"
        self.edit(relative, "amount=2", "amount=3")
        target = self.peer_change(relative, "limit=5", "limit=7")
        stopped = self.stop_move(target, "update-ref")
        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), target)
        expected = SETTINGS.replace("amount=2", "amount=3")
        self.assertEqual((self.checkout / relative).read_text(), expected)
        waiting_rows.move_to(self.checkout, target, fast_forward=True)
        self.assertEqual((self.checkout / relative).read_text(), expected.replace("limit=5", "limit=7"))
        self.assertFalse(waiting_rows.move_marker(self.checkout).exists())

    def test_recovery_refuses_to_overwrite_an_edit_after_a_stop(self) -> None:
        relative = "config/example.conf"
        self.edit(relative, "amount=2", "amount=3")
        target = self.peer_change(relative, "limit=5", "limit=7")
        stopped = self.stop_move(target, "update-ref")
        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
        self.edit(relative, "amount=3", "amount=3 # newer edit")
        with self.assertRaisesRegex(OSError, f"{relative} changed after the move started"):
            waiting_rows.move_to(self.checkout, target, fast_forward=True)
        self.assertEqual((self.checkout / relative).read_text(), SETTINGS.replace("amount=2", "amount=3 # newer edit"))
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), target)
        self.assertTrue(waiting_rows.move_marker(self.checkout).exists())

    def test_pull_recovers_after_a_stop_before_a_failed_fetch(self) -> None:
        relative = "config/example.conf"
        path = self.checkout / relative
        recovery = waiting_rows.move_marker(self.checkout)
        binaries = self.root / "bin"
        binaries.mkdir()
        warm = binaries / "github-warm-status"
        _ = warm.write_text("#!/bin/sh\nexit 1\n")
        warm.chmod(0o755)
        os.environ["PATH"] = str(binaries) + os.pathsep + os.environ["PATH"]
        for pull in ("claude-sync", "Mac"):
            with self.subTest(pull=pull):
                if pull == "claude-sync":
                    target = self.peer_change(relative, "limit=5", "limit=7")
                else:
                    target = self.peer_change(relative, "limit=7", "limit=8")
                self.edit(relative, "amount=2", "amount=3")
                stopped = self.stop_move(target, "update-ref")
                self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
                self.assertTrue(recovery.exists())
                if pull == "claude-sync":
                    self.run_git(self.checkout, "remote", "set-url", "origin", str(self.root / "absent.git"))
                    self.assertEqual(main_sync.sync(self.checkout).state, "fetch-failed")
                    self.run_git(self.checkout, "remote", "set-url", "origin", str(self.root / "origin.git"))
                else:
                    scripts = self.checkout / "scripts/lib"
                    scripts.mkdir(parents=True)
                    (scripts / "waiting_rows.py").touch()
                    runner = scripts / "py"
                    source = shlex.quote(str(Path(waiting_rows.__file__).resolve()))
                    _ = runner.write_text("#!/bin/sh\nshift\n"
                                          + f"exec {shlex.quote(sys.executable)} {source} \"$@\"\n")
                    runner.chmod(0o755)
                    git = shutil.which("git")
                    assert git is not None
                    git_tool = binaries / "git"
                    _ = git_tool.write_text("#!/bin/sh\ncase \"$1\" in\n"
                                             + "ls-remote) printf '%s\\trefs/heads/main\\n' \"$FIXTURE_TIP\";;\n"
                                             + "fetch) [ ! -e \"$FIXTURE_PLAN\" ] && flock -n \"$FIXTURE_LOCK\" true || exit 8; "
                                             + "echo 'fixture fetch failed' >&2; exit 7;;\n"
                                             + f"*) exec {shlex.quote(git)} \"$@\";;\nesac\n")
                    git_tool.chmod(0o755)
                    command = main_publish.mac_pull_command(PurePosixPath(self.checkout), self.root / "absent.git")
                    environment = {**os.environ, "FIXTURE_TIP": target, "FIXTURE_PLAN": str(recovery),
                                   "FIXTURE_LOCK": str(waiting_rows.journal_path().with_suffix(".lock")),
                                   "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
                    done = subprocess.run(["sh", "-c", command], env=environment, capture_output=True, check=True,
                                          text=True, timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(done.stdout, "rc=7\n", done.stderr)
                self.assertFalse(recovery.exists())
                self.assertEqual(path.read_text(), self.output("show", f"HEAD:{relative}").replace("amount=2", "amount=3"))

    def test_a_stop_before_give_recovers_a_pending_file_absent_from_git(self) -> None:
        relative = "config/example.conf"
        with mock.patch.dict(os.environ, {"LIVE_SETTINGS_SAVE_ORDER": "1"}):
            self.assertEqual(live_settings.main(["example", "amount", "3"]), 0)
        self.run_git(self.peer, "rm", relative)
        removed = self.peer_change("config/statusline.conf", "brown", "yellow")
        waiting_rows.move_to(self.checkout, removed)
        file = self.checkout / relative
        self.assertEqual(file.read_text(), "amount=3\n")
        _ = (self.peer / relative).write_text(SETTINGS)
        self.run_git(self.peer, "add", relative)
        target = self.peer_change(relative, "limit=5", "limit=7")
        stopped = self.stop_move(target, "marker")
        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), removed)
        self.assertEqual(self.output("ls-files", "--", relative), "")
        waiting_rows.move_to(self.checkout, target)
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), target)
        self.assertEqual(file.read_text(), SETTINGS.replace("amount=2", "amount=3").replace("limit=5", "limit=7"))
        self.assertFalse(waiting_rows.move_marker(self.checkout).exists())

    def test_recovery_keeps_a_setting_staged_after_the_marker_write(self) -> None:
        relative = "config/example.conf"
        file = self.checkout / relative
        head = self.output("rev-parse", "HEAD").strip()
        target = self.peer_change(relative, "amount=2", "amount=3")
        before = SETTINGS.replace("limit=5", "limit=6")
        _ = file.write_text(before)
        stopped = self.stop_move(target, "marker")
        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
        marker = waiting_rows.move_marker(self.checkout)
        self.assertTrue(marker.exists())
        staged = SETTINGS.replace("limit=5", "limit=8")
        _ = file.write_text(staged)
        self.run_git(self.checkout, "add", "--", relative)
        _ = file.write_text(before)

        waiting_rows.restore_live(self.checkout)

        self.assertFalse(marker.exists())
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), head)
        self.assertEqual(file.read_text(), before)
        self.assertEqual(self.output("show", f":{relative}"), staged)

    def test_recovery_keeps_a_nonoverlapping_staged_edit_after_git_changes_the_index(self) -> None:
        relative = "config/example.conf"
        file = self.checkout / relative
        head = self.output("rev-parse", "HEAD").strip()
        target = self.peer_change(relative, "amount=2", "amount=3")
        before = SETTINGS.replace("limit=5", "limit=6")
        _ = file.write_text(before)
        stopped = self.stop_move(target, "read-tree")
        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
        self.assertEqual(self.output("show", f":{relative}"), SETTINGS.replace("amount=2", "amount=3"))
        staged = SETTINGS.replace("limit=5", "limit=8")
        _ = file.write_text(staged)
        self.run_git(self.checkout, "add", "--", relative)
        _ = file.write_text(before)

        waiting_rows.restore_live(self.checkout)

        self.assertEqual(self.output("rev-parse", "HEAD").strip(), head)
        self.assertFalse(waiting_rows.move_marker(self.checkout).exists())
        self.assertEqual(file.read_text(), before)
        self.assertEqual(self.output("show", f":{relative}"), staged)

    def test_recovery_reports_an_overlapping_staged_edit_and_keeps_both_texts(self) -> None:
        relative = "config/example.conf"
        file = self.checkout / relative
        head = self.output("rev-parse", "HEAD").strip()
        target = self.peer_change(relative, "amount=2", "amount=3")
        before = SETTINGS.replace("limit=5", "limit=6")
        _ = file.write_text(before)
        stopped = self.stop_move(target, "read-tree")
        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
        marker = waiting_rows.move_marker(self.checkout)
        plan = marker.read_bytes()
        staged = before.replace("amount=2", "amount=8")
        _ = file.write_text(staged)
        self.run_git(self.checkout, "add", "--", relative)
        _ = file.write_text(before)
        errors = io.StringIO()

        with chdir(self.checkout), redirect_stderr(errors):
            self.assertEqual(waiting_rows.main(["fast-forward", target]), 1)

        self.assertEqual(errors.getvalue().splitlines(), [
            f"waiting_rows: {relative}: staged edit overlaps the interrupted move. "
            + f"Inspect it with git diff --cached -- {relative}",
        ])
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), head)
        self.assertEqual(marker.read_bytes(), plan)
        self.assertEqual(file.read_text(), before)
        self.assertEqual(self.output("show", f":{relative}"), staged)

    def test_recovery_keeps_a_matching_index_entry_without_a_recorded_write(self) -> None:
        relative = "config/example.conf"
        path = self.checkout / relative
        head = self.output("rev-parse", "HEAD")
        target = self.peer_change(relative, "amount=2", "amount=3")
        before = SETTINGS.replace("limit=5", "limit=6")
        _ = path.write_text(before)
        stopped = self.stop_move(target, "before-give")
        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
        marker = waiting_rows.move_marker(self.checkout)
        plan = marker.read_bytes()
        staged = SETTINGS.replace("amount=2", "amount=3")
        _ = path.write_text(staged)
        self.run_git(self.checkout, "add", "--", relative)
        _ = path.write_text(before)
        errors = io.StringIO()

        with chdir(self.checkout), redirect_stderr(errors):
            self.assertEqual(waiting_rows.main(["fast-forward", target]), 1)

        self.assertEqual(errors.getvalue().splitlines(), [
            f"waiting_rows: {relative}: the move did not record the index write. "
            + f"Inspect it with git diff --cached -- {relative}",
        ])
        self.assertEqual(marker.read_bytes(), plan)
        self.assertEqual(self.output("rev-parse", "HEAD"), head)
        self.assertEqual(self.output("show", f":{relative}"), staged)
        self.assertEqual(path.read_text(), before)

    def test_recovery_reverses_only_the_recorded_hunk_in_a_staged_file(self) -> None:
        relative = "config/example.conf"
        path = self.checkout / relative
        head = self.output("rev-parse", "HEAD")
        target = self.peer_change(relative, "amount=2", "amount=3")
        before = SETTINGS.replace("limit=5", "limit=6")
        _ = path.write_text(before)
        stopped = self.stop_move(target, "give")
        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
        given = SETTINGS.replace("amount=2", "amount=3")
        self.assertEqual(self.output("show", f":{relative}"), given)
        _ = path.write_text(given.replace("limit=5", "limit=8"))
        self.run_git(self.checkout, "add", "--", relative)
        _ = path.write_text(before)

        waiting_rows.restore_live(self.checkout)

        self.assertEqual(self.output("rev-parse", "HEAD"), head)
        self.assertEqual(self.output("show", f":{relative}"), SETTINGS.replace("limit=5", "limit=8"))
        self.assertEqual(path.read_text(), before)
        self.assertFalse(waiting_rows.move_marker(self.checkout).exists())

    def test_recovery_keeps_an_unstaged_edit_that_matches_the_planned_file(self) -> None:
        relative = "config/example.conf"
        path = self.checkout / relative
        head = self.output("rev-parse", "HEAD")
        target = self.peer_change(relative, "amount=2", "amount=3")
        before = SETTINGS.replace("limit=5", "limit=6")
        _ = path.write_text(before)
        stopped = self.stop_move(target, "give")
        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
        self.assertEqual(path.read_text(), before)
        marker = waiting_rows.move_marker(self.checkout)
        plan = marker.read_bytes()
        staged = self.output("show", f":{relative}")
        edited = before.replace("amount=2", "amount=3")
        _ = path.write_text(edited)
        errors = io.StringIO()

        with chdir(self.checkout), redirect_stderr(errors):
            self.assertEqual(waiting_rows.main(["fast-forward", target]), 1)

        self.assertEqual(errors.getvalue().splitlines(), [
            f"waiting_rows: {relative} changed after the move started. Inspect it with git diff HEAD -- {relative}",
        ])
        self.assertEqual(self.output("rev-parse", "HEAD"), head)
        self.assertEqual(marker.read_bytes(), plan)
        self.assertEqual(self.output("show", f":{relative}"), staged)
        self.assertEqual(path.read_text(), edited)

    def test_recovery_reports_the_command_when_an_overlap_is_also_in_the_worktree(self) -> None:
        relative = "config/example.conf"
        path = self.checkout / relative
        head = self.output("rev-parse", "HEAD")
        target = self.peer_change(relative, "amount=2", "amount=3")
        before = SETTINGS.replace("limit=5", "limit=6")
        _ = path.write_text(before)
        stopped = self.stop_move(target, "read-tree")
        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
        marker = waiting_rows.move_marker(self.checkout)
        plan = marker.read_bytes()
        edited = before.replace("amount=2", "amount=8")
        _ = path.write_text(edited)
        self.run_git(self.checkout, "add", "--", relative)
        errors = io.StringIO()

        with chdir(self.checkout), redirect_stderr(errors):
            self.assertEqual(waiting_rows.main(["fast-forward", target]), 1)

        self.assertEqual(errors.getvalue().splitlines(), [
            f"waiting_rows: {relative}: staged edit overlaps the interrupted move. "
            + f"Inspect it with git diff --cached -- {relative}",
        ])
        self.assertEqual(self.output("rev-parse", "HEAD"), head)
        self.assertEqual(marker.read_bytes(), plan)
        self.assertEqual(self.output("show", f":{relative}"), edited)
        self.assertEqual(path.read_text(), edited)

    def test_a_retry_reaches_the_target_with_the_separate_edit_still_staged(self) -> None:
        relative = "config/example.conf"
        path = self.checkout / relative
        head = self.output("rev-parse", "HEAD")
        target = self.peer_change(relative, "amount=2", "amount=3")
        stopped = self.stop_move(target, "marker")
        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
        staged = SETTINGS.replace("limit=5", "limit=8")
        _ = path.write_text(staged)
        self.run_git(self.checkout, "add", "--", relative)
        _ = path.write_text(SETTINGS)

        waiting_rows.restore_live(self.checkout)

        self.assertEqual(self.output("rev-parse", "HEAD"), head)
        self.assertEqual(self.output("show", f":{relative}"), staged)
        self.assertFalse(waiting_rows.move_marker(self.checkout).exists())

        waiting_rows.move_to(self.checkout, target, fast_forward=True)

        self.assertEqual(self.output("rev-parse", "HEAD").strip(), target)
        self.assertEqual(self.output("show", f":{relative}"), staged.replace("amount=2", "amount=3"))
        self.assertEqual(path.read_text(), SETTINGS.replace("amount=2", "amount=3"))
        self.assertFalse(waiting_rows.move_marker(self.checkout).exists())

    def test_a_save_validates_the_key_after_move_recovery(self) -> None:
        relative = "config/example.conf"
        target = self.peer_change(relative, "amount=2\n", "")
        stopped = self.stop_move(target, "read-tree")
        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
        validate = mock.Mock(wraps=live_settings.editable_setting)
        with mock.patch.object(live_settings, "editable_setting", validate):
            saved = live_settings.stage_save(live_settings.WaitingChange("example", "amount", "3", "fixture"))
        validate.assert_called_once_with("example", "amount", "3", accepted=False)
        self.assertEqual(saved, live_settings.StagedSave("2", 1))
        self.assertEqual((self.checkout / relative).read_text(), SETTINGS.replace("amount=2", "amount=3"))

    def test_a_queued_mac_pull_checks_ancestry_after_the_newer_pull(self) -> None:
        path = "config/example.conf"
        older = self.peer_change(path, "limit=5", "limit=7")
        newer = self.peer_change(path, "limit=7", "limit=8")
        flock = fcntl.flock

        def finish_newer_pull(descriptor: int, operation: int) -> None:
            if operation == fcntl.LOCK_EX:
                self.run_git(self.checkout, "merge", "--ff-only", newer)
            flock(descriptor, operation)

        errors = io.StringIO()
        with chdir(self.checkout), mock.patch.object(fcntl, "flock", finish_newer_pull), redirect_stderr(errors):
            self.assertEqual(waiting_rows.main(["fast-forward", older]), 1)
        self.assertIn("is not a fast-forward of HEAD", errors.getvalue())
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), newer)
        self.assertIn("limit=8", (self.checkout / path).read_text())

    def test_other_new_keys_refuse_the_move_and_change_nothing(self) -> None:
        path = "config/statusline.conf"
        _ = self.peer_change(path, STATUSLINE, "account.claude1=yellow\n")
        head, index = self.output("rev-parse", "HEAD"), (self.checkout / ".git/index").read_bytes()
        for added in ("account.claude2=#abcdef\n", "model.=#abcdef\n", "model.gpt-6.2-sol=blue\n",
                      "model.gpt-6.2-sol=#abcdef\n",
                      "model.sol=#abcdef\n", "model.unknown=#abcdef\n", "model.claude-fixture-1=#abcdef\n"):
            with self.subTest(added=added):
                text = STATUSLINE + added
                _ = (self.checkout / path).write_text(text)
                with self.assertRaisesRegex(OSError, "local edits other than setting values"):
                    waiting_rows.move_to(self.checkout, "origin/main")
                self.assertEqual(self.output("rev-parse", "HEAD"), head)
                self.assertEqual((self.checkout / ".git/index").read_bytes(), index)
                self.assertEqual((self.checkout / path).read_text(), text)

    def test_a_waiting_registry_row_stays_live_through_a_main_change_to_the_registry(self) -> None:
        self.edit("config/models.conf", "worker=codex:gpt-a:high", "worker=claude:opus:high")
        target = self.peer_change("config/models.conf", "worker.review=codex:gpt-a:high", "worker.review=codex:gpt-b:max")
        waiting_rows.move_to(self.checkout, "origin/main")
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), target)
        self.assertEqual((self.checkout / "config/models.conf").read_text(),
                         REGISTRY.replace("worker=codex:gpt-a:high", "worker=claude:opus:high").replace("worker.review=codex:gpt-a:high", "worker.review=codex:gpt-b:max"))
        self.assertEqual(self.output("diff", "--cached", "--name-only", "HEAD"), "")

    def test_a_failed_models_restore_finishes_on_a_same_tip_pull(self) -> None:
        relative = "config/models.conf"
        path = self.checkout / relative
        local = REGISTRY.replace("worker=codex:gpt-a:high", "worker=claude:opus:high")
        _ = path.write_text(local)
        target = self.peer_change(relative, "worker.review=codex:gpt-a:high", "worker.review=codex:gpt-b:max")

        def fail_restore(file: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if file == path:
                raise OSError("fixture models restore failed")
            write_text_atomic(file, text, new_file_mode=new_file_mode)

        with mock.patch.object(waiting_rows, "write_text_atomic", fail_restore):
            with self.assertRaisesRegex(OSError, "fixture models restore failed"):
                waiting_rows.move_to(self.checkout, target)
        self.assertEqual(self.output("rev-parse", "HEAD").strip(), target)
        self.assertEqual(path.read_text(), local)
        waiting_rows.move_to(self.checkout, target)
        self.assertEqual(path.read_text(), local.replace("worker.review=codex:gpt-a:high", "worker.review=codex:gpt-b:max"))
        self.assertFalse(waiting_rows.move_marker(self.checkout).exists())

    def test_a_local_edit_that_is_not_a_value_refuses_the_move_and_changes_nothing(self) -> None:
        self.edit("config/example.conf", "amount=2\n", "amount=3\n# a local note\n")
        _ = self.peer_change("config/example.conf", "limit=5", "limit=7")
        head, index = self.output("rev-parse", "HEAD"), (self.checkout / ".git/index").read_bytes()
        text = (self.checkout / "config/example.conf").read_text()
        with self.assertRaisesRegex(OSError, "local edits other than setting values"):
            waiting_rows.move_to(self.checkout, "origin/main")
        self.assertEqual(self.output("rev-parse", "HEAD"), head)
        self.assertEqual((self.checkout / ".git/index").read_bytes(), index)
        self.assertEqual((self.checkout / "config/example.conf").read_text(), text)

    def test_a_local_edit_outside_the_settings_refuses_the_move_and_keeps_the_waiting_row(self) -> None:
        _ = (self.checkout / "notes.txt").write_text("local\n")
        self.run_git(self.checkout, "add", "notes.txt")
        self.run_git(self.checkout, "commit", "-qm", "notes")
        self.run_git(self.checkout, "push", "-q", "origin", "HEAD:main")
        self.run_git(self.peer, "pull", "-q", "--ff-only")
        _ = self.peer_change("notes.txt", "local", "peer")
        self.edit("config/example.conf", "amount=2", "amount=3")
        self.edit("notes.txt", "local", "edited")
        head = self.output("rev-parse", "HEAD")
        with self.assertRaises(OSError):
            waiting_rows.move_to(self.checkout, "origin/main")
        self.assertEqual(self.output("rev-parse", "HEAD"), head)
        self.assertIn("amount=3", (self.checkout / "config/example.conf").read_text())
        self.assertEqual(self.output("diff", "--cached", "--name-only", "HEAD"), "")

    def test_the_mac_command_refuses_a_target_that_is_not_a_fast_forward(self) -> None:
        self.run_git(self.checkout, "commit", "-q", "--allow-empty", "-m", "local only")
        _ = self.peer_change("config/example.conf", "limit=5", "limit=7")
        head = self.output("rev-parse", "HEAD")
        done = subprocess.run(["python3", str(Path(waiting_rows.__file__)), "fast-forward", "origin/main"],
                              cwd=self.checkout, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
                              check=False)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("is not a fast-forward of HEAD", done.stderr)
        self.assertEqual(self.output("rev-parse", "HEAD"), head)


if __name__ == "__main__":
    _ = unittest.main()
