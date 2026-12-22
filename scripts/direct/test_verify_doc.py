#!/usr/bin/env python3
"""Exercise doc verification against real Git trees and fake Cargo."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import cast
import unittest
from unittest import mock

from scripts.build_queue import admission_protocol as wire, admission_service, named_machines, placement
from scripts.build_queue.admission_test_support import caller_admission
from scripts.build_targets import target_config
from scripts.lint.memory_test_support import write_config_fixture
from scripts.direct.verify_doc_test_support import DocPassRecord, PrivateVerifyDocFixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


class VerifyDocTests(PrivateVerifyDocFixture):
    def test_direct_gpu_doc_placement_uses_the_preparation_run_identity(self) -> None:
        _ = write_config_fixture(self.root / "build_targets.conf",
            "targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n"
            + "pinned_targets=hana-gpu\nkind.hana-gpu=ssh\nplatform.hana-gpu=linux\n"
            + "settings.hana-gpu=cloud_gate.conf\nstall_timeout_seconds=120\n")
        _ = write_config_fixture(self.root / "cloud_gate.conf", "execution_transport=hana-gpu\n")
        admission = caller_admission(self, self.root, self.environment)
        run = admission.run_owner()
        self.environment["BUILDLOG_RUN"] = f"{run.pid}:{run.start_time}"
        requests: list[wire.PlacementRequest] = []
        previous = admission.server.handle_request
        reason = "The fixture closed placement before launch"

        def capture(request: wire.Request,
                    connection: admission_service.Connection | admission_service.NoConnection = admission_service.NO_CONNECTION
                    ) -> list[wire.Reply]:
            if isinstance(request, wire.PlacementRequest):
                requests.append(request)
                return [wire.DispatchStatus(placement.UnknownAssignment(request.episode, ""),
                    placement.ClosedAssignment(reason), placement.NoLaunchPermission(reason))]
            return previous(request, connection)

        with mock.patch.object(admission.server, "handle_request", side_effect=capture):
            result = self.verify("--target", "hana-gpu")
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, output)
        self.assertIn(reason, output)
        request, = requests
        # The request names no machine; the queue pins hana-gpu from the producer's permission (L2602 part a).
        self.assertEqual(request.route, target_config.ANY_ELIGIBLE_TARGET)
        self.assertEqual(named_machines.field_route(request), target_config.ANY_ELIGIBLE_TARGET)
        self.assertEqual(request.run, run)

    def test_installed_verify_reads_the_staged_tree_with_the_working_checkout(self) -> None:
        installed_scripts = Path(self.environment["HOME"]) / ".claude/scripts"
        scripts = self.repo / "scripts"
        (scripts / "lib").mkdir(parents=True)
        (scripts / "lib/py").touch()
        (scripts / "copies").mkdir()
        _ = (scripts / "__init__.py").write_text(f"__path__.append({str(installed_scripts)!r})\n")
        selected = self.root / "staged-tree-checkout"
        _ = (scripts / "copies/__init__.py").write_text(f"""\
from pathlib import Path
__path__.append({str(installed_scripts / 'copies')!r})
from . import copies

read_tree = copies.staged_tree

def staged_tree(repo, **options):
    with Path({str(selected)!r}).open("a") as log:
        print(repo, file=log)
    return read_tree(repo, **options)

copies.staged_tree = staged_tree
""")
        result = subprocess.run(["bash", str(installed_scripts / "direct/verify.sh"), "doc"],
                                cwd=self.repo, env=self.environment, capture_output=True, text=True,
                                timeout=TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(selected.exists(), result.stdout + result.stderr)
        self.assertEqual(selected.read_text().splitlines(), [str(self.repo)] * 3)
        record, = self.pass_records()
        row = cast(DocPassRecord, json.loads(record.read_text()))
        self.assertEqual(row["tree_id"], self.git("write-tree"))

    def test_doc_records_the_complete_judged_tree_and_preserves_the_index(self) -> None:
        source = self.repo / "alpha/src/lib.rs"
        _ = source.write_text("pub fn staged() {}\n", encoding="utf-8")
        _ = self.git("add", "alpha/src/lib.rs")
        expected_tree = self.git("write-tree")
        _ = source.write_text("pub fn unstaged() {}\n", encoding="utf-8")
        other = self.repo / "beta/src/lib.rs"
        _ = other.write_text("pub fn unrelated_unstaged() {}\n", encoding="utf-8")
        _ = (self.repo / "notes.md").write_text("untracked plan edit\n", encoding="utf-8")
        _ = (self.repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
        _ = (self.repo / "ignored.txt").write_text("ignored\n", encoding="utf-8")
        index_before = (self.repo / ".git/index").read_bytes()
        result = self.verify()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.root / "runtime/lint-sweep").exists(),
                         "The doc fixture must not start a background sweep.")
        self.assertEqual((self.repo / ".git/index").read_bytes(), index_before)
        self.assertEqual(source.read_text(encoding="utf-8"), "pub fn unstaged() {}\n")
        self.assertEqual(other.read_text(encoding="utf-8"), "pub fn unrelated_unstaged() {}\n")
        records = self.pass_records()
        self.assertEqual(len(records), 1, result.stdout + result.stderr)
        record = cast(DocPassRecord, json.loads(records[0].read_text(encoding="utf-8")))
        self.assertEqual(record["repo_top"], str(self.repo))
        self.assertEqual(record["tree_id"], expected_tree)
        self.assertIn(expected_tree, records[0].name)
        self.assertTrue(record["time"])
        calls = self.cargo_calls()
        self.assertEqual(len(calls), 1)
        self.assertNotEqual(Path(calls[0]["cwd"]).resolve(), self.repo.resolve())
        self.assertEqual(calls[0]["sources"], {
            "alpha/src/lib.rs": "pub fn staged() {}\n", "beta/src/lib.rs": "pub fn value() {}\n",
        })
        self.assertFalse(calls[0]["notes_present"])
        self.assertEqual(record["call_id"], calls[0]["call_id"])
        self.assertTrue(record["call_id"])
        self.assertIn("--workspace", calls[0]["args"])
        self.assertIn("--no-deps", calls[0]["args"])
        self.assertNotIn("-p", calls[0]["args"])
        self.assertIn("-D warnings", calls[0]["rustdocflags"])


    def test_doc_failure_leaves_no_durable_pass(self) -> None:
        self.environment["TEST_DOC_STATUS"] = "41"
        result = self.verify()
        self.assertEqual(result.returncode, 41, result.stdout + result.stderr)
        self.assertEqual(self.pass_records(), [])


    def test_doc_off_still_runs_the_workspace_check_and_explains_once(self) -> None:
        _ = write_config_fixture(self.config, "doc=off\nsweep=off\n")
        result = self.verify("--features", "alpha/extra")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.cargo_calls()
        self.assertEqual(len(calls), 1)
        self.assertIn("--workspace", calls[0]["args"])
        features_at = calls[0]["args"].index("--features")
        self.assertEqual(calls[0]["args"][features_at + 1], "alpha/extra")
        notices = [line for line in (result.stdout + result.stderr).splitlines()
                   if "cannot be switched off" in line]
        self.assertEqual(len(notices), 1, result.stdout + result.stderr)
        self.assertEqual(len(self.pass_records()), 1)



if __name__ == "__main__":
    _ = unittest.main()
