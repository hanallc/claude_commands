"""Check Linux shell caching, execution, and retained claim cleanup."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple, TypedDict, cast, override
import unittest
from unittest import mock

from scripts.lib import build_folders, process_stat, removal_guard
from scripts.lib.build_copies_test_support import private_copy_config
from scripts.lib.helper_tree_test_support import COPY_HELPERS, copy_helpers

from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.copies.copies_test_support import copies_environment
from scripts.direct import result_environment
from scripts.mac_test import eligibility, linux_runner, offload
from scripts.mac_test.offload_test_commands import WORKSPACE_SWEEP_SETTINGS, WorkspaceSweepFixture
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, write_config_fixture


class DiskReading(NamedTuple):
    total: int
    used: int
    free: int


MISSING_PROCESS_CWD = Path()
BASH = shutil.which("bash") or "/bin/bash"


class ToolEvent(TypedDict):
    tool: str
    args: list[str]
    cwd: str
    inputs: list[str]
    environment: dict[str, str]
    warm: bool


# The fake tools are Bash: a Python start for each call cost most of this module's time.
TOOL_STUB = r'''
quote() {
    local value=$1
    value=${value//\\/\\\\}
    value=${value//\"/\\\"}
    value=${value//$'\n'/\\n}
    value=${value//$'\r'/\\r}
    value=${value//$'\t'/\\t}
    REPLY="\"$value\""
}
has_argument() {
    local wanted=$1 argument
    shift
    for argument in "$@"; do [[ $argument == "$wanted" ]] && return 0; done
    return 1
}
tool=${0##*/}
cd -P . || exit 1
arguments="" separator=""
for argument in "$@"; do quote "$argument"; arguments+="$separator$REPLY"; separator=", "; done
inputs=""
if [[ $tool == nix ]]; then
    for argument in "$@"; do
        [[ $argument == *"#"* ]] || continue
        folder=${argument%%#*}
        folder=${folder#path:}
        printf -v folder '%b' "${folder//%/\\x}"
        folder=${folder%/}
        [[ -d $folder ]] || continue
        inputs="" separator=""
        while IFS= read -r -d '' file; do
            [[ -f $file ]] || continue
            quote "${file#"$folder"/}"
            inputs+="$separator$REPLY"
            separator=", "
        done < <(find "$folder" \( -type f -o -type l \) -print0 | LC_ALL=C sort -z)
    done
fi
environment="" separator=""
for name in ${!BUILDLOG_@} ${!LINT_@} ${!TEST_SHELL_@} ${!RUSTUP_@} ${!CARGO_@}; do
    quote "$name"
    environment+="$separator$REPLY: "
    quote "${!name}"
    environment+=$REPLY
    separator=", "
done
warm=false
[[ -e target/warm-proof ]] && warm=true
quote "$tool"
event="{\"tool\": $REPLY, \"args\": [$arguments], "
quote "$PWD"
event+="\"cwd\": $REPLY, \"inputs\": [$inputs], \"environment\": {$environment}, \"warm\": $warm}"
printf '%s\n' "$event" >> "$TOOL_EVENTS"
case $tool in
nix)
    has_argument print-dev-env "$@" || { echo "Unexpected nix command" >&2; exit 1; }
    printf 'export IN_NIX_SHELL=1\nexport TEST_SHELL_PROOF=loaded\n%s\n' "${FAKE_NIX_EXPORTS-}"
    exit "${FAKE_NIX_STATUS:-0}"
    ;;
lint)
    target=${CARGO_TARGET_DIR:-target}
    mkdir -p "$target" || exit 1
    printf 'warm\n' > "$target/warm-proof"
    exit "${FAKE_LINT_STATUS:-0}"
    ;;
rustc)
    [[ $# == 1 && $1 == -V ]] || { echo "Unexpected rustc arguments: $*" >&2; exit 1; }
    printf 'rustc %s\n' "${TEST_SHELL_TOOL_VERSION-fixture}"
    ;;
rustup)
    [[ "$*" == "toolchain install --no-self-update --no-update" && $# == 4 ]] \
        || { echo "Unexpected rustup arguments: $*" >&2; exit 1; }
    if [[ -n ${FAKE_RUSTUP_FAIL-} ]]; then
        echo "error: toolchain download failed" >&2
        exit 1
    fi
    ;;
cargo)
    if [[ "$*" == "metadata --format-version 1 --no-deps" && $# == 4 ]]; then
        [[ -f Cargo.toml ]] || exit 101
        if [[ -n ${FAKE_CARGO_NEEDS_TOOLCHAIN-} && -z ${RUSTUP_TOOLCHAIN-} \
              && ! -f rust-toolchain && ! -f rust-toolchain.toml ]]; then
            echo "error: rustup could not choose a version of cargo to run" >&2
            exit 1
        fi
        if [[ -n ${FAKE_RUSTUP_FAIL-} ]]; then
            echo "error: toolchain is not installed" >&2
            exit 1
        fi
        quote "$PWD"
        workspace=$REPLY
        quote "$PWD/target"
        printf '{"workspace_root": %s, "target_directory": %s}\n' "$workspace" "$REPLY"
        exit 0
    fi
    echo "Unexpected cargo arguments: $*" >&2
    exit 1
    ;;
rm)
    if [[ ${FAKE_RM_FAIL-} == 1 ]]; then
        for argument in "$@"; do [[ $argument == */target ]] && exit 9; done
    fi
    exec -a rm "$TEST_REAL_RM" "$@"
    ;;
*)
    echo "Unexpected fake tool: $tool" >&2
    exit 1
    ;;
esac
'''


class LinuxShellTests(unittest.TestCase):
    root: Path = Path()
    source: Path = Path()
    mirror: Path = Path()
    settings: Path = Path()
    event_path: Path = Path()
    environment: dict[str, str] = {}
    use_real_sweep: bool = False
    identity: eligibility.KnownRepository = eligibility.KnownRepository("phase-copy", "https://example.com/team/hana")

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="linux-runner-")))
        self.source = self.root / "rust/phase-copy"
        self.source.mkdir(parents=True)
        self.settings = self.root / "linux.conf"
        _ = write_config_fixture(self.root / "mac_test.conf", template="mac_test")
        _ = write_config_fixture(self.root / "user_zone.conf")
        _ = write_config_fixture(self.settings,
            "offload=on\nhost=fake-linux\nkinds=test,check,doc\n"
            + "free_floor_gib=10\nbuild_budget_gib=32\ntarget_budget_gib=24\n"
            + "target_budget_gib.hana=31\ntarget_budget_gib.phase-copy=2\n"
            + "devshell.hana=ci\ndevshell.phase-copy=wrong\nskip.hana=test(gpu)\n"
            + "devshell=default\nshell_cache=.local/state/build-target/shells\n"
            + f"shell_timeout_s={TEST_HANG_GUARD_SECS}\n",
            template="mac_test",
        )
        registry = self.root / "build_targets.conf"
        _ = registry.write_text(
            "targets=linux,mac\nkind.linux=ssh\nplatform.linux=linux\nsettings.linux=linux.conf\n"
            + "kind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac.conf\n" + UNREACHABLE_WAIT_FIXTURE
        )
        _ = (self.root / "mac.conf").write_text("offload=on\nhost=fake-mac\nlinux_only.phase-copy=\n")
        _ = (self.root / "lint.conf").write_text(WORKSPACE_SWEEP_SETTINGS)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.root), "XDG_CONFIG_HOME": str(self.root / ".config"),
            "CONF_DIR": str(self.root),
        })))
        _ = self.enterContext(mock.patch.object(Path, "home", return_value=self.root))
        self.mirror = self.root / offload.remote_mirror(self.identity, "linux", 2)
        self.mirror.mkdir(parents=True)
        self.write_input("flake.nix", "{ outputs = _: {}; }\n")
        self.write_input("flake.lock", "{}\n")
        self.write_input("nix/shell.nix", "{}\n")
        self.write_input("src/main.rs", "fn main() {}\n")
        self.write_input(".env", "private fixture\n")
        self.write_input(".git/config", "private remote fixture\n")
        self.event_path = self.root / "events.jsonl"
        tools = self.root / "bin"
        tools.mkdir()
        for tool in ("nix", "rm", "rustup", "cargo"):
            self.write_tool(tools / tool)
        self.write_tool(self.root / ".claude/scripts/lint/lint")
        _ = copy_helpers(self.root, *COPY_HELPERS)
        _ = self.enterContext(mock.patch.object(linux_runner, "boot_identity", return_value="fixture-boot"))
        real_rm = shutil.which("rm")
        if real_rm is None:
            self.fail("The fixture needs the rm executable")
        self.environment = {
            **interpreter_cache_environment(self.root / "cache"),
            "HOME": str(self.root), "XDG_CONFIG_HOME": str(self.root / ".config"),
            "PATH": f"{tools}:/run/current-system/sw/bin:/usr/bin:/bin",
            "TEST_REAL_RM": real_rm,
            "TOOL_EVENTS": str(self.event_path),
            "CONF_DIR": str(self.root),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "lib/python_startup"),
            "BUILDLOG_DIR": str(self.root / "buildlog"),
            "LINT_SWEEP_STATE_DIR": str(self.root / "sweep-state"),
        }

    def build_output(self, folder: str, name: str, used: float, size: int) -> Path:
        tree = self.mirror / folder / "debug"
        digest = hashlib.sha256(name.encode()).hexdigest()[:16]
        fingerprint = tree / ".fingerprint" / f"{name}-{digest}"
        fingerprint.mkdir(parents=True)
        stamp = fingerprint / f"bin-{name}.json"
        _ = stamp.write_text("{}")
        os.utime(stamp, (used, used))
        os.utime(fingerprint, (used, used))
        output = tree / "deps" / f"{name}-{digest}"
        output.parent.mkdir(parents=True, exist_ok=True)
        _ = output.write_bytes(b"x" * size)
        return output

    def write_tool(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(f"#!{BASH}\n" + TOOL_STUB)
        path.chmod(0o755)

    def write_input(self, name: str, contents: str) -> None:
        for root in (self.source, self.mirror):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text(contents)

    def request(self, verb: eligibility.MacVerb = "nextest", words: tuple[str, ...] = ()) -> offload.OffloadRequest:
        return offload.OffloadRequest(
            self.source, "hana", "call with spaces", offload.NO_RESULT_FILE, words, owner="verify",
            verb=verb, target="linux", slot=2, holder_session="fixture-session")

    def execute(self, request: offload.OffloadRequest) -> subprocess.CompletedProcess[str]:
        config = eligibility.read_config(self.settings)
        folder = offload.remote_mirror(self.identity, request.target, request.slot)
        values = {**offload.runner_values(config, request.target), "run_id": request.run_id,
                  "step_kind": request.kind or eligibility.verb_kind(request.verb)}
        if Path(folder).is_absolute():
            values["fixed_folder"] = "1"
        clear_environment = (result_environment.read_policy().clear_remote_environment()
                             if request.verb == "nextest" and request.environment else "")
        arguments = [request.verb, *request.nextest_words]
        output, errors = io.StringIO(), io.StringIO()
        free = int(self.environment.get("FAKE_FREE_GIB", "100")) * 1024 ** 3
        real_run = subprocess.run
        def child(argv: list[str], *, cwd: Path | str = "", check: bool = False,
                  capture_output: bool = False, text: bool = False, timeout: float = TEST_HANG_GUARD_SECS,
                  env: dict[str, str] | None = None, pass_fds: tuple[int, ...] = ()) -> subprocess.CompletedProcess[str]:
            _ = text
            if len(argv) > 2 and argv[1] == "-c" and "sweep.sweep_workspace" in argv[2]:
                if not self.use_real_sweep:
                    return subprocess.CompletedProcess(argv, 0, "", "")
                proc = self.root / "proc"
                proc.mkdir(exist_ok=True)
                argv = [*argv[:2], WorkspaceSweepFixture(proc).python_prefix() + argv[2], *argv[3:]]
            completed = real_run(argv, cwd=cwd or self.root, check=check, capture_output=True,
                                 text=True, timeout=timeout, env=env, pass_fds=pass_fds)
            if not capture_output:
                print(completed.stdout, end="")
                print(completed.stderr, end="", file=sys.stderr)
            return completed

        with mock.patch.dict(os.environ, self.environment, clear=True), \
                mock.patch.object(linux_runner, "slot_run", return_value=nullcontext()), \
                mock.patch.object(subprocess, "run", side_effect=child), \
                mock.patch("shutil.disk_usage", return_value=DiskReading(1000 * 1024 ** 3, 0, free)), \
                redirect_stdout(output), redirect_stderr(errors):
            try:
                status = linux_runner.run(self.root / folder, values, self.identity.policy_name,
                                          request.verb, request.nextest_words, request.call_id,
                                          "sent-tree-key", self.identity.key, request.environment, clear_environment)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(str(error), file=errors)
                status = 1
        return subprocess.CompletedProcess(arguments, status, output.getvalue(), errors.getvalue())

    def events(self, tool: str) -> list[ToolEvent]:
        if not self.event_path.exists():
            return []
        events = [cast(ToolEvent, json.loads(line)) for line in self.event_path.read_text().splitlines()]
        return [event for event in events if event["tool"] == tool]

    def assert_ran(self, request: offload.OffloadRequest) -> ToolEvent:
        result = self.execute(request)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("mac_exit=0", result.stdout)
        events = self.events("lint")
        self.assertTrue(events, result.stdout + result.stderr)
        return events[-1]

    def test_guest_command_uses_the_verify_run_identity(self) -> None:
        request = replace(self.request(verb="check"), run_id="123:456")
        event = self.assert_ran(request)
        self.assertEqual(event["environment"]["BUILDLOG_RUN"], request.run_id)

    def test_guest_uses_the_leased_checkout_and_keeps_cargo_output_inside_it(self) -> None:
        _ = write_config_fixture(self.root / "direct.conf")
        folder = self.root / "guest build/hana/mac-linux"
        folder.parent.mkdir(parents=True)
        _ = self.mirror.rename(folder)
        token = offload.offload_fixed_folder.set(offload.HeldOffloadFolder(folder))
        try:
            request = replace(self.request(verb="nextest"),
                              environment=(("CARGO_TARGET_DIR", str(self.root / "outside")),))
            event = self.assert_ran(request)
            self.assertEqual(event["cwd"], str(folder))
            self.assertEqual(event["environment"]["CARGO_TARGET_DIR"], str(folder / "target"))
            self.assertEqual(event["environment"]["CARGO_BUILD_BUILD_DIR"], str(folder / "target"))
            self.assertFalse((self.root / "outside").exists())
        finally:
            offload.offload_fixed_folder.reset(token)

    def test_fixed_guest_refuses_a_marker_without_a_boot_identity(self) -> None:
        marker = self.mirror / ".linux-run.json"
        _ = marker.write_text(json.dumps({"pid": 2, "start_time": 3, "process_group": 2, "token": "saved"}))
        output = io.StringIO()
        with mock.patch.object(linux_runner, "execute_slot") as execute, redirect_stdout(output):
            status = linux_runner.run(self.mirror, {"fixed_folder": "1"}, "hana", "check", (), "call", "")
        self.assertEqual(status, 75, output.getvalue())
        self.assertIn(linux_runner.STARTUP_REFUSAL_RECORD, output.getvalue())
        execute.assert_not_called()
        self.assertTrue(marker.is_file())

    def test_step_removes_only_old_abandoned_sessions_before_building(self) -> None:
        minutes = eligibility.read_config(self.settings).abandoned_session_minutes
        cases: tuple[tuple[str, int, bool, tuple[str, ...]], ...] = (
            ("debug/incremental/crate/s-old-working", minutes + 2, False, ()),
            ("aarch64-unknown-linux-gnu/debug/incremental/crate/s-old-working", minutes + 2, False, ()),
            ("debug/incremental/crate/s-new-working", 0, True, ()),
            ("aarch64-unknown-linux-gnu/debug/incremental/crate/s-new-working", 0, True, ()),
            ("debug/incremental/crate/s-finished", minutes + 2, True, ()),
            ("aarch64-unknown-linux-gnu/debug/incremental/crate/s-finished", minutes + 2, True, ()),
            *((f"debug/{name}/incremental/crate/s-old-working", minutes + 2, True, ())
              for name in ("deps", "build", ".fingerprint", "examples")),
            ("deep/triple/debug/incremental/crate/s-old-working", minutes + 2, True, ()),
            ("debug/incremental/crate/s-old-working", minutes + 2, True, ("--target-dir", "other-target")),
            ("debug/incremental/crate/s-old-working", minutes + 2, True, ("--target-dir=other-target",)),
            ("", 0, False, ()),
        )
        target = self.mirror / "target"
        for relative, age, keep, words in cases:
            for status in (0, 42):
                with self.subTest(session=relative, words=words, status=status):
                    shutil.rmtree(target, ignore_errors=True)
                    session = target / relative
                    lock = session.with_name(session.name.removesuffix("-working") + ".lock")
                    if relative:
                        session.mkdir(parents=True)
                        _ = (session / "compiler-output").write_text("session data")
                        _ = lock.write_text("session lock")
                        modified = time.time() - age * 60
                        os.utime(session, (modified, modified))
                        os.utime(lock, (modified, modified))
                    self.environment["FAKE_LINT_STATUS"] = str(status)
                    previous_steps = len(self.events("lint"))

                    result = self.execute(self.request(words=words))

                    self.assertEqual((result.returncode, result.stderr), (status, ""), result.stdout)
                    self.assertEqual([line for line in result.stdout.splitlines() if line.startswith("mac_")],
                                     [f"mac_exit={status}", "mac_cleanup=kept"])
                    self.assertEqual(len(self.events("lint")), previous_steps + 1)
                    build_target = self.mirror / "other-target" if words else target
                    self.assertEqual((build_target / "warm-proof").read_text(), "warm\n")
                    if relative:
                        self.assertEqual(session.exists(), keep)
                        self.assertEqual(lock.exists(), keep)
                        if keep:
                            self.assertEqual((session / "compiler-output").read_text(), "session data")
                            self.assertEqual(lock.read_text(), "session lock")

    def test_shell_inputs_exclude_source_build_files_and_private_files(self) -> None:
        self.write_input("target/large-build", "build fixture\n")

        event = self.assert_ran(self.request())

        evaluations = self.events("nix")
        self.assertEqual(len(evaluations), 1)
        self.assertEqual(evaluations[0]["inputs"], ["flake.lock", "flake.nix", "nix/shell.nix"])
        self.assertTrue(any(argument.endswith("#ci") for argument in evaluations[0]["args"]))
        self.assertEqual(event["environment"].get("TEST_SHELL_PROOF"), "loaded")

    def test_forwarded_test_environment_survives_the_development_shell(self) -> None:
        _ = write_config_fixture(self.root / "direct.conf")
        values = {"NO_COLOR": "1", "TERM": "xterm-256color", "COLORTERM": "truecolor",
                  "TERM_PROGRAM": "verify", "COLUMNS": "80", "LINES": "24"}
        self.environment.update(copies_environment(self.root))
        self.environment["FAKE_NIX_EXPORTS"] = "\n".join(
            "export " + name + "=shell-value"
            for name in (*values, "CLICOLOR", "HANA_TARGET_ONLY", "LC_TERMINAL"))
        capture = self.mirror / "received-environment"
        lint = self.root / ".claude/scripts/lint/lint"
        original = lint.read_text()
        _ = lint.write_text(original.replace("tool=${0##*/}\n",
            "for name in $(compgen -e); do printf '%s=%s\\0' \"$name\" \"${!name}\"; done > "
            + shlex.quote(str(capture)) + "\ntool=${0##*/}\n"))
        request = replace(self.request(), environment=tuple(values.items()))
        result = self.execute(request)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        observed = dict(entry.split("=", 1) for entry in capture.read_text().split("\0") if entry)
        self.assertEqual({name: observed[name] for name in values}, values)
        self.assertNotIn("CLICOLOR", observed)
        self.assertNotIn("HANA_TARGET_ONLY", observed)
        self.assertEqual(observed["LC_TERMINAL"], "shell-value")

    def test_pinned_selection_reaches_the_remote_step_environment(self) -> None:
        with mock.patch.dict(os.environ, {"BUILDLOG_PINNED_TARGET": "linux"}):
            event = self.assert_ran(self.request())
        self.assertEqual(event["environment"]["BUILDLOG_TARGET"], "linux")
        self.assertEqual(event["environment"]["BUILDLOG_PINNED_TARGET"], "linux")
        self.assertEqual(event["environment"]["BUILDLOG_SYNC"], "1")
        self.assertEqual(event["cwd"], str(self.mirror))

    def test_linux_command_forwards_repository_identity_only_when_nonempty(self) -> None:
        for key in ("https://example.com/team/hana", "git-root:/source with spaces/hana", ""):
            with self.subTest(key=key):
                self.identity = eligibility.KnownRepository("phase-copy", key)
                mirror = self.root / offload.remote_mirror(self.identity, "linux", 2)
                if mirror != self.mirror:
                    mirror.parent.mkdir(parents=True, exist_ok=True)
                    _ = self.mirror.rename(mirror)
                    self.mirror = mirror
                environment = self.assert_ran(self.request())["environment"]
                if key:
                    self.assertEqual([name for name in environment if name == "BUILDLOG_REPO_IDENTITY"],
                                     ["BUILDLOG_REPO_IDENTITY"])
                    self.assertEqual(environment["BUILDLOG_REPO_IDENTITY"], key)
                else:
                    self.assertNotIn("BUILDLOG_REPO_IDENTITY", environment)

    def test_linux_step_environment_omits_an_empty_repository_identity(self) -> None:
        self.identity = eligibility.KnownRepository(self.identity.name)
        mirror = self.root / offload.remote_mirror(self.identity, "linux", 2)
        mirror.parent.mkdir(parents=True, exist_ok=True)
        _ = self.mirror.rename(mirror)
        self.mirror = mirror

        event = self.assert_ran(self.request())

        self.assertNotIn("BUILDLOG_REPO_IDENTITY", event["environment"])


    def test_unchanged_inputs_reuse_exports_and_the_build_mirror(self) -> None:
        _ = self.assert_ran(self.request())
        self.write_input("src/main.rs", "fn main() { println!(\"changed\"); }\n")

        second = self.assert_ran(self.request())

        self.assertEqual(len(self.events("nix")), 1)
        self.assertTrue(second["warm"])
        self.assertEqual(second["cwd"], str(self.mirror))
        self.assertTrue((self.mirror / "target/warm-proof").is_file())

    def test_another_slot_keeps_a_separate_warm_build_folder(self) -> None:
        _ = self.assert_ran(self.request())
        another = self.root / offload.remote_mirror(self.identity, "linux", 1)
        for name in ("flake.nix", "flake.lock", "nix/shell.nix"):
            path = another / name
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text((self.source / name).read_text())

        first_in_slot = self.assert_ran(replace(self.request(), slot=1))
        again = self.assert_ran(self.request())

        self.assertFalse(first_in_slot["warm"])
        self.assertEqual(first_in_slot["cwd"], str(another))
        self.assertTrue((another / "target/warm-proof").exists())
        self.assertTrue((self.mirror / "target/warm-proof").exists())
        self.assertTrue(again["warm"])

    def test_repository_budget_above_the_build_budget_refuses_execution(self) -> None:
        _ = self.settings.write_text(self.settings.read_text().replace("target_budget_gib.hana=31", "target_budget_gib.hana=33"))

        result = self.execute(self.request())

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.events("lint"))

    def test_shell_content_and_path_changes_invalidate_exports(self) -> None:
        _ = self.assert_ran(self.request())
        self.write_input("nix/shell.nix", "{ changed = true; }\n")
        _ = self.assert_ran(self.request())
        for root in (self.source, self.mirror):
            _ = (root / "nix/shell.nix").rename(root / "nix/renamed.nix")
        _ = self.assert_ran(self.request())

        self.assertEqual(len(self.events("nix")), 3)

    def test_shell_selector_change_invalidates_exports(self) -> None:
        _ = self.assert_ran(self.request())
        _ = self.settings.write_text(self.settings.read_text().replace("devshell.hana=ci", "devshell.hana=other"))

        _ = self.assert_ran(self.request())

        evaluations = self.events("nix")
        self.assertEqual(len(evaluations), 2)
        self.assertTrue(any(argument.endswith("#other") for argument in evaluations[-1]["args"]))

    def test_each_top_level_flake_input_change_invalidates_exports(self) -> None:
        _ = self.assert_ran(self.request())
        for count, name in enumerate(("flake.nix", "flake.lock"), start=2):
            with self.subTest(name=name):
                self.write_input(name, (self.source / name).read_text() + "\n")
                _ = self.assert_ran(self.request())
                self.assertEqual(len(self.events("nix")), count)

    def test_partial_cache_directory_requires_a_new_evaluation(self) -> None:
        key = linux_runner.shell_key(self.mirror, "ci")
        partial = self.root / ".local/state/build-target/shells" / key / "inputs"
        for name in ("flake.nix", "flake.lock", "nix/shell.nix"):
            path = partial / name
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text((self.source / name).read_text())

        event = self.assert_ran(self.request())

        self.assertEqual(len(self.events("nix")), 1)
        self.assertEqual(event["environment"].get("TEST_SHELL_PROOF"), "loaded")

    def test_missing_store_path_in_cached_exports_requires_a_new_evaluation(self) -> None:
        _ = self.assert_ran(self.request())
        exports, = (self.root / ".local/state/build-target/shells").rglob("exports.sh")
        missing = "/nix/store/00000000000000000000000000000000-fixture-collected-shell/bin"
        self.assertFalse(Path(missing).exists())
        _ = exports.write_text(f"export PATH={shlex.quote(missing)}:$PATH\nexport TEST_SHELL_PROOF=stale\n")

        event = self.assert_ran(self.request())

        self.assertEqual(len(self.events("nix")), 2)
        self.assertEqual(event["environment"].get("TEST_SHELL_PROOF"), "loaded")

    def test_failed_evaluation_never_publishes_usable_exports(self) -> None:
        self.environment["FAKE_NIX_STATUS"] = "1"
        first = self.execute(self.request())
        self.assertFalse(self.events("lint"), first.stdout + first.stderr)
        self.assertNotIn("mac_exit=0\n", first.stdout)
        self.assertEqual(list((self.root / ".local/state/build-target/shells").rglob("exports.sh")), [])
        del self.environment["FAKE_NIX_STATUS"]

        _ = self.assert_ran(self.request())

        self.assertEqual(len(self.events("nix")), 2)

    def test_origin_policy_budgets_arguments_and_tree_key_reach_the_linux_gate(self) -> None:
        words = ("-p", "hana", "-E", "test(a) | test(b)", "--", "argument with spaces", "$(touch INJECTION)")

        event = self.assert_ran(self.request(words=words))

        self.assertEqual(event["args"][:4], ["nextest", "-p", "hana", "-E"])
        self.assertIn("not (test(gpu))", event["args"][4])
        self.assertEqual(event["args"][5:], list(words[4:]))
        self.assertNotIn("BUILDLOG_BUILD_BUDGET_GIB", event["environment"])
        self.assertEqual(event["environment"].get("LINT_SWEEP_BUDGET_GIB"), "31")
        self.assertEqual(event["environment"].get("BUILDLOG_SENT_TREE_KEY"), "sent-tree-key")
        self.assertEqual(event["environment"].get("BUILDLOG_REPO_IDENTITY"), self.identity.key)
        self.assertEqual(event["environment"].get("BUILDLOG_CALL_ID"), "call with spaces")
        self.assertFalse((self.mirror / "INJECTION").exists())

    def test_other_clone_names_keep_the_origin_shell_budget_and_skip_settings(self) -> None:
        words = ("-p", "hana", "-E", "test(a)")
        first = self.assert_ran(self.request(words=words))
        self.identity = eligibility.KnownRepository("temporary-clone", "https://example.com/team/hana")

        second = self.assert_ran(replace(self.request(words=words), repo_root=self.root / "rust/temporary-clone"))

        self.assertEqual(first["args"], second["args"])
        self.assertEqual(first["environment"]["LINT_SWEEP_BUDGET_GIB"], "31")
        self.assertEqual(second["environment"]["LINT_SWEEP_BUDGET_GIB"], "31")
        self.assertEqual(len(self.events("nix")), 1)

    def test_all_nextest_filter_forms_combine_the_skip_as_a_valid_expression(self) -> None:
        expression = "test(a) | test(b)"
        expected = f"({expression}) & not (test(gpu))"
        forms = (
            (("-E", expression), ("-E", expected)),
            (("--filter-expr", expression), ("--filter-expr", expected)),
            (("--filterset", expression), ("--filterset", expected)),
            ((f"-E{expression}",), (f"-E{expected}",)),
            ((f"-E={expression}",), (f"-E={expected}",)),
            ((f"--filter-expr={expression}",), (f"--filter-expr={expected}",)),
            ((f"--filterset={expression}",), (f"--filterset={expected}",)),
        )
        for words, combined in forms:
            with self.subTest(words=words):
                event = self.assert_ran(self.request(words=(*words, "--", "literal -E=test(z)")))

                self.assertEqual(event["args"], ["nextest", *combined, "--", "literal -E=test(z)"])

    def test_linux_skip_inserts_a_filter_before_the_test_argument_boundary(self) -> None:
        words = ("-p", "hana", "--", "-E=test(argument)")

        event = self.assert_ran(self.request(words=words))

        self.assertEqual(event["args"], [
            "nextest", "-p", "hana", "-E", "not (test(gpu))", "--", "-E=test(argument)",
        ])

    def test_budget_and_disk_floor_changes_apply_to_the_next_run(self) -> None:
        _ = self.assert_ran(self.request())
        _ = self.settings.write_text(self.settings.read_text().replace("build_budget_gib=32", "build_budget_gib=40")
                                    .replace("target_budget_gib.hana=31", "target_budget_gib.hana=35")
                                    .replace("free_floor_gib=10", "free_floor_gib=200"))

        result = self.execute(self.request())

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("mac_cleanup=0", result.stdout)
        self.assertFalse((self.mirror / "target").exists())
        event = self.events("lint")[-1]
        self.assertNotIn("BUILDLOG_BUILD_BUDGET_GIB", event["environment"])
        self.assertEqual(event["environment"]["LINT_SWEEP_BUDGET_GIB"], "35")

    def assert_budget_review(self, result: subprocess.CompletedProcess[str], target: Path) -> None:
        plans = [Path(line.removeprefix("removal list: ")) for line in result.stdout.splitlines()
                 if line.startswith("removal list: ")]
        self.assertEqual(len(plans), 1, result.stdout + result.stderr)
        [plan] = plans
        self.assertEqual(plan.parent, self.root / removal_guard.LIST_DIRECTORY)
        rows = [removal_guard.ListedEntry.parse(line) for line in plan.read_text().splitlines()]
        self.assertEqual([(row.path, row.fingerprint) for row in rows], [(target, "")])

    def test_slot_budget_lists_only_the_selected_build_folder(self) -> None:
        self.use_real_sweep = True
        _ = self.settings.write_text(self.settings.read_text().replace("target_budget_gib.hana=31", "target_budget_gib.hana=0.0001"))
        old = self.build_output("target", "old", 1, 196608)
        recent = self.build_output("target", "recent", 1_793_570_400, 8192)
        other = self.root / offload.remote_mirror(self.identity, "linux", 1) / "target/retained"
        other.parent.mkdir(parents=True)
        _ = other.write_text("another slot\n")

        result = self.execute(self.request())

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("mac_cleanup=kept", result.stdout)
        self.assert_budget_review(result, self.mirror / "target")
        self.assertTrue(old.exists())
        self.assertTrue(recent.exists())
        self.assertEqual((self.mirror / "target/warm-proof").read_text(), "warm\n")
        self.assertEqual(other.read_text(), "another slot\n")

    def test_budget_lists_output_and_keeps_it_until_the_disk_floor(self) -> None:
        self.use_real_sweep = True
        _ = self.settings.write_text(self.settings.read_text().replace(
            "target_budget_gib.hana=31", "target_budget_gib.hana=0.0001"))
        old = self.build_output("target", "old", 1, 196608)
        recent = self.build_output("target", "recent", 1_793_570_400, 8192)
        neighbor = self.root / offload.remote_mirror(self.identity, "linux", 1) / "target/recent-output"
        neighbor.parent.mkdir(parents=True)
        _ = neighbor.write_text("another slot\n")

        result = self.execute(self.request())

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_budget_review(result, self.mirror / "target")
        self.assertTrue(old.exists())
        self.assertTrue(recent.exists())
        self.assertEqual((self.mirror / "target/warm-proof").read_text(), "warm\n")
        used = sum(path.stat().st_size for path in (self.mirror / "target").rglob("*") if path.is_file())
        self.assertGreater(used, 0.0001 * 1024 ** 3)
        self.assertEqual(neighbor.read_text(), "another slot\n")

        self.environment["FAKE_FREE_GIB"] = "1"
        low_disk = self.execute(self.request())

        self.assertEqual(low_disk.returncode, 0, low_disk.stderr)
        self.assertIn("mac_cleanup=0", low_disk.stdout)
        self.assertFalse((self.mirror / "target").exists())
        self.assertEqual(neighbor.read_text(), "another slot\n")

    def test_explicit_build_folder_budget_keeps_other_slot_files(self) -> None:
        self.use_real_sweep = True
        _ = self.settings.write_text(self.settings.read_text().replace("target_budget_gib.hana=31", "target_budget_gib.hana=0.0001"))
        old = self.build_output("custom-build", "old", 1, 196608)
        recent = self.build_output("custom-build", "recent", 1_793_570_400, 8192)
        self.write_input("target/retained", "default folder\n")

        result = self.execute(self.request(words=("--target-dir", "custom-build")))

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_budget_review(result, self.mirror / "custom-build")
        self.assertTrue(old.exists())
        self.assertTrue(recent.exists())
        self.assertEqual((self.mirror / "custom-build/warm-proof").read_text(), "warm\n")
        self.assertEqual((self.mirror / "target/retained").read_text(), "default folder\n")

    def test_row_73_low_disk_cleanup_refuses_a_former_fixed_folder(self) -> None:
        private = private_copy_config(self.root / "private-build")
        with mock.patch.dict(os.environ, private.environment):
            root = build_folders.build_root()
            with build_folders.fixed_repository_build_folder("hana", machine="mac-linux", unit="verify") as folder:
                _ = (folder / "compiled").write_text("Cargo output")
        target = self.mirror / "custom-build"
        _ = root.rename(target)
        # The runner reads the same private build root, never the live one.
        self.environment.update(private.environment)
        self.environment["FAKE_FREE_GIB"] = "1"

        result = self.execute(self.request(words=("--target-dir", target.name)))

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("mac_cleanup=1", result.stdout)
        self.assertEqual((target / folder.relative_to(root) / "compiled").read_text(), "Cargo output")

    def test_row_73_low_disk_cleanup_reports_the_test_result_with_a_malformed_lease(self) -> None:
        private = private_copy_config(self.root / "private-build")
        with mock.patch.dict(os.environ, private.environment):
            root = build_folders.build_root()
            with build_folders.fixed_repository_build_folder("hana", machine="mac-linux", unit="verify") as folder:
                _ = (folder / "compiled").write_text("Cargo output")
        _ = build_folders.lease_path(folder).write_text("{")
        target = self.mirror / "custom-build"
        _ = root.rename(target)
        # The runner reads the same private build root, never the live one.
        self.environment.update(private.environment)
        self.environment.update({"FAKE_FREE_GIB": "1", "FAKE_LINT_STATUS": "7"})

        result = self.execute(self.request(words=("--target-dir", target.name)))

        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines()[-2:], ["mac_exit=7", "mac_cleanup=1"])
        self.assertIn("invalid build folder lease", result.stderr)
        self.assertEqual((target / folder.relative_to(root) / "compiled").read_text(), "Cargo output")

    def test_explicit_build_folder_cannot_escape_the_selected_slot(self) -> None:
        neighbor = self.root / offload.remote_mirror(self.identity, "linux", 1) / "target/retained"
        neighbor.parent.mkdir(parents=True)
        _ = neighbor.write_text("another slot\n")
        for words in (("--target-dir", f"../{neighbor.parent.parent.name}/target"), (f"--target-dir={neighbor.parent}",)):
            with self.subTest(words=words):
                result = self.execute(self.request(words=words))

                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.events("lint"))
                self.assertEqual(neighbor.read_text(), "another slot\n")

    def test_toolchain_install_runs_in_the_mirror_before_parity_and_work(self) -> None:
        self.write_input("rust-toolchain.toml", '[toolchain]\nchannel = "1.99.0"\ncomponents = ["clippy", "rustfmt"]\n')
        for tool in ("rustc", "cargo"):
            self.write_tool(self.root / "bin" / tool)
        _ = self.settings.write_text(self.settings.read_text() + "parity.rustc=rustc fixture\n")

        result = self.execute(self.request())

        self.assertEqual(result.returncode, 0, result.stderr)
        tools = [cast(ToolEvent, json.loads(line))["tool"] for line in self.event_path.read_text().splitlines()]
        self.assertLess(tools.index("rustup"), tools.index("rustc"))
        self.assertLess(tools.index("rustc"), tools.index("lint"))
        install = self.events("rustup")[0]
        self.assertEqual(install["cwd"], str(self.mirror))
        self.assertEqual(install["args"], ["toolchain", "install", "--no-self-update", "--no-update"])

    def test_cleanup_uses_the_step_toolchain_without_a_default(self) -> None:
        self.use_real_sweep = True
        self.write_input("Cargo.toml", '[package]\nname = "fixture"\nversion = "0.1.0"\n')
        for tool in ("rustc", "cargo"):
            self.write_tool(self.root / "bin" / tool)
        _ = self.settings.write_text(self.settings.read_text() + "parity.rustc=rustc 1.99.0\n")
        self.environment.update({"FAKE_CARGO_NEEDS_TOOLCHAIN": "1", "TEST_SHELL_TOOL_VERSION": "1.99.0"})

        for mode, expected in (("fallback", "1.99.0"), ("inherited", "nightly-2026-08-01"),
                               ("shellHook", "nightly-2026-08-02"), ("file", "")):
            with self.subTest(mode=mode):
                _ = self.environment.pop("RUSTUP_TOOLCHAIN", None)
                _ = self.environment.pop("FAKE_NIX_EXPORTS", None)
                if mode == "inherited":
                    self.environment["RUSTUP_TOOLCHAIN"] = expected
                elif mode == "shellHook":
                    self.environment["FAKE_NIX_EXPORTS"] = f"export shellHook='export RUSTUP_TOOLCHAIN={expected}'"
                elif mode == "file":
                    self.write_input("rust-toolchain.toml", '[toolchain]\nchannel = "1.99.0"\n')
                self.event_path.unlink(missing_ok=True)
                shutil.rmtree(self.root / ".local/state/build-target/shells", ignore_errors=True)

                result = self.execute(self.request())

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("mac_exit=0", result.stdout)
                self.assertIn("mac_cleanup=kept", result.stdout, result.stderr)
                metadata = [event for event in self.events("cargo") if event["args"][0] == "metadata"]
                self.assertGreaterEqual(len(metadata), 2)
                for event in [self.events("lint")[-1], *metadata]:
                    self.assertEqual(event["environment"].get("RUSTUP_TOOLCHAIN", ""), expected)

    def test_toolchain_locks_follow_the_channel_across_trees(self) -> None:
        commands = self.root / "lock-commands"
        _ = commands.write_text('')
        flock = self.root / "bin/flock"
        _ = flock.write_text('#!/bin/bash\nprintf "%s\\n" "$(readlink /proc/$$/fd/9)" >> "$LOCK_COMMANDS"\n')
        flock.chmod(0o755)
        for name, channel in (("one", "1.99.0"), ("two", "1.99.0"), ("three", "1.99.1")):
            tree = self.root / name
            tree.mkdir()
            _ = (tree / "rust-toolchain.toml").write_text(f'[toolchain]\nchannel = "{channel}"\n')
            result = subprocess.run(["bash", "-c", linux_runner.toolchain_install_script("rustc 1.99.1")],
                cwd=tree, env={**self.environment, "LOCK_COMMANDS": str(commands)},
                capture_output=True, text=True, check=False, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
        locks = commands.read_text().splitlines()
        self.assertEqual(locks[0], locks[1])
        self.assertNotEqual(locks[1], locks[2])
        self.assertEqual(Path(locks[0]).name, "1.99.0.lock")

    def test_path_toolchain_uses_the_file_hash_as_its_lock_name(self) -> None:
        text = '[toolchain]\npath = "/toolchains/custom"\n'
        self.write_input("rust-toolchain.toml", text)
        result = subprocess.run(["bash", "-c", linux_runner.toolchain_install_script("rustc 1.99.0")],
            cwd=self.mirror, env=self.environment, capture_output=True, text=True, check=False, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        lock = self.root / ".rustup" / (hashlib.sha256(text.encode()).hexdigest() + ".lock")
        self.assertTrue(lock.exists())
        self.assertEqual(len(self.events("rustup")), 1)
        self.assertNotIn("RUSTUP_TOOLCHAIN", self.events("rustup")[0]["environment"])

    def test_toolchain_environment_wins_before_the_file_and_plain_version_fallback(self) -> None:
        for file, version, expected in (("", "rustc 1.99.0 (fixture today)", "1.99.0"),
                                        ("", "rustc 1.99.0-nightly (fixture today)", ""),
                                        ("rust-toolchain.toml", "rustc 1.99.1", ""),
                                        ("rust-toolchain", "rustc 1.99.1", "")):
            with self.subTest(file=file, version=version):
                for name in ("rust-toolchain", "rust-toolchain.toml"):
                    (self.mirror / name).unlink(missing_ok=True)
                if file:
                    _ = (self.mirror / file).write_text(
                        '[toolchain]\nchannel = "1.99.0"\n' if file.endswith(".toml") else '1.99.0\n')
                script = linux_runner.toolchain_install_script(version)
                script += '\nprintf "fallback=%s\\n" "${RUSTUP_TOOLCHAIN-unset}"\n'
                for inherited in (None, "nightly-2026-08-01"):
                    with self.subTest(inherited=inherited):
                        environment = dict(self.environment)
                        if inherited:
                            environment["RUSTUP_TOOLCHAIN"] = inherited
                        result = subprocess.run(["bash", "-c", script], cwd=self.mirror,
                            env=environment, capture_output=True, text=True, check=False, timeout=5)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stdout, f"fallback={inherited or expected or 'unset'}\n")
                        if inherited:
                            self.assertTrue((self.root / ".rustup" / (inherited + ".lock")).exists())
                            self.assertEqual(self.events("rustup")[-1]["environment"]["RUSTUP_TOOLCHAIN"], inherited)


class LinuxProcessTests(unittest.TestCase):
    root: Path = Path()
    mirror: Path = Path()
    proc: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="linux-process-")))
        self.mirror = self.root / "mirror/1"
        self.mirror.mkdir(parents=True)
        self.proc = self.root / "proc"
        self.proc.mkdir()
        boot_file = self.proc / "sys/kernel/random/boot_id"
        boot_file.parent.mkdir(parents=True)
        _ = boot_file.write_text("fixture-boot\n")
        _ = self.enterContext(mock.patch.object(linux_runner, "boot_identity", return_value="fixture-boot"))
        _ = self.enterContext(mock.patch.object(os, "getpid", return_value=900))
        _ = self.enterContext(mock.patch.object(os, "getpgrp", return_value=900))
        _ = self.enterContext(mock.patch.object(Path, "home", return_value=self.root))

    def process(self, pid: int, *, state: str = "S", parent: int = 1, group: int = 100, start: int = 123,
                command: tuple[str, ...] = ("nix", "print-dev-env"), token: str = "",
                cwd: Path = MISSING_PROCESS_CWD) -> None:
        process = self.proc / str(pid)
        process.mkdir()
        fields = [state, str(parent), str(group), *(["0"] * 16), str(start)]
        _ = (process / "stat").write_text(f"{pid} (fixture process) " + " ".join(fields))
        _ = (process / "status").write_text(f"Uid:\t{os.getuid()}\t{os.getuid()}\t{os.getuid()}\t{os.getuid()}\n")
        _ = (process / "cmdline").write_bytes(b"\0".join(word.encode() for word in command) + b"\0")
        _ = (process / "environ").write_bytes(f"BUILD_TARGET_RUN_TOKEN={token}\0".encode() if token else b"")
        if cwd != MISSING_PROCESS_CWD:
            (process / "cwd").symlink_to(cwd)

    def marker(self) -> Path:
        path = self.mirror / ".linux-run.json"
        lease: linux_runner.SlotRun = {"pid": 100, "start_time": 123, "process_group": 100, "token": "selected-run", "boot_id": "fixture-boot"}
        _ = path.write_text(json.dumps(lease))
        return path

    def deny_reads(self, *, environ: tuple[int, ...] = (), cwd: tuple[int, ...] = (),
                   cmdline: tuple[int, ...] = ()) -> None:
        read_bytes = Path.read_bytes
        resolve = Path.resolve
        denied_bytes = {self.proc / str(pid) / "environ" for pid in environ}
        denied_bytes.update(self.proc / str(pid) / "cmdline" for pid in cmdline)
        denied_cwd = {self.proc / str(pid) / "cwd" for pid in cwd}

        def read(path: Path) -> bytes:
            if path in denied_bytes:
                raise PermissionError(f"fixture denies {path.name}")
            return read_bytes(path)

        def resolve_path(path: Path, strict: bool = False) -> Path:
            if path in denied_cwd:
                raise PermissionError("fixture denies cwd")
            return resolve(path, strict=strict)

        _ = self.enterContext(mock.patch.object(Path, "read_bytes", read))
        _ = self.enterContext(mock.patch.object(Path, "resolve", resolve_path))

    def use_private_processes(self) -> None:
        fields = process_stat.process_fields
        processes = linux_runner.slot_processes

        def private_fields(pid: int, proc_root: Path = linux_runner.PROC_ROOT) -> list[str]:
            _ = proc_root
            return fields(pid, self.proc)

        def private_processes(mirror: Path, proc_root: Path = linux_runner.PROC_ROOT, *,
                              require_boot_identity: bool = False) -> tuple[int, ...]:
            _ = proc_root
            return processes(mirror, self.proc, require_boot_identity=require_boot_identity)

        _ = self.enterContext(mock.patch.object(process_stat, "process_fields", side_effect=private_fields))
        _ = self.enterContext(mock.patch.object(linux_runner, "slot_processes", side_effect=private_processes))

    def selector_output(self) -> subprocess.CompletedProcess[str]:
        script = linux_runner.mirror_selector_script(str(self.mirror))
        command = next(shlex.split(line) for line in script.splitlines() if " -c " in line)
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["-c", str(self.mirror)]), \
                redirect_stdout(output), redirect_stderr(errors):
            try:
                exec(command[command.index("-c") + 1], {"__name__": "__main__"})
            except SystemExit as stopped:
                status = stopped.code if isinstance(stopped.code, int) else 1
            else:
                status = 0
        return subprocess.CompletedProcess(command, status, output.getvalue(), errors.getvalue())

    def test_foreign_real_uid_skips_unreadable_process_evidence(self) -> None:
        marker = self.marker()
        self.process(102, start=124, cwd=self.root)
        _ = (self.proc / "102/status").write_text(f"Uid:\t{os.getuid() + 1}\t{os.getuid()}\t{os.getuid()}\t{os.getuid()}\n")
        self.deny_reads(environ=(102,), cwd=(102,), cmdline=(102,))

        selected = linux_runner.select_slot_processes(self.mirror, self.proc)

        self.assertEqual(selected.pids, ())
        self.assertFalse(selected.unresolved)
        self.assertEqual(linux_runner.slot_processes(self.mirror, self.proc), ())
        self.assertFalse(marker.exists())

    def test_same_real_uid_keeps_unreadable_process_ownership_unresolved(self) -> None:
        marker = self.marker()
        self.process(102, start=124, cwd=self.root)
        self.deny_reads(environ=(102,), cwd=(102,), cmdline=(102,))
        stat = Path.stat

        def different_proc_owner(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            result = stat(path, follow_symlinks=follow_symlinks)
            if path == self.proc / "102":
                fields = list(result)
                fields[4] = os.getuid() + 1
                return os.stat_result(fields)
            return result

        with mock.patch.object(Path, "stat", different_proc_owner):
            selected = linux_runner.select_slot_processes(self.mirror, self.proc)
            self.assertEqual(selected.pids, ())
            self.assertTrue(selected.unresolved)
            with self.assertRaises(linux_runner.SlotProcessesUnresolved):
                _ = linux_runner.slot_processes(self.mirror, self.proc)
        self.assertTrue(marker.exists())

    def test_unmarked_slot_ignores_an_unreadable_same_uid_process(self) -> None:
        self.process(102, cwd=self.root)
        self.deny_reads(environ=(102,), cwd=(102,), cmdline=(102,))

        self.assertEqual(linux_runner.select_slot_processes(self.mirror, self.proc),
                         linux_runner.SlotProcessSelection((), False))

    def test_unmarked_slot_keeps_positive_runner_and_directory_evidence(self) -> None:
        self.process(101, cwd=self.mirror)
        self.process(102, command=("python3", "/scripts/linux_runner.py", "--mirror", str(self.mirror)),
                     cwd=self.root)
        self.deny_reads(cwd=(102,), cmdline=(101,))

        self.assertEqual(linux_runner.select_slot_processes(self.mirror, self.proc),
                         linux_runner.SlotProcessSelection((101, 102), False))

    def test_leftover_selectors_resolve_after_removing_a_previous_boot_marker(self) -> None:
        marker = self.marker()
        lease = cast(linux_runner.SlotRun, json.loads(marker.read_text()))
        lease['boot_id'] = 'previous-boot'
        _ = marker.write_text(json.dumps(lease))
        self.process(102, cwd=self.root)
        self.deny_reads(environ=(102,), cwd=(102,), cmdline=(102,))
        self.use_private_processes()
        with mock.patch.object(offload, "mirror_selector_script",
                               return_value=linux_runner.mirror_selector_script(str(self.mirror))):
            script = offload.leftover_check_script(eligibility.KnownRepository("hana", "https://example.invalid/hana"), "linux")
        selections = script.count('leftover_pids=$(select_leftovers)')
        self.assertEqual(selections, 3)
        for index in range(selections):
            with self.subTest(selection=index):
                reply = self.selector_output()
                self.assertEqual(reply.returncode, 0, reply.stderr)
                self.assertEqual(reply.stdout.strip(), "")
                self.assertFalse(marker.exists())

    def test_unreadable_process_before_the_lease_allows_confirmed_cleanup(self) -> None:
        marker = self.marker()
        self.process(102, start=100, cwd=self.root)
        self.deny_reads(environ=(102,), cwd=(102,), cmdline=(102,))
        self.use_private_processes()

        selected = linux_runner.select_slot_processes(self.mirror, self.proc)

        self.assertEqual(selected.pids, ())
        self.assertFalse(selected.unresolved)
        self.assertEqual(linux_runner.slot_processes(self.mirror, self.proc), ())
        self.assertFalse(marker.exists())
        _ = self.marker()
        selector = self.selector_output()
        self.assertEqual(selector.returncode, 0, selector.stderr)
        self.assertEqual(selector.stdout.strip(), "")
        self.process(900, group=900, start=123, cwd=self.root)
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            with linux_runner.slot_run(self.mirror):
                print("mac_exit=0\nmac_cleanup=kept")
        self.assertFalse(marker.exists())
        self.assertIn("mac_cleanup=kept", output.getvalue())
        self.assertNotIn("mac_cleanup=unconfirmed", output.getvalue())
        self.assertNotIn("Traceback", output.getvalue() + errors.getvalue() + selector.stderr)

    def test_checking_ssh_ancestors_do_not_block_slot_cleanup(self) -> None:
        marker = self.marker()
        self.process(10, start=1, group=10, cwd=self.root)
        _ = (self.proc / "10/status").write_text("Uid:\t0\t0\t0\t0\n")
        self.process(200, parent=10, start=150, group=200, cwd=self.root)
        self.process(201, parent=200, start=151, group=200, cwd=self.root)
        self.process(900, parent=201, start=152, group=900, cwd=self.root)
        self.deny_reads(environ=(200, 201), cwd=(200, 201), cmdline=(200, 201))

        selected = linux_runner.select_slot_processes(self.mirror, self.proc)

        self.assertEqual(selected, linux_runner.SlotProcessSelection((), False))
        self.assertEqual(linux_runner.slot_processes(self.mirror, self.proc), ())
        self.assertFalse(marker.exists())

    def test_concurrent_ssh_session_with_a_root_parent_does_not_block_cleanup(self) -> None:
        marker = self.marker()
        self.process(10, start=1, group=10, cwd=self.root)
        _ = (self.proc / "10/status").write_text("Uid:\t0\t0\t0\t0\n")
        self.process(200, parent=10, start=150, group=200, cwd=self.root)
        other = self.root / "mirror/2"
        other.mkdir()
        self.process(201, parent=200, start=151, group=200, cwd=other, token="another-run")
        self.deny_reads(environ=(200,), cwd=(200,), cmdline=(200,))

        self.assertEqual(linux_runner.select_slot_processes(self.mirror, self.proc),
                         linux_runner.SlotProcessSelection((), False))
        self.assertEqual(linux_runner.slot_processes(self.mirror, self.proc), ())
        self.assertFalse(marker.exists())

    def test_unreadable_reparented_leftover_after_the_lease_stays_unresolved(self) -> None:
        marker = self.marker()
        self.process(1, start=1, group=1, cwd=self.root)
        _ = (self.proc / "1/status").write_text("Uid:\t0\t0\t0\t0\n")
        self.process(102, parent=1, start=150, group=102, cwd=self.root)
        self.deny_reads(environ=(102,), cwd=(102,), cmdline=(102,))

        self.assertEqual(linux_runner.select_slot_processes(self.mirror, self.proc),
                         linux_runner.SlotProcessSelection((), True))
        with self.assertRaises(linux_runner.SlotProcessesUnresolved):
            _ = linux_runner.slot_processes(self.mirror, self.proc)
        self.assertTrue(marker.exists())

    def test_unreadable_leased_process_and_parent_chain_keep_confirmed_ownership(self) -> None:
        marker = self.marker()
        self.process(100, cwd=self.root)
        self.process(101, parent=100, start=124, cwd=self.root)
        self.process(102, parent=101, group=102, start=125, cwd=self.root)
        self.deny_reads(environ=(100, 101, 102), cwd=(100, 101, 102), cmdline=(100, 101, 102))
        self.use_private_processes()

        selected = linux_runner.select_slot_processes(self.mirror, self.proc)

        self.assertEqual(set(selected.pids), {100, 101, 102})
        self.assertFalse(selected.unresolved)
        self.assertTrue(marker.exists())
        selector = self.selector_output()
        self.assertEqual(selector.returncode, 0, selector.stderr)
        self.assertEqual(set(selector.stdout.split()), {"100", "101", "102"})
        self.assertNotIn("Traceback", selector.stdout + selector.stderr)

    def test_denied_environment_preserves_readable_slot_directory_evidence(self) -> None:
        marker = self.marker()
        self.process(101, start=124, cwd=self.mirror)
        self.deny_reads(environ=(101,))
        self.use_private_processes()

        selected = linux_runner.select_slot_processes(self.mirror, self.proc)

        self.assertEqual(selected.pids, (101,))
        self.assertFalse(selected.unresolved)
        self.assertTrue(marker.exists())
        selector = self.selector_output()
        self.assertEqual(selector.returncode, 0, selector.stderr)
        self.assertEqual(selector.stdout.split(), ["101"])
        self.assertNotIn("Traceback", selector.stdout + selector.stderr)

    def test_denied_directory_preserves_readable_run_token_evidence(self) -> None:
        marker = self.marker()
        self.process(101, start=124, token="selected-run", cwd=self.root)
        self.deny_reads(cwd=(101,))
        self.use_private_processes()

        selected = linux_runner.select_slot_processes(self.mirror, self.proc)

        self.assertEqual(selected.pids, (101,))
        self.assertFalse(selected.unresolved)
        self.assertTrue(marker.exists())
        selector = self.selector_output()
        self.assertEqual(selector.returncode, 0, selector.stderr)
        self.assertEqual(selector.stdout.split(), ["101"])
        self.assertNotIn("Traceback", selector.stdout + selector.stderr)

    def test_selector_distinguishes_unresolved_ownership_from_failed_inspection(self) -> None:
        marker = self.marker()
        self.process(102, start=124, cwd=self.root)
        self.deny_reads(environ=(102,), cwd=(102,))
        self.use_private_processes()

        unresolved = self.selector_output()

        self.assertEqual(unresolved.returncode, 3)
        self.assertEqual(unresolved.stdout, "")
        self.assertNotIn("Traceback", unresolved.stderr)
        self.assertTrue(marker.exists())
        self.process(100, start=456, cwd=self.root)

        failed = self.selector_output()

        self.assertEqual(failed.returncode, 1)
        self.assertEqual(failed.stdout, "")
        self.assertNotIn("Traceback", failed.stderr)
        self.assertTrue(marker.exists())

    def test_shell_evaluation_and_runner_remain_owned_outside_the_mirror(self) -> None:
        marker = self.marker()
        self.process(100, cwd=self.root)
        self.process(101, token="selected-run", cwd=self.root)
        self.process(102, token="another-run", cwd=self.root)
        self.process(103, group=103, token="selected-run", cwd=self.root)
        other_slot = self.mirror.parent / "2"
        other_slot.mkdir()
        self.process(104, group=104, cwd=other_slot)

        selected = linux_runner.slot_processes(self.mirror, proc_root=self.proc)

        self.assertEqual(set(selected), {100, 101, 103})
        self.assertTrue(marker.exists())
        fields = process_stat.process_fields(100, proc_root=self.proc)
        self.assertEqual((fields[0], fields[2], fields[19]), ("S", "100", "123"))

    def test_runner_before_marker_publication_selects_only_its_exact_slot(self) -> None:
        self.process(100, command=("python3", ".claude/scripts/mac_test/linux_runner.py", "run", "--mirror", "mirror/1"), cwd=self.root)
        self.process(101, command=("python3", ".claude/scripts/mac_test/linux_runner.py", "run", "--mirror", "mirror/2"), cwd=self.root)

        self.assertEqual(linux_runner.slot_processes(self.mirror, proc_root=self.proc), (100,))

    def test_detached_child_keeps_ownership_after_the_original_runner_ends(self) -> None:
        marker = self.marker()
        self.process(101, token="selected-run", cwd=self.root)

        self.assertEqual(linux_runner.slot_processes(self.mirror, proc_root=self.proc), (101,))
        self.assertTrue(marker.exists())

    def test_reused_runner_pid_cannot_confirm_cleanup(self) -> None:
        marker = self.marker()
        self.process(100, start=456, cwd=self.root)

        with self.assertRaisesRegex(ValueError, "identity changed"):
            _ = linux_runner.slot_processes(self.mirror, proc_root=self.proc)
        self.assertTrue(marker.exists())

    def test_zombies_without_cwd_do_not_block_live_slot_selection(self) -> None:
        self.process(100, state="Z")
        self.process(101, state="X")
        self.process(102, cwd=self.mirror)

        self.assertEqual(linux_runner.slot_processes(self.mirror, proc_root=self.proc), (102,))

    def test_unreadable_live_process_cannot_confirm_cleanup(self) -> None:
        marker = self.marker()
        self.process(102, group=102)

        with self.assertRaises(linux_runner.SlotProcessesUnresolved):
            _ = linux_runner.slot_processes(self.mirror, proc_root=self.proc)
        self.assertTrue(marker.exists())

    def test_ended_processes_remove_the_marker_before_a_fresh_run(self) -> None:
        marker = self.marker()
        self.process(100, state="Z")

        self.assertEqual(linux_runner.slot_processes(self.mirror, proc_root=self.proc), ())
        self.assertFalse(marker.exists())

    def test_detached_children_keep_the_marker_and_emit_uncertain_cleanup(self) -> None:
        fields = ["S", "1", "900", *(["0"] * 16), "123"]
        output = io.StringIO()
        with mock.patch.object(process_stat, "process_fields", return_value=fields), \
                mock.patch.object(linux_runner, "slot_processes", return_value=(101,)), redirect_stdout(output):
            with linux_runner.slot_run(self.mirror):
                self.assertTrue((self.mirror / ".linux-run.json").exists())

        self.assertIn("mac_cleanup=unconfirmed", output.getvalue())
        self.assertTrue((self.mirror / ".linux-run.json").exists())


class LinuxCopyTests(unittest.TestCase):
    root: Path = Path()
    source: Path = Path()
    destination: Path = Path()
    commands: list[list[str]] = []
    stamps: list[str] = []

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="linux-copy-")))
        self.source = self.root / "source"
        self.source.mkdir()
        self.destination = self.root / "received"
        self.destination.mkdir()
        self.commands, self.stamps = [], []
        _ = self.git("init", "-q")
        _ = self.git("config", "user.name", "Fixture")
        _ = self.git("config", "user.email", "fixture@example.invalid")
        registry = self.root / "build_targets.conf"
        _ = registry.write_text("targets=linux\nkind.linux=ssh\nplatform.linux=linux\nsettings.linux=linux.conf\n"
                                + UNREACHABLE_WAIT_FIXTURE)
        _ = write_config_fixture(self.root / "mac_test.conf", template="mac_test")
        _ = write_config_fixture(self.root / "linux.conf", "host=fake-linux\noffload=on\n", template="mac_test")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "CONF_DIR": str(self.root),
        })))

    def git(self, *words: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(self.source), *words], text=True, capture_output=True, check=True, timeout=5,
        )
        return result.stdout.strip()

    def write_source(self, name: str, contents: str) -> Path:
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(contents)
        return path

    def capture(self, arguments: Sequence[str],
                _deadline: offload.CommandDeadline = offload.NO_COMMAND_TIME_LIMIT) -> offload.CommandOutput:
        argv = list(arguments)
        self.commands.append(argv)
        if argv[0] == "git":
            result = subprocess.run(argv, text=True, capture_output=True, check=False, timeout=5)
        elif argv[0] == "rsync":
            local = argv[:-1]
            if "-e" in local:
                index = local.index("-e")
                del local[index:index + 2]
            result = subprocess.run(
                [*local, f"{self.destination}/"], text=True, capture_output=True, check=False, timeout=5,
            )
        elif argv[0] == "ssh":
            self.stamps.append(argv[-1])
            return offload.CommandOutput(0, "", "")
        else:
            self.fail(f"Unexpected external command: {argv}")
        return offload.CommandOutput(result.returncode, result.stdout, result.stderr)

    def config(self) -> eligibility.OffloadConfig:
        return eligibility.read_config(self.root / "linux.conf")

    def test_first_linux_copy_creates_the_missing_repository_and_slot_directories(self) -> None:
        _ = self.write_source("src/lib.rs", "first source\n")
        remote_home = self.root / "remote-home"
        remote_home.mkdir()
        _ = copy_helpers(remote_home, *COPY_HELPERS, "config")
        ssh = self.root / "ssh"
        _ = ssh.write_text('#!/bin/bash\nwhile [[ $1 == -o ]]; do shift 2; done\n'
                           + '[[ $1 == natedev ]] && exit 255\n'
                           + 'shift\ncd "$TEST_REMOTE_HOME" || exit 1\nunset CONF_DIR\nexec bash -c "$*"\n')
        ssh.chmod(0o755)
        controller = offload.ProcessController()
        request = offload.OffloadRequest(self.source, "hana", "copy", offload.NO_RESULT_FILE, (), owner="verify", target="linux", holder_session="fixture-session")
        identity = eligibility.KnownRepository("source", "https://example.invalid/team/hana")
        environment = {**os.environ, "PATH": f"{self.root}:{os.environ['PATH']}",
                       "TEST_REMOTE_HOME": str(remote_home), "HOME": str(remote_home)}
        with mock.patch.dict(os.environ, environment):
            copied = offload.copy_tree_with_key(controller, self.config(), request, identity)

        self.assertIsInstance(copied, offload.CopiedTree, controller.copy_failure_detail)
        received = remote_home / offload.remote_mirror(identity, "linux", 1) / "src/lib.rs"
        self.assertEqual(received.read_text(), "first source\n")

    def test_second_copy_removes_deleted_files_sends_new_files_and_excludes_ignored_files(self) -> None:
        _ = self.write_source(".gitignore", "private/\n.env\n")
        dropped = self.write_source("tests/b.rs", "old test\n")
        _ = self.write_source("src/lib.rs", "original source\n")
        _ = self.write_source("private/key", "private fixture\n")
        _ = self.write_source(".env", "private environment\n")
        _ = self.write_source("target/local-build", "local build\n")
        _ = self.git("add", ".gitignore", "tests/b.rs", "src/lib.rs")
        _ = self.git("commit", "-qm", "Fixture source")
        controller = offload.ProcessController()
        request = offload.OffloadRequest(self.source, "hana", "copy", offload.NO_RESULT_FILE, (), owner="verify", target="linux", holder_session="fixture-session")
        identity = eligibility.KnownRepository("source", "https://example.invalid/team/hana")
        with mock.patch.object(controller, "capture", side_effect=self.capture):
            self.assertTrue(offload.copy_tree(controller, self.config(), request, identity))
            self.assertEqual((self.destination / "tests/b.rs").read_text(), "old test\n")
            (self.destination / "target").mkdir()
            _ = (self.destination / "target/warm").write_text("retained build\n")
            dropped.unlink()
            _ = self.write_source("tests/new test.rs", "untracked test\n")
            _ = self.write_source("src/lib.rs", "changed source\n")

            self.assertTrue(offload.copy_tree(controller, self.config(), request, identity))

        received = {str(path.relative_to(self.destination)) for path in self.destination.rglob("*") if path.is_file()}
        self.assertEqual(received, {".gitignore", "src/lib.rs", "tests/new test.rs", "target/warm"})
        self.assertEqual((self.destination / "tests/new test.rs").read_text(), "untracked test\n")
        self.assertEqual((self.destination / "src/lib.rs").read_text(), "changed source\n")
        self.assertEqual((self.destination / "target/warm").read_text(), "retained build\n")

    def test_script_stamp_never_labels_dirty_worktree_bytes_as_the_head_commit(self) -> None:
        runner = self.write_source("scripts/mac_test/linux_runner.py", "committed runner\n")
        _ = self.write_source("config/mac_test.conf", "host=fake-linux\n")
        _ = self.write_source("config/build_folders.conf", "prefixes.verify-hold=verify-hold-\n")
        _ = self.git("add", "scripts", "config")
        _ = self.git("commit", "-qm", "Fixture scripts")
        commit = self.git("rev-parse", "HEAD")
        values = self.root / "linux.conf"
        _ = values.write_text(values.read_text() + f"parity.scripts_commit={commit}\n"
                              + "parity.rustc=rustc fixture\nparity.nextest=nextest fixture\nparity.mend=mend fixture\n")
        controller = offload.ProcessController()
        with mock.patch.object(offload, "__file__", str(self.source / "scripts/mac_test/offload.py")), \
                mock.patch.object(controller, "capture", side_effect=self.capture):
            self.assertTrue(offload.copy_tracked_scripts(controller, self.config()))
            self.assertEqual((self.destination / "scripts/mac_test/linux_runner.py").read_text(), "committed runner\n")
            self.assertEqual((self.destination / "config/build_folders.conf").read_text(),
                             "prefixes.verify-hold=verify-hold-\n")
            self.assertTrue(self.stamps)
            self.assertIn(commit, self.stamps[-1])
            shutil.rmtree(self.destination)
            self.destination.mkdir()
            self.stamps.clear()
            _ = runner.write_text("dirty runner\n")

            copied = offload.copy_tracked_scripts(controller, self.config())

        if copied:
            self.assertEqual((self.destination / "scripts/mac_test/linux_runner.py").read_text(), "committed runner\n")
            self.assertTrue(self.stamps)
            self.assertIn(commit, self.stamps[-1])
        else:
            self.assertFalse(self.stamps)
            self.assertFalse((self.destination / "scripts/mac_test/linux_runner.py").exists())

    def test_script_changes_during_transfer_never_publish_a_commit_stamp(self) -> None:
        runner = self.write_source("scripts/mac_test/linux_runner.py", "committed runner\n")
        _ = self.write_source("config/mac_test.conf", "host=fake-linux\n")
        _ = self.git("add", "scripts", "config")
        _ = self.git("commit", "-qm", "Fixture scripts")
        commit = self.git("rev-parse", "HEAD")
        values = self.root / "linux.conf"
        _ = values.write_text(values.read_text() + f"parity.scripts_commit={commit}\n"
                              + "parity.rustc=rustc fixture\nparity.nextest=nextest fixture\nparity.mend=mend fixture\n")
        controller = offload.ProcessController()
        for change in ("worktree", "commit"):
            with self.subTest(change=change):
                _ = runner.write_text("committed runner\n")
                self.stamps.clear()

                def capture(arguments: Sequence[str],
                            deadline: offload.CommandDeadline = offload.NO_COMMAND_TIME_LIMIT) -> offload.CommandOutput:
                    result = self.capture(arguments, deadline)
                    if arguments[0] == "rsync":
                        if change == "worktree":
                            _ = runner.write_text("changed during transfer\n")
                        else:
                            _ = self.git("commit", "--allow-empty", "-qm", "Commit during transfer")
                    return result

                with mock.patch.object(offload, "__file__", str(self.source / "scripts/mac_test/offload.py")), \
                        mock.patch.object(controller, "capture", side_effect=capture):
                    copied = offload.copy_tracked_scripts(controller, self.config())

                self.assertFalse(copied)
                self.assertFalse(self.stamps)
                self.assertEqual((self.destination / "scripts/mac_test/linux_runner.py").read_text(), "committed runner\n")
