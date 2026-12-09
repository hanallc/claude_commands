"""Check release unit-test harness builds with a private queue and fake Cargo."""
from __future__ import annotations

import json
import subprocess
import unittest

from scripts.build_queue.admission_test_support import caller_admission
from scripts.direct.verify_token_wait_test_support import VERIFY, VerifyTokenWaitFixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.cargo_artifacts import runnable_harnesses


def artifact(path: str | None, *, package: str = "sample", name: str = "sample-app",
             kind: str = "bin", test: bool = True) -> dict[str, object]:
    return {"reason": "compiler-artifact", "package_id": f"path+file:///slot#{package}@0.1.0",
            "target": {"name": name, "kind": [kind]}, "profile": {"test": test}, "executable": path}


class CargoArtifactTests(unittest.TestCase):
    def test_reads_both_package_id_formats(self) -> None:
        old = {**artifact("/bin/sh"), "package_id": "sample 0.1.0 (path+file:///slot)"}
        current = {**artifact("/bin/sh"), "package_id": "path+file:///slot/sample#0.1.0"}
        for message in (old, current):
            with self.subTest(package_id=message["package_id"]):
                self.assertEqual(runnable_harnesses(("not JSON", json.dumps(message)),
                                                    "sample", "sample-app", ["bin"]), {"/bin/sh"})


class VerifyBuildTests(VerifyTokenWaitFixture):
    def executable(self, name: str, *, mode: int = 0o755) -> str:
        path = self.root / "target" / "release" / "deps" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        path.chmod(mode)
        return str(path)

    def harness_environment(self, *artifacts: dict[str, object]) -> dict[str, str]:
        environment = self.build_stub([{"name": "sample-app", "kind": ["bin"]},
                                       {"name": "sample_library", "kind": ["rlib"]}])
        cargo = self.root / "stubs" / "cargo"
        _, _, build_stub = cargo.read_text().partition("\n")
        _ = cargo.write_text(r'''#!/bin/sh
if [ "$1" = test ]; then
    printf '%s\n' "$*" >> "$CARGO_CALLS"
    printf '%s\n' "$TEST_CARGO_ARTIFACTS"
    printf '%s\n' "${TEST_CARGO_DIAGNOSTICS:-}" >&2
    exit "${TEST_CARGO_STATUS:-0}"
fi
if [ "$1" = metadata ]; then
    printf 'metadata\n' >> "$METADATA_CALLS"
fi
''' + build_stub, encoding="utf-8")
        return {**environment, "TEST_CARGO_ARTIFACTS": "\n".join(map(json.dumps, artifacts))}

    def test_reports_the_release_harness_after_admission_and_the_token(self) -> None:
        _ = self.executable("sample-app-stale")
        binary = self.executable("sample-app with spaces")
        library = self.executable("sample_library-abcdef")
        environment = self.harness_environment(
            artifact(binary), artifact(library, name="sample_library", kind="rlib"), artifact(binary),
            artifact(library, package="other"), artifact(library, name="other"),
            artifact(library, kind="example"), artifact(library, test=False), artifact(None),
        )
        environment["TEST_CARGO_DIAGNOSTICS"] = json.dumps(artifact(library))
        admission = caller_admission(self, self.root, self.environment)
        for selector, path in ((("--bin", "sample-app", "--locked"), binary), (("--lib",), library)):
            with self.subTest(selector=selector):
                (self.root / "cargo-calls").unlink(missing_ok=True)
                result = self.build(environment, "--test-harness", "--release", "--attached",
                                    "--this-host", "measure.py runs the executable here", *selector)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout, f"binary: {path}\n")
                self.assertIn(environment["TEST_CARGO_DIAGNOSTICS"], result.stderr)
                words = ("test", "--no-run", "--release", "-p", "sample", *selector,
                         "--message-format=json-render-diagnostics")
                self.assertEqual((self.root / "cargo-calls").read_text().split(), list(words))
                self.assertFalse((self.root / "board" / "locks" / "cargo.d").exists())
        self.assertEqual((self.root / "board" / "board.log").read_text().count("claim: token cargo acquired"), 2)
        with admission.loop_turn():
            assignments = tuple(admission.server.assignments.values())
        self.assertEqual(len(assignments), 2)
        self.assertTrue(all(saved.assignment.destination.provider == "local" for saved in assignments))

    def test_requires_one_runnable_harness_from_successful_cargo(self) -> None:
        first = self.executable("first")
        second = self.executable("second")
        non_executable = self.executable("non-executable", mode=0o644)
        for case, paths, cargo_status, expected_status in (
            ("missing", (), 0, 1), ("ambiguous", (first, second), 0, 1),
            ("non-executable", (non_executable,), 0, 1), ("relative", ("target/first",), 0, 1),
            ("failed", (first,), 101, 101),
        ):
            with self.subTest(case=case):
                environment = self.harness_environment(*(artifact(path) for path in paths))
                environment["TEST_CARGO_STATUS"] = str(cargo_status)
                diagnostic = "binary: this line came from Cargo stderr"
                environment["TEST_CARGO_DIAGNOSTICS"] = diagnostic
                result = self.build(environment, "--test-harness", "--release", "--bin", "sample-app")
                self.assertEqual(result.returncode, expected_status, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn(diagnostic, result.stderr)
                if cargo_status == 0:
                    self.assertIn("expected one runnable test harness", result.stderr)

    def test_refuses_invalid_harness_requests_before_placement(self) -> None:
        environment = self.harness_environment()
        admission = caller_admission(self, self.root, self.environment)
        for arguments in (
            ("--release", "--lib"), ("sample", "--release"), ("sample", "--lib"),
            ("sample", "--release", "--lib", "--bin", "sample-app"),
            ("sample", "--release", "--lib", "--macos", "benchmark"),
            ("sample", "--release", "--lib", "--target", "fixture-ssh"),
        ):
            with self.subTest(arguments=arguments):
                result = subprocess.run(["bash", str(VERIFY), "build", "--test-harness", *arguments],
                                        cwd=self.root, env=environment, capture_output=True, text=True,
                                        check=False, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        with admission.loop_turn():
            self.assertFalse(admission.server.assignments)
        self.assertFalse((self.root / "cargo-calls").exists())
        self.assertFalse((self.root / "metadata-calls").exists())


if __name__ == "__main__":
    _ = unittest.main()
