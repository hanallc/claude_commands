"""An approved value change is validated, committed alone, pushed and pulled or queued."""
from __future__ import annotations

from contextlib import chdir, redirect_stderr, redirect_stdout
import io
import os
import platform
from pathlib import Path
import fcntl
import shlex
import subprocess
import sys
import time
from typing import cast, override
import unittest
from unittest import mock

from scripts.lib import (
    atomic_file, conf, live_settings, mac_wake, main_publish, main_push_lock, models_registry, ssh_command, tune, waiting_rows,
)
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_main_publish import PublicationTestCase, pending_rows
from scripts.production import change_review, promotion, staff

SCRIPT = Path(__file__).with_name("tune.py")


def member(identity: str, kind: staff.Kind, name: str) -> staff.StaffRow:
    return staff.StaffRow(staff.StaffId(identity), kind, name, staff.StaffRoot(), current_session=staff.StaffId(identity))


DWIGHT = member("920b0a64-6eee-479e-8c07-e03e4dcd4ef6", "producer", "dwight")
BOB = member("2c1f7d2e-5a43-4a3e-9d0b-6f1f2b9e8c11", "producer", "bob")
MODELS = member("f5636030-6745-4ff4-aeda-4c2773d18da8", "unit", "models")
MEMBERS = staff.StaffSnapshot((DWIGHT, BOB, MODELS))
MAP_HEADER = "# Map a showrunner or unit to the producer it reports to.\n"
SECTIONED = """# Model settings for the agent launchers.

[roles]
# text: family:model:effort for one or both families
unit=claude:opus:medium
worker.review=codex:astra:xhigh, claude:opus:

[compact_windows]
# text: auto or a token count
unit=283800

[code_mode]
# Start each new Claude session of the role in Code Mode.
# one of: true, false
unit=false # each new unit

# one of: true, false
showrunner=false

[codex.agents]
gpt-6.2-sol=low,medium,high

[producer_creations]
"""


