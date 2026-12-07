"""Check that executable discovery bypasses agent launchers."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.accounts.nix_env_fake import installed_program
from scripts.lib import agent_program


class AgentProgramTests(unittest.TestCase):
    def test_bare_launchers_forward_arguments_from_their_resolved_location(self) -> None:
        scripts = Path(agent_program.__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            shim = root / "scripts/lib/py"
            shim.parent.mkdir(parents=True)
            _ = shim.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            shim.chmod(0o700)
            launchers = root / "scripts/accounts/bin"
            launchers.mkdir(parents=True)
            for tool in ("claude", "codex"):
                with self.subTest(tool=tool):
                    launcher = launchers / tool
                    _ = shutil.copy2(scripts / "accounts/bin" / tool, launcher)
                    alias = root / tool
                    alias.symlink_to(launcher)
                    result = subprocess.run([str(alias), "", "two words"], cwd=root, capture_output=True, text=True, check=False)
                    self.assertEqual((result.returncode, result.stderr), (0, ""))
                    self.assertEqual(result.stdout.splitlines(), [str(root / "scripts/accounts/accounts.py"),
                        "exec", "--bare", tool, "", "two words"])

    def test_resolver_skips_a_symlink_to_the_launcher_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = Path(installed_program(root / "launchers", "claude"))
            home = root / "home"
            program = installed_program(home, "claude")
            aliases = root / "aliases"
            aliases.mkdir()
            (aliases / "claude").symlink_to(launcher)
            with patch.object(agent_program, "_LAUNCHER_DIRECTORY", launcher.parent), patch.dict(os.environ, {"HOME": str(home)}):
                self.assertEqual(agent_program.resolve_program("claude", environment={"PATH": str(aliases)}), program)

    def test_resolver_requires_an_executable_override_before_shell_loading(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        program = root / "claude"
        _ = program.write_text("#!/bin/sh\nexit 99\n")
        environment = {"PATH": str(root)}
        for override in ("claude", str(program)):
            with self.subTest(override=override), self.assertRaisesRegex(PermissionError, "CLAUDE_BIN is not executable"):
                _ = agent_program.resolve_program("claude", environment=environment, override=override)
        program.chmod(0o700)
        self.assertEqual(agent_program.resolve_program("claude", environment=environment, override="claude"), str(program))

    def test_verified_claude_scripts_require_a_candidates_real_path(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        launcher = root / "claude"
        script = root / "installed/@anthropic-ai/claude-code/cli.js"
        impostor = root / "other/@anthropic-ai/claude-code/cli.js"
        for entry in (script, impostor):
            entry.parent.mkdir(parents=True)
            _ = entry.write_text("#!/usr/bin/env node\n")
            entry.chmod(0o700)
        launcher.symlink_to(script)
        alias = root / "alias"
        alias.symlink_to(script)
        environment = {"PATH": str(root)}
        with (patch.object(agent_program, "_MAC_NPM_PREFIXES", ()), patch.object(Path, "home", return_value=root)):
            installed = agent_program.verified_claude_scripts(environment)
            self.assertTrue(installed.matches(str(alias)))
            self.assertFalse(installed.matches(str(impostor)))
            self.assertFalse(installed.matches("installed/@anthropic-ai/claude-code/cli.js"))
            launcher.unlink()
            self.assertEqual(agent_program.verified_claude_scripts(environment).paths, frozenset())

    def test_verified_claude_scripts_include_all_installations_and_keep_launch_order(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cases = (("first-path", root / "bin/claude"), ("later-path", root / "later/bin/claude"),
                 ("override", root / "claude-override"))
        scripts: dict[str, Path] = {}
        for name, launcher in cases:
            script = root / name / "@anthropic-ai/claude-code/cli.js"
            script.parent.mkdir(parents=True)
            _ = script.write_text("#!/usr/bin/env node\n")
            script.chmod(0o700)
            launcher.parent.mkdir(parents=True, exist_ok=True)
            launcher.symlink_to(script)
            scripts[name] = script

        native = root / ".local/bin/claude"
        native.parent.mkdir(parents=True)
        native.touch(mode=0o700)
        npm_prefix = root / "global"
        package = npm_prefix / "lib/node_modules/@anthropic-ai/claude-code/cli.js"
        package.parent.mkdir(parents=True)
        package.touch(mode=0o700)
        environment = {"PATH": os.pathsep.join((str(root / "bin"), str(root / "later/bin")))}
        with (patch.object(agent_program, "_MAC_NPM_PREFIXES", (npm_prefix,)), patch.object(Path, "home", return_value=root)):
            self.assertEqual(agent_program.resolve_claude_worker_program(environment), str(native))
            self.assertEqual(agent_program.resolve_program("claude", environment=environment), str(root / "bin/claude"))
            self.assertEqual(agent_program.verified_claude_scripts(environment).paths,
                             frozenset({scripts["first-path"], scripts["later-path"], package}))
            override = root / "claude-override"
            overridden = {**environment, "CLAUDE_BIN": str(override)}
            self.assertEqual(agent_program.resolve_claude_worker_program(overridden), str(override))
            self.assertEqual(agent_program.verified_claude_scripts(overridden).paths, frozenset({*scripts.values(), package}))
            native.unlink()
            self.assertEqual(agent_program.resolve_claude_worker_program(environment), str(root / "bin/claude"))

    def test_cli_prints_the_installed_path_and_reports_a_missing_program(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            program = Path(installed_program(home, "claude"))
            launcher = Path(installed_program(root / "copied-launcher", "claude"))
            _ = launcher.write_text('#!/bin/sh\nexec py /fixture/accounts.py exec --bare claude "$@"\n')
            environment = {"HOME": str(home), "PATH": str(launcher.parent)}
            argv = [sys.executable, str(Path(agent_program.__file__).resolve()), "claude"]
            found = subprocess.run(argv, env=environment, capture_output=True, text=True, check=False)
            self.assertEqual((found.returncode, found.stdout, found.stderr), (0, f"{program}\n", ""))
            program.unlink()
            missing = subprocess.run(argv, env=environment, capture_output=True, text=True, check=False)
            self.assertEqual((missing.returncode, missing.stdout), (1, ""))
            self.assertEqual(missing.stderr.splitlines(), [f"claude program not found (looked in PATH and {program})"])
