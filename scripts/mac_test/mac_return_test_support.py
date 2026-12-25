"""Shared fixtures for mac return tests."""

from __future__ import annotations
from dataclasses import replace
from pathlib import Path
from typing import ClassVar
from scripts.build_queue import placement
from scripts.build_queue.admission_test_support import caller_admission
from scripts.direct.verify_mac_offload_test_support import VerifyMacOffloadFixture
from scripts.lib import build_folders
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE_SECONDS, write_config_fixture
from scripts.mac_test import mac_test, offload
from scripts.mac_test.offload_test_commands import write_shell
from scripts.mac_test.offload_test_support import (
    FIXED_FOLDER_HOLDER, OFFLOAD_COMMAND_STUB, OffloadCommandFixture, RemoteClaimRecord,
)


class MacReturnFixture(OffloadCommandFixture):
    machine_id: ClassVar[str] = "11111111-2222-3333-4444-555555555555"

    first_boot: ClassVar[str] = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    second_boot: ClassVar[str] = "aaaaaaaa-bbbb-cccc-dddd-ffffffffffff"

    def set_fixture_boot(self, session_uuid: str) -> None:
        _ = (self.stub_directory / "boot-uuid").write_text(session_uuid + "\n")
        self.fixture["probe_lines"] = [
            line for line in self.fixture["probe_lines"] if not line.startswith("dispatch_mac_")]
        self.fixture["probe_lines"].extend(
            (f"dispatch_mac_id={self.machine_id}", f"dispatch_mac_boot={session_uuid}"))
        self.sync_fixture()

    def install_boot_transport(self) -> None:
        write_shell(self.bin_directory / "ioreg", f"""printf '%s\n' '"IOPlatformUUID" = "{self.machine_id}"'""")
        write_shell(self.bin_directory / "sysctl", 'cat "$MAC_TEST_STUB_DIR/boot-uuid"\n')
        ssh = self.bin_directory / "ssh"
        source = ssh.read_text()
        ssh.unlink()
        _ = ssh.write_text(source.replace('remote=${!#}\n', '''remote=${!#}
if [[ $remote == *dispatch_reconnect_end=* && -f "$root/unanswered-reconnect" ]]; then
    printf '%s\\n' 'client_loop: send disconnect: Broken pipe' >&2
    exit 255
fi
if [[ $remote == *'the saved build folder could not be cleared'* && -f "$root/stall-restart-cleanup" ]]; then
    await_release continue-cleanup
fi
if [[ $remote == *dispatch_reconnect_end=* || $remote == *'the saved build folder could not be cleared'* ]]; then
    exec /bin/sh -c "$remote"
fi
''', 1))
        ssh.chmod(0o755)
        self.set_fixture_boot(self.first_boot)
        admission = caller_admission(self, self.root, self.environment)
        probe = admission.server.host_probe

        def read_answer(key: placement.HostEvidenceKey) -> placement.HostEvidence:
            evidence = probe(key)
            if key.destination.target == "mac" and isinstance(evidence, placement.FreshHostEvidence):
                answered = bool((self.stub_directory / "boot-uuid").read_text().strip())
                return replace(evidence, probe_answered=answered)
            return evidence

        admission.server.host_probe = read_answer

    def lose_mac_run(self) -> RemoteClaimRecord:
        _ = (self.stub_directory / "boot_id").write_text("first-boot\n")
        self.fixture["run_lines"] = [{"stream": "stdout", "text": "running tests before the outage"}]
        self.fixture["run_status_reported"] = False
        self.fixture["run_ssh_status"] = 143
        self.set_leftover_answer("ssh_error")

        interrupted = self.process_command(separate_stderr=True)

        self.assertEqual(interrupted.returncode, 75, interrupted.stdout + interrupted.stderr)
        self.assertIn("running tests before the outage", interrupted.stdout)
        self.assert_wire("lost", "cleanup_unconfirmed")
        self.assert_claim_is_kept()
        self.assert_claimed_commands()
        cleanup, = self.leftover_events()
        self.assertEqual(cleanup["args"][-2], "mac")
        return self.remote_claim()

    def set_transport_outage(self) -> None:
        self.fixture["probe_lines"].append("dispatch_mac_id=11111111-2222-3333-4444-555555555555")
        self.fixture["run_lines"] = [{"stream": "ssh_stderr", "text": "Timeout, server mac not responding."}]
        self.fixture["run_status_reported"] = False
        self.fixture["run_ssh_status"] = 255
        self.sync_fixture()

    def assert_exact_folder_cleared(self) -> None:
        checkout = Path((self.stub_directory / "fixed-checkout").read_text().strip())
        self.assertFalse(self.claim_file.exists())
        self.assertFalse(build_folders.copy_keep_file(checkout).exists())
        dispatch = Path(self.environment["HOME"]) / offload.start_fence_directory("mac")
        self.assertEqual(list(dispatch.rglob("*.folder")), [])


