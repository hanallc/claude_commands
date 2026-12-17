"""Check staged copies and remote mirror ownership with real locks."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack, chdir, contextmanager, redirect_stderr, redirect_stdout, suppress
from dataclasses import replace
import ctypes
import errno
import fcntl
import io
import json
import os
import select
import shlex
import shutil
from pathlib import Path
import signal
import struct
import subprocess
import sys
import tempfile
from threading import Event
from typing import cast, final, override
import unittest
from unittest import mock

from scripts.copies import remote_copy_records
from scripts.buildlog.store import host_name
from scripts.copies import copies
from scripts.lib.build_copies_test_support import private_copy_config
from scripts.copies.copies_test_support import activate_fixture_receive, copies_environment, fake_remote_removal, mirror_arguments, publish_mirror
from scripts.copies.remote_test_support import local_remote_transport, own_cgroup_process_scan, warm_claim_servers
from scripts.lib import build_folder_lock, build_folders, conf, file_lock, process_start
from scripts.lib.atomic_file import write_text_atomic
from scripts.mac_test import floor_claims
from scripts.lint import tmp_sweep
from scripts.production.cli_fixture import ImmutableGitSeed
from scripts.production import staff
from scripts.production.staff_test_support import isolated_staff_file, fixture_member, fixture_worker
from scripts.lib.process_group import open_descendant_pidfd
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE_SECONDS, write_config_fixture
from scripts.lib.python_startup.sitecustomize import startup_environment


def expected_remote_lease_columns(state: str, session: str, holder_pid: str) -> tuple[str, str, str]:
    """Keep Linux lease assertions and report unavailable when the real lock table is absent."""
    if not Path(file_lock.PROC_LOCKS).exists():
        return "unavailable", "-", "-"
    return state, session, holder_pid


@final
class RemoteCopiesTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root = Path()
        self.source = Path()
        self.mirror = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, copies_environment(self.root)))
        private = private_copy_config(self.root)
        self.enterContext(mock.patch.dict(os.environ, private.environment))
        self.enterContext(own_cgroup_process_scan())
        self.source = ImmutableGitSeed.create(self.root, "main", "Copy Tests", "copy@example.invalid",
                                             {"Cargo.toml": "[workspace]\n", "source.txt": "committed\n", "stable.txt": "stable\n"}).checkout
        self.mirror = self.root / "mirrors/repository"
        _ = activate_fixture_receive(self.root)

    def remote(self, owner: str = "alpha", path: str = "mirror/repository") -> remote_copy_records.RemoteMirror:
        return remote_copy_records.RemoteMirror(owner, copies.SelectedRepository(self.source.name), "host", path, "holder-session")

    def list_rows(self) -> list[dict[str, str]]:
        output = io.StringIO()
        with redirect_stdout(output):
            copies.list_trees()
        lines = output.getvalue().splitlines()
        self.assertGreater(len(lines), 1, output.getvalue())
        columns = lines[0].split("\t")
        self.assertEqual(columns, ["number", "owner", "repository", "host", "path", "session",
                                   "commit", "state", "holder_pid", "target"])
        return [dict(zip(columns, line.split("\t"), strict=True)) for line in lines[1:]]

    def list_members(self) -> tuple[staff.StaffRow, staff.StaffRow]:
        self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        parent = fixture_member("showrunner", name="list-production")
        owner = fixture_member("unit", name="mirror-owner", parent=parent.id)
        holder = fixture_worker("live-holder", owner.id)
        return owner, holder

    def write_fixed_folder_record(self, folder: remote_copy_records.RemoteMirror) -> Path:
        record = remote_copy_records.remote_record_path(folder)
        record.parent.mkdir(parents=True, exist_ok=True)
        fields = {"kind": "remote-fixed-folder", "owner": folder.owner, "repo": folder.repository.name,
                  "host": folder.host, "path": folder.path, "session": folder.session}
        write_text_atomic(record, json.dumps(fields) + "\n")
        return record

    def test_owner_removal_leaves_the_fixed_folder_and_its_record(self) -> None:
        folder = self.remote(path=str(self.root / "fixed-build"))
        output = Path(folder.path) / "target" / "compiled"
        output.parent.mkdir(parents=True)
        _ = output.write_text("Cargo output\n")
        record = self.write_fixed_folder_record(folder)
        before = record.read_bytes()
        mirror = self.remote()
        copies.record_remote_holder(mirror)

        def remove_mirror(selected: remote_copy_records.RemoteMirror) -> None:
            copies.unregister_remote(selected.host, selected.path)

        with mock.patch.object(copies, "remove_remote_mirror", side_effect=remove_mirror) as remove:
            copies.remove_trees(folder.owner)
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(output.read_text(), "Cargo output\n")
        remove.assert_called_once_with(mirror)

    def assert_floor_claim_refusal(self, reply: dict[str, object], expected: str, *, remote: bool = False) -> None:
        mirror = replace(self.remote(path=str(self.mirror)), session="removal-request")
        self.mirror.mkdir(parents=True)
        copies.mark_mirror(self.mirror, mirror.owner, mirror.repository.name, mirror.session)
        empty: dict[str, object] = {"repositories": [], "mirrors": []}
        replies = (empty, reply) if remote else (reply, empty)
        with (mock.patch.object(floor_claims, "claim_reader_reply", side_effect=replies),
              self.assertRaises(copies.CopyError) as error):
            _ = copies.mirror_remove(mirror_arguments(mirror, "mirror-remove"))
        self.assertEqual(str(error.exception), f"{self.mirror}: busy; {expected}")
        self.assertTrue((self.mirror / floor_claims.MIRROR_RECORD).is_file())

    def test_mirror_removal_names_the_repository_claim_holder(self) -> None:
        name = self.source.name
        self.assert_floor_claim_refusal({
            "repositories": [name],
            "holders": {name: {"session": "claim-holder", "what": "mac-linux test-affected"}},
            "mirrors": [],
        }, "held by session claim-holder (mac-linux test-affected)", remote=True)

    def test_mirror_removal_cleans_holder_fields_from_old_replies(self) -> None:
        name = self.source.name
        limit = floor_claims.DIAGNOSTIC_FIELD_CHARS
        session = ("claim holder " + "s" * limit)[:limit]
        what = ("gate tests " + "w" * limit)[:limit]
        self.assert_floor_claim_refusal({
            "repositories": [name],
            "holders": {name: {"session": "claim\nholder\x00 " + "s" * limit,
                               "what": "gate\ttests\x1b " + "w" * limit}},
            "mirrors": [],
        }, f"held by session {session} ({what})")

    def test_mirror_removal_names_the_matching_mirror_session(self) -> None:
        self.assert_floor_claim_refusal({
            "repositories": [],
            "mirrors": [{"host": "host", "path": str(self.mirror.parent), "session": "other\nmirror\x1b"}],
        }, "held by session other mirror")

    def test_a_live_mirror_lease_requires_a_matching_registration_to_name_the_holder(self) -> None:
        owner, holder = self.list_members()
        mirror = replace(self.remote(str(owner.id), str(self.mirror.parent)), session=holder.current_session)
        self.mirror.mkdir(parents=True)
        with copies.remote_lease(mirror):
            copies.record_remote_holder(mirror)
            key = file_lock.device_key(remote_copy_records.remote_lease_path(mirror))
            identity = floor_claims.MirrorIdentity(mirror.host, mirror.path)
            record = remote_copy_records.remote_record_path(mirror)
            fields = cast(dict[str, object], json.loads(record.read_text()))
            start = fields["holder_start"]
            assert isinstance(start, str)
            unknown = floor_claims.UnknownClaimHolder()
            rows = [
                (fields, os.getpid(), process_start.Started(start), floor_claims.HeldMirror(identity, mirror.session)),
                (fields, os.getpid() + 1, process_start.Started(start), unknown),
                (fields, os.getpid(), process_start.Started(start + "1"), unknown),
                (fields, os.getpid(), process_start.Unreadable("fixture"), unknown),
            ]
            if sys.platform != "darwin":
                rows.extend((
                    ({**fields, "holder_boot_id": "previous-boot"}, os.getpid(), process_start.Started(start), unknown),
                    ({key: value for key, value in fields.items() if key != "holder_boot_id"},
                     os.getpid(), process_start.Started(start), unknown),
                ))
            for saved, pid, live_start, expected in rows:
                with (self.subTest(pid=pid, live_start=live_start, boot=saved.get("holder_boot_id")),
                      mock.patch.object(file_lock, "held_flock_pids", return_value={key: pid}),
                      mock.patch.object(process_start, "process_start", return_value=live_start)):
                    _ = record.write_text(json.dumps(saved))
                    claims = floor_claims.ClaimSnapshot(frozenset(), remote_copy_records.held_remote_mirrors())
                    self.assertEqual(claims.matching_claim(str(self.mirror), self.root), expected)
                    self.assertTrue(claims.holds(str(self.mirror), self.root))

    def test_mirror_removal_with_an_old_claim_reply_has_no_holder_session(self) -> None:
        self.assert_floor_claim_refusal({"repositories": [self.source.name], "mirrors": []},
                                        "held by a live claim")

    def test_mirror_remove_refuses_an_idle_fixed_folder(self) -> None:
        with build_folders.fixed_repository_build_folder("hana", machine="mac", unit="alpha") as folder:
            output = build_folders.fixed_cargo_folder(folder) / "compiled"
            output.parent.mkdir(exist_ok=True)
            _ = output.write_text("Cargo output\n")
            mirror = replace(self.remote(path=str(folder)), repository=copies.SelectedRepository("hana"))
            copies.mark_mirror(folder, mirror.owner, mirror.repository.name, mirror.session)
        record = folder / floor_claims.MIRROR_RECORD
        before = record.read_bytes()
        for root in (build_folders.build_root(), self.root / "new-build"):
            with (self.subTest(build_root=root),
                  mock.patch.object(build_folders, "build_root", return_value=root),
                  mock.patch.object(floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(frozenset())),
                  mock.patch.object(copies, "_remove_mirror_tree",
                                    side_effect=AssertionError("The fixed build folder reached removal")),
                  self.assertRaisesRegex(copies.CopyError, "fixed build folder")):
                _ = copies.mirror_remove(mirror_arguments(mirror, "mirror-remove"))
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(output.read_text(), "Cargo output\n")
        self.assertFalse(floor_claims.removal_authority_path(folder).exists())

    def test_mirror_remove_refuses_a_tree_with_fixed_build_folders(self) -> None:
        builds = build_folders.build_root()
        layouts = ((builds, "hana"), (builds / "archived" / "old-build", "other"))
        for index, (root, repository) in enumerate(layouts):
            with mock.patch.object(build_folders, "build_root", return_value=root):
                with build_folders.fixed_repository_build_folder(repository, machine="mac", unit="alpha") as folder:
                    output = build_folders.fixed_cargo_folder(folder) / "compiled"
                    output.parent.mkdir(exist_ok=True)
                    _ = output.write_text("Cargo output\n")
            tree = builds / ("hana" if root == builds else "archived")
            mirror = self.remote(path=str(tree))
            copies.mark_mirror(tree, mirror.owner, mirror.repository.name, mirror.session)
            record = tree / floor_claims.MIRROR_RECORD
            before = record.read_bytes()
            authority = floor_claims.removal_authority_path(tree)
            remove = mirror_arguments(mirror, "mirror-remove")
            receive = mirror_arguments(mirror, "mirror-receive")
            with (self.subTest(folder=folder),
                  mock.patch.object(floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(frozenset())),
                  mock.patch.object(build_folders.CheckedRemovalTree, "remove",
                                    side_effect=AssertionError("The fixed build folder reached removal"))):
                with self.assertRaisesRegex(copies.CopyError, "fixed build folder"):
                    _ = copies.mirror_remove(remove)
                self.assertFalse(authority.exists())
                self.assertFalse(build_folders.remove_build_folder(tree, wait=False))
                with self.assertRaisesRegex(copies.CopyError, "fixed build folder"):
                    _ = copies.mirror_run(receive)
                self.assertEqual(record.read_bytes(), before)
                self.assertEqual(output.read_text(), "Cargo output\n")

                stage = tree.with_name(f".removing-123-{index:016x}")
                _ = tree.rename(stage)
                info = stage.stat()
                with stage.with_suffix(".lock").open("wb") as lock:
                    build_folder_lock.mark_lock(lock.fileno())
                write_text_atomic(build_folders.lease_path(stage), json.dumps({
                    "device": info.st_dev, "inode": info.st_ino,
                }))
                pending = floor_claims.read_mirror_record(stage / floor_claims.MIRROR_RECORD)
                pending.update(build_folders.StagedRemoval(stage.name, info.st_dev, info.st_ino).fields())
                write_text_atomic(authority, json.dumps(pending))
                with self.assertRaisesRegex(copies.CopyError, "staged mirror could not be removed"):
                    _ = copies.mirror_remove(remove)
                self.assertEqual((stage / output.relative_to(tree)).read_text(), "Cargo output\n")
                self.assertTrue(authority.is_file())

    def test_receive_requires_a_publication_name(self) -> None:
        tree = self.root / "unmanaged/repository"
        _ = write_config_fixture(conf.path("build_folders"), f"roots.system={self.root}\n")
        args = mirror_arguments(self.remote(path=str(tree)), "mirror-receive")
        with self.assertRaisesRegex(copies.CopyError, "no publication name"):
            _ = copies.mirror_run(args)
        self.assertFalse(tree.parent.exists())

    def test_receive_refuses_unfenced_mover_version(self) -> None:
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\n")
        record = activate_fixture_receive(self.root)
        active = record.read_bytes()
        record.unlink()
        args = mirror_arguments(self.remote(path=str(self.mirror)), "mirror-receive")
        for evidence in (b"", b"active legacy-mac drained old\n", b"inactive " + active):
            if evidence:
                _ = record.write_bytes(evidence)
            with self.subTest(evidence=evidence), self.assertRaisesRegex(copies.CopyError, "unverified mover"):
                _ = copies.mirror_run(args)
            self.assertFalse(self.mirror.parent.exists())

    def test_missing_fixed_parent_requires_a_receipt(self) -> None:
        root = build_folders.build_root()
        root.mkdir(parents=True, exist_ok=True)
        tree = root / "hana/mac"
        args = mirror_arguments(self.remote(path=str(tree)), "mirror-receive")
        with (mock.patch.object(build_folders, "mac_build_host", return_value=True),
              self.assertRaisesRegex(copies.CopyError, "confirmed holder receipt")):
            _ = copies.mirror_run(args)
        self.assertFalse(tree.parent.exists())

    def test_receive_refuses_alias_under_configured_mac_root(self) -> None:
        mirror_root = self.mirror.parent
        mirror_root.mkdir()
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\n")
        outside = self.root / "outside"
        outside.mkdir()
        (mirror_root / "alias").symlink_to(outside, target_is_directory=True)
        tree = mirror_root / "alias/repository"
        before = sorted(mirror_root.iterdir())
        with self.assertRaises(OSError):
            _ = copies.mirror_run(mirror_arguments(self.remote(path=str(tree)), "mirror-receive"))
        self.assertEqual(sorted(mirror_root.iterdir()), before)
        self.assertEqual(list(outside.iterdir()), [])

    def test_invalid_receiver_keeps_original_and_saved_stage(self) -> None:
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\n")
        tree = self.mirror
        tree.mkdir(parents=True)
        staged = tree.with_name(".removing-123-0123456789abcdef")
        staged.mkdir()
        original = tree / "source"
        saved = staged / "source"
        _ = original.write_text("current")
        _ = saved.write_text("saved")
        info = staged.stat()
        authority = floor_claims.removal_authority_path(tree)
        record = json.dumps(build_folders.StagedRemoval(staged.name, info.st_dev, info.st_ino).fields())
        _ = authority.write_text(record)
        lease = floor_claims.mirror_lock_path(tree)
        lease.touch()
        lease_before = lease.stat()
        arguments = mirror_arguments(self.remote(path=str(tree)), "mirror-receive")

        receiver = self.root / "rsync"
        _ = receiver.write_text("#!/bin/sh\nexit 0\n")
        receiver.chmod(0o700)
        for command, error in (
            ([str(self.root / "missing-receiver")], FileNotFoundError),
            ([str(receiver), "--server", "-rlp", ".", str(staged)], copies.CopyError),
        ):
            with (self.subTest(command=command),
                  mock.patch.object(build_folders, "mac_mirror_hold") as lock,
                  self.assertRaises(error)):
                arguments.command = command
                _ = copies.mirror_run(arguments)
            lock.assert_not_called()
            self.assertEqual(original.read_text(), "current")
            self.assertEqual(saved.read_text(), "saved")
            self.assertEqual(authority.read_text(), record)
            self.assertTrue(os.path.samestat(lease_before, lease.stat()))

    def test_failed_transfer_keeps_the_recovery_authority(self) -> None:
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\n")
        tree = self.mirror
        mirror = self.remote(path=str(tree))
        self.assertEqual(publish_mirror(mirror), 0)
        authority = floor_claims.removal_authority_path(tree)
        _ = authority.write_text(json.dumps({"owner": "previous-owner", "session": "old-session"}))
        before = authority.read_bytes()
        args = mirror_arguments(mirror, "mirror-receive")
        args.command = [sys.executable, "-c", "raise SystemExit(23)"]
        self.assertEqual(copies.mirror_run(args), 23)
        self.assertEqual(authority.read_bytes(), before)

    def test_fixed_receive_refuses_mismatched_holder_receipt(self) -> None:
        home = Path.home()
        from scripts.mac_test import claim_state, offload

        identity = claim_state.ClaimIdentity("claim", "episode", "attempt")
        receipt = home / offload.fixed_folder_record(identity, "mac", "run").path
        receipt.parent.mkdir(parents=True)
        with (build_folders.fixed_repository_build_folder("hana", machine="mac", unit="alpha") as held,
              build_folders.fixed_repository_build_folder("devtools", machine="mac", unit="alpha") as other):
            _ = (held / "source").write_text("held checkout")
            _ = (other / "source").write_text("other checkout")
            _ = receipt.write_text(str(held) + "\n")
            authority = floor_claims.removal_authority_path(other)
            _ = authority.write_text("{}\n")
            args = mirror_arguments(self.remote(path=str(other)), "mirror-receive")
            with receipt.with_suffix(".lock").open("a+") as fence:
                fcntl.flock(fence, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with (mock.patch.dict(os.environ, {
                          floor_claims.FIXED_RECEIVE_RECEIPT: str(receipt),
                          floor_claims.MIRROR_LEASE_FDS: str(fence.fileno()),
                      }), self.assertRaisesRegex(copies.CopyError, "receipt names a different checkout")):
                    _ = copies.mirror_run(args)
            self.assertEqual((held / "source").read_text(), "held checkout")
            self.assertEqual((other / "source").read_text(), "other checkout")
            self.assertEqual(authority.read_text(), "{}\n")

    def test_inherited_group_hold_is_reused(self) -> None:
        self.mirror.mkdir(parents=True)
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\n")
        with build_folders.mac_mirror_hold(self.mirror, build_folders.MacMirrorHold.SHARED) as group:
            assert isinstance(group, int)
            retained = os.dup(group)
        with os.fdopen(retained) as inherited:
            with mock.patch.dict(os.environ, {floor_claims.MIRROR_LEASE_FDS: str(retained)}):
                with build_folders.mac_mirror_hold(self.mirror, build_folders.MacMirrorHold.SHARED) as borrowed:
                    self.assertEqual(borrowed, retained)
                fcntl.flock(inherited, fcntl.LOCK_UN)
                with build_folders.mac_mirror_hold(self.mirror, build_folders.MacMirrorHold.SHARED) as borrowed:
                    self.assertNotEqual(borrowed, retained)

    def test_contended_recovery_retries_in_group_order(self) -> None:
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\n")
        mirror = self.remote(path=str(self.mirror))
        self.assertEqual(publish_mirror(mirror), 0)
        authority = floor_claims.removal_authority_path(self.mirror)
        pending = json.dumps({"owner": "previous-owner", "session": "old-session"})
        _ = authority.write_text(pending)
        args = mirror_arguments(mirror, "mirror-receive")
        args.command = [sys.executable, "-c", "from pathlib import Path; Path('received').touch()"]

        def handoff() -> int:
            with build_folders.mac_mirror_hold(self.mirror, build_folders.MacMirrorHold.SHARED) as group:
                assert isinstance(group, int)
                return os.dup(group)

        with (build_folders.mac_mirror_hold(self.mirror, build_folders.MacMirrorHold.SHARED),
              mock.patch.dict(os.environ, {floor_claims.MIRROR_LEASE_FDS: str(handoff())}),
              self.assertRaises(BlockingIOError)):
            _ = copies.mirror_run(args)
        self.assertEqual(authority.read_text(), pending)
        self.assertFalse((self.mirror / "received").exists())
        with mock.patch.dict(os.environ, {floor_claims.MIRROR_LEASE_FDS: str(handoff())}):
            self.assertEqual(copies.mirror_run(args), 0)
        self.assertTrue((self.mirror / "received").is_file())
        self.assertFalse(authority.exists())

    def test_mirror_receive_refreshes_a_fixed_folder_with_pending_removal(self) -> None:
        with build_folders.fixed_repository_build_folder("hana", machine="mac", unit="alpha") as folder:
            cargo = build_folders.fixed_cargo_folder(folder)
            cargo.mkdir(exist_ok=True)
            output = cargo / "compiled"
            _ = output.write_text("Cargo output\n")
            keep = build_folders.copy_keep_file(folder)
            _ = keep.write_text("The transfer holds this checkout.\n")
            mirror = replace(self.remote(path=str(folder)), repository=copies.SelectedRepository("hana"))
            copies.mark_mirror(folder, mirror.owner, mirror.repository.name, mirror.session)
            record = folder / floor_claims.MIRROR_RECORD
            authority = floor_claims.removal_authority_path(folder)
            _ = authority.write_bytes(record.read_bytes())
            received = folder / "received"
            args = mirror_arguments(replace(mirror, session="new-session"), "mirror-receive")
            args.command = [sys.executable, "-c", "import sys; from pathlib import Path; Path(sys.argv[1]).touch()",
                            str(received)]
            with (mock.patch.object(floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(frozenset())),
                  mock.patch.object(build_folders.CheckedRemovalTree, "remove",
                                    side_effect=AssertionError("The fixed build folder reached removal"))):
                self.assertEqual(copies.mirror_run(args), 0)
            self.assertTrue(received.is_file())
            self.assertFalse(authority.exists())
            self.assertEqual(json.loads(record.read_bytes())["session"], "new-session")
            self.assertEqual(output.read_text(), "Cargo output\n")
            self.assertEqual(keep.read_text(), "The transfer holds this checkout.\n")

    def test_mirror_receive_accepts_an_ordinary_lease_named_file(self) -> None:
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\n")
        mirror = self.remote(path=str(self.mirror))
        self.mirror.mkdir(parents=True)
        payload = self.mirror / "fixtures/ordinary.lease.json"
        payload.parent.mkdir()
        _ = payload.write_text("[]\n")
        received = self.mirror / "received"
        args = mirror_arguments(mirror, "mirror-receive")
        args.command = [sys.executable, "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
                        str(received)]
        with mock.patch.object(floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(frozenset())):
            self.assertEqual(copies.mirror_run(args), 0)
        self.assertTrue(received.is_file())
        self.assertEqual(payload.read_text(), "[]\n")

    def test_row_34_fixed_refresh_keeps_the_mirror_and_recovery_files(self) -> None:
        from scripts.mac_test import claim_state, eligibility, offload

        with build_folders.fixed_repository_build_folder("hana", machine="mac", unit="alpha") as folder:
            mirror = self.remote(path=str(folder))
            copies.mark_mirror(folder, mirror.owner, mirror.repository.name, mirror.session)
            keep = build_folders.copy_keep_file(folder)
            _ = keep.write_text("saved run\n")
            _ = (folder / "source.txt").write_text("receiver edit\n")
            _ = (folder / "receiver-only.txt").write_text("stale\n")
            files = (folder / keep.name, folder / ".mac-smoke-launch-123", folder / ".git",
                     folder / "target", folder / "ignored.txt")
            for path in files:
                _ = path.write_text(f"{path.name}\n")
        _ = (self.source / "source.txt").write_text("local source edit\n")
        _ = (self.source / ".gitignore").write_text("/ignored.txt\n")
        _ = (self.source / "ignored.txt").write_text("ignored source\n")
        request = offload.OffloadRequest(self.source, "package", "call", offload.NO_RESULT_FILE, (),
                                         owner=mirror.owner, holder_session=mirror.session, target="mac")
        repository = eligibility.KnownRepository(mirror.repository.name)
        config = eligibility.OffloadConfig(
            True, eligibility.SshConnectionSettings(mirror.host, 1, 1, UNREACHABLE_WAIT_FIXTURE_SECONDS),
            1, 1, 1, "1", {})
        controller = offload.ProcessController()
        identity = claim_state.ClaimIdentity("claim", "episode", "attempt")
        controller.claim_identity = identity
        fence = self.root / offload.start_fence_relative(identity, request.target)
        write_text_atomic(fence.with_suffix(".lock"), "")
        write_text_atomic(self.root / offload.fixed_folder_record(identity, request.target, "run").path,
                          str(folder) + "\n")

        with local_remote_transport(self.root):
            held = offload.offload_fixed_folder.set(offload.HeldOffloadFolder(folder))
            try:
                self.assertTrue(offload.copy_tree(controller, config, request, repository),
                                controller.copy_failure_detail)
            finally:
                offload.offload_fixed_folder.reset(held)

        for path in files:
            self.assertEqual(path.read_text(), f"{path.name}\n")
        self.assertEqual(keep.read_text(), "saved run\n")
        record = floor_claims.read_mirror_record(folder / floor_claims.MIRROR_RECORD)
        self.assertEqual((record["owner"], record["repo"], record["session"]),
                         (mirror.owner, mirror.repository.name, mirror.session))
        self.assertIn("last_use", record)
        self.assertEqual((folder / "source.txt").read_text(), "local source edit\n")
        self.assertFalse((folder / "receiver-only.txt").exists())

    def test_row_37_fetch_cleanup_refuses_a_former_fixed_folder(self) -> None:
        root = build_folders.build_root()
        with build_folders.fixed_repository_build_folder("hana", machine="mac", unit="alpha") as folder:
            _ = (folder / "compiled").write_text("Cargo output")
        fetch = self.mirror / "artifacts"
        self.mirror.mkdir(parents=True)
        _ = root.rename(fetch)
        saved = fetch / folder.relative_to(root) / "compiled"
        with copies.local_mirror_lease(self.mirror, "fetch"), chdir(self.mirror):
            descriptors = ",".join(map(str, copies.COMMAND_LOCKS.get()))
            with (mock.patch.dict(os.environ, {floor_claims.MIRROR_LEASE_FDS: descriptors}),
                  self.assertRaisesRegex(copies.CopyError, "guarded fetch cleanup refused")):
                copies.clear_mirror_fetch_folder(fetch.name)
        self.assertEqual(saved.read_text(), "Cargo output")

    def test_mirror_receive_refuses_a_staged_fixed_checkout(self) -> None:
        with build_folders.fixed_repository_build_folder("hana", machine="mac", unit="alpha") as folder:
            output = folder / "compiled"
            _ = output.write_text("Cargo output\n")
        mirror = self.remote(path=str(folder.parent))
        copies.mark_mirror(folder.parent, mirror.owner, mirror.repository.name, mirror.session)
        stage = folder.with_name(".removing-123-0123456789abcdef")
        _ = folder.rename(stage)
        info = stage.stat()
        write_text_atomic(build_folders.lease_path(stage), json.dumps({"device": info.st_dev, "inode": info.st_ino}))
        lease = build_folders.lease_path(folder)
        before = lease.read_bytes()
        with (mock.patch.object(floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(frozenset())),
              mock.patch.object(build_folders.CheckedRemovalTree, "remove",
                                side_effect=AssertionError("The fixed checkout reached deletion"))):
            with self.assertRaisesRegex(copies.CopyError, "fixed build folder"):
                _ = copies.mirror_run(mirror_arguments(mirror, "mirror-receive"))
            self.assertFalse(build_folders.remove_build_folder(folder.parent, wait=False))
        self.assertEqual((stage / output.name).read_text(), "Cargo output\n")
        self.assertEqual(lease.read_bytes(), before)

    def test_mirror_remove_refuses_a_former_fixed_checkout_with_an_empty_lease(self) -> None:
        with build_folders.fixed_repository_build_folder("hana", machine="mac", unit="alpha") as folder:
            mirror = self.remote(path=str(folder))
            copies.mark_mirror(folder, mirror.owner, mirror.repository.name, mirror.session)
        for lease in (b"", b"\xff"):
            _ = build_folders.lease_path(folder).write_bytes(lease)
            with (self.subTest(lease=lease),
                  build_folders.use_build_root(self.root / "new-build"),
                  mock.patch.object(floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(frozenset())),
                  mock.patch.object(build_folders.CheckedRemovalTree, "remove",
                                    side_effect=AssertionError("The fixed checkout reached deletion")),
                  self.assertRaisesRegex(copies.CopyError, "invalid build folder lease")):
                _ = copies.mirror_remove(mirror_arguments(mirror, "mirror-remove"))
            self.assertTrue(folder.is_dir())

    def test_mac_fetch_setup_refuses_a_symlink_in_the_path(self) -> None:
        from scripts.mac_test import eligibility, nextest_log, offload
        from scripts.build_targets import target_config

        with build_folders.fixed_repository_build_folder("hana", machine="mac", unit="alpha") as folder:
            with build_folders.fixed_repository_build_folder("other", machine="mac", unit="alpha") as other:
                protected = other / "output"
                protected.mkdir()
                (folder / "linked").symlink_to(other, target_is_directory=True)
                (folder / "linked-output").symlink_to(protected, target_is_directory=True)
        home = Path(os.environ["HOME"])
        launcher = home / ".claude/scripts/lib/py"
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.symlink_to(sys.executable)
        stub = self.root / "bin"
        stub.mkdir()
        unchecked = self.root / "unchecked-rm"
        rm = stub / "rm"
        _ = rm.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {shlex.quote(str(unchecked))}\n")
        rm.chmod(0o755)
        checkout = Path(copies.__file__).resolve().parents[2]
        self.enterContext(mock.patch.dict(os.environ, {"PATH": f"{stub}:{os.environ['PATH']}",
                                                     "PYTHONPATH": str(checkout)}))
        config = eligibility.OffloadConfig(
            True, eligibility.SshConnectionSettings("host", 1, 1, UNREACHABLE_WAIT_FIXTURE_SECONDS),
            1, 1, 1, "1", {"abandoned_session_minutes": "60"})
        _ = self.enterContext(mock.patch.object(eligibility, "configured_ssh_target",
                              return_value=target_config.SshTarget("mac", "macos", self.root / "settings")))
        _ = self.enterContext(mock.patch.object(offload, "remote_mirror", return_value=str(folder)))
        _ = self.enterContext(mock.patch.object(offload, "removal_script", return_value="true"))
        _ = self.enterContext(mock.patch.object(nextest_log, "capture_function",
                                               return_value="run_nextest_logged() { echo mac_exit=0; }"))
        _ = self.enterContext(mock.patch.object(floor_claims, "read_claims",
                                               return_value=floor_claims.ClaimSnapshot(frozenset())))
        request = offload.OffloadRequest(self.source, "package", "call", offload.NO_RESULT_FILE, (),
                                         owner="alpha", holder_session="holder-session")
        mirror = self.remote(path=str(folder))
        diagnostic = self.root / "fetch-result"
        for fetch in ("linked/output", "linked-output"):
            with self.subTest(fetch=fetch):
                command = offload.remote_test_command(config, replace(request, fetch=offload.FetchFolder(fetch)),
                                                      eligibility.KnownRepository("hana"))
                args = mirror_arguments(mirror, "mirror-use")
                args.command = ["sh", "-c", "{ " + command + "; } >" + shlex.quote(str(diagnostic)) + " 2>&1"]
                _ = copies.mirror_run(args)
                self.assertIn("symbolic link", diagnostic.read_text())
                self.assertNotIn("mac_exit=0", diagnostic.read_text())
                self.assertFalse(unchecked.exists())
                self.assertTrue(protected.is_dir())
        output = folder / "local/output"
        output.mkdir(parents=True)
        _ = (output / "stale").write_text("stale output\n")
        command = offload.remote_test_command(config, replace(request, fetch=offload.FetchFolder("local/output")),
                                              eligibility.KnownRepository("hana"))
        unleased = subprocess.run(["sh", "-c", command], capture_output=True, check=False, text=True)
        self.assertIn("fetch cleanup requires the mirror lease", unleased.stderr)
        self.assertTrue(output.is_dir())
        args = mirror_arguments(mirror, "mirror-use")
        args.command = ["sh", "-c", "{ " + command + "; } >" + shlex.quote(str(diagnostic)) + " 2>&1"]
        self.assertEqual(copies.mirror_run(args), 0)
        self.assertIn("mac_exit=0", diagnostic.read_text())
        self.assertFalse(output.exists())

    def test_deferred_removal_reports_missing_ssh_and_keeps_the_request(self) -> None:
        mirror = self.remote()
        copies.record_remote_holder(mirror)
        copies.defer_remote_removal(mirror)
        record = remote_copy_records.remote_record_path(mirror)
        before = record.read_bytes()
        diagnostic = io.StringIO()
        with (mock.patch.object(subprocess, "run",
                                side_effect=FileNotFoundError(errno.ENOENT, "No such file or directory", "ssh")) as run,
              redirect_stderr(diagnostic)):
            copies.remove_deferred_mirrors(mirror.host)
        run.assert_called_once()
        self.assertEqual(record.read_bytes(), before)
        self.assertRegex(diagnostic.getvalue(), r"anomaly: deferred mirror removal: .*'ssh'")

    def test_list_shows_other_rows_when_a_fixed_folder_record_disappears(self) -> None:
        vanished = self.write_fixed_folder_record(self.remote(path=str(self.root / "fixed-build")))
        mirror = self.remote()
        copies.record_remote_holder(mirror)
        read_text = Path.read_text

        def remove_before_read(path: Path, **options: str | None) -> str:
            if path == vanished:
                path.unlink()
            return read_text(path, **options)

        with mock.patch.object(Path, "read_text", remove_before_read):
            row, = self.list_rows()
        self.assertFalse(vanished.exists())
        self.assertEqual((row["owner"], row["host"], row["path"]), (mirror.owner, mirror.host, mirror.path))

    def test_remote_mirror_record_rejects_non_string_task(self) -> None:
        row = {"kind": "remote-mirror", "owner": "alpha", "repo": "repository",
               "host": "host", "path": "mirror/repository", "session": "holder-session", "task": 1}
        with self.assertRaisesRegex(ValueError, "invalid remote mirror task"):
            _ = remote_copy_records.decode_remote_mirror(json.dumps(row))

    def test_list_reports_remote_only_held_idle_and_missing_lease_records(self) -> None:
        owner, holder = self.list_members()
        for lease in ("held", "idle", "missing"):
            with self.subTest(lease=lease), ExitStack() as contexts:
                mirror = remote_copy_records.RemoteMirror(str(owner.id), copies.SelectedRepository(self.source.name),
                                             "remote-host", "mirror/" + lease, holder.current_session)
                if lease == "held":
                    _ = contexts.enter_context(copies.remote_lease(mirror))
                else:
                    with copies.remote_lease(mirror):
                        pass
                    if lease == "missing":
                        remote_copy_records.remote_lease_path(mirror).unlink()
                copies.register_remote(mirror)
                row = next(row for row in self.list_rows() if row["path"] == mirror.path)
                self.assertEqual((row["owner"], row["repository"], row["host"]),
                                 ("mirror-owner", self.source.name, "remote-host"))
                self.assertEqual((row["state"], row["session"], row["holder_pid"]),
                                 expected_remote_lease_columns(
                                     "held", "live-holder", str(os.getpid())) if lease == "held"
                                 else expected_remote_lease_columns("idle", "-", "-"))
                self.assertEqual((row["commit"], row["target"]), ("-", "-"))
                self.assertNotIn(holder.current_session, "\t".join(row.values()))
        checkout = self.root / "scratch/local/checkout"
        checkout.mkdir(parents=True)
        local = remote_copy_records.RemoteMirror(str(owner.id), copies.SelectedRepository(self.source.name),
                                    "localhost", str(checkout), holder.current_session)
        copies.register_remote(local)
        row = next(row for row in self.list_rows() if row["path"] == str(checkout))
        self.assertEqual(row["host"], host_name())
        self.assertEqual(remote_copy_records.read_remote_mirror(remote_copy_records.remote_record_path(local)).host, "localhost")
        shutil.rmtree(checkout.parent)
        with copies.local_mirror_lease(checkout, "missing", create=False):
            self.assertFalse(checkout.parent.exists())
        with copies.mirror_sweep_leases(self.root / "mirrors"):
            self.assertFalse(checkout.parent.exists())
        self.assertFalse(remote_copy_records.remote_record_path(local).exists())
        self.assertFalse(any(row["path"] == str(checkout) for row in self.list_rows()))

    def test_list_requires_matching_pid_before_naming_the_recorded_holder(self) -> None:
        owner, holder = self.list_members()
        for evidence, session in (("different-pid", "not recorded"), ("missing-pid", "not recorded"),
                                  ("missing-start", "not recorded"), ("missing-holder", "unavailable")):
            with self.subTest(evidence=evidence):
                stored_session = "pid-2147483000" if evidence == "missing-holder" else holder.current_session
                mirror = remote_copy_records.RemoteMirror(str(owner.id), copies.SelectedRepository(self.source.name),
                                             "remote-host", "mirror/" + evidence, stored_session)
                with copies.remote_lease(mirror):
                    copies.register_remote(mirror)
                    record_path = remote_copy_records.remote_record_path(mirror)
                    record = cast(dict[str, object], json.loads(record_path.read_text()))
                    if evidence == "different-pid":
                        record["holder_pid"] = os.getpid() + 1
                    elif evidence == "missing-pid":
                        del record["holder_pid"]
                    elif evidence == "missing-start":
                        del record["holder_start"]
                    _ = record_path.write_text(json.dumps(record))
                    row = next(row for row in self.list_rows() if row["path"] == mirror.path)
                    self.assertEqual((row["state"], row["session"], row["holder_pid"]),
                                     expected_remote_lease_columns("held", session, str(os.getpid())))
                    self.assertNotIn(stored_session, "\t".join(row.values()))

    def test_list_keeps_owner_and_holder_names_separate(self) -> None:
        owner, holder = self.list_members()
        missing_owner = "00000000-0000-4000-8000-000000000001"
        for identity, expected_owner, expected_holder in (
            (str(owner.id), "renamed-owner", "live-holder"),
            ("toolchain-trial", "toolchain-trial", "live-holder"),
            (missing_owner, "unavailable", "live-holder"),
            ("staff-read-error", "unavailable", "unavailable"),
        ):
            with self.subTest(owner=identity), ExitStack() as contexts:
                mirror = remote_copy_records.RemoteMirror(str(owner.id) if identity == "staff-read-error" else identity,
                    copies.SelectedRepository(self.source.name), "remote-host", "mirror/" + identity,
                    holder.current_session)
                _ = contexts.enter_context(copies.remote_lease(mirror))
                if identity == missing_owner:
                    copies.register_remote(replace(mirror, owner=owner.id))
                    path = remote_copy_records.remote_record_path(mirror)
                    record = cast(dict[str, object], json.loads(path.read_text()))
                    record["owner"] = missing_owner
                    write_text_atomic(path, json.dumps(record))
                else:
                    copies.register_remote(mirror)
                if identity == str(owner.id):
                    _ = staff.rename(owner.id, "renamed-owner")
                if identity == "staff-read-error":
                    _ = cast(object, contexts.enter_context(mock.patch.dict(os.environ, {"STAFF_FILE": str(self.root)})))
                before = remote_copy_records.remote_record_path(mirror).read_bytes()
                row = next(row for row in self.list_rows() if row["path"] == mirror.path)
                self.assertEqual(row["owner"], expected_owner)
                self.assertEqual((row["state"], row["session"], row["holder_pid"]),
                                 expected_remote_lease_columns("held", expected_holder, str(os.getpid())))
                if identity != "toolchain-trial":
                    self.assertNotIn(mirror.owner, row["owner"])
                self.assertEqual(remote_copy_records.remote_record_path(mirror).read_bytes(), before)

    def test_list_reports_unavailable_lease_evidence_without_naming_a_former_holder(self) -> None:
        owner, holder = self.list_members()
        read_locks = file_lock.held_flock_keys
        for evidence in ("unreadable-table", "macos-no-proc", "unreadable-lease"):
            with self.subTest(evidence=evidence), ExitStack() as contexts:
                mirrors = [remote_copy_records.RemoteMirror(str(owner.id), copies.SelectedRepository(self.source.name),
                           "remote-host", f"mirror/{evidence}-{index}", holder.current_session) for index in range(2)]
                for mirror in mirrors:
                    copies.register_remote(mirror)
                    if evidence == "unreadable-lease":
                        lease = remote_copy_records.remote_lease_path(mirror)
                        lease.symlink_to(lease.name)
                if evidence != "unreadable-lease":
                    lock_table = self.root if evidence == "unreadable-table" else self.root / "absent-proc-locks"
                    def fixture_locks() -> dict[str, int]:
                        return read_locks(str(lock_table))
                    _ = contexts.enter_context(mock.patch.object(file_lock, "held_flock_keys", side_effect=fixture_locks))
                    if evidence == "macos-no-proc":
                        _ = contexts.enter_context(mock.patch.object(sys, "platform", "darwin"))
                rows = self.list_rows()
                for mirror in mirrors:
                    row = next(row for row in rows if row["path"] == mirror.path)
                    self.assertEqual((row["owner"], row["state"], row["session"], row["holder_pid"]),
                                     ("mirror-owner", "unavailable", "-", "-"))

    def test_list_names_the_holder_registered_by_the_real_offload_process(self) -> None:
        from scripts.mac_test.offload_test_support import OffloadCommandFixture

        holder = self.list_members()[1]
        staff_file = os.environ["STAFF_FILE"]
        fixture = OffloadCommandFixture()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.environment["STAFF_FILE"] = staff_file
        fixture.fixture["hold_run"] = True
        fixture.sync_fixture()
        process = fixture.start_command(extra={"CLAUDE_CODE_SESSION_ID": holder.current_session,
                                               "CODEX_THREAD_ID": "", "UNIT_RUN_DIR": "",
                                               "UNIT_SESSION_DIR": "", "PLAN_DELEGATE_BOARD_DIR": "",
                                               "PLAN_DELEGATE_SESSION_DIR": ""})
        try:
            fixture.wait_for_path(fixture.stub_directory / "run-started")
            with mock.patch.dict(os.environ, fixture.environment):
                folder, = remote_copy_records.remote_registrations()
                self.assertIsInstance(folder, remote_copy_records.RemoteFixedFolder)
                self.assertEqual(copies.owned_remote_mirrors("verify"), [])
                fixed_path = (fixture.stub_directory / "fixed-checkout").read_text().strip()
                self.assertEqual(folder.path, fixed_path)
                record = cast(dict[str, object], json.loads(remote_copy_records.remote_record_path(folder).read_text()))
                self.assertEqual(record["kind"], "remote-fixed-folder")
                self.assertEqual(record["holder_pid"], process.pid)
                row, = self.list_rows()
                self.assertEqual(row["owner"], "verify")
                self.assertEqual(row["path"], fixed_path)
                self.assertEqual((row["state"], row["session"], row["holder_pid"]),
                                 expected_remote_lease_columns("held", "live-holder", str(process.pid)))
            _ = (fixture.stub_directory / "finish-run").write_text("continue\n")
            output, _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, 0, output)
        finally:
            if process.poll() is None:
                process.kill()
                _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)

    def test_a_remote_mirror_keeps_its_staff_owner_after_a_rename(self) -> None:
        self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        parent = fixture_member("showrunner", name="builds")
        unit = fixture_member("unit", name="alpha", parent=parent.id)
        mirror = self.remote(str(unit.id))
        with fake_remote_removal((mirror,)) as remove:
            _ = staff.rename(unit.id, "renamed")
            self.assertEqual(copies.owned_remote_mirrors(str(unit.id)), [mirror])
            copies.remove_trees(str(unit.id))
        remove.assert_called_once_with(mirror)
        self.assertEqual(copies.owned_remote_mirrors(str(unit.id)), [])

    def test_staged_source_keeps_only_index_content_without_source_changes(self) -> None:
        original = self.source / "source.txt"
        _ = original.write_text("staged\n")
        _ = copies.git(self.source, "add", "source.txt")
        _ = original.write_text("unstaged\n")
        _ = (self.source / "untracked.txt").write_text("untracked\n")
        index = self.source / ".git/index"
        before = index.read_bytes(), index.stat().st_mtime_ns, original.stat().st_mtime_ns
        with copies.standing("alpha", self.source, copies.StagedSource(copies.staged_tree(self.source))) as tree:
            self.assertEqual((tree / "source.txt").read_text(), "staged\n")
            self.assertFalse((tree / "untracked.txt").exists())
            stable = tree / "stable.txt"
            os.utime(stable, ns=(1_000_000_000, 1_000_000_000))
            target_root = (tree / "target").resolve()
            target = target_root / "retained"
            _ = target.write_text("artifact")
        with copies.standing("alpha", self.source, copies.StagedSource(copies.staged_tree(self.source))) as reused:
            self.assertEqual(reused, tree)
            self.assertTrue(tree.exists())
            self.assertEqual((reused / "target").resolve(), target_root)
            self.assertEqual((reused / "stable.txt").stat().st_mtime_ns, 1_000_000_000)
            self.assertEqual(target.read_text(), "artifact")
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns, original.stat().st_mtime_ns), before)

    def test_remote_rsync_keeps_lease_and_owner_metadata(self) -> None:
        mirror = self.remote()
        command = copies.remote_rsync(self.source, mirror, self.root / "excludes", [])
        receiver = next(part for part in command if part.startswith("--rsync-path="))
        self.assertIn("copies.py mirror-receive", receiver)
        self.assertIn("--owner alpha", receiver)
        self.assertIn("--repository " + self.source.name, receiver)
        self.assertIn("--session holder-session", receiver)
        self.assertIn("--delete", command)
        self.assertIn("--compress", command)
        self.assertIn("-rlpc", command)
        exclude = self.root / "excludes"
        _ = exclude.write_text("/target/\n")
        output = self.root / "receiver"
        previous_mtime = 0
        for body, unchanged in (("before", False), ("edited", False), ("edited", True)):
            with self.subTest(body=body, unchanged=unchanged):
                source = self.source / "same-size.txt"
                _ = source.write_text(body)
                os.utime(source, (1_000_000_000, 1_000_000_000))
                answer = subprocess.run([*command[:-1], f"{output}/"],
                    capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
                self.assertEqual((output / "same-size.txt").read_text(), body)
                destination_mtime = (output / "same-size.txt").stat().st_mtime_ns
                self.assertGreater(destination_mtime, source.stat().st_mtime_ns)
                if unchanged:
                    self.assertEqual(destination_mtime, previous_mtime)
                previous_mtime = destination_mtime

    def test_owner_removal_keeps_another_owner_and_repository(self) -> None:
        mine, other, elsewhere = self.remote(), self.remote("beta", "mirror/beta"), self.remote("alpha", "mirror/else")
        elsewhere = remote_copy_records.RemoteMirror("alpha", copies.SelectedRepository("another"), "host", elsewhere.path, "another-session")
        with fake_remote_removal((mine, other, elsewhere)) as remove:
            copies.remove_trees("alpha", copies.SelectedRepository(self.source.name))
        remove.assert_called_once_with(mine)
        self.assertEqual(copies.owned_remote_mirrors("alpha"), [elsewhere])
        self.assertEqual(copies.owned_remote_mirrors("beta"), [other])

    def test_owner_removal_defers_only_connection_failures(self) -> None:
        cases: tuple[tuple[str, int, str, str], ...] = (
            ("connect", 255, "", "ssh: connect to host host port 22: Connection timed out"),
            ("dns", 255, "", "ssh: Could not resolve hostname host: Name or service not known"),
            ("timeout", 255, "", ""),
            ("refused", 2, "", "mirror is busy"),
            ("authentication", 255, "", "host: Permission denied (publickey)."),
            ("remote-refused", 0, "rc=2\n", "mirror is busy"),
            ("missing-status", 0, "", "remote status is missing"),
        )
        for cause, status, remote_output, detail in cases:
            with self.subTest(cause=cause), mock.patch.dict(os.environ, {**copies_environment(self.root / cause),
                    **private_copy_config(self.root / cause).environment}):
                mirrors = [self.remote(path=f"mirror/{cause}-{index}") for index in range(2)]
                for mirror in mirrors:
                    copies.register_remote(mirror)
                output = io.StringIO()
                answer = subprocess.CompletedProcess(["ssh"], status, remote_output, detail)
                failure = subprocess.TimeoutExpired("ssh", 10) if cause == "timeout" else None
                with mock.patch.object(subprocess, "run", return_value=answer, side_effect=failure) as run, \
                        redirect_stdout(output):
                    for attempt in range(2):
                        if cause in ("refused", "authentication", "remote-refused", "missing-status"):
                            with self.assertRaises(copies.RemoteMirrorKept) as refused:
                                copies.remove_trees("alpha")
                            self.assertIn(detail, str(refused.exception))
                        else:
                            copies.remove_trees("alpha")
                            self.assertEqual(run.call_count, attempt + 1)
                for mirror in mirrors:
                    fields = cast(dict[str, object], json.loads(remote_copy_records.remote_record_path(mirror).read_text()))
                    if cause in ("refused", "authentication", "remote-refused", "missing-status"):
                        self.assertNotIn("removal", fields)
                    else:
                        self.assertEqual(fields["removal"], "deferred")
                        self.assertIn(f"{mirror.host}:{mirror.path}", output.getvalue())
                        self.assertIn("next use of the host", output.getvalue())
                    copies.unregister_remote(mirror.host, mirror.path)

    def test_registration_retries_deferred_removal_without_removing_a_reused_mirror(self) -> None:
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def remove_over_ssh(command: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            request, separator, _ = command[-1].partition("; copies_status=")
            if command[0] != "ssh" or not separator:
                return run(command, **options)
            assignment, _, _, *arguments = shlex.split(request)
            key, value = assignment.split("=", 1)
            self.assertEqual(arguments[0], "mirror-remove")
            claims = floor_claims.ClaimSnapshot(frozenset())
            processes = copies.MirrorProcessScan(tmp_sweep.ProcessUsesKnown([]), frozenset())
            with (mock.patch.dict(os.environ, {key: value}),
                  mock.patch.object(floor_claims, "read_claims", return_value=claims),
                  mock.patch.object(copies, "scan_mirror_processes", return_value=processes),
                  redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr):
                status = copies.main(arguments)
            return subprocess.CompletedProcess(command, status, stdout.getvalue() + f"\nrc={status}\n", stderr.getvalue())

        for action in ("remove", "reuse", "refused", "remote-refused", "missing-status"):
            root = self.root / action
            root.mkdir()
            with self.subTest(action=action), local_remote_transport(root), \
                    mock.patch.dict(os.environ, private_copy_config(root).environment), \
                    warm_claim_servers(), ExitStack() as contexts:
                _ = activate_fixture_receive(root)
                mirror = self.remote(path=str(root / "scratch/mirror"))
                self.assertEqual(publish_mirror(mirror), 0)
                payload = Path(mirror.path) / "saved-work"
                write_text_atomic(payload, "retained work\n")
                path = remote_copy_records.remote_record_path(mirror)
                fields = cast(dict[str, object], json.loads(path.read_text()))
                fields["removal"] = "deferred"
                write_text_atomic(path, json.dumps(fields) + "\n")
                active = mirror if action == "reuse" else self.remote(path=str(root / "active"))
                if action == "refused":
                    contexts.enter_context(copies.local_mirror_lease(Path(mirror.path), "busy-worker"))
                if action in ("remote-refused", "missing-status"):
                    remote_output = "rc=2\n" if action == "remote-refused" else ""
                    _ = contexts.enter_context(mock.patch.object(subprocess, "run", return_value=
                        subprocess.CompletedProcess(["ssh"], 0, remote_output, "mirror is busy")))
                else:
                    _ = contexts.enter_context(mock.patch.object(subprocess, "run", side_effect=remove_over_ssh))
                error = io.StringIO()
                with redirect_stderr(error):
                    copies.register_remote(active)
                if action == "remove":
                    self.assertEqual(copies.owned_remote_mirrors("alpha"), [active], error.getvalue())
                    self.assertFalse(Path(mirror.path).exists())
                elif action == "reuse":
                    self.assertNotIn("removal", cast(dict[str, object], json.loads(path.read_text())))
                    self.assertEqual(payload.read_text(), "retained work\n")
                    self.assertEqual(error.getvalue(), "")
                else:
                    self.assertEqual(cast(dict[str, object], json.loads(path.read_text()))["removal"], "deferred")
                    self.assertEqual(payload.read_text(), "retained work\n")
                    self.assertEqual(len(error.getvalue().splitlines()), 1)
                    self.assertIn("anomaly:", error.getvalue())
                    self.assertIn(mirror.path, error.getvalue())

    def test_busy_owner_removal_names_holder_and_path(self) -> None:
        mirror = self.remote()
        copies.register_remote(mirror)
        with copies.remote_lease(mirror):
            with self.assertRaisesRegex(copies.CopyError, "mirror/repository.*holder-session"):
                copies.remove_trees("alpha")
        self.assertEqual(copies.owned_remote_mirrors("alpha"), [mirror])

    def test_busy_mirror_stays_and_the_other_mirror_goes(self) -> None:
        busy, idle = self.remote(), self.remote("alpha", "mirror/idle")
        with fake_remote_removal((busy, idle)) as remove, copies.remote_lease(busy):
            with self.assertRaisesRegex(copies.CopyError, "mirror/repository.*holder-session"):
                copies.remove_trees("alpha")
        remove.assert_called_once_with(idle)
        self.assertEqual(copies.owned_remote_mirrors("alpha"), [busy])

    def test_cancelled_copy_releases_lease_and_keeps_metadata(self) -> None:
        mirror = self.remote()
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            copies.register_remote(mirror)
            with copies.remote_lease(mirror):
                raise RuntimeError("cancelled")
        self.assertTrue(remote_copy_records.remote_record_path(mirror).exists())
        copies.register_remote(mirror)
        with copies.remote_lease(mirror):
            self.assertTrue(remote_copy_records.remote_record_path(mirror).exists())
        program = (
            "from scripts.copies import copies, remote_copy_records; import signal; "
            "mirror=remote_copy_records.RemoteMirror('alpha',copies.SelectedRepository('repository'),'host','mirror/repository','cancel-session'); "
            "lease=copies.remote_lease(mirror); lease.__enter__(); copies.register_remote(mirror); print('ready',flush=True); signal.pause()"
        )
        child = subprocess.Popen([sys.executable, "-c", program], stdout=subprocess.PIPE, text=True, env=startup_environment())
        try:
            self.assertIsNotNone(child.stdout)
            if child.stdout is None:
                self.fail("The child has no readiness stream")
            self.assertTrue(select.select([child.stdout], [], [], 10)[0])
            self.assertEqual(child.stdout.readline(), "ready\n")
            child.terminate()
            _ = child.communicate(timeout=10)
            self.assertEqual(child.returncode, -signal.SIGTERM)
            copies.register_remote(mirror)
            with copies.remote_lease(mirror):
                self.assertTrue(remote_copy_records.remote_record_path(mirror).exists())
        finally:
            if child.poll() is None:
                child.kill()
                _ = child.communicate(timeout=10)

    def make_historical_mirror(self, path: Path) -> None:
        with copies.local_mirror_lease(path, "holder-session"):
            copies.mark_mirror(path, "alpha", "repository", "holder-session")

    def test_sweep_keeps_a_busy_mirror_and_releases_idle_locks_after_cancel(self) -> None:
        self.make_historical_mirror(self.mirror)
        idle = self.mirror.parent / "idle"
        self.make_historical_mirror(idle)
        lock_inode = floor_claims.mirror_lock_path(self.mirror).stat().st_ino
        with copies.local_mirror_lease(self.mirror, "run-session"):
            with self.assertRaisesRegex(RuntimeError, "cancelled sweep"):
                with copies.mirror_sweep_leases(self.mirror.parent) as protected:
                    self.assertEqual(protected.busy, frozenset({self.mirror}))
                    self.assertEqual(protected.held, frozenset({idle}))
                    with copies.target_mirror_leases([str(self.mirror / "target")]) as linux_protected:
                        self.assertEqual(linux_protected, frozenset({self.mirror}))
                    with file_lock.exclusive(floor_claims.mirror_lock_path(idle), wait=False) as state:
                        self.assertIs(state, file_lock.LockResult.BUSY)
                    raise RuntimeError("cancelled sweep")
        with copies.local_mirror_lease(idle, "after-cancel"):
            pass
        self.assertEqual(floor_claims.mirror_lock_path(self.mirror).stat().st_ino, lock_inode)
        self.assertTrue((self.mirror / ".copy-record.json").exists())

    def test_live_child_keeps_the_remote_lease_after_owner_exit(self) -> None:
        self.make_historical_mirror(self.mirror)
        ready = self.root / "ready"
        program = (
            "from pathlib import Path; import subprocess,sys; from scripts.copies import copies; "
            "tree=Path(sys.argv[1]); "
            "lease=copies.local_mirror_lease(tree,'surviving-session'); lease.__enter__(); "
            "child=subprocess.Popen([sys.executable,'-c','import sys; sys.stdin.read()'],"
            "stdin=sys.stdin,pass_fds=copies.COMMAND_LOCKS.get(),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
            "Path(sys.argv[2]).write_text(str(child.pid))"
        )
        reader, writer = os.pipe()
        with ExitStack() as lifeline:
            _ = lifeline.callback(os.close, reader)
            _ = lifeline.callback(os.close, writer)
            answer = subprocess.run([sys.executable, "-c", program, str(self.mirror), str(ready)],
                                    cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True,
                                    stdin=reader, timeout=10, env=startup_environment())
            self.assertEqual(answer.returncode, 0, answer.stderr)
            self.assertGreater(int(ready.read_text()), 1)
            with self.assertRaisesRegex(copies.CopyError, "surviving-session"):
                with copies.local_mirror_lease(self.mirror, "remove"):
                    self.fail("A surviving child lost its lease")
            self.assertTrue((self.mirror / ".copy-record.json").exists())

    def mirror_receiver(self, session: str, *command: str) -> list[str]:
        script = Path(copies.__file__).resolve()
        return [sys.executable, str(script), "mirror-receive", "--path", str(self.mirror), "--owner", "alpha",
                "--repository", "repository", "--session", session, "--", *command]

    def pending_receive(self, program: str) -> tuple[copies.CopyArguments, Path, bytes]:
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\n")
        mirror = self.remote(path=str(self.mirror))
        self.assertEqual(publish_mirror(mirror), 0)
        authority = floor_claims.removal_authority_path(self.mirror)
        pending = json.dumps({"owner": "previous-owner", "session": "old-session"}).encode()
        _ = authority.write_bytes(pending)
        args = mirror_arguments(mirror, "mirror-receive")
        args.command = [sys.executable, "-c", program]
        return args, authority, pending

    def test_disconnect_after_leader_success_keeps_recovery_authority(self) -> None:
        args, authority, pending = self.pending_receive(f"""\
