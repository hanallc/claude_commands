"""Environment proof and executable boundary, using only a stub direnv."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from typing import Literal, cast, override
from unittest import mock
from unittest.mock import patch

from scripts.copies import copies
from scripts.lib import build_folders, build_copies, conf, copy_record, nix_env, scratch, session_folder, verify_script_pin
from scripts.lib.build_copies_test_support import private_copy_config
from scripts.lib.nix_env_test_support import HELPER, ROOT, NixFixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture


class GeneratedSourceTests(NixFixture):
    def test_numbered_copy_requires_copy_proof_before_home_root_trust(self) -> None:
        build = self.home / "worktrees/build"
        _ = write_config_fixture(Path(self.env["CONF_DIR"]) / "build_folders.conf",
            f"roots.build={build}\nroots.build.{conf.local_host_key_name()}={build}\n"
            + f"roots.workspace={self.home / 'worktrees'}\n")
        numbered = build_folders.copy_path("hana", "demo", 1)
        envrc = self.envrc(numbered)
        _ = (numbered / copy_record.RECORD).write_text('{"task":"gate:fixture","generated_source":true}')
        self.assertTrue(nix_env.trusted_root(envrc))
        self.assertFalse(nix_env.trusted_envrc(envrc))
        with patch.dict(os.environ, {copy_record.ROOT_ENV: str(numbered.parent)}):
            self.assertFalse(nix_env.generated_source(numbered))

    def test_generated_source_checks_the_build_clone_path(self) -> None:
        build = self.root / "build"
        with patch.object(copy_record, "build_root", return_value=build):
            for name, recorded in (("clone", "clone"), ("clone", "other"), ("repo/unit/clone", "repo/unit/clone"),
                                   ("repo/unit/clone", "repo/other/clone"), ("repo/clone", "repo/clone")):
                folder, path = build / name, build / recorded
                folder.mkdir(parents=True, exist_ok=True)
                with self.subTest(folder=name, recorded=recorded):
                    _ = (folder / copy_record.RECORD).write_text(json.dumps({
                        "task": "gate:fixture", "generated_source": True,
                        "test_hana_clone": True, "clone_path": str(path),
                    }))
                    self.assertEqual(nix_env.generated_source(folder), path == folder and name != "repo/clone")

    def test_generated_source_requires_a_readable_registered_record_with_true_field(self) -> None:
        with patch.dict(os.environ, {copy_record.ROOT_ENV: str(self.root / 'scratch')}):
            folder = scratch.new('gate:generated-source', 'proof')
            self.assertFalse(nix_env.generated_source(folder))
            _ = scratch.update_record(folder, lambda record: {
                **(record.fields if isinstance(record, copy_record.Registered) else {}), 'generated_source': True})
            self.assertTrue(nix_env.generated_source(folder))
            outside = self.root / 'outside'
            outside.mkdir()
            _ = (outside / copy_record.RECORD).write_bytes((folder / copy_record.RECORD).read_bytes())
            self.assertFalse(nix_env.generated_source(outside))
            nested = folder / 'nested'
            nested.mkdir()
            _ = (nested / copy_record.RECORD).write_bytes((folder / copy_record.RECORD).read_bytes())
            self.assertFalse(nix_env.generated_source(nested))
            with patch.object(copy_record, 'read_record', return_value=copy_record.UnreadableRecord('unreadable')):
                self.assertFalse(nix_env.generated_source(folder))
            with patch.object(copy_record, 'read_record', side_effect=OSError('read failed')):
                self.assertFalse(nix_env.generated_source(folder))
            _ = scratch.update_record(folder, lambda record: {
                **(record.fields if isinstance(record, copy_record.Registered) else {}), 'generated_source': 1})
            self.assertFalse(nix_env.generated_source(folder))
            (folder / copy_record.RECORD).unlink()
            self.assertFalse(nix_env.generated_source(folder))


class EnsureTests(NixFixture):
    def test_trusted_envrc_through_a_symlinked_folder_needs_only_one_approval(self) -> None:
        envrc = self.envrc(self.work)
        alias = self.home / "alias"
        alias.symlink_to(self.work, target_is_directory=True)
        base = {**self.env, "DIRENV_DENY": "1"}
        for allowed in (1, 0):
            found = {"path": str(alias / ".envrc"), "allowed": allowed}
            base["DIRENV_STATUS"] = json.dumps({"state": {"foundRC": found}})
            self.assertIsInstance(nix_env.ensure(alias, base), nix_env.Loaded)
        self.assertEqual([row["args"] for row in self.direnv_calls()],
                         [["allow", str(envrc)], ["export", "json"], ["export", "json"]])

    def test_trusted_envrc_needs_approval_when_status_gives_no_proof(self) -> None:
        for index, status in enumerate(('{"state":{"foundRC":null}}', '{}', 'invalid',
                                        '{"state":{"foundRC":{"path":"/other/.envrc","allowed":0}}}')):
            with self.subTest(status=status):
                directory = self.work / str(index)
                envrc = self.envrc(directory)
                base = {**self.env, "DIRENV_DENY": "1", "DIRENV_STATUS": status}
                self.assertIsInstance(nix_env.ensure(directory, base), nix_env.Loaded)
                self.assertEqual([row["args"] for row in self.direnv_calls()[-2:]],
                                 [["allow", str(envrc)], ["export", "json"]])

    def test_trusted_envrc_keeps_approval_until_its_contents_change(self) -> None:
        envrc = self.envrc(self.work)
        approval = Path(self.env["DIRENV_APPROVAL"])
        base = {**self.env, "DIRENV_DENY": "1"}
        allow = ["allow", str(envrc)]
        export = ["export", "json"]
        self.assertIsInstance(nix_env.ensure(self.work, base), nix_env.Loaded)
        self.assertEqual([row["args"] for row in self.direnv_calls()], [allow, export])
        os.utime(approval, (1, 1))
        before = approval.stat()
        self.assertIsInstance(nix_env.ensure(self.work, base), nix_env.Loaded)
        self.assertEqual([row["args"] for row in self.direnv_calls()], [allow, export, export])
        self.assertEqual(approval.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(approval.stat().st_ino, before.st_ino)
        _ = envrc.write_text("use flake .#changed\n")
        self.assertIsInstance(nix_env.ensure(self.work, base), nix_env.Loaded)
        self.assertEqual([row["args"] for row in self.direnv_calls()], [allow, export, export, allow, export])
        self.assertNotEqual(approval.stat().st_mtime_ns, before.st_mtime_ns)
        status = ["status", "--json"]
        self.assertEqual([row["args"] for row in self.direnv_commands()],
                         [status, allow, export, status, export, status, allow, export])

    def test_empty_export_preserves_loaded_environment_and_still_requires_nix_proof(self) -> None:
        envrc = self.envrc(self.work)
        for output in ("", "\n"):
            with self.subTest(output=output):
                base = {**self.env, "DIRENV_DIFF": output, "IN_NIX_SHELL": "impure"}
                result = nix_env.ensure(self.work, base)
                self.assertEqual(result, nix_env.Loaded(base, envrc))
                del base["IN_NIX_SHELL"]
                self.assertEqual(nix_env.ensure(self.work, base), nix_env.Refused(
                    f"nix_env: {self.work}: .envrc loaded but no nix shell (IN_NIX_SHELL unset)"))

    def test_nearest_parent_envrc_and_export_diff(self) -> None:
        parent = self.envrc(self.home / "worktrees")
        selected = self.envrc(self.work)
        nested = self.work / "src/deep"
        nested.mkdir(parents=True)
        base = {**self.env, "DIRENV_DIFF": json.dumps({"IN_NIX_SHELL": "pure", "REMOVE": None, "NEW": "loaded"})}
        original = dict(base)
        result = nix_env.ensure(nested, base)
        self.assertIsInstance(result, nix_env.Loaded)
        if not isinstance(result, nix_env.Loaded):
            self.fail(str(result))
        self.assertEqual(result.envrc, selected)
        self.assertNotEqual(result.envrc, parent)
        self.assertEqual(result.env["NEW"], "loaded")
        self.assertEqual(result.env["KEEP"], "caller")
        self.assertNotIn("REMOVE", result.env)
        self.assertEqual(base, original)
        self.assertEqual(self.direnv_calls(), [
            {"args": ["allow", str(selected)], "cwd": str(nested)},
            {"args": ["export", "json"], "cwd": str(nested)}])

    def test_approval_is_limited_to_trusted_roots(self) -> None:
        for name in ("rust/project", "worktrees/project", ".claude/scripts", ".claude3/project", "elsewhere"):
            with self.subTest(root=name):
                directory = self.home / name
                path = self.envrc(directory)
                before = len(self.direnv_calls())
                result = nix_env.ensure(directory, self.env)
                self.assertIsInstance(result, nix_env.Loaded)
                calls = self.direnv_calls()[before:]
                self.assertEqual(calls[0]["args"], ["export", "json"] if name == "elsewhere" else ["allow", str(path)])
                self.assertEqual(len(calls), 1 if name == "elsewhere" else 2)

    def test_untrusted_blocked_file_names_explicit_approval_command(self) -> None:
        directory = self.home / "untrusted space"
        path = self.envrc(directory)
        result = nix_env.ensure(directory, {**self.env, "DIRENV_DENY": "1"})
        self.assertIsInstance(result, nix_env.Refused)
        if not isinstance(result, nix_env.Refused):
            self.fail(str(result))
        self.assertIn(shlex.join(["direnv", "allow", str(path)]), result.reason)
        self.assertEqual(len(self.direnv_commands()), 1)
        self.assertFalse(Path(self.env["DIRENV_APPROVAL"]).exists())

    def test_trusted_symlink_cannot_approve_an_outside_envrc(self) -> None:
        outside = self.envrc(self.root / "outside")
        (self.work / ".envrc").symlink_to(outside)
        result = nix_env.ensure(self.work, {**self.env, "DIRENV_DENY": "1"})
        self.assertIsInstance(result, nix_env.Refused)
        self.assertEqual(self.direnv_calls()[0]["args"], ["export", "json"])

    def test_missing_nix_proof_refuses_with_contract_line(self) -> None:
        _ = self.envrc(self.work)
        result = nix_env.ensure(self.work, {**self.env, "DIRENV_DIFF": "{}"})
        self.assertEqual(result, nix_env.Refused(f"nix_env: {self.work}: .envrc loaded but no nix shell (IN_NIX_SHELL unset)"))

    def test_direnv_failure_uses_last_stderr_line(self) -> None:
        _ = self.envrc(self.work)
        result = nix_env.ensure(self.work, {**self.env, "DIRENV_FAIL": "1"})
        self.assertEqual(result, nix_env.Refused(f"nix_env: {self.work}: last failure detail"))

    def test_timeout_is_a_refusal_with_last_stderr_line(self) -> None:
        _ = self.envrc(self.work)
        timeout = 7
        settings = Path(self.env["CONF_DIR"]) / "nix_env.conf"
        _ = write_config_fixture(settings, f"command_timeout_seconds={timeout}\n")
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired(
            "direnv", timeout, stderr=b"progress\ntimed out detail\n"
        )) as run:
            result = nix_env.ensure(self.work, self.env)
        self.assertEqual(result, nix_env.Refused(f"nix_env: {self.work}: timed out detail"))
        self.assertEqual(run.call_args.kwargs["timeout"], timeout)

    def test_no_envrc_preserves_environment_without_direnv(self) -> None:
        result = nix_env.ensure(self.work, self.env)
        self.assertIsInstance(result, nix_env.NoEnvrc)
        if not isinstance(result, nix_env.NoEnvrc):
            self.fail(str(result))
        self.assertEqual(result.env, self.env)
        self.assertEqual(self.direnv_commands(), [])

    def test_passed_deadline_refuses_before_direnv_runs(self) -> None:
        import time
        from scripts.lib import operation_deadline

        _ = self.envrc(self.work)
        with (operation_deadline.within(time.monotonic() - 1),
              patch.object(subprocess, "run") as run):
            result = nix_env.ensure(self.work, self.env)
        self.assertEqual(result, nix_env.Refused(f"nix_env: {self.work}: deadline passed"))
        run.assert_not_called()
        self.assertEqual(self.direnv_commands(), [])

    def cli(self, *arguments: str, extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(ROOT / "scripts/lib/py"), str(HELPER), *arguments], cwd=self.work,
                              env={**self.env, **(extra or {})}, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=False)

    def test_cli_ensure_json_and_refusal_exit(self) -> None:
        _ = self.envrc(self.work)
        self.env["NIX_ENV_ENVRC"] = "caller provenance remains unchanged by ensure"
        allowed = self.cli("ensure", str(self.work))
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        value = cast(dict[str, str], json.loads(allowed.stdout))
        self.assertEqual(value["IN_NIX_SHELL"], "impure")
        self.assertEqual(value["KEEP"], "caller")
        self.assertEqual(value["NIX_ENV_ENVRC"], self.env["NIX_ENV_ENVRC"])
        refused = self.cli("ensure", str(self.work), extra={"DIRENV_DIFF": "{}"})
        self.assertEqual(refused.returncode, 1)
        self.assertEqual(refused.stdout, "")
        self.assertEqual(len(refused.stderr.splitlines()), 1)
        self.assertTrue(refused.stderr.startswith("nix_env: "))

    def test_verify_reexec_exports_identity_from_a_legacy_pin_environment(self) -> None:
        pin = self.root / "verify-scripts.legacy"
        pin.mkdir()
        repo = self.root / "source"
        commit = "a" * 40
        _ = (pin / ".verify-source").write_bytes(os.fsencode(repo) + b"\0" + commit.encode() + b"\0")
        info = pin.stat()
        inherited = {**self.env, "VERIFY_SCRIPT_PIN": str(pin), "VERIFY_SCRIPT_REPO": str(repo),
                     "VERIFY_SCRIPT_COMMIT": commit}
        exec_environment = {**self.env, "VERIFY_SCRIPT_PIN_IDENTITY": "0:0"}
        program = str(pin / verify_script_pin.VERIFY_ENTRY)
        with (patch.dict(os.environ, inherited, clear=True),
              patch.object(nix_env, "__file__", str(pin / "scripts/lib/nix_env.py")),
              patch.object(nix_env, "_load_exec_environment", return_value=exec_environment),
              patch.object(os, "execvpe", side_effect=SystemExit(0)) as execute,
              self.assertRaises(SystemExit)):
            _ = nix_env.main(["exec", program, "check"])
        execute.assert_called_once_with(program, [program, "check"], mock.ANY)
        environment = cast(dict[str, str], execute.call_args.args[2])
        self.assertEqual(environment["VERIFY_SCRIPT_PIN_IDENTITY"], f"{info.st_dev}:{info.st_ino}")

    def test_cli_exec_rejects_relative_program_and_never_runs_on_refusal(self) -> None:
        _ = self.envrc(self.work)
        marker = self.root / "started"
        program = self.bin / "target"
        self.script(program, f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
        relative = self.cli("exec", "target")
        self.assertEqual(relative.returncode, 2)
        self.assertEqual(len(relative.stderr.splitlines()), 1)
        refused = self.cli("exec", str(program), extra={"DIRENV_DIFF": "{}"})
        self.assertEqual(refused.returncode, 1)
        self.assertFalse(marker.exists())

    def test_cli_exec_passes_loaded_environment_and_arguments(self) -> None:
        _ = self.envrc(self.work)
        program = self.bin / "target"
        self.script(program, 'import json, os, sys\nprint(json.dumps([os.environ["IN_NIX_SHELL"], sys.argv[1:], os.getcwd()]))\n')
        result = self.cli("exec", str(program), "argument with spaces")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["impure", ["argument with spaces"], str(self.work)])

        session_root = self.home / "session"
        session_root.mkdir()
        self.env["SESSION_TEMP_ROOT"] = str(session_root)
        # A launch reads the session registry; an absent registry folder reads as unknown liveness.
        registry = self.home / "sessions"
        registry.mkdir()
        self.env["NOTIFIER_SESSIONS_DIR"] = str(registry)
        claude = self.bin / "claude-code"
        self.script(claude, 'import json, os\nprint(json.dumps([os.environ["TMPDIR"], os.environ["CLAUDE_SESSION_FOLDER"]]))\n')
        for options, name in (([str(claude)], self.work.name),
                              (["--prepared", "--member", "member-id", "worker name", "--", str(claude)], "worker-name")):
            with self.subTest(options=options):
                result = self.cli("exec-claude", *options, "--session-id", "conversation-" + name)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), [str(session_folder.temp_folder(session_root / name)), name])

        override = self.bin / "custom-claude"
        self.script(override, 'import json, os, sys\nprint(json.dumps([sys.argv[1:], os.environ["TMPDIR"]]))\n')
        result = self.cli("exec-claude", "--prepared", "--member", "member-id", "worker name", "--", "claude",
                          "--session-id", "conversation-worker-name", "argument with spaces",
                          extra={"CLAUDE_BIN": override.name})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout),
                         [["--session-id", "conversation-worker-name", "argument with spaces"],
                          str(session_folder.temp_folder(session_root / "worker-name"))])

    def test_cli_exec_names_the_resolved_loaded_envrc(self) -> None:
        target = self.envrc(self.home / "rust/source")
        (self.work / ".envrc").symlink_to(target)
        self.env["NIX_ENV_ENVRC"] = "/stale/.envrc"
        self.env["DIRENV_DIFF"] = json.dumps({"IN_NIX_SHELL": "pure", "NIX_ENV_ENVRC": "/exported/.envrc"})
        program = self.bin / "provenance"
        self.script(program, 'import os\nprint(os.environ["NIX_ENV_ENVRC"])\n')
        result = self.cli("exec", str(program))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, str(target.resolve()) + "\n")
        self.assertEqual(sum(call["args"] == ["export", "json"] for call in self.direnv_calls()), 1)

    def test_cli_exec_clears_inherited_envrc_when_none_applies(self) -> None:
        self.env["NIX_ENV_ENVRC"] = "/previous/worktree/.envrc"
        program = self.bin / "environment"
        self.script(program, 'import json, os\nprint(json.dumps(dict(os.environ)))\n')
        result = self.cli("exec", str(program))
        self.assertEqual(result.returncode, 0, result.stderr)
        environment = cast(dict[str, str], json.loads(result.stdout))
        self.assertNotIn("NIX_ENV_ENVRC", environment)
        self.assertEqual(environment["KEEP"], "caller")
        self.assertEqual(environment["REMOVE"], "old")
        self.assertEqual(self.direnv_commands(), [])

    def test_verify_requires_the_flake_export_to_supply_a_shell(self) -> None:
        _ = self.flake(self.work)
        program = self.bin / "verify"
        self.script(program, 'raise SystemExit("unexpected verification")\n')
        result = self.cli("exec", str(program), extra={"VERIFY_NIX_ENV_REEXEC": str(self.work),
                                                      "IN_NIX_SHELL": "impure", "DIRENV_DIFF": "{}"})
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr,
                         f"nix_env: {self.work}: .envrc loaded but no nix shell (IN_NIX_SHELL unset)\n")

    def test_verify_refuses_a_cached_shell_when_evaluation_fell_back(self) -> None:
        _ = self.flake(self.work)
        program = self.bin / "verify"
        self.script(program, 'raise SystemExit("unexpected verification")\n')
        result = self.cli("exec", str(program),
                          extra={"VERIFY_NIX_ENV_REEXEC": str(self.work),
                                 "DIRENV_DIFF": json.dumps({"IN_NIX_SHELL": "impure", "NIX_DIRENV_DID_FALLBACK": "1"})})
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr, f"nix_env: {self.work}: direnv loaded an older nix shell\n")

    def test_no_envrc_cli_import_budget(self) -> None:
        result = subprocess.run(
            [str(ROOT / "scripts/lib/py"), "-S", "-X", "importtime", str(HELPER), "ensure", str(self.work)],
            cwd=self.work, env=self.env, capture_output=True, text=True, check=False,
            timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        environment = cast(dict[str, str], json.loads(result.stdout))
        self.assertEqual({key: environment[key] for key in self.env}, self.env)
        imports = {line.rpartition("|")[2].strip() for line in result.stderr.splitlines()
                   if line.startswith("import time:")}
        self.assertTrue(imports, result.stderr)
        self.assertEqual(imports.intersection({"dataclasses", "inspect", "subprocess", "shlex"}), set())
        self.assertEqual(self.direnv_commands(), [])


class GitNixFixture(NixFixture):
    def git(self, directory: Path, *arguments: str) -> str:
        result = subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *arguments],
            cwd=directory, env=self.env, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def repository(self, directory: Path) -> Path:
        _ = self.envrc(directory)
        _ = self.git(directory, "init")
        _ = self.git(directory, "add", ".envrc")
        _ = self.git(directory, "commit", "-m", "fixture")
        return directory

    def assert_explicit_approval_required(self, directory: Path) -> None:
        before = len(self.direnv_calls())
        outcome = nix_env.ensure(directory, {**self.env, "DIRENV_DENY": "1"})
        self.assertIsInstance(outcome, nix_env.Refused)
        if not isinstance(outcome, nix_env.Refused):
            self.fail(str(outcome))
        self.assertIn(shlex.join(["direnv", "allow", str(directory / ".envrc")]), outcome.reason)
        self.assertEqual(self.direnv_calls()[before:], [
            {"args": ["export", "json"], "cwd": str(directory)}])
        self.assertFalse(Path(self.env["DIRENV_APPROVAL"]).exists())


class RegisteredWorktreeTests(GitNixFixture):
    def worktree(self, repository: Path, directory: Path) -> Path:
        directory.parent.mkdir(parents=True, exist_ok=True)
        _ = self.git(repository, "worktree", "add", "--detach", str(directory), "HEAD")
        return directory

    def test_trusted_repository_registered_snapshot_is_automatically_allowed(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        checkout = self.worktree(repository, self.root / "tmp/session/style-sync-lint-x/checkout")
        outcome = nix_env.ensure(checkout, {**self.env, "DIRENV_DENY": "1"})
        self.assertIsInstance(outcome, nix_env.Loaded)
        self.assertEqual(self.direnv_calls(), [
            {"args": ["allow", str(checkout / ".envrc")], "cwd": str(checkout)},
            {"args": ["export", "json"], "cwd": str(checkout)}])
        with patch.object(subprocess, "run", side_effect=AssertionError("trust checks must only read files")):
            self.assertTrue(nix_env.registered_worktree(checkout))
        _ = (checkout / ".envrc").write_text("edited worktree envrc\n", encoding="utf-8")
        self.assertTrue(nix_env.trusted_envrc(checkout / ".envrc"))

    def test_clone_of_trusted_repository_still_requires_explicit_approval(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        clone = self.root / "tmp/clone"
        clone.parent.mkdir(parents=True)
        _ = self.git(self.root, "clone", str(repository), str(clone))
        self.assert_explicit_approval_required(clone)

    def test_forged_git_file_cannot_borrow_a_registered_entry(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        checkout = self.worktree(repository, self.root / "tmp/real")
        forged = self.root / "tmp/forged"
        _ = self.envrc(forged)
        _ = (forged / ".git").write_text((checkout / ".git").read_text(encoding="utf-8"), encoding="utf-8")
        self.assert_explicit_approval_required(forged)

    def test_worktree_of_untrusted_repository_still_requires_explicit_approval(self) -> None:
        repository = self.repository(self.root / "outside/repo")
        checkout = self.worktree(repository, self.root / "tmp/wt")
        self.assert_explicit_approval_required(checkout)

    def test_relative_registration_pointers_are_accepted(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        checkout = self.worktree(repository, self.root / "tmp/wt")
        entry = Path((checkout / ".git").read_text(encoding="utf-8").strip().removeprefix("gitdir: "))
        _ = (checkout / ".git").write_text("gitdir: " + os.path.relpath(entry, checkout) + "\n", encoding="utf-8")
        _ = (entry / "gitdir").write_text(os.path.relpath(checkout / ".git", entry) + "\n", encoding="utf-8")
        self.assertTrue(nix_env.registered_worktree(checkout))

    def test_missing_or_malformed_registration_files_fail_closed(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        checkout = self.worktree(repository, self.root / "tmp/wt")
        git_file = checkout / ".git"
        entry = Path(git_file.read_text(encoding="utf-8").strip().removeprefix("gitdir: "))
        for path in (git_file, entry / "commondir", entry / "gitdir"):
            original = path.read_text(encoding="utf-8")
            for replacement in (None, "", "missing\n", original + "extra line\n", "\0\n"):
                with self.subTest(path=path.name, replacement=replacement):
                    try:
                        if replacement is None:
                            path.unlink()
                        else:
                            _ = path.write_text(replacement, encoding="utf-8")
                        self.assertFalse(nix_env.registered_worktree(checkout))
                    finally:
                        _ = path.write_text(original, encoding="utf-8")

    def test_symlink_git_file_cannot_supply_registration(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        checkout = self.worktree(repository, self.root / "tmp/wt")
        git_file = checkout / ".git"
        saved = checkout / "saved-git-file"
        _ = git_file.rename(saved)
        git_file.symlink_to(saved)
        self.assert_explicit_approval_required(checkout)

    def test_registered_worktree_cannot_approve_a_symlink_to_an_unrelated_envrc(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        checkout = self.worktree(repository, self.root / "tmp/wt")
        outside = self.envrc(self.root / "outside")
        (checkout / ".envrc").unlink()
        (checkout / ".envrc").symlink_to(outside)
        self.assert_explicit_approval_required(checkout)


class RegisteredCopyTests(GitNixFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.env[copy_record.COPIES_ENV] = str(self.root / "copies")
        os.environ[copy_record.COPIES_ENV] = self.env[copy_record.COPIES_ENV]

    @override
    def repository(self, directory: Path) -> Path:
        repository = super().repository(directory)
        _ = self.git(repository, "remote", "add", "origin", str(self.root / "unused-origin" / directory.name))
        return repository

    def clone(self, repository: Path) -> Path:
        checkout = copy_record.copies_root() / "pair/copy"
        checkout.parent.mkdir(parents=True)
        _ = self.git(self.root, "clone", "--shared", str(repository), str(checkout))
        return checkout

    def register(self, repository: Path, checkout: Path) -> None:
        commit = self.git(repository, "rev-parse", "HEAD")
        scratch.register_copy(
            checkout, task="gate:nix-env", owner_unit="efficiency", source_path=str(repository),
            source_commit=commit, copy_commit=commit, target_mode="shared", seed_source=str(repository),
            borrows_from=str(repository / ".git"))

    @contextmanager
    def registered_checkout(self, repository: Path, *,
                            kind: Literal["copy", "numbered", "trusted-numbered"]) -> Generator[Path]:
        """Yield a copy under a private legacy or numbered root."""
        if kind == "copy":
            checkout = self.clone(repository)
            self.register(repository, checkout)
            yield checkout
            return
        private = private_copy_config(self.root)
        nix_settings = Path(self.env["CONF_DIR"]) / "nix_env.conf"
        _ = private.settings.with_name("nix_env.conf").write_bytes(nix_settings.read_bytes())
        if kind == "trusted-numbered":
            build = self.home / "worktrees/build"
            _ = write_config_fixture(private.settings, f"roots.build={build}\nroots.build.{conf.local_host_key_name()}={build}\n")
        with (patch.dict(os.environ, private.environment), patch.dict(self.env, private.environment),
              patch.object(tempfile, "tempdir", str(self.root)),
              copies.standing("nix-env-proof", repository, copies.CommittedSource("HEAD")) as checkout):
            yield checkout

    def test_registered_shared_copy_with_unchanged_envrc_is_approved_and_loads(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        for kind in ("copy", "numbered", "trusted-numbered"):
            with (self.subTest(kind=kind), self.registered_checkout(repository, kind=kind) as checkout):
                Path(self.env["DIRENV_LOG"]).unlink(missing_ok=True)
                Path(self.env["DIRENV_APPROVAL"]).unlink(missing_ok=True)
                search_path = list(sys.path)
                record = copy_record.record_path(checkout)
                if kind != "copy":
                    self.assertTrue(checkout.with_name(checkout.name + ".lease.json").is_file())
                    self.assertEqual(copies.main_checkout(checkout), repository)
                else:
                    self.assertEqual(record, checkout / copy_record.RECORD)
                self.assertEqual(copy_record.source_of(checkout),
                                 copy_record.RecordedCopySource(repository, self.git(repository, "rev-parse", "HEAD")))
                self.assertTrue(nix_env.trusted_envrc(checkout / ".envrc"))
                self.assertTrue(nix_env.registered_copy(checkout / ".envrc"))
                self.assertEqual(sys.path, search_path)
                # The commit determines approval after source edits.
                _ = (repository / ".envrc").write_text("changed source\n", encoding="utf-8")
                outcome = nix_env.ensure(checkout, {**self.env, "DIRENV_DENY": "1"})
                self.assertIsInstance(outcome, nix_env.Loaded)
                if not isinstance(outcome, nix_env.Loaded):
                    self.fail(str(outcome))
                self.assertEqual(outcome.env["IN_NIX_SHELL"], "impure")
                self.assertEqual(self.direnv_calls(), [
                    {"args": ["allow", str(checkout / ".envrc")], "cwd": str(checkout)},
                    {"args": ["export", "json"], "cwd": str(checkout)}])

                # A separate process must prove the checkout's envrc.
                Path(self.env["DIRENV_APPROVAL"]).unlink()
                child_env = {**self.env, "DIRENV_DENY": "1"}
                if kind != "copy":
                    key = build_folders.NUMBERED_COPY_LOCK_ENV
                    child_env[key] = os.environ[key]
                result = subprocess.run(
                    [str(ROOT / "scripts/lib/py"), "-S", str(HELPER), "ensure", str(checkout)], cwd=checkout,
                    env=child_env, capture_output=True, text=True,
                    timeout=TEST_HANG_GUARD_SECS, check=False, pass_fds=copies.COMMAND_LOCKS.get())
                self.assertEqual(result.returncode, 0, result.stderr)
                environment = cast(dict[str, str], json.loads(result.stdout))
                self.assertEqual(environment["IN_NIX_SHELL"], "impure")
            if kind != "copy":
                self.assertTrue(checkout.exists())
                self.assertEqual(build_folders.build_folder_state(checkout), "free")

    def test_ensure_holds_an_idle_copy_during_proof_and_refuses_a_busy_copy(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        private = private_copy_config(self.root)
        nix_settings = Path(self.env["CONF_DIR"]) / "nix_env.conf"
        _ = private.settings.with_name("nix_env.conf").write_bytes(nix_settings.read_bytes())
        with patch.dict(os.environ, private.environment):
            with build_copies.take_copy(repository, "HEAD", showrunner="maker", unit="demo", work="test",
                                       purpose="test envrc") as copy:
                checkout = copy.path
            proof = nix_env.trusted_envrc

            def check_proof(envrc: Path) -> bool:
                self.assertEqual(build_folders.build_folder_state(checkout), "held")
                return proof(envrc)

            root = build_folders.build_root()
            lease_lock = checkout.with_name(checkout.name + ".lock")
            claim_lock = root / ".build-claim-locks" / lease_lock.relative_to(root)

            def check_locks(command: list[str], **options: object) -> object:
                if command[0] == "direnv":
                    descriptors = cast(tuple[int, ...], options["pass_fds"])
                    held = [os.fstat(descriptor) for descriptor in descriptors]
                    locks = [path.stat() for path in (lease_lock, claim_lock)]
                    self.assertCountEqual([(entry.st_dev, entry.st_ino) for entry in held],
                                          [(entry.st_dev, entry.st_ino) for entry in locks])
                return cast(object, mock.DEFAULT)

            with (patch.object(nix_env, "trusted_envrc", side_effect=check_proof) as checked,
                  patch.object(subprocess, "run", wraps=subprocess.run, side_effect=check_locks) as run):
                outcome = nix_env.ensure(checkout, {**self.env, "DIRENV_DENY": "1"})
                self.assertIsInstance(outcome, nix_env.Loaded)
                checked.assert_called_once_with(checkout / ".envrc")
                direnv = [call for call in run.call_args_list if call.args[0][0] == "direnv"]
                self.assertEqual([call.args[0][1] for call in direnv], ["status", "allow", "export"])
            self.assertEqual(build_folders.build_folder_state(checkout), "free")
            with build_folders.numbered_copy_use_lease(checkout) as lease:
                self.assertIsInstance(lease, build_folders.NumberedCopyUseLease)
                with patch.object(subprocess, "run") as run:
                    refused = nix_env.ensure(checkout, self.env)
                    self.assertIsInstance(refused, nix_env.Refused)
                    run.assert_not_called()

    def test_registered_copy_with_edited_envrc_requires_explicit_approval(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        for kind in ("copy", "numbered", "trusted-numbered"):
            with (self.subTest(kind=kind), self.registered_checkout(repository, kind=kind) as checkout):
                _ = (checkout / ".envrc").write_text("use another flake\n", encoding="utf-8")
                self.assertFalse(nix_env.trusted_envrc(checkout / ".envrc"))
                self.assert_explicit_approval_required(checkout)

    def test_copy_without_record_requires_explicit_approval(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        checkout = self.clone(repository)
        self.assert_explicit_approval_required(checkout)

    def test_git_repository_override_cannot_approve_a_foreign_commit(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        checkout = self.clone(repository)
        self.register(repository, checkout)
        other = self.repository(self.root / "other-repository")
        changed_envrc = "use another flake\n"
        _ = (other / ".envrc").write_text(changed_envrc, encoding="utf-8")
        _ = self.git(other, "add", ".envrc")
        _ = self.git(other, "commit", "-m", "foreign envrc")
        foreign_commit = self.git(other, "rev-parse", "HEAD")
        _ = (checkout / ".envrc").write_text(changed_envrc, encoding="utf-8")
        _ = scratch.update_record(checkout, lambda record: {
            **(record.fields if isinstance(record, copy_record.Registered) else {}),
            "source_commit": foreign_commit})

        with patch.dict(os.environ, {"GIT_DIR": str(other / ".git")}):
            self.assertFalse(nix_env.registered_copy(checkout / ".envrc"))
            self.assertFalse(nix_env.trusted_envrc(checkout / ".envrc"))
            self.assert_explicit_approval_required(checkout)

    def test_registered_copy_requires_regular_envrc_even_when_symlink_bytes_match(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        for kind in ("copy", "numbered", "trusted-numbered"):
            with (self.subTest(kind=kind), self.registered_checkout(repository, kind=kind) as checkout):
                envrc = checkout / ".envrc"
                self.assertTrue(nix_env.trusted_envrc(envrc))
                target = self.envrc(self.root / "outside")
                envrc.unlink()
                envrc.symlink_to(target)
                self.assertFalse(nix_env.registered_copy(envrc))
                self.assert_explicit_approval_required(checkout)
                envrc.unlink()
                _ = envrc.write_bytes(target.read_bytes())
                self.assertTrue(nix_env.trusted_envrc(envrc))

    def test_copy_from_untrusted_source_requires_explicit_approval(self) -> None:
        repository = self.repository(self.root / "outside/repo")
        for kind in ("copy", "numbered", "trusted-numbered"):
            with (self.subTest(kind=kind), self.registered_checkout(repository, kind=kind) as checkout):
                self.assertFalse(nix_env.trusted_envrc(checkout / ".envrc"))
                self.assert_explicit_approval_required(checkout)

    def test_source_commit_without_envrc_requires_explicit_approval(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        _ = self.git(repository, "rm", ".envrc")
        _ = self.git(repository, "commit", "-m", "without envrc")
        checkout = self.clone(repository)
        self.register(repository, checkout)
        _ = self.envrc(checkout)
        self.assert_explicit_approval_required(checkout)

    def test_copied_record_outside_copies_root_requires_explicit_approval(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        checkout = self.clone(repository)
        self.register(repository, checkout)
        outside = self.root / "outside-copy"
        _ = self.envrc(outside)
        _ = (outside / copy_record.RECORD).write_bytes((checkout / copy_record.RECORD).read_bytes())
        self.assert_explicit_approval_required(outside)


class RegisteredCloneTests(GitNixFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        locations = {session_folder.ROOT_ENV: str(self.root / "session"),
                     copy_record.ROOT_ENV: str(self.root / "scratch"),
                     copy_record.COPIES_ENV: str(self.root / "copies")}
        self.env.update(locations)
        os.environ.update(locations)

    def clone(self, repository: Path, task_folder: Path | None = None) -> Path:
        # The task folder is the checkout, as copies.clone makes it.
        checkout = task_folder if task_folder is not None else copy_record.root() / "task"
        checkout.parent.mkdir(parents=True, exist_ok=True)
        _ = self.git(self.root, "clone", "--shared", str(repository), str(checkout))
        fields = {"task": "gate:nix-env", "test_hana_clone": True,
                  "source_path": str(repository), "source_commit": self.git(checkout, "rev-parse", "HEAD")}
        _ = (checkout / copy_record.RECORD).write_text(json.dumps(fields), encoding="utf-8")
        scratch.exclude_copy_metadata(checkout)
        return checkout

    def assert_clone_refused(self, checkout: Path) -> None:
        self.assertFalse(nix_env.registered_copy(checkout / ".envrc"))
        self.assertFalse(nix_env.trusted_envrc(checkout / ".envrc"))
        self.assert_explicit_approval_required(checkout)

    def test_registered_clone_with_unchanged_envrc_is_approved_and_loads(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        checkout = self.clone(repository)
        self.assertEqual(copy_record.record_path(checkout), checkout / copy_record.RECORD)
        self.assertTrue(nix_env.registered_copy(checkout / ".envrc"))
        self.assertTrue(nix_env.trusted_envrc(checkout / ".envrc"))
        _ = (repository / ".envrc").write_text("changed source\n", encoding="utf-8")
        self.assertIsInstance(nix_env.ensure(checkout, {**self.env, "DIRENV_DENY": "1"}), nix_env.Loaded)
        self.assertEqual(self.direnv_calls(), [
            {"args": ["allow", str(checkout / ".envrc")], "cwd": str(checkout)},
            {"args": ["export", "json"], "cwd": str(checkout)}])

    def test_session_clone_loads_only_the_recorded_envrc(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        checkout = self.clone(repository, session_folder.configured_root() / "worker/clone-hana")
        envrc = checkout / ".envrc"
        self.assertTrue(nix_env.trusted_envrc(envrc))
        self.assertIsInstance(nix_env.ensure(checkout, {**self.env, "DIRENV_DENY": "1"}), nix_env.Loaded)
        _ = envrc.write_text("use another flake\n", encoding="utf-8")
        self.assertFalse(nix_env.trusted_envrc(envrc))

    def test_task_clone_parent_with_matching_envrc_requires_explicit_approval(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        checkout = self.clone(repository)
        parent = checkout.parent
        _ = (parent / ".envrc").write_bytes((checkout / ".envrc").read_bytes())
        self.assertIsNone(copy_record.record_path(parent))
        self.assertFalse(nix_env.registered_copy(parent / ".envrc"))
        self.assertFalse(nix_env.trusted_envrc(parent / ".envrc"))
        self.assert_explicit_approval_required(parent)

    def test_registered_clone_with_edited_envrc_requires_explicit_approval(self) -> None:
        checkout = self.clone(self.repository(self.home / "rust/repo"))
        _ = (checkout / ".envrc").write_text("use another flake\n", encoding="utf-8")
        self.assert_clone_refused(checkout)

    def test_clone_without_source_commit_requires_explicit_approval(self) -> None:
        checkout = self.clone(self.repository(self.home / "rust/repo"))
        path = checkout / copy_record.RECORD
        fields = cast(dict[str, object], json.loads(path.read_text()))
        del fields["source_commit"]
        _ = path.write_text(json.dumps(fields), encoding="utf-8")
        self.assert_clone_refused(checkout)

    def test_checkout_outside_scratch_root_requires_explicit_approval(self) -> None:
        checkout = self.clone(self.repository(self.home / "rust/repo"), self.root / "outside/task")
        self.assertIsNone(copy_record.record_path(checkout))
        self.assert_clone_refused(checkout)

    def test_clone_without_test_hana_clone_requires_explicit_approval(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        for parent in (copy_record.root(), session_folder.configured_root() / "worker"):
            with self.subTest(parent=parent):
                checkout = self.clone(repository, parent / "task")
                path = checkout / copy_record.RECORD
                fields = cast(dict[str, object], json.loads(path.read_text()))
                del fields["test_hana_clone"]
                _ = path.write_text(json.dumps(fields), encoding="utf-8")
                self.assertIsNone(copy_record.record_path(checkout))
                self.assert_clone_refused(checkout)

    def test_clone_from_untrusted_source_requires_explicit_approval(self) -> None:
        repository = self.repository(self.root / "outside/repo")
        for parent in (copy_record.root(), session_folder.configured_root() / "worker"):
            with self.subTest(parent=parent):
                checkout = self.clone(repository, parent / "task")
                self.assert_clone_refused(checkout)

    def test_clone_under_symlink_scratch_root_is_approved(self) -> None:
        physical = self.root / "physical-scratch"
        physical.mkdir()
        copy_record.root().symlink_to(physical, target_is_directory=True)
        checkout = self.clone(self.repository(self.home / "rust/repo"))
        self.assertEqual(copy_record.record_path(checkout), checkout.resolve() / copy_record.RECORD)
        self.assertTrue(nix_env.registered_copy(checkout / ".envrc"))
        self.assertTrue(nix_env.trusted_envrc(checkout / ".envrc"))


class RunSnapshotTests(GitNixFixture):
    """A `copies.py run` snapshot proves its envrc by the source commit its binding names."""

    @contextmanager
    def snapshot(self, repository: Path) -> Generator[Path]:
        with (patch.object(tempfile, "tempdir", str(self.root)),
              copies.requested_source(repository, copies.CommittedSource("HEAD"), copies.NO_MERGE) as tree):
            yield tree

    def assert_snapshot_refused(self, tree: Path) -> None:
        self.assertFalse(nix_env.trusted_envrc(tree / ".envrc"))
        self.assert_explicit_approval_required(tree)

    def test_snapshot_of_a_trusted_repository_is_approved_and_loads(self) -> None:
        repository = self.repository(self.home / "rust/repo")
        with self.snapshot(repository) as tree:
            self.assertEqual(copy_record.source_of(tree),
                             copy_record.RecordedCopySource(repository, self.git(repository, "rev-parse", "HEAD")))
            self.assertTrue(nix_env.trusted_envrc(tree / ".envrc"))
            self.assertIsInstance(nix_env.ensure(tree, {**self.env, "DIRENV_DENY": "1"}), nix_env.Loaded)
            self.assertEqual(self.direnv_calls(), [
                {"args": ["allow", str(tree / ".envrc")], "cwd": str(tree)},
                {"args": ["export", "json"], "cwd": str(tree)}])

    def test_snapshot_with_edited_envrc_requires_explicit_approval(self) -> None:
        with self.snapshot(self.repository(self.home / "rust/repo")) as tree:
            _ = (tree / ".envrc").write_text("use another flake\n", encoding="utf-8")
            self.assert_snapshot_refused(tree)

    def test_snapshot_of_an_untrusted_repository_requires_explicit_approval(self) -> None:
        with self.snapshot(self.repository(self.root / "outside/repo")) as tree:
            self.assert_snapshot_refused(tree)

    def test_binding_for_another_checkout_requires_explicit_approval(self) -> None:
        with self.snapshot(self.repository(self.home / "rust/repo")) as tree:
            self.rewrite_binding(tree, checkout=str(tree.parent / "other"))
            self.assertEqual(copy_record.source_of(tree), copy_record.NoRecordedCopySource())
            self.assert_snapshot_refused(tree)

    def rewrite_binding(self, tree: Path, **changes: str) -> None:
        binding = tree.parent / copy_record.SNAPSHOT_ORIGIN
        fields = cast(dict[str, object], json.loads(binding.read_text()))
        _ = binding.write_text(json.dumps({**fields, **changes}), encoding="utf-8")

    def test_binding_with_a_revision_name_requires_explicit_approval(self) -> None:
        with self.snapshot(self.repository(self.home / "rust/repo")) as tree:
            self.rewrite_binding(tree, source_commit="HEAD")
            self.assertEqual(copy_record.source_of(tree), copy_record.NoRecordedCopySource())
            self.assert_snapshot_refused(tree)

    def test_binding_in_a_shared_folder_requires_explicit_approval(self) -> None:
        with self.snapshot(self.repository(self.home / "rust/repo")) as tree:
            mode = tree.parent.stat().st_mode
            tree.parent.chmod(mode | 0o020)
            try:
                self.assertEqual(copy_record.source_of(tree), copy_record.NoRecordedCopySource())
                self.assert_snapshot_refused(tree)
            finally:
                tree.parent.chmod(mode)

    def test_deeply_nested_binding_reads_as_no_source(self) -> None:
        with self.snapshot(self.repository(self.home / "rust/repo")) as tree:
            _ = (tree.parent / copy_record.SNAPSHOT_ORIGIN).write_text("[" * 100000, encoding="utf-8")
            self.assertEqual(copy_record.source_of(tree), copy_record.NoRecordedCopySource())


class NixConfigTests(NixFixture):
    def test_direnv_commands_read_the_timeout_setting_at_use(self) -> None:
        _ = self.envrc(self.work)
        settings = Path(self.env["CONF_DIR"]) / "nix_env.conf"
        for timeout in (9, 2):
            _ = write_config_fixture(settings, f"command_timeout_seconds={timeout}\n")
            with self.subTest(timeout=timeout), patch.object(
                subprocess, "run", side_effect=subprocess.TimeoutExpired("direnv", timeout)
            ) as run:
                self.assertEqual(nix_env.ensure(self.work),
                                 nix_env.Refused(f"nix_env: {self.work}: direnv timed out after {timeout} s"))
                self.assertEqual(run.call_args.kwargs["timeout"], timeout)

    def test_shipped_config_supplies_the_settings_used_by_nix_env(self) -> None:
        path = ROOT / "config/nix_env.conf"
        settings = conf.read(path)
        values = settings.values()
        for key in ("trusted_home_folders", "trusted_home_prefix"):
            with self.subTest(key=key):
                self.assertEqual(settings.text(key), values[key])
        self.assertEqual(settings.number("command_timeout_seconds"), float(values["command_timeout_seconds"]))
