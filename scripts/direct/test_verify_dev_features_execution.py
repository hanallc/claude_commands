"""Check repo dev-feature arguments through real verify.sh routes."""

from __future__ import annotations

from pathlib import Path
import unittest

from scripts.direct.verify_dev_features_test_support import (
    DEV_ARGUMENTS, VERIFY, DevFeatureFixture, add_dev_features,
)

CHECKOUT_VARIABLE = "PARITY_FIXTURE_CHECKOUT"


def add_claude_checkout(root: Path, packages: str = '["sample"]') -> None:
    with (root / "Cargo.toml").open("a") as manifest:
        _ = manifest.write(f'\n[workspace.metadata.dev.claude_checkout]\nvariable = "{CHECKOUT_VARIABLE}"\n'
                           + f"packages = {packages}\n")


class VerifyDevFeatureExecutionTests(DevFeatureFixture):
    def test_test_and_filtered_test_keep_dev_features_on_the_nextest_invocation(self) -> None:
        add_dev_features(self.root)
        for extra, expression in (((), "package(sample)"),
                                  (("--filter", "changed_test"), "package(sample) & test(changed_test)")):
            with self.subTest(arguments=extra):
                self.clear_calls()
                result = self.verify("test", "sample", *extra)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.calls_made(), [
                    "nextest --version",
                    f"nextest run --no-fail-fast --workspace --lib -E {expression} --features {DEV_ARGUMENTS}"
                    + (" --no-tests=warn" if not extra else ""),
                ])

    def test_final_uses_the_same_dev_features_for_check_and_nextest(self) -> None:
        add_dev_features(self.root)
        result = self.verify("final")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls_made(), [
            f"check --workspace --all-targets --features {DEV_ARGUMENTS}",
            "nextest --version",
            f"nextest run --workspace --tests --features {DEV_ARGUMENTS}",
        ])


class VerifyClaudeCheckoutTests(DevFeatureFixture):
    def checkout_values(self) -> list[str]:
        values = self.calls.with_name(self.calls.name + ".env")
        return values.read_text().splitlines() if values.exists() else []

    def test_listed_package_tests_read_the_claude_checkout_of_verify(self) -> None:
        add_claude_checkout(self.root)
        self.environment["CARGO_ENV_PROBE"] = CHECKOUT_VARIABLE
        result = self.verify("test", "sample")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.checkout_values(), [str(VERIFY.resolve().parents[2])])

    def test_listed_package_tests_run_on_natedev(self) -> None:
        add_claude_checkout(self.root)
        self.environment["CARGO_ENV_PROBE"] = "BUILDLOG_LOCAL_REASON"
        result = self.verify("test", "sample")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.checkout_values(), ["the tests read a ~/.claude checkout"])

    def test_other_packages_and_caller_values_keep_their_environment(self) -> None:
        self.environment["CARGO_ENV_PROBE"] = CHECKOUT_VARIABLE
        for packages, caller, expected in (('["other"]', None, "unset"), ('["sample"]', "/caller", "/caller")):
            with self.subTest(packages=packages, caller=caller):
                self.clear_calls()
                self.calls.with_name(self.calls.name + ".env").unlink(missing_ok=True)
                manifest = self.root / "Cargo.toml"
                original = manifest.read_text()
                self.addCleanup(manifest.write_text, original)
                add_claude_checkout(self.root, packages)
                _ = self.environment.pop(CHECKOUT_VARIABLE, None)
                if caller is not None:
                    self.environment[CHECKOUT_VARIABLE] = caller
                result = self.verify("test", "sample", "--no-cache")
                _ = manifest.write_text(original)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.checkout_values(), [expected])

    def test_malformed_claude_checkout_refuses_before_nextest(self) -> None:
        with (self.root / "Cargo.toml").open("a") as manifest:
            _ = manifest.write('\n[workspace.metadata.dev]\nclaude_checkout = { variable = "1BAD", packages = ["sample"] }\n')
        result = self.verify("test", "sample")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("workspace.metadata.dev.claude_checkout must be a table", result.stderr)
        self.assertNotIn("nextest run", "\n".join(self.calls_made()))


if __name__ == "__main__":
    _ = unittest.main()
