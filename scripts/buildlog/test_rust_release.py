"""Release checks with all external effects replaced by local fixtures."""

from __future__ import annotations

import io
import json
import os
import shlex
import socket
import subprocess
import tempfile
import time
import unittest
from collections.abc import Callable
from datetime import datetime
from contextlib import ExitStack, redirect_stderr
from pathlib import Path
from typing import cast, final, override
from scripts.message import send_budget, session_send
from unittest import mock

from scripts.buildlog import rust_release
from scripts.production import session_staff
from scripts.lib import build_folders, cargo_output, finished_output, scratch
from scripts.lib.cargo_output_test_support import fake_cargo_output_roots
from scripts.lib.build_copies_test_support import private_copy_config
from scripts.lint.memory_test_support import write_config_fixture
from scripts.notify import review
from scripts.notify.push_texts import RenderedPush, render, user_send_argv
from scripts.notify.user_action import ActionRequired
from scripts.buildlog.test_index import point_root_at


def channel(version: str = "1.100.0", day: str = "2026-11-12") -> bytes:
    return f'date = "{day}"\n[pkg.rust]\nversion = "{version} (abcdef 2026-11-12)"\n'.encode()


def compiler_message(package: str, level: str, code: str, line: int) -> str:
    return json.dumps({
        "reason": "compiler-message",
        "package_id": package,
        "message": {
            "level": level,
            "code": {"code": code},
            "spans": [{"file_name": "src/lib.rs", "line_start": line, "column_start": 1, "is_primary": True}],
        },
    })