import os, signal
if os.fork():
    os._exit(0)
signal.alarm({TEST_HANG_GUARD_SECS})
with open("partial", "w") as output:
    output.write("started")
os.closerange(3, 65536)
signal.pause()
""")
        with (mock.patch.object(copies, "receiver_channel_closed", return_value=False),
              mock.patch.object(copies, "receiver_disconnected", return_value=True) as disconnect):
            self.assertNotEqual(copies.mirror_run(args), 0)
        disconnect.assert_called_once_with(0)
        self.assertEqual((self.mirror / "partial").read_text(), "started")
        self.assertEqual(authority.read_bytes(), pending)

    def test_missing_ps_refuses_receive_before_transfer(self) -> None:
        args, authority, pending = self.pending_receive("from pathlib import Path; Path('started').touch()")
        record = self.mirror / floor_claims.MIRROR_RECORD
        before = record.read_bytes()
        with (mock.patch.dict(os.environ, {"PATH": str(self.root / "empty-path")}),
              self.assertRaisesRegex(copies.CopyError, "cannot inspect receiver process groups")):
            _ = copies.mirror_run(args)
        self.assertFalse((self.mirror / "started").exists())
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(authority.read_bytes(), pending)

    def test_cleanup_scan_timeout_keeps_recovery_authority(self) -> None:
        args, authority, pending = self.pending_receive("from pathlib import Path; Path('started').touch()")
        finish = copies.finish_receiver_group

        def cleanup(group: int, disconnected: bool) -> bool:
            timeout = subprocess.TimeoutExpired("ps", copies.REMOTE_MIRROR_PROBE_TIMEOUT_S)
            with mock.patch.object(subprocess, "check_output", side_effect=timeout):
                return finish(group, disconnected)

        with (mock.patch.object(copies, "finish_receiver_group", cleanup),
              self.assertRaisesRegex(copies.CopyError, "cannot inspect receiver process groups")):
            _ = copies.mirror_run(args)
        self.assertTrue((self.mirror / "started").exists())
        self.assertEqual(authority.read_bytes(), pending)

    def test_scan_timeout_keeps_leases_while_child_survives_stop(self) -> None:
        from scripts.lib import process_group

        release = self.root / "release"
        os.mkfifo(release)
        args, authority, pending = self.pending_receive(f"""\
