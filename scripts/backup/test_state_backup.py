"""Check backup and restore with private folders and local substitutes."""
from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, chdir, closing, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from io import BytesIO, StringIO
import json
import os
import shutil
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from typing import cast, final, override
from uuid import uuid4
import unittest
from unittest.mock import patch

from scripts.accounts import accounts, moves, pane_moves, role_map, unit_watchdog
from scripts.accounts.test_role_map import set_fixture_test_route
from scripts.agents import catch_up, pane_record, remote, restart, stop_resume
from scripts.agents.stop_results import ClaudeUp, shutdown_state_root
from scripts.aws_target import ledger
from scripts.aws_target.ledger_test_support import install_cost_settings
from scripts.backup import state_backup, state_backup_peer
from scripts.backup.state_backup import ALERT_KEY, READ_BLOCK_SIZE, LastBackup, checksum_path
from scripts.backup.state_backup_test_support import submit_recovery_fixture
from scripts.direct import pass_record, phase_reservation, progress_history
from scripts.herdr import pane_reader, herdr, worker_panes
from scripts.lib import session_folder
from scripts.lib.fork_test_support import forked_main
from scripts.lib.atomic_file import AtomicPublicationFailed, prepared_replacement
from scripts.production import showrunners, staff
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE


ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "scripts/backup/state_backup.py"
PEER_TOOL = ROOT / "scripts/backup/state_backup_peer.py"


