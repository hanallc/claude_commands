#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Sync pauses and Mac command status stay within a temporary state root."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack, redirect_stdout
from functools import partial
from io import StringIO
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.buildlog import ci, cli
from scripts.buildlog import index
from scripts.buildlog import health
from scripts.buildlog import record
from scripts.buildlog import rust_release
from scripts.buildlog import sample
from scripts.buildlog import store
from scripts.buildlog import sync, vault_pull
from scripts.buildlog.test_index import point_root_at
from scripts.lib import test_hang_guard
from scripts.lint.memory_test_support import config_environment


def setUpModule() -> None:
    """The times these tests expect are Eastern; the user's zone setting must not change them."""
    unittest.enterModuleContext(mock.patch.dict(os.environ, {"USER_ZONE": "America/New_York"}))


class SyncTests(unittest.TestCase):
    root: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    commands: list[list[str]] = []
    responses: list[subprocess.CompletedProcess[str]] = []

    @override
    def setUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary) / "buildlog"
        _ = self.enterContext(mock.patch.object(store, "host_name", side_effect=lambda: record.local_step_identity().hosts[0]))
        point_root_at(self, self.root)
        self.enterContext(mock.patch.dict(os.environ, {
            **config_environment(Path(temporary)),
            "HOME": temporary, "BUILDLOG_PEER": "test-mac",
        }))
        self.commands = []
        self.responses = []
        _ = self.enterContext(mock.patch.object(subprocess, "run", new=self.fake_run))
        _ = self.enterContext(mock.patch.object(ci, "gh_get", new=self.forbid_gh_get))

    def fake_run(self, args: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        self.commands.append(args)
        return self.responses.pop(0)

    def forbid_gh_get(self, path: str, fields: dict[str, str]) -> object:
        self.fail(f"unexpected GitHub request: {path} {fields}")

    def status(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads((self.root / "sync.json").read_text()))

    def test_mkdir_printed_failure_overrides_successful_ssh_exit(self) -> None:
        self.responses = [subprocess.CompletedProcess(["ssh"], 0, stdout="rc=1\n", stderr="")]

        self.assertEqual(sync.sync(), 1)

        self.assertIs(self.status()["ok"], False)
        self.assertEqual(len(self.commands), 1)

    def test_mkdir_without_printed_status_fails(self) -> None:
        self.responses = [subprocess.CompletedProcess(["ssh"], 0, stdout="created\n", stderr="")]

        self.assertEqual(sync.sync(), 1)

        self.assertIs(self.status()["ok"], False)
        self.assertEqual(len(self.commands), 1)

    def test_mkdir_uses_last_printed_status_and_then_runs_rsync(self) -> None:
        (self.root / "natedev").mkdir(parents=True)
        for stats in ("Total bytes sent: 1,234\nTotal bytes received: 56\n",
                      "sent 1,234 bytes  received 56 bytes  1.0 bytes/sec\n"):
            with self.subTest(stats=stats):
                self.commands = []
                self.responses = [
                    subprocess.CompletedProcess(["ssh"], 0, stdout="rc=1\nmessage\nrc=0\n", stderr=""),
                    subprocess.CompletedProcess(["rsync"], 0, stdout=stats, stderr=""),
                    subprocess.CompletedProcess(["rsync"], 0, stdout=stats, stderr=""),
                ]
                with mock.patch.object(store, "host_name", return_value="natedev"):
                    self.assertEqual(sync.sync(), 0)

                self.assertEqual([command[0] for command in self.commands], ["ssh", "rsync", "rsync"])
                self.assertIs(self.status()["ok"], True)
                transfers = self.status()["transfers"]
                self.assertEqual(transfers, [
                    {"operation": "buildlog_control", "sent_bytes": len(self.commands[0][-1].encode()),
                     "received_bytes": len("rc=1\nmessage\nrc=0\n".encode()), "complete": True},
                    {"operation": "buildlog_push", "sent_bytes": 1234, "received_bytes": 56, "complete": True},
                    {"operation": "buildlog_pull", "sent_bytes": 1234, "received_bytes": 56, "complete": True},
                ])
                for command in self.commands[1:]:
                    self.assertIn("--stats", command)
                    self.assertIn("--compress", command)

    def test_non_255_ssh_exit_uses_printed_success(self) -> None:
        self.responses = [
            subprocess.CompletedProcess(["ssh"], 1, stdout="rc=0\n", stderr="login returned 1"),
            subprocess.CompletedProcess(["rsync"], 0, stdout="", stderr=""),
            subprocess.CompletedProcess(["rsync"], 0, stdout="", stderr=""),
        ]

        self.assertEqual(sync.sync(), 0)

        self.assertEqual([command[0] for command in self.commands], ["ssh", "rsync", "rsync"])
        self.assertIn('echo "rc=$?"', self.commands[0][-1])
        self.assertIs(self.status()["ok"], True)

    def assert_host_pull(self, host: str) -> list[str]:
        self.responses = [
            subprocess.CompletedProcess(["ssh"], 0, stdout="rc=0\n", stderr=""),
            subprocess.CompletedProcess(["rsync"], 0, stdout="", stderr=""),
            subprocess.CompletedProcess(["rsync"], 0, stdout="", stderr=""),
        ]
        with mock.patch.object(store, "host_name", return_value=host):
            self.assertEqual(sync.sync(), 0)
        pull = self.commands[-1]
        self.assertEqual(pull[0], "rsync")
        self.assertEqual(pull[-2:], ["test-mac:.local/state/buildlog/", f"{self.root}/"])
        return [argument for argument in pull if argument.startswith(("--include=", "--exclude="))]

    def test_pull_includes_whole_known_host_subtrees_without_monthly_files(self) -> None:
        filters = self.assert_host_pull("natedev")
        self.assertEqual([rule for rule in filters if rule.startswith("--include=")], [
            "--include=/Mac/***", "--include=/Nates-MacBook-Pro-2023/***",
            "--include=/mac/***", "--include=/macbook/***", "--include=/aws-build/***",
        ])
        # Whole subtrees include launch-only and sample-only hosts and nested
        # saved logs; no monthly-file discovery or extension filter is involved.
        self.assertEqual(filters[-1], "--exclude=*")
        self.assertNotIn("--include=/natedev/***", filters)

    def test_peer_admission_and_pending_files_are_excluded_at_every_depth(self) -> None:
        filters = self.assert_host_pull("natedev")
        for folder, peer_file in (
            ("admission", "admission/anon_peaks.jsonl"),
            ("pending-launches", "pending-launches/launch.json"),
            ("pending-steps", "pending-steps/step.json"),
        ):
            with self.subTest(peer_file=peer_file):
                # An unanchored directory exclusion matches both peer_file and
                # Mac/peer_file, before the anchored host subtree includes.
                exclusion = f"--exclude={folder}/"
                self.assertIn(exclusion, filters)
                self.assertLess(filters.index(exclusion), filters.index("--include=/Mac/***"))
        self.assertNotIn("--include=/*/", filters)
        self.assertEqual(filters[-1], "--exclude=*")
        source, destination = self.root / "source", self.root / "destination"
        for name in ("2026-11.jsonl", "logs/failure.log.gz", "recorder-health.json",
                     "index.sqlite-wal", "launch.lock", "record.tmp", "old.jsonl.bak"):
            path = source / "Mac" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text(name)
        process = subprocess.Popen(["rsync", "-rt", "--compress", *filters, f"{source}/", f"{destination}/"],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        output, errors = process.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        copied = {str(path.relative_to(destination / "Mac")): path.read_text()
                  for path in (destination / "Mac").rglob("*") if path.is_file()}
        self.assertEqual(copied, {name: name for name in (
            "2026-11.jsonl", "logs/failure.log.gz", "recorder-health.json")})

    def test_pull_excludes_unknown_folders_and_the_current_host(self) -> None:
        filters = self.assert_host_pull("Mac")
        self.assertEqual([rule for rule in filters if rule.startswith("--include=")], [
            "--include=/natedev/***", "--include=/Nates-MacBook-Pro-2023/***",
            "--include=/mac/***", "--include=/macbook/***", "--include=/aws-build/***",
        ])
        self.assertEqual(filters[-1], "--exclude=*")

    def test_only_natedev_pushes_ci_and_no_host_pulls_it(self) -> None:
        (self.root / store.CI_DIR).mkdir(parents=True)
        for host in ("natedev", "Mac"):
            with self.subTest(host=host):
                self.commands = []
                self.responses = [
                    subprocess.CompletedProcess(["ssh"], 0, stdout="rc=0\n", stderr=""),
                    subprocess.CompletedProcess(["rsync"], 0, stdout="", stderr=""),
                    subprocess.CompletedProcess(["rsync"], 0, stdout="", stderr=""),
                ]
                with mock.patch.object(store, "host_name", return_value=host):
                    self.assertEqual(sync.sync(), 0)
                pushes = [command for command in self.commands if command[-1] == "test-mac:.local/state/buildlog/"]
                self.assertEqual(len(pushes), 1)
                if pushes:
                    if host == "natedev":
                        self.assertIn(str(self.root / store.CI_DIR), pushes[0])
                    else:
                        self.assertNotIn(str(self.root / store.CI_DIR), pushes[0])
                self.assertNotIn("--include=/ci/***", self.commands[-1])

    def test_push_appends_only_monthly_logs_and_replaces_other_files(self) -> None:
        logs = {"natedev/2026-12.jsonl", "natedev/samples-2026-11.jsonl", "ci/2026-12.jsonl"}
        replaced = {"ci/polled.json", "natedev/latest-module-reads.json", "natedev/hold-builds-a.jsonl",
                    "natedev/logs/2026-12.jsonl", "ci/samples-2026-12.jsonl", "natedev/2026-13.jsonl"}
        excluded = {"ci/pending-steps/2026-12.jsonl", "natedev/old.jsonl.bak", "natedev/index.sqlite"}
        destination = self.root / "peer"
        for name in logs | replaced | excluded:
            source, target = self.root / name, destination / name
            source.parent.mkdir(parents=True, exist_ok=True)
            target.parent.mkdir(parents=True, exist_ok=True)
            _ = source.write_text("first\nsecond\n" if name in logs else "new\n")
            _ = target.write_text("first\n" if name in logs else "old value\n")
        self.responses = [subprocess.CompletedProcess(["ssh"], 0, "rc=0\n", ""),
                          *[subprocess.CompletedProcess(["rsync"], 0, "", "") for _ in range(3)]]
        with mock.patch.object(store, "host_name", return_value="natedev"):
            self.assertEqual(sync.sync(), 0)
        _, append, replace, pull = self.commands
        self.assertIn("--append-verify", append)
        self.assertNotIn("--append-verify", replace)
        self.assertNotIn("--append-verify", pull)
        for command in (append, replace):
            self.assertIn("--stats", command)
            self.assertEqual(command[-1], "test-mac:.local/state/buildlog/")
            process = subprocess.Popen([*command[:-1], f"{destination}/"], stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True)
            output, errors = process.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, 0, output + errors)
            for name in logs:
                target = destination / name
                if command is append:
                    self.assertEqual(target.read_text(), "first\nsecond\n")
                    _ = target.write_text("keep\n")
                else:
                    self.assertEqual(target.read_text(), "keep\n")
            for name in replaced | excluded:
                expected = "new\n" if command is replace and name in replaced else "old value\n"
                self.assertEqual((destination / name).read_text(), expected, name)

    def test_failed_push_prints_stats_and_last_error_and_stops(self) -> None:
        folder = self.root / "natedev"
        folder.mkdir(parents=True)
        _ = (folder / "2026-12.jsonl").write_text("row\n")
        stats = "Number of files: 2\nLiteral data: 4 bytes\nTotal bytes sent: 42\nTotal bytes received: 12\n"
        self.responses = [subprocess.CompletedProcess(["ssh"], 0, "rc=0\n", ""),
                          subprocess.CompletedProcess(["rsync"], 255, stats, "earlier error\nlink closed\n")]
        output = StringIO()
        with mock.patch.object(store, "host_name", return_value="natedev"), redirect_stdout(output):
            self.assertEqual(sync.sync(), 1)
            self.assertTrue(sync.failed("pull", None))
        self.assertIn(stats, output.getvalue())
        self.assertIn("failed: link closed", output.getvalue())
        self.assertNotIn("earlier error", output.getvalue())
        self.assertIn("pull failed: timed out", output.getvalue())
        self.assertIs(self.status()["ok"], False)
        self.assertEqual(len(self.commands), 2)

    def test_ssh_255_is_peer_unavailable(self) -> None:
        self.responses = [subprocess.CompletedProcess(["ssh"], 255, stdout="", stderr="unreachable")]

        self.assertEqual(sync.sync(), 0)

        self.assertIs(self.status()["ok"], False)
        self.assertEqual(len(self.commands), 1)

    def test_health_refresh_precedes_transfer_in_the_existing_ssh_connection(self) -> None:
        pending = record.pending_steps_root() / "waiting-for-save.json"
        pending.parent.mkdir(parents=True, exist_ok=True)
        _ = pending.write_text("{}")
        self.responses = [
            subprocess.CompletedProcess(["ssh"], 0, stdout="rc=0\n", stderr=""),
            subprocess.CompletedProcess(["rsync"], 0, stdout="", stderr=""),
            subprocess.CompletedProcess(["rsync"], 0, stdout="", stderr=""),
        ]
        peer_refresh_returned = False

        def observe_transfer(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal peer_refresh_returned
            local_snapshot = health.snapshot_path("natedev")
            self.assertTrue(local_snapshot.is_file(), "local snapshot must precede SSH and transfer")
            snapshot = cast(dict[str, object], json.loads(local_snapshot.read_text()))
            self.assertEqual(snapshot["unfinished_records"], 1)
            if args[0] == "ssh":
                remote = args[-1]
                self.assertEqual(remote.count("health.py"), 1)
                self.assertIn("scripts/lib/py", remote)
                self.assertIn('echo "rc=$?"', remote)
                peer_refresh_returned = True
            else:
                self.assertTrue(peer_refresh_returned, "peer refresh must finish before rsync")
            return self.fake_run(args, **kwargs)

        with (
            mock.patch.object(store, "host_name", return_value="natedev"),
            mock.patch.object(subprocess, "run", side_effect=observe_transfer),
        ):
            self.assertEqual(sync.sync(), 0)
        self.assertEqual([command[0] for command in self.commands], ["ssh", "rsync", "rsync"])
        self.assertIn(str(self.root / "natedev"), self.commands[1])
        self.assertEqual(sum(command[0] == "ssh" for command in self.commands), 1)
        self.assertEqual(len(self.responses), 0)

    def test_pause_skips_peer_and_preserves_status_bytes(self) -> None:
        self.root.mkdir(parents=True)
        status_path = self.root / "sync.json"
        prior = b'{"ok": true, "last_ok": "2026-10-06T10:00:00Z"}\n'
        _ = status_path.write_bytes(prior)

        self.assertEqual(cli.main(["sync", "pause", "Mac hold"]), 0)
        pause = cast(dict[str, object], json.loads((self.root / "sync_paused.json").read_text()))
        self.assertEqual(pause["why"], "Mac hold")
        self.assertIsInstance(pause["since"], str)
        self.assertEqual(sync.sync(), 0)

        self.assertEqual(self.commands, [])
        self.assertEqual(status_path.read_bytes(), prior)

    def test_pause_waits_for_running_sync_to_write_status(self) -> None:
        waiting = threading.Event()
        returned = threading.Event()
        lines: list[str] = []
        status_at_return: list[dict[str, object]] = []

        def record_line(line: str) -> None:
            lines.append(line)
            if line == "buildlog sync: waiting for the running sync to finish":
                waiting.set()

        def pause_on_thread() -> None:
            _ = sync.pause("Mac hold")
            status_at_return.append(self.status())
            returned.set()

        worker = threading.Thread(target=pause_on_thread, daemon=True)

        def run_ssh(args: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            self.commands.append(args)
            worker.start()
            self.assertTrue(waiting.wait(test_hang_guard.TEST_HANG_GUARD_SECS))
            self.assertFalse(returned.is_set())
            return subprocess.CompletedProcess(args, 255, stdout="", stderr="unreachable")

        with (
            mock.patch.object(subprocess, "run", side_effect=run_ssh),
            mock.patch.object(sync, "print", record_line, create=True),
        ):
            self.assertEqual(sync.sync(), 0)
            worker.join(test_hang_guard.TEST_HANG_GUARD_SECS)

        self.assertFalse(worker.is_alive())
        self.assertTrue(returned.is_set())
        self.assertIs(status_at_return[0]["ok"], False)
        self.assertIn("buildlog sync: waiting for the running sync to finish", lines)
        self.assertTrue((self.root / "sync_paused.json").exists())

    def test_pause_without_running_sync_does_not_wait(self) -> None:
        lines: list[str] = []
        with mock.patch.object(sync, "print", lines.append, create=True):
            self.assertEqual(sync.pause("Mac hold"), 0)

        self.assertEqual(lines, ["buildlog sync: paused (Mac hold)"])
        self.assertTrue((self.root / "sync_paused.json").exists())

    def test_paused_sync_prints_local_time_with_zone(self) -> None:
        self.root.mkdir(parents=True)
        _ = (self.root / "sync_paused.json").write_text(
            json.dumps({"since": "2026-10-06T07:00:07.413+00:00", "why": "Mac hold"})
        )
        output = StringIO()
        self.addCleanup(time.tzset)
        with mock.patch.dict(os.environ, {"TZ": "America/New_York", "USER_ZONE": "America/New_York"}):
            time.tzset()
            with redirect_stdout(output):
                self.assertEqual(sync.sync(), 0)

        self.assertIn("paused since", output.getvalue())
        self.assertIn("03:00 EDT (Mac hold)", output.getvalue())
        self.assertNotIn("2026-10-06T07:00:07.413+00:00", output.getvalue())
        self.assertEqual(self.commands, [])

    def test_hourly_still_polls_ci_while_sync_is_paused(self) -> None:
        self.assertEqual(cli.main(["sync", "pause", "Mac hold"]), 0)
        with (
            mock.patch.object(sample, "sccache_sample", return_value=0) as cache,
            mock.patch.object(ci, "ci", return_value=0) as poll,
            mock.patch.object(cli, "screenshot_hourly", return_value=0) as screenshots,
            mock.patch.object(cli, "aws_snapshot", return_value=0) as snapshot,
            mock.patch.object(cli, "aws_page", return_value=0) as page,
            mock.patch.object(rust_release, "check_release", return_value=0) as release,
            mock.patch.object(index, "update", return_value=0),
        ):
            self.assertEqual(cli.hourly(), 0)

        cache.assert_called_once_with()
        poll.assert_called_once_with()
        screenshots.assert_called_once_with()
        release.assert_called_once_with()
        snapshot.assert_called_once_with()
        page.assert_called_once_with()
        self.assertEqual(self.commands, [])

    def test_hourly_runs_vault_in_order_and_continues_after_each_job_failure(self) -> None:
        jobs = ((sample, "sccache_sample", "sccache"), (sync, "sync", "sync"), (vault_pull, "vault", "vault"),
                (ci, "ci", "ci"), (cli, "screenshot_hourly", "screenshot"),
                (rust_release, "check_release", "rust release"), (cli, "aws_snapshot", "AWS snapshot"),
                (cli, "aws_page", "AWS page"), (index, "update", "index"))
        expected = [name for _, _, name in jobs]
        for failed in expected:
            for raises in (False, True):
                with self.subTest(failed=failed, raises=raises):
                    calls: list[str] = []

                    def job(name: str) -> int:
                        calls.append(name)
                        if name == failed:
                            if raises:
                                raise OSError(f"{name} unavailable")
                            return 1
                        return 0

                    with ExitStack() as patches:
                        for module, attribute, name in jobs:
                            _ = patches.enter_context(mock.patch.object(
                                module, attribute, side_effect=partial(job, name)))
                        with redirect_stdout(StringIO()):
                            result = cli.hourly()
                    self.assertEqual(calls, expected)
                    # index.update returns a row count, unlike the job exit statuses.
                    self.assertEqual(result, 0 if failed == "index" and not raises else 1)

    def test_aws_snapshot_uses_the_installed_settings_and_state_directory(self) -> None:
        from scripts.aws_target import aws_target
        from scripts.build_targets import target_config
        from scripts.lib import conf

        folder = self.root / "aws"
        with (mock.patch.object(target_config, "ssh_target_state_directory", return_value=folder) as state,
              mock.patch.object(aws_target, "hourly", return_value=1) as read):
            self.assertEqual(cli.aws_snapshot(), 1)
        state.assert_called_once_with("aws")
        read.assert_called_once_with(conf.path("aws_target"), folder, allow_aws_unavailable=True)

    def test_aws_page_publishes_from_the_installed_settings_and_state_directory(self) -> None:
        from scripts.alerts import aws_reads
        from scripts.aws_target import aws_page
        from scripts.aws_target.aws_cli import AwsCli
        from scripts.build_targets import target_config
        from scripts.lib import conf

        folder = self.root / "aws"
        settings = conf.path("aws_target")
        with (mock.patch.object(target_config, "ssh_target_state_directory", return_value=folder) as state,
              mock.patch.object(aws_page, "output_folder", return_value=self.root / "page"),
              mock.patch.object(aws_page, "publish", return_value=self.root / "page" / aws_page.PAGE_NAME) as publish):
            self.assertEqual(cli.aws_page(), 0)
        state.assert_called_once_with("aws")
        publish.assert_called_once()
        self.assertEqual(publish.call_args.args[::2], (folder, self.root / "page"))
        kwargs = cast(dict[str, object], publish.call_args.kwargs)
        image_api = kwargs["image_api"]
        assert isinstance(image_api, AwsCli)
        self.assertEqual(image_api.profile, conf.read(settings).text("credentials_profile"))
        self.assertEqual(kwargs, {"settings_path": settings, "image_api": image_api, "force_image_read": False,
                                  "notice_sender": aws_reads.send_notice})

    def test_screenshot_hourly_invokes_report_hourly_once(self) -> None:
        commands: list[tuple[list[str], bool, int]] = []

        def fake_run(args: list[str], *, check: bool, timeout: int) -> subprocess.CompletedProcess[str]:
            commands.append((args, check, timeout))
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        with mock.patch.object(subprocess, "run", side_effect=fake_run):
            self.assertEqual(cli.screenshot_hourly(), 0)
        self.assertEqual(len(commands), 1)
        command, check, timeout = commands[0]
        self.assertEqual(command[-1], "hourly")
        self.assertTrue(command[-2].endswith("scripts/shot_report/shot_report.py"))
        self.assertFalse(check)
        self.assertEqual(timeout, cli.SCREENSHOT_HOURLY_TIMEOUT_SECONDS)

    def test_screenshot_hourly_timeout_leaves_five_minutes_after_mac_read(self) -> None:
        module_path = Path(cli.__file__).resolve().parents[1] / "shot_report" / "shot_report.py"
        spec = importlib.util.spec_from_file_location("shot_report_timeout_contract", module_path)
        if spec is None or spec.loader is None:
            self.fail(f"could not load {module_path}")
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {spec.name: module}):
            spec.loader.exec_module(module)

        mac_timeout = cast(int, getattr(module, "MAC_SSH_TIMEOUT_SECONDS"))
        self.assertGreaterEqual(cli.SCREENSHOT_HOURLY_TIMEOUT_SECONDS - mac_timeout, 300)

    def test_resume_removes_pause_and_next_sync_contacts_peer(self) -> None:
        self.assertEqual(cli.main(["sync", "pause", "Mac hold"]), 0)
        self.assertEqual(cli.main(["sync", "resume"]), 0)
        self.assertFalse((self.root / "sync_paused.json").exists())
        self.responses = [subprocess.CompletedProcess(["ssh"], 255, stdout="", stderr="unreachable")]

        self.assertEqual(sync.sync(), 0)

        self.assertEqual(len(self.commands), 1)


if __name__ == "__main__":
    _ = unittest.main()