class VerifyMacReturnFixture(VerifyMacOffloadFixture):
    def install_real_offload(self, *, cut_receipt: bool) -> OffloadCommandFixture:
        transport = OffloadCommandFixture()
        transport.stub_directory = self.runner_state
        boot = MacReturnFixture.first_boot
        transport.fixture["probe_lines"] = [
            "free_gib=1000", "host=Mac", "rc=0", f"dispatch_mac_id={MacReturnFixture.machine_id}",
            f"dispatch_mac_boot={boot}",
        ]
        if not cut_receipt:
            transport.fixture.update(run_status_reported=False, run_ssh_status=255,
                run_lines=[{"stream": "ssh_stderr", "text": "client_loop: send disconnect: Broken pipe"}])
        transport.sync_fixture()
        _ = (self.runner_state / "boot-uuid").write_text(boot + "\n")
        write_shell(self.bin_directory / "ioreg", f"""printf '%s\\n' '"IOPlatformUUID" = "{MacReturnFixture.machine_id}"'""")
        write_shell(self.bin_directory / "sysctl", 'cat "$MAC_TEST_STUB_DIR/boot-uuid"\n')
        self.write_executable(self.bin_directory / "pgrep", "raise SystemExit(1)\n")
        self.write_executable(self.bin_directory / "lsof", "raise SystemExit(0)\n")
        self.write_executable(self.runner_state / "fixed-folder-holder", FIXED_FOLDER_HOLDER)

        ssh = r'''
root=$MAC_TEST_STUB_DIR
for remote do :; done
if [[ $remote == *dispatch_reconnect_end=* ]]; then
    if [[ -f "$root/live-reconnect-sent" ]]; then
        printf '%s\n' 'client_loop: send disconnect: Broken pipe' >&2
        exit 255
    fi
    printf '%s\n' live > "$root/live-reconnect-sent"
    exec python3 - "$remote" <<'RECONNECT'
import fcntl
from pathlib import Path
import shlex
import subprocess
import sys

command = sys.argv[1]
relative = Path(shlex.split(command)[-3])
lock = (Path.home() / relative).with_suffix(".lock")
lock.parent.mkdir(parents=True, exist_ok=True)
with lock.open("ab") as holder:
    fcntl.flock(holder, fcntl.LOCK_EX)
    sys.exit(subprocess.run(["/bin/sh", "-c", command], check=False).returncode)
RECONNECT
fi
if [[ $remote == *'mac_queue_run.py hold-offload-folder '* && -f "$root/cut-clear-reply" &&
      ! -f "$root/transport-resumed" && -z ${CLEAR_REPLY_FILTERED:-} ]]; then
    CLEAR_REPLY_FILTERED=1 "$0" "$@" | grep --line-buffered -v '^build_folder_cleared$' || true
    printf '%s\n' 'client_loop: send disconnect: Broken pipe' >&2
    exit 255
fi
if [[ $remote == *dispatch_start_settled=* &&
      ( $remote == *'select_leftovers()'* || $remote == *'the saved build folder could not be cleared'* ) ]]; then
    exec /bin/sh -c "$remote"
fi
'''
        if cut_receipt:
            ssh += r'''
if [[ $remote == *'mac_queue_run.py hold-offload-folder '* && ! -f "$root/transport-resumed" ]]; then
    if [[ -f "$root/silent-holder" ]]; then
        if IFS= read -r -n 1 acknowledgement; then exit 99; fi
        printf '%s\n' 'stdin closed' > "$root/silent-holder"
        exit 1
    fi
    cat "$root/folder-receipt"
    cat "$root/folder-stderr" >&2
    exit "$(< "$root/folder-ssh-status")"
fi
'''
        write_shell(self.bin_directory / "ssh", ssh + OFFLOAD_COMMAND_STUB)
        write_shell(self.bin_directory / "rsync", OFFLOAD_COMMAND_STUB)
        _ = write_config_fixture(Path(self.environment["MAC_TEST_CONFIG"]),
            f"offload=on\nhost=mac\nlinux_only.{self.root.name}=\n"
            + "# range: 5e-324..\nleftover_timeout_s=10\n", template="mac_test")
        registry = self.root / "build_targets.conf"
        _ = registry.write_text(registry.read_text().replace(
            f"unreachable_wait_seconds={UNREACHABLE_WAIT_FIXTURE_SECONDS}", "unreachable_wait_seconds=5"))
        self.write_executable(self.runner, """import sys
from scripts.mac_test import eligibility, offload

eligibility.SERVER_ALIVE_INTERVAL_SECONDS = 1
sys.exit(offload.main())
""")
        self.environment.update(MAC_TEST_STUB_DIR=str(self.runner_state),
                                VERIFY_MAC_TEST_SCRIPT=str(Path(mac_test.__file__)))
        return transport