import os, signal
if os.fork():
    os._exit(0)
signal.alarm({TEST_HANG_GUARD_SECS})
os.dup2(os.open({str(release)!r}, os.O_RDONLY), 0)
with open("partial", "w") as output:
    output.write("started")
os.closerange(3, 65536)
os.read(0, 1)
""")
        move = build_folders.PublicationName(self.mirror.parent, self.mirror)
        finish = copies.finish_receiver_group
        stop = mock.Mock()

        def cleanup(group: int, disconnected: bool) -> bool:
            _ = self.enterContext(mock.patch.object(process_group, "send_process_group", stop))
            timeout = subprocess.TimeoutExpired("ps", copies.REMOTE_MIRROR_PROBE_TIMEOUT_S)
            with mock.patch.object(subprocess, "check_output", side_effect=timeout):
                return finish(group, disconnected)

        with os.fdopen(os.open(release, os.O_RDWR), "wb", buffering=0) as release_child:
            try:
                with (mock.patch.object(copies, "receiver_channel_closed", return_value=False),
                      mock.patch.object(copies, "finish_receiver_group", cleanup),
                      self.assertRaisesRegex(copies.CopyError, "cannot inspect receiver process groups")):
                    _ = copies.mirror_run(args)
                stop.assert_called_once_with(mock.ANY, signal.SIGKILL)
                self.assertEqual((self.mirror / "partial").read_text(), "started")
                self.assertEqual(authority.read_bytes(), pending)
                self.assertIs(file_lock.probe_existing_exclusive(floor_claims.mirror_lock_path(self.mirror)),
                              file_lock.LockAvailability.HELD)
                with (self.assertRaises(build_folders.PublicationNameHeld),
                      build_folders.hold_publication_names((move,), borrow=False)):
                    self.fail("The surviving child lost its move lease")
            finally:
                _ = release_child.write(b"x")

    @unittest.skipUnless(hasattr(os, "waitid"), "The test needs an unreaped leader")
    def test_completed_receive_succeeds_when_both_pipes_close_before_check(self) -> None:
        args, authority, _pending = self.pending_receive(
            "import os; from pathlib import Path; Path('leader').write_text(str(os.getpid()))")
        check = copies.receiver_channel_closed

        def both_closed(_channel: int, lifetime: int) -> bool:
            self.assertEqual(os.read(lifetime, 1), b"")
            leader = int((self.mirror / "leader").read_text())
            _ = os.waitid(os.P_PID, leader, os.WEXITED | os.WNOWAIT)
            reader, writer = os.pipe()
            os.close(writer)
            with os.fdopen(reader, "rb") as channel:
                self.assertTrue(check(channel.fileno(), lifetime))
            return True

        with mock.patch.object(copies, "receiver_channel_closed", both_closed):
            self.assertEqual(copies.mirror_run(args), 0)
        self.assertFalse(authority.exists())

    def test_receiver_keeps_lease_for_child_without_descriptors(self) -> None:
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\n")
        program = """\