@final
class FakeRunner:
    def __init__(self, clone: Path, *, fail: str = "", timeout: str = "", diagnostics: str = "", clippy_exit: int = 0, killed: str = "", kill_status: int = 137, kill_output: str = "") -> None:
        self.clone = clone
        self.cache = clone / "target"
        self.stale_outputs: list[bool] = []
        self.fail = fail
        self.timeout = timeout
        self.diagnostics = diagnostics
        self.clippy_exit = clippy_exit
        self.killed = killed
        self.kill_status = kill_status
        self.kill_output = kill_output
        self.calls: list[tuple[list[str], Path | None, dict[str, str], int]] = []

    def __call__(self, args: list[str], cwd: Path | None, env: dict[str, str], timeout: int) -> subprocess.CompletedProcess[str]:
        self.calls.append((args, cwd, env, timeout))
        step = "toolchain" if args[0] == "rustup" else "clone" if args[:2] == ["git", "clone"] else "revision" if "rev-parse" in args else "checkout" if "checkout" in args else "clippy" if args[0] == "nix" else "cargo-mend"
        if step == "clippy":
            assert cwd is not None
            self.clone = cwd
            self.cache = (cwd / "target").resolve()
            self.stale_outputs.append((cwd / "stale-output").exists())
            _ = (cwd / "stale-output").write_text("old source")
            target = Path(env["CARGO_TARGET_DIR"])
            target.mkdir(parents=True, exist_ok=True)
            _ = (target / "output").write_bytes(b"clippy")
        if step == "cargo-mend":
            target = Path(env["CARGO_TARGET_DIR"])
            target.mkdir(parents=True, exist_ok=True)
            _ = (target / "output").write_bytes(b"mend")
            root = Path(args[args.index("--root") + 1]) / "bin"
            root.mkdir(parents=True, exist_ok=True)
            _ = (root / "cargo-mend").write_bytes(b"installed")
        if step == self.timeout:
            raise subprocess.TimeoutExpired(args, timeout)
        if step == self.fail:
            return subprocess.CompletedProcess(args, 1, "", f"error: {step} broke\n")
        if step == self.killed:
            return subprocess.CompletedProcess(args, self.kill_status, "", self.kill_output)
        output = subprocess.run(["git", "-C", str(rust_release.HANA), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout if step == "revision" else self.diagnostics if step == "clippy" else ""
        return subprocess.CompletedProcess(args, self.clippy_exit if step == "clippy" else 0, output, "")


class RustReleaseTests(unittest.TestCase):
    root: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    scratch: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    config: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        private = private_copy_config(Path(temporary))
        self.enterContext(mock.patch.dict(os.environ, private.environment))
        self.root = Path(temporary) / "buildlog"
        self.scratch = Path(temporary) / "scratch"
        self.scratch.mkdir()
        self.config = Path(private.environment["CONF_DIR"]) / "lint.conf"
        _ = write_config_fixture(self.config, "# range: 0..\nsweep_free_floor_gib=500\n"
                                 + "sweep_free_floor_gib.natedev=500\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"TMPDIR": str(self.scratch)})))
        point_root_at(self, self.root)
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.scratch)}))
        source = self.scratch / "hana"
        source.mkdir()
        for arguments in (("init", "-q"), ("config", "user.name", "Trial tests"),
                          ("config", "user.email", "trial@example.invalid"),
                          ("remote", "add", "origin", (self.scratch / "origin/hana.git").as_uri())):
            _ = subprocess.run(["git", "-C", str(source), *arguments], check=True, capture_output=True)
        _ = (source / ".gitignore").write_text("/target/\n/mend-target/\n/mend-root/\n")
        _ = (source / "Cargo.toml").write_text("[workspace]\n")
        _ = subprocess.run(["git", "-C", str(source), "add", "."], check=True, capture_output=True)
        _ = subprocess.run(["git", "-C", str(source), "commit", "-qm", "trial source"], check=True, capture_output=True)
        _ = self.enterContext(mock.patch.object(rust_release, "HANA", source))
        document = source / "hana-production.md"
        _ = document.write_text("# Production\n")
        _ = self.enterContext(mock.patch.object(session_staff, "local_showrunner_document",
                                                return_value=document))
        _ = subprocess.run(["git", "-C", str(source), "branch", "-m", "trial-source"],
                           check=True, capture_output=True)
        _ = self.enterContext(fake_cargo_output_roots(
            cargo_output.CargoOutputRoots(source, source / "target", source / "target"), children=True))


    def test_free_space_checks_each_output_filesystem_once(self) -> None:
        checkout = self.scratch / "checkout"
        checkout.mkdir()
        external = self.scratch / "external-drive"
        external.mkdir()
        roots = cargo_output.CargoOutputRoots(checkout, checkout / "target", external)
        real_stat = Path.stat
        probes: list[Path] = []
        def device_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            value = real_stat(path, follow_symlinks=follow_symlinks)
            fields = list(value)
            if path == external:
                fields[2] = value.st_dev + 1
            return os.stat_result(fields)
        def space(path: Path) -> os.statvfs_result:
            probes.append(path)
            return os.statvfs_result((1, 1, 0, 0, 30 * rust_release.GIB if path == external else 90 * rust_release.GIB,
                                     0, 0, 0, 0, 0))
        with (mock.patch.object(rust_release, "HANA", checkout),
              mock.patch.object(Path, "home", return_value=self.scratch),
              mock.patch.object(Path, "stat", device_stat),
              mock.patch.object(os, "statvfs", side_effect=space),
              mock.patch.object(cargo_output, "read_cargo_output_roots", return_value=roots)):
            self.assertEqual(rust_release.free_space_gib(), 30)
        self.assertEqual(len(probes), 2)
        self.assertIn(external, probes)

    def test_trial_sizes_count_external_output_once_and_keep_mend_separate(self) -> None:
        clone = self.scratch / "trial"
        (clone / "target" / "debug").mkdir(parents=True)
        external = self.scratch / "external"
        external.mkdir()
        (clone / "target/mend-target").mkdir()
        _ = (clone / "target/debug/artifact").write_bytes(b"a" * 5)
        _ = (external / "intermediate").write_bytes(b"b" * 7)
        _ = (clone / "target/mend-target/output").write_bytes(b"c" * 3)
        roots = cargo_output.CargoOutputRoots(clone, clone / "target", external)
        saved = (scratch.SavedCargoOutput(roots, ()),)
        with mock.patch.object(scratch, "save_cargo_outputs", return_value=saved):
            artifact, mend = rust_release.trial_output_gib(clone)
        self.assertEqual(artifact, 12 / rust_release.GIB)
        self.assertEqual(mend, 3 / rust_release.GIB)
        contained = cargo_output.CargoOutputRoots(clone, clone / "target", clone / "target/debug")
        with mock.patch.object(scratch, "save_cargo_outputs", return_value=(scratch.SavedCargoOutput(contained, ()),)):
            self.assertEqual(rust_release.trial_output_gib(clone)[0], 5 / rust_release.GIB)

    def invoke(
        self,
        *,
        pin: str | None = "1.99.0",
        at: datetime | None = None,
        version: str = "1.100.0",
        free: float = 600,
        held: bool = False,
        building: bool = False,
        runner: rust_release.RunCommand | None = None,
        held_check: Callable[[], bool] | None = None,
        texts: list[tuple[str, str]] | None = None,
        fetches: list[str] | None = None,
        fetch_channel: Callable[[], bytes] | None = None,
    ) -> int:
        def fetch() -> bytes:
            if fetches is not None:
                fetches.append(version)
            return channel(version)

        def send(push: RenderedPush) -> bool:
            if texts is not None:
                texts.append((push.title, push.message))
            return True

        def no_run(args: list[str], cwd: Path | None, env: dict[str, str], timeout: int) -> subprocess.CompletedProcess[str]:
            _ = (cwd, env, timeout)
            self.fail(f"unexpected subprocess: {args}")

        return rust_release.check_release(
            fetch_channel=fetch_channel or fetch,
            read_pin=lambda: pin,
            run_command=runner or no_run,
            now=lambda: at or datetime(2026, 11, 12, 3),
            free_gib=lambda: free,
            held=held_check or (lambda: held),
            building=lambda: building,
            send_text=send,
        )

    def test_no_pin_is_silent_without_fetch_or_text(self) -> None:
        fetches: list[str] = []
        texts: list[tuple[str, str]] = []
        self.assertEqual(0, self.invoke(pin=None, fetches=fetches, texts=texts))
        self.assertEqual([], fetches)
        self.assertEqual([], texts)
        self.assertFalse(rust_release.state_path().exists())

    def test_same_version_is_silent(self) -> None:
        texts: list[tuple[str, str]] = []
        self.assertEqual(0, self.invoke(pin="1.100.0", texts=texts))
        self.assertEqual([], texts)
        self.assertEqual([], rust_release.report_line())

    def test_compiler_upgrade_is_recommended_only_when_both_checks_pass(self) -> None:
        trial: rust_release.TrialFinished = {"status": "finished", "version": "1.100.0", "warnings": 0,
            "warning_crates": 1, "errors": 0, "error_crates": 0, "mend_builds": True,
            "target_gib": 1, "mend_target_gib": 1}
        self.assertEqual(rust_release.release_push("1.100.0", "1.99.0", trial).id, "rust.passed")
        trial["errors"] = 1
        self.assertEqual(rust_release.release_push("1.100.0", "1.99.0", trial).id, "rust.errors")
        trial["errors"] = 0
        trial["mend_builds"] = False
        self.assertEqual(rust_release.release_push("1.100.0", "1.99.0", trial).id, "rust.repair_failed")

    def test_release_text_uses_user_send_and_only_success_returns_true(self) -> None:
        sender = self.scratch / "scripts/message/send.py"
        sender.parent.mkdir(parents=True)
        _ = sender.write_text(
            "import os\nraise SystemExit(int(os.environ['RELEASE_SEND_EXIT']))\n",
            encoding="utf-8",
        )
        push = render("rust.passed", version="1.100.0", pin="1.99.0")
        command = user_send_argv(push)
        command[1] = str(sender)
        real_run = subprocess.run
        with (mock.patch.object(session_send, "SEND_SCRIPT", sender),
              mock.patch.object(review, "user_send_seconds", return_value=85),
              mock.patch.object(subprocess, "run", wraps=real_run) as run,
              mock.patch.dict(os.environ, {"RELEASE_SEND_EXIT": "0"})):
            self.assertTrue(rust_release.send_release_text(render("rust.passed", version="1.100.0", pin="1.99.0")))
            self.assertEqual(run.call_args.args[0], command)
            self.assertEqual(run.call_args.kwargs["timeout"], send_budget.user_seconds(review.user_send_seconds()))
        with (mock.patch.object(session_send, "SEND_SCRIPT", sender),
              mock.patch.object(review, "user_send_seconds", return_value=85),
              mock.patch.dict(os.environ, {"RELEASE_SEND_EXIT": "3"})):
            self.assertFalse(rust_release.send_release_text(render("rust.passed", version="1.100.0", pin="1.99.0")))

    def test_every_compiler_decision_names_the_claude_session_that_takes_the_reply(self) -> None:
        wait = "In the hana session, reply wait (recommended) or upgrade."
        upgrade = "In the hana session, reply upgrade (recommended) or wait."
        for version, errors, warnings, mend_builds, title, action in (
            ("1.100.0", 0, 0, True, "Hana passes on Rust 1.100.0", upgrade),
            ("1.100.0", 0, 2, True, "Rust 1.100.0 adds 2 warnings to Hana", wait),
            ("1.100.0", 0, 1, True, "Rust 1.100.0 adds 1 warning to Hana", wait),
            ("1.100.0", 1, 2, True, "Rust 1.100.0 fails Hana's check: 1 error", wait),
            ("1.100.0", 14, 2, True, "Rust 1.100.0 fails Hana's check: 14 errors", wait),
            ("100.100.100", 14, 2, True, "Rust 100.100.100: 14 errors in Hana", wait),
            ("1.100.0", 0, 0, False, "Rust 1.100.0 breaks the build repair tool", wait),
            ("100.100.100", 0, 0, False, "Rust 100.100.100 breaks build repair", wait),
        ):
            trial: rust_release.TrialFinished = {"status": "finished", "version": version, "warnings": warnings,
                "warning_crates": 1, "errors": errors, "error_crates": 1, "mend_builds": mend_builds,
                "target_gib": 1, "mend_target_gib": 1}
            with self.subTest(version=version, errors=errors, warnings=warnings, mend_builds=mend_builds):
                push = rust_release.release_push(version, "1.99.0", trial)
                self.assertEqual(push.action, ActionRequired(action))
                self.assertEqual(push.title, title)
                self.assertEqual(push.body, "")

    def test_release_send_wait_includes_the_configured_review_limit(self) -> None:
        _ = write_config_fixture(self.config.with_name("notify.conf"), "review_timeout_seconds=90\n")
        done = subprocess.CompletedProcess(["send.py"], 0, "SENT: to the user", "")
        with mock.patch.object(subprocess, "run", return_value=done) as run:
            self.assertTrue(rust_release.send_release_text(render("rust.passed", version="1.100.0", pin="1.99.0")))
            self.assertEqual(run.call_args.kwargs["timeout"], send_budget.user_seconds(review.user_send_seconds()))

    def test_newer_stable_is_fetched_once_per_local_day(self) -> None:
        fetches: list[str] = []
        self.assertEqual(0, self.invoke(at=datetime(2026, 11, 12, 12), fetches=fetches))
        self.assertEqual(0, self.invoke(at=datetime(2026, 11, 12, 13), fetches=fetches))
        self.assertEqual(["1.100.0"], fetches)
        state = rust_release.read_state()
        self.assertIsNotNone(state)
        assert state is not None
        self.assertEqual("2026-11-12", state["check_day"])
        self.assertEqual("1.100.0", state["stable_version"])
        self.assertEqual("2026-11-12", state["release_date"])
        self.assertEqual(0, self.invoke(at=datetime(2026, 11, 13, 12), fetches=fetches))
        self.assertEqual(["1.100.0", "1.100.0"], fetches)

    def test_failed_channel_fetch_records_error_and_retries_next_hour(self) -> None:
        attempts = 0

        def fetch() -> bytes:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("channel unavailable")
            return channel()

        def no_run(args: list[str], cwd: Path | None, env: dict[str, str], timeout: int) -> subprocess.CompletedProcess[str]:
            _ = (cwd, env, timeout)
            self.fail(f"unexpected subprocess: {args}")

        for hour, expected in ((12, 1), (13, 0)):
            self.assertEqual(expected, rust_release.check_release(
                fetch_channel=fetch, read_pin=lambda: "1.99.0", run_command=no_run,
                now=lambda hour=hour: datetime(2026, 11, 12, hour), free_gib=lambda: 600,
                held=lambda: False, building=lambda: False, send_text=lambda push: True,
            ))
        self.assertEqual(2, attempts)
        self.assertIn("channel unavailable", (self.root / "errors.log").read_text())

    def test_pin_disappearing_after_pending_release_hides_report_line(self) -> None:
        self.assertEqual(0, self.invoke(at=datetime(2026, 11, 12, 12)))
        self.assertEqual(1, len(rust_release.report_line()))
        self.assertEqual(0, self.invoke(pin=None, at=datetime(2026, 11, 12, 13)))
        self.assertEqual([], rust_release.report_line())

    def test_unfinished_trial_is_logged_without_consuming_the_upgrade_notice(self) -> None:
        texts: list[tuple[str, str]] = []
        self.assertEqual(0, self.invoke(held=True, texts=texts))
        self.assertEqual(0, self.invoke(held=True, texts=texts))
        self.assertEqual(texts, [])
        state = rust_release.read_state()
        assert state is not None
        self.assertEqual("waiting", state["trial"]["status"])
        self.assertFalse(state["text_sent"])

    def test_existing_cargo_build_waits_with_reason(self) -> None:
        self.assertEqual(0, self.invoke(building=True))
        state = rust_release.read_state()
        assert state is not None
        assert state["trial"]["status"] == "waiting"
        self.assertEqual("cargo build active", state["trial"]["reason"])

    def test_low_disk_waits_with_floor_plus_headroom(self) -> None:
        self.assertEqual(0, self.invoke(free=513))
        state = rust_release.read_state()
        assert state is not None
        assert state["trial"]["status"] == "waiting"
        self.assertEqual("513 GiB free, needs 550", state["trial"]["reason"])

    def test_host_floor_applies_only_to_its_host(self) -> None:
        config = self.scratch / "host-config"
        _ = write_config_fixture(config / "lint.conf", "# range: 0..\nsweep_free_floor_gib.fixture=500\n")
        with mock.patch.dict(os.environ, {"CONF_DIR": str(config)}):
            for host, reason in (("fixture.example", "49 GiB free, needs 550"),
                                 ("another-host", "49 GiB free, needs 50")):
                with self.subTest(host=host), mock.patch.object(socket, "gethostname", return_value=host):
                    self.assertEqual(rust_release.waiting_reason(lambda: False, lambda: False, lambda: 49), reason)

    def test_before_quiet_hours_waits_and_sends_no_text(self) -> None:
        texts: list[tuple[str, str]] = []
        self.assertEqual(0, self.invoke(at=datetime(2026, 11, 12, 1), texts=texts))
        self.assertEqual([], texts)
        state = rust_release.read_state()
        assert state is not None
        assert state["trial"]["status"] == "waiting"
        self.assertEqual("awaiting quiet hours", state["trial"]["reason"])

    def test_diagnostic_counts_deduplicate_targets_and_count_crates(self) -> None:
        lines = [
            compiler_message("alpha", "warning", "unused", 1),
            compiler_message("alpha", "warning", "unused", 1),
            compiler_message("alpha", "warning", "dead_code", 4),
            compiler_message("beta", "warning", "unused", 1),
            compiler_message("beta", "error", "E001", 8),
            '{"reason":"build-script-executed"}',
            "not json",
        ]
        self.assertEqual((3, 2, 1, 1), rust_release.diagnostic_counts("\n".join(lines)))

    def test_compiler_message_json_error_uses_first_rendered_line(self) -> None:
        diagnostic = json.dumps({
            "reason": "compiler-message",
            "message": {
                "level": "error",
                "message": "fallback message",
                "rendered": "error[E0554]: feature may not be used\n  --> src/lib.rs:1:1\n",
            },
        })
        result = subprocess.CompletedProcess(["nix", "develop"], 1, diagnostic + "\n", "")
        self.assertEqual("error[E0554]: feature may not be used", rust_release.first_error(result))

    def test_finished_trial_records_counts_sizes_and_one_result_text(self) -> None:
        diagnostics = "\n".join([
            compiler_message("alpha", "warning", "unused", 1),
            compiler_message("alpha", "warning", "unused", 1),
            compiler_message("beta", "warning", "dead_code", 2),
            compiler_message("beta", "error", "E001", 3),
        ])
        clone = self.scratch / "worktrees/gates/hana/toolchain-trial-gate"
        runner = FakeRunner(clone, diagnostics=diagnostics)
        texts: list[tuple[str, str]] = []
        self.assertEqual(0, self.invoke(runner=runner, texts=texts))
        state = rust_release.read_state()
        assert state is not None
        trial = state["trial"]
        assert trial["status"] == "finished"
        self.assertEqual((2, 2, 1, 1), (trial["warnings"], trial["warning_crates"], trial["errors"], trial["error_crates"]))
        self.assertTrue(trial["mend_builds"])
        self.assertGreater(trial["target_gib"], 0)
        self.assertGreater(trial["mend_target_gib"], 0)
        self.assertTrue(runner.clone.exists())
        self.assertEqual(build_folders.build_folder_state(runner.clone), "free")
        self.assertTrue(runner.cache.is_dir())
        self.assertEqual(["rustup", "git", "nix", "cargo"], [args[0] for args, _, _, _ in runner.calls])
        clippy = next(call for call in runner.calls if call[0][0] == "nix")
        self.assertEqual(runner.clone, clippy[1])
        self.assertEqual(7200, clippy[3])
        self.assertEqual("0", clippy[2]["CARGO_INCREMENTAL"])
        self.assertEqual("-C link-arg=-fuse-ld=mold -C target-cpu=x86-64-v3", clippy[2]["CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS"])
        mend = runner.calls[-1]
        self.assertEqual("1", mend[2]["RUSTC_BOOTSTRAP"])
        self.assertEqual(str(runner.clone / "target/mend-target"), mend[2]["CARGO_TARGET_DIR"])
        self.assertEqual(str(runner.clone / "target/mend-target/intermediates"), mend[2]["CARGO_BUILD_BUILD_DIR"])
        self.assertEqual(texts, [("Rust 1.100.0 fails Hana's check: 1 error",
                                  "Action: In the hana session, reply wait (recommended) or upgrade.")])

    def test_trial_removes_mend_outputs_and_keeps_clippy_cache(self) -> None:
        clone = self.scratch / "unused-checkout"
        for outcome, status in (("success", "finished"), ("failure", "finished"),
                                ("timeout", "failed"), ("killed", "waiting")):
            with self.subTest(outcome=outcome):
                runner = FakeRunner(clone, fail="cargo-mend" if outcome == "failure" else "",
                                    timeout="cargo-mend" if outcome == "timeout" else "",
                                    killed="cargo-mend" if outcome == "killed" else "")
                trial = rust_release.trial_release("1.100.0", runner, lambda: False)
                self.assertEqual(trial["status"], status)
                if trial["status"] != "waiting":
                    self.assertGreater(trial["mend_target_gib"], 0)
                mend = runner.calls[-1]
                root = Path(mend[0][mend[0].index("--root") + 1])
                self.assertEqual(root, runner.clone / "target/mend-root")
                self.assertTrue(runner.clone.exists())
                self.assertEqual(build_folders.build_folder_state(runner.clone), "free")
                cache = runner.cache
                self.assertEqual((cache / "output").read_bytes(), b"clippy")
                self.assertIn(scratch.CARGO_TAG_LINE, (cache / scratch.CACHE_TAG).read_text())
                self.assertTrue((cache / scratch.USE_STAMP).is_file())
                names = {"mend-root", "mend-target"}
                self.assertTrue(names.isdisjoint(entry.name for entry in cache.iterdir()))
                self.assertTrue(names.isdisjoint(finished_output.unknown_output_names(cache)))

    def test_clippy_failure_removes_old_mend_folders_and_preserves_links(self) -> None:
        runner = FakeRunner(self.scratch / "unused-checkout", fail="clippy")
        _ = rust_release.trial_release("1.100.0", runner, lambda: False)
        target = runner.cache / "mend-target"
        root = runner.cache / "mend-root"
        for folder in (target, root):
            folder.mkdir()
            _ = (folder / "old").write_text("previous trial")
        trial = rust_release.trial_release("1.100.0", runner, lambda: False)
        self.assertEqual(trial["status"], "failed")
        self.assertTrue({target, root}.isdisjoint(runner.cache.iterdir()))

        outside = self.scratch / "outside"
        outside.mkdir()
        _ = (outside / "saved").write_text("keep")
        root.symlink_to(outside)
        _ = target.write_text("file")
        checkout = runner.clone
        trial = rust_release.trial_release("1.100.0", runner, lambda: False)
        assert trial["status"] == "failed"
        self.assertEqual(trial["step"], "clippy")
        self.assertEqual(runner.clone, checkout)
        self.assertEqual(root.readlink(), outside)
        self.assertEqual((outside / "saved").read_text(), "keep")
        self.assertEqual(target.read_text(), "file")

    def test_mend_removal_error_keeps_clippy_failure(self) -> None:
        runner = FakeRunner(self.scratch / "unused-checkout", fail="clippy")
        _ = rust_release.trial_release("1.100.0", runner, lambda: False)
        target = runner.cache / "mend-target"
        target.mkdir()
        _ = (target / "old").write_text("previous trial")
        root = runner.cache / "mend-root"
        root.mkdir()
        outputs = cargo_output.CargoOutputRoots(runner.clone, runner.cache, runner.cache)
        target.chmod(0o555)
        try:
            with fake_cargo_output_roots(outputs), redirect_stderr(io.StringIO()) as errors:
                trial = rust_release.trial_release("1.100.0", runner, lambda: False)
            self.assertNotIn(root, runner.cache.iterdir())
            root.mkdir()
            with fake_cargo_output_roots(outputs), open(os.devnull) as read_only, redirect_stderr(read_only):
                retry = rust_release.trial_release("1.100.0", runner, lambda: False)
            self.assertEqual(retry, trial)
        finally:
            target.chmod(0o755)
        assert trial["status"] == "failed"
        self.assertEqual((trial["step"], trial["reason"]), ("clippy", "error: clippy broke"))
        self.assertNotIn(root, runner.cache.iterdir())
        line, = errors.getvalue().splitlines()
        self.assertIn(str(target), line)
        self.assertIn("Permission denied", line)

    def test_next_trial_resets_sources_and_keeps_its_build_cache(self) -> None:
        fake = FakeRunner(self.scratch / "unused-checkout")
        self.assertEqual(0, self.invoke(runner=fake))
        first = fake.clone
        cache = fake.cache
        self.assertTrue(first.exists())
        self.assertEqual(build_folders.build_folder_state(first), "free")
        _ = (cache / "warm").write_text("retained")
        rust_release.state_path().unlink()
        self.assertEqual(0, self.invoke(runner=fake))
        self.assertEqual(fake.clone, first)
        self.assertEqual(fake.stale_outputs, [False, False])
        self.assertTrue(fake.clone.exists())
        self.assertEqual(build_folders.build_folder_state(fake.clone), "free")
        self.assertEqual(fake.cache, cache)
        self.assertEqual((cache / "warm").read_text(), "retained")
        state = rust_release.read_state()
        assert state is not None
        self.assertEqual("finished", state["trial"]["status"])

    def test_mend_nonzero_finishes_and_text_says_does_not_build(self) -> None:
        clone = self.scratch / "worktrees/gates/hana/toolchain-trial-gate"
        runner = FakeRunner(clone, fail="cargo-mend")
        texts: list[tuple[str, str]] = []
        self.assertEqual(0, self.invoke(runner=runner, texts=texts))
        state = rust_release.read_state()
        assert state is not None
        trial = state["trial"]
        assert trial["status"] == "finished"
        self.assertFalse(trial["mend_builds"])
        self.assertTrue(runner.clone.exists())
        self.assertEqual(build_folders.build_folder_state(runner.clone), "free")
        self.assertTrue(runner.cache.is_dir())
        self.assertEqual(texts, [("Rust 1.100.0 breaks the build repair tool",
                                  "Action: In the hana session, reply wait (recommended) or upgrade.")])

    def test_failed_clippy_step_records_first_error_and_is_not_retried(self) -> None:
        clone = self.scratch / "worktrees/gates/hana/toolchain-trial-gate"
        runner = FakeRunner(clone, fail="clippy")
        self.assertEqual(0, self.invoke(runner=runner))
        state = rust_release.read_state()
        assert state is not None
        trial = state["trial"]
        assert trial["status"] == "failed"
        self.assertEqual(("clippy", "error: clippy broke"), (trial["step"], trial["reason"]))
        self.assertTrue(runner.clone.exists())
        self.assertEqual(build_folders.build_folder_state(runner.clone), "free")
        self.assertTrue(runner.cache.is_dir())
        calls = len(runner.calls)
        self.assertEqual(0, self.invoke(runner=runner))
        self.assertEqual(calls, len(runner.calls))

    def test_killed_trial_waits_and_retries_next_night(self) -> None:
        clone = self.scratch / "worktrees/gates/hana/toolchain-trial-gate"
        for status, output in ((137, ""), (1, "process failed: signal: 9\n"), (1, "process failed: signal 15\n"), (143, "")):
            with self.subTest(status=status, output=output):
                rust_release.state_path().unlink(missing_ok=True)
                killed = FakeRunner(clone, killed="clippy", kill_status=status, kill_output=output)
                self.assertEqual(0, self.invoke(runner=killed))
                state = rust_release.read_state()
                assert state is not None
                self.assertEqual("waiting", state["trial"]["status"])
                self.assertTrue(killed.clone.exists())
                self.assertEqual(build_folders.build_folder_state(killed.clone), "free")
                self.assertTrue(killed.cache.is_dir())
                retry = FakeRunner(clone)
                self.assertEqual(0, self.invoke(at=datetime(2026, 11, 13, 3), runner=retry))
                state = rust_release.read_state()
                assert state is not None
                self.assertEqual("finished", state["trial"]["status"])
                self.assertEqual("cargo", retry.calls[-1][0][0])

    def test_hold_arriving_mid_trial_leaves_pending_before_checkout(self) -> None:
        clone = self.scratch / "worktrees/gates/hana/toolchain-trial-gate"
        runner = FakeRunner(clone)
        checks = 0

        def held() -> bool:
            nonlocal checks
            checks += 1
            return checks >= 5

        self.assertEqual(0, self.invoke(runner=runner, held_check=held))
        state = rust_release.read_state()
        assert state is not None
        trial = state["trial"]
        assert trial["status"] == "waiting"
        self.assertEqual("build hold active", trial["reason"])
        self.assertFalse(clone.exists())
        self.assertEqual(["rustup", "git"], [args[0] for args, _, _, _ in runner.calls])

    def test_timeout_releases_checkout_and_records_failed_step(self) -> None:
        clone = self.scratch / "worktrees/gates/hana/toolchain-trial-gate"
        runner = FakeRunner(clone, timeout="clippy")
        self.assertEqual(0, self.invoke(runner=runner))
        state = rust_release.read_state()
        assert state is not None
        trial = state["trial"]
        assert trial["status"] == "failed"
        self.assertEqual("clippy", trial["step"])
        self.assertGreater(trial["target_gib"], 0)
        self.assertTrue(runner.clone.exists())
        self.assertEqual(build_folders.build_folder_state(runner.clone), "free")
        self.assertTrue(runner.cache.is_dir())

    def test_waiting_text_is_not_repeated_after_later_trial_or_new_day(self) -> None:
        texts: list[tuple[str, str]] = []
        self.assertEqual(0, self.invoke(held=True, texts=texts))
        runner = FakeRunner(self.scratch / "worktrees/gates/hana/toolchain-trial-gate")
        self.assertEqual(0, self.invoke(runner=runner, texts=texts))
        self.assertEqual(0, self.invoke(at=datetime(2026, 11, 13, 3), runner=runner, texts=texts))
        self.assertEqual(1, len(texts))
        state = rust_release.read_state()
        assert state is not None
        self.assertEqual("finished", state["trial"]["status"])

    def test_new_version_does_not_push_an_untested_trial(self) -> None:
        texts: list[tuple[str, str]] = []
        self.assertEqual(0, self.invoke(held=True, texts=texts))
        self.assertEqual(0, self.invoke(version="1.101.0", at=datetime(2026, 11, 13, 3), held=True, texts=texts))
        self.assertEqual(texts, [])

    def test_clippy_diagnostics_finish_trial_but_non_diagnostic_exit_fails(self) -> None:
        clone = self.scratch / "worktrees/gates/hana/toolchain-trial-gate"
        diagnostic = compiler_message("alpha", "error", "E001", 3)
        runner = FakeRunner(clone, diagnostics=diagnostic, clippy_exit=101)
        texts: list[tuple[str, str]] = []
        self.assertEqual(0, self.invoke(runner=runner, texts=texts))
        state = rust_release.read_state()
        assert state is not None
        trial = state["trial"]
        assert trial["status"] == "finished"
        self.assertEqual((1, 1), (trial["errors"], trial["error_crates"]))
        self.assertEqual("cargo", runner.calls[-1][0][0])
        self.assertEqual(texts, [("Rust 1.100.0 fails Hana's check: 1 error",
                                  "Action: In the hana session, reply wait (recommended) or upgrade.")])
        self.assertIn("1 error in 1 crate, cargo-mend builds", rust_release.report_line()[0])

        rust_release.state_path().unlink()
        failed_runner = FakeRunner(clone, fail="clippy")
        self.assertEqual(0, self.invoke(runner=failed_runner))
        state = rust_release.read_state()
        assert state is not None
        trial = state["trial"]
        assert trial["status"] == "failed"
        self.assertEqual(("clippy", "error: clippy broke"), (trial["step"], trial["reason"]))
        self.assertEqual("nix", failed_runner.calls[-1][0][0])

    def test_failed_daily_fetch_refreshes_pin_and_continues_saved_trial(self) -> None:
        def unavailable() -> bytes:
            raise OSError("channel unavailable")

        self.assertEqual(0, self.invoke(at=datetime(2026, 11, 12, 12)))
        self.assertEqual(1, self.invoke(pin="1.100.0", at=datetime(2026, 11, 13, 12), fetch_channel=unavailable))
        state = rust_release.read_state()
        assert state is not None
        self.assertEqual("2026-11-12", state["check_day"])
        self.assertEqual("1.100.0", state["pin"])
        self.assertEqual([], rust_release.report_line())

        self.assertEqual(0, self.invoke(pin="1.99.0", at=datetime(2026, 11, 12, 12)))
        runner = FakeRunner(self.scratch / "worktrees/gates/hana/toolchain-trial-gate")
        texts: list[tuple[str, str]] = []
        self.assertEqual(1, self.invoke(at=datetime(2026, 11, 13, 3), runner=runner, texts=texts, fetch_channel=unavailable))
        state = rust_release.read_state()
        assert state is not None
        self.assertEqual("2026-11-12", state["check_day"])
        self.assertEqual("finished", state["trial"]["status"])
        self.assertTrue(state["text_sent"])
        self.assertEqual(1, len(texts))
        self.assertEqual("cargo", runner.calls[-1][0][0])

    def test_hold_after_nonzero_clippy_keeps_trial_waiting_and_cache(self) -> None:
        clone = self.scratch / "worktrees/gates/hana/toolchain-trial-gate"
        runner = FakeRunner(clone, fail="clippy")

        def held() -> bool:
            return any(args[0] == "nix" for args, _, _, _ in runner.calls)

        self.assertEqual(0, self.invoke(runner=runner, held_check=held))
        state = rust_release.read_state()
        assert state is not None
        self.assertEqual({"status": "waiting", "version": "1.100.0", "reason": "build hold active"}, state["trial"])
        self.assertTrue(runner.clone.exists())
        self.assertEqual(build_folders.build_folder_state(runner.clone), "free")
        self.assertTrue(runner.cache.is_dir())
        self.assertEqual("nix", runner.calls[-1][0][0])

    def test_missing_pin_keeps_finished_trial_and_sent_text_for_return(self) -> None:
        clone = self.scratch / "worktrees/gates/hana/toolchain-trial-gate"
        runner = FakeRunner(clone)
        texts: list[tuple[str, str]] = []
        self.assertEqual(0, self.invoke(runner=runner, texts=texts))
        original = rust_release.read_state()
        assert original is not None
        self.assertEqual("finished", original["trial"]["status"])
        fetches: list[str] = []
        self.assertEqual(0, self.invoke(pin=None, fetches=fetches, texts=texts))
        absent = rust_release.read_state()
        assert absent is not None
        self.assertIsNone(absent["pin"])
        self.assertEqual(original["trial"], absent["trial"])
        self.assertTrue(absent["text_sent"])
        self.assertEqual([], fetches)
        self.assertEqual([], rust_release.report_line())
        calls = len(runner.calls)
        self.assertEqual(0, self.invoke(runner=runner, texts=texts))
        self.assertEqual(calls, len(runner.calls))
        self.assertEqual(1, len(texts))
        returned = rust_release.read_state()
        assert returned is not None
        self.assertEqual("1.99.0", returned["pin"])

    def test_build_hold_is_active_while_any_holder_file_remains(self) -> None:
        folder = self.scratch / "build-hold"
        folder.mkdir()
        self.assertFalse(rust_release.build_hold_active(folder))
        (folder / "directory").mkdir()
        self.assertFalse(rust_release.build_hold_active(folder))
        first = folder / "holder-one"
        second = folder / "holder-two"
        _ = first.write_text("holder one, 2026-11-12T03:00:00, test one\n")
        _ = second.write_text("holder two, 2026-11-12T03:00:00, test two\n")
        self.assertTrue(rust_release.build_hold_active(folder))
        first.unlink()
        self.assertTrue(rust_release.build_hold_active(folder))
        second.unlink()
        self.assertFalse(rust_release.build_hold_active(folder))

    def test_json_holder_file_is_still_an_active_build_hold(self) -> None:
        folder = self.scratch / "build-hold"
        folder.mkdir()
        holder = folder / "slot-one"
        _ = holder.write_text(json.dumps({
            "holder": "slot one",
            "since": "2026-11-12T03:00:00-05:00",
            "for": "the focused test",
            "release_eta": "unknown",
        }) + "\n")
        self.assertTrue(rust_release.build_hold_active(folder))
        holder.unlink()
        self.assertFalse(rust_release.build_hold_active(folder))

    def test_two_part_pin_covers_patch_releases_and_channel_names_are_absent(self) -> None:
        texts: list[tuple[str, str]] = []
        self.assertEqual(0, self.invoke(pin="1.99", version="1.99.1", texts=texts))
        self.assertEqual([], rust_release.report_line())
        self.assertEqual([], texts)
        self.assertEqual(0, self.invoke(pin="1.99", version="1.100.0", at=datetime(2026, 11, 13, 12)))
        self.assertIn("Rust 1.100.0 out", rust_release.report_line()[0])
        self.assertEqual(0, self.invoke(pin="stable", fetches=[]))
        state = rust_release.read_state()
        assert state is not None
        self.assertIsNone(state["pin"])
        self.assertEqual([], rust_release.report_line())
        result = subprocess.CompletedProcess(["git"], 0, '[toolchain]\nchannel = "nightly-2026-10-01"\n', "")
        location = session_staff.CheckoutGit(rust_release.HANA, rust_release.HANA, "trial-source")
        with (mock.patch.object(session_staff, "showrunner_git", return_value=location),
              mock.patch("scripts.buildlog.rust_release.subprocess.run", return_value=result) as git):
            self.assertIsNone(rust_release.pinned_version())
            git.assert_called_once_with(
                ["git", "-C", str(rust_release.HANA), "show", "refs/remotes/origin/trial-source:rust-toolchain.toml"],
                capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
            )

    def test_timed_out_process_kills_background_child(self) -> None:
        pid_file = self.scratch / "sleep.pid"
        staged = shlex.quote(str(pid_file) + ".tmp")
        # Publish by rename, and give a loaded machine time to start the shell.
        lifeline = self.scratch / "background-lifeline"
        os.mkfifo(lifeline)
        with ExitStack() as cleanup:
            _ = cleanup.enter_context(lifeline.open("r+b", buffering=0))
            _ = cleanup.callback(lifeline.unlink)
            reader = shlex.quote(str(lifeline))
            args = ["sh", "-c", f"cat {reader} & echo $! > {staged} && mv {staged} {shlex.quote(str(pid_file))}; wait"]
            with self.assertRaises(subprocess.TimeoutExpired):
                _ = rust_release.run_process(args, self.scratch, dict(os.environ), 5)
            self.assertTrue(pid_file.exists(), "the shell was stopped before it started its background reader")
            pid = int(pid_file.read_text().strip())
            for _ in range(20):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)
            else:
                self.fail(f"background reader {pid} still exists after timeout")
