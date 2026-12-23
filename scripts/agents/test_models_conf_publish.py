#!/usr/bin/env python3
"""Shared-registry reads, atomic edits, and isolated Git publication."""
from __future__ import annotations

from contextlib import redirect_stdout
from pathlib import Path
from typing import final, override
from unittest import mock
import io
import os
import runpy
import shlex
import socket
import subprocess
import sys
import tempfile
import unittest

from scripts.agents.models_conf_publish_test_support import (
    AGENTS, DEFAULTS, GIT, LIVE_REGISTRY, PUBLISH_WAITING_ROWS, REPO, RegistryFixture, prepare_catalog,
    publish_waiting_rows, require_isolated_registry,
)
from scripts.lib import atomic_file, models_registry, registry_rows
from scripts.lib.fork_test_support import ForkChildren, forked_main
from scripts.lib.py_floor_test_support import seed_interpreter_cache
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import write_registry
from scripts.lint.memory_test_support import write_config_fixture


@final
class RegistrySafetyTests(unittest.TestCase):
    def test_a_live_registry_target_is_refused_before_a_test_can_spawn_a_writer(self) -> None:
        environment = {"CONF_DIR": str(LIVE_REGISTRY.parent), "MODELS_CONFIG_PUBLISH": "1"}
        with self.assertRaisesRegex(AssertionError, "test refused to publish the live registry"):
            require_isolated_registry(environment)
        with tempfile.TemporaryDirectory() as directory:
            link = Path(directory) / "models.conf"
            link.symlink_to(LIVE_REGISTRY)
            environment["CONF_DIR"] = str(link.parent)
            with self.assertRaisesRegex(AssertionError, "MODELS_CONFIG_PUBLISH=0"):
                require_isolated_registry(environment)
        environment["MODELS_CONFIG_PUBLISH"] = "0"
        require_isolated_registry(environment)