import os
if os.fork():
    os._exit(0)
os.closerange(3, 65536)
print("ready", flush=True)
if os.read(0, 1) == b"x":
    with open("result", "w") as result:
        result.write("complete")
"""
        command = self.mirror_receiver("child-session", sys.executable, "-c", program)
        move = build_folders.PublicationName(self.mirror.parent, self.mirror)
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True, env=startup_environment()) as receiver:
            assert receiver.stdin is not None and receiver.stdout is not None
            try:
                self.assertTrue(select.select([receiver.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
                self.assertEqual(receiver.stdout.readline(), "ready\n")
                with self.assertRaises(subprocess.TimeoutExpired):
                    _ = receiver.wait(timeout=0.25)
                with (self.assertRaises(build_folders.PublicationNameHeld),
                      build_folders.hold_publication_names((move,), borrow=False)):
                    self.fail("The child lost its move lease")
                _ = receiver.stdin.write("x")
                receiver.stdin.flush()
                self.assertEqual(receiver.wait(timeout=TEST_HANG_GUARD_SECS), 0)
                self.assertEqual((self.mirror / "result").read_text(), "complete")
            finally:
                receiver.stdin.close()
                if receiver.poll() is None:
                    receiver.kill()

    def test_cut_receiver_ends_its_children_and_releases_the_lease(self) -> None:
        mirror_root = self.mirror.parent
        self.mirror = mirror_root / "group/repository"
        self.mirror.parent.mkdir(parents=True)
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\n")
        move = build_folders.PublicationName(mirror_root, self.mirror.parent)
        program = """\
