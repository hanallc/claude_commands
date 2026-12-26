"""Check repaired and formatted trees are reused by the lint cache."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path
import unittest
from typing import cast
from unittest import mock

from scripts.build_queue import admission_state
from scripts.build_queue import admission_protocol as wire, admission_records as records, admission_service as service
from scripts.build_queue.admission_test_support import caller_admission
from scripts.direct.test_verify_lint_judgment import VerifyLintJudgmentFixture
from scripts.direct.test_verify_lint_scope import assert_clippy_calls
from scripts.direct.verify_lint_scope_test_support import CARGO_STUB, CargoWorkspaceMetadata, GIT_STUB
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture

UNFORMATTED = "pub fn other()->u8{1}\n"
FORMATTED = "pub fn other() -> u8 {\n    1\n}\n"


class VerifyLintScopeTests(VerifyLintJudgmentFixture):
    def test_cached_lint_uses_no_slot_at_limit_zero(self) -> None:
        cache = self.dirty_cache()
        self.name_fixture_repository("sample")
        config = self.root / "build_targets.conf"
        _ = write_config_fixture(config, "lanes.natedev.sample=99\n")
        fixture = caller_admission(self, self.root, self.environment)
        requests: list[wire.AdmitRequest | wire.PlacementRequest | wire.VerifyRunSlotRequest] = []
        first_release: list[tuple[wire.ReleaseRequest, tuple[admission_state.VerifyRunSlot, ...]]] = []
        handle = fixture.server.handle_request

        def record(request: wire.Request, connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                   ) -> list[wire.Reply]:
            if isinstance(request, (wire.AdmitRequest, wire.PlacementRequest, wire.VerifyRunSlotRequest)):
                requests.append(request)
            if isinstance(request, wire.ReleaseRequest) and not first_release:
                first_release.append((request, tuple(fixture.server.verify_run_slots.values())))
            return handle(request, connection)

        with mock.patch.object(fixture.server, "handle_request", side_effect=record):
            _ = self.verify("lint", "sample")
            self.assertEqual(len(list(cache.glob("*.pass"))), 1)
            admissions = [request for request in requests
                          if isinstance(request, (wire.AdmitRequest, wire.PlacementRequest))
                          and isinstance(request.identity.verify, records.VerifyCall)]
            self.assertTrue(admissions)
            self.assertFalse(any(isinstance(request, wire.VerifyRunSlotRequest) for request in requests))
            repository = service.profile_repository_name(admissions[0].profile)
            self.assertEqual(repository, "sample")
            (release, slots), = first_release
            slot, = slots
            self.assertEqual(slot.repository, repository)
            self.assertEqual(slot.use, admission_state.PendingVerifyGrants(frozenset({release.reservation})))
            _ = write_config_fixture(config, f"lanes.natedev.{repository}=0\n")
            requests.clear()

            result = self.verify("lint", "sample")
            self.assertIn("PASS (recorded)", result.stdout)
            self.assertFalse(requests)

    def name_fixture_repository(self, name: str) -> None:
        # Make the fixture a real repository with its own origin.
        # An empty .git lets Git read the checkout that holds the temporary folder (rule 18).
        # The fixture git stub sends only the origin lookup to real Git.
        git = shutil.which("git")
        assert git is not None
        git_settings = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        for arguments in (["init", "-q", str(self.root)],
                          ["-C", str(self.root), "remote", "add", "origin", f"https://example.invalid/fixture/{name}.git"]):
            _ = subprocess.run([git, *arguments], check=True, env={**os.environ, **git_settings},
                               capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        self.environment.update(git_settings)
        self.write_shell(self.root / "bin" / "git", f'''
case " $* " in
    *" remote get-url origin "*) exec {shlex.quote(git)} "$@" ;;
esac
''' + GIT_STUB)

    def test_fixed_and_formatted_tree_is_cached(self) -> None:
        cache = self.dirty_cache()
        formatted = "pub fn value() -> u8 {\n    2\n}\n"
        self.environment.update({
            "TEST_CLIPPY_FIRST_STATUS": "101",
            "TEST_FIX_SOURCE": "pub fn value()->u8{2}\n",
            "TEST_FMT_SOURCE": formatted,
            "TEST_CLIPPY_EXPECT_SOURCE": formatted,
        })
        result = self.verify("lint", "sample")
        assert_clippy_calls(self, fix_passes=2)
        self.assertEqual((self.root / "src/lib.rs").read_text(encoding="utf-8"), formatted)
        self.assertNotIn("the tree changed while lint ran", result.stdout)
        self.assertEqual(len(list(cache.glob("*.pass"))), 1)

        result = self.verify("lint", "sample")
        self.assertIn("PASS (recorded)", result.stdout)
        self.assertFalse(self.clippy_ran())

    def two_package_cache(self) -> tuple[Path, Path]:
        """Add the package other with a format fault. Only a format of other repairs it."""
        cache = self.dirty_cache()
        source = self.root / "other/src/lib.rs"
        source.parent.mkdir(parents=True)
        _ = source.write_text(UNFORMATTED, encoding="utf-8")
        metadata = cast(CargoWorkspaceMetadata, json.loads(self.environment["TEST_METADATA"]))
        sample = metadata["packages"][0]
        metadata["workspace_members"].append("other-id")
        metadata["packages"].append({
            **sample, "name": "other", "id": "other-id", "manifest_path": str(self.root / "other/Cargo.toml"),
            "targets": [{**sample["targets"][0], "name": "other", "src_path": str(source)}],
        })
        self.environment["TEST_METADATA"] = json.dumps(metadata)
        self.write_executable(self.root / "bin/cargo", CARGO_STUB + f'''
if arguments[:2] == ["+nightly", "fmt"] and ("--all" in arguments or "other" in arguments):
    Path({str(source)!r}).write_text({FORMATTED!r}, encoding="utf-8")
''')
        return cache, source

    def assert_recorded(self, result: subprocess.CompletedProcess[str], recorded: bool) -> None:
        self.assertEqual("(recorded)" in result.stdout, recorded, result.stdout + result.stderr)
        self.assertEqual(self.clippy_ran(), not recorded)

    def test_a_package_pass_answers_only_the_same_package(self) -> None:
        _, source = self.two_package_cache()
        self.assert_recorded(self.verify("lint", "sample"), False)
        self.assertEqual(source.read_text(encoding="utf-8"), UNFORMATTED)
        repeated = self.verify("lint", "sample")
        self.assert_recorded(repeated, True)
        self.assertNotIn("lint covers the workspace", repeated.stdout)
        for arguments in (("lint", "other"), ("lint",)):
            with self.subTest(arguments=arguments):
                _ = source.write_text(UNFORMATTED, encoding="utf-8")
                self.assert_recorded(self.verify(*arguments), False)
                self.assertEqual(source.read_text(encoding="utf-8"), FORMATTED)

    def test_a_workspace_pass_answers_each_package(self) -> None:
        _ = self.two_package_cache()
        self.assert_recorded(self.verify("lint"), False)
        self.assert_recorded(self.verify("lint"), True)
        for package in ("sample", "other"):
            with self.subTest(package=package):
                result = self.verify("lint", package)
                self.assert_recorded(result, True)
                self.assertIn("lint covers the workspace", result.stdout)

    def test_an_old_pass_without_a_scope_does_not_answer_the_workspace(self) -> None:
        cache, source = self.two_package_cache()
        self.assert_recorded(self.verify("lint", "sample"), False)
        record, = cache.glob("*.pass")
        _ = record.rename(cache / f"{record.name.partition('.')[0]}.pass")
        self.assert_recorded(self.verify("lint"), False)
        self.assertEqual(source.read_text(encoding="utf-8"), FORMATTED)

    def assert_failure(self, arguments: tuple[str, ...], status: int, recorded: bool, taplo_status: int = 0) -> None:
        with self.subTest(arguments=arguments, recorded=recorded):
            result = self.invoke_verify(*arguments, cwd=self.root, taplo_status=taplo_status)
            self.assertEqual(result.returncode, status, result.stdout + result.stderr)
            self.assertEqual("(recorded)" in result.stdout, recorded, result.stdout + result.stderr)

    def test_a_workspace_tool_failure_answers_each_lint(self) -> None:
        cache, _ = self.two_package_cache()
        cargo = self.root / "bin/cargo"
        _ = cargo.write_text(cargo.read_text(encoding="utf-8") + '''
if arguments[:1] == ["mend"]:
    raise SystemExit(int(os.environ["TEST_MEND_STATUS"]))
''', encoding="utf-8")
        for tool, status in (("mend", 1), ("clippy", 43), ("taplo", 1)):
            with self.subTest(tool=tool):
                taplo_status = status if tool == "taplo" else 0
                for name in ("mend", "clippy"):
                    self.environment[f"TEST_{name.upper()}_STATUS"] = str(status if name == tool else 0)
                self.assert_failure(("lint", "sample", "--no-cache"), status, False, taplo_status)
                for arguments in (("lint", "sample"), ("lint", "other"), ("lint",)):
                    self.assert_failure(arguments, status, True, taplo_status)
                self.environment.update({"TEST_MEND_STATUS": "0", "TEST_CLIPPY_STATUS": "0"})
                self.assert_recorded(self.verify("lint", "sample", "--no-cache"), False)
                self.assertEqual(list(cache.glob("*.fail")), [])

    def test_a_rustfmt_failure_answers_only_the_same_call(self) -> None:
        cache, _ = self.two_package_cache()
        cargo = self.root / "bin/cargo"
        fixture = cargo.read_text(encoding="utf-8")
        _ = cargo.write_text(fixture + '''
if arguments[:2] == ["+nightly", "fmt"] and "--version" not in arguments:
    raise SystemExit(1)
''', encoding="utf-8")
        for arguments in (("lint", "sample"), ("lint", "other"), ("lint",)):
            for recorded in (False, True):
                self.assert_failure(arguments, 1, recorded)
        _ = cargo.write_text(fixture, encoding="utf-8")
        self.assert_recorded(self.verify("lint", "sample", "--no-cache"), False)
        self.assertEqual(list(cache.glob("*.fail")), [])
        self.assertEqual([log.stem for log in cache.glob("*.log")], [record.stem for record in cache.glob("*.pass")])


if __name__ == "__main__":
    _ = unittest.main()
