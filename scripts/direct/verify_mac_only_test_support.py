"""Shared fixtures for verify mac only tests."""

from __future__ import annotations
import shutil
import subprocess
from pathlib import Path
from typing import override
from scripts.direct.verify_mac_offload_test_support import VerifyMacOffloadFixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture


class VerifyMacOnlyFixture(VerifyMacOffloadFixture):
    @override
    def build_fixture(self) -> None:
        super().build_fixture()
        # The class owns the bytecode cache. Each test restores source at the same path.
        self.environment["PYTHONPYCACHEPREFIX"] = str(self.root.parent / "bytecode")
        _ = self.environment.pop("PYTHONDONTWRITEBYTECODE", None)
        _ = (self.root / "direct.conf").write_text(
            "# whole: 1..\nverify_token_hold_seconds=3600\n"
            + "# whole: 1..\nverify_token_renew_seconds=60\n"
            + "# whole: 1..\ntoken_guard_attempts=200\n"
            + "# whole: 1..\ntoken_guard_delay_ms=50\n"
            + "verify_result_env_names=NO_COLOR CLICOLOR CLICOLOR_FORCE FORCE_COLOR CI TZ LANG "
            + "LC_ALL LC_COLLATE LC_CTYPE LC_MESSAGES LC_MONETARY LC_NUMERIC LC_TIME LC_ADDRESS "
            + "LC_IDENTIFICATION LC_MEASUREMENT LC_NAME LC_PAPER LC_TELEPHONE\n"
            + "verify_result_env_prefixes=HANA_ WGPU_ BEVY_ INSTA_ TRACE_\n"
            + "verify_test_fixed_env=TERM=xterm-256color COLORTERM=truecolor TERM_PROGRAM=verify COLUMNS=80 LINES=24\n",
            encoding="utf-8",
        )
        mac_settings = (
            "host=mac\n"
            + "# range: 5e-324..\nconnect_timeout_s=6\n"
            + "# range: 5e-324..\nleftover_timeout_s=10\n"
            + "# range: 5e-324..\nprobe_timeout_s=15\n"
            + "# range: 5e-324..\nunreachable_backoff_s=300\n"
            + "# range: 5e-324..\nfree_floor_gib=100\n"
            + "# range: 5e-324..\nmirror_busy_backoff_s=120\n"
            + "# whole: 1..\nabandoned_session_minutes=60\n"
            + f"mac_budget_gib=24\nlinux_only.{self.root.name}=\n"
        )
        for path in (self.root / "mac_test.conf", Path(self.environment["MAC_TEST_CONFIG"])):
            _ = write_config_fixture(path, mac_settings, template="mac_test")
        _ = write_config_fixture(self.root / "build_folders.conf",
                                 "# range: 0.001..60\nlocks.probe_wait_seconds=0.25\n"
                                 + "# range: 0.001..1\nlocks.probe_retry_seconds=0.005\n")
        _ = write_config_fixture(self.root / "build_admission.conf",
                                 "running_pass_seconds=1\nrequest_max_bytes=1048576\n")

        repository = self.root / "parser-repository"
        git = shutil.which("git")
        assert git is not None
        _ = subprocess.run([git, "init", "-q", str(repository)], env=self.environment,
                           check=True, timeout=TEST_HANG_GUARD_SECS)
        _ = (repository / ".gitignore").write_text("target/\n")

    @override
    def setUp(self) -> None:
        super().setUp()
        self.environment.update({
            "ROSTER_RUN_ROOT": str(self.root / "roster-runs"),
            "UNIT_RUN_ROOT": str(self.root / "unit-runs"),
            "SCRATCH_ROOT": str(self.root / "scratch"),
        })

    def mac_result(self, *, extra: dict[str, str], fetch: str = "") -> subprocess.CompletedProcess[str]:
        """Run the same result rows through queue placement."""
        words = ["test", "sample", "--mac", "why", "--no-cache"]
        if fetch:
            words.extend(("--fetch", fetch))
        return self.verify(*words, extra=extra)