class TuneTests(PublicationTestCase):
    @override
    def setUp(self) -> None:
        # A terminal run has no agent session; a test that needs one sets it.
        self.repository.env.update({"CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": ""})
        (self.repository.home / ".claude").symlink_to(self.repository.checkout, target_is_directory=True)
        for name in ("basedpyright", "pytest", "cargo"):
            program = self.repository.programs / name
            _ = program.write_text('#!/bin/sh\nprintf test >> "$HOME/unexpected-check"\nexit 99\n')
            program.chmod(0o755)

    def use_online_mac(self) -> None:
        """Answer the Mac write and pull while Git publishes to the fixture origin."""
        reply = subprocess.CompletedProcess(["ssh"], 0, "rc=0\n", "")
        _ = self.enterContext(mock.patch.object(main_publish, "ssh", return_value=reply))

    def run_tune(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        """Run the tune command in this process with the command line's environment and folder.

        The locked-main test starts the script itself, so the command line start keeps its test.
        """
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.repository.env, clear=True), chdir(self.repository.checkout), \
                redirect_stdout(output), redirect_stderr(errors):
            status = tune.main(list(arguments))
        return subprocess.CompletedProcess([str(SCRIPT), *arguments], status, output.getvalue(), errors.getvalue())

    def publish(self) -> subprocess.CompletedProcess[str]:
        """Publish the waiting rows the way the next merge or the notes timer does after a Save."""
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.repository.env, clear=True), redirect_stdout(output):
            try:
                lines = live_settings.publish(self.repository.checkout, wait=True) or []
            except (main_publish.Refusal, OSError) as error:
                return subprocess.CompletedProcess(["publish"], 2, output.getvalue(),
                                                   f"publish: {' '.join(str(error).split())}\n")
        return subprocess.CompletedProcess(["publish"], 0, output.getvalue() + "".join(f"{line}\n" for line in lines), "")

    def save_then_publish(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        """Run the tune command, then publish its waiting row as the next merge or the notes timer does."""
        saved = self.run_tune(*arguments)
        if saved.returncode:
            return saved
        published = self.publish()
        return subprocess.CompletedProcess([str(SCRIPT), *arguments], published.returncode, saved.stdout + published.stdout,
                                           saved.stderr + published.stderr)

    def snapshot(self) -> tuple[str, str, str, bytes, int, bytes]:
        repo = self.repository
        return (
            repo.head(), repo.remote_tip(), repo.git(repo.checkout, "status", "--porcelain=v1"),
            repo.config.read_bytes(), repo.config.stat().st_mtime_ns,
            (repo.checkout / ".git/index").read_bytes(),
        )

    def test_invalid_file_key_value_or_empty_approval_refuses_without_changing_anything(self) -> None:
        repo = self.repository
        _ = repo.config.write_text(repo.config.read_text() + "\n# Label\nlabel=main\n")
        _ = repo.git(repo.checkout, "commit", "-qam", "Add the label fixture")
        _ = repo.git(repo.checkout, "push", "-q", "origin", "main")
        cases = (
            ("missing", "amount", "3", "valid reason", "approved"),
            ("example", "missing", "3", "valid reason", "approved"),
            ("example", "AMOUNT", "3", "valid reason", "approved"),
            ("example", "amount", "0", "valid reason", "approved"),
            ("example", "amount", "11", "valid reason", "approved"),
            ("example", "amount", "bad", "valid reason", "approved"),
            ("example", "mode", "unknown", "valid reason", "approved"),
            ("example", "mode", "fast # comment", "valid reason", "approved"),
            ("example", "mode", "fast\t# comment", "valid reason", "approved"),
            ("example", "mode", " fast", "valid reason", "approved"),
            ("example", "amount", "3", "", "approved"),
            ("example", "amount", "3", "   ", "approved"),
            ("example", "amount", "3", "valid reason", ""),
            ("example", "amount", "3", "valid reason", "   "),
            ("example", "label", "main\u2028[extra]", "valid reason", "approved"),
        )
        for file, key, value, why, approval in cases:
            with self.subTest(file=file, key=key, value=value, why=why, approval=approval):
                before = self.snapshot()
                result = self.run_tune(file, key, value, "--why", why, "--user-words", approval)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                if key == "AMOUNT":
                    self.assertEqual(result.stderr, "tune: configuration key 'AMOUNT' must be lower case\n")
                self.assertEqual(self.snapshot(), before)
                self.assertFalse(self.repository.ssh_log.exists())
                self.assertFalse((self.repository.root / "state").exists())

    def test_approved_change_waits_then_its_publication_commits_only_its_file_and_pulls_mac(self) -> None:
        repo = self.repository
        before = repo.config.read_text()
        head, remote = repo.head(), repo.remote_tip()
        _ = (repo.checkout / "other.txt").write_text("unrelated staged edit\n")
        _ = repo.git(repo.checkout, "add", "other.txt")
        result = self.run_tune("example", "amount", "3", "--why", "Keep builds responsive",
                               "--user-words", "yes set it to 3")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("main: waiting; the next merge or the notes timer adds this row", result.stdout)
        self.assertEqual((repo.head(), repo.remote_tip()), (head, remote))
        self.assertIn("amount=3", repo.config.read_text())
        self.assertNotIn("git fetch -q --no-write-fetch-head", repo.ssh_log.read_text())
        self.assertEqual([change.value for change in self.waiting()], ["3"])
        published = self.publish()
        self.assertEqual(published.returncode, 0, published.stdout + published.stderr)
        self.assertEqual(repo.config.read_text(), before.replace("amount=2", "amount=3"))
        self.assertEqual(repo.git(repo.checkout, "log", "-1", "--format=%s"), "tune(example): amount 2 -> 3")
        message = repo.git(repo.checkout, "log", "-1", "--format=%B")
        self.assertIn("\nKeep builds responsive\n", message)
        self.assertIn("User-Approved: yes set it to 3", message)
        self.assertIn(f"Changed-By: {tune.AT_A_TERMINAL}", message)
        self.assertEqual(repo.git(repo.checkout, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"),
                         "config/example.conf\nconfig/settings-orders.json")
        self.assertEqual(repo.git(repo.checkout, "diff", "--cached", "--name-only"), "other.txt")
        self.assertEqual(repo.remote_tip(), repo.head())
        self.assertIn("git fetch -q --no-write-fetch-head", repo.ssh_log.read_text())
        self.assertIn(str(repo.checkout), repo.ssh_log.read_text())
        self.assertFalse((repo.root / "state/mac.json").exists())
        self.assertFalse((repo.home / "unexpected-check").exists())

    def test_approved_change_publishes_a_pending_installed_zone_commit_before_pulling_the_mac(self) -> None:
        repo = self.repository
        zone_file = repo.checkout / "config/user_zone.conf"
        _ = zone_file.write_text("zone=America/Curacao\n")
        _ = repo.git(repo.checkout, "add", "config/user_zone.conf")
        _ = repo.git(repo.checkout, "commit", "-qm", "user zone: America/Curacao (AST)")
        zone_commit = repo.head()
        self.assertNotEqual(zone_commit, repo.remote_tip())

        result = self.save_then_publish("example", "amount", "3", "--why", "Approved tuning",
                               "--user-words", "yes")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(repo.remote_tip(), repo.head())
        self.assertEqual(repo.git(repo.origin, "rev-parse", "main^"), zone_commit)
        self.assertEqual(repo.git(repo.origin, "show", "main:config/user_zone.conf"),
                         "zone=America/Curacao")
        self.assertIn("amount=3", repo.git(repo.origin, "show", "main:config/example.conf"))
        self.assertIn("git fetch -q --no-write-fetch-head", repo.ssh_log.read_text())
        self.assertFalse((repo.root / "state/mac.json").exists())

    def test_two_hex_color_saves_publish_each_value_and_keep_the_comment(self) -> None:
        self.use_online_mac()
        repo = self.repository
        color_file = repo.config.with_name("statusline.conf")
        _ = color_file.write_text("account.claude1=brown # account color\n")
        _ = repo.git(repo.checkout, "add", "config/statusline.conf")
        _ = repo.git(repo.checkout, "commit", "-qm", "account color fixture")
        _ = repo.git(repo.checkout, "push", "-q", "origin", "main")
        previous_value = "brown"
        for value in ("#123456", "#abcdef"):
            with self.subTest(value=value):
                previous_commit = repo.head()
                result = self.save_then_publish("statusline", "account.claude1", value, "--why", "Chosen account color",
                                       "--user-words", f"Save claude1 color {value}")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                expected = f"account.claude1={value} # account color\n"
                self.assertEqual(color_file.read_text(), expected)
                self.assertNotEqual(repo.head(), previous_commit)
                self.assertEqual(repo.git(repo.checkout, "rev-parse", "HEAD^"), previous_commit)
                self.assertEqual(repo.remote_tip(), repo.head())
                self.assertEqual(repo.git(repo.origin, "show", "main:config/statusline.conf"), expected.strip())
                self.assertEqual(repo.git(repo.checkout, "status", "--porcelain=v1"), "")
                self.assertEqual(repo.git(repo.checkout, "log", "-1", "--format=%s"),
                                 f"tune(statusline): account.claude1 {previous_value} -> {value}")
                previous_value = value

    def test_only_a_missing_model_color_can_be_added_and_published(self) -> None:
        repo = self.repository
        color_file = repo.config.with_name("statusline.conf")
        original = "account.claude1=brown # account color"
        _ = color_file.write_text(original)
        _ = repo.git(repo.checkout, "add", "config/statusline.conf")
        _ = repo.git(repo.checkout, "commit", "-qm", "color fixture")
        _ = repo.git(repo.checkout, "push", "-q", "origin", "main")
        key = "model.gpt-6.2-sol"
        value = "#304050"
        approval = ("--why", "Chosen model color", "--user-words", "Save the model color")
        baseline = self.snapshot()
        for stem, refused_key, refused_value in (
            ("statusline", "account.codex1", value),
            ("example", key, value),
            ("statusline", "model.", value),
            ("statusline", "model.sol", value),
            ("statusline", "model.unknown", value),
            ("statusline", "model.gpt-999-fixture", value),
            ("statusline", key, "blue"),
        ):
            with self.subTest(stem=stem, key=refused_key, value=refused_value):
                result = self.run_tune(stem, refused_key, refused_value, *approval)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(color_file.read_text(), original)
                self.assertEqual(self.snapshot(), baseline)
                self.assertFalse(repo.ssh_log.exists())
        result = self.save_then_publish("statusline", key, value, *approval)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        expected = f"{original}\n{key}={value}\n"
        self.assertEqual(color_file.read_text(), expected)
        self.assertEqual(repo.git(repo.origin, "show", "main:config/statusline.conf"), expected.strip())
        self.assertIn(shlex.join(["statusline", key, value]), repo.ssh_log.read_text())
        self.assertEqual(self.waiting(), [])

    def test_an_override_added_after_save_does_not_block_model_color_publication(self) -> None:
        self.use_online_mac()
        repo = self.repository
        config = repo.config.parent
        colors = "config/statusline.conf"
        models = config / "models.conf"
        _ = models.write_text("[codex.agents]\ngpt-6.2-sol=high\n")
        _ = (config / "machines.conf").write_text("aliases=mac\n")
        base = "account.claude1=brown\n"
        _ = (repo.checkout / colors).write_text(base)
        _ = repo.git(repo.checkout, "add", colors)
        _ = repo.git(repo.checkout, "commit", "-qm", "color fixture")
        _ = repo.git(repo.checkout, "push", "-q", "origin", "main")
        peer = repo.root / "peer"
        _ = repo.git(repo.root, "clone", "-q", "-b", "main", str(repo.origin), str(peer))
        key, value = "model.gpt-6.2-sol", "#304050"
        override = f"{key}.mac=#506070\n"
        with mock.patch.dict(os.environ, {**repo.env, "CONF_DIR": str(models.parent)}, clear=True):
            saved = live_settings.stage_save(live_settings.WaitingChange(
                "statusline", key, value, "tune(statusline): save model color"))
            assert isinstance(saved, live_settings.StagedSave)
            self.assertEqual(saved.replaced_value, "")
            _ = live_settings.write_mac("statusline", key, value, order=saved.order)
            _ = live_settings.stage_save(live_settings.WaitingChange("example", "amount", "3", "tune(example): save amount"))
            _ = (peer / colors).write_text(base + override)
            _ = repo.git(peer, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                         "commit", "-qam", "Add the Mac model color")
            _ = repo.git(peer, "push", "-q", "origin", "main")
            self.assertEqual(live_settings.publish(repo.checkout, wait=True), ["main: pushed", "mac: pulled"])

        expected = base + override + f"{key}={value}\n"
        self.assertEqual((repo.checkout / colors).read_text(), expected)
        self.assertEqual(repo.git(repo.origin, "show", f"main:{colors}"), expected.rstrip("\n"))
        self.assertIn("amount=3", repo.git(repo.origin, "show", "main:config/example.conf"))
        self.assertEqual(self.waiting(), [])

    def test_dotted_model_colors_can_be_saved_in_either_order(self) -> None:
        repo = self.repository
        config = repo.config.parent
        models = config / "models.conf"
        _ = models.write_text("[codex.agents]\ngpt-6.2-sol=high\ngpt-6.2-sol.preview=high\n")
        colors = config / "statusline.conf"
        keys = ("model.gpt-6.2-sol", "model.gpt-6.2-sol.preview")
        with mock.patch.dict(os.environ, {**repo.env, "CONF_DIR": str(config)}, clear=True):
            for order in (keys, keys[::-1]):
                with self.subTest(order=order):
                    _ = colors.write_text("")
                    for key in order:
                        self.assertEqual(live_settings.write_live("statusline", key, "#304050"), "")
                    for key in order:
                        self.assertEqual(live_settings.write_live("statusline", key, "#506070"), "#304050")
                    self.assertEqual(colors.read_text(), "".join(f"{key}=#506070\n" for key in order))

    def test_save_refuses_a_catalog_model_with_a_known_host_suffix(self) -> None:
        repo = self.repository
        config = repo.config.parent
        _ = (config / "machines.conf").write_text("aliases=natedev\n")
        _ = (config / "models.conf").write_text("[codex.agents]\ngpt-6.2-sol.natedev=high\n")
        colors = config / "statusline.conf"
        original = "model.gpt-6.2-sol=#304050\n"
        _ = colors.write_text(original)
        result = self.run_tune("statusline", "model.gpt-6.2-sol.natedev", "#506070",
                               "--why", "Chosen model color", "--user-words", "Save the color")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(".natedev is a host override", result.stderr)
        self.assertEqual(colors.read_text(), original)
        self.assertFalse(repo.ssh_log.exists())
        _ = colors.write_text(original + "model.gpt-6.2-sol.natedev=#506070\n")
        with mock.patch("socket.gethostname", return_value="natedev"):
            self.assertEqual(conf.effective_line(colors, "model.gpt-6.2-sol"), (1, "#506070"))

    def test_the_mac_fast_forward_keeps_new_model_colors_live(self) -> None:
        self.use_online_mac()
        repo = self.repository
        relative = Path("config/statusline.conf")
        original = "account.claude1=brown\n"
        _ = (repo.checkout / relative).write_text(original)
        _ = repo.git(repo.checkout, "add", str(relative))
        _ = repo.git(repo.checkout, "commit", "-qm", "color fixture")
        _ = repo.git(repo.checkout, "push", "-q", "origin", "main")
        mac = repo.root / "mac"
        _ = repo.git(repo.root, "clone", "-q", "--branch", "main", str(repo.origin), str(mac))
        key, value = "model.gpt-6.2-sol", "#304050"
        pending_key, pending_value = "model.gpt-6.2-astra", "#506070"
        mac_catalog = mac / "config/models.conf"
        _ = mac_catalog.write_text("[codex.agents]\ngpt-6.2-sol=high\ngpt-6.2-astra=high\n")
        mac_env = {**repo.env, "CONF_DIR": str(mac_catalog.parent),
                   "XDG_STATE_HOME": str(mac / "state")}
        with mock.patch.dict(os.environ, mac_env, clear=True):
            self.assertEqual(live_settings.main(["statusline", key, value]), 0)
            self.assertEqual(live_settings.main(["statusline", pending_key, pending_value]), 0)
        result = self.save_then_publish("statusline", key, value, "--why", "Chosen model color", "--user-words", "Save the color")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        _ = repo.git(mac, "fetch", "-q", "origin", "main")
        _ = mac_catalog.write_text("[codex.agents]\n")
        with mock.patch.dict(os.environ, mac_env, clear=True):
            self.assertFalse(waiting_rows.model_color_key("statusline", key))
            self.assertFalse(waiting_rows.model_color_key("statusline", pending_key))
            waiting_rows.move_to(mac, "origin/main")
            with pending_rows() as changes:
                self.assertEqual([(change.key, change.publish_on_main) for change in changes], [(pending_key, False)])
        self.assertEqual(repo.git(mac, "rev-parse", "HEAD"), repo.remote_tip())
        self.assertEqual((mac / relative).read_text(), f"{original}{key}={value}\n{pending_key}={pending_value}\n")

    def commit_producer_map(self) -> Path:
        repo = self.repository
        rows = repo.config.with_name("producer_map.conf")
        _ = rows.write_text(MAP_HEADER)
        _ = repo.git(repo.checkout, "add", "config/producer_map.conf")
        _ = repo.git(repo.checkout, "commit", "-qm", "producer map fixture")
        _ = repo.git(repo.checkout, "push", "-q", "origin", "main")
        return rows

    def test_only_a_staff_row_can_be_added_to_the_producer_map(self) -> None:
        repo = self.repository
        rows = self.commit_producer_map()
        baseline = self.snapshot()
        with (mock.patch.dict(os.environ, repo.env, clear=True),
                mock.patch.object(staff, "snapshot", return_value=MEMBERS)):
            for stem, key, value in (
                ("producer_map", DWIGHT.id, BOB.id),
                ("producer_map", "models", BOB.id),
                ("producer_map", MODELS.id, MODELS.id),
                ("producer_map", MODELS.id, "bob"),
                ("example", MODELS.id, BOB.id),
            ):
                with self.subTest(stem=stem, key=key, value=value), self.assertRaises(conf.Unusable):
                    _ = live_settings.stage_save(live_settings.WaitingChange(stem, key, value, "refused"))
                self.assertEqual(rows.read_text(), MAP_HEADER)
                self.assertEqual(self.snapshot(), baseline)
        self.assertEqual(self.waiting(), [])

    def test_a_producer_map_row_is_live_and_on_main_with_no_name_comment(self) -> None:
        repo = self.repository
        rows = self.commit_producer_map()
        peer = repo.root / "peer"
        _ = repo.git(repo.root, "clone", "-q", "-b", "main", str(repo.origin), str(peer))
        with (mock.patch.dict(os.environ, repo.env, clear=True),
                mock.patch.object(staff, "snapshot", return_value=MEMBERS)):
            saved = live_settings.stage_save(live_settings.WaitingChange(
                "producer_map", MODELS.id, BOB.id, "tune(producer_map): models reports to bob"))
            assert isinstance(saved, live_settings.StagedSave)
            self.assertEqual(saved.replaced_value, "")
            self.assertEqual(rows.read_text(), f"{MAP_HEADER}{MODELS.id} = {BOB.id}\n")
            self.assertTrue(live_settings.write_mac("producer_map", MODELS.id, BOB.id, order=saved.order))
            # An unrelated commit reaches main first; the waiting row stays live across the pull.
            _ = (peer / "other.txt").write_text("peer\n")
            _ = repo.git(peer, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                         "commit", "-qam", "Peer change")
            _ = repo.git(peer, "push", "-q", "origin", "main")
            self.assertEqual(live_settings.publish(repo.checkout, wait=True), ["main: pushed", "mac: pulled"])
            remapped = live_settings.stage_save(live_settings.WaitingChange(
                "producer_map", MODELS.id, DWIGHT.id, "tune(producer_map): models reports to dwight"))
            assert isinstance(remapped, live_settings.StagedSave)
            self.assertEqual(remapped.replaced_value, BOB.id)
            self.assertEqual(live_settings.publish(repo.checkout, wait=True), ["main: pushed", "mac: pulled"])
        self.assertIn(shlex.join([live_settings.CHECKED_ON_NATEDEV, "producer_map", MODELS.id, BOB.id]),
                      repo.ssh_log.read_text())
        expected = f"{MAP_HEADER}{MODELS.id} = {DWIGHT.id}\n"
        self.assertEqual(rows.read_text(), expected)
        self.assertEqual(repo.git(repo.origin, "show", "main:config/producer_map.conf"), expected.rstrip("\n"))
        self.assertEqual(repo.git(repo.origin, "show", "main:other.txt"), "peer")
        self.assertEqual(self.waiting(), [])

    def test_the_mac_writes_a_row_that_natedev_checked(self) -> None:
        repo = self.repository
        rows = self.commit_producer_map()
        with (mock.patch.dict(os.environ, {**repo.env, live_settings.SAVE_ORDER_ENV: "1"}, clear=True),
                mock.patch("platform.system", return_value="Darwin"),
                mock.patch.object(staff, "snapshot", side_effect=AssertionError("the Mac reads no staff record"))):
            self.assertEqual(live_settings.main([live_settings.CHECKED_ON_NATEDEV, "producer_map", MODELS.id, BOB.id]), 0)
        self.assertEqual(rows.read_text(), f"{MAP_HEADER}{MODELS.id} = {BOB.id}\n")

    def test_natedev_checks_a_row_even_with_the_mac_flag(self) -> None:
        repo = self.repository
        rows = self.commit_producer_map()
        errors = io.StringIO()
        with (mock.patch.dict(os.environ, repo.env, clear=True), mock.patch("platform.system", return_value="Linux"),
                mock.patch.object(staff, "snapshot", return_value=MEMBERS), redirect_stderr(errors)):
            self.assertEqual(live_settings.main([live_settings.CHECKED_ON_NATEDEV, "producer_map", DWIGHT.id, BOB.id]), 1)
            self.assertEqual(rows.read_text(), MAP_HEADER)
            self.assertEqual(live_settings.main([live_settings.CHECKED_ON_NATEDEV, "producer_map", MODELS.id, BOB.id]), 0)
        self.assertIn("not the staff id of an active showrunner or unit", errors.getvalue())
        self.assertEqual(rows.read_text(), f"{MAP_HEADER}{MODELS.id} = {BOB.id}\n")

    def test_a_waiting_remap_drops_the_old_name_comment_and_stays_across_a_pull(self) -> None:
        self.use_online_mac()
        repo = self.repository
        rows = self.commit_producer_map()
        published = f"{MAP_HEADER}{MODELS.id} = {BOB.id}  # models = bob\n"
        _ = rows.write_text(published)
        _ = repo.git(repo.checkout, "commit", "-qam", "Map models to bob")
        _ = repo.git(repo.checkout, "push", "-q", "origin", "main")
        peer = repo.root / "peer"
        _ = repo.git(repo.root, "clone", "-q", "-b", "main", str(repo.origin), str(peer))
        remapped = f"{MAP_HEADER}{MODELS.id} = {DWIGHT.id}\n"
        with (mock.patch.dict(os.environ, repo.env, clear=True),
                mock.patch.object(staff, "snapshot", return_value=MEMBERS)):
            saved = live_settings.stage_save(live_settings.WaitingChange(
                "producer_map", MODELS.id, DWIGHT.id, "tune(producer_map): models reports to dwight"))
            assert isinstance(saved, live_settings.StagedSave)
            _ = (peer / "other.txt").write_text("peer\n")
            _ = repo.git(peer, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                         "commit", "-qam", "Peer change")
            _ = repo.git(peer, "push", "-q", "origin", "main")
            _ = repo.git(repo.checkout, "fetch", "-q", "origin", "main")
            waiting_rows.move_to(repo.checkout, "origin/main")
            self.assertEqual(rows.read_text(), remapped)
            self.assertEqual(repo.git(repo.checkout, "show", "HEAD:other.txt"), "peer")
            self.assertEqual(live_settings.publish(repo.checkout, wait=True), ["main: pushed", "mac: pulled"])
        self.assertEqual(rows.read_text(), remapped)
        self.assertEqual(repo.git(repo.origin, "show", "main:config/producer_map.conf"), remapped.rstrip("\n"))
        self.assertEqual(self.waiting(), [])

    def test_an_intermediate_pull_keeps_the_newer_live_save_and_its_receipt(self) -> None:
        repo = self.repository
        mac = repo.root / "mac"
        _ = repo.git(repo.root, "clone", "-q", "--branch", "main", str(repo.origin), str(mac))
        mac_env = {**repo.env, "CONF_DIR": str(mac / "config"), "XDG_STATE_HOME": str(mac / "state")}
        for value in ("3", "4"):
            result = self.save_then_publish("example", "amount", value, "--why", "Approved tuning", "--user-words", "yes")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        _ = repo.git(mac, "fetch", "-q", "origin", "main")
        sends = [shlex.split(line) for line in repo.ssh_log.read_text().splitlines() if "live_settings.py" in line]
        self.assertEqual(len(sends), 2)
        with mock.patch.dict(os.environ, mac_env, clear=True):
            for command in sends:
                environment = dict(word.split("=", 1) for word in command[:-5] if "=" in word)
                with mock.patch.dict(os.environ, environment):
                    self.assertEqual(live_settings.main(command[-3:]), 0)
            waiting_rows.move_to(mac, "origin/main^")
            self.assertIn("amount=4", (mac / "config/example.conf").read_text())
            with pending_rows() as changes:
                self.assertEqual([change.value for change in changes], ["4"])
            waiting_rows.move_to(mac, "origin/main")
            with pending_rows() as changes:
                self.assertEqual(changes, [])
        self.assertIn("amount=4", (mac / "config/example.conf").read_text())

    def test_a_return_to_the_committed_value_replaces_an_older_save_on_the_mac(self) -> None:
        self.use_online_mac()
        repo = self.repository
        mac = repo.root / "mac"
        _ = repo.git(repo.root, "clone", "-q", "--branch", "main", str(repo.origin), str(mac))
        mac_env = {**repo.env, "CONF_DIR": str(mac / "config"), "XDG_STATE_HOME": str(mac / "state")}
        args = ("--why", "Approved tuning", "--user-words", "yes")
        original = repo.head()
        with mock.patch.dict(os.environ, repo.env, clear=True):
            saved = live_settings.stage_save(live_settings.WaitingChange(
                "example", "amount", "3", "tune(example): amount 2 -> 3"))
            assert isinstance(saved, live_settings.StagedSave)
            first = saved.replaced_value
        self.assertEqual(first, "2")
        self.assertEqual(repo.head(), original)
        second = self.save_then_publish("example", "amount", "2", *args)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(repo.git(repo.checkout, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"),
                         waiting_rows.ORDER_PATH)
        _ = repo.git(mac, "fetch", "-q", "origin", "main")
        with mock.patch.dict(os.environ, mac_env, clear=True):
            with mock.patch.dict(os.environ, {"LIVE_SETTINGS_SAVE_ORDER": "1"}):
                self.assertEqual(live_settings.main(["example", "amount", "3"]), 0)
            waiting_rows.move_to(mac, "origin/main", fast_forward=True)
            with pending_rows() as changes:
                self.assertEqual(changes, [])
            self.assertIn("amount=2", (mac / "config/example.conf").read_text())
            with mock.patch.dict(os.environ, {"LIVE_SETTINGS_SAVE_ORDER": "1"}):
                self.assertEqual(live_settings.main(["example", "amount", "3"]), 0)
            self.assertIn("amount=2", (mac / "config/example.conf").read_text())
            with pending_rows() as changes:
                self.assertEqual(changes, [])

    def test_tune_checks_the_value_after_the_locked_restore(self) -> None:
        self.use_online_mac()
        repo = self.repository
        args = ["example", "amount", "2", "--why", "Approved tuning", "--user-words", "yes"]
        with mock.patch.dict(os.environ, repo.env, clear=True), redirect_stdout(io.StringIO()) as output:
            with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
                self.assertTrue(pending.accept("example", "amount", waiting_rows.AcceptedSave(1, "3")))
                pending.save()
            self.assertIn("amount=2", repo.config.read_text())
            self.assertEqual(tune.main(args), 0, output.getvalue())
            _ = live_settings.publish(repo.checkout, wait=True)
        self.assertIn("live now: amount=2", output.getvalue())
        self.assertIn("amount=2", repo.config.read_text())
        self.assertEqual(repo.git(repo.checkout, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"),
                         waiting_rows.ORDER_PATH)

    def test_a_save_after_the_clock_steps_back_has_a_greater_order(self) -> None:
        self.use_online_mac()
        repo = self.repository
        args = ("--why", "Approved tuning", "--user-words", "yes")
        with mock.patch.dict(os.environ, repo.env, clear=True), redirect_stdout(io.StringIO()) as output:
            for clock, value in ((400, "3"), (200, "4")):
                with mock.patch.object(time, "time_ns", return_value=clock):
                    self.assertEqual(tune.main(["example", "amount", value, *args]), 0, output.getvalue())
                _ = live_settings.publish(repo.checkout, wait=True)
                orders = waiting_rows.published_orders(repo.checkout, "HEAD")
                self.assertEqual(orders["example"]["amount"], int(value) - 2)
                self.assertEqual(self.waiting(), [])

    def test_already_set_value_prints_one_line_without_a_write(self) -> None:
        before = self.snapshot()
        result = self.run_tune("example", "amount", "2", "--why", "Already approved", "--user-words", "yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "already amount=2\n")
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.repository.ssh_log.exists())

    def waiting(self) -> list[live_settings.WaitingChange]:
        with mock.patch.dict(os.environ, self.repository.env, clear=True), pending_rows() as journal:
            return list(journal)

    def test_the_same_save_can_publish_after_the_journal_write_fails(self) -> None:
        self.use_online_mac()
        repo = self.repository
        args = ["example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes"]
        errors = io.StringIO()
        with mock.patch.dict(os.environ, repo.env, clear=True), redirect_stderr(errors), \
                mock.patch.object(waiting_rows, "write_text_atomic", side_effect=OSError("journal write failed")):
            self.assertEqual(tune.main(args), 2)
        self.assertIn("journal write failed", errors.getvalue())
        self.assertEqual(self.waiting(), [])
        self.assertIn("amount=2", repo.config.read_text())

        retry = self.save_then_publish(*args)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertIn("amount=3", repo.git(repo.origin, "show", "main:config/example.conf"))
        self.assertEqual(self.waiting(), [])

    def test_a_save_of_several_keys_changes_all_or_none(self) -> None:
        self.use_online_mac()
        repo = self.repository
        before = repo.config.read_text()
        after = before.replace("amount=2", "amount=3").replace("mode=fast", "mode=slow")

        def save(mode: str = "slow") -> live_settings.StagedSaves | live_settings.UnchangedSave:
            return live_settings.stage_saves("example", [
                live_settings.WaitingChange("example", key, value, f"tune(example): {key} to {value}")
                for key, value in (("amount", "3"), ("mode", mode))])

        def restore() -> None:
            with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
                pending.restore(repo.checkout, "HEAD")

        with mock.patch.dict(os.environ, repo.env, clear=True):
            with self.assertRaises(conf.Unusable):
                _ = save("unknown")
            for writer in (live_settings, waiting_rows):
                with (self.subTest(failure=writer.__name__), self.assertRaisesRegex(OSError, "disk full"),
                        mock.patch.object(writer, "write_text_atomic", side_effect=OSError("disk full"))):
                    _ = save()
                restore()
                self.assertEqual(repo.config.read_text(), before)
                self.assertEqual(self.waiting(), [])
            # The journal replaces its file, but the flush of its folder fails. The earlier journal returns.
            with (mock.patch.object(atomic_file, "sync_folder", side_effect=[OSError("flush failed"), None]) as flush,
                    self.assertRaisesRegex(atomic_file.AtomicDurabilityUnconfirmed, "flush failed")):
                _ = save()
            self.assertEqual(flush.call_count, 2)
            restore()
            self.assertEqual(repo.config.read_text(), before)
            self.assertEqual(self.waiting(), [])
            # The earlier journal cannot return. The first error stays visible.
            with (mock.patch.object(waiting_rows, "write_text_atomic", side_effect=[
                        atomic_file.AtomicDurabilityUnconfirmed("flush failed"), OSError("disk full")]) as journal_write,
                    self.assertRaisesRegex(atomic_file.AtomicDurabilityUnconfirmed, "flush failed")):
                _ = save()
            self.assertEqual(journal_write.call_count, 2)
            # The file write fails, and then the earlier journal cannot return. The first error stays visible.
            with (mock.patch.object(waiting_rows, "write_text_atomic",
                                    side_effect=[None, OSError("journal write failed")]) as journal_write,
                    mock.patch.object(live_settings, "write_text_atomic", side_effect=OSError("disk full")) as file_write,
                    self.assertRaisesRegex(OSError, "disk full")):
                _ = save()
            self.assertEqual((journal_write.call_count, file_write.call_count), (2, 1))
            # A stop between the journal write and the file write: the next restore applies both values.
            with (self.assertRaises(KeyboardInterrupt),
                    mock.patch.object(live_settings, "write_text_atomic", side_effect=KeyboardInterrupt)):
                _ = save()
            self.assertEqual(repo.config.read_text(), before)
            restore()
            self.assertEqual(repo.config.read_text(), after)
            self.assertIsInstance(save(), live_settings.UnchangedSave)
            self.assertEqual([change.save_order for change in self.waiting()], [1, 1])
            head = repo.head()
            self.assertEqual(live_settings.publish(repo.checkout, wait=True), ["main: pushed", "mac: pulled"])
        self.assertEqual(repo.git(repo.origin, "show", "main:config/example.conf"), after.rstrip("\n"))
        self.assertEqual(repo.git(repo.checkout, "log", "--reverse", "--format=%s", f"{head}..HEAD"),
                         "tune(example): amount to 3\ntune(example): mode to slow")
        self.assertEqual(self.waiting(), [])

    def test_the_mac_writes_all_values_of_a_save_or_none(self) -> None:
        repo = self.repository
        before = repo.config.read_text()

        def write(order: int, *rows: str) -> int:
            with mock.patch.dict(os.environ, {live_settings.SAVE_ORDER_ENV: str(order)}), redirect_stderr(io.StringIO()):
                return live_settings.main(["example", *rows])

        with mock.patch.dict(os.environ, repo.env, clear=True):
            self.assertEqual(live_settings.write_mac_values("example", {"amount": "3", "mode": "slow"}, order=1),
                             "mac: live now: amount=3 mode=slow")
            self.assertIn(shlex.join(["example", "amount", "3", "mode", "slow"]), repo.ssh_log.read_text())
            self.assertEqual(write(1, "amount", "3", "mode"), 2)
            self.assertEqual(write(1, "amount", "3", "mode", "unknown"), 1)
            with mock.patch.object(live_settings, "write_text_atomic", side_effect=OSError("disk full")):
                self.assertEqual(write(1, "amount", "3", "mode", "slow"), 1)
            with mock.patch.object(atomic_file, "sync_folder", side_effect=[OSError("flush failed"), None]) as flush:
                self.assertEqual(write(1, "amount", "3", "mode", "slow"), 1)
            self.assertEqual(flush.call_count, 2)
            # This refused write first restores the journal, which has no row of the failed writes.
            self.assertEqual(write(1, "amount", "3", "mode", "unknown"), 1)
            self.assertEqual(repo.config.read_text(), before)
            self.assertEqual(write(1, "amount", "3", "mode", "slow"), 0)
            self.assertEqual(repo.config.read_text(), before.replace("amount=2", "amount=3").replace("mode=fast", "mode=slow"))
            # A newer Save of one key stays. The other key gets its value.
            self.assertEqual(write(3, "amount", "4"), 0)
            self.assertEqual(write(2, "amount", "5", "mode", "fast"), 0)
            self.assertEqual(repo.config.read_text(), before.replace("amount=2", "amount=4"))

    def test_a_mac_write_that_fails_behind_an_ssh_exit_of_zero_is_not_live(self) -> None:
        for output, error, reason in (("\nrc=2\n", "live_settings: no key\n", "live_settings: no key"),
                                      ("\nrc=2\n", "", "exit 2"), ("", "", "the exit code is missing")):
            reply = subprocess.CompletedProcess(["ssh"], 0, output, error)
            with (self.subTest(output=output, error=error), mock.patch.dict(os.environ, self.repository.env, clear=True),
                    mock.patch.object(main_publish, "ssh", return_value=reply)):
                self.assertEqual(live_settings.write_mac("example", "amount", "3", order=1),
                                 f"mac: not live yet ({reason}); the Mac pull brings it")

    def test_a_change_is_live_here_and_on_the_mac_while_main_is_locked_and_main_gets_it_after(self) -> None:
        repo = self.repository
        lock = (repo.checkout / ".git/main-push.lock").open("a")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        # This check starts the script itself, so the command line start keeps its test.
        done = subprocess.run(
            [sys.executable, str(SCRIPT), "example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes"],
            cwd=repo.checkout, env=repo.env, capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(done.stdout.splitlines()[:2], ["live now: amount=3", "mac: live now: amount=3"])
        self.assertIn("main: waiting; the next merge or the notes timer adds this row", done.stdout)
        self.assertIn("amount=3", repo.config.read_text())
        self.assertIn("amount=2", repo.git(repo.origin, "show", "main:config/example.conf"))
        self.assertIn(shlex.join(["example", "amount", "3"]), repo.ssh_log.read_text())
        fcntl.flock(lock, fcntl.LOCK_UN)
        published = self.publish()
        self.assertEqual(published.returncode, 0, published.stdout + published.stderr)
        self.assertIn("amount=3", repo.git(repo.origin, "show", "main:config/example.conf"))
        self.assertEqual(repo.git(repo.checkout, "status", "--porcelain=v1"), "")
        self.assertEqual(self.waiting(), [])

    def test_a_refused_main_keeps_the_value_live_and_the_notes_pass_publishes_it(self) -> None:
        self.use_online_mac()
        repo = self.repository
        _ = (repo.checkout / "other.txt").write_text("unrelated local commit\n")
        _ = repo.git(repo.checkout, "commit", "-qam", "unrelated work")
        result = self.run_tune("example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("main: waiting; the next merge or the notes timer adds this row", result.stdout)
        self.assertIn("amount=3", repo.config.read_text())
        self.assertEqual([change.value for change in self.waiting()], ["3"])
        with mock.patch.dict(os.environ, repo.env, clear=True), \
                mock.patch.object(models_registry, "publish_pending", return_value=False):
            refused = live_settings.publish_waiting()
        self.assertTrue(any(line.startswith("settings not on main yet:") and "other commit" in line
                            for line in refused), refused)
        self.assertEqual([change.value for change in self.waiting()], ["3"])
        _ = repo.git(repo.checkout, "reset", "-q", "--keep", "HEAD^")
        with mock.patch.dict(os.environ, repo.env, clear=True), \
                mock.patch.object(models_registry, "publish_pending", return_value=False):
            lines = live_settings.publish_waiting()
        self.assertEqual(lines, ["main: pushed", "mac: pulled"])
        self.assertEqual(repo.git(repo.origin, "log", "-1", "--format=%s", "main"), "tune(example): amount 2 -> 3")
        self.assertEqual(self.waiting(), [])
        with mock.patch.dict(os.environ, repo.env, clear=True), \
                mock.patch.object(models_registry, "publish_pending", return_value=False):
            self.assertEqual(live_settings.publish_waiting(), [])

    def test_the_notes_pass_leaves_waiting_rows_to_a_running_merge(self) -> None:
        repo = self.repository
        result = self.run_tune("example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        remote = repo.remote_tip()
        with mock.patch.dict(os.environ, repo.env, clear=True), \
                mock.patch.object(models_registry, "publish_pending", return_value=False):
            with main_push_lock.merge_lock(repo.checkout, "fixture"), redirect_stdout(io.StringIO()):
                lines = live_settings.publish_waiting()
            self.assertEqual(lines, ["settings wait for the running merge, which adds them to main"])
            self.assertEqual(repo.remote_tip(), remote)
            self.assertEqual([change.value for change in self.waiting()], ["3"])
            self.assertEqual(repo.mac_pulls(), 0)
            self.assertEqual(live_settings.publish_waiting(), ["main: pushed", "mac: pulled"])
            self.assertEqual(repo.mac_pulls(), 1)
        self.assertIn("amount=3", repo.git(repo.origin, "show", "main:config/example.conf"))
        self.assertEqual(self.waiting(), [])

    def test_a_merge_promotion_publishes_waiting_rows_inside_its_lock_hold(self) -> None:
        repo = self.repository
        result = self.run_tune("example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        _ = (repo.root / "OFFLINE").write_text("")
        repo.ssh_log.unlink()
        real_publish = live_settings.publish
        contended: list[bool] = []

        def publish_under_hold(checkout: Path, *, wait: bool, sync_mac: bool = True) -> list[str] | None:
            with (repo.checkout / ".git/main-push.lock").open("a") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    contended.append(True)
                else:
                    fcntl.flock(other, fcntl.LOCK_UN)
            return real_publish(checkout, wait=wait, sync_mac=sync_mac)

        with mock.patch.dict(os.environ, repo.env, clear=True), \
                mock.patch.object(mac_wake, "start") as wake, \
                mock.patch.object(live_settings, "publish", side_effect=publish_under_hold), \
                mock.patch.object(models_registry, "publish_pending", return_value=False), \
                mock.patch.object(change_review, "git_step_timeout", return_value=300.0), \
                redirect_stdout(io.StringIO()) as output:
            tip = repo.head()
            published = promotion.publish_legacy_main(repo.checkout, tip, lambda _approved: None,
                                                      repo.checkout / "production.md")
        self.assertEqual(published, promotion.PublishedMain(tip))
        self.assertEqual(contended, [True])
        self.assertFalse(repo.ssh_log.exists())
        wake.assert_not_called()
        self.assertFalse((repo.root / "state/mac.json").exists())
        self.assertIn("settings: ok — main: pushed", output.getvalue())
        self.assertNotRegex(output.getvalue(), r"(?i)\bmac\b")
        self.assertIn("amount=3", repo.git(repo.origin, "show", "main:config/example.conf"))
        self.assertEqual(self.waiting(), [])

    def test_a_failed_publication_in_a_merge_promotion_leaves_the_promotion_green(self) -> None:
        self.use_online_mac()
        repo = self.repository
        result = self.run_tune("example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        tip, remote = repo.head(), repo.remote_tip()
        with mock.patch.dict(os.environ, repo.env, clear=True), \
                mock.patch.object(live_settings, "publish", side_effect=main_publish.Refusal("main: rejected")), \
                mock.patch.object(models_registry, "publish_pending", return_value=False), \
                mock.patch.object(change_review, "git_step_timeout", return_value=300.0), \
                redirect_stdout(io.StringIO()) as output:
            published = promotion.publish_legacy_main(repo.checkout, tip, lambda _approved: None,
                                                      repo.checkout / "production.md")
        self.assertEqual(published, promotion.PublishedMain(tip))
        self.assertIn("settings: warning — settings not on main yet: main: rejected; the notes timer tries again",
                      output.getvalue())
        self.assertEqual(repo.remote_tip(), remote)
        self.assertEqual([change.value for change in self.waiting()], ["3"])

    def test_a_superseded_waiting_value_gets_no_commit_and_the_newest_value_reaches_main(self) -> None:
        self.use_online_mac()
        repo = self.repository
        with mock.patch.dict(os.environ, repo.env, clear=True):
            for value in ("3", "4"):
                _ = live_settings.stage_save(live_settings.WaitingChange(
                    "example", "amount", value, f"tune(example): amount -> {value}"))
            lines = live_settings.publish(repo.checkout, wait=True)
        self.assertEqual(lines, ["main: amount=3 has a newer live value; no commit", "main: pushed", "mac: pulled"])
        self.assertEqual(repo.git(repo.origin, "log", "--format=%s", "-1", "main"), "tune(example): amount -> 4")
        self.assertIn("amount=4", repo.git(repo.origin, "show", "main:config/example.conf"))
        self.assertEqual(repo.git(repo.checkout, "status", "--porcelain=v1"), "")

    def test_the_readers_of_a_changed_file_start_in_transient_user_services(self) -> None:
        repo = self.repository
        scripts = Path(live_settings.__file__).resolve().parents[1]
        registry = (scripts.parent / "config/live_settings.conf").read_text()
        _ = (repo.config.parent / "live_settings.conf").write_text(registry.replace("readers=", "readers=example:quota other:notes "))
        notes = (str(scripts / "maintenance/agent_notes_job.py"), "--now", "quota")
        aws = (str(scripts / "aws_target/aws_page.py"), "publish", "--quiet", "--notice-route=private")
        builds = (str(scripts / "build_queue/memory_feed.py"), "refresh-report")
        for system, stems, commands, lines in (
            ("Linux", ("example",), (notes,), ["started now: the quota pass"]),
            ("Linux", ("missing",), (), []),
            ("Linux", ("accounts",), (notes,), ["started now: the quota pass"]),
            ("Linux", ("cloud_gate",), (aws, builds), ["started now: the AWS page", "started now: the Builds report"]),
            ("Linux", ("cloud_gate", "aws_target", "accounts"), (notes, aws, builds),
             ["started now: the quota pass", "started now: the AWS page", "started now: the Builds report"]),
            ("Linux", ("console",), (aws,), ["started now: the AWS page"]),
            ("Linux", ("user_zone",), (aws,), ["started now: the AWS page"]),
            ("Linux", ("aws_target",), (aws, builds), ["started now: the AWS page", "started now: the Builds report"]),
            ("Linux", ("build_steps",), (aws, builds), ["started now: the AWS page", "started now: the Builds report"]),
            ("Darwin", ("user_zone",), (aws,), ["started now: the AWS page"]),
        ):
            with (self.subTest(system=system, stems=stems), mock.patch.dict(os.environ, repo.env, clear=True),
                  mock.patch.object(platform, "system", return_value=system),
                  mock.patch.object(subprocess, "Popen") as child,
                  mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as started):
                self.assertEqual(live_settings.start_readers(*stems), lines)
                if system == "Darwin":
                    started.assert_not_called()
                    child.assert_called_once_with([str(scripts / "lib/py"), *aws], start_new_session=True,
                                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                  stderr=subprocess.DEVNULL)
                    continue
                child.assert_not_called()
                self.assertEqual(started.call_count, len(commands))
                for call, command in zip(started.call_args_list, commands, strict=True):
                    argv = cast(list[str], call.args[0])
                    self.assertEqual(argv[:5], ["systemd-run", "--user", "--collect", "--quiet", "--service-type=exec"])
                    self.assertEqual(argv[argv.index("--") + 1:], [str(scripts / "lib/py"), *command])
                    self.assertNotIn("--wait", argv)

    def test_a_change_starts_the_readers_of_its_file(self) -> None:
        with mock.patch.dict(os.environ, self.repository.env, clear=True), \
                mock.patch.object(live_settings, "start_readers", return_value=["started now: the quota pass"]) as readers, \
                redirect_stdout(io.StringIO()) as output:
            status = tune.main(["example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes"])
        self.assertEqual(status, 0, output.getvalue())
        readers.assert_called_once_with("example")
        self.assertIn("started now: the quota pass", output.getvalue())

    def test_ambiguous_base_key_refuses_without_a_write_and_names_both_lines(self) -> None:
        repo = self.repository
        host = conf.local_host_key_name()
        original = (
            "# whole: 1..10\namount=2\n# whole: 1..10\n"
            + f"amount.{host}=5 # host capacity\namount.{host}=8 # ignored duplicate\n"
            + "# one of: fast, slow\nmode=fast\n"
        )
        _ = repo.config.write_text(original)
        _ = repo.git(repo.checkout, "commit", "-qam", "host configuration")
        _ = repo.git(repo.checkout, "push", "-q", "origin", "main")
        before = self.snapshot()
        result = self.run_tune("example", "amount", "6", "--why", "Approved host capacity", "--user-words", "yes")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("amount at line 2", result.stderr)
        self.assertIn(f"amount.{host} at line 4", result.stderr)
        self.assertFalse(repo.ssh_log.exists())

    def commit_sectioned(self) -> Path:
        repo = self.repository
        models = repo.config.with_name("models.conf")
        _ = models.write_text(SECTIONED)
        _ = repo.git(repo.checkout, "add", "config/models.conf")
        _ = repo.git(repo.checkout, "commit", "-qm", "sectioned fixture")
        _ = repo.git(repo.checkout, "push", "-q", "origin", "main")
        return models

    def test_a_section_name_changes_one_row_live_on_the_mac_and_on_main(self) -> None:
        repo = self.repository
        models = self.commit_sectioned()
        mac, peer = repo.root / "mac", repo.root / "peer"
        for clone in (mac, peer):
            _ = repo.git(repo.root, "clone", "-q", "--branch", "main", str(repo.origin), str(clone))
        mac_env = {**repo.env, "CONF_DIR": str(mac / "config"), "XDG_STATE_HOME": str(mac / "state")}
        text = SECTIONED
        for key, stored, old, value in (
                ("code_mode.unit", "code_mode.unit", "unit=false", "true"),
                ("showrunner", "code_mode.showrunner", "showrunner=false", "true"),
                ("roles.worker.review", "roles.worker.review", "worker.review=codex:astra:xhigh, claude:opus:",
                 "codex:sol:high"),
                ("codex.agents.gpt-6.2-sol", "codex.agents.gpt-6.2-sol", "gpt-6.2-sol=low,medium,high", "low")):
            with self.subTest(key=key):
                text = text.replace(old, f"{old.partition('=')[0]}={value}")
                saved = self.run_tune("models", key, value, "--why", "Approved role setting", "--user-words", "yes")
                self.assertEqual(saved.returncode, 0, saved.stdout + saved.stderr)
                self.assertIn(f"live now: {stored}={value}", saved.stdout)
                self.assertEqual(models.read_text(), text)
                self.assertEqual([(change.key, change.value) for change in self.waiting()], [(stored, value)])
                send = [shlex.split(line) for line in repo.ssh_log.read_text().splitlines() if "live_settings.py" in line][-1]
                self.assertEqual(send[-3:], ["models", stored, value])
                order = next(word.partition("=")[2] for word in send if word.startswith(live_settings.SAVE_ORDER_ENV))
                with mock.patch.dict(os.environ, {**mac_env, live_settings.SAVE_ORDER_ENV: order}, clear=True), \
                        mock.patch("platform.system", return_value="Darwin"):
                    self.assertEqual(live_settings.main(send[-3:]), 0)
                self.assertEqual((mac / "config/models.conf").read_text(), text)
                # Another change of the same file reaches main before the waiting row.
                _ = repo.git(peer, "pull", "-q", "--ff-only", "origin", "main")
                peer_models = peer / "config/models.conf"
                line = f"peer-{order}=high\n"
                _ = peer_models.write_text(peer_models.read_text() + line)
                _ = repo.git(peer, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                             "commit", "-qam", "Peer change")
                _ = repo.git(peer, "push", "-q", "origin", "main")
                text += line
                for checkout, environment in ((repo.checkout, repo.env), (mac, mac_env)):
                    _ = repo.git(checkout, "fetch", "-q", "origin", "main")
                    with mock.patch.dict(os.environ, environment, clear=True):
                        waiting_rows.move_to(checkout, "origin/main", fast_forward=True)
                    self.assertEqual((checkout / "config/models.conf").read_text(), text)
                    self.assertIn(old, repo.git(checkout, "show", "HEAD:config/models.conf"))
                published = self.publish()
                self.assertEqual(published.returncode, 0, published.stdout + published.stderr)
                self.assertEqual(models.read_text(), text)
                self.assertEqual(repo.git(repo.origin, "show", "main:config/models.conf") + "\n", text)
                self.assertEqual(repo.git(repo.checkout, "log", "-1", "--format=%s"),
                                 f"tune(models): {stored} {old.partition('=')[2]} -> {value}")
                self.assertEqual(repo.git(repo.checkout, "status", "--porcelain=v1"), "")
                self.assertEqual(self.waiting(), [])
                _ = repo.git(mac, "fetch", "-q", "origin", "main")
                with mock.patch.dict(os.environ, mac_env, clear=True):
                    waiting_rows.move_to(mac, "origin/main", fast_forward=True)
                self.assertEqual((mac / "config/models.conf").read_text(), text)

    def test_a_shared_short_key_or_a_wrong_switch_refuses_without_a_write(self) -> None:
        repo = self.repository
        models = self.commit_sectioned()
        before = self.snapshot()
        for key, value, reason in (
                ("unit", "true", "Use roles.unit, compact_windows.unit or code_mode.unit"),
                ("code_mode.unit", "yes", "expected one of true, false"),
                ("code_mode.showrunner", "True", "expected one of true, false"),
                ("code_mode.producer", "true", "exact stored key is missing")):
            with self.subTest(key=key, value=value):
                result = self.run_tune("models", key, value, "--why", "Approved role setting", "--user-words", "yes")
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(reason, result.stderr)
                self.assertEqual(models.read_text(), SECTIONED)
                self.assertEqual(self.snapshot(), before)
                self.assertFalse(repo.ssh_log.exists())
                self.assertEqual(self.waiting(), [])

    def test_each_code_mode_row_of_the_repository_accepts_only_true_or_false(self) -> None:
        source = SCRIPT.parents[2] / "config/models.conf"
        for role in ("unit", "showrunner"):
            conf.check(source, f"code_mode.{role}", "true")
            with self.assertRaises(conf.Unusable):
                conf.check(source, f"code_mode.{role}", "on")

    def test_exact_host_key_edits_its_first_line_and_preserves_comments(self) -> None:
        self.use_online_mac()
        repo = self.repository
        host_key = "amount.mac"
        original = (
            "# whole: 1..10\namount=2\n# whole: 1..10\n"
            + f"{host_key}=5 # host capacity\n{host_key}=8 # ignored duplicate\n"
            + "# one of: fast, slow\nmode=fast\n"
        )
        _ = repo.config.write_text(original)
        _ = repo.git(repo.checkout, "commit", "-qam", "host configuration")
        _ = repo.git(repo.checkout, "push", "-q", "origin", "main")
        result = self.save_then_publish("example", host_key, "6", "--why", "Approved host capacity", "--user-words", "yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(repo.config.read_text(), original.replace(f"{host_key}=5", f"{host_key}=6"))
        self.assertEqual(repo.git(repo.checkout, "log", "-1", "--format=%s"), f"tune(example): {host_key} 5 -> 6")
        self.assertEqual(repo.head(), repo.remote_tip())

    def test_base_key_refuses_another_hosts_override_before_forwarding_can_select_a_local_host(self) -> None:
        repo = self.repository
        _ = repo.config.with_name("machines.conf").write_text("aliases=other-host\n", encoding="utf-8")
        _ = repo.config.write_text(repo.config.read_text() + "# whole: 1..10\namount.other-host=5\n")
        _ = repo.git(repo.checkout, "add", "config/machines.conf")
        _ = repo.git(repo.checkout, "commit", "-qam", "other host configuration")
        _ = repo.git(repo.checkout, "push", "-q", "origin", "main")
        before = self.snapshot()
        result = self.run_tune("example", "amount", "6", "--why", "Approved host capacity", "--user-words", "yes")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("amount at line 2", result.stderr)
        self.assertIn("amount.other-host at line 6", result.stderr)
        self.assertFalse(repo.ssh_log.exists())

    def test_repeating_a_successful_change_is_also_a_no_write_rerun(self) -> None:
        arguments = ("example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes")
        first = self.save_then_publish(*arguments)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        before = self.snapshot()
        ssh_before = self.repository.ssh_log.read_bytes()
        repeated = self.run_tune(*arguments)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(repeated.stdout, "already amount=3\n")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.repository.ssh_log.read_bytes(), ssh_before)

    def reject_push(self) -> Path:
        hook = self.repository.origin / "hooks/pre-receive"
        _ = hook.write_text("#!/bin/sh\necho fixture-rejected >&2\nexit 1\n")
        hook.chmod(0o755)
        return hook

    def test_the_next_publication_sends_a_previously_rejected_push_without_a_new_commit(self) -> None:
        repo = self.repository
        hook = self.reject_push()
        arguments = ("example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes")
        first = self.save_then_publish(*arguments)
        self.assertNotEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertNotEqual(repo.remote_tip(), repo.head())
        self.assertEqual(repo.mac_pulls(), 0)
        self.assertFalse((repo.root / "state/mac.json").exists())
        head = repo.head()
        contents = repo.config.read_bytes(), repo.config.stat().st_mtime_ns
        hook.unlink()
        repeated = self.publish()
        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        self.assertEqual(repo.head(), head)
        self.assertEqual(repo.remote_tip(), head)
        self.assertEqual((repo.config.read_bytes(), repo.config.stat().st_mtime_ns), contents)
        self.assertIn("git fetch -q --no-write-fetch-head", repo.ssh_log.read_text())

    def test_the_next_publication_reports_a_push_that_is_still_rejected(self) -> None:
        repo = self.repository
        _ = self.reject_push()
        arguments = ("example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes")
        first = self.save_then_publish(*arguments)
        self.assertNotEqual(first.returncode, 0, first.stdout + first.stderr)
        before = self.snapshot()
        repeated = self.publish()
        self.assertNotEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(repo.mac_pulls(), 0)

    def test_the_next_publication_completes_a_mac_pull_interrupted_after_push(self) -> None:
        repo = self.repository
        arguments = ["example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes"]
        with mock.patch.dict(os.environ, repo.env, clear=True), \
                mock.patch.object(main_publish, "pull_mac", side_effect=KeyboardInterrupt), \
                redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            self.assertEqual(tune.main(arguments), 0)
            _ = live_settings.publish(repo.checkout, wait=True)
        self.assertEqual(repo.head(), repo.remote_tip())
        self.assertEqual(repo.mac_pulls(), 0)
        self.assertFalse((repo.root / "state/mac.json").exists())
        before = self.snapshot()
        repeated = self.publish()
        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("git fetch -q --no-write-fetch-head", repo.ssh_log.read_text())

    def test_the_next_publication_retries_a_queued_mac_pull_and_clears_the_queue(self) -> None:
        repo = self.repository
        offline = repo.root / "OFFLINE"
        _ = offline.write_text("")
        arguments = ("example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes")
        first = self.save_then_publish(*arguments)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertTrue((repo.root / "state/mac.json").exists())
        before = self.snapshot()
        offline.unlink()
        repeated = self.publish()
        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((repo.root / "state/mac.json").exists())

    def test_unrelated_unpushed_commit_refuses_the_push_without_pulling_or_queuing_the_mac(self) -> None:
        repo = self.repository
        _ = (repo.checkout / "other.txt").write_text("unrelated local commit\n")
        _ = repo.git(repo.checkout, "commit", "-qam", "unrelated work")
        remote = repo.remote_tip()
        head = repo.head()
        result = self.save_then_publish("example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("other commit", result.stderr)
        self.assertEqual(repo.head(), head)
        self.assertIn("amount=3", repo.config.read_text())
        self.assertEqual(repo.remote_tip(), remote)
        self.assertEqual(repo.mac_pulls(), 0)
        self.assertFalse((repo.root / "state/mac.json").exists())

    def test_network_timeouts_refuse_fetch_retain_failed_push_and_queue_stalled_mac_within_one_minute(self) -> None:
        repo = self.repository
        original_run = subprocess.run
        limits: dict[str, float] = {}
        stage = "fetch"

        def network(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            operation = command[3] if command[0] == "git" else "mac"
            if operation == stage and command[-1] != "rc=0":
                timeout = options.get("timeout")
                if not isinstance(timeout, (int, float)) or timeout <= 0:
                    self.fail(f"{operation} has no positive time limit")
                limits[operation] = timeout
                raise subprocess.TimeoutExpired(command, timeout, output=b"connected", stderr=b"stalled")
            return original_run(command, **options)  # pyright: ignore[reportArgumentType, reportCallIssue, reportUnknownVariableType]

        arguments = ["example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes"]
        head, remote = repo.head(), repo.remote_tip()
        with mock.patch.dict(os.environ, repo.env, clear=True), \
                mock.patch.object(subprocess, "run", side_effect=network), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            status = self.save_then_publish(*arguments).returncode
        self.assertEqual(status, 2)
        self.assertEqual((repo.head(), repo.remote_tip()), (head, remote))
        self.assertIn("amount=3", repo.config.read_text())
        stage = "push"
        with mock.patch.dict(os.environ, repo.env, clear=True), \
                mock.patch.object(subprocess, "run", side_effect=network), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            status = self.save_then_publish(*arguments).returncode
        self.assertEqual(status, 2)
        self.assertNotEqual(repo.head(), repo.remote_tip())
        self.assertEqual(repo.mac_pulls(), 0)
        stage = "mac"
        with mock.patch.dict(os.environ, repo.env, clear=True), \
                mock.patch.object(subprocess, "run", side_effect=network), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            status = self.save_then_publish(*arguments).returncode
            pending = main_publish.read_queue()
        self.assertEqual(status, 0)
        self.assertEqual(repo.head(), repo.remote_tip())
        self.assertIsInstance(pending, main_publish.PendingMacPull)
        if not isinstance(pending, main_publish.PendingMacPull):
            self.fail("the stalled Mac pull was not queued")
        self.assertIn("timed out", pending.reason)
        self.assertIn("stalled", pending.reason)
        self.assertIn("connected", pending.reason)
        self.assertLess(sum(limits.values()), 60)
        self.assertEqual(set(limits), {"fetch", "push", "mac"})

    def test_asleep_mac_keeps_the_pushed_change_in_the_shared_zone_queue(self) -> None:
        repo = self.repository
        _ = (repo.root / "OFFLINE").write_text("")
        result = self.save_then_publish("example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(repo.remote_tip(), repo.head())
        queued_lines = [line for line in result.stdout.splitlines() if "queued" in line.lower()]
        self.assertEqual(len(queued_lines), 1, result.stdout)
        with mock.patch.dict(os.environ, repo.env, clear=True):
            pending = main_publish.read_queue()
            self.assertIsInstance(pending, main_publish.PendingMacPull)
            if not isinstance(pending, main_publish.PendingMacPull):
                self.fail("the pushed change was not queued")
            self.assertIn("example", pending.label + pending.text)
            self.assertIn("amount", pending.label + pending.text)
            self.assertIn("Mac asleep", pending.reason)

    def test_the_commit_names_the_agent_that_ran_the_change(self) -> None:
        self.use_online_mac()
        repo = self.repository
        for session, expected in ((BOB.current_session, f"bob (agent session {BOB.current_session})"),
                                  ("unlisted-session", "an agent with session unlisted-session")):
            with self.subTest(session=session):
                value = "4" if session == BOB.current_session else "5"
                with mock.patch.dict(repo.env, {"CLAUDE_CODE_SESSION_ID": session}), \
                        mock.patch.object(staff, "snapshot", return_value=MEMBERS):
                    result = self.save_then_publish("example", "amount", value, "--why", "Agent change",
                                                    "--user-words", f"set it to {value}")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                message = repo.git(repo.checkout, "log", "-1", "--format=%B")
                self.assertIn(f"User-Approved: set it to {value}\nChanged-By: {expected}", message)

    def test_mac_forwards_the_exact_arguments_to_natedev_without_a_local_edit(self) -> None:
        repo = self.repository
        before = self.snapshot()
        arguments = ["example", "amount", "3", "--why", "Keep one worker's space", "--user-words", 'yes "3"']
        with mock.patch.dict(os.environ, repo.env, clear=True), \
                mock.patch("platform.system", return_value="Darwin"), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            status = tune.main(arguments)
        self.assertEqual(status, 0)
        self.assertEqual(self.snapshot(), before)
        sent = repo.ssh_log.read_text().splitlines()
        self.assertIn("natedev", sent)
        forwarded = shlex.split(sent[-1])
        self.assertEqual(forwarded[-len(arguments) - 2:], [*arguments, "--changed-by", tune.AT_A_TERMINAL])
        self.assertIn("tune.py", sent[-1])
        for value in ("#af875f", "part#fragment"):
            with self.subTest(value=value), mock.patch.dict(os.environ, repo.env, clear=True), \
                    mock.patch("platform.system", return_value="Darwin"), \
                    mock.patch.object(ssh_command, "forward", return_value=0) as forward:
                arguments = ["statusline", "account.claude1", value, "--why", "Chosen color", "--user-words", "Save"]
                self.assertEqual(tune.main(arguments), 0)
                forward.assert_called_once_with("lib/tune.py", [*arguments, "--changed-by", tune.AT_A_TERMINAL], label="tune",
                                                ssh_program=repo.env.get("ZONE_SSH") or "ssh")


if __name__ == "__main__":
    _ = unittest.main()