class SwitchDestinationProofTests(unittest.TestCase):
    def test_peer_publication_requires_saved_pane_proof(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        operation = uuid4().hex
        member, native, destination = (staff.StaffId(str(uuid4())) for _ in range(3))
        row = staff.StaffRow(member, "test_producer", "i1716-gomez-8-peer-proof", staff.STAFF_ROOT,
                             current_session=native, ownership=staff.RecordedOwnership(1, "claude", "natedev", fenced=True))
        proof = staff.NativeOwnerStart("codex", "natedev", datetime.now(UTC))
        owner = state_backup_peer.ProvedRestoreOwner(row, destination, proof, staff.SessionHome(directory))
        fence = state_backup_peer.PeerRecoveryFence(operation, {member: 1}, frozenset())
        journal = stop_resume.ProfileSwitchJournal(row, proof.started_at, stop_resume.ProfileSwitchStep.DESTINATION_PROVED,
            pane="w1:p1", destination=destination, herdr_session="fixture", terminal_id="saved")
        path = directory / "profile-switches" / moves.native_row_key(operation) / moves.native_row_key(member)
        with (patch.object(state_backup_peer, "shutdown_state_root", return_value=directory),
              patch.object(state_backup_peer, "_lock_local_recovery_members", return_value=nullcontext()),
              patch.object(state_backup_peer, "_recheck_recovery_claims"),
              patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(herdr, "shared_session", return_value="fixture"),
              patch.object(herdr.Herdr, "command_terminal", return_value="replacement") as terminal,
              patch.object(herdr.Herdr, "foreground_launch") as foreground,
              patch.object(staff, "publish_switch_owner") as publish):
            replace(journal, version=0).save(path)
            with self.assertRaisesRegex(state_backup.BackupRefused, "no proved destination pane"):
                state_backup_peer._publish_recovery_owner(owner, fence)  # pyright: ignore[reportPrivateUsage]
            terminal.assert_not_called()
            journal.save(path)
            with self.assertRaisesRegex(state_backup.BackupRefused, "terminal does not match"):
                state_backup_peer._publish_recovery_owner(owner, fence)  # pyright: ignore[reportPrivateUsage]
        foreground.assert_not_called()
        publish.assert_not_called()


@final
class StateBackupTests(unittest.TestCase):
    root: Path = Path()
    source: Path = Path()
    mac_folder: Path = Path()
    state: Path = Path()
    last_path: Path = Path()
    ssh_log: Path = Path()
    send_log: Path = Path()
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        home = self.root / "home"
        mac_home = self.root / "mac"
        mac_home.mkdir()
        self.mac_folder = mac_home / "backup folder/aws-state"
        self.source = home / ".local/state/build-targets/aws"
        self.source.mkdir(parents=True)
        self.state = self.root / "state/state-backup"
        self.last_path = self.state / "last.json"
        self.ssh_log = self.root / "ssh.log"
        self.send_log = self.root / "send.log"
        programs = self.root / "bin"
        programs.mkdir()
        config = self.root / "config"
        config.mkdir()
        _ = shutil.copyfile(ROOT / "config/machines.conf", config / "machines.conf")
        template = (ROOT / "config/state_backup.conf").read_text(encoding="utf-8")
        _ = (config / "state_backup.conf").write_text(
            template.replace("mac.folder = ~/backups/natedev/aws-state", "mac.folder = ~/backup folder/aws-state"),
            encoding="utf-8",
        )
        _ = (config / "build_targets.conf").write_text("""\
targets = natedev,mac
kind.natedev = local
platform.natedev = linux
kind.mac = ssh
platform.mac = macos
settings.mac = fixture-mac.conf
""" + UNREACHABLE_WAIT_FIXTURE, encoding="utf-8")
        _ = (config / "fixture-mac.conf").write_text("""\
host = fixture-mac
# range: 5e-324..
connect_timeout_s = 8.5
# range: 5e-324..
leftover_timeout_s = 10
""", encoding="utf-8")
        self.env = {
            "HOME": str(home),
            "CONF_DIR": str(config),
            "XDG_STATE_HOME": str(self.state.parent),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "PATH": os.pathsep.join([str(programs), os.environ["PATH"]]),
            "PYTHONPATH": str(ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
            "TMPDIR": str(self.root),
            "FIXTURE_MAC_HOME": str(mac_home),
            "FIXTURE_SSH_LOG": str(self.ssh_log),
            "FIXTURE_PEER_TRANSFERS": str(self.root / "peer-transfers.log"),
            "FIXTURE_SEND_LOG": str(self.send_log),
            "FIXTURE_PENDING_ALERT": str(self.state / "alert-pending"),
            "FIXTURE_EXPECTED_MAC_HOST": "fixture-mac",
        }
        self.write_program(programs / "ssh", r"""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

assert sys.argv[1:-1] == ["-o", "BatchMode=yes", "-o", "ConnectTimeout=9", "--", os.environ["FIXTURE_EXPECTED_MAC_HOST"]]
with open(os.environ["FIXTURE_SSH_LOG"], "a", encoding="utf-8") as log:
    log.write("ssh\n")
if os.environ.get("FIXTURE_PEER_DISCONNECTED"):
    sys.exit(255)
if status := os.environ.get("FIXTURE_SSH_EXIT"):
    sys.exit(int(status))
remote = shlex.split(sys.argv[-1])
if remote == ["true"]:
    sys.exit(0)
if remote[:2] == ["$HOME/.claude/scripts/lib/py", "-c"]:
    session, pane, terminal, native, family = remote[-5:]
    fixtures = json.loads(Path(os.environ["FIXTURE_PEER_PROCESSES"]).read_text())
    proof = fixtures.get(pane)
    assert "ProfileSwitchPane" in remote[2]
    if session != "fixture" or terminal != "terminal-" + pane or proof is None or proof[:2] != [native, family]:
        sys.exit(1)
    print(json.dumps(proof[2]))
    sys.exit(0)
peer_transfer = remote[3] == "state-backup-peer"
if peer_transfer:
    with open(os.environ["FIXTURE_PEER_TRANSFERS"], "a", encoding="utf-8") as log:
        log.write(remote[5] + "\n")
os.environ["HOME"] = os.environ["FIXTURE_MAC_HOME"]
command = ["/bin/sh", "-c", sys.argv[-1]]
if peer_transfer and remote[5] == os.environ.get("FIXTURE_DROP_ACK_FOR"):
    subprocess.run(command, check=True)
    sys.exit(255)
os.execv("/bin/sh", command)
""")
        self.write_program(programs / "shasum", """
import hashlib
import os
import sys

assert sys.argv[1:3] == ["-a", "256"]
with open(sys.argv[3], "rb") as file:
    digest = hashlib.file_digest(file, "sha256").hexdigest()
if os.environ.get("FIXTURE_BAD_MAC_DIGEST"):
    digest = "0" * 64
print(digest, "", sys.argv[3])
""")
        self.write_program(home / ".claude/scripts/message/send.py", r"""
import json
import os
import sys

if sys.argv[1] != "retire" and os.environ.get("FIXTURE_REQUIRE_PENDING_ALERT"):
    assert os.path.isfile(os.environ["FIXTURE_PENDING_ALERT"])
with open(os.environ["FIXTURE_SEND_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:]) + "\n")
""")

    def write_program(self, path: Path, program: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(f"#!{sys.executable}\n{program}", encoding="utf-8")
        path.chmod(0o700)

    def put(self, name: str, contents: bytes = b"fixture data") -> None:
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_bytes(contents)

    def put_ledger(self, description: str = "fixture") -> None:
        book = ledger.CostLedger(self.source)
        book.record_inventory(ledger.ResourceInventory(
            0, (ledger.PricedResource("storage", Decimal(0)),), description))

    def replace_setting(self, name: str, old_line: str, new_line: str) -> None:
        path = self.root / "config" / name
        content = path.read_text(encoding="utf-8")
        self.assertIn(old_line, content)
        _ = path.write_text(content.replace(old_line, new_line), encoding="utf-8")

    def command(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        """Run the backup command in this process with the command line's environment and folder.

        Each child of the command captures its own output, so the two streams hold all of it.
        """
        output, errors = StringIO(), StringIO()
        peer = arguments[0].startswith("peer-")
        with patch.dict(os.environ, self.env, clear=True), chdir(self.root), \
                redirect_stdout(output), redirect_stderr(errors):
            status = (state_backup_peer if peer else state_backup).main(list(arguments))
        return subprocess.CompletedProcess([str(PEER_TOOL if peer else TOOL), *arguments],
                                           status, output.getvalue(), errors.getvalue())

    def command_line(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        tool = PEER_TOOL if arguments[0].startswith("peer-") else TOOL
        return subprocess.run(
            [sys.executable, str(tool), *arguments], cwd=self.root, env=self.env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=20,
        )

    def backup(self) -> LastBackup:
        result = self.command("run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return cast(LastBackup, json.loads(self.last_path.read_text(encoding="utf-8")))

    def backup_manifest(self) -> LastBackup:
        """Run the backup with a successful receiver for tests of file selection."""
        with patch.object(state_backup, "receive_on_mac", autospec=True):
            return self.backup()

    def check_run_failed(self, result: subprocess.CompletedProcess[str], message: str) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(message, result.stderr)
        self.assertFalse(list(self.state.glob("backup-*")))

    def alerts(self) -> list[list[str]]:
        return [cast(list[str], json.loads(row)) for row in self.send_log.read_text(encoding="utf-8").splitlines()]

    def make_archive(self, *members: tarfile.TarInfo) -> Path:
        archive = self.root / "fixture.tar.gz"
        with tarfile.open(archive, "w:gz") as bundle:
            for member in members:
                bundle.addfile(member, BytesIO(b""))
        self.write_checksum(archive)
        return archive

    def write_checksum(self, archive: Path) -> None:
        digest = sha256(archive.read_bytes()).hexdigest()
        _ = checksum_path(archive).write_text(f"{digest}  {archive.name}\n", encoding="ascii")

    def test_include_and_exclude_use_relative_paths_and_skip_symlinks(self) -> None:
        included = (
            "cost-ledger.json", "charges/2026-01-15.json", "gate-trial-id.txt", "affinity/zone",
            "release-evidence/region/day/value", "hana/executions/id.txt", "paired-trials/day/run/result.json",
        )
        for name in included[1:] + ("notes.txt", "charges/day/nested.json", "other/cost-ledger.json"):
            self.put(name)
        self.put_ledger()
        self.put("paired-trials/day/run/launch.json", b"X-Amz-Signature=excluded")
        self.put("hana/executions/id.json", b"X-Amz-Credential=excluded")
        outside = self.root / "outside"
        outside.mkdir()
        _ = (outside / "private").write_bytes(b"X-Amz-Signature=outside")
        (self.source / "gate-trial-link.json").symlink_to(outside / "private")
        (self.source / "affinity/link").symlink_to(outside, target_is_directory=True)
        os.mkfifo(self.source / "gate-trial-pipe.txt")
        self.assertEqual(set(self.backup_manifest()["manifest"]["files"]), set(included))

    def test_excluded_provider_locks_logs_and_markers_do_not_refuse_backup(self) -> None:
        self.replace_setting("state_backup.conf", "include.patterns = cost-ledger.json", "include.patterns = ** cost-ledger.json")
        self.put_ledger()
        self.put("hana/unlisted.txt")
        for name in ("hana/provider/x.json", "release-evidence/worker.lock", "paired-trials/a/b/worker.log",
                     "worker.lock", "worker.log", "up", "gate-up", "unreachable_until"):
            self.put(name, b"X-Amz-Signature=excluded")
        self.assertEqual(set(self.backup_manifest()["manifest"]["files"]), {"cost-ledger.json", "hana/unlisted.txt"})
        self.assertFalse(self.send_log.exists())

    def test_backup_skips_atomic_writer_temporary_files(self) -> None:
        self.put("paired-trials/a/b/result.json")
        launch = self.source / "paired-trials/a/b/launch.json"
        evidence = self.source / "release-evidence/event.json"
        with (prepared_replacement(launch, "X-Amz-Signature=fixture", mode=0o600) as launch_stage,
              prepared_replacement(evidence, "AWS_SESSION_TOKEN=fixture", mode=0o600) as evidence_stage):
            self.assertTrue(launch_stage.is_file())
            self.assertTrue(evidence_stage.is_file())
            self.assertEqual(set(self.backup_manifest()["manifest"]["files"]), {"paired-trials/a/b/result.json"})
        self.assertFalse(self.send_log.exists())

    def test_backup_and_restore_pair_the_ledger_with_the_sqlite_snapshot(self) -> None:
        now = int(datetime(2026, 1, 15, tzinfo=UTC).timestamp())
        legacy = ledger.CostLedger(self.root / "legacy")
        settings = self.root / "config" / "aws_target.conf"
        install_cost_settings(settings)
        legacy.record_inventory(ledger.ResourceInventory(now, (ledger.PricedResource("storage", Decimal(0)),), "fixture"))
        request = ledger.GateReservation("closed", now, now + 3600, Decimal(1), Decimal(0),
                                         ledger.GateRunning("i-closed"), region="us-east-2", instance_type="m7a.4xlarge")
        with legacy.transaction() as state:
            state.gate_reservations.extend((request, replace(request, attempt="pending", state=ledger.GateRunning("i-pending"))))
        legacy.stage_gate_start(self.source, settings, now)
        book = ledger.CostLedger(self.source)
        name = ledger.GATE_BOOKING_HISTORY_NAME
        replace_file = os.replace

        def stop_ledger_replacement(source: Path, target: Path) -> None:
            if target == book.path:
                raise OSError("fixture publication stopped")
            replace_file(source, target)

        with closing(sqlite3.connect(self.source / name)) as live:
            self.assertEqual(live.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            live.execute("BEGIN").close()
            self.assertEqual(live.execute("SELECT count(*) FROM bookings").fetchone(), (0,))
            book.resolve_gate("closed", ledger.GateTerminated(now + 600, "i-closed"), settings_path=settings)
            before = book.path.read_bytes()
            with patch.object(os, "replace", side_effect=stop_ledger_replacement):
                with self.assertRaisesRegex(AtomicPublicationFailed, "fixture publication stopped"):
                    book.resolve_gate("pending", ledger.GateTerminated(now + 600, "i-pending"), settings_path=settings)
            self.assertEqual(book.path.read_bytes(), before)
            self.assertGreater((self.source / (name + "-wal")).stat().st_size, 0)
            last = self.backup()
        self.assertEqual(set(last["manifest"]["files"]), {name, book.path.name})
        directory = self.root / "restored"
        result = self.command("restore", str(self.mac_folder / last["archive"]), "--into", str(directory))
        self.assertEqual(result.returncode, 0, result.stderr)
        restored = ledger.CostLedger(directory)
        self.assertEqual(restored.read_snapshot(), book.read_snapshot())
        self.assertEqual([row.attempt for row in restored.read_open_gate_evidence().gate_reservations], ["pending"])
        self.assertEqual(restored.read_gate_booking("closed"), book.read_gate_booking("closed"))
        with closing(sqlite3.connect(directory / name)) as saved:
            self.assertEqual(saved.execute("SELECT attempt FROM bookings ORDER BY booking_number").fetchall(),
                             [("closed",), ("pending",)])

        incomplete = self.root / "incomplete.tar.gz"
        with tarfile.open(incomplete, "w:gz") as bundle:
            bundle.add(book.path, arcname=book.path.name)
        self.write_checksum(incomplete)
        missing_history = self.root / "missing-history"
        result = self.command("restore", str(incomplete), "--into", str(missing_history))
        self.assertIn("the gate ledger and history do not match", result.stderr)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(missing_history.exists())

    def test_restore_rejects_sqlite_history_from_another_ledger(self) -> None:
        now = int(datetime(2026, 1, 15, tzinfo=UTC).timestamp())
        legacy = ledger.CostLedger(self.root / "legacy")
        settings = self.root / "config" / "aws_target.conf"
        install_cost_settings(settings)
        legacy.record_inventory(ledger.ResourceInventory(now, (ledger.PricedResource("storage", Decimal(0)),), "fixture"))
        legacy.observe(ledger.InstanceObservation(now, "terminated", "fixture"))
        legacy.stage_gate_start(self.source, settings, now)
        other = self.root / "other"
        legacy.stage_gate_start(other, settings, now)
        name = ledger.GATE_BOOKING_HISTORY_NAME
        archive = self.root / "wrong-history.tar.gz"
        with tarfile.open(archive, "w:gz") as bundle:
            bundle.add(self.source / legacy.path.name, arcname=legacy.path.name)
            bundle.add(other / name, arcname=name)
        self.write_checksum(archive)
        destination = self.root / "wrong-history"
        result = self.command("restore", str(archive), "--into", str(destination))
        self.assertEqual(result.returncode, 1)
        self.assertIn("the gate ledger and history do not match", result.stderr)
        self.assertFalse(destination.exists())

    def test_unreadable_ledger_cannot_hide_history_or_enter_a_restore(self) -> None:
        book = ledger.CostLedger(self.source)
        history = self.source / ledger.GATE_BOOKING_HISTORY_NAME
        self.put(book.path.name, b'{"version": 3,')
        with closing(sqlite3.connect(history)) as db:
            db.execute("CREATE TABLE fixture(id INTEGER)").close()
        result = self.command("run")
        self.check_run_failed(result, "the cost ledger is unreadable")
        archive = self.root / "unreadable.tar.gz"
        with tarfile.open(archive, "w:gz") as bundle:
            bundle.add(book.path, arcname=book.path.name)
        self.write_checksum(archive)
        destination = self.root / "restore"
        result = self.command("restore", str(archive), "--into", str(destination))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("the cost ledger is unreadable", result.stderr)
        self.assertFalse(destination.exists())

    def test_backup_refuses_a_truncated_ledger_without_history(self) -> None:
        self.put("cost-ledger.json", b'{"version": 3,')
        self.check_run_failed(self.command("run"), "the cost ledger is unreadable")
        self.assertFalse(self.ssh_log.exists())
        self.assertFalse(self.last_path.exists())

    def test_second_run_is_unchanged_and_status_lists_last_copy(self) -> None:
        # The empty status starts the script itself, so the command line start keeps its test.
        empty = self.command_line("status")
        self.assertEqual((empty.returncode, empty.stdout, empty.stderr), (0, "no saved backup\n", ""))
        self.put_ledger()
        last = self.backup()
        result = self.command("run")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "unchanged\n", ""))
        self.assertEqual(self.ssh_log.read_text(encoding="utf-8").splitlines(), ["ssh"])
        self.assertEqual(len(list(self.mac_folder.iterdir())), 2)
        self.assertFalse(self.send_log.exists())
        status = self.command("status")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(status.stdout, f"{last['time']} {last['archive']} (1 archived)\n")

    def test_destination_changes_send_an_unchanged_manifest(self) -> None:
        self.put_ledger()
        original = self.backup()
        self.replace_setting("state_backup.conf", "mac.folder = ~/backup folder/aws-state", "mac.folder = ~/new backup")
        new_folder = self.backup()
        self.assertEqual(new_folder["manifest"], original["manifest"])
        self.assertEqual(new_folder.get("destination"), {"host": "fixture-mac", "folder": "~/new backup"})
        self.assertTrue((self.root / "mac/new backup" / new_folder["archive"]).is_file())

        self.replace_setting("fixture-mac.conf", "host = fixture-mac", "host = other-mac")
        second_home = self.root / "other-mac"
        second_home.mkdir()
        self.env["FIXTURE_MAC_HOME"] = str(second_home)
        self.env["FIXTURE_EXPECTED_MAC_HOST"] = "other-mac"
        new_host = self.backup()
        self.assertEqual(new_host["manifest"], original["manifest"])
        self.assertEqual(new_host.get("destination"), {"host": "other-mac", "folder": "~/new backup"})
        self.assertTrue((second_home / "new backup" / new_host["archive"]).is_file())
        self.assertEqual(self.ssh_log.read_text(encoding="utf-8").splitlines(), ["ssh", "ssh", "ssh"])

    def test_legacy_manifest_without_destination_sends_a_new_copy(self) -> None:
        self.put_ledger()
        legacy = self.backup()
        del legacy["destination"]
        _ = self.last_path.write_text(json.dumps(legacy), encoding="utf-8")
        self.assertEqual(self.command("status").returncode, 0)
        current = self.backup()
        self.assertNotEqual(current["archive"], legacy["archive"])
        self.assertEqual(current["manifest"], legacy["manifest"])
        self.assertEqual(current.get("destination"), {"host": "fixture-mac", "folder": "~/backup folder/aws-state"})

    def test_secret_patterns_name_the_file_and_pattern_only(self) -> None:
        examples = (
            ("X-Amz-Signature", "x-amz-signature=hidden"), ("X-Amz-Credential", "X-AMZ-CREDENTIAL=hidden"),
            ("AKIA[0-9A-Z]{16}", "AKIA" + "0" * 16), ("ASIA[0-9A-Z]{16}", "ASIA" + "0" * 16),
            ("aws_secret_access_key", "AWS_SECRET_ACCESS_KEY=hidden"), ("SecretAccessKey", "secretaccesskey=hidden"),
            ("SessionToken", "SESSIONTOKEN=hidden"), ("aws_session_token", "AWS_SESSION_TOKEN=hidden"),
            ("aws_security_token", "AWS_SECURITY_TOKEN=hidden"),
            ("aws_security_token", "aws_security_token=hidden"),
            ("SecurityToken", "SecurityToken=hidden"), ("SecurityToken", "securitytoken=hidden"),
            ("-----BEGIN", "-----BEGIN example-----"),
        )
        name = "charges/2026-01-15.json"
        for pattern, match in examples:
            with self.subTest(pattern=pattern):
                prefix = b" " * (READ_BLOCK_SIZE - 10) if pattern == "aws_secret_access_key" else b""
                self.put(name, prefix + match.encode("ascii"))
                result = self.command("run")
                reason = f"{name!r} matches {pattern}"
                self.check_run_failed(result, reason)
                self.assertEqual(result.stderr, f"state_backup: {reason}\n")
                self.assertNotIn(match, result.stdout + result.stderr + self.send_log.read_text(encoding="utf-8"))
                self.assertFalse(self.last_path.exists())
        self.assertFalse(self.ssh_log.exists())
        self.assertEqual(len(self.alerts()), len(examples))
        for alert in self.alerts():
            self.assertEqual(alert[alert.index("--key") + 1], ALERT_KEY)

    def test_lowercase_key_ids_do_not_match_the_exact_patterns(self) -> None:
        self.put_ledger("akia" + "0" * 16 + " ASIA" + "a" * 16)
        self.assertIn("cost-ledger.json", self.backup_manifest()["manifest"]["files"])
        self.assertFalse(self.send_log.exists())

    def test_mac_refuses_a_symlink_in_a_parent_folder(self) -> None:
        self.put_ledger()
        redirected = self.root / "outside/aws-state"
        redirected.mkdir(parents=True)
        redirected.chmod(0o755)
        self.mac_folder.parent.symlink_to(redirected.parent, target_is_directory=True)
        self.check_run_failed(self.command("run"), "the Mac backup path has a symlink")
        self.assertFalse(self.last_path.exists())
        self.assertEqual(list(redirected.iterdir()), [])
        self.assertEqual(stat.S_IMODE(redirected.stat().st_mode), 0o755)

    def test_interrupt_before_archive_rename_leaves_only_the_checksum(self) -> None:
        self.put_ledger()
        self.write_program(self.root / "bin/mv", """
import os
import signal
import sys

if sys.argv[-1].endswith(".tar.gz"):
    os.kill(os.getppid(), signal.SIGTERM)
    sys.exit(1)
os.environ["PATH"] = os.environ["PATH"].split(os.pathsep, 1)[1]
os.execvp("mv", sys.argv)
""")
        self.check_run_failed(self.command("run"), "SSH to fixture-mac failed")
        self.assertFalse(self.last_path.exists())
        leftover, = self.mac_folder.iterdir()
        self.assertTrue(leftover.name.endswith(".tar.gz.sha256"))

    def test_alert_sender_keeps_its_own_delivery_budget(self) -> None:
        def send(command: list[str], **options: object) -> subprocess.CompletedProcess[bytes]:
            self.assertEqual(command, ["fixture-send"])
            self.assertNotIn("timeout", options)
            return subprocess.CompletedProcess(command, 0, b"", b"")

        with patch.object(subprocess, "run", side_effect=send):
            self.assertTrue(state_backup.notify(["fixture-send"]))

    def test_alert_warns_when_the_pending_marker_cannot_be_written(self) -> None:
        self.state.mkdir(parents=True)
        (self.state / "alert-pending").mkdir()
        self.put("cost-ledger.json", b"AWS_SESSION_TOKEN=fixture")
        result = self.command("run")
        self.check_run_failed(result, "cannot record the pending alert")
        alert, = self.alerts()
        self.assertIn("A later successful run cannot retire this alert.", " ".join(alert))
        self.assertFalse(self.last_path.exists())

    def test_mac_checksum_mismatch_alerts_without_saving_last_and_success_retires_alert(self) -> None:
        self.put_ledger()
        self.env["FIXTURE_BAD_MAC_DIGEST"] = "1"
        self.env["FIXTURE_REQUIRE_PENDING_ALERT"] = "1"
        self.check_run_failed(self.command("run"), "the Mac SHA-256 does not match")
        self.assertFalse(self.last_path.exists())
        self.assertEqual(list(self.mac_folder.iterdir()), [])
        alert, = self.alerts()
        self.assertIn("alert.blocked", alert)
        self.assertEqual(alert[alert.index("--key") + 1], ALERT_KEY)
        del self.env["FIXTURE_BAD_MAC_DIGEST"]
        _ = self.backup()
        _, retired = self.alerts()
        self.assertEqual(retired, ["retire", "--to", "user", "--from", "state-backup", "--key", ALERT_KEY])
        self.assertFalse((self.state / "alert-pending").exists())

    def test_changed_run_keeps_earlier_archives(self) -> None:
        self.put_ledger("first")
        first = self.backup()
        previous = self.mac_folder / first["archive"]
        earlier_contents = {path: path.read_bytes() for path in (previous, checksum_path(previous))}
        ledger.CostLedger(self.source).record_inventory(ledger.ResourceInventory(
            1, (ledger.PricedResource("storage", Decimal(1)),), "second"))
        second = self.backup()
        self.assertNotEqual(first["archive"], second["archive"])
        self.assertEqual({path.name for path in self.mac_folder.iterdir()}, {
            first["archive"], first["archive"] + ".sha256", second["archive"], second["archive"] + ".sha256",
        })
        for path, content in earlier_contents.items():
            self.assertEqual(path.read_bytes(), content)

    def test_restore_refuses_a_nonempty_folder(self) -> None:
        archive = self.make_archive(tarfile.TarInfo("valid"))
        destination = self.root / "restore"
        destination.mkdir()
        existing = destination / "existing"
        _ = existing.write_bytes(b"keep")
        result = self.command("restore", str(archive), "--into", str(destination))
        self.assertEqual(result.returncode, 1)
        self.assertIn("must be empty or absent", result.stderr)
        self.assertEqual(list(destination.iterdir()), [existing])
        self.assertEqual(existing.read_bytes(), b"keep")

    def test_restore_refuses_a_bad_checksum(self) -> None:
        archive = self.make_archive(tarfile.TarInfo("valid"))
        with archive.open("ab") as data:
            _ = data.write(b"changed")
        destination = self.root / "restore"
        result = self.command("restore", str(archive), "--into", str(destination))
        self.assertEqual(result.returncode, 1)
        self.assertIn("SHA-256 does not match", result.stderr)
        self.assertFalse(destination.exists())

    def test_restore_refuses_bad_or_truncated_gzip_without_a_traceback(self) -> None:
        archive = self.make_archive(tarfile.TarInfo("valid"))
        valid = archive.read_bytes()
        for damaged in (b"not a gzip file", valid[:5], valid[:-4]):
            with self.subTest(length=len(damaged)):
                _ = archive.write_bytes(damaged)
                self.write_checksum(archive)
                destination = self.root / "restore"
                result = self.command("restore", str(archive), "--into", str(destination))
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, "state_backup: the archive has invalid or incomplete gzip or tar data\n")
                self.assertFalse(destination.exists())

    def test_restore_refuses_unsafe_members(self) -> None:
        for kind, name in ((tarfile.REGTYPE, "../outside"), (tarfile.REGTYPE, "/outside"),
                           (tarfile.SYMTYPE, "link"), (tarfile.LNKTYPE, "hardlink"), (tarfile.CHRTYPE, "device")):
            with self.subTest(name=name):
                unsafe = tarfile.TarInfo(name)
                unsafe.type = kind
                unsafe.linkname = "valid"
                archive = self.make_archive(tarfile.TarInfo("valid"), unsafe)
                destination = self.root / "restore"
                result = self.command("restore", str(archive), "--into", str(destination))
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"unsafe archive member {name!r}", result.stderr)
                self.assertFalse(destination.exists())
                self.assertFalse((self.root / "outside").exists())

    def test_restore_refuses_a_path_into_source_through_a_symlink(self) -> None:
        archive = self.make_archive(tarfile.TarInfo("valid"))
        alias = self.root / "alias"
        alias.symlink_to(self.source, target_is_directory=True)
        result = self.command("restore", str(archive), "--into", str(alias / "restore"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("overlaps the backup source", result.stderr)
        self.assertEqual(list(self.source.iterdir()), [])

    def test_restore_round_trip_matches_manifest_and_keeps_files_private(self) -> None:
        inventory = ledger.ResourceInventory(0, (ledger.PricedResource("storage", Decimal(0)),), "fixture")
        ledger.CostLedger(self.source).record_inventory(inventory)
        self.put("charges/2026-01-15.json", b"\x00line\n")
        last = self.backup()
        archive = self.mac_folder / last["archive"]
        destination = self.root / "restore"
        destination.mkdir()
        result = self.command("restore", str(archive), "--into", str(destination))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        restored = {path.relative_to(destination).as_posix(): sha256(path.read_bytes()).hexdigest()
                    for path in destination.rglob("*") if path.is_file()}
        self.assertEqual(restored, last["manifest"]["files"])
        for folder in (self.mac_folder.parent, self.mac_folder, destination):
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        for path in (*self.mac_folder.iterdir(), self.last_path, destination / "cost-ledger.json"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(sorted(path.name for path in self.state.iterdir()), ["last.json", "run.lock"])


    def staff_for_recovery(self, family: staff.NativeFamily, *, phase: str = "3") -> tuple[staff.StaffRow, ...]:
        ids = [staff.StaffId(str(uuid4())) for _ in range(4)]
        names = [f"i1716-{ids[0][:8]}-{phase}-{role}" for role in ("producer", "showrunner", "unit", "review")]
        return (
            staff.StaffRow(ids[0], "test_producer", names[0], staff.StaffRoot(), current_session=ids[0]),
            staff.StaffRow(ids[1], "test_showrunner", names[1], staff.StaffRoot(), current_session=ids[1]),
            staff.StaffRow(ids[2], "test_unit", names[2], staff.ReportsTo(ids[1]), current_session=ids[2],
                           unit_type=staff.UnitDetails("direct")),
            staff.StaffRow(ids[3], "test_worker", names[3], staff.ReportsTo(ids[2]), current_session=ids[3],
                           role=staff.KnownWorkerRole("review"), ownership=staff.RecordedOwnership(1, family, "natedev")),
        )

    def live_director(self, unit: staff.StaffRow) -> tuple[staff.StaffRow, staff.StaffRow]:
        parent_id = staff.StaffId(str(uuid4()))
        parent = staff.StaffRow(parent_id, "showrunner", "fixture-live-parent", staff.STAFF_ROOT,
                                current_session=parent_id)
        return parent, replace(unit, kind="unit", name="fixture-live-director", parent=staff.ReportsTo(parent_id))

    def save_recovery_staff(self, rows: tuple[staff.StaffRow, ...]) -> Path:
        record = self.root / "staff" / "staff.json"
        record.parent.mkdir(exist_ok=True)
        self.env["STAFF_FILE"] = str(record)
        _ = record.write_text(staff.StaffSnapshot(rows).encode(), encoding="utf-8")
        return record

    def use_private_recovery_config(self) -> None:
        for name in ("models.conf", "cli.conf", "staff.conf"):
            _ = shutil.copyfile(ROOT / "config" / name, self.root / "config" / name)

    def peer_archive(self, revision: int) -> Path:
        return self.root / "mac/backups/natedev/test-role-state" / state_backup_peer.revision_name(revision)

    def staged_peer_archive(self, revision: int) -> Path:
        name = state_backup_peer.revision_name(revision)
        return self.state / "test-role-peer" / name.removesuffix(".tar.gz") / name

    def recorder_fixture(self, run: Path, unit: staff.StaffRow, reviewer: staff.StaffRow, key: pass_record.AssignmentRecoveryKey,
                         source: bool, recorded: pass_record.AssignmentDeliveryState) -> None:
        run.mkdir(parents=True)
        stage = phase_reservation.phase_directory(run, "3")
        order = stage / "work-order.md"
        phase: dict[str, object] = {"id": "3", "instance_id": key.phase_instance, "work_order_file": str(order)}
        fields: dict[str, object] = {"run_id": key.run_id, "owner_staff_id": unit.id, "open_phases": [phase]}
        if source:
            stage.mkdir(parents=True)
            prompt, next_prompt, partial, final_diff, ready, reply = (
                stage / name for name in ("prompt", "next prompt", "partial.diff", "final.diff", "ready", "reply.md"))
            first_reply = stage / f"reply_stage1_{key.instance_id}.md"
            _ = prompt.write_bytes(b"review the partial diff\n")
            _ = next_prompt.write_bytes(b"review the final diff\n")
            _ = partial.write_bytes(b"partial diff\n")
            _ = final_diff.write_bytes(b"final diff bytes\n")
            _ = ready.write_bytes(b"ready\n")
            _ = first_reply.write_text(f"DONE {key.instance_id}\n", encoding="utf-8")
            _ = (stage / "private-draft").write_bytes(b"private draft")
            _ = (stage / "unselected-transcript.jsonl").write_bytes(b"older compaction marker")
            _ = order.write_bytes(b"Review the fixture work.")
            _ = (stage / phase_reservation.STATE_FILE).write_bytes(b'{"reservation_id":"fixture-only"}')
            actions = pass_record.CompletionActions(summary_file=str(stage / "summary"), status_file=str(stage / "status"))
            stage_two = key.completion_id != key.instance_id
            prefix = f"Stage 2: the final diff is at {json.dumps(str(final_diff))}. " if stage_two else ""
            line = (prefix + f"Read the unchanged prompt file {json.dumps(str(next_prompt if stage_two else prompt))}. "
                    + f"End your final reply with this line alone: DONE {key.completion_id}\n")
            delivery = pass_record.DispatchDelivery(line, key.completion_id, str(reply), str(ready), actions)
            assert isinstance(reviewer.ownership, staff.RecordedOwnership)
            agent = pass_record.AgentIdentity(family=reviewer.ownership.family, model="saved-review-model",
                                              effort="high", session_id="")
            passed: dict[str, object] = {
                "kind": "review", "instance_id": key.instance_id, "team_slot": key.slot,
                "worker_id": reviewer.id, "worker_name": reviewer.name, "status": "active",
                "called_agent": agent, **pass_record.assignment_identity_fields(phase, agent, reviewer),
                "prompt_file": str(prompt), "prompt_digest": sha256(prompt.read_bytes()).hexdigest(),
                "launcher_command": ["worker", "assign", "--prompt", str(prompt), "--reply-file", str(reply)],
                "delivery": asdict(delivery),
            }
            if stage_two:
                passed["review_stage_hashes"] = {
                    str(path): sha256(path.read_bytes()).hexdigest() for path in (final_diff, first_reply, ready, next_prompt)
                }
            pass_record.set_assignment_delivery_state(passed, key.completion_id, recorded)
            fields["pass"] = {key.slot: passed}
            fields["frozen_main_agent"] = {"family": reviewer.ownership.family, "model": "saved-director-model", "effort": "low"}
        pass_record.write_state(run, fields)

    def fork_peer(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        def run() -> int:
            with open(os.devnull) as stream:
                _ = os.dup2(stream.fileno(), 0)
                sys.stdin = stream
                return state_backup_peer.main(list(arguments))

        return forked_main(run, [str(PEER_TOOL), *arguments], self.env, self.root, timeout=20)

    def export_fixture(self, source: Path, rows: tuple[staff.StaffRow, ...],
                       work_order: str = "phases/3/work-order.md") -> subprocess.CompletedProcess[str]:
        selectors = [argument for row in rows for argument in ("--member", row.id)]
        return self.fork_peer("peer-export", "--run", str(source), *selectors, "--work-order", work_order)

    def test_peer_restore_keeps_the_work_folders_of_a_unit(self) -> None:
        self.use_private_recovery_config()
        _, _, unit, reviewer = rows = self.staff_for_recovery("codex")
        unit = replace(unit, worktree=staff.PresentWorktree("natedev", self.root / "checkout"))
        _ = self.save_recovery_staff((*rows[:2], unit, reviewer))
        instance = str(uuid4())
        key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id, "review", instance, f"{instance}-2")
        self.env[session_folder.ROOT_ENV] = str(self.root / "session")
        self.enterContext(patch.dict(os.environ, {session_folder.ROOT_ENV: self.env[session_folder.ROOT_ENV]}))
        source, target = (self.root / "session" / name / session_folder.UNIT for name in ("source", "target"))
        self.recorder_fixture(source, unit, reviewer, key, True, pass_record.AssignmentDeliveryState.PREPARED)
        self.recorder_fixture(target, unit, reviewer, key, False, pass_record.AssignmentDeliveryState.PREPARED)
        work = source.parent / "task-3"
        result = self.command_line("peer-export", "--run", str(source),
                                   *(argument for row in (*rows[:2], unit, reviewer) for argument in ("--member", row.id)),
                                   "--work-order", str(work / "work-order.md"))
        self.assertEqual(result.returncode, 0, result.stderr)
        shutil.rmtree(work)
        restored = self.command_line("peer-restore", str(self.peer_archive(1)), "--into", str(target),
                                     "--completion-id", key.completion_id)
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual((target.parent / "task-3/final.diff").read_bytes(), b"final diff bytes\n")
        self.assertFalse((target / "task-3").exists())

    def test_peer_restore_preserves_final_review_bytes_for_both_native_families(self) -> None:
        self.use_private_recovery_config()
        families: tuple[staff.NativeFamily, ...] = ("claude", "codex")
        for number, family in enumerate(families, 1):
            with self.subTest(family=family):
                producer, showrunner, unit, reviewer = self.staff_for_recovery(family)
                checkout = self.root / "checkout"
                claimed = self.root / f"{family}-claimed-checkout"
                claimed.mkdir()
                document = self.root / "work.md"
                showrunner = replace(showrunner, doc=staff.LiveDoc("natedev", document))
                unit = replace(unit, worktree=staff.PresentWorktree("natedev", checkout))
                rows = (producer, showrunner, unit, reviewer)
                _ = self.save_recovery_staff(rows)
                instance = str(uuid4())
                key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id, "review", instance, f"{instance}-2")
                source, target = self.root / f"{family}-source", self.root / f"{family}-restore"
                phase = source / "phases/3"
                self.recorder_fixture(source, unit, reviewer, key, True, pass_record.AssignmentDeliveryState.PREPARED)
                self.recorder_fixture(target, unit, reviewer, key, False, pass_record.AssignmentDeliveryState.PREPARED)
                worktree_file = phase / phase_reservation.WORKTREE_FILE
                worktree_bytes = f"{claimed}\n".encode()
                _ = worktree_file.write_bytes(worktree_bytes)
                captured = pass_record.pass_slots(pass_record.read_state(source, resolve_staff=False))[key.slot]
                self.assertEqual(captured["called_agent"], {"model": "saved-review-model", "effort": "high"})
                with patch.dict(os.environ, self.env, clear=True):
                    claims = moves.member_move_claim_folder()
                    claims.mkdir(parents=True, exist_ok=True)
                    _ = (claims / moves.native_row_key(reviewer.id)).write_text(json.dumps({
                        "generation": 1, "source_account": "claude3",
                        "admitted": {"operation": "first", "revision": "1", "account": "codex1"},
                        "pending": {"operation": "next", "revision": "2", "account": "codex2"},
                    }), encoding="utf-8")
                result = self.export_fixture(source, rows)
                self.assertEqual(result.returncode, 0, result.stderr)
                archive = self.peer_archive(number)
                revision = state_backup_peer.read_revision(archive)
                self.assertEqual(revision.number, number)
                if number > 1:
                    self.assertEqual(revision.previous, state_backup.archive_checksum(self.peer_archive(number - 1)))
                self.assertEqual(revision.files["work-orders/1.md"], b"Review the fixture work.")
                self.assertIn(b"fixture-only", revision.files["phases/1/mapping.json"])
                assignment = state_backup_peer.decode_assignment(revision, "assignments/1", source)
                self.assertEqual(assignment.artifacts[worktree_file].content, worktree_bytes)
                self.assertEqual(sum(name.startswith("members/") for name in revision.files), 4)
                member = state_backup_peer.read_object(revision.files[f"members/{reviewer.id}.json"], "member")
                self.assertNotIn("messages", member)
                self.assertEqual(member["pending_request"], {"account": "codex2", "driver": "pane", "operation": "next", "revision": "2"})
                self.assertIn(b'"operation": "first"', revision.files[f"members/{reviewer.id}.json"])
                self.assertEqual(member["profiles"], [{"instance_id": instance, "agent": {
                    "family": family, "model": "saved-review-model", "effort": "high",
                }}])
                director = state_backup_peer.read_object(revision.files[f"members/{unit.id}.json"], "member")
                self.assertEqual(director["profiles"], [{"agent": {
                    "family": family, "model": "saved-director-model", "effort": "low",
                }}])
                self.assertIn(f'"path": "{checkout}"'.encode(), revision.files[f"members/{unit.id}.json"])
                self.assertIn(f'"path": "{document}"'.encode(), revision.files[f"members/{showrunner.id}.json"])
                self.assertIn(f'"family": "{family}"'.encode(), revision.files[f"members/{reviewer.id}.json"])
                self.assertFalse(any(b"private draft" in payload or b"older compaction marker" in payload
                                     or b"partial diff\n" == payload for payload in revision.files.values()))
                shutil.rmtree(phase)
                target_phase = target / "phases/3"
                target_phase.mkdir(parents=True)
                _ = (target_phase / phase_reservation.WORKTREE_FILE).write_bytes(f"{checkout}\n".encode())
                final_diff = target / "artifacts/final.diff"
                for _attempt in range(2):
                    restored = self.fork_peer("peer-restore", str(archive), "--into", str(target),
                                              "--completion-id", key.completion_id,
                                              "--map", str(phase / "final.diff"), str(final_diff))
                    self.assertEqual(restored.returncode, 0, restored.stderr)
                    self.assertIn("prepared", restored.stdout)
                self.assertEqual(final_diff.read_bytes(), b"final diff bytes\n")
                self.assertEqual((target / "phases/3/ready").read_bytes(), b"ready\n")
                self.assertEqual((target_phase / phase_reservation.WORKTREE_FILE).read_bytes(), worktree_bytes)
                self.assertEqual(phase_reservation.phase_worktree_override(target_phase), claimed)
                saved_state = pass_record.read_state(target, resolve_staff=False)
                restored_record = pass_record.pass_slots(saved_state)["review"]
                self.assertTrue(key.matches(restored_record))
                delivery = pass_record.dispatch_delivery(restored_record)
                self.assertEqual(delivery.line.count(f"DONE {key.completion_id}"), 1)
                self.assertEqual(pass_record.assignment_final_diff(delivery.line), str(final_diff))
                hashes = pass_record.object_dict(restored_record["review_stage_hashes"])
                assert hashes is not None
                self.assertEqual(hashes[str(final_diff)], sha256(final_diff.read_bytes()).hexdigest())
        self.assertFalse(self.send_log.exists())
        self.assertFalse(self.last_path.exists())

    def test_peer_copy_retries_in_order_and_reuses_a_copy_after_lost_acknowledgment(self) -> None:
        self.use_private_recovery_config()
        state = self.state / "test-role-peer"
        state.mkdir(parents=True)
        revisions = tuple(state_backup_peer.stage_revision(state, {"file": str(number).encode()}) for number in range(1, 4))
        self.env["FIXTURE_PEER_DISCONNECTED"] = "1"
        self.assertEqual(self.command("peer-copy").returncode, 1)
        self.assertFalse(self.peer_archive(1).exists())
        self.assertIn("no verified peer revision (3 pending)", self.command("peer-status").stdout)
        del self.env["FIXTURE_PEER_DISCONNECTED"]
        self.env["FIXTURE_DROP_ACK_FOR"] = self.peer_archive(2).name
        lost = self.command("peer-copy")
        self.assertEqual(lost.returncode, 1, lost.stderr)
        self.assertIn(f"verified peer revision 2 {revisions[1].digest} (1 pending", self.command("peer-status").stdout)
        del self.env["FIXTURE_DROP_ACK_FOR"]
        copied = self.command("peer-copy")
        self.assertEqual(copied.returncode, 0, copied.stderr)
        self.assertIn(f"verified peer revision 3 {revisions[-1].digest} (0 pending", self.command("peer-status").stdout)
        for expected in revisions:
            self.assertEqual(state_backup_peer.read_revision(self.peer_archive(expected.number)), expected)
        transfers = self.root / "peer-transfers.log"
        before = [self.peer_archive(number).name for number in range(1, 4)]
        self.assertEqual(transfers.read_text().splitlines(), before)
        replay = self.command("peer-copy")
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(transfers.read_text().splitlines(), before)
        self.peer_archive(2).unlink()
        _ = self.peer_archive(3).write_bytes(b"damaged peer bytes")
        self.assertIn(f"verified peer revision 1 {revisions[0].digest} (2 pending", self.command("peer-status").stdout)
        repaired = self.command("peer-copy")
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertEqual(transfers.read_text().splitlines(), [*before, *before[1:]])
        for expected in revisions:
            self.assertEqual(state_backup_peer.read_revision(self.peer_archive(expected.number)), expected)
        _ = checksum_path(self.peer_archive(3)).write_bytes(b"bad checksum")
        self.assertIn(f"verified peer revision 2 {revisions[1].digest} (1 pending", self.command("peer-status").stdout)
        self.assertEqual(self.command("peer-copy").returncode, 0)
        self.assertEqual(transfers.read_text().splitlines(), [*before, *before[1:], before[-1]])
        self.assertFalse(self.send_log.exists())

    def test_aws_reports_ssh_status_five_as_a_transport_error(self) -> None:
        self.put_ledger()
        self.env["FIXTURE_SSH_EXIT"] = "5"
        result = self.command("run")
        self.check_run_failed(result, "SSH to fixture-mac failed with status 5")
        self.assertEqual(result.stderr, "state_backup: SSH to fixture-mac failed with status 5\n")

    def test_aws_run_does_not_load_peer_recovery(self) -> None:
        self.put_ledger()
        result = subprocess.run([sys.executable, "-c", """
import sys
from scripts.backup import state_backup

status = state_backup.main(["run"])
assert "scripts.backup.state_backup_peer" not in sys.modules
assert "scripts.direct.progress_history" not in sys.modules
assert "scripts.accounts.moves" not in sys.modules
raise SystemExit(status)
"""], cwd=self.root, env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.last_path.exists())

    def test_peer_receiver_refuses_an_unrelated_destination(self) -> None:
        queue = self.state / "test-role-peer"
        queue.mkdir(parents=True)
        revision = state_backup_peer.stage_revision(queue, {"artifact": b"recovery bytes"})
        name = state_backup_peer.revision_name(revision.number)
        folder = self.root / "mac/unrelated"
        folder.mkdir()
        archive = folder / name
        _ = archive.write_bytes(b"keep these bytes")
        staged, = state_backup_peer.queued_revisions(queue)
        with patch.dict(os.environ, self.env, clear=True):
            destination = replace(state_backup_peer.peer_destination(), folder="~/unrelated")
            with self.assertRaisesRegex(state_backup.BackupRefused, "the Mac backup path has a symlink or changed"):
                state_backup_peer.receive_archive(destination, staged, revision.digest, "")
        self.assertEqual(archive.read_bytes(), b"keep these bytes")
        self.assertEqual(self.ssh_log.read_text(), "ssh\n")

    def test_peer_copy_uses_the_configured_source_alias(self) -> None:
        queue = self.state / "test-role-peer"
        queue.mkdir(parents=True)
        revision = state_backup_peer.stage_revision(queue, {"artifact": b"recovery bytes"})
        _ = (self.root / "config/machines.conf").write_text("""\
aliases = fixture-source fixture-peer
fixture-source.platform = linux
fixture-source.hosts = fixture-source
fixture-peer.platform = darwin
fixture-peer.hosts = fixture-peer
""", encoding="utf-8")
        folder = "backups/fixture-source/test-role-state"

        result = self.command("peer-copy")

        self.assertEqual(result.returncode, 0, result.stderr)
        archive = self.root / "mac" / folder / state_backup_peer.revision_name(revision.number)
        self.assertEqual(state_backup_peer.read_revision(archive), revision)

    def test_peer_copy_refuses_when_no_linux_workstation_is_configured(self) -> None:
        _ = (self.root / "config/machines.conf").write_text("""\
aliases = fixture-peer
fixture-peer.platform = darwin
fixture-peer.hosts = fixture-peer
""", encoding="utf-8")

        result = self.command("peer-copy")

        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, "state_backup: no Linux workstation is configured for the peer backup\n")
        self.assertFalse(self.ssh_log.exists())

    def test_peer_copy_refuses_the_absolute_aws_alias(self) -> None:
        queue = self.state / "test-role-peer"
        queue.mkdir(parents=True)
        revision = state_backup_peer.stage_revision(queue, {"artifact": b"recovery bytes"})
        archive = self.peer_archive(revision.number)
        archive.parent.mkdir(parents=True)
        _ = archive.write_bytes(b"keep AWS bytes")
        setting = "mac.folder = ~/backup folder/aws-state"
        for folder in (str(archive.parent), "/" + str(archive.parent)):
            with self.subTest(folder=folder):
                new_setting = f"mac.folder = {folder}"
                self.replace_setting("state_backup.conf", setting, new_setting)
                setting = new_setting
                result = self.command("peer-copy")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("the peer backup folder must be separate from mac.folder", result.stderr)
                self.assertEqual(archive.read_bytes(), b"keep AWS bytes")

    def test_peer_export_requires_the_recorded_work_order(self) -> None:
        self.use_private_recovery_config()
        rows = self.staff_for_recovery("claude")
        _ = self.save_recovery_staff(rows)
        _, _, unit, reviewer = rows
        instance = str(uuid4())
        key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id, "review", instance, f"{instance}-2")
        source = self.root / "source-run"
        self.recorder_fixture(source, unit, reviewer, key, True, pass_record.AssignmentDeliveryState.PREPARED)
        failed = self.export_fixture(source, rows, "phases/3/private-draft")
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn("select the work orders saved in the recorder passes", failed.stderr)
        missing = self.fork_peer("peer-export", "--run", str(source),
                                 *(argument for row in rows for argument in ("--member", row.id)))
        self.assertEqual(missing.returncode, 2, missing.stderr)
        self.assertIn("--work-order", missing.stderr)
        self.assertFalse(self.ssh_log.exists())

    def test_incomplete_export_leaves_the_verified_revision_available(self) -> None:
        self.use_private_recovery_config()
        rows = self.staff_for_recovery("claude")
        _ = self.save_recovery_staff(rows)
        _, _, unit, reviewer = rows
        instance = str(uuid4())
        key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id, "review", instance, f"{instance}-2")
        source = self.root / "source-run"
        self.recorder_fixture(source, unit, reviewer, key, True, pass_record.AssignmentDeliveryState.PREPARED)
        result = self.export_fixture(source, rows)
        self.assertEqual(result.returncode, 0, result.stderr)
        first = self.peer_archive(1)
        original = first.read_bytes()
        selectors = [argument for row in rows for argument in ("--member", row.id)]
        with patch.object(staff, "assignment_delivery_evidence", side_effect=InterruptedError("interrupted staff read")):
            failed = self.command("peer-export", "--run", str(source), *selectors, "--work-order", "phases/3/work-order.md")
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn("interrupted staff read", failed.stderr)
        self.assertEqual(first.read_bytes(), original)
        self.assertFalse(self.peer_archive(2).exists())
        self.assertEqual(len(state_backup_peer.queued_revisions(self.state / "test-role-peer")), 1)
        self.assertFalse(self.send_log.exists())

    def test_operation_fence_holds_through_interrupted_export_and_restore(self) -> None:
        self.use_private_recovery_config()
        for name in ("catch_up.conf", "agent_notes.conf", "machines.conf"):
            _ = shutil.copyfile(ROOT / "config" / name, self.root / "config" / name)
        self.env["USER_ZONE"] = "UTC"
        producer, showrunner, unit, reviewer = self.staff_for_recovery("claude", phase="3b")
        now = datetime.now(UTC)
        checkout = self.root / "checkout"
        checkout.mkdir()
        unit = replace(unit, worktree=staff.PresentWorktree("natedev", checkout))
        rows = (producer, showrunner, unit, reviewer)
        hosts = ("natedev", "mac", "natedev", "mac")
        members = tuple(replace(row, ownership=staff.RecordedOwnership(1, "claude", host),
            home=staff.SessionHome(self.root / "private-account"),
            owner_receipts=(staff.OwnerReceipt(row.id, row.current_session, "claude", host, now),))
            for row, host in zip(rows, hosts, strict=True))
        _ = self.save_recovery_staff(members)
        _, _, unit, reviewer = members
        instance, operation = str(uuid4()), str(uuid4())
        key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id, "review", instance, f"{instance}-2")
        source, target = self.root / "fenced-source", self.root / "fenced-restore"
        self.recorder_fixture(source, unit, reviewer, key, True, pass_record.AssignmentDeliveryState.PREPARED)
        self.recorder_fixture(target, unit, reviewer, key, False, pass_record.AssignmentDeliveryState.PREPARED)
        fields = pass_record.object_dict(cast(object, json.loads(pass_record.state_path(source).read_text()))) or {}
        passed = pass_record.pass_slots(fields)[key.slot]
        delivery = pass_record.dispatch_delivery(passed)
        legacy = (f"Read the transcript extract: {source / 'fixture.handoff.md'}.\n"
                  f"Full source transcript: {source / 'unselected-transcript.jsonl'}\n"
                  "Read the full transcript only when the extract does not answer your question.\n")
        line = delivery.line.replace("Read the unchanged prompt file ", legacy + "Read the unchanged prompt file ", 1)
        passed["delivery"] = asdict(replace(delivery, line=line))
        pass_record.write_state(source, fields)
        transcript = self.root / "fixture.jsonl"
        _ = transcript.write_text("\n".join(json.dumps(entry) for entry in (
            {"type": "user", "message": {"content": "older fixture marker"}},
            {"type": "system", "subtype": "compact_boundary"},
            {"type": "user", "isCompactSummary": True, "message": {"content": "saved fixture summary"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "later fixture reply"}]}},
        )) + "\n", encoding="utf-8")
        export = ("peer-export", "--run", str(source), "--work-order", "phases/3/work-order.md",
                  "--operation", operation, *(argument for row in members for argument in ("--member", row.id)))
        archive = self.peer_archive(1)
        restore = ("peer-restore", str(archive), "--into", str(target), "--completion-id", key.completion_id,
                   "--operation", operation)
        home = self.root / "new-account"
        destinations = {row.id: staff.StaffId(str(uuid4())) for row in members}
        remote_processes = self.root / "peer-processes.json"
        self.env["FIXTURE_PEER_PROCESSES"] = str(remote_processes)
        remote_panes = {row.id: [destinations[row.id], "codex", str(home)]
                        for row, host in zip(members, hosts, strict=True) if host == "mac"}
        _ = remote_processes.write_text("{}")

        with (patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"),
              patch.object(catch_up, "find_transcript", return_value=transcript),
              patch.object(stop_resume, "resume", side_effect=AssertionError("watchdog released the fence")) as resume):
            for member in members:
                request = moves.MemberMoveRequest(operation, "fixture revision", "claude1", moves.ProfileFamilyMove.SWITCH)
                _ = moves.queue_member_move(member.id, request)
                self.assertIsInstance(moves.admit_member_move(member.id, request, request.revision), moves.MemberMoveClaim)

            with patch.object(staff, "assignment_delivery_evidence", side_effect=InterruptedError("interrupted staff read")):
                interrupted = self.command(*export)
            self.assertEqual(interrupted.returncode, 1, interrupted.stderr)
            self.assertIn("interrupted staff read", interrupted.stderr)
            self.assertFalse(archive.exists())

            queued = self.root / "watchdog-result.json"
            watchdog = """\
import runpy
from unittest.mock import patch
with patch('scripts.agents.stop_resume.resume', side_effect=AssertionError('watchdog released the fence')):
    runpy.run_module('scripts.accounts.unit_watchdog', run_name='__main__')
"""
            def check_watchdogs(recovery_result: str) -> None:
                with patch.object(showrunners, "registered_showrunners", return_value=showrunners.ShowrunnerDiscovery()):
                    lines = unit_watchdog.run(now, dry_run=False)
                self.assertTrue(any("owner transfer is fenced" in line for line in lines), lines)
                recovery = subprocess.run([sys.executable, "-c", watchdog, "--recover",
                    "claude1", unit.id, str(queued), unit.current_session, "1"], cwd=self.root, env=self.env,
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20, check=False)
                self.assertEqual(recovery.returncode, 0, recovery.stderr)
                self.assertIn(recovery_result, queued.read_text(encoding="utf-8"))
                self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), unit.id), staff.OwnerFenced)

            check_watchdogs("owner transfer is fenced")
            with patch.object(role_map, "is_role_map_host", return_value=False):
                self.assertEqual(unit_watchdog.run(now, dry_run=False), [])
            resume.assert_not_called()
            self.assertEqual(self.command(*restore).returncode, 1)
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), unit.id), staff.OwnerFenced)

            exported = self.command(*export)
            self.assertEqual(exported.returncode, 0, exported.stderr)
            revision = state_backup_peer.read_revision(archive)
            self.assertFalse(any(b"older fixture marker" in data for data in revision.files.values()))
            shutil.rmtree(source)

            with patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("claude", (123,))):
                incomplete = self.command(*restore)
            self.assertEqual(incomplete.returncode, 2, incomplete.stderr)
            self.assertIn("the switch has no proved destination", incomplete.stderr)
            self.assertIsInstance(progress_history.restored_assignment(target, instance, key.completion_id),
                                  progress_history.UncertainDispatch)
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), reviewer.id), staff.OwnerFenced)

            context = target / f"{key.completion_id}.catch-up.md"
            verified_context = context.read_bytes()
            _ = context.write_bytes(b"changed catch-up artifact")
            switch = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation)
            for row in members:
                fenced = staff.authority_snapshot().by_id(row.id)
                assert fenced is not None
                stop_resume.ProfileSwitchJournal(fenced, now, stop_resume.ProfileSwitchStep.DESTINATION_PROVED,
                    pane=row.id, destination=destinations[row.id], herdr_session="fixture", terminal_id=f"terminal-{row.id}").save(switch / moves.native_row_key(row.id))

            real_import = progress_history.restore_assignment
            real_publish = staff.publish_switch_owner
            checkpoints: list[str] = []

            def take_claim_lock() -> None:
                with moves.claim_lock():
                    pass

            def during_import(run: Path, selected: pass_record.AssignmentRecoveryKey, saved: progress_history.SavedAssignment,
                              paths: Mapping[Path, Path], *, allow_in_place: bool = False) -> (
                    progress_history.RestoredAssignment | progress_history.NoVerifiedRevision | progress_history.UncertainDispatch):
                if "import" not in checkpoints:
                    claim_worker.submit(take_claim_lock).result(timeout=2)
                    check_watchdogs("owner transfer is fenced")
                    checkpoints.append("import")
                return real_import(run, selected, saved, paths, allow_in_place=allow_in_place)

            def before_release(row: staff.StaffRow, native: staff.StaffId, proof: staff.NativeOwnerStart, *,
                               home: staff.SessionHome) -> staff.StaffRow:
                if row.id == unit.id and "publish" not in checkpoints:
                    self.assertTrue(progress_history.has_peer_revision(target, revision.digest, (key,)))
                    self.assertEqual((target / "phases/3/work-order.md").read_bytes(), b"Review the fixture work.")
                    self.assertEqual((target / "phases/3" / phase_reservation.STATE_FILE).read_bytes(),
                                     b'{"reservation_id":"fixture-only"}')
                    check_watchdogs("account move in progress")
                    checkpoints.append("publish")
                return real_publish(row, native, proof, home=home)

            with patch.object(state_backup_peer, "_foreground_account", return_value=str(home)):
                changed = self.command(*restore)
                self.assertEqual(changed.returncode, 1, changed.stderr)
                self.assertIn("different bytes", changed.stderr)
                self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), reviewer.id), staff.OwnerFenced)
                _ = context.write_bytes(verified_context)
                work_order = target / "phases/3/work-order.md"
                verified_order = work_order.read_bytes()
                changed_order = b"Different work order in the destination run."
                _ = work_order.write_bytes(changed_order)
                conflict = self.command(*restore)
                self.assertEqual(conflict.returncode, 1, conflict.stderr)
                self.assertIn(f"{work_order}: the run artifact has different bytes", conflict.stderr)
                self.assertEqual(work_order.read_bytes(), changed_order)
                self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), reviewer.id), staff.OwnerFenced)
                _ = work_order.write_bytes(verified_order)
                stopped_peer = self.command(*restore)
                self.assertEqual(stopped_peer.returncode, 2, stopped_peer.stderr)
                self.assertIn("peer did not prove the destination is live", stopped_peer.stderr)
                _ = remote_processes.write_text(json.dumps(remote_panes))
                with (ThreadPoolExecutor(max_workers=1) as claim_worker,
                      patch.object(progress_history, "restore_assignment", side_effect=during_import),
                      patch.object(staff, "publish_switch_owner", side_effect=before_release)):
                    restored = self.command(*restore)
            self.assertEqual(restored.returncode, 0, restored.stderr)
            self.assertEqual(checkpoints, ["import", "publish"])
            self.assertEqual(self.command(*restore).returncode, 0)
            for row in members:
                owner = staff.resolve_owner(staff.authority_snapshot(), row.id)
                assert isinstance(owner, staff.StaffOwner)
                self.assertEqual(owner.generation, 2)
                self.assertEqual(owner.native_session, destinations[row.id])

            recovered = progress_history.restored_assignment(target, instance, key.completion_id)
            assert isinstance(recovered, progress_history.RestoredAssignment), recovered
            self.assertIn(f"Read the catch-up context in {json.dumps(str(context))}.",
                          pass_record.dispatch_delivery(recovered.record).line)
            self.assertNotIn(".handoff.md", pass_record.dispatch_delivery(recovered.record).line)
            self.assertNotIn("unselected-transcript.jsonl", pass_record.dispatch_delivery(recovered.record).line)
            captured = progress_history.capture_assignment(target, key)
            assert isinstance(captured, progress_history.SavedAssignment)
            self.assertEqual(captured.catch_up, context)
            self.assertEqual(captured.artifacts[context].content, verified_context)
            second = self.root / "second-restore"
            self.recorder_fixture(second, unit, reviewer, key, False, pass_record.AssignmentDeliveryState.PREPARED)
            replay = progress_history.restore_assignment(second, key, captured, {target: second})
            assert isinstance(replay, progress_history.RestoredAssignment), replay
            self.assertEqual((second / context.name).read_bytes(), verified_context)
            self.assertIn(str(second / context.name), pass_record.dispatch_delivery(replay.record).line)
            text = context.read_text(encoding="utf-8")
            self.assertIn("saved fixture summary", text)
            self.assertIn("later fixture reply", text)
            self.assertNotIn("older fixture marker", text)
        self.prepare_private_launcher()
        sessions = home / "sessions"
        sessions.mkdir(parents=True)
        self.env["FIXTURE_CODEX_TRANSCRIPT"] = str(sessions / f"fixture-{destinations[reviewer.id]}.jsonl")
        launched = self.resume_fixture(target, key, replace(unit, current_session=destinations[unit.id]))
        self.assertEqual(launched.returncode, 0, launched.stdout + launched.stderr)
        delivered = (self.root / "native-sends.log").read_text(encoding="utf-8")
        self.assertIn(f"Read the catch-up context in {json.dumps(str(context))}.", delivered)
        self.assertNotIn("Read the transcript extract", delivered)
        self.assertNotIn("Full source transcript", delivered)
        self.assertEqual(delivered.count(f"DONE {key.completion_id}"), 1)
        self.assertFalse(self.send_log.exists())

    def test_switch_restore_returns_for_a_live_role_with_a_new_destination(self) -> None:
        _, _, unit, reviewer = self.staff_for_recovery("claude", phase="3b")
        parent, live = self.live_director(unit)
        live = replace(live, ownership=reviewer.ownership)
        record = self.save_recovery_staff((parent, live))
        before = record.read_bytes()
        destination = staff.StaffId(str(uuid4()))

        with (patch.dict(os.environ, self.env, clear=True),
              patch.object(moves, "claim_lock", side_effect=AssertionError("locked a live role claim")),
              patch.object(moves, "read_member_move_claims", side_effect=AssertionError("read a live role claim")),
              patch.object(staff, "publish_switch_owner", side_effect=AssertionError("published a live role"))):
            for member in (live.id, staff.StaffId(str(uuid4()))):
                with self.subTest(member=member):
                    state_backup_peer.restore_for_switch(member=member, destination=destination, native_start="",
                                                         account_home=Path())

        self.assertEqual(record.read_bytes(), before)
        self.assertFalse(self.ssh_log.exists())

    def export_switch_fixture(self, source: Path, operation: str, members: tuple[staff.StaffRow, ...]) -> None:
        request = moves.MemberMoveRequest(operation, "fixture revision", "codex1", moves.ProfileFamilyMove.SWITCH)
        for row in members:
            _ = moves.queue_member_move(row.id, request)
            self.assertIsInstance(moves.admit_member_move(row.id, request, request.revision), moves.MemberMoveClaim)
        exported = self.command("peer-export", "--run", str(source), "--work-order", "phases/3/work-order.md",
                                "--operation", operation, *(item for row in members for item in ("--member", row.id)))
        self.assertEqual(exported.returncode, 0, exported.stderr)

    def prove_switch_fixture(self, member: staff.StaffId, operation: str, started: datetime,
                             destination: staff.StaffId) -> Path:
        row = staff.authority_snapshot().by_id(member)
        assert row is not None
        path = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation) / moves.native_row_key(member)
        stop_resume.ProfileSwitchJournal(row, started, stop_resume.ProfileSwitchStep.DESTINATION_PROVED,
            pane=member, destination=destination, herdr_session="fixture", terminal_id=f"terminal-{member}").save(path)
        return path

    def stop_switch_fixture(self, operation: str, started: datetime, members: tuple[staff.StaffRow, ...]) -> None:
        request = moves.MemberMoveRequest(operation, "fixture revision", "codex1", moves.ProfileFamilyMove.SWITCH)
        switch_folder = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation)
        for row in members:
            _ = moves.queue_member_move(row.id, request)
            self.assertIsInstance(moves.admit_member_move(row.id, request, request.revision), moves.MemberMoveClaim)
            fenced = staff.fence_switch_owner(row)
            stop_resume.ProfileSwitchJournal(fenced, started, stop_resume.ProfileSwitchStep.STOPPED).save(
                switch_folder / moves.native_row_key(row.id))

    def test_switch_export_refuses_a_test_worker_with_a_live_director(self) -> None:
        self.use_private_recovery_config()
        producer, _, unit, reviewer = self.staff_for_recovery("claude", phase="3g")
        run = self.root / "live-director-run"
        run.mkdir()
        parent, live = self.live_director(unit)
        live = replace(live, run=staff.OpenRun(run))
        record = self.save_recovery_staff((producer, parent, live, reviewer))
        operation = str(uuid4())

        with (patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"),
              patch.object(state_backup_peer, "stage_revision", side_effect=AssertionError("staged a revision"))):
            before = record.read_bytes()
            # The staff reader refuses the mixed parent link before the switch can stage a revision.
            with self.assertRaisesRegex(state_backup.BackupRefused, "requires a test_unit or test_showrunner parent"):
                state_backup_peer.preflight_for_switch(members=(reviewer.id,))
            self.assertEqual(record.read_bytes(), before)
            self.assertFalse(moves.member_move_claim_folder().exists())
            with self.assertRaisesRegex(state_backup.BackupRefused, "requires a test_unit or test_showrunner parent"):
                state_backup_peer.export_for_switch(operation=operation, members=(reviewer.id,))
            self.assertEqual(record.read_bytes(), before)
        self.assertFalse(self.ssh_log.exists())

    def test_switch_export_skips_all_live_or_unknown_members_and_refuses_mixed_groups(self) -> None:
        producer, showrunner, unit, reviewer = self.staff_for_recovery("claude", phase="3g")
        parent, live = self.live_director(replace(unit, id=staff.StaffId(str(uuid4())),
                                                  current_session=staff.StaffId(str(uuid4()))))
        live = replace(live, ownership=reviewer.ownership)
        record = self.save_recovery_staff((producer, showrunner, unit, reviewer, parent, live))
        before = record.read_bytes()
        unknown = staff.StaffId(str(uuid4()))

        with (patch.dict(os.environ, self.env, clear=True),
              patch.object(role_map, "is_role_map_host", side_effect=AssertionError("checked the role-map host")),
              patch.object(state_backup_peer, "peer_destination", side_effect=AssertionError("read the peer"))):
            selections = ((live.id,), (unknown,), (live.id, unknown))
            for members in selections:
                with self.subTest(members=members):
                    state_backup_peer.preflight_for_switch(members=members)
                    state_backup_peer.export_for_switch(operation=str(uuid4()), members=members)
            for others, names in (((live.id,), live.name), ((unknown,), unknown),
                                  ((live.id, unknown), f"{live.name}, {unknown}")):
                members = (reviewer.id, *others)
                with self.subTest(members=members):
                    reason = f"the switch mixes test roles with live or unknown members: {names}"
                    with self.assertRaisesRegex(state_backup.BackupRefused, reason):
                        state_backup_peer.preflight_for_switch(members=members)
                    with self.assertRaisesRegex(state_backup.BackupRefused, reason):
                        state_backup_peer.export_for_switch(operation=str(uuid4()), members=members)
        self.assertEqual(record.read_bytes(), before)
        self.assertFalse(self.ssh_log.exists())

    def test_mac_switch_exports_and_restores_on_the_member_host(self) -> None:
        self.use_private_recovery_config()
        _ = shutil.copyfile(ROOT / "config/catch_up.conf", self.root / "config/catch_up.conf")
        self.env["USER_ZONE"] = "UTC"
        producer, showrunner, unit, reviewer = self.staff_for_recovery("claude", phase="3g")
        source_host = "mac"
        run = self.root / "member-run"
        unit = replace(unit, run=staff.OpenRun(run))
        reviewer = replace(reviewer, ownership=staff.RecordedOwnership(1, "claude", source_host))
        authority_file = self.save_recovery_staff((producer, showrunner, unit, reviewer))
        member_file = self.root / "member" / "staff.json"
        instance, operation = str(uuid4()), str(uuid4())
        key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id, "review", instance, instance)
        self.recorder_fixture(run, unit, reviewer, key, True, pass_record.AssignmentDeliveryState.PREPARED)
        order = run / "phases/3/work-order.md"
        original = order.read_bytes()
        reservation = order.with_name(phase_reservation.STATE_FILE)
        original_reservation = reservation.read_bytes()
        transcript = self.root / "member-transcript.jsonl"
        _ = transcript.write_text('{"type":"user","message":{"content":"member fixture context"}}\n', encoding="utf-8")
        request = moves.MemberMoveRequest(operation, "fixture revision", "codex1", moves.ProfileFamilyMove.SWITCH)
        proof = staff.NativeOwnerStart("codex", source_host, datetime.now(UTC))
        destination = staff.StaffId(str(uuid4()))
        home = self.root / ".codex1"
        owner_writes: list[str] = []

        def role_map_transport(arguments: list[str], *, input_text: str | None = None,
                               machine: str = staff.OWNER_MACHINE) -> object:
            self.assertEqual(machine, role_map.ROLE_MAP_HOST)
            self.assertIsInstance(staff.row_activity(reviewer.id), staff.RowAvailable)
            with (patch.dict(os.environ, {"STAFF_FILE": str(authority_file)}),
                  patch("socket.gethostname", return_value=machine), patch.object(staff, "is_owner", return_value=True)):
                if arguments == ["show", "--snapshot", "--gzip"]:
                    return cast(object, json.loads(staff.authority_snapshot().encode()))
                self.assertEqual(arguments[0], "owner-write")
                assert input_text is not None
                with patch("sys.stdin", StringIO(input_text)), redirect_stdout(StringIO()) as output:
                    self.assertEqual(staff.main([*arguments, "--json"]), 0)
                if arguments[1] in ("fence-switch", "publish-switch"):
                    owner_writes.append(arguments[1])
                return cast(object, json.loads(output.getvalue()))

        linux_queue = self.root / "authority-queue"
        linux_queue.mkdir()
        with (patch.dict(os.environ, self.env, clear=True),
              patch("socket.gethostname", return_value=role_map.ROLE_MAP_HOST)):
            prior = state_backup_peer.stage_revision(linux_queue, {"file": b"authority backup"})
            _ = state_backup_peer.copy_peer_revisions(linux_queue, state_backup_peer.peer_destination())
        with (patch.dict(os.environ, {**self.env, "STAFF_FILE": str(member_file)}, clear=True),
              patch("socket.gethostname", return_value=source_host),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(staff, "is_owner", return_value=False),
              patch.object(staff, "_remote", side_effect=role_map_transport),
              patch.object(catch_up, "find_transcript", return_value=transcript) as find,
              patch.object(state_backup_peer, "_foreground_account", return_value=str(home))):
            _ = moves.queue_member_move(reviewer.id, request)
            self.assertIsInstance(moves.admit_member_move(reviewer.id, request, request.revision), moves.MemberMoveClaim)
            members = (reviewer.id,)
            state_backup_peer.export_for_switch(operation=operation, members=members)
            find.assert_called_once_with(f"session:{reviewer.current_session}")
            queue = self.state / "test-role-peer"
            archive, = state_backup_peer.queued_revisions(queue)
            revision = state_backup_peer.read_revision(archive)
            self.assertEqual(revision.files["work-orders/1.md"], original)
            self.assertEqual(revision.files["phases/1/mapping.json"], original_reservation)
            self.assertEqual(staff.authority_snapshot().by_id(unit.id), unit)
            self.assertTrue(any(b"member fixture context" in content for content in revision.files.values()))
            self.assertEqual(owner_writes, ["fence-switch"])
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), reviewer.id), staff.OwnerFenced)

            updated_order = b"Review the updated work."
            updated_reservation = b'{"reservation_id":"director-update"}'
            _ = order.write_bytes(updated_order)
            _ = reservation.write_bytes(updated_reservation)
            _ = self.prove_switch_fixture(reviewer.id, operation, proof.started_at, destination)
            state_backup_peer.restore_for_switch(member=reviewer.id, destination=destination,
                                                 native_start=proof.encode(), account_home=home)
            self.assertEqual(order.read_bytes(), updated_order)
            self.assertEqual(reservation.read_bytes(), updated_reservation)
            state_backup_peer.export_for_switch(operation=operation, members=members)
            self.assertEqual(state_backup_peer.queued_revisions(queue), [archive])
            state_backup_peer.restore_for_switch(member=reviewer.id, destination=destination,
                                                 native_start=proof.encode(), account_home=home)
            self.assertEqual(order.read_bytes(), updated_order)
            self.assertEqual(reservation.read_bytes(), updated_reservation)
            owner = staff.resolve_owner(staff.authority_snapshot(), reviewer.id)
            assert isinstance(owner, staff.StaffOwner), owner
            self.assertEqual((owner.native_session, owner.generation), (destination, 2))
            _ = state_backup_peer.copy_peer_revisions(queue, state_backup_peer.peer_destination())
        self.assertEqual(owner_writes, ["fence-switch", "publish-switch"])
        self.assertFalse(member_file.exists())
        member_archive = self.root / "mac/backups" / source_host / "test-role-state" / archive.name
        self.assertEqual(state_backup_peer.read_revision(member_archive), revision)
        self.assertEqual(state_backup_peer.read_revision(self.peer_archive(1)), prior)

    def test_a_test_worker_with_an_open_pass_and_no_work_order_completes_the_switch(self) -> None:
        self.use_private_recovery_config()
        _ = shutil.copyfile(ROOT / "config/catch_up.conf", self.root / "config/catch_up.conf")
        self.env["USER_ZONE"] = "UTC"
        producer, showrunner, unit, reviewer = self.staff_for_recovery("claude", phase="3g")
        run = self.root / "no-work-order-run"
        unit = replace(unit, run=staff.OpenRun(run))
        _ = self.save_recovery_staff((producer, showrunner, unit, reviewer))
        instance, operation = str(uuid4()), str(uuid4())
        key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id, "review", instance, instance)
        self.recorder_fixture(run, unit, reviewer, key, True, pass_record.AssignmentDeliveryState.PREPARED)
        (run / "phases/3/work-order.md").unlink()
        state = pass_record.read_state(run)
        passed = pass_record.pass_slots(state)["review"]
        for phase in (*cast(list[dict[str, object]], state["open_phases"]), cast(dict[str, object], passed["phase"])):
            del phase["work_order_file"]
        pass_record.write_state(run, state)
        transcript = self.root / "worker-transcript.jsonl"
        _ = transcript.write_text('{"type":"user","message":{"content":"worker fixture context"}}\n', encoding="utf-8")
        destination, home = staff.StaffId(str(uuid4())), self.root / ".codex1"
        proof = staff.NativeOwnerStart("codex", "natedev", datetime.now(UTC))
        with (patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"),
              patch.object(catch_up, "find_transcript", return_value=transcript),
              patch.object(state_backup_peer, "_foreground_account", return_value=str(home))):
            state_backup_peer.preflight_for_switch(members=(reviewer.id,))
            self.stop_switch_fixture(operation, proof.started_at, (reviewer,))
            state_backup_peer.export_for_switch(operation=operation, members=(reviewer.id,))
            archive, = state_backup_peer.queued_revisions(self.state / "test-role-peer")
            files = state_backup_peer.read_revision(archive).files
            self.assertFalse([name for name in files if name.startswith("work-orders/")])
            _ = self.prove_switch_fixture(reviewer.id, operation, proof.started_at, destination)
            state_backup_peer.restore_for_switch(member=reviewer.id, destination=destination,
                                                 native_start=proof.encode(), account_home=home)
            owner = staff.resolve_owner(staff.authority_snapshot(), reviewer.id)
            assert isinstance(owner, staff.StaffOwner), owner
            self.assertEqual((owner.native_session, owner.generation), (destination, 2))
        restored = pass_record.pass_slots(pass_record.read_state(run))["review"]
        for field in ("worker_id", "instance_id", "status", "phase", "prompt_file", "prompt_digest"):
            self.assertEqual(restored[field], passed[field], field)

    def test_a_second_task_of_a_worker_gets_its_own_catch_up_file_at_the_second_switch(self) -> None:
        self.use_private_recovery_config()
        _ = shutil.copyfile(ROOT / "config/catch_up.conf", self.root / "config/catch_up.conf")
        self.env["USER_ZONE"] = "UTC"
        producer, showrunner, unit, reviewer = self.staff_for_recovery("claude", phase="3h")
        run = self.root / "two-task-run"
        unit = replace(unit, run=staff.OpenRun(run))
        _ = self.save_recovery_staff((producer, showrunner, unit, reviewer))
        first = str(uuid4())
        key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id, "review", first, first)
        self.recorder_fixture(run, unit, reviewer, key, True, pass_record.AssignmentDeliveryState.PREPARED)
        task = json.dumps(pass_record.pass_slots(pass_record.read_state(run))["review"])
        transcript = self.root / "worker-transcript.jsonl"
        contexts: list[Path] = []
        families: tuple[staff.NativeFamily, ...] = ("codex", "claude")
        with (patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"),
              patch.object(catch_up, "find_transcript", return_value=transcript)):
            for family, instance in zip(families, (first, str(uuid4())), strict=True):
                state = pass_record.read_state(run, resolve_staff=False)
                state["pass"] = {"review": cast(object, json.loads(task.replace(first, instance)))}
                pass_record.write_state(run, state)
                _ = transcript.write_text(json.dumps({"type": "user", "message": {"content": f"context of {instance}"}}) + "\n",
                                          encoding="utf-8")
                operation, destination, home = str(uuid4()), staff.StaffId(str(uuid4())), self.root / f".{family}1"
                proof = staff.NativeOwnerStart(family, "natedev", datetime.now(UTC))
                worker = staff.authority_snapshot().by_id(reviewer.id)
                assert worker is not None
                self.stop_switch_fixture(operation, proof.started_at, (worker,))
                state_backup_peer.export_for_switch(operation=operation, members=(reviewer.id,))
                path = self.prove_switch_fixture(reviewer.id, operation, proof.started_at, destination)
                with patch.object(state_backup_peer, "_foreground_account", return_value=str(home)):
                    state_backup_peer.restore_for_switch(member=reviewer.id, destination=destination,
                                                         native_start=proof.encode(), account_home=home)
                owner = staff.resolve_owner(staff.authority_snapshot(), reviewer.id)
                assert isinstance(owner, staff.StaffOwner), owner
                self.assertEqual(owner.native_session, destination)
                restored = pass_record.pass_slots(pass_record.read_state(run, resolve_staff=False))["review"]
                recovery = pass_record.object_dict(restored.get("assignment_recovery")) or {}
                context = Path(pass_record.string(recovery.get("catch_up_file")))
                self.assertIn(f"Read the catch-up context in {json.dumps(str(context))}.",
                              pass_record.dispatch_delivery(restored).line)
                self.assertIn(f"context of {instance}", context.read_text(encoding="utf-8"))
                contexts.append(context)
                claim = moves.read_member_move_claims(reviewer.id).admitted
                assert isinstance(claim, moves.MemberMoveClaim)
                journal = stop_resume.ProfileSwitchJournal.read(path, owner.row)
                replace(journal, step=stop_resume.ProfileSwitchStep.WORK_CONFIRMED).save(path)
                self.assertTrue(moves.finish_member_move(reviewer.id, claim))
        self.assertIn(f"context of {first}", contexts[0].read_text(encoding="utf-8"))
        self.assertNotEqual(*contexts)

    def test_switch_export_requires_a_claim_for_its_operation(self) -> None:
        self.use_private_recovery_config()
        producer, _, _, reviewer = self.staff_for_recovery("claude", phase="3e")
        row = replace(producer, ownership=reviewer.ownership)
        record = self.save_recovery_staff((row,))
        operation = str(uuid4())

        with (patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"),
              patch.object(state_backup_peer, "stage_revision", side_effect=AssertionError("staged a revision"))):
            before = record.read_bytes()
            with self.assertRaisesRegex(state_backup.BackupRefused, "no admitted claim for the recovery operation"):
                state_backup_peer.export_for_switch(operation=operation, members=(row.id,))
            self.assertEqual(record.read_bytes(), before)

            self.stop_switch_fixture(operation, datetime.now(UTC), (row,))
            before = record.read_bytes()
            with self.assertRaisesRegex(state_backup.BackupRefused, "no admitted claim for the recovery operation"):
                state_backup_peer.export_for_switch(operation=str(uuid4()), members=(row.id,))
            self.assertEqual(record.read_bytes(), before)
        self.assertFalse(self.ssh_log.exists())

    def test_cross_host_switch_requires_the_peer_and_retries_an_existing_revision(self) -> None:
        self.use_private_recovery_config()
        producer, _, _, reviewer = self.staff_for_recovery("claude", phase="3g")
        row = replace(producer, ownership=reviewer.ownership, worktree=staff.PresentWorktree("mac", self.root))
        record = self.save_recovery_staff((row,))
        operation, destination = str(uuid4()), staff.StaffId(str(uuid4()))
        proof = staff.NativeOwnerStart("codex", "mac", datetime.now(UTC))
        home = self.root / ".codex1"
        queue = self.state / "test-role-peer"
        peer_processes = self.root / "cross-host-peer-processes.json"
        self.env["FIXTURE_PEER_PROCESSES"] = str(peer_processes)

        with patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"):
            before = record.read_bytes()
            with patch.dict(os.environ, {"FIXTURE_PEER_DISCONNECTED": "1"}):
                with self.assertRaisesRegex(state_backup.BackupRefused, "the switch peer fixture-mac is unreachable"):
                    state_backup_peer.preflight_for_switch(members=(row.id,))
                self.assertEqual(record.read_bytes(), before)
                self.assertFalse(moves.member_move_claim_folder().exists())
                self.assertFalse(queue.exists())
                self.stop_switch_fixture(operation, proof.started_at, (row,))
                with self.assertRaisesRegex(state_backup.BackupRefused, "SSH to fixture-mac failed"):
                    state_backup_peer.export_for_switch(operation=operation, members=(row.id,))
                _ = self.prove_switch_fixture(row.id, operation, proof.started_at, destination)
                with self.assertRaisesRegex(state_backup.BackupRefused, "peer revision verification failed"):
                    state_backup_peer.restore_for_switch(member=row.id, destination=destination,
                                                         native_start=proof.encode(), account_home=home)
            archive, = state_backup_peer.queued_revisions(queue)
            revision = state_backup_peer.read_revision(archive)
            self.assertFalse(self.peer_archive(1).exists())
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), row.id), staff.OwnerFenced)

            state_backup_peer.preflight_for_switch(members=(row.id,))
            with patch.object(state_backup_peer, "stage_revision", side_effect=AssertionError("staged a second revision")):
                state_backup_peer.export_for_switch(operation=operation, members=(row.id,))
            self.assertEqual(state_backup_peer.queued_revisions(queue), [archive])
            self.assertEqual(state_backup_peer.read_revision(self.peer_archive(1)), revision)
            shutil.rmtree(archive.parent)
            _ = peer_processes.write_text(json.dumps({row.id: [destination, proof.family, str(home)]}), encoding="utf-8")
            state_backup_peer.restore_for_switch(member=row.id, destination=destination,
                                                 native_start=proof.encode(), account_home=home)
            owner = staff.resolve_owner(staff.authority_snapshot(), row.id)
            assert isinstance(owner, staff.StaffOwner), owner
            self.assertEqual((owner.native_session, owner.generation), (destination, 2))
        self.assertFalse(self.send_log.exists())

    def test_switch_export_and_restore_select_the_same_host_route(self) -> None:
        self.use_private_recovery_config()
        producer, showrunner, unit, reviewer = self.staff_for_recovery("claude", phase="3g")
        local = replace(unit, ownership=reviewer.ownership, worktree=staff.PresentWorktree("NateDev.fixture", self.root))
        remote = replace(producer, ownership=reviewer.ownership, worktree=staff.PresentWorktree("mac", self.root))
        _ = self.save_recovery_staff((showrunner, local, remote))
        home = self.root / ".codex1"
        peer_processes = self.root / "switch-route-processes.json"
        self.env["FIXTURE_PEER_PROCESSES"] = str(peer_processes)

        with (patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"),
              patch.object(state_backup_peer, "_foreground_account", return_value=str(home)) as foreground):
            cases = ((local, "NateDev.fixture", False), (remote, "mac", True))
            for number, (row, host, crosses_hosts) in enumerate(cases, 1):
                with self.subTest(host=host):
                    operation, destination = str(uuid4()), staff.StaffId(str(uuid4()))
                    proof = staff.NativeOwnerStart("codex", host, datetime.now(UTC))
                    self.stop_switch_fixture(operation, proof.started_at, (row,))
                    state_backup_peer.export_for_switch(operation=operation, members=(row.id,))
                    archive = self.staged_peer_archive(number)
                    self.assertTrue(archive.is_file())
                    self.assertEqual(self.peer_archive(number).exists(), crosses_hosts)
                    _ = self.prove_switch_fixture(row.id, operation, proof.started_at, destination)
                    if crosses_hosts:
                        shutil.rmtree(archive.parent)
                        _ = peer_processes.write_text(json.dumps({row.id: [destination, proof.family, str(home)]}))
                    state_backup_peer.restore_for_switch(member=row.id, destination=destination,
                                                         native_start=proof.encode(), account_home=home)
                    owner = staff.resolve_owner(staff.authority_snapshot(), row.id)
                    assert isinstance(owner, staff.StaffOwner), owner
                    self.assertEqual((owner.native_session, owner.generation), (destination, 2))
                    if not crosses_hosts:
                        self.assertFalse(self.ssh_log.exists())
                        pane = restart.ProfileSwitchPane("fixture", row.id, f"terminal-{row.id}")
                        foreground.assert_called_once_with(pane, destination, proof.family)
                    else:
                        self.assertTrue(self.ssh_log.is_file())
                        self.assertEqual(foreground.call_count, 1)

    def test_switch_export_keeps_its_fence_when_staging_fails(self) -> None:
        self.use_private_recovery_config()
        producer, _, _, reviewer = self.staff_for_recovery("claude", phase="3f")
        row = replace(producer, ownership=reviewer.ownership)
        _ = self.save_recovery_staff((row,))
        operation = str(uuid4())
        request = moves.MemberMoveRequest(operation, "fixture revision", "codex1", moves.ProfileFamilyMove.SWITCH)
        queue = self.state / "test-role-peer"

        with patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"):
            _ = moves.queue_member_move(row.id, request)
            self.assertIsInstance(moves.admit_member_move(row.id, request, request.revision), moves.MemberMoveClaim)
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), row.id), staff.StaffOwner)
            with (patch.object(state_backup_peer, "stage_revision", side_effect=OSError("fixture staging failure")),
                  self.assertRaisesRegex(state_backup.BackupRefused, "fixture staging failure")):
                state_backup_peer.export_for_switch(operation=operation, members=(row.id,))
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), row.id), staff.OwnerFenced)
            self.assertEqual(state_backup_peer.queued_revisions(queue), [])
            self.assertFalse(self.ssh_log.exists())

            state_backup_peer.export_for_switch(operation=operation, members=(row.id,))
            archive, = state_backup_peer.queued_revisions(queue)
            revision = state_backup_peer.read_revision(archive)
            scope = state_backup_peer.read_object(revision.files[state_backup_peer.RECOVERY_SCOPE], "recovery scope")
            self.assertEqual(scope["operation"], operation)
            self.assertFalse(self.peer_archive(1).exists())
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), row.id), staff.OwnerFenced)
        self.assertFalse(self.send_log.exists())

    def test_switch_export_refuses_a_row_change_during_export(self) -> None:
        self.use_private_recovery_config()
        producer, _, _, reviewer = self.staff_for_recovery("claude", phase="3e")
        row = replace(producer, ownership=reviewer.ownership)
        _ = self.save_recovery_staff((row,))
        operation = str(uuid4())
        new_home = staff.SessionHome(self.root / "changed-home")
        real_export = state_backup_peer.export_member

        def export_member(member: staff.StaffRow, profiles: list[dict[str, object]]) -> dict[str, object]:
            saved = real_export(member, profiles)
            _ = staff.set_home(member.id, new_home)
            return saved

        with (patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"),
              patch.object(state_backup_peer, "export_member", side_effect=export_member) as exported):
            self.stop_switch_fixture(operation, datetime.now(UTC), (row,))
            with self.assertRaisesRegex(state_backup.BackupRefused, "staff or assignment changed during export"):
                state_backup_peer.export_for_switch(operation=operation, members=(row.id,))
            exported.assert_called_once()
            changed = staff.authority_snapshot().by_id(row.id)
            assert changed is not None
            self.assertEqual(changed.home, new_home)
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), row.id), staff.OwnerFenced)
        self.assertFalse(self.ssh_log.exists())
        self.assertFalse(self.peer_archive(1).exists())

    def test_switch_export_and_restore_a_producer_without_an_open_run(self) -> None:
        self.use_private_recovery_config()
        producer, _, _, _ = self.staff_for_recovery("claude", phase="3d")
        now = datetime.now(UTC)
        receipt_id = str(uuid4())
        producer = replace(producer, worktree=staff.PresentWorktree("natedev", self.root),
                           home=staff.SessionHome(self.root / ".claude3"),
                           ownership=staff.RecordedOwnership(1, "claude", "natedev"),
                           delivery_receipts={receipt_id: now})
        _ = self.save_recovery_staff((producer,))
        operation, destination = str(uuid4()), staff.StaffId(str(uuid4()))
        proof = staff.NativeOwnerStart("codex", "natedev", now)
        home = self.root / ".codex1"

        with (patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"),
              patch.object(state_backup_peer, "_foreground_account", return_value=str(home)),
              patch.object(progress_history, "assignment_recovery_keys", side_effect=AssertionError("read a run")),
              patch.object(progress_history, "has_peer_revision", side_effect=AssertionError("checked a run"))):
            self.stop_switch_fixture(operation, now, (producer,))
            state_backup_peer.export_for_switch(operation=operation, members=(producer.id,))
            revision = state_backup_peer.read_revision(self.staged_peer_archive(1))
            self.assertEqual(set(revision.files), {state_backup_peer.RECOVERY_SCOPE, f"members/{producer.id}.json"})
            scope = state_backup_peer.read_object(revision.files[state_backup_peer.RECOVERY_SCOPE], "recovery scope")
            self.assertNotIn("source_run", scope)
            self.assertNotIn("assignments", scope)
            self.assertNotIn("run_artifacts", scope)

            fenced = staff.authority_snapshot().by_id(producer.id)
            assert fenced is not None
            self.assertEqual(fenced.ownership, staff.RecordedOwnership(1, "claude", "natedev", fenced=True))
            _ = self.save_recovery_staff((replace(fenced, delivery_receipts={}),))
            _ = self.prove_switch_fixture(producer.id, operation, now, destination)
            state_backup_peer.restore_for_switch(member=producer.id, destination=destination, native_start=proof.encode(),
                                                 account_home=home)
            owner = staff.resolve_owner(staff.authority_snapshot(), producer.id)
            assert isinstance(owner, staff.StaffOwner), owner
            self.assertEqual((owner.native_session, owner.family, owner.generation), (destination, "codex", 2))
            self.assertEqual(owner.row.run, staff.NoRun())
            self.assertEqual(owner.row.delivery_receipts, {receipt_id: now})
        self.assertFalse(self.send_log.exists())

    def test_switch_export_for_a_group_without_an_open_run_restores_each_proved_member(self) -> None:
        self.use_private_recovery_config()
        producer, showrunner, _, _ = self.staff_for_recovery("claude", phase="3e")
        ownership = staff.RecordedOwnership(1, "claude", "natedev")
        rows = (replace(producer, ownership=ownership), replace(showrunner, ownership=ownership))
        _ = self.save_recovery_staff(rows)
        operation = str(uuid4())
        proof = staff.NativeOwnerStart("codex", "natedev", datetime.now(UTC))
        home = self.root / ".codex1"
        identities = tuple(row.id for row in rows)

        with (patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"),
              patch.object(state_backup_peer, "_foreground_account", return_value=str(home))):
            self.stop_switch_fixture(operation, proof.started_at, rows)
            state_backup_peer.export_for_switch(operation=operation, members=identities)
            with self.assertRaisesRegex(state_backup.BackupRefused, "export already uses this recovery operation"):
                state_backup_peer.export_for_switch(operation=operation, members=(identities[0],))
            for row in rows:
                self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), row.id), staff.OwnerFenced)
                destination = staff.StaffId(str(uuid4()))
                _ = self.prove_switch_fixture(row.id, operation, proof.started_at, destination)
                state_backup_peer.restore_for_switch(member=row.id, destination=destination, native_start=proof.encode(),
                                                     account_home=home)
                owner = staff.resolve_owner(staff.authority_snapshot(), row.id)
                assert isinstance(owner, staff.StaffOwner), owner
                self.assertEqual((owner.native_session, owner.generation), (destination, 2))
            self.assertEqual(state_backup_peer.queued_revisions(self.state / "test-role-peer"), [self.staged_peer_archive(1)])
        self.assertFalse(self.send_log.exists())

    def test_switch_group_restores_the_second_member_after_the_first_rolls_back(self) -> None:
        self.use_private_recovery_config()
        producer, showrunner, unit, reviewer = self.staff_for_recovery("claude", phase="3e")
        run = self.root / "group-run"
        source_home = staff.SessionHome(self.root / ".claude1")
        first = replace(reviewer, home=source_home)
        second = replace(unit, run=staff.OpenRun(run), ownership=reviewer.ownership)
        _ = self.save_recovery_staff((producer, showrunner, second, first))
        instance, operation = str(uuid4()), str(uuid4())
        key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), first.id, "review", instance, instance)
        self.recorder_fixture(run, second, first, key, True, pass_record.AssignmentDeliveryState.PREPARED)
        now = datetime.now(UTC)
        proof = staff.NativeOwnerStart("codex", "natedev", now)
        destination = staff.StaffId(str(uuid4()))
        home = self.root / ".codex1"

        with (patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"),
              patch.object(state_backup_peer, "_foreground_account", return_value=str(home)),
              patch("scripts.production.worker_admission.catch_up_context", return_value=b"private catch-up context"),
              patch.object(progress_history, "restore_assignment", side_effect=AssertionError("imported the rolled back pass"))):
            self.stop_switch_fixture(operation, now, (first, second))
            state_backup_peer.export_for_switch(operation=operation, members=(first.id, second.id))
            fenced = staff.authority_snapshot().by_id(first.id)
            assert fenced is not None
            journal_path = (shutdown_state_root() / "profile-switches" / moves.native_row_key(operation)
                            / moves.native_row_key(first.id))
            journal = stop_resume.ProfileSwitchJournal.read(journal_path, fenced)
            original_proof = staff.NativeOwnerStart("claude", "natedev", now)
            rolled_back = staff.publish_switch_owner(fenced, first.current_session, original_proof, home=source_home)
            _ = self.prove_switch_fixture(second.id, operation, now, destination)
            with self.assertRaisesRegex(state_backup.BackupRefused, "saved owner identity changed"):
                state_backup_peer.restore_for_switch(member=second.id, destination=destination,
                                                     native_start=proof.encode(), account_home=home)
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), second.id), staff.OwnerFenced)

            replace(journal, step=stop_resume.ProfileSwitchStep.ROLLED_BACK, destination=first.current_session,
                    rollback_owner=fenced).save(journal_path)
            state_backup_peer.restore_for_switch(member=second.id, destination=destination,
                                                 native_start=proof.encode(), account_home=home)
            claim = moves.read_member_move_claims(first.id).admitted
            assert isinstance(claim, moves.MemberMoveClaim)
            self.assertTrue(moves.finish_member_move(first.id, claim))
            state_backup_peer.restore_for_switch(member=second.id, destination=destination,
                                                 native_start=proof.encode(), account_home=home)
            record = staff.authority_snapshot()
            self.assertEqual(record.by_id(first.id), rolled_back)
            owner = staff.resolve_owner(record, second.id)
            assert isinstance(owner, staff.StaffOwner), owner
            self.assertEqual((owner.native_session, owner.generation), (destination, 2))
        self.assertFalse(self.send_log.exists())

    def test_switch_export_derives_director_work_orders_and_replays_the_same_operation(self) -> None:
        self.use_private_recovery_config()
        producer, showrunner, unit, reviewer = self.staff_for_recovery("claude", phase="3d")
        run = self.root / "director-open-run"
        unit = replace(unit, run=staff.OpenRun(run), ownership=reviewer.ownership)
        _ = self.save_recovery_staff((producer, showrunner, unit, reviewer))
        instance, operation = str(uuid4()), str(uuid4())
        key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id, "review", instance, instance)
        self.recorder_fixture(run, unit, reviewer, key, True, pass_record.AssignmentDeliveryState.PREPARED)
        order = run / "phases/3/work-order.md"
        original = order.read_bytes()
        proof = staff.NativeOwnerStart("codex", "natedev", datetime.now(UTC))
        destination = staff.StaffId(str(uuid4()))
        home = self.root / ".codex1"
        real_stage = state_backup_peer.stage_revision

        def stage(state: Path, files: Mapping[str, bytes]) -> state_backup_peer.VerifiedRevision:
            self.assertIsInstance(staff.row_activity(unit.id), staff.RowAvailable)
            return real_stage(state, files)

        with (patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"),
              patch.object(state_backup_peer, "_foreground_account", return_value=str(home))):
            self.stop_switch_fixture(operation, proof.started_at, (unit,))
            with patch.object(state_backup_peer, "stage_revision", side_effect=stage) as staged:
                state_backup_peer.export_for_switch(operation=operation, members=(unit.id,))
            staged.assert_called_once()
            revision = state_backup_peer.read_revision(self.staged_peer_archive(1))
            self.assertEqual(revision.files["work-orders/1.md"], original)
            self.assertNotIn(f"members/{reviewer.id}.json", revision.files)
            self.assertFalse(any(name.startswith("assignments/") for name in revision.files))
            order.unlink()
            journal = self.prove_switch_fixture(unit.id, operation, proof.started_at, destination)
            state_backup_peer.restore_for_switch(member=unit.id, destination=destination, native_start=proof.encode(),
                                                 account_home=home)
            self.assertFalse(order.exists())
            published = staff.resolve_owner(staff.authority_snapshot(), unit.id)
            assert isinstance(published, staff.StaffOwner), published
            self.assertEqual((published.native_session, published.generation), (destination, 2))
            claim = moves.read_member_move_claims(unit.id).admitted
            assert isinstance(claim, moves.MemberMoveClaim)
            saved = stop_resume.ProfileSwitchJournal.read(journal, published.row)
            replace(saved, step=stop_resume.ProfileSwitchStep.WORK_CONFIRMED).save(journal)
            self.assertTrue(moves.finish_member_move(unit.id, claim))
            with patch.object(state_backup_peer, "stage_revision", side_effect=AssertionError("staged a second revision")):
                state_backup_peer.export_for_switch(operation=operation, members=(unit.id,))
            self.assertEqual(state_backup_peer.read_revision(self.staged_peer_archive(1)).digest, revision.digest)
            self.assertFalse(self.staged_peer_archive(2).exists())
            self.assertFalse(self.ssh_log.exists())
        self.assertFalse(self.send_log.exists())

    def test_worker_only_switch_group_restores_each_worker_without_a_director_claim(self) -> None:
        self.use_private_recovery_config()
        producer, showrunner, unit, first = self.staff_for_recovery("claude", phase="3c")
        second_id, unrelated_id = staff.StaffId(str(uuid4())), staff.StaffId(str(uuid4()))
        second = replace(first, id=second_id, name=first.name + "-second", current_session=second_id)
        unrelated = replace(first, id=unrelated_id, name=first.name + "-unrelated", current_session=unrelated_id)
        source, target = self.root / "worker-source", self.root / "worker-restore"
        unit = replace(unit, run=staff.OpenRun(target))
        _ = self.save_recovery_staff((producer, showrunner, unit, first, second, unrelated))
        instance, next_instance, operation = str(uuid4()), str(uuid4()), str(uuid4())
        first_key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), first.id, first.name, instance, instance)
        second_key = replace(first_key, staff_id=second.id, slot=second.name, instance_id=next_instance,
                             completion_id=next_instance)
        prepared = pass_record.AssignmentDeliveryState.PREPARED
        self.recorder_fixture(source, unit, first, first_key, True, prepared)
        self.recorder_fixture(target, unit, first, first_key, False, prepared)
        fields = pass_record.read_state(source, resolve_staff=False)
        passed = pass_record.pass_slots(fields)[first_key.slot]
        delivery = pass_record.dispatch_delivery(passed)
        new_delivery = replace(delivery, line=delivery.line.replace(instance, next_instance), completion_id=next_instance,
                               reply_file=str(source / "second-reply"), early_ready="")
        second_pass = {**passed, "instance_id": next_instance, "team_slot": second_key.slot,
                       "worker_id": second.id, "worker_name": second.name, "delivery": asdict(new_delivery)}
        pass_record.set_assignment_delivery_state(second_pass, next_instance, prepared)
        fields["pass"] = {first_key.slot: passed, second_key.slot: second_pass}
        pass_record.write_state(source, fields)
        first_destination, second_destination = staff.StaffId(str(uuid4())), staff.StaffId(str(uuid4()))
        proof = staff.NativeOwnerStart("codex", "natedev", datetime.now(UTC))
        home = self.root / "worker-destination-account"
        real_import = progress_history.restore_assignment

        def move_unrelated_worker() -> accounts.SessionMoveOutcome:
            return accounts.move_profile_account(unrelated, staff.authority_snapshot(), "claude2", str(uuid4()), "claude1")

        def during_import(run: Path, key: pass_record.AssignmentRecoveryKey, saved: progress_history.SavedAssignment,
                          paths: Mapping[Path, Path], *, allow_in_place: bool = False) -> (
                progress_history.RestoredAssignment | progress_history.NoVerifiedRevision | progress_history.UncertainDispatch):
            if key == first_key:
                self.assertIsInstance(staff.row_activity(first.id), staff.RowAvailable)
                self.assertIsInstance(staff.row_activity(second.id), staff.RowAvailable)
                self.assertEqual(move_worker.submit(move_unrelated_worker).result(timeout=2), started_move)
            return real_import(run, key, saved, paths, allow_in_place=allow_in_place)

        started_move = ClaudeUp(unrelated.current_session, "private-move-pane", "claude2")

        def start_private_move(move: pane_moves.WorkerMove, hold: worker_panes.WorkerLockHold,
                               _claim_renewals: ExitStack) -> ClaudeUp:
            self.assertEqual(move.row.kind, "test_worker")
            self.assertEqual(move.row.id, unrelated.id)
            self.assertTrue(hold.owns(unrelated))
            return started_move

        with (patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"),
              patch("scripts.production.worker_admission.catch_up_context", return_value=b"worker fixture context"),
              patch.object(state_backup_peer, "_foreground_account", return_value=str(home))):
            set_fixture_test_route(Path(self.env["HOME"]), claude="claude2")
            self.export_switch_fixture(source, operation, (first, second))
            self.assertIs(moves.read_member_move_claims(unit.id).admitted, moves.NoAdmittedMemberMove.NONE)
            revision = state_backup_peer.read_revision(self.peer_archive(1))
            self.assertNotIn(f"members/{unit.id}.json", revision.files)
            shutil.rmtree(source)
            journal = self.prove_switch_fixture(first.id, operation, proof.started_at, first_destination)
            with (ThreadPoolExecutor(max_workers=1) as move_worker,
                  patch.object(progress_history, "restore_assignment", side_effect=during_import),
                  patch.object(herdr, "shared_session", return_value="fixture"),
                  patch.object(pane_reader, "herdr_binary", return_value=str(self.root / "bin/herdr")),
                  patch.object(pane_moves, "run_for_worker", return_value=target),
                  patch.object(pane_moves, "_move_locked", side_effect=start_private_move) as move_started,
                  patch.object(pane_moves, "finish_worker_authority_claim", return_value=True),
                  patch.object(stop_resume, "_await_row_operation", side_effect=AssertionError("the move waited for a row"))):
                state_backup_peer.restore_for_switch(member=first.id, destination=first_destination,
                                                     native_start=proof.encode(), account_home=home)
                move_started.assert_called_once()
            membership = staff.authority_snapshot()
            owner = staff.resolve_owner(membership, first.id)
            assert isinstance(owner, staff.StaffOwner)
            self.assertEqual(owner.native_session, first_destination)
            self.assertIsInstance(staff.resolve_owner(membership, second.id), staff.OwnerFenced)
            self.assertEqual(membership.by_id(unit.id), unit)
            self.assertTrue(progress_history.has_peer_revision(target, revision.digest, (first_key, second_key)))
            fenced_first = stop_resume.ProfileSwitchJournal.read(journal, first)
            replace(fenced_first, step=stop_resume.ProfileSwitchStep.WORK_CONFIRMED).save(journal)
            claim = moves.read_member_move_claims(first.id).admitted
            assert isinstance(claim, moves.MemberMoveClaim)
            self.assertTrue(moves.finish_member_move(first.id, claim))
            _ = self.prove_switch_fixture(second.id, operation, proof.started_at, second_destination)
            state_backup_peer.restore_for_switch(member=second.id, destination=second_destination,
                                                 native_start=proof.encode(), account_home=home)
            owner = staff.resolve_owner(staff.authority_snapshot(), second.id)
            assert isinstance(owner, staff.StaffOwner)
            self.assertEqual(owner.native_session, second_destination)
        self.assertFalse(self.send_log.exists())

    def test_managed_export_and_import_allow_a_move_of_the_same_staff_row(self) -> None:
        self.use_private_recovery_config()
        _ = (self.root / "config/accounts.conf").write_text(
            "# whole: 1..300\nmove.stop_margin_seconds=3\n# range: 0..300\nmove.stuck_seconds=75\n")
        producer, showrunner, unit, reviewer = self.staff_for_recovery("claude", phase="3d")
        source, target = self.root / "source", self.root / "target"
        unit = replace(unit, run=staff.OpenRun(target), ownership=reviewer.ownership)
        _ = self.save_recovery_staff((producer, showrunner, unit, reviewer))
        instance, operation = str(uuid4()), str(uuid4())
        key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id, "review", instance, instance)
        prepared = pass_record.AssignmentDeliveryState.PREPARED
        self.recorder_fixture(source, unit, reviewer, key, True, prepared)
        self.recorder_fixture(target, unit, reviewer, key, False, prepared)
        proof = staff.NativeOwnerStart("codex", "natedev", datetime.now(UTC))
        destination, review_destination = staff.StaffId(str(uuid4())), staff.StaffId(str(uuid4()))
        home = self.root / "switch-account"
        real_stage = state_backup_peer.stage_revision
        real_import = progress_history.restore_assignment
        started = ClaudeUp(unit.current_session, "private-move-pane", "claude2")

        def begin_native_move(selected: list[str], account: str, **_options: object) -> list[ClaudeUp]:
            self.assertEqual(selected, [unit.id])
            self.assertEqual(account, started.account)
            self.assertEqual(staff.row_activity(unit.id), staff.RowMoving(account))
            return [started]

        def request_move() -> None:
            record = staff.authority_snapshot()
            row = record.by_id(unit.id)
            assert row is not None
            move_id = str(uuid4())
            self.assertEqual(accounts.move_profile_account(row, record, started.account, move_id, "claude1"), started)
            moves.remove_latest_request(row.current_session, move_id)

        def move_same_row() -> None:
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), unit.id), staff.OwnerFenced)
            self.assertIsInstance(staff.row_activity(unit.id), staff.RowAvailable)
            move_worker.submit(request_move).result(timeout=5)

        def read_context(row: staff.StaffRow) -> bytes:
            self.assertEqual(row.id, reviewer.id)
            move_same_row()
            return b"private catch-up context"

        def stage(state: Path, files: Mapping[str, bytes]) -> state_backup_peer.VerifiedRevision:
            move_same_row()
            return real_stage(state, files)

        def import_assignment(run: Path, assignment: pass_record.AssignmentRecoveryKey, saved: progress_history.SavedAssignment,
                              paths: Mapping[Path, Path], *, allow_in_place: bool = False) -> (
                progress_history.RestoredAssignment | progress_history.NoVerifiedRevision | progress_history.UncertainDispatch):
            move_same_row()
            return real_import(run, assignment, saved, paths, allow_in_place=allow_in_place)

        with (patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"),
              ThreadPoolExecutor(max_workers=1) as move_worker,
              patch.object(herdr, "shared_session", return_value="fixture"),
              patch.object(pane_record, "read_strict", return_value={}),
              patch.object(stop_resume, "_read_move_source", return_value=stop_resume.StoppedMoveSource()),
              patch.object(stop_resume, "_move_now", side_effect=begin_native_move) as native_move,
              patch.object(stop_resume, "_alert_pending_moves"),
              patch.object(stop_resume, "_await_row_operation", side_effect=AssertionError("the move waited for a row")),
              patch.object(state_backup_peer, "_foreground_account", return_value=str(home))):
            set_fixture_test_route(Path(self.env["HOME"]), claude="claude2")
            with (patch("scripts.production.worker_admission.catch_up_context", side_effect=read_context),
                  patch.object(state_backup_peer, "stage_revision", side_effect=stage)):
                self.export_switch_fixture(source, operation, (unit, reviewer))
            self.assertEqual(native_move.call_count, 2)
            revision = state_backup_peer.read_revision(self.peer_archive(1))
            shutil.rmtree(source)
            _ = self.prove_switch_fixture(unit.id, operation, proof.started_at, destination)
            _ = self.prove_switch_fixture(reviewer.id, operation, proof.started_at, review_destination)
            with patch.object(progress_history, "restore_assignment", side_effect=import_assignment):
                state_backup_peer.restore_for_switch(member=unit.id, destination=destination, native_start=proof.encode(),
                                                     account_home=home)
            self.assertEqual(native_move.call_count, 3)
            self.assertTrue(progress_history.has_peer_revision(target, revision.digest, (key,)))
            owner = staff.resolve_owner(staff.authority_snapshot(), unit.id)
            assert isinstance(owner, staff.StaffOwner), owner
            self.assertEqual((owner.native_session, owner.generation), (destination, 2))
        self.assertFalse(self.send_log.exists())

    def test_switch_preflight_refuses_invalid_runs_and_assignments_without_writes(self) -> None:
        self.use_private_recovery_config()
        producer, showrunner, unit, reviewer = self.staff_for_recovery("claude", phase="3g")
        run = self.root / "preflight-run"
        unit = replace(unit, run=staff.OpenRun(run))
        other_id = staff.StaffId(str(uuid4()))
        other = replace(unit, id=other_id, name=unit.name + "-other", current_session=other_id,
                        run=staff.OpenRun(self.root / "other-run"))
        record = self.save_recovery_staff((producer, showrunner, unit, reviewer, other))
        instance = str(uuid4())
        key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id, "review", instance, instance)
        self.recorder_fixture(run, unit, reviewer, key, True, pass_record.AssignmentDeliveryState.PREPARED)
        state_path = pass_record.state_path(run)
        original = state_path.read_bytes()

        with patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"):
            before = record.read_bytes()
            paths = set(self.root.rglob("*"))
            with self.assertRaisesRegex(state_backup.BackupRefused, "no unique source run"):
                state_backup_peer.preflight_for_switch(members=(unit.id, other.id))
            fields = state_backup_peer.read_object(original, "recorder state")
            _ = state_path.write_bytes(state_backup_peer.json_bytes({**fields, "owner_staff_id": other.id}))
            with self.assertRaisesRegex(state_backup.BackupRefused, "no selected test unit director"):
                state_backup_peer.preflight_for_switch(members=(reviewer.id,))
            _ = state_path.write_bytes(original)
            _ = (run / "phases/3/prompt").write_bytes(b"different prompt bytes")
            with self.assertRaisesRegex(state_backup.BackupRefused, "saved prompt digest differs"):
                state_backup_peer.preflight_for_switch(members=(reviewer.id,))
            self.assertEqual(set(self.root.rglob("*")), paths)
            self.assertEqual(record.read_bytes(), before)
            self.assertFalse(moves.member_move_claim_folder().exists())

    def test_same_host_switch_restores_locally_with_the_peer_down_and_copies_later(self) -> None:
        self.use_private_recovery_config()
        producer, showrunner, unit, reviewer = self.staff_for_recovery("claude", phase="3g")
        run = self.root / "unit-open-run"
        unit = replace(unit, run=staff.OpenRun(run), ownership=reviewer.ownership,
                       worktree=staff.PresentWorktree("NateDev.fixture", self.root))
        producer = replace(producer, ownership=reviewer.ownership)
        record = self.save_recovery_staff((producer, showrunner, unit, reviewer))
        instance, operation = str(uuid4()), str(uuid4())
        key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id, "review", instance, instance)
        self.recorder_fixture(run, unit, reviewer, key, True, pass_record.AssignmentDeliveryState.PREPARED)
        prompt = run / "phases/3/prompt"
        original = prompt.read_bytes()
        proof = staff.NativeOwnerStart("codex", "NateDev.fixture", datetime.now(UTC))
        dest, review_dest = staff.StaffId(str(uuid4())), staff.StaffId(str(uuid4()))
        home = self.root / "unit-destination-account"

        with (patch.dict(os.environ, {**self.env, "FIXTURE_PEER_DISCONNECTED": "1"}, clear=True),
              patch("socket.gethostname", return_value="natedev"),
              patch("scripts.production.worker_admission.catch_up_context", return_value=b"local fixture context"),
              patch.object(state_backup_peer, "_foreground_account", return_value=str(home))):
            members = (unit.id, reviewer.id)
            before = record.read_bytes()
            paths = set(self.root.rglob("*"))
            state_backup_peer.preflight_for_switch(members=members)
            self.assertEqual(set(self.root.rglob("*")), paths)
            self.assertEqual(record.read_bytes(), before)
            self.assertFalse(moves.member_move_claim_folder().exists())

            earlier = str(uuid4())
            self.stop_switch_fixture(earlier, proof.started_at, (producer,))
            state_backup_peer.export_for_switch(operation=earlier, members=(producer.id,))
            self.stop_switch_fixture(operation, proof.started_at, (unit, reviewer))
            state_backup_peer.export_for_switch(operation=operation, members=members)
            _ = self.prove_switch_fixture(unit.id, operation, proof.started_at, dest)
            _ = self.prove_switch_fixture(reviewer.id, operation, proof.started_at, review_dest)
            first = state_backup_peer.read_revision(self.staged_peer_archive(1))
            revision = state_backup_peer.read_revision(self.staged_peer_archive(2))
            self.assertEqual(revision.previous, first.digest)
            saved = state_backup_peer.decode_assignment(revision, "assignments/1", run)
            prompt.unlink()
            refused = progress_history.restore_assignment(run, key, saved, {run: run})
            self.assertEqual(refused, progress_history.NoVerifiedRevision("An assignment artifact has an invalid destination or digest"))
            self.assertFalse(prompt.exists())
            for _attempt in range(2):
                state_backup_peer.restore_for_switch(member=unit.id, destination=dest, native_start=proof.encode(),
                                                     account_home=home)
                self.assertEqual(prompt.read_bytes(), original)
                self.assertTrue(progress_history.has_peer_revision(run, revision.digest, (key,)))
                published = staff.authority_snapshot().by_id(unit.id)
                assert published is not None
                self.assertEqual(published.current_session, dest)
                self.assertEqual(published.run, staff.OpenRun(run))
                self.assertEqual(published.ownership, staff.RecordedOwnership(2, proof.family, proof.host))
            self.assertFalse(self.ssh_log.exists())
            self.assertFalse(self.peer_archive(1).exists())
            self.assertFalse(self.peer_archive(2).exists())
            with patch.dict(self.env, {"FIXTURE_PEER_DISCONNECTED": "1"}):
                self.assertEqual(self.command("peer-copy").returncode, 1)
        copied = self.command("peer-copy")
        self.assertEqual(copied.returncode, 0, copied.stderr)
        self.assertEqual((self.root / "peer-transfers.log").read_text().splitlines(),
                         [self.peer_archive(number).name for number in (1, 2)])
        self.assertEqual(state_backup_peer.read_revision(self.peer_archive(1)), first)
        self.assertEqual(state_backup_peer.read_revision(self.peer_archive(2)), revision)
        self.assertFalse(self.send_log.exists())

    def test_same_host_restore_refuses_a_bad_checksum_or_predecessor(self) -> None:
        producer, showrunner, _, reviewer = self.staff_for_recovery("claude", phase="3g")
        first = replace(producer, ownership=reviewer.ownership)
        second = replace(showrunner, ownership=reviewer.ownership,
                         doc=staff.LiveDoc("NateDev.fixture", self.root / "showrunner.md"))
        _ = self.save_recovery_staff((first, second))
        operation, destination = str(uuid4()), staff.StaffId(str(uuid4()))
        proof = staff.NativeOwnerStart("codex", "NateDev.fixture", datetime.now(UTC))
        home = self.root / ".codex1"
        alternative = self.root / "alternative-queue"
        alternative.mkdir()

        with (patch.dict(os.environ, {**self.env, "FIXTURE_PEER_DISCONNECTED": "1"}, clear=True),
              patch("socket.gethostname", return_value="natedev"),
              patch.object(staff, "worktree_host", side_effect=AssertionError("Read aliases for matching host names.")),
              patch.object(state_backup_peer, "_foreground_account", side_effect=AssertionError("published an owner"))):
            previous = str(uuid4())
            self.stop_switch_fixture(previous, proof.started_at, (first,))
            state_backup_peer.export_for_switch(operation=previous, members=(first.id,))
            state_backup_peer.preflight_for_switch(members=(second.id,))
            self.stop_switch_fixture(operation, proof.started_at, (second,))
            state_backup_peer.export_for_switch(operation=operation, members=(second.id,))
            _ = self.prove_switch_fixture(second.id, operation, proof.started_at, destination)

            archive = self.staged_peer_archive(2)
            content = archive.read_bytes()
            _ = archive.write_bytes(content + b"damaged bytes")
            with self.assertRaisesRegex(state_backup.BackupRefused, "local switch revision verification failed: .*SHA-256"):
                state_backup_peer.restore_for_switch(member=second.id, destination=destination,
                                                     native_start=proof.encode(), account_home=home)
            _ = archive.write_bytes(content)

            _ = state_backup_peer.stage_revision(alternative, {
                state_backup_peer.RECOVERY_SCOPE: state_backup_peer.json_bytes({"operation": previous}),
            })
            replacement, = state_backup_peer.queued_revisions(alternative)
            predecessor = self.staged_peer_archive(1)
            _ = shutil.copyfile(replacement, predecessor)
            _ = shutil.copyfile(checksum_path(replacement), checksum_path(predecessor))
            with self.assertRaisesRegex(state_backup.BackupRefused, "local switch revision verification failed: .*predecessor"):
                state_backup_peer.restore_for_switch(member=second.id, destination=destination,
                                                     native_start=proof.encode(), account_home=home)
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), second.id), staff.OwnerFenced)
        self.assertFalse(self.ssh_log.exists())

    def test_switch_restore_checks_claim_generation_before_publishing_a_proved_destination(self) -> None:
        self.use_private_recovery_config()
        producer, showrunner, unit, reviewer = self.staff_for_recovery("claude", phase="3b")
        instance, operation, destination = str(uuid4()), str(uuid4()), staff.StaffId(str(uuid4()))
        source, target = self.root / "switch-source", self.root / "switch-destination"
        unit = replace(unit, run=staff.OpenRun(target), ownership=reviewer.ownership)
        _ = self.save_recovery_staff((producer, showrunner, unit, reviewer))
        key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id, "review", instance, f"{instance}-2")
        self.recorder_fixture(source, unit, reviewer, key, True, pass_record.AssignmentDeliveryState.ACCEPTED)
        self.recorder_fixture(target, unit, reviewer, key, False, pass_record.AssignmentDeliveryState.PREPARED)
        home = self.root / "destination-account"
        now = datetime.now(UTC)
        proof = staff.NativeOwnerStart("codex", "natedev", now)
        request = moves.MemberMoveRequest(operation, "fixture revision", "codex1", moves.ProfileFamilyMove.SWITCH)

        context = b"accepted stage catch-up context\n"
        with (patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"),
              patch.object(state_backup_peer, "_foreground_account", return_value=str(home)) as observe):
            with patch.object(catch_up, "find_transcript", side_effect=AssertionError("unfenced export read a transcript")):
                earlier = self.command("peer-export", "--run", str(source), "--work-order", "phases/3/work-order.md",
                                       "--member", unit.id, "--member", reviewer.id)
            self.assertEqual(earlier.returncode, 0, earlier.stderr)
            local_archive, = state_backup_peer.queued_revisions(self.state / "test-role-peer")
            ssh_before = self.ssh_log.read_bytes()
            with patch.dict(self.env, {"FIXTURE_PEER_DISCONNECTED": "1"}):
                earlier_restore = self.command("peer-restore", str(local_archive), "--into", str(target),
                                               "--completion-id", key.completion_id)
            self.assertEqual(earlier_restore.returncode, 0, earlier_restore.stderr)
            self.assertEqual(self.ssh_log.read_bytes(), ssh_before)
            for row in (unit, reviewer):
                _ = moves.queue_member_move(row.id, request)
                self.assertIsInstance(moves.admit_member_move(row.id, request, request.revision), moves.MemberMoveClaim)
            with patch("scripts.production.worker_admission.catch_up_context", return_value=context):
                exported = self.command("peer-export", "--run", str(source), "--work-order", "phases/3/work-order.md",
                                        "--operation", operation, "--member", unit.id, "--member", reviewer.id)
            self.assertEqual(exported.returncode, 0, exported.stderr)
            current = staff.authority_snapshot().by_id(reviewer.id)
            director = staff.authority_snapshot().by_id(unit.id)
            assert current is not None and director is not None
            unit_destination = staff.StaffId(str(uuid4()))
            switch = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation)
            journal = stop_resume.ProfileSwitchJournal(current, now, stop_resume.ProfileSwitchStep.DESTINATION_PROVED,
                pane="review-pane", destination=destination, herdr_session="fixture", terminal_id="terminal-review-pane")
            journal.save(switch / moves.native_row_key(reviewer.id))
            stop_resume.ProfileSwitchJournal(director, now, stop_resume.ProfileSwitchStep.DESTINATION_PROVED,
                pane="director-pane", destination=unit_destination,
                herdr_session="fixture", terminal_id="terminal-director-pane").save(switch / moves.native_row_key(unit.id))
            shutil.rmtree(source)
            archive = self.peer_archive(2)
            revision = state_backup_peer.read_revision(archive)
            queue = self.state / "test-role-peer"
            _, staged = state_backup_peer.queued_revisions(queue)
            away = archive.with_suffix(".held")
            _ = archive.rename(away)
            refused = self.command("peer-restore", str(staged), "--into", str(target),
                                   "--completion-id", key.completion_id, "--operation", operation)
            self.assertEqual(refused.returncode, 1, refused.stderr)
            self.assertIn("the peer has not verified these revision bytes", refused.stderr)
            self.assertFalse(progress_history.has_peer_revision(target, revision.digest, (key,)))
            _ = away.rename(archive)
            scope = state_backup_peer.read_object(revision.files[state_backup_peer.RECOVERY_SCOPE], "recovery scope")
            _ = state_backup_peer.stage_revision(queue, {
                **revision.files,
                state_backup_peer.RECOVERY_SCOPE: state_backup_peer.json_bytes({**scope, "operation": str(uuid4())}),
            })
            copied = self.command("peer-copy")
            self.assertEqual(copied.returncode, 0, copied.stderr)
            _, _, third = state_backup_peer.queued_revisions(queue)

            read_claims = moves.read_member_move_claims

            def later_claim(member: staff.StaffId) -> moves.MemberMoveClaims:
                claims = read_claims(member)
                if member != reviewer.id or not isinstance(claims.admitted, moves.MemberMoveClaim):
                    return claims
                return replace(claims, generation=claims.generation + 1,
                               admitted=replace(claims.admitted, generation=claims.admitted.generation + 1))

            with patch.object(moves, "read_member_move_claims", side_effect=later_claim):
                with self.assertRaisesRegex(state_backup.BackupRefused, "earlier operation generation"):
                    state_backup_peer.restore_for_switch(member=reviewer.id, destination=destination, native_start=proof.encode(),
                                                         account_home=home)
            self.assertEqual(staff.authority_snapshot().by_id(reviewer.id), current)
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), reviewer.id), staff.OwnerFenced)
            self.assertFalse(progress_history.has_peer_revision(target, revision.digest, (key,)))

            recorded_context = target / "recorded-catch-up.md"
            fields = pass_record.read_state(target, resolve_staff=False)
            passed = pass_record.pass_slots(fields)[key.slot]
            recovery = pass_record.object_dict(passed.get("assignment_recovery")) or {}
            hashes = pass_record.object_dict(recovery.get("artifact_hashes")) or {}
            passed["assignment_recovery"] = {**recovery, "catch_up_file": str(recorded_context),
                "artifact_hashes": {**hashes, str(recorded_context): sha256(context).hexdigest()}}
            pass_record.write_state(target, fields)
            recorded_context.mkdir()
            with self.assertRaisesRegex(state_backup.BackupRefused, "catch-up artifact is missing or has different bytes"):
                state_backup_peer.restore_for_switch(member=reviewer.id, destination=destination, native_start=proof.encode(),
                                                     account_home=home)
            self.assertFalse(progress_history.has_peer_revision(target, revision.digest, (key,)))
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), reviewer.id), staff.OwnerFenced)
            recorded_context.rmdir()

            observe.side_effect = state_backup.BackupRefused("stopped fixture destination")
            with self.assertRaisesRegex(state_backup.BackupRefused, "stopped fixture destination"):
                state_backup_peer.restore_for_switch(member=reviewer.id, destination=destination,
                                                     native_start=proof.encode(), account_home=home)
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), reviewer.id), staff.OwnerFenced)
            self.assertTrue(progress_history.has_peer_revision(target, revision.digest, (key,)))

            destination_observed = False

            def observe_destination(pane: restart.ProfileSwitchPane, _destination: staff.StaffId,
                                    _family: staff.NativeFamily) -> str:
                nonlocal destination_observed
                if pane.pane == journal.pane:
                    destination_observed = True
                return str(home)

            def claims_after_observation(member: staff.StaffId) -> moves.MemberMoveClaims:
                return later_claim(member) if destination_observed else read_claims(member)

            observe.side_effect = observe_destination
            with patch.object(moves, "read_member_move_claims", side_effect=claims_after_observation):
                with self.assertRaisesRegex(state_backup.BackupRefused, "earlier operation generation"):
                    state_backup_peer.restore_for_switch(member=reviewer.id, destination=destination,
                                                         native_start=proof.encode(), account_home=home)
            self.assertTrue(destination_observed)
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), reviewer.id), staff.OwnerFenced)

            observe.side_effect = None
            for _attempt in range(2):
                state_backup_peer.restore_for_switch(member=reviewer.id, destination=destination,
                                                     native_start=proof.encode(), account_home=home)
            recovered = staff.authority_snapshot().by_id(reviewer.id)
            assert recovered is not None
            self.assertEqual(recovered.current_session, destination)
            self.assertEqual(recovered.ownership, staff.RecordedOwnership(2, proof.family, proof.host))
            self.assertEqual(recovered.home, staff.SessionHome(home))
            self.assertTrue(progress_history.has_peer_revision(target, revision.digest, (key,)))
            self.assertTrue(third.is_file())
            captured = progress_history.capture_assignment(target, key)
            assert isinstance(captured, progress_history.SavedAssignment), captured
            self.assertEqual(captured.catch_up, recorded_context)
            self.assertEqual(captured.artifacts[recorded_context].content, context)
            self.assertFalse((target / f"{key.completion_id}.catch-up.md").exists())
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), unit.id), staff.OwnerFenced)
            replace(journal, step=stop_resume.ProfileSwitchStep.WORK_CONFIRMED).save(switch / moves.native_row_key(reviewer.id))
            claim = moves.read_member_move_claims(reviewer.id).admitted
            assert isinstance(claim, moves.MemberMoveClaim)
            self.assertTrue(moves.finish_member_move(reviewer.id, claim))
            state_backup_peer.restore_for_switch(member=unit.id, destination=unit_destination,
                                                 native_start=proof.encode(), account_home=home)
            actual = staff.authority_snapshot().by_id(unit.id)
            assert actual is not None
            self.assertEqual(actual.current_session, unit_destination)
            self.assertEqual(actual.ownership, staff.RecordedOwnership(2, proof.family, proof.host))
        self.assertFalse(self.send_log.exists())

    def test_managed_restore_records_an_accepted_stage_before_the_current_stage(self) -> None:
        self.use_private_recovery_config()
        rows = self.staff_for_recovery("claude", phase="3b")
        _, _, unit, reviewer = rows
        _ = self.save_recovery_staff(rows)
        instance = str(uuid4())
        stage_one = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id, "review", instance, instance)
        stage_two = replace(stage_one, completion_id=f"{instance}-2")
        source, target = self.root / "earlier-stage", self.root / "later-stage"
        accepted = pass_record.AssignmentDeliveryState.ACCEPTED
        self.recorder_fixture(source, unit, reviewer, stage_one, True, accepted)
        self.recorder_fixture(target, unit, reviewer, stage_two, True, accepted)
        digest = sha256(b"verified earlier revision").hexdigest()

        with patch.dict(os.environ, self.env, clear=True):
            saved = progress_history.capture_assignment(source, stage_one)
            assert isinstance(saved, progress_history.SavedAssignment)
            restored = progress_history.restore_assignment(target, stage_one, replace(saved, peer_revision=digest),
                                                          {source: target})
            assert isinstance(restored, progress_history.RestoredAssignment), restored
            self.assertEqual(restored.delivery_state, accepted)
            self.assertEqual(pass_record.dispatch_delivery(restored.record).completion_id, stage_two.completion_id)
            self.assertTrue(progress_history.has_peer_revision(target, digest, (stage_one,)))

    def test_accepted_stage_one_catch_up_replay_preserves_stage_two_reservation(self) -> None:
        self.use_private_recovery_config()
        rows = self.staff_for_recovery("claude", phase="3b")
        _, _, unit, reviewer = rows
        _ = self.save_recovery_staff(rows)
        instance = str(uuid4())
        stage_one = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id, "review", instance, instance)
        stage_two = replace(stage_one, completion_id=f"{instance}-2")
        source, target = self.root / "accepted-stage-one", self.root / "prepared-stage-two"
        self.recorder_fixture(source, unit, reviewer, stage_one, True, pass_record.AssignmentDeliveryState.ACCEPTED)
        self.recorder_fixture(target, unit, reviewer, stage_two, True, pass_record.AssignmentDeliveryState.PREPARED)
        catch_up_file = source / "catch-up.md"
        _ = catch_up_file.write_bytes(b"saved stage-one context")
        context = progress_history.SavedAssignmentArtifact.read(catch_up_file)
        digest = sha256(b"verified stage-one revision").hexdigest()

        with patch.dict(os.environ, self.env, clear=True):
            saved = progress_history.capture_assignment(source, stage_one)
            assert isinstance(saved, progress_history.SavedAssignment), saved
            replay = replace(saved, artifacts={**saved.artifacts, catch_up_file: context},
                             catch_up=catch_up_file, peer_revision=digest)
            restored = progress_history.restore_assignment(target, stage_one, replay, {source: target})
            assert isinstance(restored, progress_history.RestoredAssignment), restored
            stage_two_prompt = target / "phases/3/next prompt"
            self.assertEqual(pass_record.assignment_delivery_prompt(pass_record.dispatch_delivery(restored.record).line),
                             str(stage_two_prompt))
            self.assertEqual((target / catch_up_file.name).read_bytes(), context.content)
            proof = staff.NativeOwnerStart("claude", "natedev", datetime.now(UTC))
            reservation = progress_history.begin_assignment_input(target, reviewer, instance, stage_two.completion_id, proof)
            self.assertIsInstance(reservation, staff.DeliveryReservation)
            self.assertEqual(pass_record.assignment_delivery_state(
                pass_record.pass_slots(pass_record.read_state(target, resolve_staff=False))[stage_two.slot],
                stage_two.completion_id), pass_record.AssignmentDeliveryState.STARTED)
        self.assertFalse(self.send_log.exists())

    def test_managed_replay_records_stage_one_after_the_published_worker_advances(self) -> None:
        self.use_private_recovery_config()
        producer, showrunner, unit, reviewer = self.staff_for_recovery("claude", phase="3b")
        unit = replace(unit, ownership=reviewer.ownership)
        _ = self.save_recovery_staff((producer, showrunner, unit, reviewer))
        instance, operation = str(uuid4()), str(uuid4())
        key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id, "review", instance, instance)
        source, target = self.root / "stage-one-source", self.root / "stage-one-restore"
        prepared = pass_record.AssignmentDeliveryState.PREPARED
        self.recorder_fixture(source, unit, reviewer, key, True, prepared)
        self.recorder_fixture(target, unit, reviewer, key, False, prepared)
        request = moves.MemberMoveRequest(operation, "fixture revision", "codex1", moves.ProfileFamilyMove.SWITCH)
        home = self.root / "destination-account"
        archive = self.peer_archive(1)
        restore = ("peer-restore", str(archive), "--into", str(target), "--completion-id", instance, "--operation", operation)

        with (patch.dict(os.environ, self.env, clear=True), patch("socket.gethostname", return_value="natedev"),
              patch("scripts.production.worker_admission.catch_up_context", return_value=b""),
              patch.object(state_backup_peer, "_foreground_account", return_value=str(home))):
            for row in (unit, reviewer):
                _ = moves.queue_member_move(row.id, request)
                self.assertIsInstance(moves.admit_member_move(row.id, request, request.revision), moves.MemberMoveClaim)
            exported = self.command("peer-export", "--run", str(source), "--work-order", "phases/3/work-order.md",
                                    "--operation", operation, "--member", unit.id, "--member", reviewer.id)
            self.assertEqual(exported.returncode, 0, exported.stderr)
            switch = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation)
            membership = staff.authority_snapshot()
            for member in (unit, reviewer):
                fenced = membership.by_id(member.id)
                assert fenced is not None
                stop_resume.ProfileSwitchJournal(fenced, datetime.now(UTC), stop_resume.ProfileSwitchStep.DESTINATION_PROVED,
                    pane=member.id, destination=staff.StaffId(str(uuid4())),
                    herdr_session="fixture", terminal_id=f"terminal-{member.id}").save(switch / moves.native_row_key(member.id))
            imported = self.command(*restore)
            self.assertEqual(imported.returncode, 0, imported.stderr)
            self.assertIn("prepared", imported.stdout)
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), reviewer.id), staff.StaffOwner)
            progress_history.confirm_assignment_submission(target, instance, instance)
            first = progress_history.restored_assignment(target, instance, instance)
            assert isinstance(first, progress_history.RestoredAssignment), first
            delivery = pass_record.dispatch_delivery(first.record)
            final_diff, ready = target / "phases/3/final.diff", Path(delivery.early_ready)
            _ = final_diff.write_bytes(b"stage two diff")
            _ = ready.write_bytes(b"ready")
            stage_two = f"{instance}-2"
            line = f"Stage 2: the final diff is at {json.dumps(str(final_diff))}. " + delivery.line.replace(
                f"DONE {instance}", f"DONE {stage_two}")
            progress_history.prepare_assignment_delivery(target, reviewer.id, instance,
                replace(delivery, completion_id=stage_two, line=line))
            before = pass_record.pass_slots(pass_record.read_state(target, resolve_staff=False))[key.slot]
            replay = self.command(*restore)
            self.assertEqual(replay.returncode, 0, replay.stderr)
            self.assertIn("accepted", replay.stdout)
            after = pass_record.pass_slots(pass_record.read_state(target, resolve_staff=False))[key.slot]
            digest = state_backup_peer.read_revision(archive).digest
            self.assertEqual(after, {**before, "accepted_peer_revisions": {instance: digest}})
            self.assertEqual(pass_record.dispatch_delivery(after).completion_id, stage_two)
            self.assertEqual(pass_record.assignment_delivery_state(after, stage_two), prepared)
        self.assertFalse(self.send_log.exists())

    def prepare_private_launcher(self) -> None:
        _ = shutil.copyfile(ROOT / "config/direct.conf", self.root / "config/direct.conf")
        startup = self.root / "launcher-startup"
        startup.mkdir()
        launcher_path = ROOT / "scripts/direct/assign.py"
        _ = (startup / "sitecustomize.py").write_text(f"""\
import sys

def enter(frame, event, argument):
    if event == "call" and frame.f_code.co_filename == {str(launcher_path)!r} and frame.f_code.co_name == "main":
        sys.setprofile(None)
        from {submit_recovery_fixture.__module__} import submit_recovery_fixture
        frame.f_globals["call"] = submit_recovery_fixture

if sys.argv[0] == {str(launcher_path)!r}:
    sys.setprofile(enter)
""", encoding="utf-8")
        self.env["PYTHONPATH"] = os.pathsep.join((str(startup), str(ROOT)))
        self.env["CLAUDE_PYTHON"] = sys.executable
        self.env["FIXTURE_HERDR"] = str(self.root / "bin/herdr")
        director = self.root / "bin/codex"
        director.symlink_to(sys.executable)
        self.env["FIXTURE_NATIVE_SENDS"] = str(self.root / "native-sends.log")
        self.write_program(self.root / "bin/herdr", r"""\
import json
import os
import sys

assert sys.argv[1:6] == ["--session", "fixture", "agent", "prompt", "fixture-pane"]
with open(os.environ["FIXTURE_NATIVE_SENDS"], "a", encoding="utf-8") as sends:
    sends.write(sys.argv[6])
if path := os.environ.get("FIXTURE_CODEX_TRANSCRIPT"):
    with open(path, "a", encoding="utf-8") as transcript:
        entry = {"type": "event_msg", "payload": {"type": "user_message", "message": sys.argv[6]}}
        transcript.write(json.dumps(entry) + "\n")
""")

    def resume_fixture(self, run: Path, key: pass_record.AssignmentRecoveryKey,
                       director: staff.StaffRow) -> subprocess.CompletedProcess[str]:
        return subprocess.run([
            str(self.root / "bin/codex"), "-c",
            "import subprocess, sys; raise SystemExit(subprocess.call(sys.argv[1:]))",
            "bash", str(ROOT / "scripts/direct/assign.sh"), "--role", "review", "--session-dir", str(run),
            "--resume-pass", key.instance_id, "--dispatch-id", key.completion_id,
        ], cwd=self.root, env={**self.env, "CODEX_THREAD_ID": director.current_session},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=20)

    def test_peer_restore_retains_newer_evidence_and_uses_recorder_proof_after_receipt_expiry(self) -> None:
        self.use_private_recovery_config()
        self.prepare_private_launcher()
        state = pass_record.AssignmentDeliveryState
        phase = staff.DeliveryPhase
        now = datetime.now(UTC)
        prepared = staff.PendingDelivery("prepared", 1, phase.PREPARED)
        rejected = staff.PendingDelivery("rejected", 1, phase.STARTED, "rejected", now, started_at=now)
        started = staff.PendingDelivery("started", 1, phase.STARTED, started_at=now)
        accepted = staff.DeliveryReceiptEvidence(now)
        expired = staff.DeliveryReceiptEvidence(now - timedelta(days=30))
        newer = staff.PendingDelivery("successor", 2, phase.STARTED, started_at=now)
        missing = staff.DeliveryEvidenceUnavailable.MISSING
        cases: tuple[tuple[str, staff.DeliveryEvidence, staff.DeliveryEvidence, int, pass_record.AssignmentDeliveryState], ...] = (
            ("prepared", prepared, missing, 0, state.PREPARED),
            ("rejected", rejected, missing, 0, state.REJECTED),
            ("started", started, missing, 2, state.STARTED),
            ("newer", prepared, newer, 2, state.STARTED),
            ("accepted", accepted, missing, 0, state.ACCEPTED),
            ("expired", expired, missing, 0, state.ACCEPTED),
        )
        for number, (name, saved, current, status, expected) in enumerate(cases, 1):
            with self.subTest(evidence=name):
                rows = self.staff_for_recovery("claude")
                _, _, unit, reviewer = rows
                instance = str(uuid4())
                completion = f"{instance}-2"
                key = pass_record.AssignmentRecoveryKey(str(uuid4()), str(uuid4()), reviewer.id, "review", instance, completion)
                source, target = self.root / f"{name}-source", self.root / f"{name}-target"
                record = self.save_recovery_staff((*rows[:-1], self.reviewer_with_evidence(reviewer, completion, saved)))
                proof = state.ACCEPTED if name == "expired" else state.PREPARED
                self.recorder_fixture(source, unit, reviewer, key, True, proof)
                self.recorder_fixture(target, unit, reviewer, key, False, proof)
                exported = self.export_fixture(source, rows)
                self.assertEqual(exported.returncode, 0, exported.stderr)
                if name == "newer":
                    reviewer = replace(reviewer, ownership=staff.RecordedOwnership(2, "claude", "natedev"))
                _ = self.save_recovery_staff((*rows[:-1], self.reviewer_with_evidence(reviewer, completion, current)))
                for _attempt in range(2):
                    result = self.fork_peer("peer-restore", str(self.peer_archive(number)), "--into", str(target),
                                            "--completion-id", completion)
                    self.assertEqual(result.returncode, status, result.stderr)
                    restored = pass_record.read_state(target, resolve_staff=False)
                    passed = pass_record.pass_slots(restored)["review"]
                    self.assertEqual(pass_record.assignment_delivery_state(passed, completion), expected)
                    if status == 2:
                        self.assertIn("uncertain dispatch", result.stderr)
                    else:
                        self.assertIn(expected.value, result.stdout)
                    with patch.dict(os.environ, self.env, clear=True):
                        evidence = staff.assignment_delivery_evidence(reviewer.id, completion)
                    self.assertEqual(evidence, current if name in ("expired", "newer") else saved)
                sends = self.root / "native-sends.log"
                sends.unlink(missing_ok=True)
                for _attempt in range(2):
                    launched = self.resume_fixture(target, key, unit)
                    self.assertEqual(launched.returncode == 0, status == 0, launched.stderr + launched.stdout)
                sent = sends.read_text() if sends.exists() else ""
                self.assertEqual(sent.count(f"DONE {completion}"), int(name in ("prepared", "rejected")))
                live_parent, live_unit = self.live_director(replace(unit, id=staff.StaffId(str(uuid4())),
                                                                     current_session=staff.StaffId(str(uuid4()))))
                live = replace(reviewer, kind="worker", name=f"live-{reviewer.id[:8]}-review",
                               parent=staff.ReportsTo(live_unit.id))
                _ = self.save_recovery_staff((*rows[:-1], live_parent, live_unit, live))
                before = record.read_bytes()
                previous = pass_record.state_path(target).read_bytes()
                refused = self.fork_peer("peer-restore", str(self.peer_archive(number)), "--into", str(target),
                                         "--completion-id", completion)
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertIn("no continuing test role", refused.stderr)
                self.assertEqual(record.read_bytes(), before)
                self.assertEqual(pass_record.state_path(target).read_bytes(), previous)

    def reviewer_with_evidence(self, reviewer: staff.StaffRow, completion: str,
                               evidence: staff.DeliveryEvidence) -> staff.StaffRow:
        if isinstance(evidence, staff.DeliveryReceiptEvidence):
            return replace(reviewer, delivery_receipts={completion: evidence.accepted_at})
        if isinstance(evidence, staff.PendingDelivery):
            return replace(reviewer, pending_deliveries={completion: evidence})
        return reviewer

    def test_changed_archive_member_refuses_restore_even_with_new_archive_checksum(self) -> None:
        self.use_private_recovery_config()
        queue = self.root / "queue"
        queue.mkdir()
        revision = state_backup_peer.stage_revision(queue, {"artifact": b"approved"})
        archive, = state_backup_peer.queued_revisions(queue)
        with tarfile.open(archive, "r:gz") as original:
            manifest = original.extractfile(state_backup_peer.PEER_MANIFEST)
            assert manifest is not None
            with manifest:
                manifest_bytes = manifest.read()
        with tarfile.open(archive, "w:gz") as changed:
            state_backup_peer.add_peer_file(changed, state_backup_peer.PEER_MANIFEST, manifest_bytes)
            state_backup_peer.add_peer_file(changed, "artifact", b"changed")
        self.write_checksum(archive)
        self.assertNotEqual(state_backup.archive_checksum(archive), revision.digest)
        restored = self.command("peer-restore", str(archive), "--into", str(self.root / "restore"), "--completion-id", "missing")
        self.assertEqual(restored.returncode, 1, restored.stderr)
        self.assertIn("the peer revision files do not match the manifest", restored.stderr)
        self.assertFalse((self.root / "restore").exists())


if __name__ == "__main__":
    _ = unittest.main()
