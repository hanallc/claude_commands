"""An approved value change is validated, committed alone, pushed and pulled or queued."""
from __future__ import annotations

from contextlib import chdir, redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import fcntl
import shlex
import subprocess
import sys
import time
from typing import override
import unittest
from unittest import mock

from scripts.build_queue import admission_client, admission_records, limits_view, queue_fixture
from scripts.lib import conf, live_settings, mac_wake, main_publish, main_push_lock, models_registry, tune, waiting_rows
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_main_publish import PublicationTestCase, pending_rows
from scripts.lib.waiting_rows import RemoveValue, SetValue
from scripts.production import promotion, staff

SCRIPT = Path(__file__).with_name("tune.py")


def member(identity: str, kind: staff.Kind, name: str) -> staff.StaffRow:
    return staff.StaffRow(staff.StaffId(identity), kind, name, staff.StaffRoot(), current_session=staff.StaffId(identity))


DWIGHT = member("920b0a64-6eee-479e-8c07-e03e4dcd4ef6", "producer", "dwight")
BOB = member("2c1f7d2e-5a43-4a3e-9d0b-6f1f2b9e8c11", "producer", "bob")
MODELS = member("f5636030-6745-4ff4-aeda-4c2773d18da8", "unit", "models")
MEMBERS = staff.StaffSnapshot((DWIGHT, BOB, MODELS))
MAP_HEADER = "# Map a showrunner or unit to the producer it reports to.\n"