import os, signal
assert not os.isatty(0)
child = os.fork()
if child:
    print(os.getpid(), child, flush=True)
signal.pause()
"""
        unrelated = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"])
        cleanup_read, cleanup_write = os.pipe()
        wrapper = """\
import os, sys
from scripts.copies import copies
finish = copies.finish_receiver_group
def cleanup(group, disconnected):
    print("cleanup", flush=True)
    assert os.read(int(sys.argv[1]), 1) == b"x"
    return finish(group, disconnected)
copies.finish_receiver_group = cleanup
sys.exit(copies.main(sys.argv[2:]))
"""
        command = [sys.executable, "-c", wrapper, str(cleanup_read),
                   *self.mirror_receiver("cut-session", sys.executable, "-c", program)[2:]]
        receiver: subprocess.Popen[str] = subprocess.Popen(command, pass_fds=(cleanup_read,),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=startup_environment())
        os.close(cleanup_read)
        child_handles: list[int] = []
        try:
            assert receiver.stdin is not None and receiver.stdout is not None
            self.assertTrue(select.select([receiver.stdout], [], [], TEST_HANG_GUARD_SECS)[0],
                            "The receiver did not start")
            children = tuple(map(int, cast(str, receiver.stdout.readline()).split()))
            self.assertEqual(len(children), 2)
            if sys.platform == "linux":
                for pid in children:
                    child_handles.append(open_descendant_pidfd(pid))
            self.assertEqual(os.getsid(unrelated.pid), os.getsid(receiver.pid))
            with self.assertRaisesRegex(copies.CopyError, "cut-session"):
                with copies.local_mirror_lease(self.mirror, "busy-check"):
                    self.fail("The active receiver lost its lease")
            with (self.assertRaises(build_folders.PublicationNameHeld),
                  build_folders.hold_publication_names((move,), borrow=False)):
                self.fail("The receiver allowed an ancestor move")

            receiver.stdin.close()
            self.assertTrue(select.select([receiver.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
            self.assertEqual(receiver.stdout.readline(), "cleanup\n")
            with (self.assertRaises(build_folders.PublicationNameHeld),
                  build_folders.hold_publication_names((move,), borrow=False)):
                self.fail("Disconnect cleanup released the move lease")
            _ = os.write(cleanup_write, b"x")
            try:
                status = receiver.wait(timeout=TEST_HANG_GUARD_SECS)
            except subprocess.TimeoutExpired:
                self.fail("The receiver stayed alive after the channel closed")
            self.assertNotEqual(status, 0)
            self.assertTrue(select.select([receiver.stdout], [], [], TEST_HANG_GUARD_SECS)[0],
                            "A child kept the channel open")
            self.assertEqual(receiver.stdout.read(1), "")
            self.assertIsNone(unrelated.poll())
            with build_folders.hold_publication_names((move,), borrow=False):
                self.assertTrue(self.mirror.is_dir())

            with subprocess.Popen(self.mirror_receiver("next-session", sys.executable, "-c", "pass"), stdin=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, env=startup_environment()) as next_receiver:
                try:
                    self.assertEqual(next_receiver.wait(timeout=TEST_HANG_GUARD_SECS), 0)
                finally:
                    if next_receiver.poll() is None:
                        next_receiver.kill()
        finally:
            os.close(cleanup_write)
            if receiver.poll() is None:
                receiver.kill()
                _ = receiver.wait(timeout=5)
            for descriptor in child_handles:
                try:
                    with suppress(ProcessLookupError):
                        signal.pidfd_send_signal(descriptor, signal.SIGKILL)
                finally:
                    os.close(descriptor)
            for stream in (receiver.stdin, receiver.stdout, receiver.stderr):
                if stream is not None:
                    stream.close()
            if unrelated.poll() is None:
                unrelated.kill()
                _ = unrelated.wait(timeout=5)

    @unittest.skipUnless(sys.platform == "linux", "The test uses pidfds to confirm process exit")
    def test_cut_receiver_ends_its_child_after_the_leader_exits(self) -> None:
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\n")
        program = """\