@final
class CliPublicationTests(RegistryFixture):
    cli: Path = Path()

    @override
    def setUp(self) -> None:
        self.set_up_registry("home/.claude/config/models.conf", publishing=True)
        checkout = self.registry.parents[1]
        self.command_directory = checkout
        self.cli = self.registry.with_name("cli.conf")
        _ = write_registry(self.registry, {
        }, update=True)
        _ = write_config_fixture(self.cli,
            "merge_branch.family=codex\ninteractive.family=codex\n"
            + "merge_branch.codex.model=gpt-a:high\ninteractive.codex.model=gpt-a:high\n"
            + "merge_branch.claude.model=sonnet:high\ninteractive.claude.model=opus:high")
        _ = write_config_fixture(self.registry.with_name("live_settings.conf"))
        ssh = self.root / "ssh"
        _ = ssh.write_text("#!/bin/sh\nprintf 'rc=0\\n'\n")
        ssh.chmod(0o755)
        self.environment.update(ZONE_SSH=str(ssh), ZONE_STATE=str(self.root / "zone.json"),
                                XDG_STATE_HOME=str(self.root / "state"))
        remote = self.root / "origin.git"
        self.assert_ok(self.command(GIT, "init", "-q", "--bare", "--initial-branch=main", str(remote)))
        self.assert_ok(self.command(GIT, "init", "-q", "--initial-branch=main"))
        self.assert_ok(self.command(GIT, "add", "config"))
        self.assert_ok(self.command(GIT, "commit", "-qm", "fixture"))
        self.assert_ok(self.command(GIT, "remote", "add", "origin", str(remote)))
        self.assert_ok(self.command(GIT, "push", "-qu", "origin", "main"))

    def default_models(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        # Keep the first display read cold and fork the other reads to avoid repeated registry imports.
        cache = self.root / "cache"
        python = shlex.quote(sys.executable)

        def serve() -> int:
            def query() -> None:
                sys.stdin = io.StringIO(data)
                models_registry.DEFAULT_PATH = Path.home() / ".claude/config/models.conf"
                _ = runpy.run_path(argv[0], run_name="__main__")

            packet = bytearray()
            while chunk := server.recv(65536):
                packet.extend(chunk)
                if not packet.endswith(b"\0\0"):
                    continue
                folder, count, data, *fields = os.fsdecode(bytes(packet[:-2])).split("\0")
                packet.clear()
                data = data.removeprefix("stdin:")
                argv = [arg.removeprefix("arg:") for arg in fields[:int(count)]]
                environment = dict(entry.split("=", 1) for entry in fields[int(count):])
                result = forked_main(query, argv, environment, Path(folder), timeout=TEST_HANG_GUARD_SECS)
                server.sendall(f"{result.stdout}\0{result.stderr}\0{result.returncode}\0".encode())
            return 0

        server, client = socket.socketpair()
        with server, client, ForkChildren() as children, tempfile.TemporaryDirectory(dir=self.root) as directory:
            fd = client.fileno()
            reader = Path(directory) / "reader"
            _ = reader.write_text(rf"""#!/bin/bash
set -eu
fork=no
if [[ "${{1##*/}}" == models_registry.py ]]; then
    case "${{2:-}}" in
        cli-refresh|store) : > "$0.display" ;;
        cli-rows|cli-tier|cli-family|role-profile)
            if [[ -s "$0.display" ]]; then
                fork=yes
            elif [[ -e "$0.display" ]]; then
                echo started > "$0.display"
            fi ;;
    esac
fi
[[ "$fork" == yes ]] || exec {python} "$@"
{{
    printf '%s\0%s\0stdin:' "$PWD" "$#"
    if [[ " $* " == *" --launch-configuration-stdin "* ]]; then cat; fi
    printf '\0'
    printf 'arg:%s\0' "$@"
    env -0
    printf '\0'
}} >&{fd}
IFS= read -r -d "" out <&{fd}
IFS= read -r -d "" err <&{fd}
IFS= read -r -d "" status <&{fd}
printf '%s' "$out"
printf '%s' "$err" >&2
exit "$status"
""")
            reader.chmod(0o700)
            self.assert_isolated_registry()
            _ = children.start(serve, close_fds=(fd,))
            server.close()
            seed_interpreter_cache(cache, reader)
            try:
                return subprocess.run(["bash", str(AGENTS / "default_models.sh"), *arguments], pass_fds=(fd,),
                                      env=self.environment, cwd=self.command_directory, text=True, capture_output=True,
                                      timeout=TEST_HANG_GUARD_SECS)
            finally:
                seed_interpreter_cache(cache)

    def committed(self, path: str, *, started: bool = False) -> str:
        """Return the file on origin/main after the next merge or the notes timer publishes the waiting rows.

        With started, a new interpreter runs PUBLISH_WAITING_ROWS; otherwise the test process publishes.
        """
        published = (self.command(sys.executable, "-c", PUBLISH_WAITING_ROWS, str(REPO)) if started
                     else self.in_process(publish_waiting_rows))
        self.assert_ok(published)
        result = self.command(GIT, "show", f"origin/main:{path}")
        self.assert_ok(result)
        return result.stdout

    def test_one_cli_model_and_family_switch_write_their_own_files(self) -> None:
        registry = self.registry.read_bytes()
        result = self.default_models("cli.merge_branch", "sonnet")
        self.assert_ok(result)
        self.assertIn("cli.merge_branch.claude.model. cli.merge_branch uses codex.", result.stdout)
        self.assertIn("task=cli.merge_branch family=claude agent=sonnet effort= active=no", result.stdout)
        cli = self.committed("config/cli.conf", started=True)
        self.assertIn("merge_branch.claude.model=sonnet\n", cli)
        self.assertEqual(self.registry.read_bytes(), registry)
        self.assert_ok(self.command("bash", "-c",
            'source "$1"; models_registry_edit _models_cli_edit cli-save set "Select the merge tool family" merge_branch.family claude',
            "fixture", str(AGENTS / "models_config.sh")))
        self.assertEqual(self.committed("config/cli.conf"), cli.replace("merge_branch.family=codex", "merge_branch.family=claude"))
        self.assertEqual(self.committed("config/models.conf").encode(), registry)

    def test_tune_refuses_an_unknown_cli_agent_before_writing(self) -> None:
        original = self.cli.read_text()
        result = self.command(sys.executable, str(REPO / "scripts/lib/tune.py"),
                              "cli", "merge_branch.claude.model", "unknown-fixture-agent",
                              "--why", "Check the fixture limit", "--user-words", "Fixture approval")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("cli.merge_branch.claude.model", result.stderr)
        self.assertIn("not allowed", result.stderr)
        self.assertEqual(self.cli.read_text(), original)
        self.assertEqual(self.committed("config/cli.conf"), original)

    def test_service_tiers_publish_by_task_function_and_all_functions(self) -> None:
        original = self.cli.read_text()
        self.assert_ok(self.default_models("cli.merge_branch", "default"))
        cli = self.committed("config/cli.conf")
        self.assertIn("merge_branch.codex.service_tier=default", cli)
        self.assertNotIn("interactive.codex.service_tier", cli)
        self.assert_ok(self.default_models("cli", "flex"))
        cli = self.committed("config/cli.conf")
        self.assertIn("merge_branch.codex.service_tier=flex", cli)
        self.assertIn("interactive.codex.service_tier=flex", cli)
        self.assert_ok(self.default_models("cli.merge_branch", "inherit"))
        self.assertNotIn("merge_branch.codex.service_tier", self.committed("config/cli.conf"))
        self.assert_ok(self.default_models("fast"))
        cli = self.committed("config/cli.conf")
        self.assertIn("merge_branch.codex.service_tier=fast", cli)
        self.assertIn("interactive.codex.service_tier=fast", cli)
        self.assertIn("worker=fast", self.committed("config/models.conf"))
        self.assert_ok(self.default_models("inherit"))
        self.assertEqual(self.committed("config/cli.conf"), original)
        self.assertNotIn("[cli.options]", self.committed("config/models.conf"))

    def test_retry_after_a_refused_cli_tier_save_keeps_the_published_registry_rows(self) -> None:
        original = self.cli.read_text()
        blocked_cli = self.cli.with_suffix(".blocked")
        binary = self.root / "git"
        _ = binary.write_text("""#!/bin/bash
set -eu
"$TEST_REAL_GIT" "$@"
for argument do
    if [[ "$argument" == push && ! -e "$TEST_RACE_MARK" ]]; then
        mv "$TEST_CLI" "$TEST_BLOCKED_CLI"
        mkdir "$TEST_CLI"
        touch "$TEST_RACE_MARK"
        break
    fi
done
""")
        binary.chmod(0o755)
        self.environment.update(TEST_REAL_GIT=GIT, TEST_CLI=str(self.cli), TEST_BLOCKED_CLI=str(blocked_cli),
                                TEST_RACE_MARK=str(self.root / "race"), PATH=str(self.root) + os.pathsep + self.environment["PATH"])

        first = self.default_models("fast")
        self.assertNotEqual(first.returncode, 0, first.stdout)
        self.assertIn("Saved models.conf rows:", first.stderr)
        self.assertIn("[service_tiers] worker", first.stderr)
        self.cli.rmdir()
        _ = blocked_cli.rename(self.cli)
        self.assertEqual(self.committed("config/cli.conf"), original)
        self.assertEqual(registry_rows.parse_registry(self.committed("config/models.conf"))["service_tiers"]["worker"], "fast")
        registry_commit = self.command(GIT, "log", "-1", "--format=%H", "origin/main", "--", "config/models.conf")
        self.assert_ok(registry_commit)
        self.assertTrue(registry_commit.stdout.strip())

        self.assert_ok(self.default_models("fast"))
        cli = self.committed("config/cli.conf")
        self.assertIn("merge_branch.codex.service_tier=fast", cli)
        self.assertIn("interactive.codex.service_tier=fast", cli)
        after_retry = self.command(GIT, "log", "-1", "--format=%H", "origin/main", "--", "config/models.conf")
        self.assert_ok(after_retry)
        self.assertEqual(after_retry.stdout, registry_commit.stdout)

    def approved_defaults(self) -> models_registry.ConfigurationPair:
        return models_registry.ConfigurationPair(self.registry.read_text(), self.cli.read_text())

    def test_default_models_edits_the_cli_tier_without_changing_the_tool_family(self) -> None:
        before = self.approved_defaults()
        result = self.default_models("cli.interactive", "fast")
        self.assert_ok(result)
        self.assertIn("task=cli.interactive family=codex agent=gpt-a effort=high active=yes tier=fast", result.stdout)
        with_tier = self.committed("config/cli.conf")
        self.assertIn("interactive.codex.service_tier=fast\n", with_tier)
        self.assertEqual(self.committed("config/models.conf"), before.models)
        self.assert_ok(self.default_models("claude"))
        self.assertEqual(self.committed("config/cli.conf"), with_tier)
        self.assert_ok(self.default_models("flex"))
        cli = self.committed("config/cli.conf")
        self.assertIn("interactive.codex.service_tier=flex\n", cli)
        self.assertIn("merge_branch.codex.service_tier=flex\n", cli)
        sections = registry_rows.parse_registry(self.committed("config/models.conf"))
        self.assertEqual(sections["service_tiers"]["worker"], "flex")

    def test_default_models_model_sweep_keeps_migrated_director_profiles(self) -> None:
        result = self.default_models("gpt-b")
        self.assert_ok(result)
        self.assertIn("task=unit family=claude agent=opus effort=high", result.stdout)
        self.assertIn("task=showrunner family=claude agent=opus effort=high", result.stdout)
        self.assertIn("task=worker.implement family=codex agent=gpt-b effort=high", result.stdout)
        self.assertEqual(self.value("roles", "unit"), "claude:opus:high")
        self.assertEqual(self.value("roles", "showrunner"), "claude:opus:high")
        self.assertEqual(self.value("roles", "designer"), "codex:gpt-b:high")
        self.assertEqual(self.value("roles", "design_reviewer"), "codex:gpt-b:high")

    def test_default_models_lists_roles_and_limits_each_query_to_its_scope(self) -> None:
        workers = ["worker.implement", "worker.test", "worker.fix", "worker.review"]
        roles = ["producer", "showrunner", "unit", *workers, "designer", "design_reviewer"]
        for name in ["", "worker", *roles]:
            with self.subTest(name=name):
                result = self.default_models(name) if name else self.default_models()
                self.assert_ok(result)
                rows = [line.split()[0][5:] for line in result.stdout.splitlines() if line.startswith("task=")]
                if not name:
                    self.assertEqual(rows, [*roles, "cli.interactive", "cli.merge_branch"])
                else:
                    self.assertEqual(set(rows), set(workers) if name == "worker" else {name})

    def test_default_models_skills_lists_the_migrated_cli(self) -> None:
        result = self.default_models("skills")
        self.assert_ok(result)
        self.assertEqual(result.stdout.splitlines().count("cli"), 1)

        self.assertCountEqual(result.stdout.splitlines(), [
            "producer", "showrunner", "unit", "worker", "worker.implement", "worker.test", "worker.fix",
            "worker.review", "designer", "design_reviewer", "cli", "message_review",
        ])

    def test_default_models_refuses_unknown_names_without_writes(self) -> None:
        _ = write_registry(self.registry, {"codex.agents": {"gpt-6.1-sol": "low,high,max"}}, update=True)
        before = self.approved_defaults()
        names = ("missing", "missing.role", "direct", "direct.impl", "production", "production.director",
                 "producer_defaults", "producer_defaults.model", "design_roles", "design_roles.reviewer",
                 "cli.missing", "cli.interactive\nmerge_branch")
        for arguments in (*((name, "fast") for name in names), ("missing", "claude"), ("missing", "opus"),
                          ("gpt-6.1-sol",)):
            with self.subTest(arguments=arguments):
                result = self.default_models(*arguments)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("unknown role", result.stderr)
                self.assertIn("worker.implement", result.stderr.splitlines())
                self.assertEqual(self.approved_defaults(), before)

    def test_default_models_keeps_units_and_showrunners_on_claude(self) -> None:
        candidate = self.approved_defaults()
        for arguments in (("unit", "gpt-b"), ("unit", "gpt-b:high"), ("showrunner", "gpt-b"), ("showrunner", "gpt-b:high")):
            with self.subTest(arguments=arguments):
                result = self.default_models(*arguments)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual(result.stderr, "ERROR: units and showrunners start only on Claude until the pilot ends\n")
                self.assertEqual(self.registry.read_text(), candidate.models)

    def test_default_models_family_sweep_reports_retained_directors(self) -> None:
        result = self.default_models("codex")
        self.assert_ok(result)
        for key in ("unit", "showrunner"):
            self.assertIn(f"# kept [roles] {key} on claude:", result.stdout)
            self.assertEqual(self.value("roles", key), "claude:opus:high")


@final
class SharedRegistryTests(RegistryFixture):
    @override
    def setUp(self) -> None:
        self.set_up_registry("models.conf")

    def test_store_reports_its_published_configuration_after_a_peer_replaces_the_file(self) -> None:
        before = self.root / "before"
        after = self.root / "after"
        _ = before.write_text(DEFAULTS)
        published = DEFAULTS.replace("worker.implement=codex:gpt-a:high, claude:opus:high", "worker.implement=codex:gpt-b:max, claude:opus:high")
        peer = published.replace("worker.implement=codex:gpt-b:max, claude:opus:high", "worker.implement=codex:gpt-a:low, claude:opus:high")
        _ = after.write_text(published)
        store = models_registry.store_registry

        def store_then_peer_write(registry: Path, before: str, after: str, description: str, *,
                                  additive_catalog: bool = False) -> str:
            # The real writer releases its lock before the peer writes.
            result = store(registry, before, after, description, additive_catalog=additive_catalog)
            _ = self.registry.write_text(peer)
            return result

        output = io.StringIO()
        with (mock.patch.dict(os.environ, self.environment), redirect_stdout(output),
              mock.patch.object(models_registry, "store_registry", side_effect=store_then_peer_write),
              mock.patch.object(sys, "argv", ["models_registry.py", "store", "--registry", str(self.registry),
                                             "--before", str(before), "--after", str(after)])):
            self.assertEqual(models_registry.main(), 0)
        shell = self.command("bash", "-c", output.getvalue() +
                             'printf "%s\\0" "$MODELS_REGISTRY_BASE" "${_models_table_values[@]}"')
        self.assert_ok(shell)
        reported = shell.stdout.split("\0")
        self.assertEqual(reported[0], published)
        self.assertIn("gpt-b:max", reported[1:])
        self.assertNotIn("gpt-a:low", reported[1:])
        self.assertEqual(self.registry.read_text(), peer)

    def test_shell_setters_do_not_replay_an_intermediate_unrelated_row(self) -> None:
        hook = self.root / "read-hook"
        hook.mkdir()
        _ = (hook / "sitecustomize.py").write_text('''import os
from pathlib import Path
from scripts.lib import conf_reads
read_text = conf_reads.read_text
def read_then_edit(path, *arguments, **keywords):
    text = read_text(path, *arguments, **keywords)
    path = Path(path)
    if path == Path(os.environ["CONF_DIR"]) / "models.conf" and "note=original" in text:
        peer = path.with_suffix(".peer")
        peer.write_text(text.replace("note=original", "note=intermediate"))
        peer.replace(path)
    return text
conf_reads.read_text = read_then_edit
''')
        self.environment["PYTHONPATH"] = self.environment["PYTHONPATH"] + os.pathsep + str(hook)
        operations = ("agents_set_row direct.impl gpt-b:max",
                      "agents_set_assignment direct claude", "agents_set_all_assignments claude",
                      "agents_set_model gpt-b direct", "agents_set_service_tier fast direct")
        for operation in operations:
            with self.subTest(operation=operation):
                _ = write_registry(self.registry, {'fixture': {'note': 'original'}}, base_text=DEFAULTS)
                result = self.bash('''
advance_note() {
    sed 's/note=intermediate/note=latest/' "$CONF_DIR/models.conf" > "$CONF_DIR/models.conf.peer"
    mv "$CONF_DIR/models.conf.peer" "$CONF_DIR/models.conf"
}
eval "$(declare -f models_registry_store | sed '1s/models_registry_store/saved_registry_store/')"
models_registry_store() {
    advance_note
    saved_registry_store "$@"
}
eval "$(declare -f agents_set_role_profile | sed '1s/agents_set_role_profile/saved_role_profile/')"
agents_set_role_profile() {
    advance_note
    saved_role_profile "$@"
}
''' + operation)
                self.assert_ok(result)
                self.assertEqual(self.value("fixture", "note"), "latest")

    def test_a_stray_local_registry_changes_neither_shell_nor_python_readers(self) -> None:
        stray = self.registry.with_name("agents.local.conf")
        _ = write_registry(stray, {
            'roles': {'worker.implement': 'claude:opus:high, codex:gpt-b:max', 'worker.test': 'claude:opus:high, codex:gpt-test:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high'},
        })
        stray_contents = stray.read_text()
        result = self.bash('agents_resolve direct.impl && printf "%s:%s:%s" "$AGENT_FAMILY" "$AGENT_MODEL" "$AGENT_EFFORT"')
        self.assert_ok(result)
        self.assertEqual(result.stdout, "codex:gpt-a:high")
        with mock.patch.dict(os.environ, self.environment):
            self.assertEqual(models_registry.registry_text(), DEFAULTS)
        self.assertEqual(stray.read_text(), stray_contents)

    def test_each_shell_writer_replaces_the_shared_file_without_touching_an_open_reader(self) -> None:
        operations = (
            ("agents_set_row direct.impl gpt-b:max", "roles", "worker.implement", "codex:gpt-b:max, claude:opus:high"),
            ("agents_set_assignment direct claude", "roles", "worker.implement", "claude:opus:high, codex:gpt-a:high"),
            ("agents_set_all_assignments claude", "roles", "worker.implement", "claude:opus:high, codex:gpt-a:high"),
            ("agents_set_model gpt-b", "roles", "worker.implement", "codex:gpt-b:high, claude:opus:high"),
            ("agents_set_service_tier fast direct", "service_tiers", "worker", "fast"),
        )
        for operation, section, key, expected in operations:
            with self.subTest(operation=operation):
                _ = write_registry(self.registry, base_text=DEFAULTS)
                self.registry.chmod(0o640)
                with self.registry.open() as before:
                    original_inode = self.registry.stat().st_ino
                    result = self.bash(operation)
                    self.assert_ok(result)
                    self.assertNotEqual(self.registry.stat().st_ino, original_inode)
                    self.assertEqual(before.read(), DEFAULTS, "writer truncated an existing reader's file")
                self.assertEqual(self.value(section, key), expected)
                self.assertEqual(self.registry.stat().st_mode & 0o777, 0o640)
                self.assertFalse(self.registry.with_name("agents.local.conf").exists())

    def test_the_python_writer_replaces_the_file_atomically_and_ignores_stray_local_rows(self) -> None:
        _ = write_registry(self.registry.with_name("agents.local.conf"), {
            'roles': {'worker.implement': 'codex:gpt-b:low, claude:opus:high'},
        })
        self.registry.chmod(0o640)
        with self.registry.open() as before, mock.patch.dict(os.environ, self.environment):
            inode = self.registry.stat().st_ino
            changed = models_registry.store_registry(self.registry, DEFAULTS,
                DEFAULTS.replace("worker.implement=codex:gpt-a:high, claude:opus:high", "worker.implement=codex:gpt-b:max, claude:opus:high"), "test row change")
            self.assertTrue(changed)
            self.assertNotEqual(self.registry.stat().st_ino, inode)
            self.assertEqual(before.read(), DEFAULTS)
        self.assertEqual(self.value("roles", "worker.implement"), "codex:gpt-b:max, claude:opus:high")
        self.assertEqual(self.registry.stat().st_mode & 0o777, 0o640)

    def test_the_registry_writer_persists_the_replacement_directory_entry(self) -> None:
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(atomic_file, "sync_folder", wraps=atomic_file.sync_folder) as sync):
            self.assertTrue(models_registry.store_registry(self.registry, DEFAULTS,
                DEFAULTS.replace("worker.implement=codex:gpt-a:high, claude:opus:high", "worker.implement=codex:gpt-b:max, claude:opus:high"), "row edit"))
        sync.assert_called_once_with(self.registry.parent)

    def test_catalog_sync_adds_a_model_and_effort_retains_peer_rows_and_is_idle_when_current(self) -> None:
        prepare_catalog(self.root, self.environment)
        self.registry.chmod(0o640)
        with self.registry.open() as before:
            inode = self.registry.stat().st_ino
            result = self.command("bash", str(AGENTS / "sync_codex_catalog.sh"))
            self.assert_ok(result)
            self.assertNotEqual(self.registry.stat().st_ino, inode)
            self.assertEqual(before.read(), DEFAULTS)
        self.assertEqual(set(self.value("codex.agents", "gpt-a").split(",")), {"low", "high", "max", "xhigh"})
        self.assertEqual(self.value("codex.agents", "gpt-b"), "low,high,max")
        self.assertEqual(self.value("codex.agents", "gpt-new"), "high")
        self.assertEqual(self.registry.stat().st_mode & 0o777, 0o640)
        snapshot = self.registry.stat()
        contents = self.registry.read_bytes()
        self.assert_ok(self.command("bash", str(AGENTS / "sync_codex_catalog.sh")))
        self.assertEqual((self.registry.stat().st_ino, self.registry.stat().st_mtime_ns),
                         (snapshot.st_ino, snapshot.st_mtime_ns))
        self.assertEqual(self.registry.read_bytes(), contents)


if __name__ == "__main__":
    _ = unittest.main()
