"""Call the routing parser without a complete verify run."""

import json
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
from scripts.build_queue.admission_wire import NAMED_MACHINES_RULE
from scripts.build_queue import run_ask_texts
from scripts.direct.verify_machine_pin_test_support import FIXTURE_PIN_READER, PARSER_FUNCTIONS, PIN_ENVIRONMENT, machine_pin

# parse_routing_arguments reads the producer's pin through these functions (List 2602).


class VerifyArgumentParserTests(unittest.TestCase):
    def package_run(self, *arguments: str) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = test_verify_mac_arguments.NextestArgumentTests.compose_script(
                root, "verify_option_takes_value", "parse_command_arguments", "run_local_test",
                "finish_local_test", "finish_run",
            ) + r'''
run() {
    printf '%s\0' "$@" >> calls
    printf '\n' >> calls
    tee log >&2 <<'OUTPUT'
    PASS [0.01s] (1/3) tui_pane first
    PASS [0.02s] (2/3) cargo-tile::integration second
    TRY 2 PASS [0.03s] (3/3) cargo-tile third
    Summary [0.06s] 3 tests run: 3 passed, 0 skipped
OUTPUT
}
PINNED_TARGET=hana-gpu NEXTEST_PROFILE=
parse_command_arguments "$@"
compose_nextest_args
[[ "$PKG" == "$1" ]]
run_local_test
RUN_LOG=log RUN_STARTED=0 EXIT_STATUS=0 CACHE_DIR=
build_seconds() { echo 0; }
note_event() { :; }
finish_run completed
'''
            names = ["tui_pane", "cargo-tile", "cargo-port"]
            _ = (root / "cargo-metadata").write_text(json.dumps({
                "workspace_root": directory, "workspace_members": names,
                "packages": [{"id": name, "name": name, "features": {},
                              "targets": [{"name": name, "kind": ["lib"], "test": True}]} for name in names],
            }))
            result = subprocess.run(
                ["bash", "-e", "-c", script, "package-test", *arguments], cwd=root,
                env=verify_test_environment(), text=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS,
            )
            calls = root / "calls"
            lines = calls.read_text().splitlines() if calls.exists() else []
            return result, [line.rstrip("\0").split("\0") for line in lines]

    def test_one_package_keeps_the_nextest_arguments(self) -> None:
        result, calls = self.package_run("tui_pane")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [["cargo", "nextest", "run", "--no-fail-fast", "--workspace", "--lib",
                                  "-E", "package(tui_pane)", "--no-tests=warn"]])
        self.assertEqual(result.stdout, "")

    def test_three_packages_use_one_call_and_keep_only_the_nextest_summary(self) -> None:
        result, calls = self.package_run("tui_pane,cargo-tile,cargo-port")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:3], ["cargo", "nextest", "run"])
        self.assertEqual(calls[0].count("--lib"), 1)
        self.assertEqual(calls[0][calls[0].index("-E") + 1],
                         "(package(=tui_pane) | package(=cargo-tile) | package(=cargo-port))")
        self.assertNotIn("--status-level", calls[0])
        self.assertNotIn("--show-progress", calls[0])
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr.splitlines(), [
            "    PASS [0.01s] (1/3) tui_pane first",
            "    PASS [0.02s] (2/3) cargo-tile::integration second",
            "    TRY 2 PASS [0.03s] (3/3) cargo-tile third",
            "    Summary [0.06s] 3 tests run: 3 passed, 0 skipped",
        ])

    def test_invalid_package_lists_stop_before_cargo(self) -> None:
        empty = "verify.sh: the package list contains an empty name."
        for arguments, message in (
            (("tui_pane,cargo-port", "--features", "tui_pane/fast debug"),
             "verify.sh: use --features package/feature for several packages."),
            (("tui_pane,unknown",), "verify.sh: package unknown not found in workspace"),
            ((",tui_pane",), empty), (("tui_pane,",), empty), (("tui_pane,,cargo-port",), empty),
            (("tui_pane,cargo-port,tui_pane",), "verify.sh: repeated package: tui_pane"),
            (("tui_pane,cargo-port", "--test", "smoke"), "verify.sh: --test accepts only one package."),
        ):
            with self.subTest(arguments=arguments):
                result, calls = self.package_run(*arguments)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stderr.splitlines(), [message])
                self.assertEqual(calls, [])

    def test_admission_probe_skips_package_report_and_cache(self) -> None:
        script = shell_functions(Path(__file__).with_name("verify.sh"), "finish_run") + """
VERIFY_MULTI_TEST=1 VERIFY_PACKAGE=a,b RUN_LOG=log EXIT_STATUS=0
CACHE_DIR=. BUILDLOG_FIRST_STEP_REQUEST=request
cache_record() { echo cached; }
finish_run completed
[[ ! -e log && -z "$RUN_LOG" ]]
"""
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "log").touch()
            result = subprocess.run(
                ["bash", "-e", "-c", script], cwd=directory, env=verify_test_environment(),
                capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), [])

    def test_verify_refuses_an_invalid_verb_list_before_setup(self) -> None:
        script = Path(__file__).with_name("verify.sh")
        cases = (("test,unknown",), ("test,build",), ("test,",), ("test,,doc",),
                 ("test,lint", "--test", "one"), ("test,lint", "+"), ("test,lint", "a,b"))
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

    def test_parser_takes_the_producer_pin_and_refuses_each_machine_flag(self) -> None:
        script = shell_functions(Path(__file__).with_name("verify.sh"), *PARSER_FUNCTIONS) + FIXTURE_PIN_READER + '''
CMD=test
VERIFY_CALL_ENVIRONMENT=()
parse_routing_arguments "$@"
set -- "${ARGS[@]}"
printf '%s\\n' "$MAC_ONLY" "$MAC_REASON" "$LOCAL_ONLY" "$NO_CACHE" "$PINNED_TARGET" "$@"
'''
        with tempfile.TemporaryDirectory() as directory:
            _, pinned = machine_pin(("--mac", "macOS graphics"))
            accepted = subprocess.run(
                ["bash", "--noprofile", "--norc", "-c", script, "parser-test", "--no-cache", "sample", "exact test"],
                env={**verify_test_environment(), **pinned},
                cwd=directory, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
            )
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertEqual(accepted.stdout.splitlines(),
                             ["1", "producer fixture producer: macOS graphics", "0", "1", "", "sample", "exact test"])
            self.assertEqual(accepted.stderr, "")
            # List 2602 (nate, Dec 9 09:05): each removed flag is refused with the approved line.
            for flag in ("--mac", "--local", "--target"):
                with self.subTest(flag=flag):
                    refused = subprocess.run(
                        ["bash", "--noprofile", "--norc", "-c", script, "parser-test", "sample", flag, "value"],
                        env={**verify_test_environment(), **pinned},
                        cwd=directory, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
                    )
                    self.assertEqual(refused.returncode, 2)
                    self.assertEqual(refused.stdout, "")
                    self.assertEqual(refused.stderr, f"verify.sh: {flag} refused: {NAMED_MACHINES_RULE}\n")

    def test_routing_parser_uses_the_shared_value_declaration(self) -> None:
        parser = shell_functions(Path(__file__).with_name("verify.sh"), *PARSER_FUNCTIONS) + FIXTURE_PIN_READER
        # The removed machine flags still take a value, so a saved command parses; verify.sh refuses them.
        refused_options = {"--target", "--mac", "--local"}
        routing_options = {
            "--env": ("COLOR", "mac"),
            "--fetch": ("target/shots", "mac"),
            "--outside-daily-limit": ("Nate approved this run", "hana-gpu"),
            "--gpu-tests": ("only", ""),
        }
        command_options = {
            "--tree", "--test", "--name", "--run-ignored", "--features", "--filter", "--bin", "--example",
            "--box-type", "--region",
        }
        # verify.sh takes --one-machine out of the words before it reads the routing words (List 2602).
        run_options = {run_ask_texts.ASK_ARGUMENT}
        self.assertEqual(verify_value_options(), routing_options.keys() | command_options | refused_options | run_options)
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
            for flag in sorted(verify_value_options() - refused_options - run_options):
                with self.subTest(flag=flag):
                    value, machine = routing_options.get(flag, ("value", ""))
                    words = (flag, value)
                    pin = f"{machine}\tfixture producer\tproof" if machine else ""
                    result = subprocess.run(
                        ["bash", "--noprofile", "--norc", "-c", script, "verify-parser", *words],
                        env={**environment, PIN_ENVIRONMENT: pin}, cwd=directory, capture_output=True, text=True,
                        check=False, timeout=TEST_HANG_GUARD_SECS,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    retained = words if flag in command_options else ()
                    self.assertEqual(result.stdout.splitlines(), ["sample", *retained, "sample", *words])

    def test_one_machine_needs_a_reason_and_a_gpu_run_needs_a_gpu_machine(self) -> None:
        # List 2602: the reason is an argument of the run; the producer's machine is checked after the answer.
        verify = Path(__file__).with_name("verify.sh")
        with tempfile.TemporaryDirectory() as directory:
            for words in (("test", "--one-machine"), ("test", "--one-machine", " "), ("test", "--one-machine", "--no-cache")):
                with self.subTest(words=words):
                    refused = subprocess.run(["bash", str(verify), *words], env=verify_test_environment(), cwd=directory,
                                             capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=False)
                    self.assertEqual((refused.returncode, refused.stderr),
                                     (2, "verify.sh: --one-machine needs the reason in words.\n"))
            script = shell_functions(verify, *PARSER_FUNCTIONS) + FIXTURE_PIN_READER + '''
CMD=test GPU_TEST_MODE=only GPU_TEST_TARGETS="mac hana-gpu"
VERIFY_CALL_ENVIRONMENT=()
parse_routing_arguments sample
'''
            for machine, status in (("hana-gpu", 0), ("mac", 0), ("mac-linux", 2)):
                with self.subTest(machine=machine):
                    _, pinned = machine_pin(("--target", machine))
                    result = subprocess.run(["bash", "-c", script], env={**verify_test_environment(), **pinned}, cwd=directory,
                                            capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=False)
                    self.assertEqual(result.returncode, status, result.stderr)
                    if status:
                        self.assertIn("mac-linux is outside gpu_test_targets", result.stderr)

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
                "parse_command_arguments") + FIXTURE_PIN_READER + r'''
VERIFY_START_DIR=$1
CMD=$2
shift 2
read_gpu_test_options "$CMD" "$@"
if [[ -n "$GPU_TEST_MODE" ]]; then read_gpu_test_config "$GPU_TEST_MODE" "$GPU_TEST_PIN"; fi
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
