"""Set up queued Mac lint tests."""
from __future__ import annotations

from typing import override

from scripts.lib.process_supervisor import ManagedProcess
from scripts.build_queue.admission_test_support import caller_admission, caller_provider_controls
from scripts.build_queue import admission_protocol as wire, placement
from scripts.direct.verify_hold_wait_test_support import VerifyHoldTools
from scripts.direct.verify_lint_scope_test_support import CARGO_STUB, SCRIPTS, TAPLO_STUB, write_fixture_cargo_mend
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture


class VerifyLintFreeMacFixture(VerifyHoldTools):
    @override
    def setUp(self) -> None:
        super().setUp()
        caller_admission(self, self.root, self.environment).configure(waiting_pass_seconds=0.25)
        self.write_executable(self.bin_directory / "cargo", CARGO_STUB)
        write_fixture_cargo_mend(self.bin_directory / "cargo-mend")
        self.write_executable(self.bin_directory / "taplo", TAPLO_STUB)
        config = self.root / "lint.conf"
        _ = write_config_fixture(config, "mend=on\nfmt=on\nclippy=on\n")
        self.environment.update({
            "LINT_CONFIG_READER": str(SCRIPTS / "lint/lint_config.sh"),
            "CONF_DIR": str(config.parent),
            "LINT_SKIP_SWEEP": "1",
            "TEST_TAPLO_EVENTS": str(self.root / "taplo-events.jsonl"),
            "TEST_TAPLO_STATUS": "0",
            "TEST_RUNNER_MAC": "passed",
            "TEST_RUNNER_STATUS": "0",
        })

    def queued_lint(self) -> ManagedProcess[str]:
        _ = self.hold_memory()
        admission = caller_admission(self, self.root, self.environment)
        controls = caller_provider_controls(self, admission)
        controls.set_host("mac", placement.TemporaryExclusion("busy"))
        previous = admission.server.reply_filter

        def release_provider(reply: wire.Reply) -> wire.Reply:
            if isinstance(reply, wire.PlacementWait) and isinstance(reply.wait, wire.Wait):
                _ = controls.hosts.pop("mac", None)
            return previous(reply)

        admission.server.reply_filter = release_provider
        process = self.start_verify("lint", "sample")
        self.addCleanup(self.stop_verify, process)
        return process

    def finish_lint(self, process: ManagedProcess[str]) -> str:
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        return output + errors

    def release_memory(self) -> None:
        admission = caller_admission(self, self.root, self.environment)
        with admission.loop_turn():
            admission.free(64 * 1024**3)

    def local_mend(self) -> list[list[str]]:
        return [row["args"] for row in self.cargo_events() if row["args"][:1] == ["mend"]]

    def mac_verbs(self) -> list[str]:
        words = [row["args"] for row in self.runner_events()]
        for arguments in words:
            self.assertNotIn("--fix", arguments)
        return [arguments[arguments.index("--verb") + 1] for arguments in words]
