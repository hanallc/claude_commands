"""Call the routing parser without a complete verify run."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from scripts.build_queue.queue_wait import verify_value_options
from scripts.direct import test_verify_mac_arguments
from scripts.lib.helper_tree_test_support import verify_test_environment
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


class VerifyArgumentParserTests(unittest.TestCase):
    def test_verify_refuses_an_invalid_verb_list_before_setup(self) -> None:
        script = Path(__file__).with_name("verify.sh")
        cases = (("test,unknown",), ("test,build",), ("test,",), ("test,,doc",),
                 ("test,lint", "--test", "one"), ("test,lint", "+"))
        with tempfile.TemporaryDirectory() as directory:
            trace = Path(directory) / "trace"
            environment = {**verify_test_environment(), "VERIFY_PY_TRACE": str(trace)}
            for words in cases:
                with self.subTest(words=words):
                    result = subprocess.run(["bash", str(script), *words], cwd=directory,
                                            env=environment, capture_output=True, text=True,
                                            timeout=TEST_HANG_GUARD_SECS, check=False)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertEqual(result.stdout, "")
                    message, = result.stderr.splitlines()
                    self.assertIn("verb list", message)
                    self.assertIn("test, lint, doc", message)
            self.assertEqual(list(Path(directory).glob("trace*")), [])

    def test_valid_step_list_passes_precheck_without_cargo_on_path(self) -> None:
        script = Path(__file__).with_name("verify.sh")
        bash = shutil.which("bash")
        env = shutil.which("env")
        assert bash is not None and env is not None
        with tempfile.TemporaryDirectory() as directory:
            tools = Path(directory) / "bin"
            tools.mkdir()
            (tools / "env").symlink_to(env)
            environment = {**verify_test_environment(), "PATH": str(tools)}
            result = subprocess.run([bash, str(script), "check", "sample", "+", "lint"], cwd=directory,
                                    env=environment, capture_output=True, text=True,
                                    timeout=TEST_HANG_GUARD_SECS, check=False)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("has no Cargo.toml", result.stderr)

    def test_gpu_test_selection_passes_precheck_in_both_list_forms(self) -> None:
        script = Path(__file__).with_name("verify.sh")
        cases = (("test,lint", "sample", "--gpu-tests", "only"),
                 ("test,lint", "--gpu-tests", "none"),
                 ("check", "+", "test", "--gpu-tests", "none"))
        with tempfile.TemporaryDirectory() as directory:
            _ = (Path(directory) / "build_targets.conf").write_text(
                "gpu_test_filter=group(=gpu) | group(/^gpu-/)\ngpu_test_targets=mac natedev hana-gpu\n")
            environment = {**verify_test_environment(), "CONF_DIR": directory}
            for arguments in cases:
                with self.subTest(arguments=arguments):
                    result = subprocess.run(["bash", str(script), *arguments], cwd=directory, env=environment,
                        capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=False)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("has no Cargo.toml", result.stderr)

    def test_parser_accepts_routing_flags_and_refuses_a_missing_reason(self) -> None:
        script = shell_functions(Path(__file__).with_name("verify.sh"),
                                 "verify_option_takes_value", "parse_routing_arguments") + '''
CMD=test
VERIFY_CALL_ENVIRONMENT=()
parse_routing_arguments "$@"
set -- "${ARGS[@]}"
printf '%s\\n' "$NEEDS_MACOS" "$MAC_REASON" "$NEEDS_THIS_HOST" "$NO_CACHE" "$PINNED_TARGET" "$@"
'''
        with tempfile.TemporaryDirectory() as directory:
            accepted = subprocess.run(
                ["bash", "--noprofile", "--norc", "-c", script, "parser-test",
                 "--macos", "macOS graphics", "--no-cache", "sample", "exact test"],
                env=verify_test_environment(),
                cwd=directory, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
            )
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertEqual(accepted.stdout.splitlines(),
                             ["1", "macOS graphics", "0", "1", "", "sample", "exact test"])
            self.assertEqual(accepted.stderr, "")
            refused = subprocess.run(
                ["bash", "--noprofile", "--norc", "-c", script, "parser-test", "sample", "--macos"],
                env=verify_test_environment(),
                cwd=directory, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
            )
            self.assertEqual(refused.returncode, 2)
            self.assertEqual(refused.stdout, "")
            self.assertEqual(refused.stderr,
                             'verify.sh: --macos needs a reason. Explain why the command needs macOS.\n')

    def test_routing_parser_uses_the_shared_value_declaration(self) -> None:
        parser = shell_functions(Path(__file__).with_name("verify.sh"),
                                 "verify_option_takes_value", "parse_routing_arguments")
        routing_options = {
            "--target": ("natedev", ()),
            "--macos": ("macOS graphics", ()),
            "--this-host": ("Linux API", ()),
            "--env": ("COLOR", ("--macos", "macOS graphics")),
            "--fetch": ("target/shots", ("--macos", "macOS graphics")),
            "--outside-daily-limit": ("Nate approved this run", ("--target", "hana-gpu")),
            "--gpu-tests": ("only", ()),
        }
        command_options = {
            "--tree", "--test", "--name", "--run-ignored", "--features", "--filter", "--bin", "--example",
            "--box-type", "--region",
        }
        retired_options = {"--mac", "--local"}
        self.assertEqual(verify_value_options(), routing_options.keys() | command_options | retired_options)
        script = parser + r'''
set -eu
CMD=test
VERIFY_CALL_ENVIRONMENT=(COLOR=blue)
verify_option_takes_value "$1"
( parse_routing_arguments sample "$@"; printf '%s\n' "${ARGS[@]}" )
verify_option_takes_value() { return 1; }
parse_routing_arguments sample "$@"
printf '%s\n' "${ARGS[@]}"
'''
        environment = verify_test_environment()
        with tempfile.TemporaryDirectory() as directory:
            _ = subprocess.run(["git", "init", "-q", directory], env=environment,
                               check=True, timeout=TEST_HANG_GUARD_SECS)
            _ = (Path(directory) / ".gitignore").write_text("target/\n")
            for flag in sorted(verify_value_options() - retired_options):
                with self.subTest(flag=flag):
                    value, other_flags = routing_options.get(flag, ("value", ()))
                    words = (flag, value, *other_flags)
                    result = subprocess.run(
                        ["bash", "--noprofile", "--norc", "-c", script, "verify-parser", *words],
                        env=environment, cwd=directory, capture_output=True, text=True,
                        check=False, timeout=TEST_HANG_GUARD_SECS,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    retained = words if flag in command_options else ()
                    self.assertEqual(result.stdout.splitlines(), ["sample", *retained, "sample", *words])

    def test_gpu_test_selection_joins_the_nextest_expression(self) -> None:
        gpu = "(group(=gpu) | group(/^gpu-/))"
        cases = (
            ("test", ("sample",), "package(sample)", True),
            ("test", ("sample", "--gpu-tests", "only"), f"package(sample) & {gpu}", True),
            ("test", ("--filter", "alpha", "--filter", "beta", "--gpu-tests", "none"),
             f"(test(alpha) | test(beta)) & not {gpu}", False),
            ("test", ("sample", "--test", "integration_suite", "--gpu-tests", "only"),
             f"package(sample) & {gpu}", False),
            ("test", ("--run-ignored", "only", "--gpu-tests", "only"), gpu, False),
            ("final", ("--gpu-tests", "none"), f"not {gpu}", True),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _ = (root / "build_targets.conf").write_text(
                "gpu_test_filter=group(=gpu) | group(/^gpu-/)\ngpu_test_targets=mac natedev hana-gpu\n")
            script = test_verify_mac_arguments.NextestArgumentTests.compose_script(root,
                "verify_option_takes_value", "read_gpu_test_options", "read_gpu_test_config",
                "parse_command_arguments") + r'''
VERIFY_START_DIR=$1
CMD=$2
shift 2
read_gpu_test_options "$CMD" "$@"
if [[ -n "$GPU_TEST_MODE" ]]; then read_gpu_test_config "$GPU_TEST_MODE" "$PINNED_TARGET"; fi
parse_command_arguments "$@"
if [[ "$CMD" == test ]]; then
    compose_nextest_args
    printf '%s\n' "${NEXTEST_ARGS[@]}"
else
    printf '%s\n' "$GPU_TEST_SELECTION"
fi
'''
            environment = {**verify_test_environment(), "CONF_DIR": directory}
            for verb, arguments, expression, warn in cases:
                with self.subTest(verb=verb, arguments=arguments):
                    result = subprocess.run(["bash", "-e", "-c", script, "compose-test",
                                            str(Path(__file__).resolve().parent), verb, *arguments],
                        env=environment, cwd=root, capture_output=True, text=True, check=False,
                        timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    words = result.stdout.splitlines()
                    if verb == "final":
                        self.assertEqual(words, [expression])
                        continue
                    self.assertEqual(words[words.index("-E") + 1], expression)
                    self.assertEqual("--no-tests=warn" in words, warn)
                    for flag in ("--test", "--run-ignored"):
                        if flag in arguments:
                            self.assertEqual(words[words.index(flag) + 1], arguments[arguments.index(flag) + 1])
                    if "--gpu-tests" not in arguments:
                        self.assertEqual(words, ["--no-fail-fast", "--workspace", "--lib",
                            "--test", "integration_suite", "-E", "package(sample)", "--no-tests=warn"])

    def test_verify_refuses_invalid_gpu_selection_before_setup(self) -> None:
        script = Path(__file__).with_name("verify.sh")
        value_error = "verify.sh: use --gpu-tests only or --gpu-tests none once."
        verb_error = "verify.sh: --gpu-tests applies only to test and final."
        cases = (
            (("test", "--gpu-tests"), value_error),
            (("test", "--gpu-tests", "both"), value_error),
            (("check", "--gpu-tests", "only"), verb_error),
            (("check", "+", "lint", "--gpu-tests", "none"), verb_error),
            (("test", "--gpu-tests", "only", "+", "lint", "--gpu-tests", "none"), verb_error),
            (("lint,doc", "sample", "--gpu-tests", "only"), verb_error),
            (("test,lint", "--gpu-tests", "both"), value_error),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            trace = root / "trace"
            config = root / "build_targets.conf"
            environment = {**verify_test_environment(), "CONF_DIR": directory, "VERIFY_PY_TRACE": str(trace)}
            for arguments, error in cases:
                with self.subTest(arguments=arguments):
                    result = subprocess.run(["bash", str(script), *arguments], cwd=root, env=environment,
                        capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=False)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertEqual(result.stderr.splitlines(), [error])
            bash = shutil.which("bash")
            env = shutil.which("env")
            assert bash is not None and env is not None
            tools = root / "bin"
            tools.mkdir()
            (tools / "bash").symlink_to(bash)
            (tools / "env").symlink_to(env)
            (tools / "python3").symlink_to(sys.executable)
            _ = (root / "Cargo.toml").write_text("[workspace]\n")
            environment.update(PATH=str(tools), IN_NIX_SHELL="1", TMPDIR=directory)
            for contents in ("targets=natedev\n", "gpu_test_filter=\n"):
                with self.subTest(config=contents):
                    _ = config.write_text(contents)
                    result = subprocess.run([bash, str(script), "check", "+", "test", "--gpu-tests", "none"],
                        cwd=root, env=environment, capture_output=True, text=True,
                        timeout=TEST_HANG_GUARD_SECS, check=False)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertEqual(result.stderr.splitlines(), [f"verify.sh: {config}: gpu_test_filter requires a value"])
            self.assertEqual(list(root.glob("trace*")), [])


if __name__ == "__main__":
    _ = unittest.main()
