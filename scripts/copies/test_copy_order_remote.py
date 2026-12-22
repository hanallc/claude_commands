"""A copy run waits for memory before it holds a numbered copy."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from textwrap import dedent
from typing import cast
from unittest import mock
import json
import os
import shlex
import subprocess
import time
import unittest

from scripts.build_queue import (
    admission_client as client, admission_protocol as wire, execution_identity, named_machines, placement,
)
from scripts.build_queue.admission_test_support import private_caller_provider
from scripts.build_targets import target_config
from scripts.buildlog import treekey
from scripts.copies import copies
from scripts.copies.copies_test_support import copy_folders
from scripts.copies.copy_order_test_support import CHECKOUT, CopyOrderFixture
from scripts.direct.verify_machine_pin_test_support import machine_pin
from scripts.direct.wait_for_test_state import wait_for_pid, wait_until
from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.lib import copy_record, nix_env
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.mac_test import offload
from scripts.production.cli_fixture import locked_environment


class CopyOrderTests(CopyOrderFixture):
    def test_pinned_gpu_dispatch_uses_the_admitted_checkout(self) -> None:
        functions = shell_functions(CHECKOUT / "scripts/direct/verify.sh", "route_test", "try_reserved_target")
        assignment = self.root / "assignment"
        _ = assignment.write_text("fixture assignment\n")
        script = functions + dedent('''\
            set -eu
            PLACEMENT_ASSIGNMENT_FILE=$1
            MAC_RUNNER=$2
            CMD=test PINNED_TARGET=hana-gpu DOC_REPO_TOP=/caller
            VERIFY_COPY_SOURCE=/snapshot VERIFY_COPY_TREE=admitted
            COPIES_STEP_REPOSITORY=/caller
            STEP_TARGET_TABLE='' MAC_ONLY=0 MAC_PASSED=0
            PLACEMENT_COMMAND=(cargo nextest run)
            release_token() { :; }
            admit_verify_run() { :; }
            check_routing_hold() { :; }
            collect_routing_wait() { :; }
            placement_once() {
                PLACEMENT_PROVIDER=ssh STEP_ASSIGNED_PLATFORM=linux
                STEP_ASSIGNED_TARGET=hana-gpu STEP_ASSIGNED_SETTINGS=gpu.conf
            }
            doc_checkout() {
                [[ "$*" == '/snapshot admitted /caller' ]] || exit 3
                MAC_SOURCE_ROOT=/admitted-checkout
                printf 'open\\n'
            }
            verify_helper() { exit 4; }
            require_nextest() { exit 5; }
            try_mac_test() {
                [[ "$1" == gpu.conf && "$STEP_REMOTE_REPO_ROOT" == /admitted-checkout ]] || exit 6
                MAC_PASSED=1
                printf 'dispatch\\n'
            }
            step_close_checkout() { printf 'close\\n'; }
            route_test
            ''')
        result = subprocess.run(("bash", "-c", script, "verify", str(assignment), str(self.root / "missing-runner")),
            capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["open", "dispatch", "close"])

    def test_remote_grant_source_key_matches_the_prepared_copy(self) -> None:
        tools = self.verify_source()
        environment = self.verify_run_environment(tools)
        (self.root / ".claude").symlink_to(tools.home / ".claude", target_is_directory=True)
        remote_tmp = self.root / "remote-tmp"
        remote_tmp.mkdir()
        config = Path(environment["CONF_DIR"])
        _ = (tools.root / "src/merged.rs").write_text("pub fn merged() {}\n")
        _ = copies.git(tools.root, "add", "src/merged.rs")
        _ = copies.git(tools.root, "commit", "-qm", "Add the merge source")
        revision = copies.commit_at(tools.root, "HEAD")
        _ = copies.git(tools.root, "checkout", "--detach", "HEAD^")
        _ = (tools.root / "src/lib.rs").write_text("pub fn changed() {}\n")
        started, release = self.pause_cargo_check(tools)
        parser_runner = self.root / "parse-remote.py"
        verify = CHECKOUT / "scripts/direct/verify.sh"
        tools.write_executable(parser_runner, dedent(f'''
            import json
            import os
            from pathlib import Path
            import runpy
            import sys
            from unittest.mock import patch

            sys.path.insert(0, {str(CHECKOUT)!r})
            from scripts.buildlog import treekey
            from scripts.direct.wait_for_test_state import wait_for_file
            from scripts.mac_test import offload

            class ParsedRequest(Exception):
                pass

            original = offload.request_from_arguments
            observed = Path(os.environ["TEST_REMOTE_SOURCE"])

            def inspect(arguments):
                request = original(arguments)
                root = request.source_root
                row = [str(Path.cwd()), str(root), treekey.tree_key(str(root)),
                       (root / "src/lib.rs").read_text(), (root / "src/merged.rs").read_text(),
                       (root / "src/main.rs").read_text()]
                if "TEST_REMOTE_ASSIGNMENT" in os.environ:
                    observed.with_suffix(".assignment").write_bytes(Path(arguments.assignment_file).read_bytes())
                temporary = observed.with_suffix(".tmp")
                temporary.write_text(json.dumps(row))
                temporary.replace(observed)
                if "TEST_REMOTE_RELEASE" in os.environ:
                    wait_for_file(Path(os.environ["TEST_REMOTE_RELEASE"]))
                raise ParsedRequest

            with patch.object(offload, "request_from_arguments", side_effect=inspect):
                try:
                    offload.main()
                except ParsedRequest:
                    pass
            runpy.run_path({str(tools.runner)!r}, run_name="__main__")
            '''))
        other = self.root / "other-trusted"
        _ = copies.git(tools.root, "clone", "-q", str(tools.root), str(other))
        tools.write_executable(tools.bin_directory / "direnv", "#!/bin/sh\nexit 1\n")
        for scenario in ("prepared", "clean-linux", "trusted-linux", "trusted-envrc",
                         "untrusted-envrc", "mismatched-linux", "retry"):
            with self.subTest(source=scenario):
                if scenario == "trusted-envrc":
                    _ = (tools.root / ".envrc").write_text("export FIXTURE_ENVRC=1\n")
                    _ = copies.git(tools.root, "add", "-f", ".envrc")
                    _ = copies.git(tools.root, "commit", "-qm", "Add the approved envrc")
                if scenario == "mismatched-linux":
                    _ = copies.git(tools.root, "rm", "-q", ".envrc")
                    _ = copies.git(tools.root, "commit", "-qm", "Remove the envrc")
                if scenario in ("clean-linux", "trusted-linux", "trusted-envrc", "untrusted-envrc", "mismatched-linux"):
                    caller = other if scenario == "mismatched-linux" else tools.root
                    trusted_folder = "other-repository" if scenario == "untrusted-envrc" else caller.name
                    _ = write_config_fixture(config / "nix_env.conf", f"trusted_home_folders={trusted_folder}\n")
                    with locked_environment({**os.environ, **environment, "HOME": str(self.root),
                                             "TMPDIR": str(remote_tmp)}, self.queue.loop_access):
                        self.assert_ssh_source(tools.root, caller, revision, scenario)
                    continue
                observed = self.root / f"remote-{scenario}.json"
                ready = self.root / f"remote-{scenario}-ready"
                words = ("bash", str(verify), "check", "sample")
                case_environment = {**environment, **machine_pin(("--target", "mac"))[1],
                                    "VERIFY_MAC_RUNNER": str(parser_runner),
                                    "TEST_REMOTE_SOURCE": str(observed), "COPY_ORDER_CHECK": str(started),
                                    "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0"}
                if scenario == "retry":
                    case_environment.update(machine_pin(())[1])
                    startup = self.root / f"{scenario}-verify-startup.sh"
                    commands = [
                        f'if [[ "$0" == {shlex.quote(str(verify))} && "$PWD" == "${{COPIES_STEP_SOURCE:-}}" ]]; then',
                        "unset BASH_ENV",
                        "printf '%s\\n' 'fn main() { let _ = 1; }' > src/main.rs",
                    ]
                    _ = startup.write_text("\n".join([*commands, "fi", ""]))
                    case_environment["BASH_ENV"] = str(startup)
                if scenario == "prepared":
                    case_environment["TEST_REMOTE_ASSIGNMENT"] = "1"
                if scenario == "retry":
                    case_environment.update(TEST_RUNNER_MAC="declined", TEST_RUNNER_STATUS="75",
                        TEST_RUNNER_REASON="source_changed", TEST_PROVIDER_ALLOW_RUNNER_REFUSALS="1",
                        TEST_REMOTE_RELEASE=str(ready), BUILDLOG_OFF="0", BUILDLOG_SYNC="1")
                else:
                    case_environment["TEST_RUNNER_BUSY_UNTIL"] = str(ready)
                def provider(key: placement.HostEvidenceKey) -> placement.HostEvidence:
                    evidence = private_caller_provider(self.queue, case_environment, key)
                    if scenario == "retry":
                        local = key.destination.provider == "local"
                        if local != ready.exists():
                            assert isinstance(evidence, placement.FreshHostEvidence)
                            return replace(evidence, eligibility=placement.TemporaryExclusion("busy"))
                    return evidence

                self.waiting.clear()
                first_request, first_reply = len(self.requests), len(self.replies)
                with (mock.patch.object(self.queue.server, "host_probe", new=provider),
                      mock.patch.dict(os.environ, case_environment)):
                    process = self.start(words, "--apply-uncommitted", str(tools.root), "--merge", revision)
                    if scenario == "retry":
                        wait_until(lambda: observed.exists() or process.poll() is not None, self.root,
                                   timeout=45, processes=(process,))
                        self.assertTrue(observed.exists(), process.communicate(timeout=5) if process.poll() is not None else "")
                    else:
                        wait_until(lambda: self.waiting.is_set() or process.poll() is not None, self.root,
                                   processes=(process,))
                        self.assertTrue(self.waiting.is_set(),
                                        process.communicate(timeout=5) if process.poll() is not None else "")
                    request = next(request for request in self.requests[first_request:]
                                   if isinstance(request, wire.PlacementRequest))
                    snapshot = Path(request.constraints.repository)
                    self.assertEqual((snapshot / "src/lib.rs").read_text(), "pub fn changed() {}\n")
                    self.assertEqual((snapshot / "src/merged.rs").read_text(), "pub fn merged() {}\n")
                    self.assertFalse((tools.root / "src/merged.rs").exists())
                    key = treekey.tree_key(str(snapshot))
                    if scenario == "retry":
                        _ = (snapshot / "src/lib.rs").write_text("pub fn retried() {}\n")
                    ready.touch()
                    self.queue.server.wake_loop()
                    if scenario == "retry":
                        cargo = wait_for_pid(started, processes=(process,))
                        executed = (Path("/proc") / str(cargo) / "cwd").resolve(strict=True)
                        local_key = treekey.tree_key(str(executed))
                        content = (executed / "src/lib.rs").read_text()
                        release.touch()
                    else:
                        local_key, content = "", ""
                    self.finish(process)
                    if scenario == "retry":
                        self.assertEqual(content, "pub fn retried() {}\n")
                        local = next(reply for reply in self.replies[first_reply:]
                                     if isinstance(reply, wire.LocalPlacementGranted))
                        self.assertEqual(local.assignment.source_key, execution_identity.SourceKeyKnown(local_key or ""))
                        records = [cast(dict[str, object], json.loads(line))
                                   for path in Path(environment["BUILDLOG_DIR"]).glob("*/*.jsonl")
                                   for line in path.read_text().splitlines()]
                        self.assertTrue(any(row.get("kind") == "step" and row.get("tree_key") == local_key
                                            for row in records), records)
                    else:
                        self.assertEqual(copy_folders(self.copy_root), [])
                    cwd, supplied_root, executed_key, library, merged, binary = cast(
                        list[str], json.loads(observed.read_text()))
                    self.assertEqual(cwd, supplied_root)
                    if scenario == "retry":
                        self.assertEqual(binary, "fn main() { let _ = 1; }\n")
                    self.assertEqual(library, "pub fn changed() {}\n")
                    self.assertEqual(merged, "pub fn merged() {}\n")
                    grant = next(reply for reply in self.replies[first_reply:] if isinstance(reply, wire.Assignment))
                    self.assertEqual(grant.assignment.source_key, execution_identity.SourceKeyKnown(executed_key))
                    if scenario == "prepared":
                        self.assertEqual(grant.assignment.source_key, execution_identity.SourceKeyKnown(key or ""))
                        self.assertEqual(Path(supplied_root), snapshot)
                        saved = client.read_assignment(observed.with_suffix(".assignment"))
                        self.assertIsInstance(saved, wire.Assignment)
                        self.assertEqual(saved.assignment.source_key, execution_identity.SourceKeyKnown(executed_key))

    def test_remote_checkout_refuses_a_source_record_in_the_admitted_tree(self) -> None:
        tools = self.verify_source()
        environment = self.verify_run_environment(tools)
        _ = (tools.root / copy_record.RECORD).write_text("{}")
        _ = copies.git(tools.root, "add", "-f", copy_record.RECORD)
        tree = copies.staged_tree(tools.root, include_worktree=True)
        trust = copies.SshSourceTrust(offload.trusted_linux_source, nix_env.trusted_root, nix_env.registered_worktree)
        with locked_environment({**os.environ, **environment, "HOME": str(self.root)}, self.queue.loop_access):
            with self.assertRaisesRegex(copies.CopyError, f"the admitted tree contains {copy_record.RECORD}"):
                with copies.remote_step_source(tools.root, tree, tools.root, trust):
                    self.fail("the admitted tree opened")
        self.assertFalse(self.copy_root.exists())

    def test_verify_request_only_keeps_the_first_step_routing_and_creates_no_copy(self) -> None:
        tools = self.verify_source()
        source_key = treekey.committed_tree_key(copies.git(tools.root, "rev-parse", "HEAD^{tree}").strip())
        cases: tuple[tuple[tuple[str, ...], placement.HostSelection, target_config.StepRoute], ...] = (
            (("check", "sample"), placement.ConfiguredOrder(), target_config.ANY_ELIGIBLE_TARGET),
            # List 2602: the fixture's producer pin stands in for each old machine flag; a Mac pin is a Mac-only run.
            (("build", "sample", "--target", "mac"), placement.MacOnlyHost(), target_config.MAC_ONLY),
            # A natedev pin sends no fact; the queue takes the pin at the assignment (L2602 part a).
            (("test", "sample", "--local", "requires Linux eventfd"), placement.ConfiguredOrder(), target_config.ANY_ELIGIBLE_TARGET),
            (("test", "sample", "--mac", "requires AppKit"), placement.MacOnlyHost(), target_config.MAC_ONLY),
            (("lint", "sample"), placement.ConfiguredOrder(), target_config.WRITES_TREE),
            (("doc", "sample"), placement.ConfiguredOrder(), target_config.ANY_ELIGIBLE_TARGET),
        )
        for number, (arguments, selection, route) in enumerate(cases):
            with self.subTest(arguments=arguments):
                request_file = tools.root / f"first-step-{number}.json"
                episode, since = f"verify-first-{number}", time.time()
                environment = {**tools.environment, "HERDR_BIN": MISSING_HERDR_BIN, "UNIT_RUN_DIR": "",
                    "UNIT_SESSION_DIR": "", "UNIT_DETACHED_RUN": "1", "BUILDLOG_FIRST_STEP_REQUEST": str(request_file),
                    "BUILDLOG_FIRST_STEP_PID": str(os.getpid()), "BUILDLOG_FIRST_STEP_EPISODE": episode,
                    "BUILDLOG_FIRST_STEP_SINCE": str(since), "ADMISSION_SOCKET": str(self.queue.socket_path)}
                started = time.monotonic()
                words, pin = machine_pin(arguments)
                result = subprocess.run(["bash", str(CHECKOUT / "scripts/direct/verify.sh"), *words],
                    cwd=tools.root, env={**environment, **pin}, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
                elapsed = time.monotonic() - started
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                request = wire.parse_request(request_file.read_text())
                self.assertIsInstance(request, wire.PlacementRequest)
                assert isinstance(request, wire.PlacementRequest)
                self.assertEqual((request.episode, request.since, request.owner.pid), (episode, since, os.getpid()))
                self.assertEqual(request.constraints.command_kind, arguments[0])
                self.assertEqual(request.constraints.package, "sample")
                self.assertEqual(request.constraints.repository, str(tools.root))
                self.assertEqual(request.constraints.source_key, execution_identity.SourceKeyKnown(source_key))
                self.assertEqual(request.constraints.selection, selection)
                # The request sends no route; the queue makes the route from the request's fields (L2918).
                self.assertEqual(request.route, target_config.ANY_ELIGIBLE_TARGET)
                self.assertEqual(named_machines.field_route(request), route)
                self.assertIsInstance(request.local, wire.LocalAdmissionContext)
                assert isinstance(request.local, wire.LocalAdmissionContext)
                self.assertEqual(request.local.argv, request.constraints.command)
                self.assertFalse((tools.root / "build").exists())
                # verify.sh also asks for one machine when the case names one (List 2602).
                self.assertTrue(all(isinstance(request, (wire.BuildHistoryRequest, wire.RunAskRequest))
                                    for request in self.requests), self.requests)
                print(f"verify {arguments[0]} startup to its first placement request: {elapsed:.3f} s")
        self.assertTrue(tools.cargo_events())
        self.assertTrue(all(event["args"][0] == "metadata" or "--version" in event["args"]
            for event in tools.cargo_events()), tools.cargo_events())


if __name__ == "__main__":
    _ = unittest.main()