import os, signal
child = os.fork()
if child:
    print(os.getpid(), child, flush=True)
    assert os.read(0, 1) == b"x"
    os._exit(23)
signal.pause()
"""

        def stop_child(descriptor: int) -> None:
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(descriptor, signal.SIGKILL)

        command = self.mirror_receiver("cut-session", sys.executable, "-c", program)
        with (tempfile.TemporaryFile(mode="w+", encoding="utf-8") as errors,
              subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                               text=True, env=startup_environment()) as receiver,
              ExitStack() as descriptors):
            try:
                assert receiver.stdin is not None and receiver.stdout is not None
                self.assertTrue(select.select([receiver.stdout], [], [], TEST_HANG_GUARD_SECS)[0],
                                "The receiver did not start")
                fields = cast(str, receiver.stdout.readline()).split()
                if len(fields) != 2:
                    _ = errors.seek(0)
                    self.fail(f"The receiver did not report two PIDs. {errors.read()}")
                leader, child = map(int, fields)
                child_exit = open_descendant_pidfd(child)
                _ = descriptors.callback(os.close, child_exit)
                _ = descriptors.callback(stop_child, child_exit)
                leader_exit = open_descendant_pidfd(leader)
                _ = descriptors.callback(os.close, leader_exit)
                _ = receiver.stdin.write("x")
                receiver.stdin.flush()
                self.assertTrue(select.select([leader_exit], [], [], TEST_HANG_GUARD_SECS)[0], "The leader did not exit")
                with self.assertRaisesRegex(copies.CopyError, "cut-session"):
                    with copies.local_mirror_lease(self.mirror, "busy-check"):
                        self.fail("The active child lost its lease")
                self.assertEqual(os.getpgid(leader), leader, "The receiver reaped the leader")

                receiver.stdin.close()
                self.assertEqual(receiver.wait(timeout=TEST_HANG_GUARD_SECS), 23)
                self.assertTrue(select.select([child_exit], [], [], TEST_HANG_GUARD_SECS)[0],
                                "The child survived the channel cut")
                with copies.local_mirror_lease(self.mirror, "after-cut"):
                    pass
            finally:
                if receiver.poll() is None:
                    receiver.kill()

    def test_normal_remote_rsync_releases_the_receiver_lease(self) -> None:
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\n")
        mirror = self.remote(path=str(self.mirror))
        exclude = self.root / "excludes"
        exclude.touch()
        ssh = self.root / "ssh"
        _ = ssh.write_text('#!/bin/sh\nshift\nexec /bin/sh -c "$*"\n')
        ssh.chmod(0o700)
        command = copies.remote_rsync(self.source, mirror, exclude, [])
        command[command.index("-e") + 1] = shlex.quote(str(ssh))
        receiver = shlex.join(self.mirror_receiver(mirror.session, "rsync"))
        command = [f"--rsync-path={receiver}" if word.startswith("--rsync-path=") else word for word in command]
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.mirror / "source.txt").read_text(), "committed\n")
        with copies.local_mirror_lease(self.mirror, "after-transfer"):
            self.assertTrue((self.mirror / ".copy-record.json").exists())

    def test_direct_floor_receiver_holds_the_move_lease(self) -> None:
        root = self.mirror.parent
        tree = root / "group/repository"
        tree.mkdir(parents=True)
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\n")
        receiver = self.root / "rsync"
        _ = receiver.write_text(f"#!{sys.executable}\n" + """