class TuneTests(PublicationTestCase):
    @override
    def setUp(self) -> None:
        (self.repository.home / ".claude").symlink_to(self.repository.checkout, target_is_directory=True)
        for name in ("basedpyright", "pytest", "cargo"):
            program = self.repository.programs / name
            _ = program.write_text('#!/bin/sh\nprintf test >> "$HOME/unexpected-check"\nexit 99\n')
            program.chmod(0o755)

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

    def test_only_a_saved_guest_key_prints_the_hana_image_notice(self) -> None:
        source = self.repository.checkout / 'hana_aws.conf'
        _ = source.write_text('host=fixture-hana\nenabled=on\nspot_max_usd_per_hour=0.35\n')
        for key, saved, expected in (
            ('host', live_settings.StagedSave('fixture-hana', 1), 1),
            ('enabled', live_settings.StagedSave('off', 1), 1),
            ('spot_max_usd_per_hour', live_settings.StagedSave('0.25', 2), 0),
            ('enabled', live_settings.UnchangedSave(), 0),
        ):
            with (self.subTest(key=key, saved=saved), mock.patch.object(conf, 'path', return_value=source),
                    mock.patch.object(main_publish, 'checkout_of', return_value=self.repository.checkout),
                    mock.patch.object(live_settings, 'stage_save', return_value=saved),
                    mock.patch.object(live_settings, 'start_readers', return_value=[]),
                    mock.patch.object(live_settings, 'write_mac', return_value='Mac updated'),
                    redirect_stdout(io.StringIO()) as output):
                args = tune.RequestedValueChange(file='hana_aws', key=key, value='on')
                self.assertEqual(tune.change(args), 0)
            self.assertEqual(output.getvalue().splitlines().count(
                'The Hana image is now stale. Build and register a current Hana image.'), expected)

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
        self.assertEqual([change.edit for change in self.waiting()], [SetValue("3")])
        published = self.publish()
        self.assertEqual(published.returncode, 0, published.stdout + published.stderr)
        self.assertEqual(repo.config.read_text(), before.replace("amount=2", "amount=3"))
        self.assertEqual(repo.git(repo.checkout, "log", "-1", "--format=%s"), "tune(example): amount 2 -> 3")
        message = repo.git(repo.checkout, "log", "-1", "--format=%B")
        self.assertIn("\nKeep builds responsive\n", message)
        self.assertIn("User-Approved: yes set it to 3", message)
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
        edit = SetValue(value)
        override = f"{key}.mac=#506070\n"
        with mock.patch.dict(os.environ, {**repo.env, "CONF_DIR": str(models.parent)}, clear=True):
            saved = live_settings.stage_save(live_settings.WaitingChange(
                "statusline", key, edit, "tune(statusline): save model color"))
            assert isinstance(saved, live_settings.StagedSave)
            self.assertEqual(saved.replaced_value, "")
            _ = live_settings.write_mac("statusline", key, edit, order=saved.order)
            _ = live_settings.stage_save(live_settings.WaitingChange(
                "example", "amount", SetValue("3"), "tune(example): save amount"))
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
                        self.assertEqual(live_settings.write_live("statusline", key, SetValue("#304050")), "")
                    for key in order:
                        self.assertEqual(live_settings.write_live("statusline", key, SetValue("#506070")), "#304050")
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
                    _ = live_settings.stage_save(live_settings.WaitingChange(stem, key, SetValue(value), "refused"))
                self.assertEqual(rows.read_text(), MAP_HEADER)
                self.assertEqual(self.snapshot(), baseline)
        self.assertEqual(self.waiting(), [])

    def test_a_producer_map_row_is_live_and_on_main_with_its_name_comment(self) -> None:
        repo = self.repository
        rows = self.commit_producer_map()
        peer = repo.root / "peer"
        _ = repo.git(repo.root, "clone", "-q", "-b", "main", str(repo.origin), str(peer))
        with (mock.patch.dict(os.environ, repo.env, clear=True),
                mock.patch.object(staff, "snapshot", return_value=MEMBERS)):
            edit = SetValue(BOB.id)
            saved = live_settings.stage_save(live_settings.WaitingChange(
                "producer_map", MODELS.id, edit, "tune(producer_map): models reports to bob"))
            assert isinstance(saved, live_settings.StagedSave)
            self.assertEqual(saved.replaced_value, "")
            self.assertEqual(rows.read_text(), f"{MAP_HEADER}{MODELS.id} = {BOB.id}  # models = bob\n")
            self.assertTrue(live_settings.write_mac("producer_map", MODELS.id, edit, order=saved.order))
            # An unrelated commit reaches main first; the waiting row and its comment stay live across the pull.
            _ = (peer / "other.txt").write_text("peer\n")
            _ = repo.git(peer, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                         "commit", "-qam", "Peer change")
            _ = repo.git(peer, "push", "-q", "origin", "main")
            self.assertEqual(live_settings.publish(repo.checkout, wait=True), ["main: pushed", "mac: pulled"])
            remapped = live_settings.stage_save(live_settings.WaitingChange(
                "producer_map", MODELS.id, SetValue(DWIGHT.id), "tune(producer_map): models reports to dwight"))
            assert isinstance(remapped, live_settings.StagedSave)
            self.assertEqual(remapped.replaced_value, BOB.id)
            self.assertEqual(live_settings.publish(repo.checkout, wait=True), ["main: pushed", "mac: pulled"])
        self.assertIn(shlex.join(["--name-comment", "# models = bob", "producer_map", MODELS.id, BOB.id]),
                      repo.ssh_log.read_text())
        expected = f"{MAP_HEADER}{MODELS.id} = {DWIGHT.id}  # models = dwight\n"
        self.assertEqual(rows.read_text(), expected)
        self.assertEqual(repo.git(repo.origin, "show", "main:config/producer_map.conf"), expected.rstrip("\n"))
        self.assertEqual(repo.git(repo.origin, "show", "main:other.txt"), "peer")
        self.assertEqual(self.waiting(), [])

    def test_the_mac_writes_the_name_comment_from_natedev(self) -> None:
        repo = self.repository
        rows = self.commit_producer_map()
        with (mock.patch.dict(os.environ, {**repo.env, live_settings.SAVE_ORDER_ENV: "1"}, clear=True),
                mock.patch("platform.system", return_value="Darwin"),
                mock.patch.object(staff, "snapshot", side_effect=AssertionError("the Mac reads no staff record"))):
            self.assertEqual(live_settings.main(["--name-comment", "# models = bob", "producer_map", MODELS.id, BOB.id]), 0)
        self.assertEqual(rows.read_text(), f"{MAP_HEADER}{MODELS.id} = {BOB.id}  # models = bob\n")

    def test_natedev_checks_a_row_even_with_a_name_comment(self) -> None:
        repo = self.repository
        rows = self.commit_producer_map()
        errors = io.StringIO()
        with (mock.patch.dict(os.environ, repo.env, clear=True), mock.patch("platform.system", return_value="Linux"),
                mock.patch.object(staff, "snapshot", return_value=MEMBERS), redirect_stderr(errors)):
            self.assertEqual(live_settings.main(["--name-comment", "# dwight = bob", "producer_map", DWIGHT.id, BOB.id]), 1)
            self.assertEqual(rows.read_text(), MAP_HEADER)
            self.assertEqual(live_settings.main(["--name-comment", "# wrong = names", "producer_map", MODELS.id, BOB.id]), 0)
        self.assertIn("not the staff id of an active showrunner or unit", errors.getvalue())
        self.assertEqual(rows.read_text(), f"{MAP_HEADER}{MODELS.id} = {BOB.id}  # models = bob\n")

    def test_a_waiting_remap_keeps_its_name_comment_across_a_pull(self) -> None:
        repo = self.repository
        rows = self.commit_producer_map()
        published = f"{MAP_HEADER}{MODELS.id} = {BOB.id}  # models = bob\n"
        _ = rows.write_text(published)
        _ = repo.git(repo.checkout, "commit", "-qam", "Map models to bob")
        _ = repo.git(repo.checkout, "push", "-q", "origin", "main")
        peer = repo.root / "peer"
        _ = repo.git(repo.root, "clone", "-q", "-b", "main", str(repo.origin), str(peer))
        remapped = f"{MAP_HEADER}{MODELS.id} = {DWIGHT.id}  # models = dwight\n"
        with (mock.patch.dict(os.environ, repo.env, clear=True),
                mock.patch.object(staff, "snapshot", return_value=MEMBERS)):
            saved = live_settings.stage_save(live_settings.WaitingChange(
                "producer_map", MODELS.id, SetValue(DWIGHT.id), "tune(producer_map): models reports to dwight"))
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
                self.assertEqual([change.edit for change in changes], [SetValue("4")])
            waiting_rows.move_to(mac, "origin/main")
            with pending_rows() as changes:
                self.assertEqual(changes, [])
        self.assertIn("amount=4", (mac / "config/example.conf").read_text())

    def test_a_return_to_the_committed_value_replaces_an_older_save_on_the_mac(self) -> None:
        repo = self.repository
        mac = repo.root / "mac"
        _ = repo.git(repo.root, "clone", "-q", "--branch", "main", str(repo.origin), str(mac))
        mac_env = {**repo.env, "CONF_DIR": str(mac / "config"), "XDG_STATE_HOME": str(mac / "state")}
        args = ("--why", "Approved tuning", "--user-words", "yes")
        original = repo.head()
        with mock.patch.dict(os.environ, repo.env, clear=True):
            saved = live_settings.stage_save(live_settings.WaitingChange(
                "example", "amount", SetValue("3"), "tune(example): amount 2 -> 3"))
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
        repo = self.repository
        args = ["example", "amount", "2", "--why", "Approved tuning", "--user-words", "yes"]
        with mock.patch.dict(os.environ, repo.env, clear=True), redirect_stdout(io.StringIO()) as output:
            with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
                self.assertTrue(pending.accept("example", "amount", waiting_rows.AcceptedSave(1, SetValue("3"))))
                pending.save()
            self.assertIn("amount=2", repo.config.read_text())
            self.assertEqual(tune.main(args), 0, output.getvalue())
            _ = live_settings.publish(repo.checkout, wait=True)
        self.assertIn("live now: amount=2", output.getvalue())
        self.assertIn("amount=2", repo.config.read_text())
        self.assertEqual(repo.git(repo.checkout, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"),
                         waiting_rows.ORDER_PATH)

    def test_a_save_after_the_clock_steps_back_has_a_greater_order(self) -> None:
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
        repo = self.repository
        _ = (repo.checkout / "other.txt").write_text("unrelated local commit\n")
        _ = repo.git(repo.checkout, "commit", "-qam", "unrelated work")
        result = self.run_tune("example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("main: waiting; the next merge or the notes timer adds this row", result.stdout)
        self.assertIn("amount=3", repo.config.read_text())
        self.assertEqual([change.edit for change in self.waiting()], [SetValue("3")])
        with mock.patch.dict(os.environ, repo.env, clear=True), \
                mock.patch.object(models_registry, "publish_pending", return_value=False):
            refused = live_settings.publish_waiting()
        self.assertTrue(any(line.startswith("settings not on main yet:") and "other commit" in line
                            for line in refused), refused)
        self.assertEqual([change.edit for change in self.waiting()], [SetValue("3")])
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
            self.assertEqual([change.edit for change in self.waiting()], [SetValue("3")])
            self.assertEqual(live_settings.publish_waiting(), ["main: pushed", "mac: pulled"])
        self.assertIn("amount=3", repo.git(repo.origin, "show", "main:config/example.conf"))
        self.assertEqual(self.waiting(), [])

    def test_a_merge_promotion_publishes_waiting_rows_inside_its_lock_hold(self) -> None:
        repo = self.repository
        result = self.run_tune("example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        real_publish = live_settings.publish
        contended: list[bool] = []

        def publish_under_hold(checkout: Path, *, wait: bool) -> list[str] | None:
            with (repo.checkout / ".git/main-push.lock").open("a") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    contended.append(True)
                else:
                    fcntl.flock(other, fcntl.LOCK_UN)
            return real_publish(checkout, wait=wait)

        with mock.patch.dict(os.environ, repo.env, clear=True), \
                mock.patch.object(live_settings, "publish", side_effect=publish_under_hold), \
                mock.patch.object(models_registry, "publish_pending", return_value=False), \
                redirect_stdout(io.StringIO()) as output:
            tip = repo.head()
            published = promotion.publish_legacy_main(repo.checkout, tip, lambda _approved: None)
        self.assertEqual(published, promotion.PublishedMain(tip))
        self.assertEqual(contended, [True])
        self.assertIn("settings: ok — main: pushed; mac: pulled", output.getvalue())
        self.assertIn("amount=3", repo.git(repo.origin, "show", "main:config/example.conf"))
        self.assertEqual(self.waiting(), [])

    def test_a_failed_publication_in_a_merge_promotion_leaves_the_promotion_green(self) -> None:
        repo = self.repository
        result = self.run_tune("example", "amount", "3", "--why", "Approved tuning", "--user-words", "yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        tip, remote = repo.head(), repo.remote_tip()
        with mock.patch.dict(os.environ, repo.env, clear=True), \
                mock.patch.object(live_settings, "publish", side_effect=main_publish.Refusal("main: rejected")), \
                mock.patch.object(models_registry, "publish_pending", return_value=False), \
                redirect_stdout(io.StringIO()) as output:
            published = promotion.publish_legacy_main(repo.checkout, tip, lambda _approved: None)
        self.assertEqual(published, promotion.PublishedMain(tip))
        self.assertIn("settings: warning — settings not on main yet: main: rejected; the notes timer tries again",
                      output.getvalue())
        self.assertEqual(repo.remote_tip(), remote)
        self.assertEqual([change.edit for change in self.waiting()], [SetValue("3")])

    def test_a_superseded_waiting_value_gets_no_commit_and_the_newest_value_reaches_main(self) -> None:
        repo = self.repository
        with mock.patch.dict(os.environ, repo.env, clear=True):
            for value in ("3", "4"):
                _ = live_settings.stage_save(live_settings.WaitingChange(
                    "example", "amount", SetValue(value), f"tune(example): amount -> {value}"))
            lines = live_settings.publish(repo.checkout, wait=True)
        self.assertEqual(lines, ["main: amount=3 has a newer live value; no commit", "main: pushed", "mac: pulled"])
        self.assertEqual(repo.git(repo.origin, "log", "--format=%s", "-1", "main"), "tune(example): amount -> 4")
        self.assertIn("amount=4", repo.git(repo.origin, "show", "main:config/example.conf"))
        self.assertEqual(repo.git(repo.checkout, "status", "--porcelain=v1"), "")

    def test_the_readers_of_a_changed_file_start_at_once_in_their_own_session(self) -> None:
        repo = self.repository
        _ = (repo.config.parent / "live_settings.conf").write_text("readers=example:quota other:notes\n")
        with mock.patch.dict(os.environ, repo.env, clear=True), mock.patch.object(subprocess, "Popen") as started:
            self.assertEqual(live_settings.start_readers("example"), ["started now: the quota pass"])
            self.assertEqual(live_settings.start_readers("missing"), [])
        self.assertEqual(started.call_count, 1)
        self.assertEqual(started.call_args.args[0][-2:], ["--now", "quota"])
        self.assertTrue(started.call_args.kwargs["start_new_session"])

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

    def test_exact_host_key_edits_its_first_line_and_preserves_comments(self) -> None:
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
        _ = repo.config.write_text(repo.config.read_text() + "# whole: 1..10\namount.other-host=5\n")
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
        self.assertEqual(forwarded[-len(arguments):], arguments)
        self.assertIn("tune.py", sent[-1])
        for value in ("#af875f", "part#fragment"):
            with self.subTest(value=value), mock.patch.dict(os.environ, repo.env, clear=True), \
                    mock.patch("platform.system", return_value="Darwin"), \
                    mock.patch.object(main_publish, "forward", return_value=0) as forward:
                arguments = ["statusline", "account.claude1", value, "--why", "Chosen color", "--user-words", "Save"]
                self.assertEqual(tune.main(arguments), 0)
                forward.assert_called_once_with("lib/tune.py", arguments, label="tune",
                                                ssh_program=repo.env.get("ZONE_SSH") or "ssh")


LIMIT_STEM = "build_admission"
LIMIT_KEY = "max_runs.natedev.hana"
LIMIT_TEMPLATE = "# whole: 2..5\n# removable: max_runs.natedev.\n\n"
LIMIT_ROW = f"# Hana run limit.\n# whole: 2..5\n{LIMIT_KEY}=2\n"
OTHER_LIMIT = "# whole: 2..5\nmax_runs.natedev.claude_commands=2\n"
LIMIT_SECTION = "# Other setting.\ngpu_test_slots=2\n"
LIMIT_APPROVAL = ("--why", "Approved run limit", "--user-words", "Save the run limit")


class RunLimitTuneTests(PublicationTestCase):
    def fixture(self, text: str) -> Path:
        repo = self.repository
        self.enterContext(mock.patch.dict(os.environ, repo.env, clear=True))
        _ = self.enterContext(mock.patch.object(main_publish, "ready"))
        _ = self.enterContext(mock.patch.object(main_publish, "push", return_value=(True, "published in the fixture")))
        _ = self.enterContext(mock.patch.object(mac_wake, "start"))
        _ = self.enterContext(mock.patch.object(admission_client, "view", return_value=limits_view.ReadingState.UNAVAILABLE))
        _ = self.enterContext(mock.patch.object(limits_view, "read_history", return_value=frozenset({"https://example.invalid/hana"})))
        config = repo.config.with_name(f"{LIMIT_STEM}.conf")
        _ = config.write_text(text)
        _ = config.with_name("live_settings.conf").write_text(
            "readers=fixture:sample\n" + "".join(f"# whole: 1..\n{step}_seconds=2\n"
                                              for step in ("fetch", "push", "mac_pull", "mac_write"))
        )
        _ = repo.git(repo.checkout, "add", "config")
        _ = repo.git(repo.checkout, "commit", "-qm", "Add run limit fixture")
        return config

    def incoming_config(self, source: Path, text: str | None) -> str:
        repo = self.repository
        peer = repo.root / "peer"
        _ = repo.git(repo.root, "clone", "-q", str(repo.checkout), str(peer))
        path = peer / "config" / source.name
        if text is None:
            path.unlink()
        else:
            _ = path.write_text(text)
        _ = repo.git(peer, "commit", "-qam", "Change the upstream config")
        incoming = repo.git(peer, "rev-parse", "HEAD")
        _ = repo.git(repo.checkout, "fetch", "-q", str(peer), incoming)
        return incoming

    def test_add_run_limit_uses_the_template_and_follows_the_last_limit(self) -> None:
        source = self.fixture(LIMIT_TEMPLATE + OTHER_LIMIT + LIMIT_SECTION)
        for value in ("1", "6", "2.5"):
            with self.subTest(value=value), redirect_stderr(io.StringIO()):
                self.assertEqual(tune.main([LIMIT_STEM, LIMIT_KEY, value, *LIMIT_APPROVAL]), 2)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(tune.main([LIMIT_STEM, LIMIT_KEY, "3", *LIMIT_APPROVAL]), 0)
        self.assertEqual(source.read_text(), LIMIT_TEMPLATE + OTHER_LIMIT + f"# whole: 2..5\n{LIMIT_KEY}=3\n" + LIMIT_SECTION)

    def test_remove_run_limit_removes_its_comments_and_retries_as_already_removed(self) -> None:
        source = self.fixture(LIMIT_TEMPLATE + LIMIT_ROW + OTHER_LIMIT + LIMIT_SECTION)
        arguments = [LIMIT_STEM, LIMIT_KEY, "--remove", *LIMIT_APPROVAL]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(tune.main(arguments), 0)
        self.assertEqual(source.read_text(), LIMIT_TEMPLATE + OTHER_LIMIT + LIMIT_SECTION)
        head, modified = self.repository.head(), source.stat().st_mtime_ns
        with (redirect_stdout(io.StringIO()) as output,
              mock.patch.object(live_settings, "publish", side_effect=AssertionError("Nothing to publish"))):
            self.assertEqual(tune.main(arguments), 0)
        self.assertEqual(output.getvalue(), f"already {LIMIT_KEY} removed\n")
        self.assertEqual((self.repository.head(), source.stat().st_mtime_ns), (head, modified))

    def test_remove_refuses_an_unmarked_key(self) -> None:
        source = self.fixture(LIMIT_ROW + LIMIT_SECTION)
        for key in (LIMIT_KEY, "gpu_test_slots"):
            with self.subTest(key=key), redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(tune.main([LIMIT_STEM, key, "--remove", *LIMIT_APPROVAL]), 2)
            self.assertEqual(errors.getvalue(), f"tune: {LIMIT_STEM}: {key}: removal is not allowed\n")
        self.assertEqual(source.read_text(), LIMIT_ROW + LIMIT_SECTION)
        self.assertFalse(self.repository.ssh_log.exists())

    def test_add_run_limit_refuses_an_unknown_repository(self) -> None:
        source = self.fixture(LIMIT_TEMPLATE + LIMIT_SECTION)
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(tune.main([LIMIT_STEM, "max_runs.natedev.unknown", "3", *LIMIT_APPROVAL]), 2)
        self.assertIn("unknown repository unknown", errors.getvalue())
        self.assertEqual(source.read_text(), LIMIT_TEMPLATE + LIMIT_SECTION)
        self.assertFalse(self.repository.ssh_log.exists())

    def test_write_live_refuses_to_add_a_run_limit_without_a_save(self) -> None:
        original = LIMIT_TEMPLATE + LIMIT_SECTION
        source = self.fixture(original)
        with self.assertRaisesRegex(conf.Unusable, "use Save to add a run limit"):
            _ = live_settings.write_live(LIMIT_STEM, LIMIT_KEY, SetValue("3"))
        self.assertEqual(source.read_text(), original)
        self.assertFalse(waiting_rows.journal_path().exists())

    def test_add_run_limit_accepts_a_local_repository_from_the_queue(self) -> None:
        original = LIMIT_TEMPLATE + LIMIT_SECTION
        source = self.fixture(original)
        key = "max_runs.natedev.local-repo"
        reading = queue_fixture.head_reading(fields={
            "repo_identity": "git-root:" + "1" * 40, "repository_name": "local-repo"})
        with (mock.patch.object(admission_client, "view", return_value=reading),
              mock.patch.object(limits_view, "read_history", return_value=frozenset[str]()),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(tune.main([LIMIT_STEM, "max_runs.natedev.unknown", "3", *LIMIT_APPROVAL]), 2)
            self.assertIn("unknown repository unknown", errors.getvalue())
            self.assertEqual(source.read_text(), original)
            self.assertEqual(tune.main([LIMIT_STEM, key, "3", *LIMIT_APPROVAL]), 0, errors.getvalue())
        expected = LIMIT_TEMPLATE.removesuffix("\n") + f"# whole: 2..5\n{key}=3\n\n" + LIMIT_SECTION
        self.assertEqual(source.read_text(), expected)

    def test_removal_round_trips_in_the_journal_and_restores_a_failed_write(self) -> None:
        original = LIMIT_TEMPLATE + LIMIT_ROW + LIMIT_SECTION
        source = self.fixture(original)
        change = live_settings.WaitingChange(LIMIT_STEM, LIMIT_KEY, RemoveValue(), "Remove the run limit")
        saved = live_settings.stage_save(change)
        assert isinstance(saved, live_settings.StagedSave)
        journal = waiting_rows.journal_path()
        recorded = journal.read_text()
        self.assertIn('"remove": true', recorded)
        self.assertIn('"value": null', recorded)
        with waiting_rows.locked_journal(journal) as pending:
            self.assertEqual(pending.changes, [live_settings.WaitingChange(
                LIMIT_STEM, LIMIT_KEY, RemoveValue(), change.message, save_order=saved.order)])
            self.assertEqual(pending.accepted[LIMIT_STEM][LIMIT_KEY], waiting_rows.AcceptedSave(saved.order, RemoveValue()))
            _ = source.write_text(original)
            pending.restore(self.repository.checkout, "HEAD")
        self.assertEqual(source.read_text(), LIMIT_TEMPLATE + LIMIT_SECTION)

    def test_recovery_treats_a_legacy_null_as_an_order_only_receipt(self) -> None:
        repo = self.repository
        with mock.patch.dict(os.environ, repo.env, clear=True):
            before = repo.config.read_bytes()
            journal = waiting_rows.journal_path()
            journal.parent.mkdir(parents=True, exist_ok=True)
            _ = journal.write_text(
                '{"last_order": 7, "register": {"example": {"amount": {"order": 7, "value": null}}}, "changes": []}\n'
            )
            with waiting_rows.locked_journal(journal) as pending:
                pending.restore(repo.checkout, "HEAD")
                self.assertEqual(pending.accepted["example"]["amount"], waiting_rows.AcceptedOrder(7))
            self.assertEqual(repo.config.read_bytes(), before)

    def test_mac_writes_a_removal_and_keeps_it_across_a_pull(self) -> None:
        repo = self.repository
        source = self.fixture(LIMIT_TEMPLATE + LIMIT_ROW + LIMIT_SECTION)
        mac = repo.root / "mac"
        _ = repo.git(repo.root, "clone", "-q", str(repo.checkout), str(mac))
        mac_config = mac / "config" / source.name
        commands: list[str] = []

        def write_mac(command: str, **_options: object) -> subprocess.CompletedProcess[str]:
            commands.append(command)
            return subprocess.CompletedProcess([], 0, "", "")

        with mock.patch.object(main_publish, "ssh", side_effect=write_mac):
            self.assertEqual(live_settings.write_mac(LIMIT_STEM, LIMIT_KEY, RemoveValue(), order=2),
                             f"mac: live now: {LIMIT_KEY} removed")
        command, = commands
        remote = shlex.split(command)
        self.assertEqual(remote[:1], ["LIVE_SETTINGS_SAVE_ORDER=2"])
        self.assertEqual(remote[3:], ["--remove", LIMIT_STEM, LIMIT_KEY])
        name, _, order = remote[0].partition("=")
        with (mock.patch.dict(os.environ, {**repo.env, name: order, "CONF_DIR": str(mac_config.parent),
                                         "XDG_STATE_HOME": str(mac / "state")}, clear=True),
              mock.patch("platform.system", return_value="Darwin")):
            self.assertEqual(live_settings.main(remote[3:]), 0)
            self.assertEqual(mac_config.read_text(), LIMIT_TEMPLATE + LIMIT_SECTION)
            _ = source.write_text(source.read_text().replace("gpu_test_slots=2", "gpu_test_slots=3"))
            _ = repo.git(repo.checkout, "commit", "-qam", "Change the GPU limit")
            _ = repo.git(mac, "fetch", "-q", "origin", "main")
            waiting_rows.move_to(mac, "origin/main", fast_forward=True)
            self.assertEqual(mac_config.read_text(), LIMIT_TEMPLATE + LIMIT_SECTION.replace("slots=2", "slots=3"))

    def test_mac_records_an_addition_before_the_pull_publishes_it(self) -> None:
        source = self.fixture(LIMIT_TEMPLATE + OTHER_LIMIT + LIMIT_SECTION)
        repo = self.repository
        mac = repo.root / "mac"
        _ = repo.git(repo.root, "clone", "-q", str(repo.checkout), str(mac))
        mac_config = mac / "config" / source.name
        with (mock.patch.dict(os.environ, {**repo.env, "LIVE_SETTINGS_SAVE_ORDER": "1",
                                         "CONF_DIR": str(mac_config.parent), "XDG_STATE_HOME": str(mac / "state")},
                             clear=True),
              mock.patch("platform.system", return_value="Darwin")):
            self.assertEqual(live_settings.main([LIMIT_STEM, LIMIT_KEY, "3"]), 0)
            self.assertEqual(mac_config.read_text(),
                             LIMIT_TEMPLATE + OTHER_LIMIT + f"# whole: 2..5\n{LIMIT_KEY}=3\n" + LIMIT_SECTION)
            with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
                self.assertEqual(pending.accepted[LIMIT_STEM][LIMIT_KEY],
                                 waiting_rows.AcceptedSave(1, SetValue("3"), added_run_limit=True))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(tune.main([LIMIT_STEM, LIMIT_KEY, "3", *LIMIT_APPROVAL]), 0)
        main = repo.head()
        _ = repo.git(mac, "fetch", "-q", str(repo.checkout), main)
        with mock.patch.dict(os.environ, {"CONF_DIR": str(mac_config.parent), "XDG_STATE_HOME": str(mac / "state")}):
            waiting_rows.move_to(mac, main, fast_forward=True)
            self.assertEqual(mac_config.read_text(), source.read_text())
            with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
                self.assertEqual(pending.accepted[LIMIT_STEM][LIMIT_KEY],
                                 waiting_rows.AcceptedSave(1, SetValue("3"), added_run_limit=True))
            _ = repo.git(repo.checkout, "push", "-q", "origin", "main")
            _ = repo.git(mac, "fetch", "-q", str(repo.origin), "main:refs/remotes/origin/main")
            waiting_rows.restore_live(mac)
            with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
                self.assertEqual(pending.accepted[LIMIT_STEM][LIMIT_KEY], waiting_rows.AcceptedOrder(1))

    def test_mac_keeps_a_local_edit_to_a_committed_run_limit_with_stale_origin(self) -> None:
        source = self.fixture(LIMIT_TEMPLATE + OTHER_LIMIT + LIMIT_SECTION)
        repo = self.repository
        mac = repo.root / "mac"
        _ = repo.git(repo.root, "clone", "-q", str(repo.checkout), str(mac))
        mac_config = mac / "config" / source.name
        tracking = repo.git(mac, "rev-parse", "origin/main")
        mac_environment = {"CONF_DIR": str(mac_config.parent), "XDG_STATE_HOME": str(mac / "state")}
        with (mock.patch.dict(os.environ, {**mac_environment, "LIVE_SETTINGS_SAVE_ORDER": "1"}),
              mock.patch("platform.system", return_value="Darwin")):
            self.assertEqual(live_settings.main([LIMIT_STEM, LIMIT_KEY, "3"]), 0)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(tune.main([LIMIT_STEM, LIMIT_KEY, "3", *LIMIT_APPROVAL]), 0)
        first = repo.head()
        _ = repo.git(mac, "fetch", "-q", str(repo.checkout), first)
        with mock.patch.dict(os.environ, mac_environment):
            waiting_rows.move_to(mac, first, fast_forward=True)
        self.assertEqual(mac_config.read_text(), source.read_text())
        _ = mac_config.write_text(mac_config.read_text().replace(f"{LIMIT_KEY}=3", f"{LIMIT_KEY}=4"))

        _ = source.write_text(source.read_text().replace("gpu_test_slots=2", "gpu_test_slots=3"))
        _ = repo.git(repo.checkout, "commit", "-qam", "Change the GPU limit")
        second = repo.head()
        _ = repo.git(mac, "fetch", "-q", str(repo.checkout), second)
        with mock.patch.dict(os.environ, mac_environment):
            waiting_rows.move_to(mac, second, fast_forward=True)
            with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
                self.assertEqual(pending.accepted[LIMIT_STEM][LIMIT_KEY],
                                 waiting_rows.AcceptedSave(1, SetValue("3"), added_run_limit=True))
        self.assertEqual(repo.git(mac, "rev-parse", "HEAD"), second)
        self.assertEqual(repo.git(mac, "rev-parse", "origin/main"), tracking)
        self.assertEqual(mac_config.read_text(), source.read_text().replace(f"{LIMIT_KEY}=3", f"{LIMIT_KEY}=4"))

    def test_save_writes_a_repository_known_only_to_natedev_live_on_mac(self) -> None:
        original = LIMIT_TEMPLATE + LIMIT_SECTION
        source = self.fixture(original)
        repo = self.repository
        mac = repo.root / "mac"
        _ = repo.git(repo.root, "clone", "-q", str(repo.checkout), str(mac))
        mac_config = mac / "config" / source.name
        key = "max_runs.natedev.local-repo"
        reading = queue_fixture.head_reading(fields={
            "repo_identity": "git-root:" + "1" * 40, "repository_name": "local-repo"})
        expected = LIMIT_TEMPLATE.removesuffix("\n") + f"# whole: 2..5\n{key}=3\n\n" + LIMIT_SECTION

        def ssh(command: str, *, host: str = "mac", **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(host, "mac")
            assignment, _, _, *arguments = shlex.split(command)
            name, _, order = assignment.partition("=")
            self.assertEqual(name, live_settings.SAVE_ORDER_ENV)
            self.assertEqual(arguments, ["--natedev-run-limit", LIMIT_STEM, key, "3"])
            with (mock.patch.dict(os.environ, {**repo.env, name: order, "CONF_DIR": str(mac_config.parent),
                                             "XDG_STATE_HOME": str(mac / "state")}, clear=True),
                  mock.patch("platform.system", return_value="Darwin"),
                  mock.patch.object(admission_client, "view", return_value=limits_view.ReadingState.UNAVAILABLE) as view,
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                code = live_settings.main(arguments)
                view.assert_not_called()
            return subprocess.CompletedProcess([], code, output.getvalue(), errors.getvalue())

        def publish(_checkout: Path, *, wait: bool) -> list[str]:
            self.assertTrue(wait)
            self.assertEqual(mac_config.read_text(), expected)
            return []

        with (mock.patch.object(admission_client, "view", return_value=reading) as view,
              mock.patch.object(limits_view, "read_history", return_value=frozenset[str]()),
              mock.patch.object(main_publish, "ssh", side_effect=ssh) as remote_write,
              mock.patch.object(live_settings, "publish", side_effect=publish),
              mock.patch("platform.system", return_value="Linux"), redirect_stdout(io.StringIO()) as output):
            self.assertEqual(tune.main([LIMIT_STEM, key, "3", *LIMIT_APPROVAL]), 0)
            view.assert_called_once_with()
            remote_write.assert_called_once()
        self.assertIn(f"mac: live now: {key}=3", output.getvalue())
        self.assertEqual(source.read_text(), expected)

    def test_second_save_writes_a_pending_run_limit_the_mac_missed(self) -> None:
        self.check_second_save_after_missed_mac_write(push_fails=False)

    def test_second_save_writes_the_mac_row_after_the_first_push_fails(self) -> None:
        self.check_second_save_after_missed_mac_write(push_fails=True)

    def check_second_save_after_missed_mac_write(self, *, push_fails: bool) -> None:
        original = LIMIT_TEMPLATE + LIMIT_SECTION
        source = self.fixture(original)
        repo = self.repository
        mac = repo.root / "mac"
        _ = repo.git(repo.root, "clone", "-q", str(repo.checkout), str(mac))
        mac_config = mac / "config" / source.name
        key = "max_runs.natedev.local-repo"
        reading = queue_fixture.head_reading(fields={
            "repo_identity": "git-root:" + "1" * 40, "repository_name": "local-repo"})

        def ssh(command: str, **_options: object) -> str | subprocess.CompletedProcess[str]:
            assignment, _, _, *arguments = shlex.split(command)
            name, _, order = assignment.partition("=")
            self.assertEqual(name, live_settings.SAVE_ORDER_ENV)
            if order == "1":
                return "the Mac is unavailable"
            self.assertEqual(order, "2")
            with (mock.patch.dict(os.environ, {**repo.env, name: order, "CONF_DIR": str(mac_config.parent),
                                             "XDG_STATE_HOME": str(mac / "state")}, clear=True),
                  mock.patch("platform.system", return_value="Darwin"),
                  mock.patch.object(admission_client, "view", return_value=limits_view.ReadingState.UNAVAILABLE),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                code = live_settings.main(arguments)
            return subprocess.CompletedProcess([], code, output.getvalue(), errors.getvalue())

        def push(checkout: Path, **_options: object) -> tuple[bool, str]:
            if push_fails and waiting_rows.tree_value(checkout, "HEAD", LIMIT_STEM, key) == "3":
                return False, "push refused"
            _ = repo.git(checkout, "push", "-q", "origin", "main")
            return True, "pushed"

        head, origin = repo.head(), repo.remote_tip()
        with (mock.patch.object(admission_client, "view", return_value=reading) as view,
              mock.patch.object(limits_view, "read_history", return_value=frozenset[str]()),
              mock.patch.object(main_publish, "ssh", side_effect=ssh),
              mock.patch.object(main_publish, "ready", side_effect=None if push_fails else
                                [main_publish.Refusal("main is busy"), None]),
              mock.patch.object(main_publish, "push", side_effect=push),
              mock.patch.object(live_settings, "pull_mac", return_value="mac: pulled"),
              mock.patch("platform.system", return_value="Linux"),
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(tune.main([LIMIT_STEM, key, "3", *LIMIT_APPROVAL]), 2)
            self.assertIn("push refused" if push_fails else "main is busy", errors.getvalue())
            self.assertEqual(mac_config.read_text(), original)
            if push_fails:
                self.assertNotEqual(repo.head(), head)
                self.assertEqual(waiting_rows.tree_value(repo.checkout, "HEAD", LIMIT_STEM, key), "3")
            else:
                self.assertEqual(repo.head(), head)
            self.assertEqual(repo.remote_tip(), origin)
            self.assertEqual(tune.main([LIMIT_STEM, key, "4", *LIMIT_APPROVAL]), 0)
            view.assert_called_once_with()
        self.assertIn(f"mac: live now: {key}=4", output.getvalue())
        self.assertEqual(mac_config.read_text(), source.read_text())
        self.assertEqual(conf.settings(mac_config.read_text())[key].value, "4")
        self.assertEqual(repo.remote_tip(), repo.head())
        with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
            self.assertEqual(pending.accepted[LIMIT_STEM][key], waiting_rows.AcceptedOrder(2))

    def test_direct_mac_receiver_refuses_an_unknown_run_limit(self) -> None:
        original = LIMIT_TEMPLATE + LIMIT_SECTION
        source = self.fixture(original)
        arguments = [LIMIT_STEM, "max_runs.natedev.unknown", "3"]
        with (mock.patch("platform.system", return_value="Darwin"),
              mock.patch.dict(os.environ, {live_settings.SAVE_ORDER_ENV: "1"}),
              mock.patch.object(main_publish, "ssh") as ssh,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(live_settings.main(arguments), 1)
            self.assertIn("unknown repository unknown", errors.getvalue())
            ssh.assert_not_called()
        self.assertEqual(source.read_text(), original)
        self.assertFalse(waiting_rows.journal_path().exists())

    def test_direct_receiver_records_a_run_limit_addition_without_an_order(self) -> None:
        source = self.fixture(LIMIT_TEMPLATE + OTHER_LIMIT + LIMIT_SECTION)
        with mock.patch("platform.system", return_value="Linux"):
            self.assertEqual(live_settings.main([LIMIT_STEM, LIMIT_KEY, "3"]), 0)
        self.assertEqual(source.read_text(),
                         LIMIT_TEMPLATE + OTHER_LIMIT + f"# whole: 2..5\n{LIMIT_KEY}=3\n" + LIMIT_SECTION)
        with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
            self.assertEqual(pending.accepted[LIMIT_STEM][LIMIT_KEY],
                             waiting_rows.AcceptedSave(0, SetValue("3"), added_run_limit=True))

    def test_model_color_flag_does_not_allow_an_unknown_run_limit(self) -> None:
        original = LIMIT_TEMPLATE + LIMIT_SECTION
        source = self.fixture(original)
        for system, order in (("Linux", "0"), ("Darwin", "1")):
            with (self.subTest(system=system), mock.patch("platform.system", return_value=system),
                  mock.patch.dict(os.environ, {live_settings.SAVE_ORDER_ENV: order}),
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(live_settings.main([
                    "--accepted-model-color", LIMIT_STEM, "max_runs.natedev.unknown", "3"]), 1)
                self.assertIn("unknown repository unknown", errors.getvalue())
                self.assertEqual(source.read_text(), original)
                self.assertFalse(waiting_rows.journal_path().exists())

    def test_run_limit_subjects_use_missing_and_removed(self) -> None:
        _ = self.fixture(LIMIT_TEMPLATE + LIMIT_SECTION)
        repo = self.repository
        for value, subject in (("3", "<missing> -> 3"), ("4", "3 -> 4"), ("--remove", "4 -> <removed>")):
            with self.subTest(value=value), redirect_stdout(io.StringIO()):
                self.assertEqual(tune.main([LIMIT_STEM, LIMIT_KEY, value, *LIMIT_APPROVAL]), 0)
                self.assertEqual(repo.git(repo.checkout, "log", "-1", "--format=%s"),
                                 f"tune({LIMIT_STEM}): {LIMIT_KEY} {subject}")

    def test_queued_mac_pull_removes_the_run_limit_and_records_its_order(self) -> None:
        repo = self.repository
        source = self.fixture(LIMIT_TEMPLATE + LIMIT_ROW + LIMIT_SECTION)
        mac = repo.root / "mac"
        _ = repo.git(repo.root, "clone", "-q", str(repo.checkout), str(mac))
        _ = (repo.root / "OFFLINE").write_text("")
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(tune.main([LIMIT_STEM, LIMIT_KEY, "--remove", *LIMIT_APPROVAL]), 0)
        self.assertIn("mac: queued", output.getvalue())
        self.assertIsInstance(main_publish.read_queue(), main_publish.PendingMacPull)
        _ = repo.git(mac, "fetch", "-q", "origin", "main")
        mac_config = mac / "config" / source.name
        with mock.patch.dict(os.environ, {"CONF_DIR": str(mac_config.parent), "XDG_STATE_HOME": str(mac / "state")}):
            waiting_rows.move_to(mac, "origin/main", fast_forward=True)
            self.assertEqual(mac_config.read_text(), LIMIT_TEMPLATE + LIMIT_SECTION)
            with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
                self.assertGreater(pending.order(LIMIT_STEM, LIMIT_KEY), 0)

    def test_queued_mac_pull_gets_the_added_row_and_its_order(self) -> None:
        source = self.fixture(LIMIT_TEMPLATE + OTHER_LIMIT + LIMIT_SECTION)
        repo = self.repository
        mac = repo.root / "mac"
        _ = repo.git(repo.root, "clone", "-q", str(repo.checkout), str(mac))
        _ = (repo.root / "OFFLINE").write_text("")
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(tune.main([LIMIT_STEM, LIMIT_KEY, "3", *LIMIT_APPROVAL]), 0)
        self.assertIn("mac: queued", output.getvalue())
        self.assertIsInstance(main_publish.read_queue(), main_publish.PendingMacPull)
        main = repo.head()
        _ = repo.git(mac, "fetch", "-q", str(repo.checkout), main)
        mac_config = mac / "config" / source.name
        with mock.patch.dict(os.environ, {"CONF_DIR": str(mac_config.parent), "XDG_STATE_HOME": str(mac / "state")}):
            waiting_rows.move_to(mac, main, fast_forward=True)
            self.assertEqual(mac_config.read_text(), source.read_text())
            with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
                self.assertEqual(pending.accepted[LIMIT_STEM][LIMIT_KEY], waiting_rows.AcceptedOrder(1))

    def test_admission_reads_no_limit_before_the_removal_is_published(self) -> None:
        config = self.repository.root / "memory.conf"
        queue_fixture.write_memory_config(config)
        before = config.read_text() + "\n" + LIMIT_TEMPLATE + LIMIT_ROW + "max_runs.exempt_unit=natemerge\n"
        _ = self.fixture(before)
        limits = admission_records.read_memory_config().policy.repository_runs
        self.assertEqual(limits.for_repository("natedev", "hana"), admission_records.RepositoryRunLimit(2))
        _ = live_settings.stage_save(live_settings.WaitingChange(
            LIMIT_STEM, LIMIT_KEY, RemoveValue(), "Remove the run limit"))
        limits = admission_records.read_memory_config().policy.repository_runs
        self.assertEqual(limits.for_repository("natedev", "hana"), admission_records.NoRepositoryRunLimit())

    def test_a_new_limit_can_replace_a_removal_before_publication(self) -> None:
        source = self.fixture(LIMIT_TEMPLATE + LIMIT_ROW + OTHER_LIMIT + LIMIT_SECTION)
        _ = live_settings.stage_save(live_settings.WaitingChange(
            LIMIT_STEM, LIMIT_KEY, RemoveValue(), "Remove the run limit"))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(tune.main([LIMIT_STEM, LIMIT_KEY, "3", *LIMIT_APPROVAL]), 0)
        self.assertEqual(source.read_text(), LIMIT_TEMPLATE + LIMIT_ROW.replace("=2", "=3") + OTHER_LIMIT + LIMIT_SECTION)

    def test_a_pull_keeps_a_local_range_edit_to_an_existing_limit(self) -> None:
        original = LIMIT_TEMPLATE + f"# whole: 1..\n{LIMIT_KEY}=2\n" + LIMIT_SECTION
        source = self.fixture(original)
        repo = self.repository
        head = repo.head()
        peer = repo.root / "peer"
        _ = repo.git(repo.root, "clone", "-q", str(repo.checkout), str(peer))
        _ = (peer / "config" / source.name).write_text(original.replace("gpu_test_slots=2", "gpu_test_slots=3"))
        _ = repo.git(peer, "commit", "-qam", "Change the GPU limit")
        incoming = repo.git(peer, "rev-parse", "HEAD")
        _ = repo.git(repo.checkout, "fetch", "-q", str(peer), incoming)
        _ = live_settings.stage_save(live_settings.WaitingChange(
            LIMIT_STEM, LIMIT_KEY, SetValue("3"), "Set the run limit"))
        local = source.read_text().replace("# whole: 1..", "# whole: 2..5")
        _ = source.write_text(local)

        with self.assertRaisesRegex(OSError, "has local edits other than setting values"):
            waiting_rows.move_to(repo.checkout, incoming, fast_forward=True)
        self.assertEqual(repo.head(), head)
        self.assertEqual(source.read_text(), local)

    def test_a_pending_limit_publishes_after_main_removes_its_row(self) -> None:
        without_limit = LIMIT_TEMPLATE + OTHER_LIMIT + LIMIT_SECTION
        source = self.fixture(LIMIT_TEMPLATE + LIMIT_ROW + OTHER_LIMIT + LIMIT_SECTION)
        repo = self.repository
        relative = f"config/{source.name}"
        incoming = self.incoming_config(source, without_limit)
        saved = live_settings.stage_save(live_settings.WaitingChange(
            LIMIT_STEM, LIMIT_KEY, SetValue("3"), "Set the run limit"))
        assert isinstance(saved, live_settings.StagedSave)

        waiting_rows.move_to(repo.checkout, incoming, fast_forward=True)
        added = f"# whole: 2..5\n{LIMIT_KEY}=3\n"
        expected = without_limit.replace(LIMIT_SECTION, added + LIMIT_SECTION)
        self.assertEqual(source.read_text(), expected)
        _ = live_settings.publish(repo.checkout, wait=True)
        self.assertEqual(source.read_text(), expected)
        self.assertEqual(waiting_rows.show(repo.checkout, "HEAD", relative), expected)
        with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
            self.assertEqual(pending.accepted[LIMIT_STEM][LIMIT_KEY], waiting_rows.AcceptedOrder(saved.order))

    def test_a_pull_records_a_replayed_limit_with_an_inline_comment(self) -> None:
        without_limit = LIMIT_TEMPLATE + OTHER_LIMIT + LIMIT_SECTION
        source = self.fixture(LIMIT_TEMPLATE + LIMIT_ROW + OTHER_LIMIT + LIMIT_SECTION)
        repo = self.repository
        incoming = self.incoming_config(source, without_limit)
        saved = live_settings.stage_save(live_settings.WaitingChange(
            LIMIT_STEM, LIMIT_KEY, SetValue("3"), "Set the run limit"))
        assert isinstance(saved, live_settings.StagedSave)
        row = f"{LIMIT_KEY}=3  # Keep this comment.\n"
        _ = source.write_text(source.read_text().replace(f"{LIMIT_KEY}=3\n", row))
        expected = without_limit.replace(LIMIT_SECTION, "# whole: 2..5\n" + row + LIMIT_SECTION)

        def fail_replay(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if path == source and text == expected:
                raise OSError("The replay write failed")
            write_text_atomic(path, text, new_file_mode=new_file_mode)

        with (mock.patch.object(waiting_rows, "write_text_atomic", side_effect=fail_replay),
              self.assertRaisesRegex(OSError, "The replay write failed")):
            waiting_rows.move_to(repo.checkout, incoming, fast_forward=True)
        self.assertEqual(repo.head(), incoming)
        self.assertTrue(waiting_rows.move_marker(repo.checkout).exists())
        with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
            self.assertEqual(pending.accepted[LIMIT_STEM][LIMIT_KEY],
                             waiting_rows.AcceptedSave(saved.order, SetValue("3"), added_run_limit=True))
        waiting_rows.restore_live(repo.checkout)
        self.assertEqual(source.read_text(), expected)
        self.assertFalse(waiting_rows.move_marker(repo.checkout).exists())
        _ = live_settings.publish(repo.checkout, wait=True)
        self.assertEqual(waiting_rows.show(repo.checkout, "HEAD", f"config/{source.name}"), expected)

    def test_a_pull_keeps_the_addition_until_its_save_is_published(self) -> None:
        without_limit = LIMIT_TEMPLATE + OTHER_LIMIT + LIMIT_SECTION
        source = self.fixture(without_limit)
        repo = self.repository
        incoming = self.incoming_config(source, LIMIT_TEMPLATE + OTHER_LIMIT + LIMIT_ROW + LIMIT_SECTION)
        saved = live_settings.stage_save(live_settings.WaitingChange(
            LIMIT_STEM, LIMIT_KEY, SetValue("3"), "Add the run limit"))
        assert isinstance(saved, live_settings.StagedSave)

        waiting_rows.move_to(repo.checkout, incoming, fast_forward=True)
        expected = LIMIT_TEMPLATE + OTHER_LIMIT + LIMIT_ROW.replace("=2", "=3") + LIMIT_SECTION
        self.assertEqual(source.read_text(), expected)
        with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
            self.assertEqual(pending.accepted[LIMIT_STEM][LIMIT_KEY],
                             waiting_rows.AcceptedSave(saved.order, SetValue("3"), added_run_limit=True))
        _ = live_settings.publish(repo.checkout, wait=True)
        with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
            self.assertEqual(pending.accepted[LIMIT_STEM][LIMIT_KEY], waiting_rows.AcceptedOrder(saved.order))

    def test_a_pull_refuses_to_remove_the_file_with_a_pending_limit(self) -> None:
        source = self.fixture(LIMIT_TEMPLATE + LIMIT_ROW + LIMIT_SECTION)
        repo = self.repository
        head = repo.head()
        incoming = self.incoming_config(source, None)
        _ = live_settings.stage_save(live_settings.WaitingChange(
            LIMIT_STEM, LIMIT_KEY, SetValue("3"), "Set the run limit"))
        local = source.read_text()
        with self.assertRaisesRegex(OSError, "the target removes a file with waiting rows"):
            waiting_rows.move_to(repo.checkout, incoming, fast_forward=True)
        self.assertEqual(repo.head(), head)
        self.assertEqual(source.read_text(), local)

    def test_a_pull_refuses_to_remove_a_pending_limit_and_its_template(self) -> None:
        source = self.fixture(LIMIT_TEMPLATE + LIMIT_ROW + LIMIT_SECTION)
        repo = self.repository
        head = repo.head()
        incoming = self.incoming_config(source, LIMIT_SECTION)
        _ = live_settings.stage_save(live_settings.WaitingChange(
            LIMIT_STEM, LIMIT_KEY, SetValue("3"), "Set the run limit"))
        local = source.read_bytes()
        with self.assertRaisesRegex(OSError, "the run limit template is missing"):
            waiting_rows.move_to(repo.checkout, incoming, fast_forward=True)
        self.assertEqual(repo.head(), head)
        self.assertEqual(source.read_bytes(), local)
        self.assertFalse(waiting_rows.move_marker(repo.checkout).exists())

    def test_a_new_limit_publishes_with_its_inline_comment(self) -> None:
        original = LIMIT_TEMPLATE + OTHER_LIMIT + LIMIT_SECTION
        source = self.fixture(original)
        repo = self.repository
        peer = repo.root / "peer"
        relative = f"config/{source.name}"
        _ = repo.git(repo.root, "clone", "-q", str(repo.checkout), str(peer))
        _ = (peer / relative).write_text(original.replace("gpu_test_slots=2", "gpu_test_slots=3"))
        _ = repo.git(peer, "commit", "-qam", "Change the GPU limit")
        incoming = repo.git(peer, "rev-parse", "HEAD")
        _ = repo.git(repo.checkout, "fetch", "-q", str(peer), incoming)
        _ = live_settings.stage_save(live_settings.WaitingChange(
            LIMIT_STEM, LIMIT_KEY, SetValue("2"), "Add the run limit"))
        _ = live_settings.stage_save(live_settings.WaitingChange(
            LIMIT_STEM, LIMIT_KEY, SetValue("3"), "Set the run limit"))
        added = f"# whole: 2..5\n{LIMIT_KEY} = 3  # Keep this comment.\n"
        expected = LIMIT_TEMPLATE + OTHER_LIMIT + added + LIMIT_SECTION
        _ = source.write_text(expected)
        waiting_rows.move_to(repo.checkout, incoming, fast_forward=True)
        expected = expected.replace("gpu_test_slots=2", "gpu_test_slots=3")
        self.assertEqual(source.read_text(), expected)
        _ = live_settings.publish(repo.checkout, wait=True)
        self.assertEqual(source.read_text(), expected)
        self.assertEqual(waiting_rows.show(repo.checkout, "HEAD", relative), expected)

    def test_add_then_remove_keeps_the_missing_final_newline(self) -> None:
        original = (LIMIT_TEMPLATE + OTHER_LIMIT).rstrip("\n")
        source = self.fixture(original)
        repo = self.repository
        _ = live_settings.stage_save(live_settings.WaitingChange(
            LIMIT_STEM, LIMIT_KEY, SetValue("3"), "Set the run limit"))
        _ = live_settings.stage_save(live_settings.WaitingChange(
            LIMIT_STEM, LIMIT_KEY, RemoveValue(), "Remove the run limit"))
        self.assertEqual(source.read_text(), original)
        _ = live_settings.publish(repo.checkout, wait=True)
        self.assertEqual(source.read_text(), original)
        self.assertEqual(waiting_rows.show(repo.checkout, "HEAD", f"config/{source.name}"), original)


if __name__ == "__main__":
    _ = unittest.main()