import sys
assert sys.argv[-1] == "."
print("ready", flush=True)
assert sys.stdin.readline() == "finish\\n"
""")
        receiver.chmod(0o700)
        launcher = ("import sys; from scripts.lint.sweep import run_after_mac_floor_group; "
                    "run_after_mac_floor_group(sys.argv[1], sys.argv[2:])")
        command = [sys.executable, "-c", launcher, str(tree), str(receiver), "--server", ".", str(tree)]
        move = build_folders.PublicationName(root, tree.parent)
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, env=startup_environment()) as child:
            try:
                assert child.stdout is not None
                self.assertTrue(select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
                line = cast(str, child.stdout.readline())
                if not line:
                    _, error = child.communicate(timeout=TEST_HANG_GUARD_SECS)
                    self.fail(error)
                self.assertEqual(line, "ready\n")
                with (self.assertRaises(build_folders.PublicationNameHeld),
                      build_folders.hold_publication_names((move,), borrow=False)):
                    self.fail("Direct rsync allowed an ancestor move")
                assert child.stdin is not None
                _ = child.stdin.write("finish\n")
                child.stdin.flush()
                self.assertEqual(child.wait(timeout=TEST_HANG_GUARD_SECS), 0)
            finally:
                if child.poll() is None:
                    child.kill()
        with build_folders.hold_publication_names((move,), borrow=False):
            pass

    def test_surviving_process_without_an_inherited_descriptor_keeps_metadata(self) -> None:
        self.make_historical_mirror(self.mirror)
        child = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"], cwd=self.mirror)
        try:
            with self.assertRaisesRegex(copies.CopyError, "mirror.*busy"):
                with copies.local_mirror_lease(self.mirror, "remove"):
                    self.fail("A surviving process permits removal")
            self.assertTrue((self.mirror / ".copy-record.json").exists())
        finally:
            child.kill()
            _ = child.wait(timeout=5)

    def test_concurrent_sweep_precedes_claim_and_record_locks(self) -> None:
        self.make_historical_mirror(self.mirror)
        entered, release = Event(), Event()

        def sweep() -> None:
            with copies.mirror_sweep_leases(self.mirror.parent) as protected:
                self.assertFalse(protected.busy)
                with file_lock.exclusive(self.root / "claims.lock"):
                    with file_lock.exclusive(self.root / "records.lock"):
                        entered.set()
                        self.assertTrue(release.wait(timeout=10))

        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(sweep)
            try:
                self.assertTrue(entered.wait(timeout=10))
                for action in ("admission", "owner removal"):
                    with self.subTest(action=action), self.assertRaises(copies.CopyError):
                        with copies.local_mirror_lease(self.mirror, action):
                            self.fail("A sweep holds this lease")
            finally:
                release.set()
            pending.result(timeout=10)
        with copies.local_mirror_lease(self.mirror, "admission"):
            pass

    def test_receiver_takes_lease_then_reads_claims_then_locks_record_and_keeps_metadata(self) -> None:
        _ = write_config_fixture(conf.path("mac_test"), "mirror_root=~/mirrors\n")
        args = copies.CopyArguments()
        args.path, args.action = str(self.mirror), "mirror-receive"
        args.owner, args.repository, args.session = "alpha", "repository", "receiver-session"
        args.command = [sys.executable, "-c", "pass"]
        claims_read = Event()
        real_write = write_text_atomic

        def claims(_timeout: float) -> floor_claims.ClaimSnapshot:
            with file_lock.exclusive(floor_claims.mirror_lock_path(self.mirror), wait=False) as state:
                self.assertIs(state, file_lock.LockResult.BUSY)
            claims_read.set()
            return floor_claims.ClaimSnapshot(frozenset())

        def record(path: Path, content: str) -> None:
            if path.name == ".copy-record.json":
                self.assertTrue(claims_read.is_set())
                lock = self.mirror.parent / ("." + self.mirror.name + ".copy-record.lock")
                with file_lock.exclusive(lock, wait=False) as state:
                    self.assertIs(state, file_lock.LockResult.BUSY)
            real_write(path, content)

        with (mock.patch.object(floor_claims, "read_claims", side_effect=claims),
              mock.patch.object(copies, "write_text_atomic", side_effect=record),
              mock.patch.object(copies, "local_mirror_lease", wraps=copies.local_mirror_lease) as lease):
            self.assertEqual(copies.mirror_run(args), 0)
        lease.assert_called_once_with(self.mirror, "receiver-session", create_tree=False, ignore_system_processes=True)
        with copies.local_mirror_lease(self.mirror, "after-transfer"):
            pass
        metadata = self.mirror / ".copy-record.json"
        self.assertIn('"owner": "alpha"', metadata.read_text())
        self.assertTrue((self.mirror / ".mac-test-mirror").exists())

    def test_remote_kind_covers_mac_linux_and_named_peer(self) -> None:
        from scripts.mac_test import eligibility, offload
        from scripts.build_targets import target_config
        targets: tuple[tuple[str, target_config.Platform], ...] = (("mac", "macos"), ("linux", "linux"), ("peer", "linux"))
        for name, platform in targets:
            with self.subTest(target=name), mock.patch.object(eligibility, "configured_ssh_target",
                return_value=target_config.SshTarget(name, platform, self.root / "settings")):
                request = offload.OffloadRequest(self.source, "package", "call", offload.NO_RESULT_FILE, (),
                                                target=name, owner="alpha", holder_session="session")
                config = eligibility.OffloadConfig(True, eligibility.SshConnectionSettings("host", 1, 1, UNREACHABLE_WAIT_FIXTURE_SECONDS), 1, 1, 1, "1", {})
                mirror = offload.request_mirror(config, request, eligibility.KnownRepository("repository"))
                self.assertEqual(mirror.owner, "alpha")
                self.assertEqual(mirror.repository, copies.SelectedRepository("repository"))
                self.assertEqual(mirror.session, "session")
                self.assertIn("copies.py mirror-use", copies.remote_use_command(mirror, "true"))

    @contextmanager
    def open_file_process(self, path: Path, mode: str = "r") -> Generator[ManagedProcess[str]]:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text("held\n")
        with launch([
            sys.executable, "-c",
            "import signal,sys; held=open(sys.argv[1],sys.argv[2]); print('ready',flush=True); signal.pause()",
            str(path), mode,
        ], cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
            if child.stdout is None:
                self.fail("The child has no readiness stream")
            self.assertTrue(select.select([child.stdout], [], [], 10)[0])
            self.assertEqual(child.stdout.readline(), "ready\n")
            yield child

    def test_open_file_below_mirror_keeps_the_mirror_busy(self) -> None:
        for mode in ("r", "w", "r+"):
            with self.subTest(mode=mode), self.open_file_process(self.mirror / "target/output", mode):
                self.assertEqual(copies.mirror_has_process(self.mirror,
                    copies.scan_mirror_processes((self.mirror,))), mode != "r")
        for how in (tmp_sweep.WORKS_IN, tmp_sweep.MAPS_FILE, tmp_sweep.WRITES_FILE, tmp_sweep.HOLDS_FILE):
            uses = tmp_sweep.ProcessUsesKnown([(str(self.mirror / "file"), os.getpid() + 1, how)])
            self.assertEqual(copies.mirror_has_process(self.mirror,
                copies.MirrorProcessScan(uses, frozenset())), how != tmp_sweep.HOLDS_FILE)

    def test_open_file_in_text_prefix_sibling_does_not_keep_the_mirror(self) -> None:
        self.mirror.mkdir(parents=True)
        with self.open_file_process(self.mirror.with_name(self.mirror.name + "-other") / "output"):
            self.assertFalse(copies.mirror_has_process(self.mirror, copies.scan_mirror_processes((self.mirror,))))

    def test_process_below_the_filesystem_root_keeps_a_root_mirror(self) -> None:
        uses = tmp_sweep.ProcessUsesKnown([("/var/tmp/output", os.getpid() + 1, tmp_sweep.WORKS_IN)])
        self.assertTrue(copies.mirror_has_process(Path("/"), copies.MirrorProcessScan(uses, frozenset())))

    def test_unavailable_lsof_scan_keeps_the_mirror_busy(self) -> None:
        self.mirror.mkdir(parents=True)
        tools = self.root / "lsof-tools"
        tools.mkdir()
        lsof = tools / "lsof"
        _ = lsof.write_text("#!/bin/sh\nexit 1\n")
        lsof.chmod(0o755)
        with mock.patch.object(sys, "platform", "darwin"), mock.patch.dict(os.environ, {
                "PATH": str(tools) + os.pathsep + os.environ["PATH"]}):
            self.assertTrue(copies.mirror_has_process(self.mirror, copies.scan_mirror_processes((self.mirror,))))

    def test_unreadable_process_in_the_lease_group_keeps_the_mirror(self) -> None:
        self.mirror.mkdir(parents=True)
        with self.open_file_process(self.root / "outside/output") as child:
            copies.mark_mirror(self.mirror, "alpha", "repository", "group-session", process_group=os.getpgid(child.pid))
            cwd = f"/proc/{child.pid}/cwd"
            cwd_paths = (cwd, os.fsencode(cwd))
            readlink = os.readlink

            def unreadable_readlink[PathText: (str, bytes)](
                path: PathText | os.PathLike[PathText], *, dir_fd: int | None = None,
            ) -> PathText:
                if os.fspath(path) in cwd_paths:
                    raise PermissionError(str(path))
                return readlink(path, dir_fd=dir_fd)

            with mock.patch.object(os, "readlink", unreadable_readlink):
                with self.assertRaisesRegex(copies.CopyError, r"busy; held by an unreadable holder \(mirror process check\)"):
                    with copies.local_mirror_lease(self.mirror, "remove", create=False):
                        self.fail("An unreadable process lost its lease group")

    def test_process_started_before_the_first_lease_keeps_the_mirror(self) -> None:
        self.mirror.mkdir(parents=True)
        flock = fcntl.flock

        @contextmanager
        def child_in_mirror() -> Generator[None]:
            child = subprocess.Popen([
                sys.executable, "-c",
                "import signal; print('ready',flush=True); signal.pause()",
            ], cwd=self.mirror, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                if child.stdout is None:
                    self.fail("The child has no readiness stream")
                self.assertTrue(select.select([child.stdout], [], [], 10)[0])
                self.assertEqual(child.stdout.readline(), "ready\n")
                yield
            finally:
                child.kill()
                _ = child.communicate(timeout=10)

        with ExitStack() as cleanup:
            started = False

            def start_before_lease(descriptor: int, operation: int) -> None:
                nonlocal started
                if not started and operation & fcntl.LOCK_EX:
                    started = True
                    cleanup.enter_context(child_in_mirror())
                flock(descriptor, operation)

            with mock.patch.object(fcntl, "flock", start_before_lease):
                with copies.mirror_lease_set({self.mirror}) as protected:
                    self.assertIn(self.mirror, protected)

    def test_lsof_exit_status_controls_scan_availability_and_mirror_protection(self) -> None:
        self.mirror.mkdir(parents=True)
        tools = self.root / "lsof-status-tools"
        tools.mkdir()
        lsof = tools / "lsof"
        for status in (0, 1, 2):
            _ = lsof.write_text("#!/bin/sh\nprintf 'p999999\\nfcwd\\nn/unrelated\\n'\nexit " + str(status) + "\n")
            lsof.chmod(0o755)
            with mock.patch.object(sys, "platform", "darwin"), mock.patch.dict(os.environ, {
                    "PATH": str(tools) + os.pathsep + os.environ["PATH"]}):
                with self.subTest(status=status, behavior="scan result"):
                    result = tmp_sweep.lsof_paths(str(self.mirror))
                    self.assertIsInstance(result, tmp_sweep.ProcessUsesUnavailable if status == 2 else tmp_sweep.ProcessUsesKnown)
                with self.subTest(status=status, behavior="mirror protection"):
                    self.assertEqual(copies.mirror_has_process(self.mirror, copies.scan_mirror_processes((self.mirror,))), status == 2)

    def mac_identity_reader(self, records: dict[int, bytes]) -> Callable[
        [int, int, ctypes.c_uint64, ctypes.Array[ctypes.c_char], int], int
    ]:
        def read_info(pid: int, flavor: int, _flags: ctypes.c_uint64,
                      buffer: ctypes.Array[ctypes.c_char], size: int) -> int:
            self.assertEqual(flavor, 17)
            self.assertEqual(size, 56)
            record = records[pid]
            _ = ctypes.memmove(buffer, record, len(record))
            return len(record)

        return read_info

    def test_mac_mirror_launch_ignores_only_a_verified_system_executable(self) -> None:
        self.mirror.mkdir(parents=True)
        arguments = mirror_arguments(self.remote(path=str(self.mirror)), "mirror-use")
        mapped_path = self.mirror / "index"
        tools = self.root / "lsof-tools"
        tools.mkdir()
        lsof = tools / "lsof"

        path = b"/System/Library/mdworker"
        launchd = 211
        receiver = 314
        worker = 94721
        complete = (56, 56)
        cases = (
            ("mds_stores", 502, launchd, path, complete, False),
            ("fseventsd", 363, launchd, path, complete, False),
            ("mdworker_shared", worker, launchd, path, complete, False),
            ("writer from another SSH run", worker, 96908, path, complete, True),
            ("writer from the current SSH run", worker, receiver, path, complete, True),
            ("SSH writer that starts a new session", worker, 96903, path, complete, True),
            # The old rule exempted this adopted daemon with PPID 1, SID equal to its PID, and UID 0.
            ("adopted daemon", worker, 1152, path, complete, True),
            ("live parent other than launchd", worker, 388, path, complete, True),
            ("non-system executable", worker, launchd, b"/usr/bin/example", complete, True),
            ("parent unique ID equals launchd PID only", worker, 1, path, complete, True),
            ("executable read fails", worker, launchd, b"", complete, True),
            ("writer identity is short", worker, launchd, path, (56, 55), True),
            ("launchd identity read fails", worker, launchd, path, (0, 56), True),
            ("launchd identity is short", worker, launchd, path, (55, 56), True),
            ("writer identity read fails", worker, launchd, path, (56, 0), True),
        )
        with (mock.patch.object(sys, "platform", "darwin"),
              mock.patch.dict(os.environ, {"PATH": str(tools) + os.pathsep + os.environ["PATH"]})):
            for label, pid, original_parent, executable, (launchd_size, holder_size), keep in cases:
                fields = f"p{pid}\ncmdworker\nftxt\nn/System/Library/example\nftxt\nn{mapped_path}\n"
                _ = lsof.write_text("#!/bin/sh\nprintf '%s' " + shlex.quote(fields) + "\n")
                lsof.chmod(0o755)
                read_info = self.mac_identity_reader({
                    1: struct.pack("=16xQQ24x", launchd, 0)[:launchd_size],
                    pid: struct.pack("=16xQQ24x", pid + 5000, original_parent)[:holder_size],
                })

                def read_path(_pid: int, buffer: ctypes.Array[ctypes.c_char], _size: int) -> int:
                    _ = ctypes.memmove(buffer, executable, len(executable))
                    return len(executable)

                with (self.subTest(case=label),
                      mock.patch.object(ctypes, "CDLL",
                                        return_value=mock.Mock(proc_pidpath=read_path, proc_pidinfo=read_info))):
                    if keep:
                        with self.assertRaisesRegex(copies.MirrorClaimRefused, rf"pid {pid} mdworker \(mapped file\)"):
                            _ = copies.mirror_run(arguments)
                    else:
                        self.assertEqual(copies.mirror_run(arguments), 0)

    @contextmanager
    def mac_system_writer(self, pid: int, group: int, original_parent: int) -> Generator[None]:
        uses = tmp_sweep.ProcessUsesKnown([(str(self.mirror / "output"), pid, tmp_sweep.WRITES_FILE)],
                                         commands={pid: "mdworker"})
        read_info = self.mac_identity_reader({
            1: struct.pack("=16xQQ24x", 1, 0),
            pid: struct.pack("=16xQQ24x", pid + 5000, original_parent),
        })

        def executable(_pid: int, buffer: ctypes.Array[ctypes.c_char], _size: int) -> int:
            path = b"/System/Library/mdworker"
            _ = ctypes.memmove(buffer, path, len(path))
            return len(path)

        with (mock.patch.object(sys, "platform", "darwin"),
              mock.patch.object(os, "getpgid", return_value=group),
              mock.patch.object(ctypes, "CDLL", return_value=mock.Mock(proc_pidpath=executable, proc_pidinfo=read_info)),
              mock.patch.object(copies, "scan_mirror_processes",
                                return_value=copies.MirrorProcessScan(uses, frozenset()))):
            yield

    def test_mac_mirror_keeps_a_previous_run_writer_after_record_replacement(self) -> None:
        self.mirror.mkdir(parents=True)
        pid = os.getpid() + 1
        previous_group = pid + 2
        copies.mark_mirror(self.mirror, "alpha", "repository", "previous", process_group=previous_group)
        arguments = mirror_arguments(self.remote(path=str(self.mirror)), "mirror-use")
        self.assertEqual(copies.mirror_run(arguments), 0)

        with self.mac_system_writer(pid, previous_group, previous_group):
            with self.assertRaisesRegex(copies.MirrorClaimRefused, rf"pid {pid} mdworker \(written file\)"):
                _ = copies.mirror_run(arguments)

    def test_mac_mirror_ignores_a_system_writer_with_a_reused_group_number(self) -> None:
        self.mirror.mkdir(parents=True)
        pid = os.getpid() + 1
        copies.mark_mirror(self.mirror, "alpha", "repository", "previous", process_group=pid)
        arguments = mirror_arguments(self.remote(path=str(self.mirror)), "mirror-use")

        with self.mac_system_writer(pid, pid, 1):
            self.assertEqual(copies.mirror_run(arguments), 0)

    def test_many_mirrors_share_one_process_scan(self) -> None:
        idle = self.mirror.parent / "idle"
        idle.mkdir(parents=True)
        self.mirror.mkdir()
        with mock.patch.object(tmp_sweep, "process_paths", wraps=tmp_sweep.process_paths) as scan:
            with copies.mirror_lease_set({self.mirror, idle}) as protected:
                self.assertEqual(protected, frozenset())
            self.assertEqual(scan.call_count, 1)

    def test_allow_list_keeps_only_original_copy_makers(self) -> None:
        settings = conf.read(Path(__file__).resolve().parents[2] / "config/copies.conf").values()
        entries = {key.removeprefix("allow.") for key in settings if key.startswith("allow.")}
        self.assertEqual(entries, {"copies/copies.py", "production/add_unit.py", "agents/shutdown.py",
            "style/add_style.py", "worktree/make_worktree.sh", "worktree/worktrees.py",
            "bevy_migration_plan/bevy_migration_ensure_repo.sh", "lib/build_folders.py"})

if __name__ == "__main__":
    _ = unittest.main()
